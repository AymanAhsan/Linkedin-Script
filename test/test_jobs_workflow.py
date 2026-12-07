"""End-to-end tests for the job workflow: sync, notify, review and the CLI.

Everything is synthetic and runs in temp directories. Real side effects are
blocked for every test: no subprocess, no browser, no real database or config.
"""

import io
import asyncio
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import threading
import webbrowser
from datetime import datetime, timedelta
from pathlib import Path
from contextlib import asynccontextmanager
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest

import db as legacy_db
from jobs import commands, contacts, notify, priority, review, store, sync
from jobs import settings as job_settings
from jobs.models import JobPosting
from jobs.outreach import record_outcome, record_referral_invite, stage_referral_invite
from jobs.settings import load_settings
from jobs.sources.gmail import EmlDirSource
from jobs.sources.greenhouse import SourceError

REPO = Path(__file__).resolve().parent.parent
FIXTURES = Path(__file__).parent / "fixtures" / "jobs"
NOW = datetime(2026, 11, 28, 12, 0, 0)
REAL_POPEN = subprocess.Popen  # captured before the guard below replaces it

DESC = (
    "Join our backend team as a software engineering intern. You will build APIs and "
    "services in Python. Currently pursuing a Bachelor's degree, graduating between "
    "December 2026 and June 2028. Apply by December 15, 2026."
)


def run_real(args, **kwargs):
    """The one sanctioned subprocess helper, for the tests that need a child process."""
    proc = REAL_POPEN(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                      cwd=str(REPO), **kwargs)
    out, err = proc.communicate(timeout=120)
    return proc.returncode, out, err


@pytest.fixture(autouse=True)
def no_side_effects(monkeypatch, tmp_path):
    def boom(*args, **kwargs):
        raise AssertionError("a real side effect was attempted")

    monkeypatch.setattr(subprocess, "run", boom)
    monkeypatch.setattr(subprocess, "Popen", boom)
    monkeypatch.setattr(webbrowser, "open", boom)
    monkeypatch.setattr(os, "system", boom)
    never = tmp_path / "never-used" / "state.db"
    monkeypatch.setattr(store, "DEFAULT_DB", never)
    monkeypatch.setattr(job_settings, "DEFAULT_PATH", tmp_path / "never-used" / "jobs_config.json")
    yield
    assert not never.parent.exists(), "something fell back to the default database"


@pytest.fixture
def settings(tmp_path):
    cfg = load_settings(tmp_path / "missing.json")
    cfg["resume_dir"] = str(tmp_path / "no-resumes")
    cfg["sender_name"] = "Sam"
    cfg["graduation"] = "2027-12"
    cfg["school_short"] = "CCNY"
    cfg["college_names"] = ["CCNY", "City College of New York", "City College"]
    return cfg


@pytest.fixture
def db(tmp_path):
    return tmp_path / "jobs.db"


def test_linkedin_sync_uses_job_config_and_skips_gmail(tmp_path, db):
    from browser_actions import linkedin_job_search_urls

    config = tmp_path / "jobs_config.json"
    config.write_text(json.dumps({
        "filters": {
            "employment_types": ["internship"], "title_include": ["Backend"],
            "locations": ["New York"], "workplace": ["hybrid"], "max_age_days": 7,
        },
        "sources": {"gmail": {"enabled": True}},
        "notify": {"enabled": False},
    }), encoding="utf-8")

    def linkedin_source(settings):
        url, = linkedin_job_search_urls(settings["filters"])
        assert parse_qs(urlsplit(url).query) == {
            "keywords": ['("Backend") AND "intern"'], "location": ["New York"],
            "f_WT": ["3"], "f_TPR": ["r604800"], "sortBy": ["DD"],
        }
        postings = [JobPosting(
            source="linkedin", company="Zenwork", title=title,
            url=f"https://www.linkedin.com/jobs/view/{job_id}",
            location="New York, NY", workplace_type="hybrid", description=DESC,
        ) for job_id, title in ((123456, "Backend Engineer Intern"), (123457, "Frontend Engineer Intern"))]
        return SimpleNamespace(name="linkedin", fetch=lambda: postings)

    output = []
    argv = ["sync-jobs", "--source", "linkedin", "--config", str(config), "--db", str(db)]
    assert commands.main([*argv, "--dry-run"], out=output.append, linkedin_source=linkedin_source) == 0
    assert not db.exists()
    assert any("would add job" in line and "Backend Engineer Intern" in line for line in output)
    assert not any("gmail" in line or "Frontend Engineer Intern" in line for line in output)
    assert commands.main(argv, out=output.append, linkedin_source=linkedin_source) == 0
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT source, company, status FROM jobs ORDER BY id").fetchall() == [
            ("linkedin", "Zenwork", "new"), ("linkedin", "Zenwork", "rejected"),
        ]


def test_linkedin_sync_keeps_jobs_if_another_search_layout_is_unreadable(monkeypatch, db):
    import browser_actions

    @asynccontextmanager
    async def fake_playwright():
        yield None

    async def noop(*args):
        pass

    async def launch(_):
        return SimpleNamespace(close=noop), SimpleNamespace(new_page=noop)

    async def search(_, url):
        if "intern" in url:
            return [{
                "id": "123456", "title": "Backend Engineer Intern", "company": "",
                "location": "New York", "posted_at": None,
            }]
        raise browser_actions.JobResultsLayoutError("unknown card layout")

    async def detail(_, selector):
        return "Zenwork" if selector == browser_actions._DETAIL_COMPANY else DESC

    monkeypatch.setattr(browser_actions, "async_playwright", fake_playwright)
    monkeypatch.setattr(browser_actions, "launch", launch)
    monkeypatch.setattr(browser_actions, "_job_search_cards", search)
    monkeypatch.setattr(browser_actions, "_open_jobs_page", noop)
    monkeypatch.setattr(browser_actions, "_assert_jobs_session", noop)
    monkeypatch.setattr(browser_actions, "_job_detail_text", detail)
    monkeypatch.setattr(browser_actions.random, "uniform", lambda *_: 0)

    argv = ["sync-jobs", "--source", "linkedin", "--db", str(db)]
    assert commands.main(argv, send=lambda *_: None, linkedin_source=browser_actions.LinkedInJobsSource) == 0
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT company, status FROM jobs").fetchall() == [("Zenwork", "new")]


