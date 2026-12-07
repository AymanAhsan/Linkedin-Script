"""Orchestration: fetch every source, ingest, queue follow-ups, notify.

`run_sync` takes one non-blocking OS lock next to the database so overlapping
triggers skip instead of queueing. A dry run works on an in-memory copy of the
database and sends nothing.
"""

import contextlib
import json
import os
from dataclasses import replace
from datetime import datetime
from pathlib import Path

from . import notify, store
from .filters import evaluate
from .outreach import prepare_job, queue_due_follow_ups
from .sources.base import parse_deadline
from .sources.greenhouse import GreenhouseSource, SourceError
from .store import get_job, save_assessment, transaction, upsert_job

FORCED_MARK = "Accepted for review by the user (forced)"


def ingest(conn, posting, settings, now=None) -> tuple[int, bool]:
    """upsert_job -> evaluate -> save_assessment -> prepare_job when accepted.

    Returns (job_id, is_new). Safe to repeat: a second pass finds the same job,
    re-assesses it and prepares nothing new. A job the user forced into review
    keeps that decision.
    """
    if not posting.deadline:
        stated = parse_deadline(posting.description)
        if stated:
            posting = replace(posting, deadline=stated)
    job_id, is_new = upsert_job(conn, posting, settings.get("company_aliases"), now)

    # Assess what is stored, not the latest sighting: an email alert repeating a
    # posting has no description, but an earlier sighting may.
    row = get_job(conn, job_id)
    if FORCED_MARK in (row["reasons"] or ""):
        return job_id, is_new
    stored = replace(
        posting,
        company=row["company"], title=row["title"], location=row["location"],
        description=row["description"], deadline=row["deadline"],
        posted_at=row["posted_at"],
    )
    result = evaluate(stored, settings, now)
    save_assessment(conn, job_id, result)
    if result.accepted:
        prepare_job(conn, job_id, settings, now)
    return job_id, is_new


def force_review(conn, job_id: int, settings: dict, now=None) -> bool:
    """Accept a rejected job as 'review' and keep it there. True if it changed."""
    with transaction(conn):
        row = get_job(conn, job_id)
        if row is None or row["status"] != "rejected":
            return False
        reasons = json.loads(row["reasons"] or "[]") + [FORCED_MARK]
        conn.execute("UPDATE jobs SET status = 'review', reasons = ? WHERE id = ?",
                     (json.dumps(reasons), job_id))
    prepare_job(conn, job_id, settings, now)
    return True


# --- lock ---------------------------------------------------------------------

def lock_path(db_path) -> Path:
    return Path(str(db_path) + ".sync.lock")


def _try_lock(fd: int) -> bool:
    os.lseek(fd, 0, os.SEEK_SET)
    try:
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return False
    return True


def _unlock(fd: int) -> None:
    os.lseek(fd, 0, os.SEEK_SET)
    try:
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(fd, fcntl.LOCK_UN)
    except OSError:
        pass


def sync_lock(db_path):
    return file_lock(lock_path(db_path))


