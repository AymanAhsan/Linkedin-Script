"""Vertical slice of the job-referral workflow, against a temp SQLite database.

Everything here is synthetic: invented people, companies and résumé text.
"""

import json
import re
import zipfile
from datetime import datetime, timedelta
from xml.sax.saxutils import escape

import pytest

import db as legacy_db
from jobs import contacts, drafts, filters, outreach, resume
from jobs.models import JobPosting
from jobs.settings import load_settings
from jobs.sources import manual
from jobs.sources.base import parse_deadline
from jobs.store import connect, get_job
from jobs.sync import ingest

NOW = datetime(2026, 11, 28, 12, 0, 0)

ELIGIBLE_DESC = (
    "Join our backend team as a software engineering intern. You will build APIs and "
    "services in Python. Currently pursuing a Bachelor's degree, graduating between "
    "December 2026 and June 2028. Apply by December 15, 2026."
)


# --- helpers ----------------------------------------------------------------

def write_docx(path, paragraphs):
    """A minimal .docx. A paragraph is a string, or a list of ('t'|'tab'|'link', text)."""
    body = []
    for para in paragraphs:
        runs = [("t", para)] if isinstance(para, str) else para
        xml = []
        for kind, text in runs:
            if kind == "tab":
                xml.append("<w:r><w:tab/></w:r>")
            elif kind == "link":
                xml.append(f'<w:hyperlink r:id="rId9"><w:r><w:t>{escape(text)}</w:t></w:r></w:hyperlink>')
            else:
                xml.append(f'<w:r><w:t xml:space="preserve">{escape(text)}</w:t></w:r>')
        body.append(f"<w:p>{''.join(xml)}</w:p>")
    document = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        f"<w:body>{''.join(body)}</w:body></w:document>"
    )
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("word/document.xml", document)


BULLET = ("Engineered a medical scribe feature via async SQS worker pipeline "
          "(Node.js/TypeScript) — handling 40 jobs per minute by 75%")

RESUME_PARAGRAPHS = [
    "Jane Synthetic",
    "EXPERIENCE",
    "Zenwork    July 2026 - Present",
    "Software Engineer Intern",
    BULLET,
    "Built an internal dashboard — saving 3 hours a week",
    [("t", "Quillfast"), ("tab", ""), ("t", "May 2026 – July 2026")],
    "Backend Intern",
    "Wrote a retry layer for webhooks",
    "PROJECTS",
    [("t", "Widget Studio | "), ("link", "GitHub")],
    "Extended Widget Studio with a self-hosted Team Hub that routes agent handoffs "
    "by repository ownership",
    "Tech Stack: Python, SQLite",
    "EDUCATION",
    "Example University    2024 - 2027",
]


_RESUME_NAMES = {
    "backend": "Backend_SWE", "product": "Product_Engineer",
    "applied_ai": "Applied_AI_Engineer", "developer_tools": "Developer_Tools_DevEx",
    "platform": "Platform_Infrastructure", "security": "Security_Engineering",
    "ml": "ML_Engineering",
}
# The identity the tool used to ship with. Defaults are now empty, so the
# fixtures pass it explicitly and the original wording is still verified.
IDENTITY = {
    "graduation": "2027-12",
    "college_names": ["CCNY", "City College of New York", "City College"],
    "school_short": "CCNY",
    "sender_name": "Ayman",
    "resumes": {**{f: f"Ayman_Ahsan_{n}_Resume.docx" for f, n in _RESUME_NAMES.items()},
                "general": "Ayman_Ahsan_Backend_SWE_Resume.docx"},
    "projects": {"backend": "DocFi", "platform": "DocFi", "developer_tools": "CodeRelay",
                 "security": "Scanity", "applied_ai": "Scanity", "product": None,
                 "ml": None, "general": "DocFi"},
    "company_aliases": {"Citigroup": "Citi"},
    "filters": {"title_exclude": ["high school"]},
}


def personal_settings(tmp_path):
    path = tmp_path / "identity.json"
    path.write_text(json.dumps(IDENTITY), encoding="utf-8")
    return load_settings(path)


@pytest.fixture
def settings(tmp_path):
    cfg = personal_settings(tmp_path)
    cfg["resume_dir"] = str(tmp_path / "resumes")
    (tmp_path / "resumes").mkdir()
    write_docx(tmp_path / "resumes" / cfg["resumes"]["backend"], RESUME_PARAGRAPHS)
    cfg["projects"]["backend"] = "Zenwork"
    cfg["sender_name"] = "Sam"
    return cfg


