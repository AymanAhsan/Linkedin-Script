"""Playwright wrappers for driving LinkedIn from a saved session.

Auth is a storage_state JSON file (cookies + localStorage), not a Chrome
user-data-dir. That keeps the automation off your real profile entirely: it
runs in a throwaway temp profile, so your normal Chrome can stay open, and
nothing depends on Windows DPAPI-encrypted profile internals.

The session is seeded once by `save_login`, where you sign in by hand.
Scripted credential entry is what LinkedIn fingerprints hardest — it blocks
the login page far more aggressively than ordinary browsing — so that step
stays manual on purpose.
"""

import asyncio
import logging
import random
import re
from datetime import datetime
from pathlib import Path
from urllib.parse import unquote, urlencode

from playwright.async_api import TimeoutError as PlaywrightTimeoutError, async_playwright
import config
from cli import load_config
from config import first_degree_search_url
from db import (
    add_first_degree_prospects,
    add_prospects,
    blacklisted_keys,
    find_queued_prospects,
    get_conn,
    mark_connection_sent,
    mark_email_required,
    mark_messaged,
    mark_not_connected_pending,
    mark_not_connected_requeue,
    profile_key,
    select_first_degree_targets,
)
from env_config import STORAGE_STATE

# Pinned so every run presents the same device. Randomizing these per run is a
# stronger signal than a boring stable fingerprint: real machines don't change
# screen size or timezone daily. Viewport, timezone and channel come from
# config["browser"] (defaults below); they are read once per launch, never varied.
#
# LOCALE IS DELIBERATELY NOT CONFIGURABLE. Every LinkedIn selector in this file
# matches English UI text ("Connect", "Send without a note", ...), so the page
# must always render in English.
LOCALE = "en-US"
CONTEXT_KWARGS = {  # the defaults; context_kwargs() layers config["browser"] on top
    "viewport": dict(config.DEFAULT_VIEWPORT),
    "locale": LOCALE,
    "timezone_id": config.DEFAULT_TIMEZONE,
}


def _browser_config() -> dict:
    """config["browser"] settings. A missing config file means defaults, so
    `login` works before config.json exists; an invalid one still errors."""
    try:
        return config.browser_settings(load_config())
    except config.ConfigNotFoundError:
        return config.browser_settings({})


def context_kwargs() -> dict:
    browser = _browser_config()
    return {
        "viewport": browser["viewport"],
        "locale": LOCALE,
        "timezone_id": browser["timezone_id"],
    }


def _gap(name: str) -> float:
    """A jittered pause (seconds) from config["pacing"][name], never below its floor."""
    try:
        return config.jitter(load_config(), name)
    except config.ConfigNotFoundError:
        return config.jitter({}, name)

# Drops the navigator.webdriver tell. Deliberately the only flag here —
# --no-sandbox, --disable-web-security and friends are each fingerprintable in
# their own right, so adding them makes us more identifiable, not less.
LAUNCH_ARGS = ["--disable-blink-features=AutomationControlled"]

LOGIN_URL = "https://www.linkedin.com/login"
FEED_URL = "https://www.linkedin.com/feed/"
CONNECTIONS_URL = "https://www.linkedin.com/mynetwork/invite-connect/connections/"


class CheckpointError(RuntimeError):
    """LinkedIn served a CAPTCHA or security checkpoint.

    Always fatal. Solve it by hand in a normal browser, then re-run
    `save_login` to refresh the session. Never automate past this, and treat
    it as a signal to lower the daily cap rather than to resume at the same
    rate — a warning ignored is how a warning becomes a restriction.
    """


def _is_checkpoint(url: str) -> bool:
    return "checkpoint" in url or "challenge" in url


async def launch(playwright, headless: bool = False):
    """Open a browser + context carrying the saved session.

    Returns (browser, context). No user_data_dir is passed, so Playwright
    creates a temp profile per run and never contends with your real Chrome.
    """
    if not STORAGE_STATE.exists():
        raise RuntimeError(
            f"No saved session at {STORAGE_STATE}.\n"
            "Run `python cli.py login` once to sign in and create it."
        )

    browser = await playwright.chromium.launch(
        channel=_browser_config()["channel"],  # real Chrome (default), not bundled Chromium
        headless=headless,
        args=LAUNCH_ARGS,
    )
    context = await browser.new_context(
        storage_state=str(STORAGE_STATE), **context_kwargs()
    )
    return browser, context


async def assert_logged_in(page) -> None:
    """Fail loudly if the session has expired. Never re-auths on its own."""
    await page.goto(FEED_URL, wait_until="domcontentloaded")

    if _is_checkpoint(page.url):
        raise CheckpointError(
            f"LinkedIn served a checkpoint at {page.url}. Solve it manually in "
            "your normal browser, then re-run `python cli.py login`."
        )
    if "/login" in page.url or "/uas/login" in page.url:
        raise RuntimeError(
            "Saved session has expired. Re-run `python cli.py login`."
        )


async def save_login(playwright) -> None:
    """One-time interactive sign-in; writes STORAGE_STATE.

    Headed, on its own temp profile, so you do not need to close Chrome. You
    type the credentials and any 2FA code yourself — real keystrokes, not a
    scripted form fill.
    """
    browser = await playwright.chromium.launch(
        channel=_browser_config()["channel"], headless=False, args=LAUNCH_ARGS
    )
    context = await browser.new_context(**context_kwargs())
    page = await context.new_page()
    await page.goto(LOGIN_URL)

    print(
        "\nA Chrome window is open. Sign in to LinkedIn by hand, finish any 2FA,\n"
        "and wait until you land on the feed.\n"
    )
    await asyncio.to_thread(input, "Press Enter here once you're signed in... ")

    if _is_checkpoint(page.url):
        await browser.close()
        raise CheckpointError(
            f"Still sitting on a checkpoint ({page.url}). Session not saved."
        )

    await context.storage_state(path=str(STORAGE_STATE))
    await browser.close()
    print(f"Session saved to {STORAGE_STATE}")
    print("This file is your logged-in account — keep it out of version control.")

