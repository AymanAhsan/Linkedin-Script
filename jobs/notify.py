"""Local notifications for new high-fit jobs. One per job, ever.

The `notifications` row is claimed (and committed) before sending so two
overlapping runs cannot both notify; it is released if sending fails so the next
run retries. Windows toasts go through powershell.exe 5.1 and WinRT; the title
and body travel in environment variables and are added as XML text nodes, never
interpolated into the script. macOS uses osascript and Linux uses notify-send;
`notify.backend` ("auto", "windows", "macos", "linux" or "none") picks one. When
no backend is available nothing is claimed and the result reports `disabled`.
"""

import base64
import os
import shutil
import subprocess
import sys
from datetime import datetime

from . import contacts
from .priority import advice_line, policy_for, urgency_flags
from .store import get_job, now_iso, transaction

KIND = "new_job"
BODY_LIMIT = 420
_CREATE_NO_WINDOW = 0x08000000

TOAST_SCRIPT = r"""
$ErrorActionPreference = 'Stop'
[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] | Out-Null
[Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime] | Out-Null
$xml = New-Object Windows.Data.Xml.Dom.XmlDocument
$xml.LoadXml('<toast><visual><binding template="ToastGeneric"><text/><text/></binding></visual></toast>')
$texts = $xml.GetElementsByTagName('text')
$texts.Item(0).AppendChild($xml.CreateTextNode($env:JOBS_TOAST_TITLE)) | Out-Null
$texts.Item(1).AppendChild($xml.CreateTextNode($env:JOBS_TOAST_BODY)) | Out-Null
$toast = New-Object Windows.UI.Notifications.ToastNotification $xml
$appId = '{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\WindowsPowerShell\v1.0\powershell.exe'
[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier($appId).Show($toast)
"""


def toast(title: str, body: str, timeout: int = 30) -> None:
    """Show a Windows toast. Raises on any failure so the claim is released."""
    encoded = base64.b64encode(TOAST_SCRIPT.encode("utf-16-le")).decode("ascii")
    env = {**os.environ, "JOBS_TOAST_TITLE": title, "JOBS_TOAST_BODY": body}
    flags = _CREATE_NO_WINDOW if sys.platform == "win32" else 0
    try:
        done = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
             "-EncodedCommand", encoded],
            env=env, capture_output=True, timeout=timeout, creationflags=flags,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RuntimeError(f"toast failed: {type(exc).__name__}") from None
    if done.returncode != 0:
        raise RuntimeError(f"toast failed: exit {done.returncode}")


# The script reads its arguments from argv, so title and body are never spliced in.
MACOS_SCRIPT = (
    "on run argv\n"
    "display notification (item 2 of argv) with title (item 1 of argv)\n"
    "end run"
)


