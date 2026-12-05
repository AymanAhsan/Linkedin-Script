"""CLI subcommands for the job workflow.

Registered into cli.py's parser by `register`, and runnable on their own through
`main`. Nothing here imports browser_actions or Playwright.
"""

import argparse
import json
import sys
from dataclasses import replace
from pathlib import Path

from . import contacts, review, store, sync
from .models import EVENTS, JOB_STATUSES, company_key
from .outreach import prepare_job, record_outcome
from .settings import load_settings
from .sources import greenhouse, lever, manual
from .sources.greenhouse import SourceError

NAMES = (
    "sync-jobs", "add-job", "view-jobs", "review-jobs", "edit-draft", "record-outcome",
    "add-contact", "confirm-contact", "set-company-policy", "job-watchlist", "gmail-login",
    "draft-job",
)


def _common() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--db", help="database path (default: the repo's state.db)")
    common.add_argument("--config", help="jobs_config.json path (default: the repo's)")
    return common


def register(sub) -> None:
    """Add every job subcommand to an argparse subparsers object."""
    common = _common()

    def add(name, help_):
        return sub.add_parser(name, parents=[common], help=help_)

    p = add("sync-jobs", "fetch job sources, filter, draft outreach and notify")
    p.add_argument("--dry-run", action="store_true",
                   help="work on an in-memory copy; write and send nothing")
    p.add_argument("--source", help="only this source name or kind (e.g. greenhouse or linkedin)")
    p.add_argument("--eml-dir", help="read saved LinkedIn alert .eml files from this folder")

    p = add("add-job", "add one posting by URL")
    p.add_argument("url")
    p.add_argument("--title")
    p.add_argument("--company")
    p.add_argument("--location", default="")
    p.add_argument("--description-file")
    p.add_argument("--deadline")
    p.add_argument("--force", action="store_true",
                   help="accept a rejected posting for review anyway")

    p = add("view-jobs", "table of jobs")
    p.add_argument("--status", action="append", choices=JOB_STATUSES,
                   help="repeat for several; default new and review")

    p = add("review-jobs", "the review queue with drafts and contacts")
    p.add_argument("--job", type=int)
    p.add_argument("--no-interactive", action="store_true", help="print only")

    p = add("edit-draft", "change an open draft")
    p.add_argument("draft_id", type=int)
    p.add_argument("--text", help="the new text (omit to open an editor)")

    p = add("record-outcome", "record something that happened")
    p.add_argument("event", choices=EVENTS)
    p.add_argument("--job", type=int)
    p.add_argument("--thread", type=int)
    p.add_argument("--note")

    p = add("add-contact", "add a person you know works at a company")
    p.add_argument("name")
    p.add_argument("profile_url")
    p.add_argument("--company", required=True)
    p.add_argument("--job", type=int, help="draft outreach for this job right away")
    p.add_argument("--title")
    p.add_argument("--kind", choices=("engineer", "recruiter"))
    p.add_argument("--connected", action="store_true")
    p.add_argument("--verified", action="store_true", help="you confirmed their employer")
    p.add_argument("--ccny", action="store_true")
    p.add_argument("--mutual")
    p.add_argument("--team")

    p = add("confirm-contact", "confirm an existing prospect's employer")
    p.add_argument("prospect_id", type=int)
    p.add_argument("--company", required=True)
    p.add_argument("--kind", choices=("engineer", "recruiter"))
    p.add_argument("--mutual")
    p.add_argument("--team")
    p.add_argument("--ccny", action="store_true")

    p = add("set-company-policy", "record a verified referral-before-apply policy")
    p.add_argument("company")
    p.add_argument("--referral-before-apply", required=True, choices=("yes", "no"))
    p.add_argument("--evidence", required=True, help="how you verified it")

    add("job-watchlist", "watchlist companies: openings and who you know")
    add("gmail-login", "one-time Gmail sign-in for LinkedIn job alerts")

    p = add("draft-job", "(re)prepare outreach drafts for one job")
    p.add_argument("job_id", type=int)
    p.add_argument("--force-new", action="store_true",
                   help="draft a new first touch even though someone there was already contacted")


# --- handlers ---------------------------------------------------------------

def _sync(args, settings, out, send=None, linkedin_source=None, **_):
    sources = None
    if args.source and args.source.casefold() == "linkedin" and linkedin_source:
        if args.eml_dir:
            raise ValueError("Choose either --source linkedin or --eml-dir.")
        sources = [linkedin_source(settings)]
    result = sync.run_sync(
        settings, args.db, sources=sources, dry_run=args.dry_run,
        only=args.source, eml_dir=args.eml_dir,
        send=send, out=out,
    )
    if result["status"] == "skipped":
        out("Skipped: another sync is already running.")
        return 0
    out(f"{'Dry run: ' if result['dry_run'] else ''}{len(result['new_jobs'])} new job(s), "
        f"{result['drafts_created']} draft(s), {len(result['follow_ups'])} follow-up(s), "
        f"{result['notified'] if not result['dry_run'] else len(result['would_notify'])} "
        f"notification(s).")
    for name in result["skipped_sources"]:
        out(f"({name} skipped in a dry run)")
    if result["new_jobs"] and not result["dry_run"]:
        out("Find people at those companies: run view-jobs for the job IDs, then "
            "connect-for-job ID --limit 4")
    failed = [s for s in result["sources"] if not s["ok"]]
    return 1 if failed or result["notify_failed"] else 0


def _add_job(args, settings, out, conn, opener=None, **_):
    url = args.url
    try:
        if greenhouse.parse_url(url):
            posting = greenhouse.fetch_one(url, opener, company=args.company)
        elif lever.parse_url(url):
            posting = lever.fetch_one(url, opener, company=args.company)
        else:
            if not (args.title and args.company):
                out("This is not a Greenhouse or Lever URL, so I need --title and --company.")
                return 2
            posting = None
        description = Path(args.description_file).read_text(encoding="utf-8") \
            if args.description_file else None
        if posting is None:
            posting = manual.build_posting(
                url, args.title, args.company, location=args.location,
                description=description or "", deadline=args.deadline)
        else:
            changes = {k: v for k, v in (
                ("title", args.title), ("company", args.company),
                ("location", args.location or None), ("description", description),
                ("deadline", manual.build_posting(
                    url, "x", "x", deadline=args.deadline).deadline if args.deadline else None),
            ) if v}
            posting = replace(posting, **changes)
    except SourceError as exc:
        out(f"Could not fetch that posting ({exc}). Pass --title and --company to add it by hand.")
        return 1
    except (OSError, ValueError) as exc:
        out(f"Could not add the job: {exc}")
        return 2

    job_id, is_new = sync.ingest(conn, posting, settings)
    job = store.get_job(conn, job_id)
    if job["status"] == "rejected" and args.force:
        sync.force_review(conn, job_id, settings)
        job = store.get_job(conn, job_id)
    out(f"Job #{job_id} ({'new' if is_new else 'already known'}): "
        f"{job['company']} - {job['title']}")
    out(f"Decision: {job['status']} (eligibility {job['eligibility']}, score {job['score']})")
    for reason in json.loads(job["reasons"] or "[]"):
        out(f"  - {reason}")
    if job["status"] == "rejected":
        out("Rejected, so nothing was drafted. Use --force to accept it for review anyway.")
    else:
        out(f"Next: python cli.py review-jobs --job {job_id}")
    return 0


def _review(args, settings, out, conn, io=None, interactive=None, **_):
    if interactive is None:
        interactive = (not args.no_interactive) and sys.stdin.isatty()
    review.review_jobs(conn, settings, job_id=args.job, interactive=interactive,
                       out=out, io=io)
    return 0


def _edit_draft(args, settings, out, conn, io=None, **_):
    text = args.text
    if text is None:
        row = conn.execute("SELECT body FROM drafts WHERE id = ?", (args.draft_id,)).fetchone()
        if row is None:
            out(f"No draft {args.draft_id}.")
            return 2
        text = (io or review.SystemIO()).edit(row["body"])
    try:
        review.edit_draft(conn, args.draft_id, text or "", settings)
    except ValueError as exc:
        out(f"Not saved: {exc}")
        return 2
    out(f"Draft {args.draft_id} updated.")
    return 0


def _record(args, settings, out, conn, **_):
    try:
        record_outcome(conn, args.event, settings, job_id=args.job,
                       outreach_id=args.thread, note=args.note)
    except ValueError as exc:
        out(f"Not recorded: {exc}")
        return 2
    out(f"Recorded {args.event}.")
    return 0


def _drafts_for(conn, job_id) -> int:
    return conn.execute("SELECT COUNT(*) FROM drafts WHERE job_id = ? AND status = 'open'",
                        (job_id,)).fetchone()[0]


def _add_contact(args, settings, out, conn, **_):
    try:
        pid = contacts.add_contact(
            conn, args.name, args.profile_url, args.company, settings, title=args.title,
            kind=args.kind, connected=args.connected, verified=args.verified,
            ccny=args.ccny, mutual=args.mutual, team=args.team)
    except ValueError as exc:
        out(f"Not added: {exc}")
        return 2
    out(f"Contact saved (prospect {pid}).")
    if args.job is not None:
        return _prepare(conn, settings, out, args.job, False)
    return 0


def _prepare(conn, settings, out, job_id, force_new) -> int:
    if store.get_job(conn, job_id) is None:
        out(f"No job {job_id}.")
        return 2
    result = prepare_job(conn, job_id, settings, force_new=force_new)
    out(f"Job {job_id}: {len(result['drafts'])} new draft(s), "
        f"{len(result['existing'])} existing conversation(s) at this company.")
    if result["links"]:
        out("Nobody known there yet; search links:")
        for label, url in result["links"]:
            out(f"  {label}: {url}")
    if result["existing"] and not result["drafts"] and not force_new:
        out("Someone there was already contacted, so no new first touch was drafted. "
            f"Override with: python cli.py draft-job {job_id} --force-new")
    return 0


def _draft_job(args, settings, out, conn, **_):
    return _prepare(conn, settings, out, args.job_id, args.force_new)


def _confirm(args, settings, out, conn, **_):
    row = conn.execute("SELECT * FROM prospects WHERE id = ?", (args.prospect_id,)).fetchone()
    if row is None:
        out(f"No prospect {args.prospect_id}.")
        return 2
    ck = company_key(args.company, settings.get("company_aliases"))
    fact = conn.execute("SELECT ccny FROM contact_facts WHERE prospect_id = ? AND company_key = ?",
                        (row["id"], ck)).fetchone()
    contacts.add_contact(
        conn, row["name"], row["profile_url"], args.company, settings, kind=args.kind,
        verified=True, ccny=bool(args.ccny or (fact and fact["ccny"])),
        mutual=args.mutual, team=args.team)
    out(f"Confirmed prospect {row['id']} works at {args.company}.")
    return 0


def _policy(args, settings, out, conn, **_):
    evidence = args.evidence.strip()
    if not evidence:
        out("--evidence is required: say how you verified the policy.")
        return 2
    ck = company_key(args.company, settings.get("company_aliases"))
    if not ck:
        out("A company name is required.")
        return 2
    with store.transaction(conn):
        conn.execute(
            "INSERT OR REPLACE INTO company_policies (company_key, company, "
            "referral_before_application, evidence, verified_at) VALUES (?,?,?,?,?)",
            (ck, args.company, int(args.referral_before_apply == "yes"), evidence,
             store.now_iso()))
    out(f"Recorded: {args.company} "
        f"{'requires' if args.referral_before_apply == 'yes' else 'does not require'} "
        "a referral before applying.")
    return 0


def _watchlist(args, settings, out, conn, **_):
    names = settings.get("watchlist", [])
    if not names:
        out("The watchlist is empty. Add company names under \"watchlist\" in jobs_config.json.")
        return 0
    contacts.refresh_facts(conn, settings)
    for name in names:
        ck = company_key(name, settings.get("company_aliases"))
        out(f"{name}")
        jobs = conn.execute(
            "SELECT * FROM jobs WHERE company_key = ? AND status IN ('new', 'review') "
            "ORDER BY score DESC, id", (ck,)).fetchall()
        for job in jobs:
            out(f"  job #{job['id']}: {job['title']} (score {job['score']}, "
                f"{job['eligibility']}) {job['url']}")
        if not jobs:
            out("  no open qualifying jobs")
        people = contacts.company_contacts(conn, ck)
        for person in people:
            out(f"  contact: {person['name']} ({person['relationship']}) {person['profile_url']}")
        if not people:
            out("  nobody known there; find someone:")
            for label, url in contacts.search_links(name, None, settings):
                out(f"    {label}: {url}")
    return 0


def _gmail_login(args, settings, out, login=None, **_):
    from .sources import gmail
    config = settings.get("sources", {}).get("gmail", {})
    try:
        (login or gmail.login)(config.get("credentials_file"), config.get("token_file"))
    except SourceError as exc:
        out(f"Gmail sign-in failed ({exc}).")
        return 1
    out("Gmail sign-in saved.")
    return 0


HANDLERS = {
    "add-job": _add_job, "view-jobs": None, "review-jobs": _review,
    "edit-draft": _edit_draft, "record-outcome": _record, "add-contact": _add_contact,
    "confirm-contact": _confirm, "set-company-policy": _policy,
    "job-watchlist": _watchlist, "draft-job": _draft_job,
}


def dispatch(args, out=review.emit, **inject) -> int:
    """Run the parsed subcommand. `inject` carries test doubles (send, opener, io, login)."""
    try:
        settings = load_settings(args.config)
    except (ValueError, OSError) as exc:
        out(f"Could not read the job settings: {exc}")
        return 2
    if args.command == "gmail-login":
        return _gmail_login(args, settings, out, **inject)
    if args.command == "sync-jobs":
        try:
            return _sync(args, settings, out, **inject)
        except ValueError as exc:
            out(str(exc))
            return 2
    conn = store.connect(args.db)
    try:
        if args.command == "view-jobs":
            review.view_jobs(conn, args.status, out)
            return 0
        return HANDLERS[args.command](args, settings, out, conn=conn, **inject)
    finally:
        conn.close()


def main(argv=None, out=review.emit, **inject) -> int:
    parser = argparse.ArgumentParser(prog="cli.py")
    sub = parser.add_subparsers(dest="command", required=True)
    register(sub)
    return dispatch(parser.parse_args(argv), out, **inject)
