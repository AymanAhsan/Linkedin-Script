"""The follow-up message must name the right company/role and survive Windows.

Pure parsing tests plus local-HTML Playwright tests; no account or network.
"""

import asyncio
import json
import sys
from pathlib import Path

import pytest
from playwright.async_api import async_playwright

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import browser_actions
import cli

REPO = Path(__file__).resolve().parents[1]

TEMPLATE = (
    "Hey {first_name}, my name is Ayman, and I saw that you're working at "
    "{company} as {article} {role}. I'm a CS student at the City College of "
    "New York, and I want to break into Software Engineering and AI "
    "engineering. I wanted to learn about your journey and how you broke "
    "into tech"
)

# Activity post FIRST (a /company/ link to the wrong employer), Experience later.
GROUPED = """
<main>
  <section><h2>Kevin Lee</h2><p>Engineering @ Datadog</p></section>
  <section><h2>Activity</h2>
    <a href="/feed/update/1"><p>Starting a new position at
      <a aria-label="View company: ControlPlane" href="https://www.linkedin.com/company/controlplane/">ControlPlane</a>
    </p></a>
  </section>
  <section><h2>Experience</h2>
    <a href="/company/48414/"><p>Datadog</p><p>Full-time · 3 yrs 7 mos</p></a>
    <ul>
      <li><p>Staff Engineer</p><p>Mar 2026 - Present · 7 mos</p></li>
      <li><p>Senior Engineer</p><p>Dec 2024 - Mar 2026 · 1 yr 4 mos</p></li>
    </ul>
  </section>
</main>
"""

SINGLE = """
<main>
  <section><h2>Priya Nair</h2></section>
  <section><h2>Experience</h2>
    <ul><li>
      <p>Associate Software Engineer</p>
      <p>Stripe · Full-time</p>
      <p>Jun 2025 - Present · 1 yr 6 mos</p>
      <p>New York, NY</p>
    </li><li>
      <p>Intern</p><p>Google · Internship</p><p>Jun 2024 - Aug 2024 · 3 mos</p>
    </li></ul>
  </section>
</main>
"""

ENDED = """
<main><section><h2>Experience</h2><ul><li>
  <p>Engineer</p><p>Acme · Full-time</p><p>Jan 2022 - Mar 2024 · 2 yrs 3 mos</p>
</li><li>
  <p>Intern</p><p>Old Co · Internship</p><p>Jun 2020 - Aug 2020 · 3 mos</p>
</li></ul></section></main>
"""


def scrape(html):
    async def go():
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(channel="chrome", headless=True)
            try:
                page = await browser.new_page()
                await page.route("**/*", lambda route: route.fulfill(
                    content_type="text/html; charset=utf-8", body=html,
                ))
                await page.goto("https://example.test/in/x/")
                return await browser_actions._current_position(page)
            finally:
                await browser.close()

    return asyncio.run(go())


def test_grouped_experience_ignores_activity_company_chip():
    assert scrape(GROUPED) == ("Datadog", "Staff Engineer")


def test_single_role_entry():
    assert scrape(SINGLE) == ("Stripe", "Associate Software Engineer")


def test_no_current_role_returns_none_instead_of_guessing():
    assert scrape(ENDED) is None


def test_missing_experience_section_returns_none():
    html = "<main><section><h2>About</h2></section></main>"

    async def go():
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(channel="chrome", headless=True)
            try:
                page = await browser.new_page()
                await page.set_content(html)
                return await browser_actions._current_position(page)
            finally:
                await browser.close()

    assert asyncio.run(go()) is None


def test_message_matches_requested_wording_and_has_no_mojibake():
    msg = browser_actions.build_message(TEMPLATE, "Kevin", "Datadog", "Staff Engineer")
    assert msg == (
        "Hey Kevin, my name is Ayman, and I saw that you're working at Datadog "
        "as a Staff Engineer. I'm a CS student at the City College of New York, "
        "and I want to break into Software Engineering and AI engineering. "
        "I wanted to learn about your journey and how you broke into tech"
    )
    assert "â" not in msg and "..." not in msg


def test_article_agrees_with_role():
    assert " as an Engineering Manager" in browser_actions.build_message(
        TEMPLATE, "A", "X", "Engineering Manager"
    )
    assert " as a Software Engineer" in browser_actions.build_message(
        TEMPLATE, "A", "X", "Software Engineer"
    )


def test_load_config_decodes_utf8_not_cp1252(tmp_path):
    """A UTF-8 em dash must not come back as 'â€”' (Windows default codec).

    Runs in a subprocess with UTF-8 mode off so it behaves like a stock
    Windows Python even when this shell sets PYTHONUTF8=1.
    """
    import os
    import subprocess

    (tmp_path / "config.json").write_bytes(
        json.dumps({"message_template": "Hi — there"}, ensure_ascii=False)
        .encode("utf-8")
    )
    env = {k: v for k, v in os.environ.items() if k not in ("PYTHONUTF8", "PYTHONIOENCODING")}
    env["CONFIG_PATH"] = str(tmp_path / "config.json")
    code = (
        "import sys, json; sys.path.insert(0, %r); import cli; "
        "print(json.dumps(cli.load_config()['message_template']))"
    ) % (str(REPO),)
    out = subprocess.run(
        [sys.executable, "-X", "utf8=0", "-c", code],
        cwd=REPO, env=env, capture_output=True, text=True, encoding="utf-8",
    )
    assert out.returncode == 0, out.stderr
    assert json.loads(out.stdout) == "Hi — there"


@pytest.mark.skipif(
    not (REPO / "config.json").exists(), reason="config.json is gitignored"
)
def test_real_config_template_renders_cleanly():
    cfg = cli.load_config()
    msg = browser_actions.build_message(
        cfg["message_template"], "Kevin", "Datadog", "Staff Engineer"
    )
    assert "â" not in msg
    assert not msg.rstrip().endswith("...")
    assert "Datadog" in msg and "Staff Engineer" in msg
    assert "{" not in msg
