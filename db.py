import sqlite3
from datetime import datetime, timedelta
from pathlib import Path

import config

PROSPECT_STATUSES = (
    "queued",
    "connection_sent",
    "connected",
    "messaged",
    "replied",
    # Added by hand through the job workflow; no automated flow ever selects it.
    "manual",
)

# Create a table to store the state

SCHEMA = """
CREATE TABLE IF NOT EXISTS prospects (
    id           INTEGER PRIMARY KEY,
    name         TEXT NOT NULL,
    profile_url  TEXT NOT NULL UNIQUE,
    company      TEXT,
    title        TEXT,
    status       TEXT NOT NULL DEFAULT 'queued',
    connection_sent_at TEXT,
    connected_at TEXT,
    messaged_at  TEXT,
    outreach_owner TEXT
);
-- People who must never be searched up or queued again.
CREATE TABLE IF NOT EXISTS blacklist (
    profile_url TEXT PRIMARY KEY COLLATE NOCASE,  -- stored without a trailing slash
    name        TEXT,
    reason      TEXT NOT NULL,
    added_at    TEXT NOT NULL
);
"""

# Prospects the job workflow drafts outreach for. The user sends those by hand,
# so every automated selector below has to skip them.
_NOT_MANUAL = "COALESCE(outreach_owner, '') != 'jobs'"
# People job-sequence found. The automated flows keep them, and the job workflow
# leaves them alone until their follow-up message has gone out.
SEQUENCE_OWNER = "sequence"


def keep_automatic(conn, profile_urls):
    """Mark unowned prospects as belonging to job-sequence. The caller commits."""
    conn.executemany(
        "UPDATE prospects SET outreach_owner = ? WHERE outreach_owner IS NULL "
        "AND rtrim(profile_url, '/') = rtrim(?, '/') COLLATE NOCASE",
        [(SEQUENCE_OWNER, url) for url in profile_urls],
    )


def _ensure_owner_column(conn, path):
    """Additive migration for databases created before the job workflow."""
    def missing():
        return "outreach_owner" not in {
            row[1] for row in conn.execute("PRAGMA table_info(prospects)")
        }

    if not missing():
        return
    if path != ":memory:" and conn.execute("SELECT 1 FROM prospects LIMIT 1").fetchone():
        backup = sqlite3.connect(f"{path}.pre-jobs.bak")
        try:
            if not backup.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone():
                conn.backup(backup)
        finally:
            backup.close()
    try:
        conn.execute("ALTER TABLE prospects ADD COLUMN outreach_owner TEXT")
        conn.commit()
    except sqlite3.OperationalError:
        if missing():  # anything but another process winning the race
            raise

