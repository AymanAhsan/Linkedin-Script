"""Entry point.

    python cli.py login     one-time manual sign-in; saves the session
    python cli.py search          open the configured search with that session
    python cli.py daily-sequence  queue prospects, connect, check replies, and message
    python cli.py job-sequence    search jobs, then run daily-sequence for those employers
"""

import argparse
import asyncio
import re
from contextlib import closing, nullcontext

from playwright.async_api import async_playwright

import config
import env_config  # noqa: F401  (loads .env so CONFIG_PATH / STATE_DB can live there)
from config import link_builder
from db import (
    PROSPECT_STATUSES,
    check_replies,
    connection_lock,
    find_queued_prospects,
    get_conn,
    list_prospects,
    remaining_connection_budget,
    send_due_messages,
)


def load_config() -> dict:
    """Read and validate the config file (CONFIG_PATH, else repo-root config.json).

    Kept as the single entry point: db.py and browser_actions.py import it from
    here, and tests patch it.
    """
    return config.read_config()


def _state_db() -> str:
    try:
        return config.state_db_path(load_config())
    except config.ConfigNotFoundError:  # read-only commands like view_queue need no config
        return config.state_db_path({})


def _gap(name: str) -> float:
    """A jittered pause (seconds) from config["pacing"][name], never below the floor.
    With no config file the default (floor) range applies."""
    try:
        cfg = load_config()
    except config.ConfigNotFoundError:
        cfg = {}
    return config.jitter(cfg, name)


async def cmd_login() -> None:
    # Imported here, not at module level: browser_actions imports load_config
    # back from this module, so importing it before load_config is defined
    # would deadlock the cycle.
    import browser_actions

    async with async_playwright() as playwright:
        await browser_actions.save_login(playwright)



async def cmd_search() -> None:
    import browser_actions

    settings = load_config()
    config.require_keys(settings, "target_companies", "titles")
    url = link_builder(
        settings["target_companies"],
        settings["titles"],
        connected=settings.get("connected", False),
    )
    async with async_playwright() as playwright:
        await browser_actions.run(playwright, url, db_path=config.state_db_path(settings))


async def cmd_collect_prospects() -> None:
    """Run the search stage without waiting for interactive confirmation.

    ``search`` remains an interactive command for inspecting results. The daily
    sequence uses this version so it can continue directly into the capped
    connect, reply-check, and message stages.
    """
    import browser_actions

    settings = load_config()
    config.require_keys(settings, "target_companies", "titles")
    url = link_builder(
        settings["target_companies"],
        settings["titles"],
        connected=settings.get("connected", False),
    )
    db_path = config.state_db_path(settings)

    async with async_playwright() as playwright:
        browser, context = await browser_actions.launch(playwright)
        try:
            page = await context.new_page()
            await browser_actions.assert_logged_in(page)
            await page.goto(url, wait_until="domcontentloaded")
            if browser_actions._is_checkpoint(page.url):
                raise browser_actions.CheckpointError(
                    f"Checkpoint hit while loading {url}."
                )
            browser_actions.queue_users(await browser_actions.get_users(page, db_path), db_path)
        finally:
            await browser.close()


async def cmd_message_connections(limit: int | None = None, dry_run: bool = False) -> None:
    """Sweep 1st-degree connections matching config["connection_search_keywords"]
    and send the template message to whoever hasn't been messaged yet.

    Independent of daily-sequence's connect queue -- targets people already
    connected on LinkedIn, including ones connected before this tool existed.
    """
    import browser_actions

    settings = load_config()
    config.require_keys(settings, "message_template")
    keywords = settings.get("connection_search_keywords", config.DEFAULT_SEARCH_KEYWORDS)
    message_template = settings["message_template"]
    db_path = config.state_db_path(settings)

    async with async_playwright() as playwright:
        browser, context = await browser_actions.launch(playwright)
        try:
            page = await context.new_page()
            await browser_actions.assert_logged_in(page)
            await browser_actions.message_first_degree_matches(
                page, keywords, message_template, db_path=db_path, limit=limit, dry_run=dry_run
            )
        finally:
            await browser.close()