# LinkedIn's search UI is server-driven with hashed class names, so this keys off
# ARIA roles and semantic attributes only. Card links are nested inside each
# other and mutual-connection avatars also link to /in/, so everything is read
# from the listitem: the person's own link is the first /in/ link inside a <p>,
# and headline/location are the next two <p> after it.
_SEARCH_RESULTS_JS = """
() => {
  const clean = (s) => (s || '').replace(/\\s+/g, ' ').trim();
  return [...document.querySelectorAll('main [role="listitem"]')].flatMap((li) => {
    const nameLink = li.querySelector('p a[href*="/in/"]');
    if (!nameLink) return [];
    const ps = [...li.querySelectorAll('p')];
    const i = ps.indexOf(nameLink.closest('p'));
    const degree = clean(ps[i].innerText.replace(nameLink.innerText, ''))
      .match(/(1st|2nd|3rd\\+?)/)?.[1] ?? null;
    const action = li.querySelector('a[componentkey^="ConnectButton"]');
    return [{
      name: clean(nameLink.innerText),
      profile_url: nameLink.href.split('?')[0],
      degree,
      headline: clean(ps[i + 1]?.innerText),
      location: clean(ps[i + 2]?.innerText),
      connect_state: action?.getAttribute('componentkey').match(/_(\\w+)$/)?.[1] ?? null,
    }];
  });
}
"""


_RESULT_CARD = 'main [role="listitem"]'
DEBUG_DIR = Path(__file__).with_name("debug")


def _dbg(msg: str) -> None:
    print(f"[get_users] {msg}")


async def _dump_debug(page, tag: str) -> None:
    """Save a screenshot + HTML so an empty result can be inspected by eye."""
    DEBUG_DIR.mkdir(parents=True, exist_ok=True)
    await page.screenshot(path=str(DEBUG_DIR / f"{tag}.png"))
    (DEBUG_DIR / f"{tag}.html").write_text(await page.content(), encoding="utf-8")
    _dbg(f"saved {DEBUG_DIR / tag}.png and .html")


_CONNECT_ACTION = 'main [role="listitem"] a[componentkey^="ConnectButton"]'


async def _settle_actions(page) -> None:
    """Wait for the Connect/Pending controls to finish rendering.

    They hydrate a beat after the cards themselves, so reading right after the
    cards appear returns connect_state=None for everyone. Polls until the count
    is non-zero and unchanged across two polls, capped at ~5s (1st-degree-only
    pages have no controls, so zero is a legitimate final answer).
    """
    last = -1
    for _ in range(10):
        n = await page.locator(_CONNECT_ACTION).count()
        if n and n == last:
            break
        last = n
        await asyncio.sleep(0.5)
    _dbg(f"{last} connect/pending controls rendered")


_NEXT_BUTTON = (
    'main button[aria-label="Next"], '
    'main button:has-text("Next"), '
    'main a[aria-label="Next"]'
)


def _blocked(url: str) -> bool:
    return (
        _is_checkpoint(url)
        or "/login" in url
        or "/uas/" in url
        or "authwall" in url
    )


async def _scrape_page(page) -> list[dict]:
    """Extract every person on the current search results page."""
    try:
        await page.wait_for_selector(_RESULT_CARD, timeout=25000)
    except Exception as e:
        _dbg(f"no cards: {type(e).__name__} waiting for {_RESULT_CARD!r}")
        _dbg(f"url now {page.url}")
        await _dump_debug(page, "get_users_empty")
        return []

    cards = await page.locator(_RESULT_CARD).count()
    await _settle_actions(page)
    users = await page.evaluate(_SEARCH_RESULTS_JS)
    _dbg(f"{cards} cards on page, {len(users)} extracted")
    if len(users) != cards:
        _dbg(
            f"MISMATCH: {cards - len(users)} card(s) had no /in/ name link "
            "(ad/promo card, or LinkedIn changed the markup)"
        )
    if not users:
        await _dump_debug(page, "get_users_empty")
    return users


async def _go_next_page(page) -> bool:
    """Click 'Next' on the results pager. False when there is no further page."""
    # The pager sits below the fold and may not render until scrolled to.
    await page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
    await asyncio.sleep(random.uniform(1.0, 2.0))

    next_btn = page.locator(_NEXT_BUTTON).first
    if not await next_btn.count() or not await next_btn.is_enabled():
        return False

    before = page.url
    await next_btn.click()
    try:
        await page.wait_for_url(lambda u: u != before, timeout=15000)
    except Exception:
        _dbg("URL did not change after clicking Next")
        return False
    return True


async def get_users(page, db_path: str | None = None) -> list[dict]:
    """Collect people from LinkedIn search results, paging until enough are found.

    Reads the target from config["find_users"]; when unset, only the current page
    is scraped. Otherwise keeps scraping and clicking 'Next' until that many
    unique people are collected or the results run out. Returns at most that many
    dicts with keys 'name', 'profile_url', 'degree' ('1st'/'2nd'/'3rd+'),
    'headline', 'location' and 'connect_state' ('connect', 'pending', or None
    when there is no Connect control, e.g. 1st degree). Company is not a separate
    field on the page; it lives in the free-text headline. Blacklisted people
    are left out and do not count toward the target.
    """
    target = load_config().get("find_users")
    _dbg(f"target={target if target is not None else 'current page only'}")

    blacklist = blacklisted_keys(db_path)
    seen: set[str] = set()
    collected: dict[str, dict] = {}
    page_no = 1
    while True:
        _dbg(f"--- page {page_no}: url={page.url}")
        if _blocked(page.url):
            _dbg("on a login/checkpoint page, not search results")
            await _dump_debug(page, "get_users_blocked")
            break

        new = 0
        for u in await _scrape_page(page):
            url = u["profile_url"]
            if url in seen:
                continue
            seen.add(url)
            new += 1  # a page of only blacklisted people must not end paging
            if profile_key(url) not in blacklist:
                collected[url] = u
        _dbg(f"{new} new, {len(collected)} total")

        if target is None or len(collected) >= target:
            break
        if not new:
            _dbg("page added nobody new; stopping")
            break
        if not await _go_next_page(page):
            _dbg(f"no more pages; got {len(collected)} of {target}")
            break

        page_no += 1
        await asyncio.sleep(_gap("page_gap_seconds"))

    users = list(collected.values())
    if target is not None:
        users = users[:target]

    for n, u in enumerate(users, 1):
        empty = [k for k in ("name", "profile_url", "headline", "location") if not u[k]]
        flag = f"  <-- EMPTY: {', '.join(empty)}" if empty else ""
        _dbg(
            f"{n:>2}. {u['name']!a} | {u['degree']} | {u['connect_state']} | "
            f"{u['headline'][:50]!a} | {u['profile_url']}{flag}"
        )
    return users

