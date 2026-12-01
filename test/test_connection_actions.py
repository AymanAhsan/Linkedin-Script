"""Profile action regressions using local HTML; no account or network access."""

import asyncio
import sys
from pathlib import Path

import pytest
from playwright.async_api import async_playwright

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import browser_actions
import db


def profile_html(actions, delayed=False, show_more=True):
    more_html = """
        <button aria-label="More actions" aria-expanded="false" onclick="
          this.setAttribute('aria-expanded', 'true');
          window.moreClicks++; document.querySelector('[role=menu]').hidden=false;
        ">More</button>
    """
    return f"""
    <main>
      <section componentkey="com.linkedin.sdui.profile.card.refTestTopcard">
        <h2>Test Person</h2>
        <div id="actions">{'' if delayed else actions}</div>
        {more_html if show_more else ''}
        <div role="menu" hidden>
          <a role="menuitem" onclick="window.menuClicks++">Connect</a>
        </div>
      </section>
      <aside><button onclick="window.sidebarClicks++">Connect</button>
        <button>Follow</button></aside>
      <section><h2>Activity</h2><button>Follow</button></section>
    </main>
    <script>
      window.moreClicks = window.menuClicks = window.sidebarClicks = 0;
      window.inlineClicks = 0;
      {f'setTimeout(() => document.querySelector("#actions").innerHTML = `{actions}`, 100);' if delayed else ''}
    </script>
    """


@pytest.mark.parametrize(
    "actions,delayed,expected,more_clicks",
    [
        ('<button onclick="window.inlineClicks++">Connect</button>', False, "connect", 0),
        ('<a onclick="window.inlineClicks++">Connect</a><button>Follow</button>', False, "connect", 0),
        ('<button onclick="window.inlineClicks++">Connect</button>', True, "connect", 0),
        ('<a aria-label="Invite Test Person to connect" onclick="window.inlineClicks++"><span>Connect</span><span hidden>Test Person</span></a>', False, "connect", 0),
        ('<button>Pending</button>', False, "pending", 0),
        ('<a>Pending</a><button>Connect</button>', False, "pending", 0),
        ('<button>Follow</button>', False, "connect", 1),
        ('<button>Message</button>', False, None, 0),
    ],
)
def test_profile_actions(actions, delayed, expected, more_clicks):
    async def check():
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(channel="chrome", headless=True)
            try:
                page = await browser.new_page()
                await page.set_content(profile_html(actions, delayed))
                state, control = await browser_actions._find_connection_action(page)
                assert state == expected
                if control is not None:
                    await control.click()
                assert await page.evaluate("window.moreClicks") == more_clicks
                assert await page.evaluate("window.sidebarClicks") == 0
                assert await page.evaluate("window.menuClicks") == more_clicks
                assert await page.evaluate("window.inlineClicks") == (
                    1 if expected == "connect" and more_clicks == 0 else 0
                )
            finally:
                await browser.close()

    asyncio.run(check())


def test_pending_profile_leaves_queue_without_sending(tmp_path, monkeypatch, capsys):
    db_path = str(tmp_path / "state.db")
    profile_url = "https://example.test/in/test-person/"
    conn = db.get_conn(db_path)
    try:
        db.add_prospects(conn, [("Test Person", profile_url, None, "Engineer")])
        prospect_id = conn.execute("SELECT id FROM prospects").fetchone()[0]
    finally:
        conn.close()

    monkeypatch.setattr(
        browser_actions, "mark_connection_sent",
        lambda prospect_id: db.mark_connection_sent(prospect_id, db_path),
    )

    async def check():
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(channel="chrome", headless=True)
            try:
                page = await browser.new_page()
                await page.route("**/*", lambda route: route.fulfill(
                    content_type="text/html",
                    body=profile_html(
                        '<a componentkey="ConnectButton_test_pending">'
                        '<span>Pending</span><span hidden>Test Person</span></a>',
                        show_more=False,
                    ),
                ))
                await browser_actions.connect_users(
                    page, [{"id": prospect_id, "profile_url": profile_url}]
                )
                assert await page.evaluate("window.moreClicks") == 0
                assert await page.evaluate("window.menuClicks") == 0
                assert await page.evaluate("window.inlineClicks") == 0
            finally:
                await browser.close()

    asyncio.run(check())
    conn = db.get_conn(db_path)
    try:
        row = conn.execute("SELECT * FROM prospects").fetchone()
        assert row["status"] == "connection_sent"
        assert row["connection_sent_at"] is not None
        assert db.select_prospects_to_connect(conn, 10) == []
    finally:
        conn.close()
    assert "already pending" in capsys.readouterr().out