async def cmd_connect_for_job(job_id: int, limit: int, send: bool) -> None:
    """Find unconnected employees and optionally invite them for a specific job."""
    from jobs import store
    from jobs.settings import load_settings

    settings = load_settings()
    settings_cfg = load_config()
    daily_limit = config.daily_connection_limit(settings_cfg)
    db_path = config.state_db_path(settings_cfg)
    opener = store.connect if send else store.connect_copy
    lock = connection_lock(db_path) if send else nullcontext(True)
    with lock as held:
        if not held:
            raise RuntimeError("Another connection-request run is active.")
        with closing(opener(db_path)) as conn:
            await _connect_for_job(conn, job_id, limit, send, daily_limit, settings)


async def _connect_for_job(conn, job_id, limit, send, daily_limit, settings) -> None:
    import browser_actions
    from jobs import contacts, outreach, store

    job = store.get_job(conn, job_id)
    if job is None or job["status"] in ("rejected", "dismissed"):
        raise RuntimeError(f"Job {job_id} is unavailable for referral outreach.")
    budget = remaining_connection_budget(conn, daily_limit)
    if send and not budget:
        print(f"Daily connection limit of {daily_limit} reached.")
        return
    target = min(limit, budget) if send else limit
    print(f"Searching for contacts for {job['title']} at {job['company']}.")

    async with async_playwright() as playwright:
        browser, context = await browser_actions.launch(playwright)
        try:
            page = await context.new_page()
            await browser_actions.assert_logged_in(page)
            candidates = await _find_referral_candidates(page, conn, job, target, settings)
            if not candidates:
                print(f"Nobody new to invite was found at {job['company']}. Reposting and "
                      "stealth listings often name no searchable employer. Look by hand:")
                for label, url in contacts.search_links(job["company"], job["role_family"],
                                                        settings):
                    print(f"  {label}: {url}")
                return
            if not send:
                for kind, person in candidates[:target]:
                    print(f"{kind} | {person['name']} | {person['headline']} | "
                          f"{person['profile_url']}")
                print(f"{min(target, len(candidates))} candidate(s) shown. "
                      "Pass --send to send invites.")
                return

            sent = 0
            attempted = False
            for kind, person in candidates:
                if sent >= target or not remaining_connection_budget(conn, daily_limit):
                    break
                thread = outreach.stage_referral_invite(
                    conn, job, person, settings,
                    role="recruiter" if kind == "recruiter" else "primary",
                )
                if thread is None:
                    continue
                if attempted:
                    await asyncio.sleep(_gap("action_gap_seconds"))
                attempted = True
                result = await browser_actions.send_connection_request(
                    page, person["profile_url"], confirm=True,
                )
                if result == "unavailable":
                    print(f"No available Connect action for {person['name']}.")
                    continue
                if result == "email_required":
                    outreach.drop_email_required(conn, thread)
                    print(f"Blacklisted {person['name']}: LinkedIn requires their email to connect.")
                    continue
                outreach.record_referral_invite(conn, job_id, thread, settings)
                if result == "sent":
                    sent += 1
                    print(f"Sent connection request to {person['name']}.")
                else:
                    print(f"Recorded an already-pending invite for {person['name']}.")
            print(f"{sent} new connection request(s) sent for job {job_id}.")
        finally:
            await browser.close()