def queue_users(users: list[dict], db_path: str | None = None) -> None:
    """Add scraped users to the prospect queue (duplicates by URL are ignored)."""
    prospects = [
        (
            user["name"],
            user["profile_url"],
            None,  # Company is not a separate field on the page
            user["headline"],  # Using headline as title
        )
        for user in users
    ]
    conn = get_conn(db_path)
    try:
        add_prospects(conn, prospects)
    finally:
        conn.close()

def _vanity_name(url: str) -> str | None:
    """The profile slug from /in/<slug>/, read from the post-redirect URL."""
    m = re.search(r"/in/([^/?#]+)", url)
    return unquote(m.group(1)) if m else None


_CONNECTION_CARD = '[componentkey^="ConnectionCard_"]'

# The connections list uses the same hashed-class markup as search results, but
# each card carries a stable componentkey ("ConnectionCard_<n>-<vanity>"), which
# is a far more reliable anchor than the class soup. Name is the first <p>; its
# next sibling is the headline. Picking headline by "first <span> in the card"
# looked right when checked by eye (images already loaded) but broke on a fresh
# load, where an unloaded avatar inserts a stray leading <span> and shifts
# everything — nextElementSibling of the name is stable regardless.
_CONNECTIONS_JS = """
() => {
  const clean = (s) => (s || '').replace(/\\s+/g, ' ').trim();
  return [...document.querySelectorAll('[componentkey^="ConnectionCard_"]')].flatMap((card) => {
    const link = card.querySelector('a[href*="/in/"]');
    const nameP = card.querySelector('p');
    if (!link || !nameP) return [];
    const ps = [...card.querySelectorAll('p')].map((p) => clean(p.innerText));
    const headlineText = clean(nameP.nextElementSibling?.innerText);
    const connectedP = ps.find((t) => /^Connected on/.test(t));
    return [{
      name: clean(nameP.innerText) || null,
      headline: /^Connected on/.test(headlineText) ? '' : headlineText,
      connected_on: connectedP ? connectedP.replace(/^Connected on /, '') : null,
      profile_url: link.href.split('?')[0],
    }];
  });
}
"""


def _parse_connected_on(text: str | None):
    """"September 19, 2026" -> date(2026, 9, 19); None if unparseable."""
    if not text:
        return None
    try:
        return datetime.strptime(text, "%B %d, %Y").date()
    except ValueError:
        return None


