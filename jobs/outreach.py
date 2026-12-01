"""Matching a job to people, claiming them, surfacing existing conversations,
recording outcomes and queueing follow-ups.

Nothing here sends anything. Drafts are text the user copies into LinkedIn.
"""

from datetime import datetime, timedelta

from . import contacts, drafts, resume
from .models import EVENTS
from .store import connect, get_job, now_iso, transaction

FIRST_TOUCH = ("connection_note", "referral_request", "recruiter_message")
_THREAD_EVENTS = {
    "connection_requested", "accepted", "message_sent", "replied",
    "referral_submitted", "follow_up_sent",
}
_JOB_EVENTS = {"applied", "interview"}
_DEAD_JOB = ("dismissed", "rejected", "applied", "interview")


# --- claiming ---------------------------------------------------------------

def ensure_outreach(conn, prospect_id: int, ck: str, stamp: str, claim: bool = True) -> int:
    """The one thread for this person at this employer.

    claim=True takes the person away from the automated flows. claim=False only
    records the thread so an existing conversation can be surfaced. A claimed
    queued prospect becomes 'manual' so the rotation scheduler's own query on
    status='queued' skips it; every other status is left alone.
    """
    row = conn.execute(
        "SELECT id FROM outreach WHERE prospect_id = ? AND company_key = ?", (prospect_id, ck)
    ).fetchone()
    if row:
        thread = row["id"]
    else:
        status = conn.execute(
            "SELECT status FROM prospects WHERE id = ?", (prospect_id,)
        ).fetchone()["status"]
        thread = conn.execute(
            "INSERT INTO outreach (prospect_id, company_key, created_at, claimed_from_status) "
            "VALUES (?,?,?,?)", (prospect_id, ck, stamp, status),
        ).lastrowid
    if claim:
        claim_prospect(conn, prospect_id)
    return thread


def claim_prospect(conn, prospect_id: int) -> None:
    conn.execute(
        "UPDATE prospects SET outreach_owner = 'jobs', "
        "status = CASE WHEN status = 'queued' THEN 'manual' ELSE status END WHERE id = ?",
        (prospect_id,),
    )


def release_prospect(conn, outreach_id: int) -> None:
    """Hand a prospect back to the rotation after a dismissal that never reached them."""
    thread = conn.execute("SELECT * FROM outreach WHERE id = ?", (outreach_id,)).fetchone()
    if thread is None:
        return
    touched = conn.execute(
        "SELECT 1 FROM job_events WHERE outreach_id = ? AND event != 'dismissed'", (outreach_id,)
    ).fetchone()
    other_open = conn.execute(
        "SELECT 1 FROM outreach WHERE prospect_id = ? AND id != ? AND closed_at IS NULL",
        (thread["prospect_id"], outreach_id),
    ).fetchone()
    if touched or other_open or thread["claimed_from_status"] == "manual":
        return
    conn.execute(
        "UPDATE prospects SET outreach_owner = NULL, "
        "status = CASE WHEN status = 'manual' AND ? = 'queued' THEN 'queued' ELSE status END "
        "WHERE id = ?",
        (thread["claimed_from_status"], thread["prospect_id"]),
    )


def _contact_for(conn, thread_id: int) -> dict:
    row = conn.execute(
        "SELECT p.name, cf.ccny, cf.mutual, cf.team FROM outreach o "
        "JOIN prospects p ON p.id = o.prospect_id "
        "LEFT JOIN contact_facts cf ON cf.prospect_id = o.prospect_id "
        "AND cf.company_key = o.company_key WHERE o.id = ?", (thread_id,),
    ).fetchone()
    return {"name": row["name"], "ccny": bool(row["ccny"]), "mutual": row["mutual"],
            "team": row["team"]} if row else {}


def _insert_draft(conn, thread_id, job, kind, settings, stamp, contact, sentence=None) -> int:
    body = drafts.compose(kind, job_title=job["title"], company=job["company"],
                          contact=contact, settings=settings, project_sentence=sentence)
    return conn.execute(
        "INSERT INTO drafts (outreach_id, job_id, kind, body, created_at) VALUES (?,?,?,?,?)",
        (thread_id, job["id"], kind, body, stamp),
    ).lastrowid