async def _find_referral_candidates(page, conn, job, target, settings) -> list[tuple[str, dict]]:
    """(kind, person) pairs at the job's company, alternating engineers and recruiters.

    Engineers in a similar role come first. With a target of one, recruiters are
    only searched when no engineer turns up.
    """
    import browser_actions
    from jobs import contacts, outreach

    found = {"engineer": {}, "recruiter": {}}
    searched = False

    async def search(url):
        nonlocal searched
        if searched:
            await asyncio.sleep(_gap("search_gap_seconds"))
        searched = True
        for person in await browser_actions.search_people(page, url):
            kind = contacts.referral_kind(person, job, settings)
            if kind and outreach.referral_invite_candidate(conn, job, person):
                found[kind].setdefault(person["profile_url"].rstrip("/").casefold(), person)

    for _, url in contacts.search_links(
        job["company"], job["role_family"], settings, employees_only=True,
    ):
        await search(url)
        if len(found["engineer"]) >= target:
            break
    if target > 1 or not found["engineer"]:
        await search(contacts.recruiter_search_link(job["company"], job["level"])[1])

    engineers = sorted(
        found["engineer"].values(),
        key=lambda p: not contacts.similar_role(p["headline"], job["role_family"]),
    )
    recruiters = list(found["recruiter"].values())
    mixed = []
    for index in range(max(len(engineers), len(recruiters))):
        mixed += [("engineer", p) for p in engineers[index:index + 1]]
        mixed += [("recruiter", p) for p in recruiters[index:index + 1]]
    return mixed


async def _run_stages(first_label, first_stage) -> None:
    """Find people with `first_stage`, then connect, check replies and message."""
    stages = (
        (first_label, first_stage),
        ("Send connection requests", find_queued_prospects),
        ("Check accepted connections", check_replies),
        ("Send due follow-up messages", send_due_messages),
    )

    for label, stage in stages:
        print(f"\n== {label} ==")
        await stage()


async def cmd_daily_sequence() -> None:
    """Run the complete daily outreach workflow using the configured limits."""
    await _run_stages("Search and queue prospects", cmd_collect_prospects)
    print("\nDaily sequence complete.")


# The job stages and the daily stages must use the same database: both resolve
# it through config.state_db_path (env STATE_DB, config state_db_path, or the
# repo-root state.db that jobs.store.DEFAULT_DB also points at).
# Employer names that identify nobody to search for.
_UNSEARCHABLE_EMPLOYER = re.compile(r"\b(stealth|confidential|undisclosed)\b", re.IGNORECASE)


def _plan_people_searches(conn, settings, connected: bool, max_companies: int) -> list[dict]:
    """One people search per employer with an open job.

    Employers never searched come first, then the least recently searched, so
    repeated runs work through all of them. Ties go to the best job score.
    """
    from jobs import contacts

    jobs = conn.execute(
        "SELECT company, company_key, role_family FROM jobs "
        "WHERE status IN ('new', 'review') ORDER BY score DESC, id"
    ).fetchall()
    employers = {}
    for job in jobs:
        if _UNSEARCHABLE_EMPLOYER.search(job["company"]):
            continue
        employer = employers.setdefault(
            job["company_key"], {"company": job["company"], "titles": {}},
        )
        employer["titles"][contacts.search_title(job["role_family"])] = None

    searched = dict(conn.execute(
        "SELECT source, MAX(ran_at) FROM source_runs WHERE source LIKE 'people:%' "
        "GROUP BY source"
    ).fetchall())
    ordered = sorted(employers.items(), key=lambda item: searched.get(f"people:{item[0]}", ""))
    return [
        {
            "company": employer["company"],
            "company_key": key,
            "titles": list(employer["titles"]),
            "url": link_builder([employer["company"]], list(employer["titles"]),
                                connected=connected),
        }
        for key, employer in ordered[:max_companies]
    ]


def _describe_searches(searches) -> None:
    if not searches:
        print("No open jobs with a searchable employer.")
    for search in searches:
        print(f"{search['company']}: {', '.join(search['titles'])}")


