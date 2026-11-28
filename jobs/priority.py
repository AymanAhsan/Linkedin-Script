"""Priority rules shared by the review queue, notifications and the rotation.

Everything here is cheap to import: the scheduler's rotation imports only this
module (and `jobs.settings`) to ask whether it should yield.
"""

import sqlite3
from datetime import date, datetime, timedelta
from pathlib import Path

_UNTOUCHED_SQL = (
    "status IN ('new', 'review') AND score >= :high AND first_seen_at >= :cutoff "
    "AND NOT EXISTS (SELECT 1 FROM job_events e WHERE e.job_id = jobs.id)"
)


def priority_ids(conn, settings: dict, now: datetime | None = None) -> list[int]:
    """Accepted high-fit jobs, first seen inside the window, with nothing recorded."""
    now = now or datetime.now()
    cutoff = (now - timedelta(days=settings.get("priority_window_days", 3)))
    rows = conn.execute(
        f"SELECT id FROM jobs WHERE {_UNTOUCHED_SQL} ORDER BY id",
        {"high": settings.get("high_fit_score", 70),
         "cutoff": cutoff.isoformat(timespec="seconds")},
    ).fetchall()
    return [row[0] for row in rows]


def rotation_should_yield(db_path, settings: dict, now: datetime | None = None) -> list[int]:
    """Ids of new high-fit openings the broad rotation should make way for.

    Read-only: the database is opened with mode=ro, never migrated, and any
    problem (missing file, missing tables, locked) means "do not yield".
    """
    if not settings.get("pause_rotation_for_new_openings", True):
        return []
    try:
        uri = Path(db_path).resolve().as_uri() + "?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=5)
    except (sqlite3.Error, OSError, ValueError):
        return []
    try:
        tables = {row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'")}
        if not {"jobs", "job_events"} <= tables:
            return []
        return priority_ids(conn, settings, now)
    except sqlite3.Error:
        return []
    finally:
        conn.close()


# --- urgency and advice ------------------------------------------------------

def parse_dt(value) -> datetime | None:
    try:
        stamp = datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None
    return stamp.replace(tzinfo=None)


def deadline_days(job, now: datetime) -> int | None:
    try:
        return (date.fromisoformat(str(job["deadline"])[:10]) - now.date()).days
    except (TypeError, ValueError):
        return None


def urgency_flags(job, settings: dict, now: datetime) -> list[str]:
    urgency = settings.get("urgency", {})
    flags = []
    days = deadline_days(job, now)
    if days is not None:
        if days < 0:
            flags.append("deadline has passed")
        elif days <= urgency.get("near_deadline_days", 7):
            flags.append(f"deadline in {days} day(s)")
    seen = parse_dt(job["posted_at"]) or parse_dt(job["first_seen_at"])
    if seen and 0 <= (now - seen).days <= urgency.get("fresh_posting_days", 3):
        flags.append("fresh posting")
    fast = {name.casefold() for name in urgency.get("fast_moving_companies", [])}
    if job["company"].casefold() in fast:
        flags.append("fast-moving company")
    return flags


def policy_for(conn, ck: str):
    return conn.execute(
        "SELECT * FROM company_policies WHERE company_key = ?", (ck,)
    ).fetchone()


def advice_line(job, flags: list[str], policy) -> str | None:
    """Only a verified policy is ever asserted."""
    if policy is not None and policy["referral_before_application"]:
        return "Get the referral before applying (verified policy)"
    if any(flag != "deadline has passed" for flag in flags):
        return "Apply now; keep the referral request going"
    return None