def test_connect_for_job_previews_sends_and_prepares_referral(db, settings, monkeypatch):
    import browser_actions
    import cli
    from jobs.outreach import record_confirmed_job_invites

    conn = store.connect(db)
    job_id, _ = store.upsert_job(
        conn, JobPosting("manual", "Acme", "Backend Intern", "https://example.test/job/1")
    )
    sent = []

    @asynccontextmanager
    async def playwright():
        yield object()

    async def noop(*args):
        pass

    async def launch(_):
        return SimpleNamespace(close=noop), SimpleNamespace(new_page=noop)

    def person(name, headline, degree="2nd", state="connect"):
        return dict(name=name, headline=headline, degree=degree, connect_state=state,
                    profile_url=f"https://www.linkedin.com/in/{name}/")

    async def search(page, url):
        return [
            person("alice", "Backend Engineer at Acme", degree="1st"),
            person("bob", "Software Engineer at Acme", state="pending"),
            person("casey", "Software Engineer at Acme Labs North"),
            person("devon", "Former Engineer at Acme"),
            person("erin", "Backend Engineer at Acme"),
            person("frank", "Backend Engineer at Acme"),
        ]

    async def invite(page, url, *, confirm):
        assert confirm
        sent.append(url)
        return "sent"

    monkeypatch.setattr(cli, "async_playwright", playwright)
    monkeypatch.setattr(browser_actions, "launch", launch)
    monkeypatch.setattr(browser_actions, "assert_logged_in", noop)
    monkeypatch.setattr(browser_actions, "search_people", search)
    monkeypatch.setattr(browser_actions, "send_connection_request", invite)
    try:
        asyncio.run(cli._connect_for_job(conn, job_id, 2, False, 1, settings))
        assert not sent
        assert conn.execute("SELECT COUNT(*) FROM prospects").fetchone()[0] == 0

        asyncio.run(cli._connect_for_job(conn, job_id, 2, True, 1, settings))
        assert sent == ["https://www.linkedin.com/in/erin/"]
        row = conn.execute("SELECT id, status, outreach_owner FROM prospects").fetchone()
        assert (row["status"], row["outreach_owner"]) == ("connection_sent", "jobs")
        assert conn.execute("SELECT event FROM job_events").fetchone()[0] == "connection_requested"
        assert not review.job_card(conn, store.get_job(conn, job_id), settings, NOW)["drafts"]

        record_confirmed_job_invites(db, row["id"])
        card = review.job_card(conn, store.get_job(conn, job_id), settings, NOW)
        assert [draft["kind"] for draft in card["drafts"]] == ["referral_request"]

        asyncio.run(cli._connect_for_job(conn, job_id, 2, True, 1, settings))
        assert len(sent) == 1
    finally:
        conn.close()


def test_connect_for_job_drops_email_required_contact(db, settings, monkeypatch):
    import browser_actions
    import cli

    conn = store.connect(db)
    job_id, _ = store.upsert_job(
        conn, JobPosting("manual", "Acme", "Backend Intern", "https://example.test/job/1")
    )
    tried, pauses = [], []

    @asynccontextmanager
    async def playwright():
        yield object()

    async def noop(*args):
        pass

    async def launch(_):
        return SimpleNamespace(close=noop), SimpleNamespace(new_page=noop)

    async def search(page, url):
        return [dict(name=name, headline="Backend Engineer at Acme", degree="2nd",
                     connect_state="connect",
                     profile_url=f"https://www.linkedin.com/in/{name}/")
                for name in ("erin", "frank")]

    async def invite(page, url, *, confirm):
        tried.append(url)
        return "email_required" if "erin" in url else "sent"

    async def pause(seconds):
        pauses.append(seconds)

    monkeypatch.setattr(cli, "async_playwright", playwright)
    monkeypatch.setattr(cli.asyncio, "sleep", pause)
    monkeypatch.setattr(browser_actions, "launch", launch)
    monkeypatch.setattr(browser_actions, "assert_logged_in", noop)
    monkeypatch.setattr(browser_actions, "search_people", search)
    monkeypatch.setattr(browser_actions, "send_connection_request", invite)
    try:
        asyncio.run(cli._connect_for_job(conn, job_id, 2, True, 2, settings))
        assert len(tried) == 2
        assert len([seconds for seconds in pauses if seconds >= 20]) == 1  # between invites
        statuses = {row["name"]: row["status"]
                    for row in conn.execute("SELECT name, status FROM prospects")}
        assert statuses == {"frank": "connection_sent"}
        assert conn.execute("SELECT name FROM blacklist").fetchone()[0] == "erin"
        for table in ("outreach", "contact_facts", "job_contacts"):
            assert conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 1
        card = review.job_card(conn, store.get_job(conn, job_id), settings, NOW)
        assert [person["name"] for person in card["people"]] == ["frank"]
        assert not card["drafts"]

        asyncio.run(cli._connect_for_job(conn, job_id, 2, True, 2, settings))
        assert len(tried) == 2

        with pytest.raises(ValueError, match="blacklisted"):
            contacts.add_contact(conn, "erin", "https://www.linkedin.com/in/erin",
                                 "Acme", settings)
    finally:
        conn.close()


def test_connect_for_job_mixes_similar_engineers_and_recruiters(db, settings, monkeypatch):
    import browser_actions
    import cli

    conn = store.connect(db)
    job_id, _ = store.upsert_job(
        conn, JobPosting("manual", "Acme", "Backend Intern", "https://example.test/job/1")
    )
    conn.execute("UPDATE jobs SET role_family = 'backend', level = 'internship'")
    conn.commit()
    searched = []

    def person(name, headline):
        return dict(name=name, headline=headline, degree="2nd", connect_state="connect",
                    profile_url=f"https://www.linkedin.com/in/{name}/")

    async def search(page, url):
        searched.append(parse_qs(urlsplit(url).query)["keywords"][0])
        if "recruiter" in url:
            return [person("rita", "University Recruiter | Hiring engineers at Acme"),
                    person("omar", "Recruiter at Other")]
        return [person("gail", "Software Engineer at Acme"),
                person("hank", "Backend Engineer at Acme")]

    async def noop(*args):
        pass

    monkeypatch.setattr(browser_actions, "search_people", search)
    monkeypatch.setattr(cli.asyncio, "sleep", noop)
    try:
        job = store.get_job(conn, job_id)
        found = asyncio.run(cli._find_referral_candidates(None, conn, job, 3, settings))
        assert [(kind, p["name"]) for kind, p in found] == [
            ("engineer", "hank"), ("recruiter", "rita"), ("engineer", "gail"),
        ]
        assert searched[0] == '"Acme" backend engineer'
        assert searched[-1] == '"Acme" university recruiter'

        thread = stage_referral_invite(conn, job, found[1][1], settings, role="recruiter")
        record_referral_invite(conn, job_id, thread, settings)
        record_outcome(conn, "accepted", settings, job_id=job_id, outreach_id=thread)
        assert [row["kind"] for row in conn.execute(
            "SELECT kind FROM drafts WHERE status = 'open'")] == ["recruiter_message"]
    finally:
        conn.close()