def _search_linkedin_jobs(settings) -> None:
    """The first stage. Raises, so no later stage runs, if the search did not work.

    Must be called outside an event loop: the LinkedIn source starts its own.
    """
    from jobs import sync

    result = sync.run_sync(
        settings, _state_db(), sources=[_linkedin_job_source(settings)], out=print,
    )
    if result["status"] == "skipped":
        raise RuntimeError("Another job sync is running. Nothing was sent.")
    # run_sync isolates source failures, including checkpoints. Here they are fatal.
    failed = [s["error"] for s in result["sources"] if not s["ok"]]
    if failed:
        raise RuntimeError(f"STOPPED: the job search failed ({failed[0]}). Nothing was sent.")
    print(f"{len(result['new_jobs'])} new job(s).")


async def _find_people_for_jobs(settings, max_companies: int) -> None:
    """Search each employer the way daily-sequence does and queue who turns up."""
    import browser_actions
    from db import keep_automatic
    from jobs import store

    connected = load_config().get("connected", False)
    state_db = _state_db()
    with closing(store.connect(state_db)) as conn:
        searches = _plan_people_searches(conn, settings, connected, max_companies)
    if not searches:
        _describe_searches(searches)
        return

    async with async_playwright() as playwright:
        browser, context = await browser_actions.launch(playwright)
        try:
            page = await context.new_page()
            await browser_actions.assert_logged_in(page)
            for index, search in enumerate(searches):
                if index:
                    await asyncio.sleep(_gap("company_gap_seconds"))
                _describe_searches([search])
                await page.goto(search["url"], wait_until="domcontentloaded")
                browser_actions._assert_invite_session(page)
                users = await browser_actions.get_users(page, state_db)
                # get_users stops quietly on a checkpoint; this does not.
                browser_actions._assert_invite_session(page)
                browser_actions.queue_users(users, state_db)
                with closing(store.connect(state_db)) as conn, store.transaction(conn):
                    keep_automatic(conn, [user["profile_url"] for user in users])
                    conn.execute(
                        "INSERT INTO source_runs (source, ran_at, ok, fetched, new_jobs) "
                        "VALUES (?,?,1,?,0)",
                        (f"people:{search['company_key']}", store.now_iso(), len(users)),
                    )
        finally:
            await browser.close()


def cmd_job_sequence(max_companies: int = 5, dry_run: bool = False) -> None:
    """Search LinkedIn Jobs, then run the daily sequence for those employers."""
    from jobs import store
    from jobs.settings import load_settings

    settings = load_settings()
    if dry_run:
        connected = load_config().get("connected", False)
        with closing(store.connect_copy(_state_db())) as conn:
            _describe_searches(
                _plan_people_searches(conn, settings, connected, max_companies))
        print("Dry run: jobs already stored only. No browser opened, nothing sent.")
        return

    print("\n== Search LinkedIn jobs ==")
    _search_linkedin_jobs(settings)
    asyncio.run(_run_stages(
        "Find people at those companies",
        lambda: _find_people_for_jobs(settings, max_companies),
    ))
    print("\nJob sequence complete.")


def _format_queue(rows) -> str:
    """Format prospect rows as a readable terminal table."""
    columns = (
        ("ID", "id"),
        ("Name", "name"),
        ("Status", "status"),
        ("Company", "company"),
        ("Title", "title"),
        ("Profile URL", "profile_url"),
        ("Connection sent", "connection_sent_at"),
        ("Connected", "connected_at"),
        ("Messaged", "messaged_at"),
    )
    values = [
        [str(row[key]) if row[key] is not None else "" for _, key in columns]
        for row in rows
    ]
    widths = [
        max(len(header), *(len(row[index]) for row in values))
        for index, (header, _) in enumerate(columns)
    ]

    def format_row(values):
        return " | ".join(
            value.ljust(width) for value, width in zip(values, widths)
        )

    header = format_row([header for header, _ in columns])
    separator = "-+-".join("-" * width for width in widths)
    return "\n".join([header, separator, *(format_row(row) for row in values)])