def _open_first_touch(conn, thread_id) -> bool:
    marks = ", ".join("?" for _ in FIRST_TOUCH)
    return conn.execute(
        f"SELECT 1 FROM drafts WHERE outreach_id = ? AND status = 'open' AND kind IN ({marks})",
        (thread_id, *FIRST_TOUCH),
    ).fetchone() is not None


def _link(conn, job_id, thread_id, role, reason) -> None:
    conn.execute(
        "INSERT OR IGNORE INTO job_contacts (job_id, outreach_id, role, reason) VALUES (?,?,?,?)",
        (job_id, thread_id, role, reason),
    )


REFERRAL_SEARCH_REASON = "LinkedIn referral search"


def referral_invite_candidate(conn, job, person: dict) -> bool:
    """Exclude known relationships, allowing pending results only for retry recovery."""
    row = conn.execute(
        "SELECT p.status, p.connection_sent_at, p.connected_at, p.messaged_at, "
        "o.closed_at, jc.reason FROM prospects p "
        "LEFT JOIN outreach o ON o.prospect_id = p.id AND o.company_key = ? "
        "LEFT JOIN job_contacts jc ON jc.outreach_id = o.id AND jc.job_id = ? "
        "WHERE rtrim(p.profile_url, '/') = rtrim(?, '/') COLLATE NOCASE",
        (job["company_key"], job["id"], person["profile_url"]),
    ).fetchone()
    pending = person.get("connect_state") == "pending"
    if row is None:
        return not pending
    if row["status"] not in ("queued", "manual") or any(
        row[key] for key in ("connection_sent_at", "connected_at", "messaged_at", "closed_at")
    ):
        return False
    return not pending or row["reason"] == REFERRAL_SEARCH_REASON


def stage_referral_invite(conn, job, person: dict, settings: dict) -> int | None:
    """Persist the contact and draft before sending so a retry can recover a pending invite."""
    stamp = now_iso()
    with transaction(conn):
        current = get_job(conn, job["id"])
        if current is None or current["status"] in ("rejected", "dismissed"):
            raise RuntimeError("This job is no longer eligible for referral outreach.")
        if not referral_invite_candidate(conn, job, person):
            return None
        profile_url = person["profile_url"]
        row = conn.execute(
            "SELECT id FROM prospects WHERE rtrim(profile_url, '/') = rtrim(?, '/') COLLATE NOCASE",
            (profile_url,),
        ).fetchone()
        if row is None:
            prospect_id = conn.execute(
                "INSERT INTO prospects (name, profile_url, title) VALUES (?,?,?)",
                (person["name"], profile_url, person["headline"]),
            ).lastrowid
        else:
            prospect_id = row["id"]
        contacts.refresh_facts(conn, settings)
        thread_id = ensure_outreach(conn, prospect_id, job["company_key"], stamp)
        conn.execute(
            "INSERT INTO job_contacts (job_id, outreach_id, role, reason) VALUES (?,?,'primary',?) "
            "ON CONFLICT(job_id, outreach_id) DO UPDATE SET reason = excluded.reason",
            (job["id"], thread_id, REFERRAL_SEARCH_REASON),
        )
        if not _open_first_touch(conn, thread_id):
            _insert_draft(conn, thread_id, job, "connection_note", settings, stamp,
                          _contact_for(conn, thread_id))
        return thread_id


def record_referral_invite(conn, job_id, thread_id, settings) -> None:
    with transaction(conn):
        record_outcome(conn, "connection_requested", settings,
                       job_id=job_id, outreach_id=thread_id)
        conn.execute(
            "UPDATE prospects SET status = 'connection_sent' WHERE id = "
            "(SELECT prospect_id FROM outreach WHERE id = ?) AND status IN ('queued','manual')",
            (thread_id,),
        )


def drop_email_required(conn, thread_id: int) -> None:
    """Undo a staged invite for someone LinkedIn won't let us invite.

    Not a user dismissal: that would hand the person back to the queue.
    """
    with transaction(conn):
        conn.execute(
            "UPDATE prospects SET status = 'email_required' WHERE id = "
            "(SELECT prospect_id FROM outreach WHERE id = ?)", (thread_id,),
        )
        conn.execute(
            "UPDATE outreach SET closed_at = ?, closed_reason = 'email_required', "
            "follow_up_due = NULL WHERE id = ?", (now_iso(), thread_id),
        )
        conn.execute(
            "UPDATE drafts SET status = 'cancelled' "
            "WHERE outreach_id = ? AND status = 'open'", (thread_id,),
        )
        conn.execute("DELETE FROM job_contacts WHERE outreach_id = ?", (thread_id,))


