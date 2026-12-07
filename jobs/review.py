"""Rendering the review queue and the single-pass interactive review.

Nothing here sends anything. "Log the send" records that the user sent a
message by hand; the draft text goes to the clipboard for pasting into LinkedIn.
"""

import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import webbrowser
from datetime import datetime
from urllib.parse import urlsplit

from . import contacts
from .models import EVENTS
from .outreach import record_outcome
from .priority import (advice_line, deadline_days, policy_for, priority_ids,
                       urgency_flags)
from .store import get_job, transaction

SEND_EVENT = {
    "connection_note": "connection_requested",
    "referral_request": "message_sent",
    "recruiter_message": "message_sent",
    "follow_up": "follow_up_sent",
}
_JOB_LEVEL_EVENTS = ("applied", "interview")


# --- output ---------------------------------------------------------------

def emit(text: str = "") -> None:
    """Print without ever crashing on characters the console cannot encode."""
    stream = sys.stdout
    encoding = getattr(stream, "encoding", None) or "utf-8"
    stream.write(str(text).encode(encoding, "replace").decode(encoding) + "\n")
    flush = getattr(stream, "flush", None)
    if flush:
        flush()


def _cell(value, width: int) -> str:
    text = " ".join(str(value if value is not None else "").split())
    return text if len(text) <= width else text[: width - 1] + "~"


def format_table(headers, rows, widths) -> list[str]:
    cells = [[_cell(v, w) for v, w in zip(row, widths)] for row in rows]
    sizes = [max(len(h), *(len(r[i]) for r in cells)) if cells else len(h)
             for i, h in enumerate(headers)]
    line = lambda parts: " | ".join(p.ljust(s) for p, s in zip(parts, sizes)).rstrip()
    return [line(headers), "-+-".join("-" * s for s in sizes), *(line(r) for r in cells)]


def view_jobs(conn, statuses=None, out=emit) -> int:
    statuses = list(statuses or ("new", "review"))
    marks = ", ".join("?" for _ in statuses)
    rows = conn.execute(
        f"SELECT * FROM jobs WHERE status IN ({marks}) ORDER BY score DESC, id", statuses
    ).fetchall()
    if not rows:
        out(f"No jobs with status: {', '.join(statuses)}.")
        return 0
    for line in format_table(
        ("ID", "Status", "Score", "Fit", "Company", "Title", "Deadline", "First seen"),
        [(r["id"], r["status"], r["score"], r["eligibility"], r["company"], r["title"],
          r["deadline"] or "", (r["first_seen_at"] or "")[:10]) for r in rows],
        (6, 10, 5, 10, 24, 50, 10, 10),
    ):
        out(line)
    out(f"\n{len(rows)} job(s) shown.")
    return len(rows)


# --- the card -------------------------------------------------------------

def queue_order(conn, settings, now, job_id=None) -> list:
    """Jobs to review: untouched high-fit first, then urgency/deadline, then score."""
    if job_id is not None:
        row = get_job(conn, job_id)
        return [row] if row else []
    rows = conn.execute("SELECT * FROM jobs WHERE status IN ('new', 'review')").fetchall()
    prime = set(priority_ids(conn, settings, now))
    near = settings.get("urgency", {}).get("near_deadline_days", 7)

    def key(row):
        days = deadline_days(row, now)
        soon = days if days is not None and 0 <= days <= near else 10_000
        return (0 if row["id"] in prime else 1, soon, -row["score"], row["id"])

    return sorted(rows, key=key)


def _thread_label(conn, thread) -> tuple[str, bool]:
    """(state text, waiting for acceptance) for one outreach thread."""
    events = {r["event"] for r in conn.execute(
        "SELECT event FROM job_events WHERE outreach_id = ?", (thread["id"],))}
    if thread["closed_at"]:
        return "closed", False
    if "referral_submitted" in events:
        return "referral submitted", False
    if "replied" in events:
        return "replied", False
    if "message_sent" in events or thread["messaged_at"]:
        return "messaged", False
    if "accepted" in events or thread["connected_at"]:
        return "connected", False
    if "connection_requested" in events:
        return "waiting for acceptance", True
    if thread["connection_sent_at"]:
        return "invite pending (sent before this tool)", False
    return "not contacted", False