async def cmd_view_queue(statuses=None) -> None:
    """Print the local prospect database, optionally filtered by status."""
    conn = get_conn(path=_state_db())
    try:
        rows = list_prospects(conn, statuses)
    finally:
        conn.close()

    if not rows:
        if statuses:
            print(f"No prospects found with status: {', '.join(statuses)}.")
        else:
            print("The prospect queue is empty.")
        return

    print(_format_queue(rows))
    print(f"\n{len(rows)} prospect(s) shown.")


def main() -> None:
    # Job-workflow subcommands never need the browser: hand them off before
    # browser_actions is imported.
    import sys

    from jobs import commands as job_commands

    if len(sys.argv) > 1 and sys.argv[1] in job_commands.NAMES:
        raise SystemExit(job_commands.main(sys.argv[1:], linkedin_source=_linkedin_job_source))

    import browser_actions

    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("login", help="sign in by hand and save the session")
    sub.add_parser("search", help="open the configured LinkedIn search")
    sub.add_parser("continue", help="runs the current sequence")
    job_connect = sub.add_parser(
        "connect-for-job",
        help="find similar-role engineers and recruiters at a job's company and invite them",
    )
    job_connect.add_argument("job_id", type=int)
    job_connect.add_argument("--limit", type=int, default=1,
                             help="maximum candidates to preview or invites to send (default: 1)")
    job_connect.add_argument("--send", action="store_true", help="send and log connection requests")
    sub.add_parser("check-replies", help="mark pending invites as connected once accepted")
    sub.add_parser("send-messages", help="send the one follow-up message to due connections")
    message_connections = sub.add_parser(
        "message-connections",
        help="message existing 1st-degree connections matching a keyword who haven't been messaged yet",
    )
    message_connections.add_argument(
        "--limit", type=int, default=None, help="visit at most this many profiles this run"
    )
    message_connections.add_argument(
        "--dry-run",
        action="store_true",
        help="open each real thread and check for prior messages, but never type or send",
    )
    sub.add_parser(
        "daily-sequence",
        help="run search, connect, check-replies, and send-messages in order",
    )
    job_sequence = sub.add_parser(
        "job-sequence",
        help="search LinkedIn jobs, queue people at those companies, then connect, "
             "check-replies, and send-messages",
    )
    job_sequence.add_argument("--companies", type=int, default=5,
                              help="most companies to search for people per run (default: 5)")
    job_sequence.add_argument("--dry-run", action="store_true",
                              help="list the people searches for stored jobs; open and send nothing")
    view_queue = sub.add_parser("view_queue", help="show prospects in the local queue")
    view_queue.add_argument(
        "--status",
        action="append",
        choices=PROSPECT_STATUSES,
        help="only show this status; repeat to include multiple statuses",
    )

    args = parser.parse_args()
    if args.command == "connect-for-job" and args.limit < 1:
        parser.error("--limit must be at least 1")
    if args.command == "job-sequence" and args.companies < 1:
        parser.error("--companies must be at least 1")
    try:
        if args.command == "view_queue":
            asyncio.run(cmd_view_queue(args.status))
        elif args.command == "job-sequence":
            cmd_job_sequence(args.companies, args.dry_run)
        elif args.command == "connect-for-job":
            asyncio.run(cmd_connect_for_job(args.job_id, args.limit, args.send))
        elif args.command == "message-connections":
            asyncio.run(cmd_message_connections(limit=args.limit, dry_run=args.dry_run))
        else:
            handler = {
                "login": cmd_login,
                "search": cmd_search,
                "continue": find_queued_prospects,
                "check-replies": check_replies,
                "send-messages": send_due_messages,
                "message-connections": cmd_message_connections,
                "daily-sequence": cmd_daily_sequence,
            }[args.command]
            asyncio.run(handler())
    except KeyboardInterrupt:
        pass
    except browser_actions.CheckpointError as exc:
        raise SystemExit(f"\nSTOPPED: {exc}")
    except RuntimeError as exc:
        raise SystemExit(f"\n{exc}")


def _linkedin_job_source(settings):
    import browser_actions

    return browser_actions.LinkedInJobsSource(settings)


if __name__ == "__main__":
    main()