def record_confirmed_job_invites(db_path, prospect_id: int) -> None:
    """Promote job drafts when the shared connection check finds an acceptance."""
    from contextlib import closing
    from .settings import load_settings

    with closing(connect(db_path)) as conn, transaction(conn):
        threads = conn.execute(
            "SELECT e.job_id, o.id FROM outreach o JOIN job_events e ON e.outreach_id = o.id "
            "WHERE o.prospect_id = ? AND o.closed_at IS NULL AND e.event = 'connection_requested'",
            (prospect_id,),
        ).fetchall()
        if threads:
            settings = load_settings()
            for thread in threads:
                record_outcome(conn, "accepted", settings,
                               job_id=thread["job_id"], outreach_id=thread["id"])


# --- matching ---------------------------------------------------------------

def prepare_job(conn, job_id: int, settings: dict, now=None, force_new: bool = False) -> dict:
    """Match a job to people and queue drafts. Returns only what is new.

    {"drafts": [new draft ids], "existing": [outreach ids already contacted],
     "links": [(label, url)] people-search links when nobody is known there}
    """
    result = {"drafts": [], "existing": [], "links": []}
    stamp = now_iso(now)
    with transaction(conn):
        job = get_job(conn, job_id)
        if job is None or job["status"] not in ("new", "review"):
            return result
        contacts.refresh_facts(conn, settings)
        ck = job["company_key"]
        ranked = contacts.rank_contacts(conn, job, settings)

        # Conversations that already exist at this employer.
        existing_by_prospect = {}
        company_messaged = False
        for person in contacts.company_contacts(conn, ck, include_closed=True):
            if person["relationship"] == "messaged":
                company_messaged = True
            elif not (person["relationship"] == "pending" and not person["closed"]):
                continue
            # Surfacing someone must not take their follow-up away from them.
            thread = ensure_outreach(conn, person["prospect_id"], ck, stamp, claim=False)
            existing_by_prospect[person["prospect_id"]] = thread
            if thread not in result["existing"]:
                result["existing"].append(thread)

        sentence = resume.project_sentence(
            resume.load_resume(settings, job["role_family"]),
            settings.get("projects", {}).get(job["role_family"] or "general"),
            job["role_family"],
        )
        blocked = company_messaged and not force_new

        for role in ("primary", "backup", "recruiter"):
            person = ranked.get(role)
            if person is None:
                continue
            known = existing_by_prospect.get(person["prospect_id"])
            if known is not None:
                claim_prospect(conn, person["prospect_id"])
                _link(conn, job_id, known, role, person["reason"])
                if not force_new:
                    continue  # pending blocks only this person; messaged is surfaced
            elif blocked:
                continue
            thread = known or ensure_outreach(conn, person["prospect_id"], ck, stamp)
            _link(conn, job_id, thread, role, person["reason"])
            if _open_first_touch(conn, thread):
                continue  # a later opening reuses the thread's open draft
            if role == "recruiter":
                kind = "recruiter_message"
            elif person["relationship"] in ("connected", "messaged"):
                kind = "referral_request"
            else:
                kind = "connection_note"
            result["drafts"].append(_insert_draft(
                conn, thread, job, kind, settings, stamp, person,
                None if kind == "connection_note" else sentence,
            ))

        if "primary" not in ranked:
            result["links"] = contacts.search_links(job["company"], job["role_family"], settings)
    return result


# --- outcomes ---------------------------------------------------------------

def _cancel_follow_up(conn, thread_id) -> None:
    conn.execute("UPDATE outreach SET follow_up_due = NULL WHERE id = ?", (thread_id,))
    conn.execute(
        "UPDATE drafts SET status = 'cancelled' "
        "WHERE outreach_id = ? AND kind = 'follow_up' AND status = 'open'", (thread_id,),
    )


def _mark_sent(conn, thread_id, kinds, stamp) -> None:
    marks = ", ".join("?" for _ in kinds)
    conn.execute(
        f"UPDATE drafts SET status = 'sent', sent_at = ? "
        f"WHERE outreach_id = ? AND status = 'open' AND kind IN ({marks})",
        (stamp, thread_id, *kinds),
    )