def test_connect_for_job_prints_search_links_when_nobody_is_found(db, settings, monkeypatch, capsys):
    import browser_actions
    import cli

    conn = store.connect(db)
    job_id, _ = store.upsert_job(
        conn, JobPosting("manual", "Acme", "Backend Intern", "https://example.test/job/1")
    )

    @asynccontextmanager
    async def playwright():
        yield object()

    async def noop(*args):
        pass

    async def launch(_):
        return SimpleNamespace(close=noop), SimpleNamespace(new_page=noop)

    async def search(page, url):
        return []

    monkeypatch.setattr(cli, "async_playwright", playwright)
    monkeypatch.setattr(cli.asyncio, "sleep", noop)
    monkeypatch.setattr(browser_actions, "launch", launch)
    monkeypatch.setattr(browser_actions, "assert_logged_in", noop)
    monkeypatch.setattr(browser_actions, "search_people", search)
    try:
        asyncio.run(cli._connect_for_job(conn, job_id, 4, False, 5, settings))
    finally:
        conn.close()
    output = capsys.readouterr().out
    assert "Nobody new to invite was found at Acme" in output
    assert "Recruiters at Acme: https://www.linkedin.com/search/results/people/" in output


@pytest.mark.parametrize("page_title, expected", [
    ("Software Engineering Intern - Full Stack | Intuit | LinkedIn",
     ("Software Engineering Intern - Full Stack", "Intuit")),
    ("(3) Intern | Backend | Acme | LinkedIn", ("Intern | Backend", "Acme")),
    ("Jobs | LinkedIn", ("", "")),
    ("LinkedIn", ("", "")),
])
def test_split_job_page_title(page_title, expected):
    from browser_actions import split_job_page_title

    assert split_job_page_title(page_title) == expected


class Fake:
    """A source double."""

    def __init__(self, name, postings=(), error=None, company=None, gate=None, started=None):
        self.name, self.postings, self.error = name, list(postings), error
        self.company, self.gate, self.started, self.calls = company, gate, started, 0

    def fetch(self):
        self.calls += 1
        if self.started:
            self.started.set()
        if self.gate:
            self.gate.wait(10)
        if self.error:
            raise self.error
        return list(self.postings)


class Recorder:
    def __init__(self, fail=False):
        self.sent, self.fail = [], fail

    def __call__(self, title, body):
        if self.fail:
            raise RuntimeError("no display")
        self.sent.append((title, body))


def board(company="Zenwork", n=1, title="Backend Software Engineer Intern, Summer 2027",
          description=DESC, posted="2026-11-27", **kwargs):
    return JobPosting(
        source="greenhouse", company=company, title=title,
        url=f"https://boards.greenhouse.io/{company.lower()}/jobs/{n}",
        external_id=str(n), description=description, posted_at=posted, **kwargs)


def add_person(path, n, headline, status="connected", **stamps):
    conn = store.connect(path)
    legacy_db.add_prospect(conn, f"Person {n}", f"https://www.linkedin.com/in/person{n}",
                           None, headline)
    sets = {"status": status, **stamps}
    conn.execute("UPDATE prospects SET " + ", ".join(f"{k} = ?" for k in sets)
                 + " WHERE profile_url LIKE ?", (*sets.values(), f"%/person{n}"))
    conn.commit()
    conn.close()


def query(path, sql, params=()):
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    try:
        return conn.execute(sql, params).fetchall()
    finally:
        conn.close()


def run(settings, db, sources, send=None, **kwargs):
    kwargs.setdefault("now", NOW)
    return sync.run_sync(settings, db, sources=sources, send=send or Recorder(), **kwargs)


def tree(path):
    return sorted(p.name for p in Path(path).iterdir())


# --- the whole path ---------------------------------------------------------------

def test_board_and_alert_email_to_one_notification_and_recorded_outcome(tmp_path, settings, db):
    add_person(db, 1, "Software Engineer @ Zenwork", connected_at="2026-01-05T09:00:00")
    eml = tmp_path / "alerts"
    eml.mkdir()
    for name in ("alert_text.eml", "alert_html_only.eml", "non_linkedin.eml"):
        shutil.copy(FIXTURES / name, eml / name)
    sender = Recorder()

    result = run(settings, db, [Fake("greenhouse:zenwork", [board()], company="Zenwork"),
                                EmlDirSource(eml)], sender)

    assert result["status"] == "ok" and len(result["new_jobs"]) == 5
    assert all(s["ok"] for s in result["sources"])
    # One notification: the described, eligible board job. Alert emails have no
    # description, so they are 'review' and score below the notify bar.
    assert result["notified"] == 1 and len(sender.sent) == 1
    title, body = sender.sent[0]
    assert "Zenwork" in title and "Person 1" in body and "review-jobs --job" in body
    assert "boards.greenhouse.io/zenwork/jobs/1" in body and "2026-12-15" in body
    zen = query(db, "SELECT * FROM jobs WHERE company = 'Zenwork'")[0]
    assert zen["status"] == "new" and zen["eligibility"] == "eligible"
    drafts = query(db, "SELECT kind, status FROM drafts")
    assert [(d["kind"], d["status"]) for d in drafts] == [("referral_request", "open")]
    review_status = {r["status"] for r in query(db, "SELECT status FROM jobs WHERE id != ?", (zen["id"],))}
    assert review_status == {"review"}

    out = []
    code = commands.main(["record-outcome", "message_sent", "--job", str(zen["id"]),
                          "--db", str(db), "--config", str(tmp_path / "none.json")], out=out.append)
    assert code == 0
    assert query(db, "SELECT messaged_at FROM prospects")[0]["messaged_at"]
    assert query(db, "SELECT status FROM drafts")[0]["status"] == "sent"
    assert query(db, "SELECT follow_up_due FROM outreach")[0]["follow_up_due"]