@pytest.mark.parametrize("message,prompt_delay", [("", 0), ("Hello", 0), ("", 200)])
def test_email_required_profile_leaves_queue(tmp_path, monkeypatch, message, prompt_delay):
    db_path = str(tmp_path / "state.db")
    profile_url = "https://example.test/in/test-person/"
    conn = db.get_conn(db_path)
    try:
        db.add_prospects(conn, [("Test Person", profile_url, None, "Engineer")])
        prospect_id = conn.execute("SELECT id FROM prospects").fetchone()[0]
    finally:
        conn.close()

    monkeypatch.setattr(
        browser_actions, "mark_email_required",
        lambda prospect_id: db.mark_email_required(prospect_id, db_path),
    )
    prompt = (
        "To verify this member knows you, please enter their email to connect. "
        'You can also include a personal note. <a href="#">Learn why</a>'
    )
    show_prompt = (
        f"setTimeout(() => document.querySelector('#prompt').hidden=false, {prompt_delay})"
    )
    html = profile_html(
        '<button onclick="document.querySelector(\'#dialog\').hidden=false; '
        f'{show_prompt}">Connect</button>',
        show_more=False,
    ) + f"""
    <div id="dialog" role="dialog" hidden>
      <p id="prompt" hidden>{prompt}</p>
      <input type="email">
      <button onclick="window.noteClicks = 1">Add a note</button>
      <button disabled>Send without a note</button>
    </div>
    """

    async def check():
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(channel="chrome", headless=True)
            try:
                page = await browser.new_page()
                await page.route("**/*", lambda route: route.fulfill(
                    content_type="text/html", body=html,
                ))
                await browser_actions.connect_users(
                    page, [{"id": prospect_id, "profile_url": profile_url, "message": message}]
                )
                assert await page.evaluate("window.noteClicks") is None
            finally:
                await browser.close()

    asyncio.run(check())
    conn = db.get_conn(db_path)
    try:
        assert conn.execute("SELECT COUNT(*) FROM prospects").fetchone()[0] == 0
        row = conn.execute("SELECT * FROM blacklist").fetchone()
        assert (row["name"], row["reason"]) == ("Test Person", "email_required")
        # Neither the exact URL nor a slash or case variant gets back in.
        for url in (profile_url, profile_url.rstrip("/").upper()):
            db.add_prospects(conn, [("Test Person", url, None, "Engineer")])
            db.add_prospect(conn, "Test Person", url)
            assert db.add_first_degree_prospects(
                conn, [{"name": "Test Person", "profile_url": url}]
            ) == {}
        assert conn.execute("SELECT COUNT(*) FROM prospects").fetchone()[0] == 0
        assert db.blacklisted_keys(db_path) == {db.profile_key(profile_url)}
    finally:
        conn.close()


def test_referral_invite_confirms_pending_on_profile():
    html = profile_html(
        '<button onclick="document.querySelector(\'#send\').hidden=false">Connect</button>'
        '<button id="send" hidden onclick="this.remove(); '
        "document.querySelector('#actions button').textContent='Pending'"
        '">Send without a note</button>',
        show_more=False,
    )

    async def check():
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(channel="chrome", headless=True)
            try:
                page = await browser.new_page()
                await page.route("**/*", lambda route: route.fulfill(
                    content_type="text/html", body=html,
                ))
                result = await browser_actions.send_connection_request(
                    page, "https://example.test/in/person/", confirm=True,
                )
                assert result == "sent"
            finally:
                await browser.close()

    asyncio.run(check())
