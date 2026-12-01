"""Entry point.

    python cli.py login     one-time manual sign-in; saves the session
    python cli.py search          open the configured search with that session
    python cli.py daily-sequence  queue prospects, connect, check replies, and message
"""

import argparse
import asyncio
import json
import random
from contextlib import closing, nullcontext
from pathlib import Path

from playwright.async_api import async_playwright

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
    with open(Path(__file__).with_name("config.json")) as f:
        return json.load(f)


async def cmd_login() -> None:
    # Imported here, not at module level: browser_actions imports load_config
    # back from this module, so importing it before load_config is defined
    # would deadlock the cycle.
    import browser_actions

    async with async_playwright() as playwright:
        await browser_actions.save_login(playwright)



async def cmd_search() -> None:
    import browser_actions

    config = load_config()
    url = link_builder(
        config["target_companies"],
        config["titles"],
        connected=config.get("connected", False),
    )
    async with async_playwright() as playwright:
        await browser_actions.run(playwright, url)


async def cmd_collect_prospects() -> None:
    """Run the search stage without waiting for interactive confirmation.

    ``search`` remains an interactive command for inspecting results. The daily
    sequence uses this version so it can continue directly into the capped
    connect, reply-check, and message stages.
    """
    import browser_actions

    config = load_config()
    url = link_builder(
        config["target_companies"],
        config["titles"],
        connected=config.get("connected", False),
    )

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
            browser_actions.queue_users(await browser_actions.get_users(page))
        finally:
            await browser.close()


async def cmd_message_connections(limit: int | None = None, dry_run: bool = False) -> None:
    """Sweep 1st-degree connections matching config["connection_search_keywords"]
    and send the template message to whoever hasn't been messaged yet.

    Independent of daily-sequence's connect queue -- targets people already
    connected on LinkedIn, including ones connected before this tool existed.
    """
    import browser_actions

    config = load_config()
    keywords = config.get("connection_search_keywords", "Engineer")
    message_template = config["message_template"]

    async with async_playwright() as playwright:
        browser, context = await browser_actions.launch(playwright)
        try:
            page = await context.new_page()
            await browser_actions.assert_logged_in(page)
            await browser_actions.message_first_degree_matches(
                page, keywords, message_template, limit=limit, dry_run=dry_run
            )
        finally:
            await browser.close()


async def cmd_connect_for_job(job_id: int, limit: int, send: bool) -> None:
    """Find unconnected employees and optionally invite them for a specific job."""
    from jobs import store
    from jobs.settings import load_settings

    settings = load_settings()
    daily_limit = load_config().get("daily_connection_limit", 10)
    opener = store.connect if send else store.connect_copy
    lock = connection_lock(store.DEFAULT_DB) if send else nullcontext(True)
    with lock as held:
        if not held:
            raise RuntimeError("Another connection-request run is active.")
        with closing(opener()) as conn:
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
            results = {}
            searches = contacts.search_links(
                job["company"], job["role_family"], settings, employees_only=True,
            )
            for _, url in searches:
                for person in await browser_actions.search_people(page, url):
                    if (contacts.matches_referral_search(person, job, settings)
                            and outreach.referral_invite_candidate(conn, job, person)):
                        key = person["profile_url"].rstrip("/").casefold()
                        results.setdefault(key, person)
                if len(results) >= target:
                    break
            if not send:
                for person in list(results.values())[:target]:
                    print(f"{person['name']} | {person['headline']} | {person['profile_url']}")
                print(f"{min(target, len(results))} candidate(s) shown. Pass --send to send invites.")
                return

            sent = 0
            attempted = False
            for person in results.values():
                if sent >= target or not remaining_connection_budget(conn, daily_limit):
                    break
                thread = outreach.stage_referral_invite(conn, job, person, settings)
                if thread is None:
                    continue
                if attempted:
                    await asyncio.sleep(random.uniform(20, 60))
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


async def cmd_daily_sequence() -> None:
    """Run the complete daily outreach workflow using the configured limits."""
    stages = (
        ("Search and queue prospects", cmd_collect_prospects),
        ("Send connection requests", find_queued_prospects),
        ("Check accepted connections", check_replies),
        ("Send due follow-up messages", send_due_messages),
    )

    for label, stage in stages:
        print(f"\n== {label} ==")
        await stage()

    print("\nDaily sequence complete.")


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
    conn = get_conn(path="state.db")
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
        raise SystemExit(job_commands.main(sys.argv[1:]))

    import browser_actions

    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("login", help="sign in by hand and save the session")
    sub.add_parser("search", help="open the configured LinkedIn search")
    sub.add_parser("continue", help="runs the current sequence")
    job_connect = sub.add_parser(
        "connect-for-job", help="find unconnected employees at a job's company and invite them",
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
    try:
        if args.command == "view_queue":
            asyncio.run(cmd_view_queue(args.status))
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


if __name__ == "__main__":
    main()