def test_repeated_runs_change_nothing(settings, db):
    add_person(db, 1, "Software Engineer @ Zenwork", connected_at="2026-01-05T09:00:00")
    sender = Recorder()
    sources = [Fake("greenhouse:zenwork", [board(), board("Orphan", 2)])]
    first = run(settings, db, sources, sender)
    counts = lambda: [query(db, f"SELECT COUNT(*) c FROM {t}")[0]["c"]
                      for t in ("jobs", "drafts", "job_contacts", "outreach", "notifications")]
    before = counts()
    second = run(settings, db, sources, sender, now=NOW + timedelta(hours=1))
    assert second["new_jobs"] == [] and second["notified"] == 0
    assert counts() == before and first["notified"] == 2 and len(sender.sent) == 2


def test_no_contact_gives_search_links_and_add_command(tmp_path, settings, db):
    sender = Recorder()
    run(settings, db, [Fake("greenhouse:orphan", [board("Orphan", 2)])], sender)
    assert "No contact yet" in sender.sent[0][1]
    assert query(db, "SELECT COUNT(*) c FROM drafts")[0]["c"] == 0
    out = []
    commands.main(["review-jobs", "--no-interactive", "--db", str(db),
                   "--config", str(tmp_path / "none.json")], out=out.append)
    text = "\n".join(out)
    assert "linkedin.com/search/results/people" in text
    assert 'python cli.py add-contact "NAME" PROFILE_URL --company "Orphan" --job 1' in text


def test_uncertain_eligibility_is_flagged_for_review(tmp_path, settings, db):
    settings["watchlist"] = ["Initech"]  # lifts an alert-only job over the notify bar
    sender = Recorder()
    run(settings, db, [EmlDirSource(FIXTURES)], sender)
    unclear = query(db, "SELECT * FROM jobs WHERE company = 'Initech'")[0]
    assert unclear["eligibility"] == "unclear" and unclear["status"] == "review"
    assert unclear["score"] >= settings["high_fit_score"]
    assert len(sender.sent) == 1 and "Initech" in sender.sent[0][0]
    out = []
    review.review_jobs(store.connect(db), settings, job_id=unclear["id"], now=NOW, out=out.append)
    assert "CHECK ELIGIBILITY" in "\n".join(out)


def test_one_failing_source_and_one_bad_posting_do_not_stop_the_run(settings, db):
    broken = Fake("greenhouse:down", error=SourceError("HTTP 503", 503))
    crashing = Fake("lever:crash", error=KeyError("secret-token-in-url"))
    bad = JobPosting(source="greenhouse", company="Zenwork", title=None, url="https://x.test/1")
    good = Fake("greenhouse:ok", [bad, board()])
    result = run(settings, db, [broken, crashing, good])
    by_name = {s["name"]: s for s in result["sources"]}
    assert by_name["greenhouse:down"]["error"] == "SourceError: HTTP 503"
    assert by_name["lever:crash"]["error"] == "KeyError"  # class only, never the message
    assert by_name["greenhouse:ok"]["ok"] and by_name["greenhouse:ok"]["failed_postings"] == 1
    assert len(result["new_jobs"]) == 1
    runs = {r["source"]: r for r in query(db, "SELECT * FROM source_runs")}
    assert runs["greenhouse:down"]["ok"] == 0 and runs["greenhouse:ok"]["new_jobs"] == 1
    assert "secret" not in json.dumps([dict(r) for r in runs.values()])


def test_watchlist_company_is_fetched_first(settings, db):
    settings["watchlist"] = ["Zenwork"]
    order = []

    class Spy(Fake):
        def fetch(self):
            order.append(self.name)
            return []

    run(settings, db, [Spy("greenhouse:other", company="Other"),
                       Spy("greenhouse:zenwork", company="Zenwork")])
    assert order == ["greenhouse:zenwork", "greenhouse:other"]


def test_due_follow_up_is_queued_by_a_later_sync(settings, db):
    add_person(db, 1, "Software Engineer @ Zenwork", connected_at="2026-01-05T09:00:00")
    sources = [Fake("greenhouse:zenwork", [board()])]
    run(settings, db, sources, now=NOW - timedelta(days=8))
    conn = store.connect(db)
    record_outcome(conn, "message_sent", settings, job_id=1, now=NOW - timedelta(days=8))
    conn.close()
    result = run(settings, db, sources, now=NOW)
    assert len(result["follow_ups"]) == 1
    assert query(db, "SELECT kind FROM drafts WHERE status = 'open'")[0]["kind"] == "follow_up"


# --- concurrency --------------------------------------------------------------------

def test_lock_held_means_skip_without_touching_sources(settings, db):
    source = Fake("greenhouse:zenwork", [board()])
    with sync.sync_lock(db) as held:
        assert held
        result = run(settings, db, [source])
    assert result == {"status": "skipped", "reason": "locked", "dry_run": False}
    assert source.calls == 0
    assert run(settings, db, [source])["status"] == "ok"  # released afterwards


def test_overlapping_runs_in_two_threads(settings, db):
    gate, started = threading.Event(), threading.Event()
    slow = Fake("greenhouse:slow", [board()], gate=gate, started=started)
    results = []
    worker = threading.Thread(target=lambda: results.append(run(settings, db, [slow])))
    worker.start()
    assert started.wait(10)
    second = run(settings, db, [Fake("greenhouse:other", [board("Other", 9)])])
    gate.set()
    worker.join(30)
    assert second["status"] == "skipped" and results[0]["status"] == "ok"
    assert query(db, "SELECT COUNT(*) c FROM jobs")[0]["c"] == 1


def test_overlapping_runs_across_processes(settings, db):
    code = ("import sys; sys.path.insert(0, sys.argv[1])\n"
            "from jobs import sync\n"
            "with sync.sync_lock(sys.argv[2]) as held:\n"
            "    print('held' if held else 'nolock', flush=True)\n"
            "    sys.stdin.readline()\n")
    proc = REAL_POPEN([sys.executable, "-c", code, str(REPO), str(db)], stdin=subprocess.PIPE,
                      stdout=subprocess.PIPE, text=True)
    try:
        assert proc.stdout.readline().strip() == "held"
        source = Fake("greenhouse:zenwork", [board()])
        assert run(settings, db, [source])["status"] == "skipped" and source.calls == 0
    finally:
        proc.communicate("\n", timeout=30)
    assert run(settings, db, [source])["status"] == "ok"


# --- migration and dry run ----------------------------------------------------------