@pytest.fixture
def conn(tmp_path):
    connection = connect(tmp_path / "state.db")
    yield connection
    connection.close()


def add_person(conn, n, headline, status="connected", company=None, **stamps):
    legacy_db.add_prospect(conn, f"Person {n}", f"https://www.linkedin.com/in/person{n}",
                           company, headline)
    pid = conn.execute("SELECT id FROM prospects WHERE profile_url LIKE ?",
                       (f"%/person{n}",)).fetchone()["id"]
    sets = {"status": status, **stamps}
    conn.execute(
        "UPDATE prospects SET " + ", ".join(f"{k} = ?" for k in sets) + " WHERE id = ?",
        (*sets.values(), pid),
    )
    conn.commit()
    return pid


def posting(company="Zenwork", title="Backend Software Engineer Intern, Summer 2027",
            description=ELIGIBLE_DESC, url=None, **kwargs):
    slug = title.lower().replace(" ", "-")
    return manual.build_posting(
        url or f"https://jobs.example.com/{company.lower()}/{slug}", title, company,
        description=description, **kwargs)


def count(conn, table):
    return conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]


def prospect(conn, pid):
    return conn.execute("SELECT * FROM prospects WHERE id = ?", (pid,)).fetchone()


# --- the slice --------------------------------------------------------------

def test_posting_to_queued_referral_draft(conn, settings):
    pid = add_person(conn, 1, "Software Engineer @ Zenwork", connected_at="2026-01-05T09:00:00")
    job_id, is_new = ingest(conn, posting(), settings, NOW)

    assert is_new
    job = get_job(conn, job_id)
    assert job["status"] == "new" and job["eligibility"] == "eligible"
    assert job["role_family"] == "backend" and job["level"] == "internship"
    assert job["deadline"] == "2026-12-15"

    rows = conn.execute("SELECT * FROM drafts").fetchall()
    assert len(rows) == 1
    draft = rows[0]
    assert draft["kind"] == "referral_request" and draft["status"] == "open"
    assert "Backend Software Engineer Intern, Summer 2027" in draft["body"]
    assert "Zenwork" in draft["body"]
    assert ("At Zenwork, I engineered a medical scribe feature via async SQS worker "
            "pipeline (Node.js/TypeScript).") in draft["body"]
    assert "75%" not in draft["body"]
    owner = prospect(conn, pid)
    assert owner["outreach_owner"] == "jobs" and owner["status"] == "connected"
    link = conn.execute("SELECT role FROM job_contacts WHERE job_id = ?", (job_id,)).fetchone()
    assert link["role"] == "primary"


def test_never_contacted_gets_connection_note_within_limit(conn, settings):
    settings["connection_note_limit"] = 200
    pid = add_person(conn, 2, "SWE @ Zenwork | Agentic Payments", status="queued")
    ingest(conn, posting(), settings, NOW)
    draft = conn.execute("SELECT * FROM drafts").fetchone()
    assert draft["kind"] == "connection_note"
    assert len(draft["body"]) <= 200
    assert "Backend Software Engineer Intern, Summer 2027" in draft["body"]
    assert prospect(conn, pid)["status"] == "manual"  # queued -> manual on claim


def test_ccny_and_mutual_only_when_recorded(conn, settings):
    plain = drafts.compose("referral_request", job_title="Role X", company="Acme",
                           contact={"name": "Pat Doe"}, settings=settings)
    assert "CCNY" not in plain.replace("a CCNY student", "") and "mutual" not in plain
    warm = drafts.compose("referral_request", job_title="Role X", company="Acme",
                          contact={"name": "Pat Doe", "ccny": True, "mutual": "Lee Roe"},
                          settings=settings)
    assert "also went to CCNY" in warm and "Lee Roe" in warm


# --- filters ----------------------------------------------------------------

def run_filter(settings, title, description, **kwargs):
    return filters.evaluate(
        JobPosting(source="manual", company="Acme", title=title, url="https://x.test/1",
                   description=description, **kwargs), settings, NOW)


@pytest.mark.parametrize("title,description,fragment", [
    ("Senior Software Engineer", ELIGIBLE_DESC, "seniority"),
    ("Software Engineer II", ELIGIBLE_DESC, "seniority"),
    ("Software Engineer Intern", ELIGIBLE_DESC + " Requires 3+ years of professional experience.",
     "years"),
    ("Software Engineer Intern", ELIGIBLE_DESC + " A PhD is required.", "advanced degree"),
    ("Software Engineer Intern",
     "Summer intern role. Graduating between December 2025 and June 2026.", "graduation window"),
    ("Software Engineering Intern, Summer 2028", ELIGIBLE_DESC, "after graduation"),
    ("Sales Engineer Intern", ELIGIBLE_DESC, "engineering"),
    ("Marketing Intern", ELIGIBLE_DESC, "engineering"),
    ("Software Engineer", "Build services. We need a mid-career engineer.", "early-career"),
])
def test_filter_rejects(settings, title, description, fragment):
    result = run_filter(settings, title, description)
    assert not result.accepted and result.eligibility == "ineligible"
    assert any(fragment in reason for reason in result.reasons), result.reasons


