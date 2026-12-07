"""send-messages must not message people who aren't actually connected.

Local HTML only; every db write is redirected to a tmp_path database.
"""

import asyncio
import sys
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from playwright.async_api import async_playwright

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import browser_actions
import db
from test_connection_actions import profile_html

URL = "https://example.test/in/test-person/"
EXPERIENCE = (
    "<section><h2>Experience</h2><ul><li><p>Software Engineer</p>"
    "<p>Acme · Full-time</p><p>Jan 2025 - Present · 1 yr</p></li></ul></section>"
)
OLD = (datetime.now() - timedelta(days=5)).isoformat()


def seed(db_path, status="connected", connected_at=OLD, connection_sent_at=None):
    conn = db.get_conn(db_path)
    try:
        db.add_prospects(conn, [("Test Person", URL, None, "Engineer")])
        conn.execute(
            "UPDATE prospects SET status = ?, connected_at = ?, connection_sent_at = ?",
            (status, connected_at, connection_sent_at),
        )
        conn.commit()
        return conn.execute("SELECT id FROM prospects").fetchone()[0]
    finally:
        conn.close()


def row(db_path):
    conn = db.get_conn(db_path)
    try:
        return conn.execute("SELECT * FROM prospects").fetchone()
    finally:
        conn.close()


def run_message_users(tmp_path, monkeypatch, body, prospect_id, db_path):
    calls = {"thread": 0, "marked": 0}

    monkeypatch.setattr(
        browser_actions, "mark_messaged",
        lambda *a, **k: calls.__setitem__("marked", calls["marked"] + 1),
    )
    monkeypatch.setattr(
        browser_actions, "mark_not_connected_pending",
        lambda pid: db.mark_not_connected_pending(pid, db_path),
    )
    monkeypatch.setattr(
        browser_actions, "mark_not_connected_requeue",
        lambda pid: db.mark_not_connected_requeue(pid, db_path),
    )

    async def fake_thread(page):
        calls["thread"] += 1
        return None

    monkeypatch.setattr(browser_actions, "_open_message_thread", fake_thread)

    async def check():
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(channel="chrome", headless=True)
            try:
                page = await browser.new_page()
                await page.route("**/*", lambda route: route.fulfill(
                    content_type="text/html; charset=utf-8", body=body,
                ))
                await browser_actions.message_users(
                    page,
                    [{"id": prospect_id, "name": "Test Person", "profile_url": URL}],
                    "Hi {first_name}",
                )
            finally:
                await browser.close()

    asyncio.run(check())
    return calls


def test_pending_with_message_button_is_demoted_not_messaged(tmp_path, monkeypatch, capsys):
    db_path = str(tmp_path / "state.db")
    pid = seed(db_path)
    body = profile_html('<a>Message</a><button>Pending</button>', show_more=False)
    calls = run_message_users(tmp_path, monkeypatch, body, pid, db_path)

    assert calls == {"thread": 0, "marked": 0}
    r = row(db_path)
    assert r["status"] == "connection_sent"
    assert r["connected_at"] is None
    assert r["connection_sent_at"] == OLD
    assert "invite still pending" in capsys.readouterr().out


def test_pending_rendered_after_message_still_skipped(tmp_path, monkeypatch):
    db_path = str(tmp_path / "state.db")
    pid = seed(db_path)
    body = profile_html('<a>Message</a>', show_more=False).replace(
        "window.inlineClicks = 0;",
        "window.inlineClicks = 0;"
        "setTimeout(() => document.querySelector('#actions')"
        ".insertAdjacentHTML('beforeend', '<button>Pending</button>'), 300);",
    )
    calls = run_message_users(tmp_path, monkeypatch, body, pid, db_path)

    assert calls == {"thread": 0, "marked": 0}
    assert row(db_path)["status"] == "connection_sent"


def test_connect_with_message_button_is_requeued(tmp_path, monkeypatch, capsys):
    db_path = str(tmp_path / "state.db")
    pid = seed(db_path)
    body = profile_html('<a>Message</a><button>Connect</button>', show_more=False)
    calls = run_message_users(tmp_path, monkeypatch, body, pid, db_path)

    assert calls == {"thread": 0, "marked": 0}
    r = row(db_path)
    assert r["status"] == "queued"
    assert r["connected_at"] is None
    assert "not connected" in capsys.readouterr().out


def test_connected_profile_proceeds_to_thread(tmp_path, monkeypatch):
    db_path = str(tmp_path / "state.db")
    pid = seed(db_path)
    body = profile_html('<a>Message</a>', show_more=False).replace(
        "</main>", EXPERIENCE + "</main>"
    )
    calls = run_message_users(tmp_path, monkeypatch, body, pid, db_path)

    assert calls["thread"] == 1
    r = row(db_path)
    assert r["status"] == "connected"
    assert r["connected_at"] == OLD


def test_demote_pending_keeps_existing_connection_sent_at(tmp_path):
    db_path = str(tmp_path / "state.db")
    sent = "2026-09-01T10:00:00"
    pid = seed(db_path, connection_sent_at=sent)
    db.mark_not_connected_pending(pid, db_path)
    r = row(db_path)
    assert (r["status"], r["connected_at"], r["connection_sent_at"]) == (
        "connection_sent", None, sent,
    )


def test_demote_pending_falls_back_to_connected_at_then_now(tmp_path):
    db_path = str(tmp_path / "state.db")
    pid = seed(db_path)
    db.mark_not_connected_pending(pid, db_path)
    assert row(db_path)["connection_sent_at"] == OLD

    db_path2 = str(tmp_path / "state2.db")
    pid2 = seed(db_path2, connected_at=None)
    db.mark_not_connected_pending(pid2, db_path2)
    stamp = row(db_path2)["connection_sent_at"]
    assert datetime.fromisoformat(stamp) > datetime.now() - timedelta(minutes=1)


def test_demoted_rows_rejoin_the_right_queues(tmp_path):
    pending_db = str(tmp_path / "p.db")
    pid = seed(pending_db)
    db.mark_not_connected_pending(pid, pending_db)
    conn = db.get_conn(pending_db)
    try:
        assert [r["id"] for r in db.select_pending_connections(conn)] == [pid]
        assert db.select_prospects_to_message(conn, 10, 2) == []
    finally:
        conn.close()

    queue_db = str(tmp_path / "q.db")
    qid = seed(queue_db)
    db.mark_not_connected_requeue(qid, queue_db)
    conn = db.get_conn(queue_db)
    try:
        assert [r["id"] for r in db.select_prospects_to_connect(conn, 10)] == [qid]
        assert db.select_prospects_to_message(conn, 10, 2) == []
    finally:
        conn.close()


def test_connected_profile_without_current_role_is_not_messaged(tmp_path, monkeypatch, capsys):
    db_path = str(tmp_path / "state.db")
    pid = seed(db_path)
    body = profile_html('<a>Message</a>', show_more=False)
    calls = run_message_users(tmp_path, monkeypatch, body, pid, db_path)

    assert calls == {"thread": 0, "marked": 0}
    assert row(db_path)["status"] == "connected"
    assert "could not read a current role" in capsys.readouterr().out