OLD_ROWS = [
    (1, "Old One", "https://www.linkedin.com/in/old1", "Acme", "Engineer @ Acme", "messaged",
     "2025-03-01T10:00:00", "2025-03-03T11:00:00", "2025-03-05T12:00:00"),
    (2, "Old Two", "https://www.linkedin.com/in/old2", "Globex", "Dev", "queued", None, None, None),
]


def make_old_db(path):
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE prospects (id INTEGER PRIMARY KEY, name TEXT NOT NULL, "
        "profile_url TEXT NOT NULL UNIQUE, company TEXT, title TEXT, "
        "status TEXT NOT NULL DEFAULT 'queued', connection_sent_at TEXT, "
        "connected_at TEXT, messaged_at TEXT)")
    conn.executemany("INSERT INTO prospects VALUES (?,?,?,?,?,?,?,?,?)", OLD_ROWS)
    conn.commit()
    conn.close()


def test_old_schema_database_migrates_and_keeps_rows_and_timestamps(settings, db):
    make_old_db(db)
    run(settings, db, [Fake("greenhouse:zenwork", [board()])])
    rows = query(db, "SELECT id,name,profile_url,company,title,status,connection_sent_at,"
                     "connected_at,messaged_at FROM prospects ORDER BY id")
    assert [tuple(r) for r in rows] == OLD_ROWS
    assert query(db, "PRAGMA user_version")[0][0] == store.SCHEMA_VERSION
    assert "outreach_owner" in query(db, "SELECT * FROM prospects").pop(0).keys()
    assert Path(f"{db}.pre-jobs.bak").exists()  # the legacy migration's own safety copy


@pytest.mark.parametrize("old_schema", [True, False])
def test_dry_run_leaves_the_database_byte_identical_and_sends_nothing(settings, db, tmp_path, old_schema):
    if old_schema:
        make_old_db(db)
    else:
        add_person(db, 1, "Software Engineer @ Zenwork", connected_at="2026-01-05T09:00:00")
        run(settings, db, [Fake("greenhouse:zenwork", [board()])])
    before, listing = db.read_bytes(), tree(db.parent)
    sender, lines = Recorder(), []
    result = run(settings, db, [Fake("greenhouse:fresh", [board("Fresh", 7)])], sender,
                 dry_run=True, out=lines.append)
    assert db.read_bytes() == before and tree(db.parent) == listing  # no bak, no lock file
    assert sender.sent == [] and result["dry_run"] and len(result["new_jobs"]) == 1
    text = "\n".join(lines)
    assert "would add job" in text and "would notify" in text


def test_dry_run_with_no_database_creates_nothing(settings, tmp_path):
    folder = tmp_path / "empty"
    folder.mkdir()
    result = run(settings, folder / "state.db", [Fake("greenhouse:x", [board()])], dry_run=True)
    assert len(result["new_jobs"]) == 1 and tree(folder) == []


def test_dry_run_skips_gmail_because_refreshing_its_token_writes(settings, db):
    settings["sources"]["gmail"]["enabled"] = True
    sources, skipped = sync.build_sources(settings, dry_run=True)
    assert sources == [] and skipped == ["gmail"]


def test_build_sources_from_settings_and_filters(settings, tmp_path):
    settings["sources"]["greenhouse"] = [{"company": "A", "board": "a"}, {"oops": 1}]
    settings["sources"]["lever"] = [{"company": "B", "site": "b"}]
    names = [s.name for s in sync.build_sources(settings)[0]]
    assert names == ["greenhouse:a", "greenhouse:#1", "lever:b"]
    assert [s.name for s in sync.build_sources(settings, only="lever")[0]] == ["lever:b"]
    assert [s.name for s in sync.build_sources(settings, only="greenhouse:a")[0]] == ["greenhouse:a"]
    assert [s.name for s in sync.build_sources(settings, eml_dir=tmp_path)[0]] == ["eml"]
    with pytest.raises(ValueError):
        sync.build_sources(settings, only="nope")


# --- notifications --------------------------------------------------------------------

def test_failed_notification_releases_the_claim_and_is_retried(settings, db):
    sources = [Fake("greenhouse:zenwork", [board()])]
    failing = Recorder(fail=True)
    first = run(settings, db, sources, failing)
    assert first["notified"] == 0 and first["notify_failed"] == 1
    assert query(db, "SELECT COUNT(*) c FROM notifications")[0]["c"] == 0
    working = Recorder()
    second = run(settings, db, sources, working, now=NOW + timedelta(hours=1))
    assert second["notified"] == 1 and len(working.sent) == 1
    third = run(settings, db, sources, working, now=NOW + timedelta(hours=2))
    assert third["notified"] == 0 and len(working.sent) == 1  # one per job, ever


def test_at_most_max_per_run_highest_score_first_rest_next_run(settings, db):
    settings["watchlist"] = ["Co6", "Co7"]  # +10 each, so they must go first
    postings = [board(f"Co{i}", i) for i in range(1, 8)]
    sender = Recorder()
    first = run(settings, db, [Fake("greenhouse:all", postings)], sender)
    assert first["notified"] == 5
    assert {t for t, _ in sender.sent[:2]} == {"New fit: Backend Software Engineer Intern, "
                                               "Summer 2027 at Co6", "New fit: Backend Software "
                                               "Engineer Intern, Summer 2027 at Co7"}
    second = run(settings, db, [Fake("greenhouse:all", postings)], sender, now=NOW + timedelta(hours=1))
    assert second["notified"] == 2 and len(sender.sent) == 7


def test_notifications_can_be_disabled(settings, db):
    settings["notify"]["enabled"] = False
    sender = Recorder()
    run(settings, db, [Fake("greenhouse:zenwork", [board()])], sender)
    assert sender.sent == []


def test_message_has_urgency_policy_and_backup_when_short(settings, db):
    add_person(db, 1, "Software Engineer @ Zenwork", connected_at="2026-01-05T09:00:00")
    add_person(db, 2, "Backend Engineer at Zenwork", status="queued")
    add_person(db, 3, "University Recruiter @ Zenwork", status="queued")
    conn = store.connect(db)
    conn.execute("INSERT INTO company_policies VALUES ('zenwork','Zenwork',1,'careers page',?)",
                 (store.now_iso(NOW),))
    conn.commit()
    conn.close()
    settings["urgency"]["fast_moving_companies"] = ["Zenwork"]
    sender = Recorder()
    run(settings, db, [Fake("greenhouse:zenwork", [board()])], sender)
    body = sender.sent[0][1]
    assert "Policy: Get the referral before applying (verified policy)" in body
    assert "fast-moving company" in body
    assert "Backup:" in body and "Recruiter:" in body and len(body) <= notify.BODY_LIMIT