def job_card(conn, job, settings, now) -> dict:
    flags = urgency_flags(job, settings, now)
    policy = policy_for(conn, job["company_key"])
    people, thread_ids = [], []
    for row in conn.execute(
        "SELECT jc.role, jc.reason, o.id, o.closed_at, p.id AS prospect_id, p.name, "
        "p.profile_url, p.connection_sent_at, p.connected_at, p.messaged_at "
        "FROM job_contacts jc JOIN outreach o ON o.id = jc.outreach_id "
        "JOIN prospects p ON p.id = o.prospect_id WHERE jc.job_id = ? "
        "ORDER BY CASE jc.role WHEN 'primary' THEN 0 WHEN 'backup' THEN 1 ELSE 2 END",
        (job["id"],),
    ).fetchall():
        state, waiting = _thread_label(conn, row)
        thread_ids.append(row["id"])
        people.append({"role": row["role"], "name": row["name"], "url": row["profile_url"],
                       "reason": row["reason"], "thread": row["id"], "state": state,
                       "waiting": waiting, "prospect_id": row["prospect_id"]})
    waiting_threads = {p["thread"] for p in people if p["waiting"]}
    marks = ", ".join("?" for _ in thread_ids) or "NULL"
    drafts = []
    for row in conn.execute(
        "SELECT d.id, d.kind, d.body, d.outreach_id, p.name, p.profile_url "
        "FROM drafts d JOIN outreach o ON o.id = d.outreach_id "
        "JOIN prospects p ON p.id = o.prospect_id "
        f"WHERE d.status = 'open' AND o.closed_at IS NULL AND (d.job_id = ? OR d.outreach_id IN ({marks})) "
        "ORDER BY d.id", (job["id"], *thread_ids),
    ).fetchall():
        if row["kind"] == "connection_note" and row["outreach_id"] in waiting_threads:
            continue  # already requested: waiting, not something to send again
        drafts.append({"id": row["id"], "kind": row["kind"], "body": row["body"],
                       "thread": row["outreach_id"], "name": row["name"],
                       "url": row["profile_url"]})
    listed = {p["prospect_id"] for p in people}
    existing = [
        {"name": c["name"], "url": c["profile_url"], "state": c["relationship"]}
        for c in contacts.company_contacts(conn, job["company_key"], include_closed=True)
        if c["relationship"] in ("messaged", "pending") and c["prospect_id"] not in listed
    ]
    duplicate = (get_job(conn, job["possible_duplicate_of"])
                 if job["possible_duplicate_of"] else None)
    links = [] if people else contacts.search_links(job["company"], job["role_family"], settings)
    return {
        "job": job, "reasons": json.loads(job["reasons"] or "[]"), "flags": flags,
        "advice": advice_line(job, flags, policy), "people": people, "drafts": drafts,
        "existing": existing, "duplicate": duplicate, "links": links,
        "priority": job["id"] in set(priority_ids(conn, settings, now)),
        "add_command": (
            f'python cli.py add-contact "NAME" PROFILE_URL --company "{job["company"]}" '
            f"--job {job['id']}" if not people else None),
    }


def render_card(card: dict) -> list[str]:
    job = card["job"]
    lines = ["=" * 72]
    head = f"#{job['id']}  {job['company']} - {job['title']}"
    if job["location"]:
        head += f" ({job['location']})"
    lines.append(("[PRIORITY] " if card["priority"] else "") + head)
    lines.append(f"  {job['url']}")
    fit = f"status {job['status']}, score {job['score']}, eligibility {job['eligibility']}"
    lines.append("  " + fit + ("   <-- CHECK ELIGIBILITY BY HAND" if job["eligibility"] == "unclear" else ""))
    if job["deadline"]:
        lines.append(f"  deadline: {job['deadline']}")
    if card["duplicate"] is not None:
        lines.append(f"  possible duplicate of #{card['duplicate']['id']} "
                     f"({card['duplicate']['source']})")
    for reason in card["reasons"]:
        lines.append(f"    - {reason}")
    if card["advice"]:
        lines.append(f"  ADVICE: {card['advice']}")
    if card["flags"]:
        lines.append("  urgency: " + ", ".join(card["flags"]))
    for person in card["people"]:
        lines.append(f"  {person['role']}: {person['name']} - {person['state']}")
        lines.append(f"      {person['url']}")
        if person["reason"]:
            lines.append(f"      why: {person['reason']}")
    for other in card["existing"]:
        lines.append(f"  existing conversation: {other['name']} ({other['state']}) {other['url']}")
    if card["people"] and all(p["waiting"] for p in card["people"]):
        lines.append("  waiting for acceptance; nothing to send yet")
    for draft in card["drafts"]:
        lines.append(f"  draft #{draft['id']} [{draft['kind']}] for {draft['name']}:")
        lines.extend("      " + part for part in draft["body"].splitlines())
    if not card["people"]:
        lines.append("  nobody known at this company yet. Find someone:")
        for label, url in card["links"]:
            lines.append(f"    {label}: {url}")
        lines.append(f"  then: {card['add_command']}")
    return lines