def _seen(conn, event, outreach_id, job_id) -> bool:
    if outreach_id is not None:
        return conn.execute(
            "SELECT 1 FROM job_events WHERE event = ? AND outreach_id = ?", (event, outreach_id)
        ).fetchone() is not None
    return conn.execute(
        "SELECT 1 FROM job_events WHERE event = ? AND outreach_id IS NULL AND job_id = ?",
        (event, job_id),
    ).fetchone() is not None


def _sole_thread(conn, job_id) -> int:
    rows = conn.execute(
        "SELECT outreach_id FROM job_contacts WHERE job_id = ?", (job_id,)
    ).fetchall()
    if len(rows) != 1:
        raise ValueError(
            f"job {job_id} has {len(rows)} contact threads; pass outreach_id to choose one"
        )
    return rows[0]["outreach_id"]


def _promote_note(conn, thread_id, settings, stamp) -> None:
    """Accepted: replace the open connection note with a referral request."""
    note = conn.execute(
        "SELECT id, job_id FROM drafts WHERE outreach_id = ? AND kind = 'connection_note' "
        "AND status = 'open'", (thread_id,),
    ).fetchone()
    if note is None:
        return
    conn.execute("UPDATE drafts SET status = 'cancelled' WHERE id = ?", (note["id"],))
    job = get_job(conn, note["job_id"])
    sentence = resume.project_sentence(
        resume.load_resume(settings, job["role_family"]),
        settings.get("projects", {}).get(job["role_family"] or "general"),
        job["role_family"],
    )
    _insert_draft(conn, thread_id, job, "referral_request", settings, stamp,
                  _contact_for(conn, thread_id), sentence)


def _record_thread(conn, event, thread_id, settings, stamp, now) -> None:
    thread = conn.execute("SELECT * FROM outreach WHERE id = ?", (thread_id,)).fetchone()
    if thread is None:
        raise ValueError(f"no outreach thread {thread_id}")
    pid = thread["prospect_id"]
    if event != "dismissed":
        claim_prospect(conn, pid)  # the user is handling this person by hand
    if event == "connection_requested":
        conn.execute("UPDATE prospects SET connection_sent_at = COALESCE(connection_sent_at, ?) "
                     "WHERE id = ?", (stamp, pid))
    elif event == "accepted":
        conn.execute("UPDATE prospects SET connected_at = COALESCE(connected_at, ?) "
                     "WHERE id = ?", (stamp, pid))
        _promote_note(conn, thread_id, settings, stamp)
    elif event == "message_sent":
        conn.execute("UPDATE prospects SET messaged_at = COALESCE(messaged_at, ?) "
                     "WHERE id = ?", (stamp, pid))
        _mark_sent(conn, thread_id, FIRST_TOUCH, stamp)
        finished = conn.execute(
            "SELECT 1 FROM job_events WHERE outreach_id = ? "
            "AND event IN ('replied', 'referral_submitted', 'dismissed')", (thread_id,),
        ).fetchone()
        if not finished and thread["closed_at"] is None:
            due = (now + timedelta(days=settings.get("follow_up_days", 7))).date().isoformat()
            conn.execute("UPDATE outreach SET follow_up_due = COALESCE(follow_up_due, ?) "
                         "WHERE id = ?", (due, thread_id))
    elif event in ("replied", "referral_submitted"):
        _cancel_follow_up(conn, thread_id)
    elif event == "follow_up_sent":
        _mark_sent(conn, thread_id, ("follow_up",), stamp)
        conn.execute("UPDATE outreach SET follow_up_due = NULL WHERE id = ?", (thread_id,))
    elif event == "dismissed":
        conn.execute("UPDATE outreach SET closed_at = COALESCE(closed_at, ?), "
                     "closed_reason = COALESCE(closed_reason, 'dismissed') WHERE id = ?",
                     (stamp, thread_id))
        conn.execute("UPDATE drafts SET status = 'cancelled' "
                     "WHERE outreach_id = ? AND status = 'open'", (thread_id,))
        _cancel_follow_up(conn, thread_id)