def test_toast_passes_text_by_environment_and_fails_on_nonzero(monkeypatch):
    seen = {}

    def fake_run(args, env=None, **kwargs):
        seen.update(args=args, env=env)
        return subprocess.CompletedProcess(args, 0)

    monkeypatch.setattr(subprocess, "run", fake_run)
    title, body = 'Evil "$(calc)" <x>', "line 1\nline 2 \U0001F680"
    notify.toast(title, body)
    assert seen["env"]["JOBS_TOAST_TITLE"] == title and seen["env"]["JOBS_TOAST_BODY"] == body
    assert title not in " ".join(seen["args"]) and "-EncodedCommand" in seen["args"]
    assert "CreateTextNode($env:JOBS_TOAST_TITLE)" in notify.TOAST_SCRIPT
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 1))
    with pytest.raises(RuntimeError):
        notify.toast("t", "b")
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: (_ for _ in ()).throw(OSError("x")))
    with pytest.raises(RuntimeError):
        notify.toast("t", "b")


# --- priority over the rotation -----------------------------------------------------------

def test_rotation_should_yield_is_read_only_and_exact(settings, db):
    assert priority.rotation_should_yield(db, settings, NOW) == []  # no file
    assert not db.exists()
    make_old_db(db)
    before = db.read_bytes()
    assert priority.rotation_should_yield(db, settings, NOW) == []  # tables absent
    assert db.read_bytes() == before and tree(db.parent) == ["jobs.db"]

    run(settings, db, [Fake("greenhouse:all", [board("A", 1), board("B", 2),
                                               board("C", 3, title="Senior Backend Engineer")])])
    ids = priority.rotation_should_yield(db, settings, NOW)
    assert len(ids) == 2  # the senior role was rejected
    snapshot = db.read_bytes()
    assert priority.rotation_should_yield(db, settings, NOW) == ids
    assert db.read_bytes() == snapshot

    conn = store.connect(db)
    record_outcome(conn, "dismissed", settings, job_id=ids[0], now=NOW)  # touched
    conn.close()
    assert priority.rotation_should_yield(db, settings, NOW) == [ids[1]]
    assert priority.rotation_should_yield(db, settings, NOW + timedelta(days=4)) == []  # window
    settings["pause_rotation_for_new_openings"] = False
    assert priority.rotation_should_yield(db, settings, NOW) == []


# --- review ------------------------------------------------------------------------------

class FakeIO:
    def __init__(self, keys, lines=(), edited=None):
        self.keys, self.lines, self.edited = iter(keys), iter(lines), edited
        self.copied, self.opened = [], []

    def key(self, prompt):
        return next(self.keys, "q")

    def line(self, prompt):
        return next(self.lines, "")

    def copy(self, text):
        self.copied.append(text)

    def open_urls(self, urls):
        self.opened.extend(urls)

    def edit(self, text):
        return self.edited


def seeded(settings, db):
    add_person(db, 1, "Software Engineer @ Zenwork", connected_at="2026-01-05T09:00:00")
    run(settings, db, [Fake("greenhouse:zenwork", [board()])])
    return store.connect(db)


def test_interactive_review_copy_open_edit_and_log_the_send(settings, db):
    conn = seeded(settings, db)
    io_ = FakeIO(["c", "o", "e", "s"], edited="Hi Person, a shorter ask. Thanks, Sam")
    lines = []
    review.review_jobs(conn, settings, interactive=True, now=NOW, out=lines.append, io=io_)
    assert len(io_.copied) == 1 and io_.copied[0].startswith("Hi Person,")
    assert "referring me" in io_.copied[0] and "Backend Software Engineer Intern" in io_.copied[0]
    assert "https://www.linkedin.com/in/person1" in io_.opened[0] and "greenhouse" in io_.opened[1]
    draft = conn.execute("SELECT * FROM drafts").fetchone()
    assert draft["edited"] == 1 and draft["status"] == "sent" and "shorter ask" in draft["body"]
    assert conn.execute("SELECT event FROM job_events").fetchone()["event"] == "message_sent"


def test_unsafe_urls_are_never_opened():
    assert review.safe_urls(["javascript:alert(1)", "file:///c:/x", "https://a.test/x",
                             "http://b.test", "", None, "//c.test"]) == ["https://a.test/x", "http://b.test"]


def test_log_send_event_per_draft_kind(settings, db):
    assert review.SEND_EVENT == {"connection_note": "connection_requested",
                                 "referral_request": "message_sent",
                                 "recruiter_message": "message_sent",
                                 "follow_up": "follow_up_sent"}


def test_requested_connection_note_shows_as_waiting_not_to_send_again(settings, db):
    add_person(db, 1, "Software Engineer @ Zenwork", status="queued")
    run(settings, db, [Fake("greenhouse:zenwork", [board()])])
    conn = store.connect(db)
    assert conn.execute("SELECT kind FROM drafts").fetchone()["kind"] == "connection_note"
    lines = []
    review.review_jobs(conn, settings, now=NOW, out=lines.append)
    assert any("draft #1 [connection_note]" in line for line in lines)
    record_outcome(conn, "connection_requested", settings, job_id=1, outreach_id=1, now=NOW)
    lines.clear()
    io_ = FakeIO(["a"])
    review.review_jobs(conn, settings, interactive=True, now=NOW, out=lines.append, io=io_)
    text = "\n".join(lines)
    assert "waiting for acceptance" in text and "[connection_note]" not in text
    assert io_.copied == []
    # The user later records that they accepted: the note becomes a referral request.
    assert [r["kind"] for r in conn.execute("SELECT kind FROM drafts WHERE status = 'open'")] == ["referral_request"]


def test_queue_order_priority_then_deadline_then_score(settings, db):
    settings["watchlist"] = ["Hi"]
    soon = board("Soon", 1, description=DESC.replace("December 15, 2026", "December 1, 2026"))
    late = board("Late", 2)
    old = board("Old", 3, posted="2026-11-01T00:00:00")  # outside the priority window
    run(settings, db, [Fake("greenhouse:all", [late, old, soon, board("Hi", 4)])])
    conn = store.connect(db)
    order = [r["company"] for r in review.queue_order(conn, settings, NOW)]
    assert order[0] == "Soon" and order[-1] == "Old"
    assert order.index("Hi") < order.index("Late")  # same priority tier: higher score first