async def get_connections(
    page, limit: int | None = None, stop_before=None
) -> dict[str, dict]:
    """Scrape /mynetwork/invite-connect/connections/, sorted "Recently added".

    Cards load lazily on genuine scroll input — a wheel event, not a jump to
    document.body.scrollHeight, which LinkedIn silently ignores here (unlike the
    search results pager, there is no "Next" control to click instead). Stops
    once `limit` people are collected, once every card on a scraped batch is
    older than `stop_before` (a `date`; the list is chronological so nothing
    further down can be newer), or after three scrolls in a row add nobody new.

    Returns a dict keyed by vanity name (LinkedIn's `check-replies` matching key
    per CLAUDE.md) with 'name', 'headline', 'connected_on' (e.g. "September 19,
    2026", LinkedIn's own display string, not parsed to a date) and
    'profile_url'.
    """
    await page.goto(CONNECTIONS_URL, wait_until="domcontentloaded")
    if _is_checkpoint(page.url):
        raise CheckpointError(f"Checkpoint hit while loading {CONNECTIONS_URL}.")

    await page.wait_for_selector(_CONNECTION_CARD, timeout=25000)
    # The infinite-scroll trigger only fires once the mouse has actually been
    # placed over the page; a wheel event at Playwright's default (0, 0) is
    # silently ignored, unlike a real user's cursor which is never there.
    viewport = page.viewport_size or config.DEFAULT_VIEWPORT
    # (640, 400) on the default 1920x1080 viewport, scaled for any other.
    await page.mouse.move(viewport["width"] // 3, viewport["height"] * 10 // 27)

    collected: dict[str, dict] = {}

    async def _scrape_and_merge() -> bool:
        """Merge new cards; returns True once a card is older than stop_before."""
        cards = await page.evaluate(_CONNECTIONS_JS)
        past_boundary = False
        for u in cards:
            if stop_before is not None:
                d = _parse_connected_on(u["connected_on"])
                if d is not None and d < stop_before:
                    past_boundary = True
                    continue
            vanity = _vanity_name(u["profile_url"])
            if vanity and vanity not in collected:
                collected[vanity] = u
        return past_boundary and bool(cards)

    if await _scrape_and_merge():
        return collected

    stall = 0
    while stall < 3 and (limit is None or len(collected) < limit):
        before = len(collected)
        await page.mouse.wheel(0, 3000)
        await asyncio.sleep(random.uniform(1.0, 2.0))
        if await _scrape_and_merge():
            break
        stall = stall + 1 if len(collected) == before else 0

    if limit is not None and len(collected) > limit:
        collected = dict(list(collected.items())[:limit])
    return collected


_PROFILE_TOP_CARD = (
    'main [componentkey^="com.linkedin.sdui.profile.card."]'
    '[componentkey$="Topcard"]:visible, main .pv-top-card:visible'
)


def _profile_connection_controls(page):
    return page.locator(_PROFILE_TOP_CARD).first.locator(
        ':is(a, button, [role="button"]):visible'
        ':not([role="menu"] *, [role="menuitem"], [aria-hidden="true"], [aria-hidden="true"] *)'
    )


def _pending_connection_control(controls):
    return controls.filter(has_text=re.compile(r"^\s*Pending\s*$")).or_(
        controls.and_(controls.page.locator(
            '[componentkey^="ConnectButton"][componentkey$="_pending"]'
        ))
    )


async def _find_connection_action(page):
    """Return (state, control) for the profile top card, excluding sidebars.

    Pending takes precedence, then inline Connect. Only a top-card Follow
    control permits looking for Connect in More. Both links and buttons occur
    in LinkedIn's profile layouts, so do not require a particular invite URL.
    """
    # LinkedIn's current top card uses an h2 for the name and can contain
    # duplicate responsive controls. Match the card key and visible actions.
    top_card = page.locator(_PROFILE_TOP_CARD).first
    controls = _profile_connection_controls(page)
    pending = _pending_connection_control(controls)
    inline = controls.filter(has_text=re.compile(r"^\s*Connect\s*$")).or_(
        controls.and_(top_card.locator(
            '[componentkey^="ConnectButton"][componentkey$="_connect"], '
            '[aria-label^="Invite "][aria-label$=" to connect"]'
        ))
    )
    follow = controls.filter(has_text=re.compile(r"^\s*\+?\s*Follow\s*$"))

    # More can render before the other actions finish hydrating. Wait for an
    # actual relationship action instead of treating More as proof of readiness.
    try:
        await pending.or_(inline).or_(follow).first.wait_for(
            state="visible", timeout=10000
        )
    except PlaywrightTimeoutError:
        return None, None

    if await pending.count():
        return "pending", None
    if await inline.count():
        return "connect", inline.first
    if not await follow.count():
        return None, None

    more = controls.and_(top_card.get_by_role(
        "button", name=re.compile(r"^More(?: actions)?$", re.IGNORECASE)
    )).first
    try:
        await more.wait_for(state="visible", timeout=5000)
    except PlaywrightTimeoutError:
        return None, None

    # The button is visible before its handler attaches, so an early click can
    # be a silent no-op. Retry, but never click a menu that is already open.
    menu_item = page.locator(
        '[role="menuitem"]:visible, [role="menu"] a:visible, '
        '[role="menu"] button:visible'
    ).filter(has_text=re.compile(r"^\s*Connect\s*$"))
    for _ in range(3):
        if await more.get_attribute("aria-expanded") != "true":
            await more.click()
        try:
            await menu_item.first.wait_for(state="visible", timeout=2500)
            return "connect", menu_item.first
        except PlaywrightTimeoutError:
            await asyncio.sleep(1)

    await page.keyboard.press("Escape")
    return None, None


async def search_people(page, url: str) -> list[dict]:
    """Search LinkedIn's second- and third-degree network."""
    await page.goto(url + "&network=%5B%22S%22%2C%22O%22%5D",
                    wait_until="domcontentloaded")
    _assert_invite_session(page)
    people = await get_users(page)
    _assert_invite_session(page)
    return people


def linkedin_job_search_urls(filters: dict) -> list[str]:
    from jobs.settings import is_wildcard

    levels = filters.get("employment_types", [])
    level_terms = {"internship": "intern", "new_grad": "new grad"}
    terms = [""] if is_wildcard(levels) else [level_terms.get(level, level) for level in levels]
    titles = filters.get("title_include", [])
    if not titles or is_wildcard(titles):
        title_query = "engineer OR developer"
    else:
        clean_titles = [title.replace('"', "") for title in titles]
        title_query = " OR ".join(f'"{title}"' for title in clean_titles)
    locations = filters.get("locations", [])
    if not locations or is_wildcard(locations):
        locations = [""]
    workplace = filters.get("workplace", [])
    workplace_codes = {"onsite": "1", "remote": "2", "hybrid": "3"}
    options = {"sortBy": "DD"}
    if not is_wildcard(workplace):
        codes = [workplace_codes[item] for item in workplace if item in workplace_codes]
        if codes:
            options["f_WT"] = ",".join(codes)
    days = filters.get("max_age_days")
    if isinstance(days, int) and days > 0:
        options["f_TPR"] = f"r{days * 86400}"

    urls = []
    for term in terms or [""]:
        keywords = f'({title_query}) AND "{term}"' if term else title_query
        for location in locations:
            query = dict(options, keywords=keywords)
            if location:
                query["location"] = location
            urls.append("https://www.linkedin.com/jobs/search/?" + urlencode(query))
    return list(dict.fromkeys(urls))


_JOB_LINK = 'a[href*="/jobs/view/"], a[href*="currentJobId="]'
_JOB_CARD = (
    '.job-card-container, .base-search-card, [data-job-id], '
    '[data-occludable-job-id], [data-view-name="job-card"], '
    '[data-entity-urn*="jobPosting:"], [componentkey^="job-card-component-ref-"]'
)
_NO_JOBS = re.compile(
    r"\b(?:no matching jobs|no results found|no jobs found|no jobs match|"
    r"we couldn.t find (?:any )?(?:jobs|results)|0 (?:jobs|results))\b", re.I,
)
# The first expandable box in `main` is "About the job"; later ones are not.
_JOB_DESCRIPTION = (
    '#job-details, .jobs-description-content__text, .show-more-less-html__markup, '
    'main [data-testid="expandable-text-box"]'
)
_DETAIL_COMPANY = (
    '.job-details-jobs-unified-top-card__company-name, '
    '.topcard__org-name-link, .topcard__flavor--black-link, '
    'main [aria-label^="Company, "], '
    'main [data-view-name^="job-details"] a[href*="/company/"]'
)


class JobResultsLayoutError(RuntimeError):
    """A search page rendered without an identifiable listing or empty state."""


async def _open_jobs_page(page, url):
    from jobs.sources.greenhouse import SourceError

    response = await page.goto(url, wait_until="domcontentloaded")
    await _assert_jobs_session(page)
    if response is not None and not response.ok:
        raise SourceError("LinkedIn Jobs page request failed", response.status)


async def _assert_jobs_session(page):
    _assert_invite_session(page)
    if await page.locator('iframe[src*="captcha"]').first.is_visible():
        raise CheckpointError("LinkedIn showed a security checkpoint.")


async def _job_search_cards(page, url):
    await _open_jobs_page(page, url)
    candidates = page.locator(f'{_JOB_CARD}, {_JOB_LINK}')
    empty = page.get_by_text(_NO_JOBS)
    deadline = asyncio.get_running_loop().time() + 15
    while True:
        await _assert_jobs_session(page)
        rows = await candidates.evaluate_all(_READ_JOB_CARDS, {"card": _JOB_CARD, "link": _JOB_LINK})
        if any(row["title"] or row["company"] for row in rows):
            return rows
        if await empty.first.is_visible():
            return []
        if asyncio.get_running_loop().time() >= deadline:
            if rows:
                return rows
            raise JobResultsLayoutError("LinkedIn Jobs results could not be read from this page layout")
        await asyncio.sleep(0.4)


_READ_JOB_CARDS = r"""(nodes, selectors) => {
    const rows = new Map();
    const lines = text => (text || '').split('\n').map(value => value.trim()).filter(Boolean);
    const firstLine = text => lines(text)[0] || '';
    const plain = text => text.replace(/^Selected,\s*/, '').replace(/\s*\(Verified job\)$/, '').trim();
    // Current layout: hashed classes and no job links, only keyed card containers.
    // When those exist, other job links on the page belong to the detail pane.
    const keyed = '[componentkey^="job-card-component-ref-"]';
    const keyedNodes = nodes.filter(node => node.matches(keyed));
    for (const node of keyedNodes.length ? keyedNodes : nodes) {
        if (!node.getClientRects().length) continue;
        const card = node.closest(selectors.card) || node.closest('li, [role="listitem"]') || node;
        const link = node.matches(selectors.link) ? node : card.querySelector(selectors.link);
        const url = link && new URL(link.href);
        const cardId = card.getAttribute('data-job-id') || card.getAttribute('data-occludable-job-id')
            || card.getAttribute('data-entity-urn')?.match(/jobPosting:(\d+)$/)?.[1];
        const keyedId = card.getAttribute('componentkey')?.match(/^job-card-component-ref-(\d+)$/)?.[1];
        const id = keyedId || cardId || (card !== link && url?.searchParams.get('currentJobId'))
            || url?.pathname.match(/\/jobs\/view\/(?:[^/]*-)?(\d+)\/?$/)?.[1];
        if (!/^\d{6,}$/.test(id || '') || rows.has(id)) continue;
        const text = selector => firstLine(card.querySelector(selector)?.innerText);
        if (keyedId) {
            const dismiss = card.querySelector('button[aria-label^="Dismiss "][aria-label$=" job"]');
            const parts = lines(card.innerText).map(plain);
            const title = dismiss?.getAttribute('aria-label').slice(8, -4).trim() || parts[0] || '';
            let at = parts.indexOf(title);
            while (at >= 0 && parts[at + 1] === title) at++;
            rows.set(id, {
                id, title,
                company: at >= 0 ? parts[at + 1] || '' : '',
                location: at >= 0 ? parts[at + 2] || '' : '',
                posted_at: null,
            });
            continue;
        }
        rows.set(id, {
            id,
            title: text('.job-card-list__title, .base-search-card__title, h3, strong')
                || firstLine(link?.innerText),
            company: text('.artdeco-entity-lockup__subtitle, .job-card-container__primary-description, .job-card-container__company-name, .base-search-card__subtitle, a[href*="/company/"]'),
            location: text('.artdeco-entity-lockup__caption, .job-card-container__metadata-item, .job-search-card__location'),
            posted_at: card.querySelector('time[datetime]')?.getAttribute('datetime') || null,
        });
    }
    return Array.from(rows.values());
}"""


class LinkedInJobsSource:
    name = "linkedin"

    def __init__(self, settings):
        self.settings = settings

    def fetch(self):
        from jobs.sources.greenhouse import SourceError

        try:
            return asyncio.run(self._fetch())
        except (CheckpointError, RuntimeError) as exc:
            raise SourceError(str(exc)) from exc

    async def _fetch(self):
        from urllib.parse import parse_qs, urlsplit

        from jobs.models import JobPosting
        from jobs.sources.greenhouse import SourceError

        queries = linkedin_job_search_urls(self.settings["filters"])
        postings = {}
        async with async_playwright() as playwright:
            browser, context = await launch(playwright)
            try:
                page = await context.new_page()
                unreadable = []
                for index, url in enumerate(queries):
                    if index:
                        await asyncio.sleep(random.uniform(1.5, 3))
                    try:
                        rows = await _job_search_cards(page, url)
                    except JobResultsLayoutError:
                        query = parse_qs(urlsplit(url).query)
                        unreadable.append(" / ".join(query["keywords"] + query.get("location", [])))
                        continue
                    new_rows = [row for row in rows if row["id"] not in postings]
                    for row in new_rows[:10]:
                        postings[row["id"]] = row

                if unreadable:
                    message = f"LinkedIn Jobs could not read results for {', '.join(unreadable)}."
                    if not postings:
                        raise SourceError(message)
                    logging.getLogger(__name__).warning("%s Importing results from the other searches.", message)

                jobs = []
                incomplete = 0
                for job_id, row in postings.items():
                    detail_url = f"https://www.linkedin.com/jobs/view/{job_id}"
                    await asyncio.sleep(random.uniform(1.5, 3))
                    try:
                        await _open_jobs_page(page, detail_url)
                    except SourceError as exc:
                        if exc.status not in (404, 410):
                            raise
                        continue
                    # Company first: its wait also covers the page still rendering.
                    company = row["company"] or await _job_detail_text(page, _DETAIL_COMPANY)
                    details = await _job_detail_text(page, _JOB_DESCRIPTION)
                    title = row["title"]
                    if not title or not company:
                        # The current layout has no h1; the tab title names both.
                        tab_title, tab_company = split_job_page_title(await page.title())
                        title = title or tab_title or await _job_detail_text(
                            page, "main h1, .top-card-layout__title")
                        company = company or tab_company
                    await _assert_jobs_session(page)
                    if not title or not company:
                        incomplete += 1
                        logging.getLogger(__name__).warning("LinkedIn job %s is missing a title or employer.", job_id)
                        continue
                    workplace = re.search(r"\((remote|hybrid|on-site)\)", row["location"], re.I)
                    jobs.append(JobPosting(
                        source=self.name, url=detail_url, external_id=job_id,
                        title=title, company=company, location=row["location"],
                        posted_at=row["posted_at"], description=details,
                        workplace_type=workplace[1].lower().replace("-", "") if workplace else "",
                    ))
                if incomplete and not jobs:
                    raise SourceError("LinkedIn Jobs found listings but could not read their titles or employers")
                return jobs
            finally:
                await browser.close()


def split_job_page_title(page_title: str) -> tuple[str, str]:
    """(title, employer) from a "Title | Employer | LinkedIn" tab title."""
    parts = [part.strip() for part in re.sub(r"^\(\d+\+?\)\s*", "", page_title or "").split(" | ")]
    if len(parts) < 3 or parts[-1] != "LinkedIn":
        return "", ""
    return " | ".join(parts[:-2]), parts[-2]


async def _job_detail_text(page, selector: str) -> str:
    try:
        return (await page.locator(selector).first.inner_text(timeout=10000)).strip()
    except PlaywrightTimeoutError:
        await _assert_jobs_session(page)
        return ""


def _assert_invite_session(page) -> None:
    if _is_checkpoint(page.url):
        raise CheckpointError("LinkedIn showed a security checkpoint.")
    if _blocked(page.url):
        raise RuntimeError("Saved session has expired. Re-run `python cli.py login`.")


_EMAIL_PROMPT = re.compile(r"enter their email to connect", re.IGNORECASE)


async def _email_required(page) -> bool:
    """True if the invite dialog demands the member's email address.

    Waits for the dialog to render either way; the normal one has no prompt.
    """
    prompt = page.get_by_text(_EMAIL_PROMPT)
    dialog_ready = prompt.or_(page.get_by_role("button", name="Add a note")).or_(
        page.get_by_role("button", name="Send without a note")
    )
    try:
        await dialog_ready.first.wait_for(state="visible", timeout=8000)
    except PlaywrightTimeoutError:
        return False
    return await prompt.first.is_visible()


async def send_connection_request(page, profile_url: str, message: str = "",
                                  *, confirm: bool = False) -> str:
    """Return sent, pending, unavailable, or email_required for this profile."""
    await page.goto(profile_url, wait_until="domcontentloaded")
    _assert_invite_session(page)
    state, connect = await _find_connection_action(page)
    _assert_invite_session(page)
    if state == "pending":
        return "pending"
    if connect is None:
        return "unavailable"

    await connect.click()
    _assert_invite_session(page)
    email_required = await _email_required(page)
    _assert_invite_session(page)
    if email_required:
        return "email_required"
    if message:
        await page.get_by_role("button", name="Add a note").click()
        await page.locator("textarea[name='message']").fill(message)
        send = page.get_by_role("button", name="Send invitation")
    else:
        send = page.get_by_role("button", name="Send without a note")

    try:
        await send.click(timeout=8000)
        _assert_invite_session(page)
        if confirm:
            pending = _pending_connection_control(_profile_connection_controls(page))
            await pending.first.wait_for(state="visible", timeout=8000)
    except PlaywrightTimeoutError:
        _assert_invite_session(page)
        # A prompt that rendered after the buttons leaves Send disabled.
        if await page.get_by_text(_EMAIL_PROMPT).first.is_visible():
            return "email_required"
        if confirm:
            raise RuntimeError(
                "LinkedIn did not confirm the invite. Check the profile before retrying."
            ) from None
        return "unavailable"
    _assert_invite_session(page)
    return "sent"


async def connect_users(page, users: list[dict], db_path: str | None = None) -> None:
    """Send connection requests for the general prospect queue."""
    extra = (db_path,) if db_path else ()  # () keeps the default database
    for n, user in enumerate(users):
        if n:
            await asyncio.sleep(_gap("action_gap_seconds"))

        profile_url = user["profile_url"]
        result = await send_connection_request(page, profile_url, user.get("message", ""))
        if result == "unavailable":
            print(f"Could not send a connection request to {profile_url}")
            continue
        if result == "email_required":
            mark_email_required(user["id"], *extra)
            print(f"Blacklisted, email required to connect: {profile_url}")
            continue

        mark_connection_sent(user["id"], *extra)
        if result == "pending":
            print(f"Connection request already pending for {profile_url}")
        else:
            print(f"Sent connection request to {profile_url}")


_MESSAGE_TEXT = re.compile(r"^Message$")
_COMPOSE_BOX = ".msg-form__contenteditable"

# The first /company/ link in <main> is NOT the person's employer: it is often a
# post in the Activity section (a saved profile showed "ControlPlane" there for
# someone who works at Apollo). The Experience section is the source of truth,
# so we read its first entry's paragraphs and parse the current role from them.
_EXPERIENCE_HEADING = re.compile(r"^Experience$")
_EXPERIENCE_PARAGRAPHS_JS = """
() => {
  const clean = s => (s || '').replace(/\\s+/g, ' ').trim();
  const h = [...document.querySelectorAll('main h2')]
    .find(e => clean(e.innerText) === 'Experience');
  if (!h) return null;
  let box = h.closest('section') || h.parentElement;
  while (box && box.tagName !== 'MAIN' && box.querySelectorAll('p').length < 3) {
    box = box.parentElement;
  }
  if (!box) return null;
  return [...box.querySelectorAll('p')].map(p => clean(p.innerText))
    .filter(Boolean).slice(0, 10);
}
"""
_PRESENT_DATES = re.compile(r"\d{4}\s*[-–]\s*Present\b")
_DURATION = re.compile(r"\b\d+\s+(?:yrs?|mos?)\b")


def parse_current_position(paragraphs: list[str]) -> tuple[str, str] | None:
    """Return (company, role) for the first Experience entry, or None.

    Handles both layouts LinkedIn uses:
      single role   -> title / "Company . Full-time" / "Mar 2026 - Present"
      grouped roles -> Company / "Full-time . 3 yrs" / title / "Mar 2026 - Present"
    Only a role dated "... - Present" in the top entry counts: if the newest
    entry has ended, the person is between jobs and we return None rather than
    guess from an older one.
    """
    texts = [t.strip() for t in paragraphs if t and t.strip()]
    dated = next(
        (i for i, t in enumerate(texts[:6]) if _PRESENT_DATES.search(t)), None
    )
    if dated is None or dated < 2:
        return None
    if dated >= 3 and _DURATION.search(texts[dated - 2]):
        role, company = texts[dated - 1], texts[dated - 3]
    else:
        role, company = texts[dated - 2], texts[dated - 1]
    company = company.split(" · ")[0].strip()
    role = role.strip()
    if not company or not role:
        return None
    return company, role


async def _current_position(page) -> tuple[str, str] | None:
    """Scrape (company, role) from the live Experience section, or None."""
    heading = page.locator("main h2", has_text=_EXPERIENCE_HEADING).first
    try:
        await heading.wait_for(state="attached", timeout=10000)
    except PlaywrightTimeoutError:
        return None
    paragraphs = await page.evaluate(_EXPERIENCE_PARAGRAPHS_JS)
    return parse_current_position(paragraphs or [])


def build_message(template: str, first_name: str, company: str, role: str) -> str:
    """Fill the follow-up template. {article} is "an"/"a" to match the role."""
    return config.render_message(template, first_name=first_name, company=company, role=role)


async def _find_message(page):
    """Locate this profile's own Message control, or None if it has none.

    Message is an <a>, not a <button>, with accessible name exactly "Message" --
    matched exactly so this never picks up the unrelated "Message with Premium"
    upsell link elsewhere on the page. As with Connect, there's a hidden
    sticky-header duplicate outside `main` and another hidden copy inside it;
    `main` + `:visible` leaves exactly the real one.
    """
    link = page.locator("main a:visible", has_text=_MESSAGE_TEXT)
    try:
        await link.first.wait_for(state="visible", timeout=10000)
    except PlaywrightTimeoutError:
        return None
    return link.first


async def _open_message_thread(page):
    """Click this profile's Message control and return the compose box once
    the thread is open, or None if it never opens.

    Confirmed live (2026-09-25): the button renders and reports visible
    before its React click handler attaches, so a single immediate click is
    a silent no-op -- the overlay never appears in the DOM at all, not even
    hidden. Same failure mode _find_connection_action retries around; this
    applies the same fix to Message.
    """
    link = await _find_message(page)
    if link is None:
        return None

    box = page.locator(_COMPOSE_BOX)
    for _ in range(3):
        await link.click()
        try:
            await box.wait_for(state="visible", timeout=5000)
            return box
        except PlaywrightTimeoutError:
            await asyncio.sleep(1)
    return None


async def _not_first_degree_state(page):
    """On a loaded profile, report whether the viewer is NOT 1st-degree connected.

    Returns "pending" (invite outstanding), "not_connected" (inline Connect
    offered) or None (looks connected, or undeterminable). Read-only: never
    opens the More menu. Message can hydrate before Pending, so after Message
    shows we give Pending/Connect one more short chance before concluding.
    """
    top_card = page.locator(_PROFILE_TOP_CARD).first
    controls = _profile_connection_controls(page)
    pending = _pending_connection_control(controls)
    inline = controls.filter(has_text=re.compile(r"^\s*Connect\s*$")).or_(
        controls.and_(top_card.locator(
            '[componentkey^="ConnectButton"][componentkey$="_connect"], '
            '[aria-label^="Invite "][aria-label$=" to connect"]'
        ))
    )
    message = controls.filter(has_text=re.compile(r"^\s*Message\s*$"))
    relationship = pending.or_(inline)

    try:
        await relationship.or_(message).first.wait_for(state="visible", timeout=10000)
    except PlaywrightTimeoutError:
        return None
    if not await relationship.count():
        try:
            await relationship.first.wait_for(state="visible", timeout=2000)
        except PlaywrightTimeoutError:
            return None

    if await pending.count():
        return "pending"
    if await inline.count():
        return "not_connected"
    return None


async def message_users(
    page, users: list[dict], message_template: str, db_path: str | None = None
) -> None:
    """Send the one personalized follow-up message to each connected user.

    The caller supplies the already-open page so messages reuse the current
    browser/context. Each user is a dict with keys 'id', 'name', 'profile_url'.
    Browser lifetime is owned by the caller.
    """
    extra = (db_path,) if db_path else ()  # () keeps the default database
    for n, user in enumerate(users):
        profile_url = user["profile_url"]

        if n:
            await asyncio.sleep(_gap("action_gap_seconds"))

        await page.goto(profile_url, wait_until="domcontentloaded")

        if _is_checkpoint(page.url):
            raise CheckpointError(f"Checkpoint hit while loading {profile_url}.")

        # Stored status can be stale (old rows marked connected at invite
        # time). Trust the live profile: never message a non-connection.
        not_connected = await _not_first_degree_state(page)
        if not_connected == "pending":
            print(f"Skipping {profile_url}: invite still pending, not connected")
            mark_not_connected_pending(user["id"], *extra)
            continue
        if not_connected == "not_connected":
            print(f"Skipping {profile_url}: not connected (Connect offered); requeued")
            mark_not_connected_requeue(user["id"], *extra)
            continue

        position = await _current_position(page)
        if position is None:
            print(f"Skipping {profile_url}: could not read a current role; not messaged")
            await _dump_debug(page, "current_position_not_found")
            continue
        company, role = position
        first_name = user["name"].split()[0]
        message = config.render_message(message_template, first_name=first_name, company=company, role=role)

        # The compose overlay is rendered in an open shadow root (a site-wide
        # messaging widget); Playwright locators pierce it transparently, same as
        # the invite-note dialog above.
        box = await _open_message_thread(page)
        if box is None:
            print(f"Could not open message thread for {profile_url}")
            continue

        try:
            await box.fill(message)
            await page.get_by_role("button", name="Send", exact=True).click(timeout=8000)
        except Exception:
            print(f"Could not send message for {profile_url}")
            continue

        mark_messaged(user["id"], company, *extra)
        print(f"Sent message to {profile_url}")


# LinkedIn's messaging module uses stable, non-hashed `msg-*` classes -- the
# same family as _COMPOSE_BOX above, which is already proven to work -- unlike
# the hashed classes elsewhere on the site. A thread with prior history
# renders each past message as a `.msg-s-event-listitem`; a brand new thread
# has none. UNCONFIRMED against a live DOM (no browser session was available
# when this was written) -- smoke-test on one real profile before relying on
# it, and check DEBUG_DIR if it seems wrong.
_MSG_BUBBLE = ".msg-s-event-listitem"


async def _has_existing_conversation(page) -> bool:
    """True if the just-opened message thread already has prior messages.

    Fails closed: if the check can't be made confidently, this returns True
    (treat as "already messaged" -> skip) so a detection miss can only cost a
    missed message, never risk sending a duplicate into an existing thread.
    """
    try:
        await page.wait_for_timeout(800)  # panel needs a beat to hydrate
        return await page.locator(_MSG_BUBBLE).count() > 0
    except Exception as e:
        _dbg(f"conversation-history check failed ({type(e).__name__}); skipping to be safe")
        await _dump_debug(page, "conversation_check_failed")
        return True


async def message_first_degree_matches(
    page,
    keywords: str,
    message_template: str,
    daily_limit: int | None = None,
    db_path: str | None = None,
    limit: int | None = None,
    dry_run: bool = False,
) -> None:
    """Sweep existing 1st-degree connections matching `keywords` and send the
    template message to whoever there's no prior conversation with.

    Independent of the connect -> wait -> message queue elsewhere in this
    file: this targets people already connected on LinkedIn (network=["F"]),
    including connections made before this tool existed, rather than people
    queued and connected through `connect_users`. For each match, opens their
    profile's Message thread and only sends if `_has_existing_conversation`
    comes back empty -- anyone already in conversation is skipped, never
    re-messaged. The caller supplies the already-open page; browser lifetime
    is owned by the caller.

    `limit` caps how many profiles are visited this run, independent of
    daily_limit -- for a smoke test on one person before a real run.
    `dry_run` runs the full flow, including opening each real Message thread
    and running the conversation-history check, but never fills the compose
    box or clicks Send, and never calls mark_messaged -- so it leaves no
    trace of having "messaged" anyone, only the harmless queueing insert from
    add_first_degree_prospects. Use it to verify `_has_existing_conversation`
    against real threads before trusting it to actually send.
    """
    if daily_limit is None:
        daily_limit = config.daily_message_limit(load_config())

    url = first_degree_search_url(keywords)
    await page.goto(url, wait_until="domcontentloaded")
    if _is_checkpoint(page.url):
        raise CheckpointError(f"Checkpoint hit while loading {url}.")

    matches = await get_users(page, db_path)  # same card scraper as the Connect-search flow
    _dbg(f"{len(matches)} 1st-degree match(es) for keywords={keywords!r}")
    if not matches:
        return

    conn = get_conn(db_path)
    try:
        by_url = add_first_degree_prospects(conn, matches)
        targets = select_first_degree_targets(conn, daily_limit, by_url)
    finally:
        conn.close()

    if limit is not None:
        targets = targets[:limit]

    by_profile_url = {m["profile_url"]: m for m in matches}
    tag = "DRY RUN: " if dry_run else ""
    _dbg(f"{tag}{len(targets)} due a first message (daily_limit={daily_limit}, limit={limit})")

    for n, row in enumerate(targets):
        user = by_profile_url[row["profile_url"]]
        profile_url = row["profile_url"]

        if n:
            await asyncio.sleep(_gap("action_gap_seconds"))

        await page.goto(profile_url, wait_until="domcontentloaded")
        if _is_checkpoint(page.url):
            raise CheckpointError(f"Checkpoint hit while loading {profile_url}.")

        box = await _open_message_thread(page)
        if box is None:
            print(f"Could not open message thread for {profile_url}")
            await _dump_debug(page, "message_thread_not_found")
            continue

        has_conversation = await _has_existing_conversation(page)
        bubble_count = await page.locator(_MSG_BUBBLE).count()
        _dbg(
            f"{tag}{user['name']} ({profile_url}): "
            f"{bubble_count} existing bubble(s) matched -> "
            f"{'skip (already messaged)' if has_conversation else 'would send'}"
        )

        if has_conversation:
            print(f"Already have a conversation with {user['name']} -- skipping")
            if not dry_run:
                mark_messaged(row["id"], company="", db_path=db_path)
            continue

        position = await _current_position(page)
        if position is None:
            print(f"Skipping {profile_url}: could not read a current role; not messaged")
            await _dump_debug(page, "current_position_not_found")
            continue
        company, role = position
        first_name = user["name"].split()[0]
        message = config.render_message(message_template, first_name=first_name, company=company, role=role)

        if dry_run:
            print(f"{tag}would send to {user['name']} ({profile_url}):\n  {message!r}")
            continue

        try:
            await box.fill(message)
            await page.get_by_role("button", name="Send", exact=True).click(timeout=8000)
        except Exception:
            print(f"Could not send message for {profile_url}")
            continue

        mark_messaged(row["id"], company, db_path=db_path)
        print(f"Sent first message to {profile_url}")


async def run(
    playwright, url: str, users: list[dict] | None = None, db_path: str | None = None
) -> None:
    """Open `url` with the saved session and hold the window open."""
    browser, context = await launch(playwright)

    try:
        page = await context.new_page()
        await assert_logged_in(page)
        await page.goto(url, wait_until="domcontentloaded")

        if _is_checkpoint(page.url):
            raise CheckpointError(f"Checkpoint hit while loading {url}.")

        # Reuse the page opened for search; connect_users does not launch or
        # close a browser of its own.
        users = await get_users(page, db_path)
        queue_users(users, db_path)

        print("Would you like to continue the sequence? (y/n): ", end="")
        choice = await asyncio.to_thread(input)
        if choice.lower() == "y":
            await find_queued_prospects(db_path)
        else:
            print("Sequence aborted. You can run the 'continue' command later to connect with queued users.")
        await asyncio.Event().wait()
    finally:
        await browser.close()



    