def test_filter_preferred_wording_is_not_a_requirement(settings):
    text = ELIGIBLE_DESC + " 3+ years of experience is a plus. A Master's degree is preferred."
    result = run_filter(settings, "Software Engineer Intern", text)
    assert result.accepted and result.eligibility == "eligible"


def test_filter_unclear_never_rejected(settings):
    no_desc = run_filter(settings, "Backend Engineer Intern", "")
    assert no_desc.accepted and no_desc.eligibility == "unclear"
    no_level = run_filter(settings, "Backend Engineer", "")
    assert no_level.accepted and no_level.eligibility == "unclear" and no_level.level is None
    no_grad = run_filter(settings, "Backend Software Engineer Intern",
                         "Build services in Python this summer.")
    assert no_grad.accepted and no_grad.eligibility == "unclear"
    assert any("graduation" in r for r in no_grad.reasons)


def test_filter_config_rules(settings):
    settings["filters"]["role_families"] = ["backend"]
    assert not run_filter(settings, "Security Engineer Intern", ELIGIBLE_DESC).accepted
    settings["filters"]["role_families"] = ["backend", "security", "general"]
    settings["filters"]["locations"] = ["new york"]
    assert not run_filter(settings, "Backend Engineer Intern", ELIGIBLE_DESC,
                          location="Austin, TX").accepted
    assert run_filter(settings, "Backend Engineer Intern", ELIGIBLE_DESC,
                      location="New York, NY").accepted
    old = (NOW - timedelta(days=90)).isoformat()
    assert not run_filter(settings, "Backend Engineer Intern", ELIGIBLE_DESC,
                          posted_at=old, location="New York").accepted


def test_unclear_job_is_stored_for_review_and_rejected_job_gets_nothing(conn, settings):
    add_person(conn, 3, "Engineer @ Zenwork", connected_at="2026-01-05T09:00:00")
    unclear_id, _ = ingest(conn, posting(title="Backend Engineer Intern", description=""),
                           settings, NOW)
    assert get_job(conn, unclear_id)["status"] == "review"
    assert count(conn, "drafts") == 1
    rejected_id, _ = ingest(conn, posting(title="Staff Engineer", description=ELIGIBLE_DESC),
                            settings, NOW)
    assert get_job(conn, rejected_id)["status"] == "rejected"
    assert count(conn, "drafts") == 1


# --- no contact, repeats, existing conversations -----------------------------

def test_no_contact_yields_search_links_and_no_draft(conn, settings):
    add_person(conn, 4, "Engineer @ Somewhere Else", connected_at="2026-01-05T09:00:00")
    job_id, _ = ingest(conn, posting(company="Nobodyco"), settings, NOW)
    assert count(conn, "drafts") == 0 and count(conn, "outreach") == 0
    result = outreach.prepare_job(conn, job_id, settings, NOW)
    assert result["drafts"] == [] and result["existing"] == []
    labels = [label for label, _ in result["links"]]
    urls = [url for _, url in result["links"]]
    assert all(u.startswith("https://www.linkedin.com/search/results/people/?keywords=")
               for u in urls)
    assert any("CCNY" in label for label in labels)
    assert any("Recruiters" in label for label in labels)
    assert any("Nobodyco" in u and "backend+engineer" in u for u in urls)


def test_repeated_ingest_creates_nothing_new(conn, settings):
    add_person(conn, 5, "Engineer @ Zenwork", connected_at="2026-01-05T09:00:00")
    first = ingest(conn, posting(), settings, NOW)
    tables = ("jobs", "job_keys", "drafts", "outreach", "job_contacts", "job_events",
              "contact_facts")
    before = {t: count(conn, t) for t in tables}
    again = ingest(conn, posting(), settings, NOW + timedelta(hours=1))
    assert again == (first[0], False)
    assert {t: count(conn, t) for t in tables} == before