def test_dismiss_key_records_a_job_dismissal(settings, db):
    conn = seeded(settings, db)
    review.review_jobs(conn, settings, interactive=True, now=NOW, out=lambda *_: None,
                       io=FakeIO(["d"]))
    assert conn.execute("SELECT status FROM jobs").fetchone()["status"] == "dismissed"
    assert conn.execute("SELECT status FROM drafts").fetchone()["status"] == "cancelled"


def test_print_survives_a_cp1252_console(settings, db, monkeypatch):
    run(settings, db, [Fake("greenhouse:zenwork", [board(title="Backend Engineer Intern \U0001F680")])])
    stream = io.TextIOWrapper(io.BytesIO(), encoding="cp1252")
    monkeypatch.setattr(sys, "stdout", stream)
    conn = store.connect(db)
    review.review_jobs(conn, settings, now=NOW)
    review.view_jobs(conn)
    stream.flush()
    assert "Backend Engineer Intern" in stream.buffer.getvalue().decode("cp1252")


def test_priority_flag_and_verified_policy_advice_in_the_card(settings, db):
    conn = seeded(settings, db)
    commands.main(["set-company-policy", "Zenwork", "--referral-before-apply", "yes",
                   "--evidence", "stated on the careers page", "--db", str(db)], out=lambda *_: None)
    lines = []
    review.review_jobs(conn, settings, now=NOW, out=lines.append)
    text = "\n".join(lines)
    assert "[PRIORITY]" in text and "ADVICE: Get the referral before applying (verified policy)" in text
    assert "Person 1" in text and "https://www.linkedin.com/in/person1" in text and "why:" in text


# --- commands -------------------------------------------------------------------------------

def cli(db, tmp_path, *argv, **inject):
    out = []
    # The identity the tool used to default to, kept outside tmp_path so tests
    # that snapshot tmp_path still see an untouched tree.
    config_dir = tmp_path.with_name(tmp_path.name + "-cfg")
    config_dir.mkdir(exist_ok=True)
    config = config_dir / "identity.json"
    config.write_text(json.dumps({
        "graduation": "2027-12", "school_short": "CCNY",
        "college_names": ["CCNY", "City College of New York", "City College"],
    }), encoding="utf-8")
    code = commands.main([*argv, "--db", str(db), "--config", str(config)],
                         out=out.append, **inject)
    return code, "\n".join(out)


def test_set_company_policy_requires_evidence(db, tmp_path):
    with pytest.raises(SystemExit):
        cli(db, tmp_path, "set-company-policy", "Zenwork", "--referral-before-apply", "yes")
    code, text = cli(db, tmp_path, "set-company-policy", "Zenwork",
                     "--referral-before-apply", "yes", "--evidence", "   ")
    assert code == 2 and "--evidence" in text
    assert query(db, "SELECT COUNT(*) c FROM company_policies")[0]["c"] == 0
    assert cli(db, tmp_path, "set-company-policy", "Zenwork", "--referral-before-apply", "no",
               "--evidence", "recruiter email")[0] == 0


def posting_json(**over):
    item = {"id": 77, "title": "Backend Software Engineer Intern", "company_name": "Fetchco",
            "absolute_url": "https://boards.greenhouse.io/fetchco/jobs/77", "content": "",
            "location": {"name": "Remote"}}
    item.update(over)
    return item


class Opener:
    def __init__(self, payload):
        self.payload, self.urls = payload, []

    def __call__(self, request, timeout=None):
        self.urls.append(request.full_url)
        return io.BytesIO(json.dumps(self.payload).encode())


def test_add_job_fetches_greenhouse_and_reports_the_decision(db, tmp_path):
    item = posting_json(content=DESC.replace("<", "&lt;"))
    opener = Opener(item)
    code, text = cli(db, tmp_path, "add-job", "https://boards.greenhouse.io/fetchco/jobs/77?gh_src=x",
                     opener=opener)
    assert code == 0 and opener.urls == ["https://boards-api.greenhouse.io/v1/boards/fetchco/jobs/77"]
    assert "Decision: new (eligibility eligible" in text and "Graduation window includes" in text
    again = cli(db, tmp_path, "add-job", "https://boards.greenhouse.io/fetchco/jobs/77", opener=opener)[1]
    assert "already known" in again


def test_add_job_manual_needs_title_and_company_and_force_is_sticky(db, tmp_path, settings):
    code, text = cli(db, tmp_path, "add-job", "https://example.test/careers/1")
    assert code == 2 and "--title and --company" in text
    code, text = cli(db, tmp_path, "add-job", "https://example.test/careers/2",
                     "--title", "Senior Backend Engineer", "--company", "Zenwork")
    assert code == 0 and "Decision: rejected" in text and "seniority title" in text
    assert "--force" in text
    code, text = cli(db, tmp_path, "add-job", "https://example.test/careers/2",
                     "--title", "Senior Backend Engineer", "--company", "Zenwork", "--force")
    assert "Decision: review" in text
    conn = store.connect(db)
    again = sync.ingest(conn, JobPosting("manual", "Zenwork", "Senior Backend Engineer",
                                         "https://example.test/careers/2"), settings, NOW)
    assert again[1] is False
    assert conn.execute("SELECT status FROM jobs").fetchone()["status"] == "review"


def test_add_job_description_file_and_fetch_failure(db, tmp_path):
    desc = tmp_path / "desc.txt"
    desc.write_text(DESC + " \U0001F680", encoding="utf-8")
    code, text = cli(db, tmp_path, "add-job", "https://example.test/careers/3", "--title",
                     "Backend Software Engineer Intern", "--company", "Zenwork",
                     "--description-file", str(desc))
    assert code == 0 and "Decision: new" in text

    def down(request, timeout=None):
        raise OSError("offline")

    code, text = cli(db, tmp_path, "add-job", "https://boards.greenhouse.io/x/jobs/5", opener=down)
    assert code == 1 and "Could not fetch" in text


