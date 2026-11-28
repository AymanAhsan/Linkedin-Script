"""SQLite schema, migration and job deduplication.

The migration is additive: new tables plus one nullable column on `prospects`.
Existing rows, statuses and timestamps are never rewritten.
"""

import contextlib
import json
import re
import sqlite3
from datetime import datetime
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import db as legacy_db

from .models import JobPosting, company_key, normalize_text

DEFAULT_DB = Path(__file__).resolve().parent.parent / "state.db"
SCHEMA_VERSION = 1

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    id             INTEGER PRIMARY KEY,
    source         TEXT NOT NULL,
    company        TEXT NOT NULL,
    company_key    TEXT NOT NULL,
    title          TEXT NOT NULL,
    location       TEXT NOT NULL DEFAULT '',
    url            TEXT NOT NULL,
    requisition_id TEXT,
    description    TEXT NOT NULL DEFAULT '',
    posted_at      TEXT,
    deadline       TEXT,
    first_seen_at  TEXT NOT NULL,
    last_seen_at   TEXT NOT NULL,
    status         TEXT NOT NULL DEFAULT 'new',
    eligibility    TEXT NOT NULL DEFAULT 'unclear',
    role_family    TEXT,
    level          TEXT,
    score          INTEGER NOT NULL DEFAULT 0,
    reasons        TEXT NOT NULL DEFAULT '[]',
    possible_duplicate_of INTEGER REFERENCES jobs(id)
);
-- Every identifier a posting has ever been seen under.
CREATE TABLE IF NOT EXISTS job_keys (
    key    TEXT PRIMARY KEY,
    job_id INTEGER NOT NULL REFERENCES jobs(id)
);
-- What we know about a prospect's employer and relationship.
CREATE TABLE IF NOT EXISTS contact_facts (
    id          INTEGER PRIMARY KEY,
    prospect_id INTEGER NOT NULL REFERENCES prospects(id),
    company_key TEXT NOT NULL,
    company     TEXT NOT NULL,
    source      TEXT NOT NULL,              -- 'user' | 'headline' | 'search'
    verified    INTEGER NOT NULL DEFAULT 0, -- only the user can set this
    kind        TEXT,                       -- 'engineer' | 'recruiter' | NULL
    ccny        INTEGER NOT NULL DEFAULT 0,
    mutual      TEXT,                       -- a mutual connection the user named
    team        TEXT,
    UNIQUE (prospect_id, company_key)
);
-- One outreach thread per person per employer, shared by all its openings.
CREATE TABLE IF NOT EXISTS outreach (
    id          INTEGER PRIMARY KEY,
    prospect_id INTEGER NOT NULL REFERENCES prospects(id),
    company_key TEXT NOT NULL,
    created_at  TEXT NOT NULL,
    claimed_from_status TEXT,              -- prospects.status before we claimed it
    follow_up_due TEXT,                    -- ISO date
    closed_at   TEXT,
    closed_reason TEXT,
    UNIQUE (prospect_id, company_key)
);
CREATE TABLE IF NOT EXISTS job_contacts (
    job_id      INTEGER NOT NULL REFERENCES jobs(id),
    outreach_id INTEGER NOT NULL REFERENCES outreach(id),
    role        TEXT NOT NULL,             -- primary | backup | recruiter
    reason      TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (job_id, outreach_id)
);
CREATE TABLE IF NOT EXISTS drafts (
    id          INTEGER PRIMARY KEY,
    outreach_id INTEGER NOT NULL REFERENCES outreach(id),
    job_id      INTEGER NOT NULL REFERENCES jobs(id),
    kind        TEXT NOT NULL,
    body        TEXT NOT NULL,
    status      TEXT NOT NULL DEFAULT 'open',
    edited      INTEGER NOT NULL DEFAULT 0,
    created_at  TEXT NOT NULL,
    sent_at     TEXT
);
-- At most one live draft of a kind per thread, and one follow-up ever.
CREATE UNIQUE INDEX IF NOT EXISTS drafts_one_open
    ON drafts (outreach_id, kind) WHERE status = 'open';
CREATE UNIQUE INDEX IF NOT EXISTS drafts_one_follow_up
    ON drafts (outreach_id) WHERE kind = 'follow_up';