# --- draft actions -----------------------------------------------------------

def edit_draft(conn, draft_id: int, text: str, settings: dict) -> None:
    text = (text or "").strip()
    if not text:
        raise ValueError("a draft cannot be empty")
    with transaction(conn):
        row = conn.execute("SELECT * FROM drafts WHERE id = ?", (draft_id,)).fetchone()
        if row is None:
            raise ValueError(f"no draft {draft_id}")
        if row["status"] != "open":
            raise ValueError(f"draft {draft_id} is {row['status']}, not open")
        limit = settings.get("connection_note_limit", 300)
        if row["kind"] == "connection_note" and len(text) > limit:
            raise ValueError(f"a connection note is limited to {limit} characters "
                             f"(this one is {len(text)})")
        conn.execute("UPDATE drafts SET body = ?, edited = 1 WHERE id = ?", (text, draft_id))


def log_send(conn, draft: dict, job_id: int, settings, now=None) -> str:
    event = SEND_EVENT[draft["kind"]]
    record_outcome(conn, event, settings, job_id=job_id, outreach_id=draft["thread"], now=now)
    return event


def safe_urls(urls) -> list[str]:
    ok = []
    for url in urls:
        parts = urlsplit(url or "")
        if parts.scheme in ("http", "https") and parts.netloc:
            ok.append(url)
    return ok


def clipboard_command() -> list[str] | None:
    """The clipboard program for this platform, or None when there is none."""
    if sys.platform == "win32":
        return ["clip.exe"]
    if sys.platform == "darwin":
        return ["pbcopy"] if shutil.which("pbcopy") else None
    for command in (["wl-copy"], ["xclip", "-selection", "clipboard"]):
        if shutil.which(command[0]):
            return command
    return None


def editor_command() -> list[str] | None:
    """$VISUAL or $EDITOR when set, else notepad.exe on Windows, else None."""
    for variable in ("VISUAL", "EDITOR"):
        value = os.environ.get(variable, "").strip()
        if value:
            return shlex.split(value) if os.name != "nt" else value.split()
    if sys.platform == "win32":
        return ["notepad.exe"]
    return None


class SystemIO:
    """Keyboard, clipboard, browser and editor for a real terminal."""

    def key(self, prompt: str) -> str:
        sys.stdout.write(prompt)
        sys.stdout.flush()
        try:
            if os.name == "nt":
                import msvcrt
                char = msvcrt.getwch()
                if char == "\x03":
                    raise KeyboardInterrupt
                if char in ("\x00", "\xe0"):
                    msvcrt.getwch()
                    char = ""
            else:
                char = input()[:1]
        finally:
            sys.stdout.write("\n")
        return char.lower()

    def line(self, prompt: str) -> str:
        return input(prompt)

    def copy(self, text: str) -> bool:
        """True when copied; False when no clipboard program exists (caller prints the text)."""
        command = clipboard_command()
        if command is None:
            return False
        data = (b"\xff\xfe" + text.encode("utf-16-le") if command[0] == "clip.exe"
                else text.encode("utf-8"))
        subprocess.run(command, input=data, check=True, timeout=15)
        return True

    def open_urls(self, urls) -> None:
        for url in safe_urls(urls):
            webbrowser.open(url)

    def edit(self, text: str) -> str | None:
        handle, path = tempfile.mkstemp(suffix=".txt", prefix="draft-")
        try:
            with os.fdopen(handle, "w", encoding="utf-8-sig") as file:
                file.write(text)
            try:
                command = editor_command()
                if command is None:
                    raise OSError("no editor available")
                subprocess.run([*command, path], check=True)
                with open(path, encoding="utf-8-sig") as file:
                    return file.read()
            except (OSError, ValueError, subprocess.SubprocessError):
                return self.line("New text (one line, blank to keep): ") or None
        finally:
            try:
                os.remove(path)
            except OSError:
                pass