def test_add_contact_with_job_runs_prepare_and_confirm_contact_verifies(db, tmp_path, settings):
    run(settings, db, [Fake("greenhouse:zenwork", [board()])])
    assert query(db, "SELECT COUNT(*) c FROM drafts")[0]["c"] == 0
    code, text = cli(db, tmp_path, "add-contact", "Pat Example", "https://www.linkedin.com/in/pat",
                     "--company", "Zenwork", "--job", "1", "--connected", "--ccny")
    assert code == 0 and "1 new draft(s)" in text
    assert query(db, "SELECT kind FROM drafts")[0]["kind"] == "referral_request"
    add_person(db, 9, "Engineer", status="queued", company="Zenwork")
    code, text = cli(db, tmp_path, "confirm-contact", "2", "--company", "Zenwork", "--mutual", "Lee")
    assert code == 0
    fact = query(db, "SELECT verified, mutual FROM contact_facts WHERE prospect_id = 2")[0]
    assert fact["verified"] == 1 and fact["mutual"] == "Lee"


def test_draft_job_force_new_overrides_the_existing_conversation_block(db, tmp_path, settings):
    add_person(db, 1, "Software Engineer @ Zenwork", status="messaged",
               messaged_at="2026-11-01T09:00:00", connected_at="2026-10-01T09:00:00")
    add_person(db, 2, "Backend Engineer @ Zenwork", status="queued")
    run(settings, db, [Fake("greenhouse:zenwork", [board()])])
    assert query(db, "SELECT COUNT(*) c FROM drafts")[0]["c"] == 0
    code, text = cli(db, tmp_path, "draft-job", "1")
    assert "already contacted" in text and "--force-new" in text
    code, text = cli(db, tmp_path, "draft-job", "1", "--force-new")
    assert code == 0 and "new draft(s)" in text and query(db, "SELECT COUNT(*) c FROM drafts")[0]["c"] >= 1
    assert cli(db, tmp_path, "draft-job", "99")[0] == 2


def test_edit_draft_and_record_outcome_commands(db, tmp_path, settings):
    add_person(db, 1, "Software Engineer @ Zenwork", status="queued")
    run(settings, db, [Fake("greenhouse:zenwork", [board()])])
    code, _ = cli(db, tmp_path, "edit-draft", "1", "--text", "Hi, short note.")
    assert code == 0 and query(db, "SELECT body, edited FROM drafts")[0]["body"] == "Hi, short note."
    code, text = cli(db, tmp_path, "edit-draft", "1", "--text", "x" * 400)
    assert code == 2 and "limited to 300" in text
    assert cli(db, tmp_path, "edit-draft", "1", io=FakeIO([], edited="Edited in editor"))[0] == 0
    assert query(db, "SELECT body FROM drafts")[0]["body"] == "Edited in editor"
    code, text = cli(db, tmp_path, "record-outcome", "accepted")
    assert code == 2 and "Not recorded" in text
    assert cli(db, tmp_path, "record-outcome", "accepted", "--job", "1")[0] == 0
    assert query(db, "SELECT kind FROM drafts WHERE status = 'open'")[0]["kind"] == "referral_request"


def test_job_watchlist_shows_jobs_contacts_or_search_links(db, tmp_path, settings):
    cfg = tmp_path / "cfg.json"
    cfg.write_text(json.dumps({"watchlist": ["Zenwork", "Quiet Co"]}))
    add_person(db, 1, "Software Engineer @ Zenwork", connected_at="2026-01-05T09:00:00")
    run({**settings, "watchlist": ["Zenwork", "Quiet Co"]}, db,
        [Fake("greenhouse:zenwork", [board()])])
    out = []
    assert commands.main(["job-watchlist", "--db", str(db), "--config", str(cfg)], out=out.append) == 0
    text = "\n".join(out)
    assert "job #1" in text and "contact: Person 1" in text
    assert "no open qualifying jobs" in text and "nobody known there" in text


def test_view_jobs_filters_by_status(db, tmp_path, settings):
    run(settings, db, [Fake("greenhouse:all", [board(), board("Sr", 2, title="Senior Backend Engineer")])])
    assert "Zenwork" in cli(db, tmp_path, "view-jobs")[1]
    assert "Sr" not in cli(db, tmp_path, "view-jobs")[1]
    assert "Sr" in cli(db, tmp_path, "view-jobs", "--status", "rejected")[1]


def test_sync_command_dry_run_and_eml_dir(db, tmp_path):
    before = tree(tmp_path)
    code, text = cli(db, tmp_path, "sync-jobs", "--dry-run", "--eml-dir", str(FIXTURES))
    assert code == 0 and "would add job" in text and "Dry run: 4 new job(s)" in text
    assert tree(tmp_path) == before
    code, text = cli(db, tmp_path, "sync-jobs", "--eml-dir", str(FIXTURES), "--source", "eml")
    assert code == 0 and "4 new job(s)" in text
    assert cli(db, tmp_path, "sync-jobs", "--source", "nothing")[0] == 2


def test_gmail_login_command_uses_configured_files(db, tmp_path):
    cfg = tmp_path / "cfg.json"
    cfg.write_text(json.dumps({"sources": {"gmail": {"credentials_file": "c.json",
                                                      "token_file": "t.json"}}}))
    seen = []
    out = []
    code = commands.main(["gmail-login", "--db", str(db), "--config", str(cfg)], out=out.append,
                         login=lambda c, t: seen.append((c, t)))
    assert code == 0 and seen == [("c.json", "t.json")]


# --- the browser stays out of it -------------------------------------------------------------

def test_job_commands_never_import_the_browser(db, tmp_path):
    probe = (
        "import sys, runpy\n"
        "sys.argv = ['cli.py'] + sys.argv[1:]\n"
        "import cli\n"
        "try:\n    cli.main()\nexcept SystemExit as exc:\n    code = exc.code\n"
        "else:\n    code = 0\n"
        "print('BROWSER_LOADED' if 'browser_actions' in sys.modules else 'BROWSER_CLEAN')\n"
        "sys.exit(code or 0)\n"
    )
    cfg = str(tmp_path / "none.json")
    for argv in (["view-jobs"], ["job-watchlist"], ["review-jobs", "--no-interactive"],
                 ["sync-jobs", "--dry-run", "--eml-dir", str(FIXTURES)]):
        code, out, err = run_real([sys.executable, "-c", probe, *argv, "--db", str(db),
                                   "--config", cfg])
        assert code == 0, err
        assert "BROWSER_CLEAN" in out and "BROWSER_LOADED" not in out
    assert not Path(f"{db}.pre-jobs.bak").exists()


def test_cli_still_routes_existing_commands_to_the_browser_module():
    source = (REPO / "cli.py").read_text(encoding="utf-8")
    assert source.index("job_commands.NAMES") < source.index("import browser_actions\n\n    parser")
    assert "def load_config" in source and "async def cmd_daily_sequence" in source
