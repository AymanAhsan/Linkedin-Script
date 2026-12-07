"""Cross-platform fallbacks for notifications, clipboard, editor and Gmail login.

Platform, PATH lookups and subprocesses are all faked. Nothing real is launched.
"""

import subprocess
import sys
from datetime import datetime

import pytest

from jobs import notify, review
from jobs.sources import gmail


class ExplodingConnection:
    """Any database access fails the test: a clean skip must not touch the database."""

    def execute(self, *args, **kwargs):
        raise AssertionError("the database was touched")


def _which_only(*names):
    present = set(names)
    return lambda program, *a, **k: f"/usr/bin/{program}" if program in present else None


@pytest.fixture
def no_real_processes(monkeypatch):
    calls = []

    def record(args, **kwargs):
        calls.append((args, kwargs))
        return subprocess.CompletedProcess(args, 0)

    monkeypatch.setattr(subprocess, "run", record)
    return calls


# --- notification backend selection --------------------------------------------------

@pytest.mark.parametrize("platform, which, expected", [
    ("win32", (), "windows"),
    ("win32", ("osascript", "notify-send"), "windows"),
    ("darwin", ("osascript",), "macos"),
    ("darwin", (), None),
    ("linux", ("notify-send",), "linux"),
    ("linux", (), None),
    ("freebsd13", ("notify-send",), None),
])
def test_auto_backend_follows_platform(monkeypatch, platform, which, expected):
    monkeypatch.setattr(sys, "platform", platform)
    monkeypatch.setattr(notify.shutil, "which", _which_only(*which))
    assert notify.backend_name({"notify": {"backend": "auto"}}) == expected
    assert notify.backend_name({}) == expected  # the default is "auto"


def test_explicit_backends_are_only_used_where_they_can_run(monkeypatch):
    monkeypatch.setattr(notify.shutil, "which", _which_only("osascript", "notify-send"))
    monkeypatch.setattr(sys, "platform", "linux")
    assert notify.backend_name({"notify": {"backend": "windows"}}) is None
    assert notify.backend_name({"notify": {"backend": "macos"}}) is None
    assert notify.backend_name({"notify": {"backend": "LINUX"}}) == "linux"
    monkeypatch.setattr(sys, "platform", "darwin")
    assert notify.backend_name({"notify": {"backend": "linux"}}) is None
    assert notify.backend_name({"notify": {"backend": "macos"}}) == "macos"


@pytest.mark.parametrize("platform", ["win32", "darwin", "linux"])
def test_backend_none_is_disabled_everywhere(monkeypatch, platform):
    monkeypatch.setattr(sys, "platform", platform)
    monkeypatch.setattr(notify.shutil, "which", _which_only("osascript", "notify-send"))
    settings = {"notify": {"backend": "none"}}
    assert notify.backend_name(settings) is None
    assert notify.default_sender(settings) is None


def test_default_sender_maps_each_backend_to_its_function(monkeypatch):
    monkeypatch.setattr(notify.shutil, "which", _which_only("osascript", "notify-send"))
    monkeypatch.setattr(sys, "platform", "win32")
    assert notify.default_sender({}) is notify.toast
    monkeypatch.setattr(sys, "platform", "darwin")
    assert notify.default_sender({}) is notify.toast_macos
    monkeypatch.setattr(sys, "platform", "linux")
    assert notify.default_sender({}) is notify.toast_linux


def test_no_backend_is_a_clean_skip_that_claims_nothing(monkeypatch):
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(notify.shutil, "which", _which_only())  # no notify-send installed
    result = notify.notify_new_jobs_detailed(ExplodingConnection(), {"notify": {}})
    assert result == {"sent": 0, "failed": 0, "waiting": 0, "ids": [], "disabled": True}


def test_backend_none_skip_is_reported_as_disabled(monkeypatch):
    monkeypatch.setattr(sys, "platform", "win32")
    settings = {"notify": {"backend": "none"}}
    result = notify.notify_new_jobs_detailed(ExplodingConnection(), settings,
                                             now=datetime(2026, 12, 6))
    assert result["disabled"] is True and result["failed"] == 0 and result["sent"] == 0


def test_an_explicit_sender_still_overrides_the_backend(monkeypatch):
    monkeypatch.setattr(sys, "platform", "freebsd13")
    seen = []

    class Conn:
        def execute(self, sql, params=()):
            return type("Cursor", (), {"fetchall": lambda self: []})()

    result = notify.notify_new_jobs_detailed(Conn(), {"notify": {}},
                                             send=lambda t, b: seen.append(t))
    assert result["disabled"] is False and seen == []


# --- macOS and Linux senders ------------------------------------------------------------

def test_macos_passes_text_as_argv_without_a_shell(no_real_processes):
    title, body = 'Evil "$(rm -rf ~)" \\ \'quoted\'', "line 1\nline 2 \U0001F680"
    notify.toast_macos(title, body)
    args, kwargs = no_real_processes[0]
    assert args[:3] == ["osascript", "-e", notify.MACOS_SCRIPT]
    assert args[3:] == [title, body]
    assert title not in notify.MACOS_SCRIPT and body not in notify.MACOS_SCRIPT
    assert not kwargs.get("shell")