def test_pending_invite_is_surfaced_not_drafted(conn, settings):
    add_person(conn, 6, "Engineer @ Zenwork", status="connection_sent",
               connection_sent_at="2026-11-20T10:00:00")
    job_id, _ = ingest(conn, posting(), settings, NOW)
    assert count(conn, "drafts") == 0
    thread = conn.execute("SELECT id FROM outreach").fetchone()["id"]
    assert outreach.prepare_job(conn, job_id, settings, NOW)["existing"] == [thread]


def test_pending_invite_blocks_only_that_person(conn, settings):
    add_person(conn, 7, "Engineer @ Zenwork", status="connection_sent",
               connection_sent_at="2026-11-20T10:00:00")
    other = add_person(conn, 8, "Backend Engineer @ Zenwork", connected_at="2026-01-05T09:00:00")
    ingest(conn, posting(), settings, NOW)
    only = conn.execute("SELECT * FROM drafts").fetchall()
    assert len(only) == 1 and only[0]["kind"] == "referral_request"
    thread = conn.execute("SELECT prospect_id FROM outreach WHERE id = ?",
                          (only[0]["outreach_id"],)).fetchone()
    assert thread["prospect_id"] == other


def test_already_messaged_company_blocks_new_first_touch(conn, settings):
    add_person(conn, 9, "Engineer @ Zenwork", status="messaged",
               connected_at="2026-01-05T09:00:00", messaged_at="2026-02-01T09:00:00")
    add_person(conn, 10, "Engineer @ Zenwork", connected_at="2026-01-06T09:00:00")
    job_id, _ = ingest(conn, posting(), settings, NOW)
    assert count(conn, "drafts") == 0
    result = outreach.prepare_job(conn, job_id, settings, NOW)
    assert len(result["existing"]) == 1
    forced = outreach.prepare_job(conn, job_id, settings, NOW, force_new=True)
    assert len(forced["drafts"]) >= 1


def test_message_recorded_through_events_also_counts_as_messaged(conn, settings):
    add_person(conn, 11, "Engineer @ Zenwork", connected_at="2026-01-05T09:00:00")
    first, _ = ingest(conn, posting(), settings, NOW)
    thread = conn.execute("SELECT id FROM outreach").fetchone()["id"]
    outreach.record_outcome(conn, "message_sent", settings, job_id=first, now=NOW)
    second, _ = ingest(conn, posting(title="Platform Engineer Intern"), settings, NOW)
    assert count(conn, "drafts") == 1 and count(conn, "outreach") == 1
    assert outreach.prepare_job(conn, second, settings, NOW)["existing"] == [thread]
    linked = conn.execute("SELECT outreach_id FROM job_contacts WHERE job_id = ?",
                          (second,)).fetchall()
    assert [r["outreach_id"] for r in linked] == [thread]


def test_second_opening_reuses_the_thread(conn, settings):
    add_person(conn, 12, "Engineer @ Zenwork", connected_at="2026-01-05T09:00:00")
    first, _ = ingest(conn, posting(), settings, NOW)
    second, _ = ingest(conn, posting(title="Backend Engineer, New Grad"), settings, NOW)
    assert first != second
    assert count(conn, "outreach") == 1 and count(conn, "drafts") == 1
    links = conn.execute("SELECT job_id FROM job_contacts ORDER BY job_id").fetchall()
    assert [r["job_id"] for r in links] == [first, second]


# --- outcomes ---------------------------------------------------------------

def thread_of(conn):
    return conn.execute("SELECT * FROM outreach ORDER BY id").fetchone()


def test_accepted_replaces_note_and_is_not_a_reply(conn, settings):
    pid = add_person(conn, 13, "Engineer @ Zenwork", status="queued")
    job_id, _ = ingest(conn, posting(), settings, NOW)
    assert conn.execute("SELECT kind FROM drafts").fetchone()["kind"] == "connection_note"

    outreach.record_outcome(conn, "connection_requested", settings, job_id=job_id, now=NOW)
    outreach.record_outcome(conn, "accepted", settings, job_id=job_id,
                            now=NOW + timedelta(days=1))
    row = prospect(conn, pid)
    assert row["connection_sent_at"] and row["connected_at"] and row["messaged_at"] is None
    kinds = {(d["kind"], d["status"]) for d in conn.execute("SELECT * FROM drafts")}
    assert kinds == {("connection_note", "cancelled"), ("referral_request", "open")}
    assert conn.execute("SELECT COUNT(*) FROM job_events WHERE event = 'replied'").fetchone()[0] == 0
    assert thread_of(conn)["follow_up_due"] is None