@contextlib.contextmanager
def file_lock(path):
    """Yield True when this process holds the lock, False when another does.

    The OS drops the lock if the process dies, so a crash never wedges it.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT)
    try:
        held = _try_lock(fd)
        try:
            yield held
        finally:
            if held:
                _unlock(fd)
    finally:
        os.close(fd)


# --- sources ------------------------------------------------------------------

class _BadSource:
    """A configured source that could not be built; fetch fails, the rest go on."""

    def __init__(self, name):
        self.name = name

    def fetch(self):
        raise SourceError("bad source config")


def build_sources(settings: dict, only: str | None = None, eml_dir=None,
                  dry_run: bool = False) -> tuple[list, list[str]]:
    """Sources from settings. Returns (sources, skipped names)."""
    from .sources.gmail import EmlDirSource, GmailSource
    from .sources.lever import LeverSource

    found, skipped = [], []
    if eml_dir:
        found.append(EmlDirSource(eml_dir))
    else:
        config = settings.get("sources", {})
        for index, entry in enumerate(config.get("greenhouse", [])):
            try:
                found.append(GreenhouseSource(entry["company"], entry["board"]))
            except (KeyError, TypeError):
                found.append(_BadSource(f"greenhouse:#{index}"))
        for index, entry in enumerate(config.get("lever", [])):
            try:
                found.append(LeverSource(entry["company"], entry["site"],
                                         eu=bool(entry.get("eu", False))))
            except (KeyError, TypeError, AttributeError):
                found.append(_BadSource(f"lever:#{index}"))
        gmail = config.get("gmail") or {}
        if gmail.get("enabled"):
            if dry_run:
                skipped.append("gmail")  # refreshing its token would write to disk
            else:
                found.append(GmailSource(gmail))
    if only:
        found = [s for s in found if _matches(s.name, only)]
        skipped = [n for n in skipped if _matches(n, only)]
        if not found and not skipped:
            raise ValueError(f"no configured source matches '{only}'")
    return found, skipped


def _matches(name: str, only: str) -> bool:
    name, only = name.casefold(), only.casefold()
    return name == only or name.split(":")[0] == only


def describe_error(exc: BaseException) -> str:
    """Error class, plus the message only for SourceError (a status or class name)."""
    if isinstance(exc, SourceError):
        return f"{type(exc).__name__}: {exc}"
    return type(exc).__name__


# --- the run ------------------------------------------------------------------

def _record_run(conn, entry: dict, now) -> None:
    with transaction(conn):
        conn.execute(
            "INSERT INTO source_runs (source, ran_at, ok, fetched, new_jobs, error) "
            "VALUES (?,?,?,?,?,?)",
            (entry["name"], store.now_iso(now), int(entry["ok"]), entry["fetched"],
             entry["new"], entry["error"]),
        )


def _count(conn, table: str) -> int:
    return conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]


def _run(conn, settings, sources, skipped, send, now, dry_run, emit) -> dict:
    result = {"status": "ok", "dry_run": dry_run, "sources": [], "new_jobs": [],
              "skipped_sources": list(skipped), "follow_ups": [], "drafts_created": 0,
              "notified": 0, "notify_failed": 0, "would_notify": []}
    watch = {name.casefold() for name in settings.get("watchlist", [])}

    def rank(item) -> int:
        company = getattr(item, "company", None) or getattr(item, "name", "")
        return 0 if str(company).casefold() in watch else 1

    drafts_before = _count(conn, "drafts")
    for source in sorted(sources, key=rank):
        entry = {"name": source.name, "ok": True, "fetched": 0, "new": 0,
                 "failed_postings": 0, "error": None}
        try:
            postings = list(source.fetch())
        except Exception as exc:  # isolated: one source never stops the rest
            entry["ok"], entry["error"] = False, describe_error(exc)
        else:
            entry["fetched"] = len(postings)
            postings.sort(key=lambda p: 0 if str(getattr(p, "company", "")).casefold() in watch else 1)
            for posting in postings:
                try:
                    job_id, is_new = ingest(conn, posting, settings, now)
                except Exception:  # one bad posting never fails its source
                    entry["failed_postings"] += 1
                    if conn.in_transaction:
                        conn.rollback()
                    continue
                if is_new:
                    entry["new"] += 1
                    result["new_jobs"].append(job_id)
        try:
            _record_run(conn, entry, now)
        except Exception:
            if conn.in_transaction:
                conn.rollback()
        result["sources"].append(entry)
        emit(f"source {entry['name']}: "
             + (f"fetched {entry['fetched']}, {entry['new']} new job(s)"
                + (f", {entry['failed_postings']} unreadable" if entry["failed_postings"] else "")
                if entry["ok"] else f"failed ({entry['error']})"))

    try:
        result["follow_ups"] = queue_due_follow_ups(conn, settings, now)
    except Exception as exc:
        result["follow_up_error"] = type(exc).__name__
    result["drafts_created"] = _count(conn, "drafts") - drafts_before

    if dry_run:
        def collect(title, body):
            result["would_notify"].append(title)
            emit(f"would notify: {title}")
        sender = collect
        for job_id in result["new_jobs"]:
            row = get_job(conn, job_id)
            if row["status"] == "rejected":
                continue
            emit(f"would add job #{job_id}: {row['company']} - {row['title']} "
                 f"[{row['status']}, score {row['score']}]")
    else:
        sender = send
    try:
        detail = notify.notify_new_jobs_detailed(conn, settings, sender, now)
        result["notified"] = detail["sent"]
        result["notify_failed"] = detail["failed"]
        result["notified_ids"] = detail["ids"]
        result["notify_disabled"] = detail.get("disabled", False)
        if result["notify_disabled"]:
            emit("notifications are off: no notifier for this platform "
                 "(set notify.backend in jobs_config.json)")
        if detail["failed"]:
            emit("a notification could not be sent; it will be retried next run")
    except Exception as exc:
        result["notify_error"] = type(exc).__name__
    return result


def run_sync(settings, db_path=None, sources=None, dry_run=False, send=None, now=None,
             *, only=None, eml_dir=None, out=None) -> dict:
    """Fetch, ingest, queue follow-ups, notify. Returns a dict of counts and ids.

    `sources` replaces the configured ones (tests). `only` limits by source name
    or kind ("greenhouse" or "greenhouse:acme"). `out(line)` receives progress.
    A dry run reads the database read-only into memory, writes nothing to disk,
    takes no lock and never calls `send`.
    """
    emit = out or (lambda *_: None)
    now = now or datetime.now()
    path = Path(db_path or store.DEFAULT_DB)
    skipped: list[str] = []
    if sources is None:
        sources, skipped = build_sources(settings, only, eml_dir, dry_run)
    elif only:
        sources = [s for s in sources if _matches(s.name, only)]

    if dry_run:
        conn = store.connect_copy(path)
        try:
            return _run(conn, settings, sources, skipped, None, now, True, emit)
        finally:
            conn.close()

    with sync_lock(path) as held:
        if not held:
            emit("another sync is running; skipping")
            return {"status": "skipped", "reason": "locked", "dry_run": False}
        conn = store.connect(path)
        try:
            return _run(conn, settings, sources, skipped, send, now, False, emit)
        finally:
            conn.close()