def toast_macos(title: str, body: str, timeout: int = 30) -> None:
    """Show a macOS banner via osascript. Raises on any failure so the claim is released."""
    try:
        done = subprocess.run(["osascript", "-e", MACOS_SCRIPT, title, body],
                              capture_output=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RuntimeError(f"notification failed: {type(exc).__name__}") from None
    if done.returncode != 0:
        raise RuntimeError(f"notification failed: exit {done.returncode}")


def toast_linux(title: str, body: str, timeout: int = 30) -> None:
    """Show a desktop notification via notify-send. Raises on any failure."""
    try:
        done = subprocess.run(["notify-send", "--", title, body],
                              capture_output=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RuntimeError(f"notification failed: {type(exc).__name__}") from None
    if done.returncode != 0:
        raise RuntimeError(f"notification failed: exit {done.returncode}")


def backend_name(settings: dict) -> str | None:
    """The notifier that will be used here: "windows", "macos", "linux" or None (disabled)."""
    choice = str((settings.get("notify") or {}).get("backend", "auto")).strip().lower()
    platform = sys.platform
    on_linux = platform.startswith("linux")
    if choice == "auto":
        if platform == "win32":
            return "windows"
        if platform == "darwin":
            return "macos" if shutil.which("osascript") else None
        if on_linux:
            return "linux" if shutil.which("notify-send") else None
        return None
    if choice == "windows":
        return "windows" if platform == "win32" else None
    if choice == "macos":
        return "macos" if platform == "darwin" and shutil.which("osascript") else None
    if choice == "linux":
        return "linux" if on_linux and shutil.which("notify-send") else None
    return None  # "none", or an unrecognised value


def default_sender(settings: dict):
    """The sender function for the configured backend, or None when notifications are off."""
    backend = backend_name(settings)
    if backend == "windows":
        return toast
    if backend == "macos":
        return toast_macos
    if backend == "linux":
        return toast_linux
    return None


def _person(person: dict, label: str) -> str:
    return f"{label}: {person['name']} ({person['relationship'].replace('never', 'not contacted')})"


def build_message(conn, job, settings: dict, now: datetime) -> tuple[str, str]:
    flags = urgency_flags(job, settings, now)
    title = f"New fit: {job['title']} at {job['company']}"
    lines = [job["url"]]
    ranked = contacts.rank_contacts(conn, job, settings)
    lines.append(_person(ranked["primary"], "Contact") if "primary" in ranked
                 else "No contact yet")
    if job["deadline"]:
        lines.append(f"Deadline: {job['deadline']}")
    if flags:
        lines.append("Urgent: " + ", ".join(flags))
    advice = advice_line(job, flags, policy_for(conn, job["company_key"]))
    policy = policy_for(conn, job["company_key"])
    if policy is not None and policy["referral_before_application"]:
        lines.append("Policy: " + advice)
    footer = f"python cli.py review-jobs --job {job['id']}"
    for role, label in (("backup", "Backup"), ("recruiter", "Recruiter")):
        if role in ranked:
            extra = _person(ranked[role], label)
            if len("\n".join([*lines, extra, footer])) <= BODY_LIMIT:
                lines.append(extra)
    lines.append(footer)
    return title, "\n".join(lines)


def notify_new_jobs_detailed(conn, settings: dict, send=None, now: datetime | None = None) -> dict:
    """Notify the best un-notified high-fit jobs, at most `max_notifications_per_run`."""
    out = {"sent": 0, "failed": 0, "waiting": 0, "ids": [], "disabled": False}
    if not settings.get("notify", {}).get("enabled", True):
        return out
    if send is None:
        send = default_sender(settings)
        if send is None:
            # No notifier on this platform: a clean skip. Nothing is claimed, so
            # jobs are still notified once a backend exists.
            out["disabled"] = True
            return out
    now = now or datetime.now()
    limit = max(0, int(settings.get("max_notifications_per_run", 5)))
    candidates = [r["id"] for r in conn.execute(
        "SELECT id FROM jobs WHERE status IN ('new', 'review') AND score >= ? "
        "AND NOT EXISTS (SELECT 1 FROM notifications n WHERE n.job_id = jobs.id AND n.kind = ?) "
        "ORDER BY score DESC, id", (settings.get("high_fit_score", 70), KIND),
    ).fetchall()]
    attempted = 0
    for job_id in candidates:
        if attempted >= limit:
            out["waiting"] += 1
            continue
        with transaction(conn):
            claimed = conn.execute(
                "INSERT OR IGNORE INTO notifications (job_id, kind, sent_at) VALUES (?,?,?)",
                (job_id, KIND, now_iso(now)),
            ).rowcount == 1
        if not claimed:
            continue  # another run took it
        attempted += 1
        try:
            title, body = build_message(conn, get_job(conn, job_id), settings, now)
            send(title, body)
        except Exception:
            with transaction(conn):
                conn.execute("DELETE FROM notifications WHERE job_id = ? AND kind = ?",
                             (job_id, KIND))
            out["failed"] += 1
            # A broken notifier will fail for every job; try again next run.
            out["waiting"] += len(candidates) - candidates.index(job_id) - 1
            break
        out["sent"] += 1
        out["ids"].append(job_id)
    return out


def notify_new_jobs(conn, settings: dict, send=None, now: datetime | None = None) -> int:
    """Returns how many notifications went out."""
    return notify_new_jobs_detailed(conn, settings, send, now)["sent"]