def test_outcomes_are_idempotent_and_preserve_timestamps(conn, settings):
    pid = add_person(conn, 14, "Engineer @ Zenwork", connected_at="2026-01-05T09:00:00",
                     connection_sent_at="2026-01-03T09:00:00")
    job_id, _ = ingest(conn, posting(), settings, NOW)
    for event in ("accepted", "connection_requested", "message_sent"):
        outreach.record_outcome(conn, event, settings, job_id=job_id, now=NOW)
    snapshot = (tuple(prospect(conn, pid)), count(conn, "job_events"), count(conn, "drafts"),
                tuple(thread_of(conn)))
    for event in ("accepted", "connection_requested", "message_sent"):
        outreach.record_outcome(conn, event, settings, job_id=job_id,
                                now=NOW + timedelta(days=3))
    assert (tuple(prospect(conn, pid)), count(conn, "job_events"), count(conn, "drafts"),
            tuple(thread_of(conn))) == snapshot
    row = prospect(conn, pid)
    assert row["connected_at"] == "2026-01-05T09:00:00"
    assert row["connection_sent_at"] == "2026-01-03T09:00:00"
    assert row["messaged_at"] == NOW.isoformat(timespec="seconds")


def test_message_sent_schedules_one_follow_up_when_due(conn, settings):
    add_person(conn, 15, "Engineer @ Zenwork", connected_at="2026-01-05T09:00:00")
    job_id, _ = ingest(conn, posting(), settings, NOW)
    outreach.record_outcome(conn, "message_sent", settings, job_id=job_id, now=NOW)
    assert conn.execute("SELECT status FROM drafts").fetchone()["status"] == "sent"
    assert thread_of(conn)["follow_up_due"] == "2026-12-05"

    assert outreach.queue_due_follow_ups(conn, settings, NOW + timedelta(days=6)) == []
    due = outreach.queue_due_follow_ups(conn, settings, NOW + timedelta(days=8))
    assert len(due) == 1
    assert outreach.queue_due_follow_ups(conn, settings, NOW + timedelta(days=9)) == []
    follow_up = conn.execute("SELECT * FROM drafts WHERE kind = 'follow_up'").fetchone()
    assert follow_up["status"] == "open" and "Backend Software Engineer Intern" in follow_up["body"]


@pytest.mark.parametrize("event", ["replied", "referral_submitted", "dismissed"])
@pytest.mark.parametrize("queued_first", [False, True])
def test_follow_up_cancelled_by_reply_referral_or_dismissal(conn, settings, event, queued_first):
    add_person(conn, 16, "Engineer @ Zenwork", connected_at="2026-01-05T09:00:00")
    job_id, _ = ingest(conn, posting(), settings, NOW)
    thread = thread_of(conn)["id"]
    outreach.record_outcome(conn, "message_sent", settings, job_id=job_id, now=NOW)
    later = NOW + timedelta(days=10)
    if queued_first:
        assert len(outreach.queue_due_follow_ups(conn, settings, later)) == 1
    outreach.record_outcome(conn, event, settings, outreach_id=thread, job_id=job_id, now=later)
    assert thread_of(conn)["follow_up_due"] is None
    assert conn.execute("SELECT COUNT(*) FROM drafts WHERE kind = 'follow_up' "
                        "AND status = 'open'").fetchone()[0] == 0
    assert outreach.queue_due_follow_ups(conn, settings, later + timedelta(days=30)) == []


def test_job_level_outcomes(conn, settings):
    add_person(conn, 17, "Engineer @ Zenwork", connected_at="2026-01-05T09:00:00")
    job_id, _ = ingest(conn, posting(), settings, NOW)
    outreach.record_outcome(conn, "applied", settings, job_id=job_id, now=NOW)
    assert get_job(conn, job_id)["status"] == "applied"
    outreach.record_outcome(conn, "interview", settings, job_id=job_id, now=NOW)
    assert get_job(conn, job_id)["status"] == "interview"
    outreach.record_outcome(conn, "applied", settings, job_id=job_id, now=NOW)
    assert get_job(conn, job_id)["status"] == "interview"
    with pytest.raises(ValueError):
        outreach.record_outcome(conn, "bogus", settings, job_id=job_id)


def test_dismissed_job_cancels_open_drafts_and_survives_reingest(conn, settings):
    add_person(conn, 18, "Engineer @ Zenwork", connected_at="2026-01-05T09:00:00")
    job_id, _ = ingest(conn, posting(), settings, NOW)
    outreach.record_outcome(conn, "dismissed", settings, job_id=job_id, now=NOW)
    assert get_job(conn, job_id)["status"] == "dismissed"
    assert conn.execute("SELECT status FROM drafts").fetchone()["status"] == "cancelled"
    ingest(conn, posting(), settings, NOW + timedelta(days=1))
    assert get_job(conn, job_id)["status"] == "dismissed"
    assert count(conn, "drafts") == 1