def _record_job(conn, event, job_id, stamp) -> None:
    if event == "applied":
        conn.execute("UPDATE jobs SET status = 'applied' WHERE id = ? AND status != 'interview'",
                     (job_id,))
    elif event == "interview":
        conn.execute("UPDATE jobs SET status = 'interview' WHERE id = ?", (job_id,))
    elif event == "dismissed":
        conn.execute("UPDATE jobs SET status = 'dismissed' WHERE id = ?", (job_id,))
        conn.execute("UPDATE drafts SET status = 'cancelled' "
                     "WHERE job_id = ? AND status = 'open'", (job_id,))
        for row in conn.execute(
            "SELECT outreach_id FROM job_contacts WHERE job_id = ?", (job_id,)
        ).fetchall():
            alive = conn.execute(
                "SELECT 1 FROM job_contacts jc JOIN jobs j ON j.id = jc.job_id "
                "WHERE jc.outreach_id = ? AND j.status NOT IN ('dismissed', 'rejected')",
                (row["outreach_id"],),
            ).fetchone()
            if not alive:
                _cancel_follow_up(conn, row["outreach_id"])


def record_outcome(conn, event: str, settings: dict, *, job_id=None, outreach_id=None,
                   note=None, now=None) -> None:
    """Record one event once. Recording it again changes nothing.

    Thread events (connection_requested, accepted, message_sent, replied,
    referral_submitted, follow_up_sent) need outreach_id, or a job with exactly
    one contact thread. applied and interview are job events. dismissed is a
    thread event when outreach_id is given, otherwise it dismisses the job.
    """
    if event not in EVENTS:
        raise ValueError(f"unknown event: {event}")
    now = now or datetime.now()
    stamp = now_iso(now)
    job_level = event in _JOB_EVENTS or (event == "dismissed" and outreach_id is None)
    with transaction(conn):
        if job_level:
            if job_id is None:
                raise ValueError(f"{event} needs a job id")
            if _seen(conn, event, None, job_id):
                return
            _record_job(conn, event, job_id, stamp)
            conn.execute("INSERT INTO job_events (job_id, outreach_id, event, at, note) "
                         "VALUES (?,NULL,?,?,?)", (job_id, event, stamp, note))
            return
        thread = outreach_id if outreach_id is not None else _sole_thread(conn, job_id)
        if _seen(conn, event, thread, job_id):
            return
        _record_thread(conn, event, thread, settings, stamp, now)
        conn.execute("INSERT INTO job_events (job_id, outreach_id, event, at, note) "
                     "VALUES (?,?,?,?,?)", (job_id, thread, event, stamp, note))
        if event == "dismissed":
            release_prospect(conn, thread)


def queue_due_follow_ups(conn, settings: dict, now=None) -> list[int]:
    """Create the one follow-up draft per thread that is due. Returns new draft ids."""
    now = now or datetime.now()
    stamp = now_iso(now)
    created = []
    with transaction(conn):
        due = conn.execute(
            "SELECT o.id FROM outreach o WHERE o.follow_up_due IS NOT NULL "
            "AND o.follow_up_due <= ? AND o.closed_at IS NULL "
            "AND NOT EXISTS (SELECT 1 FROM drafts d WHERE d.outreach_id = o.id "
            "AND d.kind = 'follow_up') "
            "AND NOT EXISTS (SELECT 1 FROM job_events e WHERE e.outreach_id = o.id "
            "AND e.event IN ('replied', 'referral_submitted', 'dismissed')) "
            "ORDER BY o.id", (now.date().isoformat(),),
        ).fetchall()
        for row in due:
            latest = conn.execute(
                "SELECT job_id FROM drafts WHERE outreach_id = ? ORDER BY id DESC LIMIT 1",
                (row["id"],),
            ).fetchone() or conn.execute(
                "SELECT job_id FROM job_contacts WHERE outreach_id = ? ORDER BY job_id DESC LIMIT 1",
                (row["id"],),
            ).fetchone()
            job = get_job(conn, latest["job_id"]) if latest else None
            if job is None or job["status"] in _DEAD_JOB:
                conn.execute("UPDATE outreach SET follow_up_due = NULL WHERE id = ?", (row["id"],))
                continue
            created.append(_insert_draft(
                conn, row["id"], job, "follow_up", settings, stamp,
                _contact_for(conn, row["id"]),
            ))
    return created
