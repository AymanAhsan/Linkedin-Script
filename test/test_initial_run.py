"""Initial-run test: open a search URL, scrape everyone, queue them, check the DB.

Runs against a local HTML page that mimics LinkedIn's search-results markup, so
it needs no login and sends nothing to LinkedIn. The queue lives in a throwaway
SQLite file (never the real state.db), and is emptied and deleted when the test
ends, pass or fail.

    python test/test_initial_run.py
    pytest test/test_initial_run.py
"""

import asyncio
import json
import os
import sqlite3
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest
from playwright.async_api import async_playwright

import browser_actions
from db import blacklist_prospect, get_conn

PEOPLE = [
    ("Ada Lovelace", "https://www.linkedin.com/in/ada-lovelace", "Software Engineer at Stripe", "New York, NY", "connect"),
    ("Grace Hopper", "https://www.linkedin.com/in/grace-hopper", "SWE Intern at Datadog", "Boston, MA", "connect"),
    ("Alan Turing", "https://www.linkedin.com/in/alan-turing", "Software Engineer at Ramp", "New York, NY", "pending"),
]


def _card(name, url, headline, location, state):
    return f"""
    <div role="listitem">
      <p><a href="{url}?miniProfileUrn=abc">{name}</a> &bull; 2nd</p>
      <p>{headline}</p>
      <p>{location}</p>
      <a componentkey="ConnectButton_{state}" href="#">{state}</a>
    </div>"""


SEARCH_PAGE = "<html><body><main>{}</main></body></html>".format(
    "".join(_card(*p) for p in PEOPLE)
)


@pytest.fixture(autouse=True)
def config_file(tmp_path, monkeypatch):
    """Supply config through CONFIG_PATH; a fresh checkout has no config.json."""
    path = tmp_path / "test_config.json"
    path.write_text(json.dumps({
        "target_companies": ["Example Corp"],
        "titles": ["Software Engineer"],
        "message_template": "Hi {first_name}, how is {company}?",
    }), encoding="utf-8")
    monkeypatch.setenv("CONFIG_PATH", str(path))
    return path


@pytest.fixture
def db_path():
    """Temp queue database, cleared and removed however the test ends."""
    fd, path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    try:
        yield path
    finally:
        conn = get_conn(path)
        try:
            with conn:
                conn.execute("DELETE FROM prospects")
            leftover = conn.execute("SELECT COUNT(*) FROM prospects").fetchone()[0]
        finally:
            conn.close()
        Path(path).unlink(missing_ok=True)
        assert leftover == 0, "database was not cleared"


@pytest.fixture
def search_url(tmp_path):
    page = tmp_path / "search.html"
    page.write_text(SEARCH_PAGE, encoding="utf-8")
    return page.as_uri()


async def _scrape(url, *args):
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(channel="chrome", headless=True)
        try:
            page = await browser.new_page()
            await page.goto(url, wait_until="domcontentloaded")
            assert not browser_actions._blocked(page.url)
            return await browser_actions.get_users(page, *args)
        finally:
            await browser.close()


def test_linkedin_jobs_reads_visible_cards_with_ids_or_selection_links(tmp_path):
    html = tmp_path / "jobs.html"
    html.write_text("""
        <main>
          <div data-job-id="999999" hidden><strong>Hidden template</strong></div>
          <div data-occludable-job-id="123456">
            <strong>Backend Engineer Intern</strong>
            <span class="job-card-container__primary-description">Example Co</span>
            <time datetime="2026-12-04">Today</time>
          </div>
          <div role="listitem">
            <a href="https://www.linkedin.com/jobs/search/?currentJobId=234567">
              Applied AI Engineer
            </a>
            <a href="https://www.linkedin.com/company/another-example/">Another Example</a>
          </div>
        </main>
    """, encoding="utf-8")

    async def check():
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(channel="chrome", headless=True, timeout=10000)
            try:
                page = await browser.new_page()
                return await browser_actions._job_search_cards(page, html.as_uri())
            finally:
                await browser.close()

    rows = asyncio.run(check())
    assert [(row["id"], row["title"], row["company"]) for row in rows] == [
        ("123456", "Backend Engineer Intern", "Example Co"),
        ("234567", "Applied AI Engineer", "Another Example"),
    ]
    assert rows[0]["posted_at"] == "2026-12-04"


def test_initial_run_queues_everyone(search_url, db_path):
    users = asyncio.run(_scrape(search_url, db_path))
    assert len(users) == len(PEOPLE)

    browser_actions.queue_users(users, db_path)

    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute("SELECT * FROM prospects ORDER BY id").fetchall()
    finally:
        conn.close()

    assert len(rows) == len(PEOPLE)
    assert {r["profile_url"] for r in rows} == {p[1] for p in PEOPLE}
    for row, (name, url, headline, *_) in zip(rows, PEOPLE):
        assert row["name"] == name
        assert row["title"] == headline
        assert row["status"] == "queued"
        assert row["connected_at"] is None
        assert row["messaged_at"] is None


def test_queueing_twice_does_not_duplicate(search_url, db_path):
    users = asyncio.run(_scrape(search_url, db_path))
    browser_actions.queue_users(users, db_path)
    browser_actions.queue_users(users, db_path)

    conn = get_conn(db_path)
    try:
        count = conn.execute("SELECT COUNT(*) FROM prospects").fetchone()[0]
    finally:
        conn.close()
    assert count == len(PEOPLE)


def test_blacklisted_people_are_not_searchable(search_url, db_path):
    browser_actions.queue_users(asyncio.run(_scrape(search_url, db_path)), db_path)
    conn = get_conn(db_path)
    try:
        with conn:
            blacklist_prospect(conn, conn.execute(
                "SELECT id FROM prospects WHERE name = 'Ada Lovelace'").fetchone()[0])
    finally:
        conn.close()

    users = asyncio.run(_scrape(search_url, db_path))
    assert [u["name"] for u in users] == ["Grace Hopper", "Alan Turing"]


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-v"]))