def get_conn(path=None):
    """Open (and create) the queue database; None means the configured default."""
    if path is None:
        path = config.default_state_db()
    conn = sqlite3.connect(path, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    _ensure_owner_column(conn, str(path))
    return conn

def is_blacklisted(conn, profile_url):
    return conn.execute(
        "SELECT 1 FROM blacklist WHERE profile_url = rtrim(?, '/')", (profile_url,)
    ).fetchone() is not None


def blacklisted_keys(path=None):
    """profile_key() of everyone blacklisted. Never creates or writes the file."""
    if path is None:
        path = config.default_state_db()
    if not Path(path).exists():
        return set()
    uri = f"{Path(path).resolve().as_uri()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=10)
    try:
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'blacklist'").fetchone():
            return set()
        return {profile_key(row[0]) for row in conn.execute("SELECT profile_url FROM blacklist")}
    finally:
        conn.close()


def profile_key(profile_url):
    return profile_url.rstrip("/").lower()


def blacklist_prospect(conn, prospect_id, reason="email_required"):
    """Move a prospect to the blacklist, dropping any job outreach for them.

    The caller commits.
    """
    person = conn.execute(
        "SELECT name, profile_url FROM prospects WHERE id = ?", (prospect_id,)
    ).fetchone()
    if person is None:
        return
    conn.execute(
        "INSERT OR IGNORE INTO blacklist (profile_url, name, reason, added_at) "
        "VALUES (rtrim(?, '/'), ?, ?, ?)",
        (person["profile_url"], person["name"], reason, datetime.now().isoformat()),
    )
    # The job tables only exist once a job command has run.
    if conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'outreach'").fetchone():
        threads = "SELECT id FROM outreach WHERE prospect_id = ?"
        for table in ("job_events", "drafts", "job_contacts"):
            conn.execute(f"DELETE FROM {table} WHERE outreach_id IN ({threads})", (prospect_id,))
        for table in ("outreach", "contact_facts"):
            conn.execute(f"DELETE FROM {table} WHERE prospect_id = ?", (prospect_id,))
    conn.execute("DELETE FROM prospects WHERE id = ?", (prospect_id,))


def add_prospect(conn, name, profile_url, company=None, title=None):
    if is_blacklisted(conn, profile_url):
        return
    conn.execute(
        "INSERT OR IGNORE INTO prospects (name, profile_url, company, title) VALUES (?, ?, ?, ?)",
        (name, profile_url, company, title)
    )
    conn.commit()


def add_prospects(conn, prospects):
    """Insert multiple prospects in one transaction."""
    prospects = [p for p in prospects if not is_blacklisted(conn, p[1])]
    print(f"Adding {len(prospects)} prospects to the database...")
    conn.executemany(
        "INSERT OR IGNORE INTO prospects (name, profile_url, company, title) "
        "VALUES (?, ?, ?, ?)",
        prospects,
    )
    conn.commit()


def list_prospects(conn, statuses=None):
    """Return prospects, optionally limited to one or more lifecycle statuses."""
    query = (
        "SELECT id, name, profile_url, company, title, status, "
        "connection_sent_at, connected_at, messaged_at FROM prospects"
    )
    parameters = []

    if statuses:
        placeholders = ", ".join("?" for _ in statuses)
        query += f" WHERE status IN ({placeholders})"
        parameters.extend(statuses)

    query += " ORDER BY id"
    return conn.execute(query, parameters).fetchall()


def remaining_connection_budget(conn, daily_limit, now=None):
    """Count the connection requests still available today."""
    now = now or datetime.now()
    start_of_today = now.replace(hour=0, minute=0, second=0, microsecond=0)

    sent_today = conn.execute(
        "SELECT COUNT(*) FROM prospects WHERE connection_sent_at >= ?",
        (start_of_today.isoformat(),),
    ).fetchone()[0]

    return max(0, daily_limit - sent_today)


def select_prospects_to_connect(conn, daily_limit, now=None):
    """Return queued prospects, oldest first, up to today's remaining cap."""
    remaining = remaining_connection_budget(conn, daily_limit, now)
    if remaining <= 0:
        return []
    return conn.execute(
        "SELECT id, profile_url FROM prospects "
        f"WHERE status = 'queued' AND {_NOT_MANUAL} "
        "ORDER BY id LIMIT ?",
        (remaining,),
    ).fetchall()


def connection_lock(db_path=None):
    """Serialize invite runs that share a daily connection budget."""
    from jobs.sync import file_lock

    if db_path is None:
        db_path = config.default_state_db()

    return file_lock(Path(f"{db_path}.invites.lock"))


async def find_queued_prospects(db_path=None):
    """Send invites for the general prospect queue."""
    with connection_lock(db_path) as held:
        if not held:
            print("Another connection-request run is active.")
            return
        await _send_queued_connections(db_path)


async def _send_queued_connections(db_path=None):
    # Imported here: cli and browser_actions import this module at load time.
    from playwright.async_api import async_playwright
    import browser_actions
    from cli import load_config

    settings = load_config()
    conn = get_conn(path=db_path)
    daily_limit = config.daily_connection_limit(settings)

    try:
        rows = select_prospects_to_connect(conn, daily_limit)
    finally:
        conn.close()
    if not rows:
        print(f"Nothing to send: daily limit of {daily_limit} reached or queue empty.")
        return

    # sqlite3.Row has no .get(), which connect_users relies on.
    users = [dict(row) for row in rows]

    async with async_playwright() as playwright:
        browser, context = await browser_actions.launch(playwright)
        try:
            page = await context.new_page()
            await browser_actions.assert_logged_in(page)
            await browser_actions.connect_users(page, users, db_path=db_path)
        finally:
            await browser.close()

def mark_connection_sent(prospect_id, db_path=None):
    """Record that an invite was just sent; does not mean it was accepted."""
    now = datetime.now().isoformat()
    conn = get_conn(path=db_path)
    conn.execute(
        "UPDATE prospects SET status = 'connection_sent', connection_sent_at = ? WHERE id = ?",
        (now, prospect_id)
    )
    conn.commit()
    conn.close()


def mark_email_required(prospect_id, db_path=None):
    """Blacklist a prospect who cannot be invited without their email address."""
    conn = get_conn(path=db_path)
    try:
        with conn:
            blacklist_prospect(conn, prospect_id)
    finally:
        conn.close()


def mark_connected(prospect_id, db_path=None):
    """Record that `check-replies` confirmed a pending invite was accepted."""
    now = datetime.now().isoformat()
    conn = get_conn(path=db_path)
    conn.execute(
        "UPDATE prospects SET status = 'connected', connected_at = ? WHERE id = ?",
        (now, prospect_id)
    )
    conn.commit()
    conn.close()


def mark_not_connected_pending(prospect_id, db_path=None):
    """Demote a row wrongly marked connected whose invite is still pending.

    Back to 'connection_sent' so `check-replies` re-verifies it. Keeps any
    existing connection_sent_at, else falls back to the old connected_at, else now.
    """
    now = datetime.now().isoformat()
    conn = get_conn(path=db_path)
    conn.execute(
        "UPDATE prospects SET status = 'connection_sent', "
        "connection_sent_at = COALESCE(connection_sent_at, connected_at, ?), "
        "connected_at = NULL WHERE id = ?",
        (now, prospect_id)
    )
    conn.commit()
    conn.close()


def mark_not_connected_requeue(prospect_id, db_path=None):
    """Demote a row wrongly marked connected with no invite sent: back to the queue."""
    conn = get_conn(path=db_path)
    conn.execute(
        "UPDATE prospects SET status = 'queued', connected_at = NULL WHERE id = ?",
        (prospect_id,)
    )
    conn.commit()
    conn.close()


def select_pending_connections(conn):
    """Prospects whose invite was sent but not yet confirmed accepted.

    Oldest send first, since that date is the boundary `check-replies` scans
    the connections page down to.
    """
    return conn.execute(
        "SELECT id, name, profile_url, connection_sent_at, outreach_owner FROM prospects "
        "WHERE status = 'connection_sent' "
        "ORDER BY connection_sent_at ASC"
    ).fetchall()


async def check_replies(db_path=None):
    """Promote 'connection_sent' prospects to 'connected' once LinkedIn confirms.

    Walks the connections page (sorted "Recently added" by LinkedIn) and
    matches against prospects awaiting confirmation, by vanity name. Stops
    scanning once every card is older than the oldest pending invite's send
    date -- nothing further down the list can be a match.
    """
    # Imported here: cli and browser_actions import this module at load time.
    from playwright.async_api import async_playwright
    import browser_actions

    if db_path is None:
        db_path = config.default_state_db()
    conn = get_conn(path=db_path)
    try:
        pending = select_pending_connections(conn)
    finally:
        conn.close()
    if not pending:
        print("Nothing pending: no prospects with status='connection_sent'.")
        return

    by_vanity = {}
    for row in pending:
        vanity = browser_actions._vanity_name(row["profile_url"])
        if vanity:
            by_vanity[vanity] = row

    oldest_sent = min(
        datetime.fromisoformat(row["connection_sent_at"]).date() for row in pending
    )

    async with async_playwright() as playwright:
        browser, context = await browser_actions.launch(playwright)
        try:
            page = await context.new_page()
            await browser_actions.assert_logged_in(page)
            connections = await browser_actions.get_connections(
                page, stop_before=oldest_sent
            )
        finally:
            await browser.close()

    matched = 0
    for vanity, row in by_vanity.items():
        if vanity in connections:
            if row["outreach_owner"] == "jobs":
                from jobs.outreach import record_confirmed_job_invites

                record_confirmed_job_invites(db_path, row["id"])
            mark_connected(row["id"], db_path=db_path)
            matched += 1
            print(f"Connected: {row['name']} ({vanity})")

    print(f"{matched} of {len(pending)} pending invites confirmed connected.")

def add_first_degree_prospects(conn, people):
    """Insert already-1st-degree matches from a keyword sweep of existing
    connections (see browser_actions.message_first_degree_matches).

    These people are already connected -- often from before this tool
    existed -- so they're inserted straight into status='connected',
    skipping queued/connection_sent entirely; connected_at is set to "now"
    since the real connect date isn't known. Duplicates (by profile_url) are
    left untouched by INSERT OR IGNORE, so a person's real messaged_at from
    a previous sweep survives.

    Returns {profile_url: row} for every person in `people`, including ones
    already on file, so the caller can check messaged_at and get an id
    without a second query.
    """
    now = datetime.now().isoformat()
    people = [p for p in people if not is_blacklisted(conn, p["profile_url"])]
    conn.executemany(
        "INSERT OR IGNORE INTO prospects "
        "(name, profile_url, company, title, status, connected_at) "
        "VALUES (?, ?, ?, ?, 'connected', ?)",
        [(p["name"], p["profile_url"], None, p.get("headline"), now) for p in people],
    )
    conn.commit()

    urls = [p["profile_url"] for p in people]
    placeholders = ", ".join("?" for _ in urls)
    rows = conn.execute(
        f"SELECT id, profile_url, messaged_at, outreach_owner FROM prospects "
        f"WHERE profile_url IN ({placeholders})",
        urls,
    ).fetchall()
    return {row["profile_url"]: row for row in rows}


def select_first_degree_targets(conn, daily_limit, by_url, now=None):
    """From an add_first_degree_prospects() result, the people still due a
    first message, capped at whatever is left of daily_limit after messages
    already sent today.

    Shares the same daily_message_limit budget as select_prospects_to_message
    so total outbound message volume stays bounded regardless of which flow
    (connect-queue vs. this direct sweep) found the person -- matches
    CLAUDE.md's "spread actions... vary run times" pacing intent.
    """
    now = now or datetime.now()
    start_of_today = now.replace(hour=0, minute=0, second=0, microsecond=0)

    sent_today = conn.execute(
        "SELECT COUNT(*) FROM prospects WHERE messaged_at >= ?",
        (start_of_today.isoformat(),),
    ).fetchone()[0]

    remaining = daily_limit - sent_today
    if remaining <= 0:
        return []
    due = [
        row for row in by_url.values()
        if row["messaged_at"] is None and row["outreach_owner"] != "jobs"
    ]
    return due[:remaining]


def select_prospects_to_message(conn, daily_limit, wait_days, now=None):
    """Return connected prospects who are due their one follow-up message.

    Only 'connected' rows with no messaged_at qualify, and only once they've been
    connected at least wait_days -- matches CLAUDE.md's connect -> wait -> message
    sequence. Oldest connection first, capped at whatever is left of daily_limit
    after the messages already sent since midnight today.
    """
    now = now or datetime.now()
    start_of_today = now.replace(hour=0, minute=0, second=0, microsecond=0)
    cutoff = now - timedelta(days=wait_days)

    sent_today = conn.execute(
        "SELECT COUNT(*) FROM prospects WHERE messaged_at >= ?",
        (start_of_today.isoformat(),),
    ).fetchone()[0]

    remaining = daily_limit - sent_today
    if remaining <= 0:
        return []
    return conn.execute(
        "SELECT id, name, profile_url, title FROM prospects "
        f"WHERE status = 'connected' AND messaged_at IS NULL AND {_NOT_MANUAL} "
        "AND connected_at <= ? "
        "ORDER BY connected_at ASC LIMIT ?",
        (cutoff.isoformat(), remaining),
    ).fetchall()


def mark_messaged(prospect_id, company, db_path=None):
    """Record that the one follow-up message was just sent.

    Also backfills company from the freshly scraped profile chip, without
    clobbering an existing value if this particular scrape came back empty.
    """
    now = datetime.now().isoformat()
    conn = get_conn(path=db_path)
    conn.execute(
        "UPDATE prospects SET status = 'messaged', messaged_at = ?, "
        "company = COALESCE(NULLIF(?, ''), company) WHERE id = ?",
        (now, company, prospect_id)
    )
    conn.commit()
    conn.close()


async def send_due_messages(db_path=None):
    """Send the one follow-up message to every connection that's due it."""
    # Imported here: cli and browser_actions import this module at load time.
    from playwright.async_api import async_playwright
    import browser_actions
    from cli import load_config

    settings = load_config()
    config.require_keys(settings, "message_template")
    conn = get_conn(path=db_path)
    daily_limit = config.daily_message_limit(settings)
    wait_days = config.wait_days_before_message(settings)
    message_template = settings["message_template"]

    rows = select_prospects_to_message(conn, daily_limit, wait_days)
    if not rows:
        print(f"Nothing to send: daily limit of {daily_limit} reached or nobody due yet.")
        return

    users = [dict(row) for row in rows]

    async with async_playwright() as playwright:
        browser, context = await browser_actions.launch(playwright)
        try:
            page = await context.new_page()
            await browser_actions.assert_logged_in(page)
            await browser_actions.message_users(page, users, message_template, db_path=db_path)
        finally:
            await browser.close()
