"""Tests for job-sequence: job search, then the daily sequence for those employers."""

import asyncio
import os
import sys
from contextlib import closing
from urllib.parse import unquote

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import browser_actions
import cli
import db
from jobs import contacts, store, sync
from jobs import settings as job_settings
from jobs.models import JobPosting


def add_job(conn, company, role_family="general", score=50, status="review"):
    posting = JobPosting(
        source="linkedin", company=company, title=f"{role_family} intern {score}",
        url=f"https://www.linkedin.com/jobs/view/{abs(hash((company, role_family, score)))}",
    )
    job_id, _ = store.upsert_job(conn, posting)
    with store.transaction(conn):
        conn.execute(
            "UPDATE jobs SET role_family = ?, score = ?, status = ? WHERE id = ?",
            (role_family, score, status, job_id),
        )


@pytest.fixture
def workdir(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    # The database lives at one absolute path now, not "state.db" in the cwd.
    monkeypatch.setenv("STATE_DB", str(tmp_path / "state.db"))
    monkeypatch.setattr(cli, "load_config", lambda: {})
    monkeypatch.setattr(job_settings, "load_settings", lambda *_: {})
    return tmp_path


def plan(limit=10):
    with closing(store.connect("state.db")) as conn:
        return cli._plan_people_searches(conn, {}, False, limit)


def test_plan_groups_open_jobs_by_employer_and_skips_the_rest(workdir):
    with closing(store.connect("state.db")) as conn:
        add_job(conn, "Meta", "backend", 60)
        add_job(conn, "Meta, Inc.", "ml", 55)
        add_job(conn, "Braze", "general", 90)
        add_job(conn, "Stealth Startup", score=99)
        add_job(conn, "Nope", status="rejected")
        add_job(conn, "Gone", status="dismissed")

    searches = plan()

    assert [s["company"] for s in searches] == ["Braze", "Meta"]
    assert searches[1]["titles"] == ["backend engineer", "machine learning engineer"]
    assert unquote(searches[1]["url"]).endswith(
        "keywords=backend engineer Meta OR machine learning engineer Meta")


def stub_stages(monkeypatch, calls):
    def stage(name):
        async def run(*_):
            calls.append(name)
        return run

    monkeypatch.setattr(cli, "_find_people_for_jobs", stage("people"))
    monkeypatch.setattr(cli, "find_queued_prospects", stage("connect"))
    monkeypatch.setattr(cli, "check_replies", stage("check-replies"))
    monkeypatch.setattr(cli, "send_due_messages", stage("send-messages"))


class FakeSource:
    name = "linkedin"

    def __init__(self, error=None):
        self.error = error

    def fetch(self):
        # Like the real source, this starts its own event loop.
        asyncio.run(asyncio.sleep(0))
        if self.error:
            raise self.error
        return []


def test_job_sequence_runs_every_stage_in_order(workdir, monkeypatch, capsys):
    calls = []
    stub_stages(monkeypatch, calls)
    monkeypatch.setattr(cli, "_linkedin_job_source", lambda _: FakeSource())

    cli.cmd_job_sequence()

    assert calls == ["people", "connect", "check-replies", "send-messages"]
    out = capsys.readouterr().out
    assert "source linkedin: fetched 0" in out
    assert "Job sequence complete." in out


def test_a_checkpoint_during_the_job_search_stops_everything(workdir, monkeypatch):
    calls = []
    stub_stages(monkeypatch, calls)
    error = sync.SourceError("LinkedIn showed a security checkpoint.")
    monkeypatch.setattr(cli, "_linkedin_job_source", lambda _: FakeSource(error))

    with pytest.raises(RuntimeError, match="security checkpoint"):
        cli.cmd_job_sequence()

    assert calls == []


def test_a_locked_job_search_stops_everything(workdir, monkeypatch):
    calls = []
    stub_stages(monkeypatch, calls)
    monkeypatch.setattr(cli, "_linkedin_job_source", lambda _: FakeSource())

    with sync.sync_lock("state.db") as held:
        assert held
        with pytest.raises(RuntimeError, match="Another job sync"):
            cli.cmd_job_sequence()

    assert calls == []


class FakePage:
    url = "about:blank"

    async def goto(self, url, **_):
        self.url = url


class FakeBrowser:
    async def new_page(self):
        return FakePage()

    async def close(self):
        pass


class FakePlaywright:
    async def __aenter__(self):
        return None

    async def __aexit__(self, *_):
        return False


def stub_browser(monkeypatch, get_users):
    async def launch(_):
        return FakeBrowser(), FakeBrowser()

    async def nothing(*_):
        pass

    monkeypatch.setattr(cli, "async_playwright", FakePlaywright)
    monkeypatch.setattr(browser_actions, "launch", launch)
    monkeypatch.setattr(browser_actions, "assert_logged_in", nothing)
    monkeypatch.setattr(browser_actions, "get_users", get_users)
    monkeypatch.setattr(cli.asyncio, "sleep", nothing)


def person(slug):
    return {"name": slug.title(), "headline": "Software Engineer",
            "profile_url": f"https://www.linkedin.com/in/{slug}/"}


def prospects():
    with closing(store.connect("state.db")) as conn:
        return [tuple(r) for r in conn.execute(
            "SELECT name, status, outreach_owner FROM prospects ORDER BY id")]


def test_people_are_queued_for_the_daily_flow_and_searches_rotate(workdir, monkeypatch):
    with closing(store.connect("state.db")) as conn:
        add_job(conn, "Braze", score=90)
        add_job(conn, "Meta", score=60)

    async def get_users(page, db_path):
        return [person("braze-dev" if "Braze" in page.url else "meta-dev")]

    stub_browser(monkeypatch, get_users)

    asyncio.run(cli._find_people_for_jobs({}, 1))

    assert prospects() == [("Braze-Dev", "queued", "sequence")]
    assert [s["company"] for s in plan()] == ["Meta", "Braze"]

    asyncio.run(cli._find_people_for_jobs({}, 1))

    assert [p[0] for p in prospects()] == ["Braze-Dev", "Meta-Dev"]


def test_later_job_syncs_leave_found_people_in_the_automatic_flow(workdir, monkeypatch):
    posting = JobPosting(
        source="linkedin", company="Braze", title="Software Engineering Intern",
        url="https://www.linkedin.com/jobs/view/1234567", description="Internship 2027",
    )
    # Graduation is user-supplied now; give one so "Internship 2027" is judged.
    settings = {**job_settings.DEFAULTS, "graduation": "2027-12"}
    with closing(store.connect("state.db")) as conn:
        job_id, _ = sync.ingest(conn, posting, settings)
        assert store.get_job(conn, job_id)["status"] == "review"

    async def get_users(page, db_path):
        return [dict(person("braze-dev"), headline="Software Engineer at Braze")]

    stub_browser(monkeypatch, get_users)
    asyncio.run(cli._find_people_for_jobs(settings, 5))

    def resync():
        with closing(store.connect("state.db")) as conn:
            sync.ingest(conn, posting, settings)
            return conn.execute("SELECT COUNT(*) FROM drafts").fetchone()[0]

    def due(select, *args):
        with closing(store.connect("state.db")) as conn:
            return len(select(conn, 5, *args))

    assert resync() == 0
    assert due(db.select_prospects_to_connect) == 1

    db.mark_connection_sent(1, "state.db")
    assert resync() == 0
    assert prospects() == [("Braze-Dev", "connection_sent", "sequence")]

    db.mark_connected(1, "state.db")
    assert resync() == 0
    assert due(db.select_prospects_to_message, 0) == 1

    # Once their follow-up has gone out, the job workflow may pick them up.
    db.mark_messaged(1, "Braze", "state.db")
    resync()
    assert prospects() == [("Braze-Dev", "messaged", "jobs")]


def test_a_contact_the_user_vouches_for_goes_to_the_job_workflow(workdir):
    # Graduation is user-supplied now; give one so "Internship 2027" is judged.
    settings = {**job_settings.DEFAULTS, "graduation": "2027-12"}
    with closing(store.connect("state.db")) as conn:
        add_job(conn, "Braze")
        url = "https://www.linkedin.com/in/known/"
        db.add_prospect(conn, "Known", url, None, "Software Engineer at Braze")
        with store.transaction(conn):
            db.keep_automatic(conn, [url])
        job = store.get_job(conn, 1)
        assert contacts.rank_contacts(conn, job, settings) == {}

        contacts.add_contact(conn, "Known", url, "Braze", settings)

        assert contacts.rank_contacts(conn, job, settings)["primary"]["name"] == "Known"


def test_a_checkpoint_during_people_search_queues_nobody(workdir, monkeypatch):
    with closing(store.connect("state.db")) as conn:
        add_job(conn, "Braze")

    async def get_users(page, db_path):
        page.url = "https://www.linkedin.com/checkpoint/challenge"
        return [person("someone")]

    stub_browser(monkeypatch, get_users)

    with pytest.raises(browser_actions.CheckpointError):
        asyncio.run(cli._find_people_for_jobs({}, 5))

    assert prospects() == []
    assert [s["company"] for s in plan()] == ["Braze"]


def test_dry_run_lists_searches_without_writing_or_browsing(workdir, monkeypatch, capsys):
    with closing(store.connect("state.db")) as conn:
        add_job(conn, "Braze")
    before = (workdir / "state.db").read_bytes()

    def forbidden(*_):
        raise AssertionError("a dry run must not search")

    monkeypatch.setattr(cli, "_linkedin_job_source", forbidden)
    monkeypatch.setattr(cli, "async_playwright", forbidden)

    cli.cmd_job_sequence(dry_run=True)

    assert "Braze: software engineer" in capsys.readouterr().out
    assert (workdir / "state.db").read_bytes() == before