def test_macos_and_linux_raise_on_failure_so_the_claim_is_released(monkeypatch):
    monkeypatch.setattr(subprocess, "run", lambda args, **k: subprocess.CompletedProcess(args, 3))
    with pytest.raises(RuntimeError):
        notify.toast_macos("t", "b")
    with pytest.raises(RuntimeError):
        notify.toast_linux("t", "b")
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: (_ for _ in ()).throw(OSError("gone")))
    with pytest.raises(RuntimeError):
        notify.toast_linux("t", "b")


def test_linux_notify_send_gets_title_and_body_as_separate_arguments(no_real_processes):
    notify.toast_linux("New fit: Engineer at Acme", "https://example.test/job/1")
    args, kwargs = no_real_processes[0]
    assert args == ["notify-send", "--", "New fit: Engineer at Acme", "https://example.test/job/1"]
    assert not kwargs.get("shell")


# --- clipboard ------------------------------------------------------------------------

@pytest.mark.parametrize("platform, which, expected", [
    ("win32", (), ["clip.exe"]),
    ("darwin", ("pbcopy",), ["pbcopy"]),
    ("darwin", (), None),
    ("linux", ("wl-copy", "xclip"), ["wl-copy"]),
    ("linux", ("xclip",), ["xclip", "-selection", "clipboard"]),
    ("linux", (), None),
])
def test_clipboard_command_per_platform(monkeypatch, platform, which, expected):
    monkeypatch.setattr(sys, "platform", platform)
    monkeypatch.setattr(review.shutil, "which", _which_only(*which))
    assert review.clipboard_command() == expected


def test_copy_without_a_clipboard_returns_false_and_runs_nothing(monkeypatch, no_real_processes):
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(review.shutil, "which", _which_only())
    assert review.SystemIO().copy("draft") is False
    assert no_real_processes == []


def test_copy_on_linux_pipes_utf8_to_the_clipboard_tool(monkeypatch, no_real_processes):
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(review.shutil, "which", _which_only("xclip"))
    assert review.SystemIO().copy("héllo") is True
    args, kwargs = no_real_processes[0]
    assert args == ["xclip", "-selection", "clipboard"]
    assert kwargs["input"] == "héllo".encode("utf-8") and kwargs["check"] is True


def test_copy_on_windows_keeps_utf16_for_clip_exe(monkeypatch, no_real_processes):
    monkeypatch.setattr(sys, "platform", "win32")
    assert review.SystemIO().copy("hi") is True
    args, kwargs = no_real_processes[0]
    assert args == ["clip.exe"] and kwargs["input"] == b"\xff\xfe" + "hi".encode("utf-16-le")


def test_missing_clipboard_prints_the_draft_instead_of_crashing(monkeypatch):
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(review.shutil, "which", _which_only())
    lines = []

    class NoClipboardIO:
        def __init__(self):
            self.keys = iter(["c", "q"])

        def key(self, prompt):
            return next(self.keys)

        copy = review.SystemIO.copy

    item = {"id": 7, "kind": "follow_up", "body": "Hello there\nSecond line",
            "url": "https://example.test/p", "thread": None, "name": "Pat"}
    card = {"job": {"id": 1, "url": "https://example.test/job"}}
    outcome = review._act(ExplodingConnection(), {}, NoClipboardIO(), lines.append,
                          card, item, datetime(2026, 12, 6))
    assert outcome == "quit"
    text = "\n".join(lines)
    assert "no clipboard program found" in text
    assert "      Hello there" in text and "      Second line" in text


# --- editor ---------------------------------------------------------------------------

def test_editor_prefers_visual_then_editor_from_the_environment(monkeypatch):
    monkeypatch.setenv("VISUAL", "code --wait")
    monkeypatch.setenv("EDITOR", "nano")
    assert review.editor_command() == ["code", "--wait"]
    monkeypatch.delenv("VISUAL")
    assert review.editor_command() == ["nano"]


def test_editor_defaults_to_notepad_only_on_windows(monkeypatch):
    monkeypatch.delenv("VISUAL", raising=False)
    monkeypatch.delenv("EDITOR", raising=False)
    monkeypatch.setattr(sys, "platform", "win32")
    assert review.editor_command() == ["notepad.exe"]
    monkeypatch.setattr(sys, "platform", "linux")
    assert review.editor_command() is None


def test_edit_without_an_editor_falls_back_to_line_input(monkeypatch, no_real_processes):
    monkeypatch.delenv("VISUAL", raising=False)
    monkeypatch.delenv("EDITOR", raising=False)
    monkeypatch.setattr(sys, "platform", "linux")
    io = review.SystemIO()
    monkeypatch.setattr(io, "line", lambda prompt: "typed instead")
    assert io.edit("original") == "typed instead"
    assert no_real_processes == []


# --- Gmail login prints the URL -------------------------------------------------------

def test_gmail_login_prints_the_sign_in_url_even_if_the_browser_fails(tmp_path, capsys):
    credentials = tmp_path / "client.json"
    credentials.write_text('{"installed": {"client_id": "client-123"}}', encoding="utf-8")

    def broken_browser(url):
        raise OSError("no browser here")

    # timeout=0 with a frozen clock: the callback loop never runs, so nothing listens for long.
    with pytest.raises(gmail.GmailAuthError):
        gmail.login(credentials, tmp_path / "token.json", open_browser=broken_browser,
                    timeout=0, clock=lambda: 0.0)
    out = capsys.readouterr().out
    assert "accounts.google.com" in out
    assert "client_id=client-123" in out