# --- claims vs the rotation scheduler ----------------------------------------

def test_claimed_prospects_are_skipped_by_rotation_selectors(conn, settings):
    queued_claimed = add_person(conn, 20, "Engineer @ Zenwork", status="queued")
    connected_claimed = add_person(conn, 21, "Backend Engineer @ Zenwork",
                                   connected_at="2026-01-05T09:00:00")
    queued_free = add_person(conn, 22, "Engineer @ Elsewhere", status="queued")
    connected_free = add_person(conn, 23, "Engineer @ Elsewhere",
                                connected_at="2026-01-05T09:00:00")
    ingest(conn, posting(), settings, NOW)

    assert prospect(conn, queued_claimed)["status"] == "manual"
    assert prospect(conn, connected_claimed)["outreach_owner"] == "jobs"
    connect_ids = {r["id"] for r in legacy_db.select_prospects_to_connect(conn, 10, now=NOW)}
    assert connect_ids == {queued_free}
    message_ids = {r["id"] for r in legacy_db.select_prospects_to_message(conn, 10, 2, now=NOW)}
    assert message_ids == {connected_free}


def test_claimed_prospect_skipped_by_first_degree_selector(conn, settings):
    people = [
        {"name": "Person 30", "profile_url": "https://www.linkedin.com/in/person30",
         "headline": "Engineer @ Zenwork"},
        {"name": "Person 31", "profile_url": "https://www.linkedin.com/in/person31",
         "headline": "Engineer @ Elsewhere"},
    ]
    legacy_db.add_first_degree_prospects(conn, people)
    ingest(conn, posting(), settings, NOW)
    # The selector reads a snapshot, so take it after the claim.
    by_url = legacy_db.add_first_degree_prospects(conn, people)
    targets = legacy_db.select_first_degree_targets(conn, 10, by_url, now=NOW)
    assert [r["profile_url"] for r in targets] == ["https://www.linkedin.com/in/person31"]


def test_dismissing_an_untouched_thread_releases_a_queued_prospect(conn, settings):
    pid = add_person(conn, 24, "Engineer @ Zenwork", status="queued")
    job_id, _ = ingest(conn, posting(), settings, NOW)
    assert prospect(conn, pid)["status"] == "manual"
    outreach.record_outcome(conn, "dismissed", settings, outreach_id=thread_of(conn)["id"],
                            job_id=job_id, now=NOW)
    row = prospect(conn, pid)
    assert row["status"] == "queued" and row["outreach_owner"] is None


# --- contacts ---------------------------------------------------------------

@pytest.mark.parametrize("headline,expected", [
    ("Software Engineer @ Acme", ["Acme"]),
    ("SWE @ Stripe | Agentic Payments", ["Stripe"]),
    ("CS Student | Former SWE Intern @ Walmart Global Tech | Builder", []),
    ("Incoming Software Engineer @ Datadog || CS @ Queens College", []),
    ("@ Vexwire", ["Vexwire"]),
    ("Backend Engineer at Globex", ["Globex"]),
    ("ex-Google | Engineer at Initech", ["Initech"]),
])
def test_headline_employers(headline, expected):
    assert contacts.headline_employers(headline) == expected


def test_ranking_prefers_verified_then_relationship_and_skips_closed(conn, settings):
    add_person(conn, 40, "Engineer @ Zenwork", connected_at="2026-01-05T09:00:00")
    verified = contacts.add_contact(conn, "Vera Verified", "https://www.linkedin.com/in/vera",
                                    "Zenwork", settings, kind="engineer", verified=True)
    contacts.add_contact(conn, "Rita Recruiter", "https://www.linkedin.com/in/rita", "Zenwork",
                         settings, kind="recruiter", title="University Recruiter @ Zenwork")
    job_id, _ = ingest(conn, posting(), settings, NOW)
    job = get_job(conn, job_id)
    ranked = contacts.rank_contacts(conn, job, settings)
    assert ranked["primary"]["prospect_id"] == verified
    assert ranked["backup"]["name"] == "Person 40"
    assert ranked["recruiter"]["name"] == "Rita Recruiter"
    row = prospect(conn, verified)
    assert row["status"] == "manual" and row["outreach_owner"] == "jobs"

    thread = conn.execute("SELECT id FROM outreach WHERE prospect_id = ?", (verified,)).fetchone()
    outreach.record_outcome(conn, "dismissed", settings, outreach_id=thread["id"], now=NOW)
    assert contacts.rank_contacts(conn, job, settings)["primary"]["name"] == "Person 40"