CREATE TABLE IF NOT EXISTS job_events (
    id          INTEGER PRIMARY KEY,
    job_id      INTEGER REFERENCES jobs(id),
    outreach_id INTEGER REFERENCES outreach(id),
    event       TEXT NOT NULL,
    at          TEXT NOT NULL,
    note        TEXT
);
CREATE TABLE IF NOT EXISTS notifications (
    job_id  INTEGER NOT NULL REFERENCES jobs(id),
    kind    TEXT NOT NULL,
    sent_at TEXT NOT NULL,
    PRIMARY KEY (job_id, kind)
);
CREATE TABLE IF NOT EXISTS company_policies (
    company_key TEXT PRIMARY KEY,
    company     TEXT NOT NULL,
    referral_before_application INTEGER NOT NULL,
    evidence    TEXT NOT NULL,             -- how the user verified it
    verified_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS source_runs (
    id       INTEGER PRIMARY KEY,
    source   TEXT NOT NULL,
    ran_at   TEXT NOT NULL,
    ok       INTEGER NOT NULL,
    fetched  INTEGER NOT NULL DEFAULT 0,
    new_jobs INTEGER NOT NULL DEFAULT 0,
    error    TEXT                          -- error class / HTTP status only
);
"""


def now_iso(now: datetime | None = None) -> str:
    return (now or datetime.now()).isoformat(timespec="seconds")


def connect(path=None) -> sqlite3.Connection:
    """Open the database, migrating it if needed."""
    path = str(path or DEFAULT_DB)
    conn = legacy_db.get_conn(path)  # creates prospects and the owner column
    conn.execute("PRAGMA busy_timeout = 30000")
    if conn.execute("PRAGMA user_version").fetchone()[0] < SCHEMA_VERSION:
        conn.executescript(
            "BEGIN IMMEDIATE;" + SCHEMA + f"PRAGMA user_version = {SCHEMA_VERSION}; COMMIT;"
        )
    return conn


def readonly_uri(path) -> str:
    """A mode=ro URI for `path`; as_uri() escapes spaces in the profile path."""
    return Path(path).resolve().as_uri() + "?mode=ro"


def connect_copy(path=None) -> sqlite3.Connection:
    """An in-memory, migrated copy of the database for a dry run.

    `connect` migrates the file it opens (and may write a .pre-jobs.bak), so the
    real path is only ever opened read-only here. A missing file gives an empty copy.
    """
    path = Path(path or DEFAULT_DB)
    mem = sqlite3.connect(":memory:")
    mem.row_factory = sqlite3.Row
    if path.exists():
        source = sqlite3.connect(readonly_uri(path), uri=True, timeout=10)
        try:
            source.backup(mem)
        finally:
            source.close()
    mem.executescript(legacy_db.SCHEMA)
    legacy_db._ensure_owner_column(mem, ":memory:")
    if mem.execute("PRAGMA user_version").fetchone()[0] < SCHEMA_VERSION:
        mem.executescript(
            "BEGIN IMMEDIATE;" + SCHEMA + f"PRAGMA user_version = {SCHEMA_VERSION}; COMMIT;"
        )
    return mem


@contextlib.contextmanager
def transaction(conn):
    """Take the write lock up front so overlapping runs serialize cleanly."""
    if conn.in_transaction:
        yield conn
        return
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except BaseException:
        conn.rollback()
        raise
    else:
        conn.commit()


_TRACKING_PARAMS = re.compile(
    r"^(utm_.*|trk.*|ref|refid|src|source|gh_src|lever-source.*|lever-origin|"
    r"trackingid|midtoken|midsig|eid|otptoken|lipi|li_.*)$",
    re.IGNORECASE,
)


def canonical_url(url: str) -> str:
    """Strip tracking noise so the same posting compares equal across sources."""
    parts = urlsplit((url or "").strip())
    host = parts.netloc.casefold()
    path = parts.path.rstrip("/")
    if host.endswith("linkedin.com"):
        match = re.search(r"/jobs/view/(?:[^/]*?-)?(\d{6,})", path)
        job_id = match.group(1) if match else dict(parse_qsl(parts.query)).get("currentJobId")
        if job_id:
            return f"https://www.linkedin.com/jobs/view/{job_id}"
    if host.endswith("lever.co"):
        path = re.sub(r"/apply$", "", path)
        return f"https://{host}{path}"
    if host.endswith("greenhouse.io"):
        match = re.search(r"^/([^/]+)/jobs/(\d+)", path)
        if match:
            return f"https://boards.greenhouse.io/{match[1].casefold()}/jobs/{match[2]}"
    query = urlencode(
        sorted((k, v) for k, v in parse_qsl(parts.query) if not _TRACKING_PARAMS.match(k))
    )
    return urlunsplit(("https", host, path, query, ""))


def job_keys(job: JobPosting, aliases: dict | None = None) -> list[str]:
    """Reliable identifiers only. Employer plus title is deliberately not one."""
    keys = [f"url:{canonical_url(job.url)}"]
    if job.external_id:
        keys.append(f"{job.source}:{company_key(job.company, aliases)}:{job.external_id}")
    requisition = normalize_text(job.requisition_id)
    # Boards reuse one requisition across locations and use filler values, so
    # the title and location stay part of the identity.
    if requisition and any(c.isdigit() for c in requisition):
        keys.append(
            "req:" + ":".join((
                company_key(job.company, aliases), requisition,
                normalize_text(job.title), normalize_text(job.location),
            ))
        )
    return keys


def upsert_job(conn, job: JobPosting, aliases: dict | None = None,
               now: datetime | None = None) -> tuple[int, bool]:
    """Insert or refresh a posting. Returns (job_id, is_new).

    A repeat sighting fills blanks (an email alert has no description) but never
    overwrites first_seen_at or the user's status.
    """
    stamp = now_iso(now)
    keys = job_keys(job, aliases)
    key_of_company = company_key(job.company, aliases)
    with transaction(conn):
        marks = ", ".join("?" for _ in keys)
        hit = conn.execute(
            f"SELECT job_id FROM job_keys WHERE key IN ({marks}) ORDER BY job_id LIMIT 1", keys
        ).fetchone()
        if hit:
            job_id, is_new = hit["job_id"], False
            conn.execute(
                "UPDATE jobs SET last_seen_at = ?, "
                "description = CASE WHEN length(?) > length(description) THEN ? ELSE description END, "
                "location = COALESCE(NULLIF(location, ''), ?), "
                "requisition_id = COALESCE(requisition_id, ?), "
                "posted_at = COALESCE(posted_at, ?), "
                "deadline = COALESCE(?, deadline) WHERE id = ?",
                (stamp, job.description, job.description, job.location,
                 job.requisition_id, job.posted_at, job.deadline, job_id),
            )
        else:
            twin = conn.execute(
                "SELECT id FROM jobs WHERE company_key = ? AND lower(title) = lower(?) "
                "AND lower(location) = lower(?) AND source != ? ORDER BY id LIMIT 1",
                (key_of_company, job.title, job.location, job.source),
            ).fetchone()
            job_id = conn.execute(
                "INSERT INTO jobs (source, company, company_key, title, location, url, "
                "requisition_id, description, posted_at, deadline, first_seen_at, "
                "last_seen_at, possible_duplicate_of) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (job.source, job.company, key_of_company, job.title, job.location,
                 canonical_url(job.url), job.requisition_id, job.description,
                 job.posted_at, job.deadline, stamp, stamp, twin["id"] if twin else None),
            ).lastrowid
            is_new = True
        conn.executemany(
            "INSERT OR IGNORE INTO job_keys (key, job_id) VALUES (?, ?)",
            [(key, job_id) for key in keys],
        )
    return job_id, is_new


def save_assessment(conn, job_id: int, result) -> None:
    """Store a FilterResult. Status only moves while the user hasn't acted."""
    status = "rejected" if not result.accepted else (
        "review" if result.eligibility == "unclear" else "new"
    )
    with transaction(conn):
        conn.execute(
            "UPDATE jobs SET eligibility = ?, role_family = ?, level = ?, score = ?, "
            "reasons = ?, status = CASE WHEN status IN ('new','review','rejected') "
            "THEN ? ELSE status END WHERE id = ?",
            (result.eligibility, result.role_family, result.level, result.score,
             json.dumps(result.reasons), status, job_id),
        )


def get_job(conn, job_id: int):
    return conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