# --- interactive pass -------------------------------------------------------------

def _record_other(conn, settings, io, out, card, thread, now) -> None:
    out("events: " + ", ".join(f"{i}={name}" for i, name in enumerate(EVENTS, 1)))
    choice = io.line("event (number or name, blank to cancel): ").strip()
    if not choice:
        return
    event = EVENTS[int(choice) - 1] if choice.isdigit() and 0 < int(choice) <= len(EVENTS) else choice
    note = io.line("note (optional): ").strip() or None
    job_id = card["job"]["id"]
    try:
        if event in _JOB_LEVEL_EVENTS or thread is None:
            record_outcome(conn, event, settings, job_id=job_id, note=note, now=now)
        else:
            record_outcome(conn, event, settings, job_id=job_id, outreach_id=thread,
                           note=note, now=now)
        out(f"recorded {event}")
    except ValueError as exc:
        out(f"not recorded: {exc}")


def _act(conn, settings, io, out, card, item, now) -> str:
    """One draft or waiting thread. Returns 'next', 'dismissed' or 'quit'."""
    job = card["job"]
    draft = item if "body" in item else None
    urls = [item["url"], job["url"]]
    keys = ("[c]opy [o]pen [e]dit [s]ent [r]ecord-other [d]ismiss job [n]ext [q]uit" if draft
            else "[o]pen [a]ccepted [r]ecord-other [d]ismiss job [n]ext [q]uit"
            if item["thread"] is not None else "[o]pen [d]ismiss job [n]ext [q]uit")
    while True:
        try:
            key = io.key(f"  {keys} > ")
        except (EOFError, KeyboardInterrupt):
            return "quit"
        if key == "q":
            return "quit"
        if key == "n":
            return "next"
        if key == "o":
            io.open_urls(urls)
        elif key == "c" and draft:
            try:
                if io.copy(draft["body"]) is False:
                    out("  no clipboard program found; copy the draft text below:")
                    for part in draft["body"].splitlines():
                        out("      " + part)
                else:
                    out("  copied to the clipboard")
            except Exception as exc:
                out(f"  copy failed ({type(exc).__name__})")
        elif key == "e" and draft:
            new = io.edit(draft["body"])
            if new and new.strip() and new.strip() != draft["body"]:
                try:
                    edit_draft(conn, draft["id"], new, settings)
                    draft["body"] = new.strip()
                    out("  draft updated")
                except ValueError as exc:
                    out(f"  not saved: {exc}")
        elif key == "s" and draft:
            try:
                out(f"  recorded {log_send(conn, draft, job['id'], settings, now)}")
                return "next"
            except ValueError as exc:
                out(f"  not recorded: {exc}")
        elif key == "a" and not draft and item["thread"] is not None:
            try:
                record_outcome(conn, "accepted", settings, job_id=job["id"],
                               outreach_id=item["thread"], now=now)
                out("  recorded accepted")
                return "next"
            except ValueError as exc:
                out(f"  not recorded: {exc}")
        elif key == "r":
            _record_other(conn, settings, io, out, card, item["thread"], now)
        elif key == "d":
            record_outcome(conn, "dismissed", settings, job_id=job["id"], now=now)
            out("  job dismissed")
            return "dismissed"


def review_jobs(conn, settings, job_id=None, interactive=False, now=None,
                out=emit, io=None) -> int:
    """Print the queue; with interactive=True, walk it once with single-key actions."""
    now = now or datetime.now()
    jobs = queue_order(conn, settings, now, job_id)
    if not jobs:
        out("Nothing to review." if job_id is None else f"No job {job_id}.")
        return 0
    io = io or SystemIO()
    for job in jobs:
        card = job_card(conn, job, settings, now)
        for line in render_card(card):
            out(line)
        if not interactive:
            continue
        items = list(card["drafts"]) + [
            {"thread": p["thread"], "url": p["url"], "name": p["name"]}
            for p in card["people"] if p["waiting"]
        ]
        if not items:
            items = [{"thread": None, "url": job["url"], "name": ""}]
        for item in items:
            outcome = _act(conn, settings, io, out, card, item, now)
            if outcome == "quit":
                return len(jobs)
            if outcome == "dismissed":
                break
    return len(jobs)