def test_add_contact_does_not_touch_existing_prospect_beyond_blank_connected_at(conn, settings):
    pid = add_person(conn, 41, "Engineer @ Zenwork", status="connection_sent",
                     connection_sent_at="2026-11-01T09:00:00")
    before = tuple(prospect(conn, pid))
    again = contacts.add_contact(conn, "Person 41", "https://www.linkedin.com/in/person41",
                                 "Zenwork", settings, verified=True)
    assert again == pid and tuple(prospect(conn, pid)) == before


# --- résumé, sources, settings ------------------------------------------------

def test_resume_parse_and_sentences(tmp_path, settings):
    parsed = resume.load_resume(settings, "backend")
    names = [e["name"] for e in parsed["experience"]]
    assert names == ["Zenwork", "Quillfast"]
    assert parsed["experience"][0]["title"] == "Software Engineer Intern"
    assert parsed["experience"][1]["dates"].startswith("May 2026")  # tab-separated header
    assert [p["name"] for p in parsed["projects"]] == ["Widget Studio"]  # hyperlink text joined
    assert parsed["projects"][0]["stack"] == "Python, SQLite"
    assert resume.project_sentence(parsed, "Zenwork", "backend") == (
        "At Zenwork, I engineered a medical scribe feature via async SQS worker pipeline "
        "(Node.js/TypeScript).")
    assert resume.project_sentence(parsed, "Widget Studio") == (
        "In my Widget Studio project, I extended Widget Studio with a self-hosted Team Hub "
        "that routes agent handoffs by repository ownership.")
    assert resume.project_sentence(parsed, "Missing Project") is None


def test_missing_or_corrupt_resume_leaves_the_sentence_out(tmp_path, settings):
    settings["resume_dir"] = str(tmp_path / "nowhere")
    assert resume.load_resume(settings, "backend") is None
    broken = tmp_path / "broken"
    broken.mkdir()
    (broken / settings["resumes"]["backend"]).write_bytes(b"not a zip")
    settings["resume_dir"] = str(broken)
    assert resume.load_resume(settings, "backend") is None


def test_parse_deadline():
    assert parse_deadline("Please apply by June 1, 2027.") == "2027-06-01"
    assert parse_deadline("Application deadline: Dec 15th, 2026") == "2026-12-15"
    assert parse_deadline("Deadline is March 3 2027") == "2027-03-03"
    assert parse_deadline("Apply by February 30, 2027") is None
    assert parse_deadline("Apply by June 1") is None
    assert parse_deadline("We love interns") is None
    assert parse_deadline(None) is None


def test_manual_posting():
    built = manual.build_posting("https://jobs.example.com/1", "Intern", "Acme",
                                 deadline="apply by: June 1, 2027")
    assert built.source == "manual" and built.deadline == "2027-06-01"
    assert manual.build_posting("https://x.test/2", "Intern", "Acme",
                                deadline="2027-02-03").deadline == "2027-02-03"
    with pytest.raises(ValueError):
        manual.build_posting("", "Intern", "Acme")


def test_settings_deep_merge_and_example_file(tmp_path):
    override = tmp_path / "jobs_config.json"
    override.write_text(json.dumps({**IDENTITY, "filters": {"max_age_days": 10}, "sender_name": "Kim"}))
    merged = load_settings(override)
    assert merged["filters"]["max_age_days"] == 10
    assert merged["filters"]["employment_types"] == ["internship", "new_grad"]
    assert merged["sender_name"] == "Kim" and merged["follow_up_days"] == 7
    assert merged["resumes"]["ml"] == "Ayman_Ahsan_ML_Engineering_Resume.docx"
    example = json.loads(
        (__import__("pathlib").Path(__file__).resolve().parent.parent
         / "jobs_config.example.json").read_text(encoding="utf-8"))
    assert example["sources"]["greenhouse"] == [] and example["sources"]["gmail"]["enabled"] is False
    example_path = __import__("pathlib").Path(__file__).resolve().parent.parent / "jobs_config.example.json"
    loaded = load_settings(example_path)
    assert loaded["college_names"] == ["Your University"] and "College_names" not in loaded
    assert not re.search(r"Ayman|CCNY|DocFi|Scanity|CodeRelay", example_path.read_text(encoding="utf-8"))
    assert load_settings(override.parent / "nope.json")["sender_name"] == ""


def test_jobs_package_never_imports_the_browser():
    import pathlib
    for path in (pathlib.Path(__file__).resolve().parent.parent / "jobs").rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        assert not re.search(r"^\s*(?:from|import)\s+(?:browser_actions|playwright)", text, re.M), path


# --- generic (non-personal) defaults and templates ---------------------------

def test_empty_identity_defaults_give_clean_drafts(tmp_path):
    cfg = load_settings(tmp_path / "missing.json")
    assert cfg["sender_name"] == "" and cfg["graduation"] is None and cfg["projects"] == {}
    assert cfg["resumes"] == {} and cfg["college_names"] == [] and cfg["company_aliases"] == {}
    for kind in ("connection_note", "referral_request", "recruiter_message", "follow_up"):
        text = drafts.compose(kind, job_title="Role X", company="Acme",
                              contact={"name": "Pat Doe", "ccny": True, "team": "Payments"},
                              settings=cfg, project_sentence=None)
        assert "  " not in text and "CCNY" not in text and "Ayman" not in text, text
        assert "Role X" in text and "Acme" in text
        assert not text.endswith(" ") and "student" not in text and "graduating" not in text
    referral = drafts.compose("referral_request", job_title="Role X", company="Acme",
                              contact={"name": "Pat Doe"}, settings=cfg)
    assert referral.startswith("Hi Pat,\n\nI saw Acme is hiring for Role X.")
    assert referral.endswith("Thanks,")


def test_partial_identity_omits_only_the_missing_clauses(settings):
    settings["school_short"] = ""
    settings["college_names"] = []
    text = drafts.compose("referral_request", job_title="Role X", company="Acme",
                          contact={"name": "Pat Doe", "ccny": True}, settings=settings)
    assert "I'm Sam, graduating in December 2027." in text and "went to" not in text
    settings["graduation"] = None
    note = drafts.compose("connection_note", job_title="Role X", company="Acme",
                          contact={"name": "Pat Doe"}, settings=settings)
    assert note == "Hi Pat, I'm Sam, interested in the Role X role at Acme. I'd love to connect."


def test_legacy_college_names_key_still_works(tmp_path):
    path = tmp_path / "legacy.json"
    path.write_text(json.dumps({"College_names": ["Old State", "OSU"]}), encoding="utf-8")
    cfg = load_settings(path)
    assert cfg["college_names"] == ["Old State", "OSU"] and "College_names" not in cfg
    path.write_text(json.dumps({"College_names": ["Old"], "college_names": ["New"]}), encoding="utf-8")
    assert load_settings(path)["college_names"] == ["New"]
    # An in-memory settings dict that still uses the old spelling is honoured too.
    links = contacts.search_links("Acme", "backend", {"College_names": ["Old State"]})
    assert any("Old State alumni" in label for label, _ in links)
    assert not any("alumni" in label for label, _ in
                   contacts.search_links("Acme", "backend", {}))


def test_missing_graduation_skips_the_graduation_rules(settings):
    settings["graduation"] = None
    early = run_filter(settings, "Software Engineer Intern, Summer 2028", ELIGIBLE_DESC)
    assert early.accepted and not any("graduation" in r.lower() for r in early.reasons)
    window = run_filter(settings, "Backend Engineer Intern",
                        "Summer intern role. Graduating between December 2025 and June 2026.")
    assert window.accepted
    assert not any("graduation" in r.lower() for r in window.reasons)


def test_templates_override_and_unknown_placeholder_raises(settings):
    settings["templates"] = {"follow_up": "Hey {first}, still keen on {job_title} at {company}. {sender}"}
    assert drafts.compose("follow_up", job_title="R", company="Acme",
                          contact={"name": "Pat Doe"}, settings=settings) == \
        "Hey Pat, still keen on R at Acme. Sam"
    settings["templates"] = {"follow_up": "Hi {firstname}, hello"}
    with pytest.raises(ValueError, match=r"template 'follow_up'.*\{firstname\}"):
        drafts.compose("follow_up", job_title="R", company="Acme",
                       contact={"name": "Pat"}, settings=settings)
    settings["templates"] = {"follow_up": "Hi {}, {"}
    with pytest.raises(ValueError, match="follow_up"):
        drafts.compose("follow_up", job_title="R", company="Acme",
                       contact={"name": "Pat"}, settings=settings)
    settings["templates"] = {"not_a_template": "x"}
    with pytest.raises(ValueError, match="not_a_template"):
        drafts.compose("follow_up", job_title="R", company="Acme",
                       contact={"name": "Pat"}, settings=settings)
