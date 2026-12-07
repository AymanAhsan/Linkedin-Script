# Job discovery and referral workflow: design

## Invariants

1. Nothing under `jobs/` imports `browser_actions` or Playwright. The user sends
   every LinkedIn message by hand.
2. `prospects` rows are never rewritten wholesale. The only writes are: insert a
   hand-added contact (`status='manual'`, `outreach_owner='jobs'`), claim or
   release one, and fill blank timestamps from recorded outcomes.
3. Claiming a prospect sets `outreach_owner='jobs'`. A claimed `queued` prospect
   also moves to `status='manual'`, because the rotation scheduler has its own
   query on `status='queued'`.
4. Every operation is safe to repeat and to run concurrently.
5. Drafts only state facts found in the role-specific résumé or entered by the
   user. No invented connection, team detail or metric.
6. Logs and `source_runs` hold ids, counts and error classes. No names, message
   text, URLs with tokens, or credentials.
7. Python 3.13, standard library only for the new code.

## Layout and ownership

| File | Responsibility |
|---|---|
| `jobs/models.py`, `jobs/store.py` | Types, schema, dedup (written) |
| `jobs/settings.py` | Load `jobs_config.json` over defaults |
| `jobs/filters.py` | Posting -> `FilterResult` |
| `jobs/contacts.py` | Employer evidence, ranking, search links |
| `jobs/resume.py`, `jobs/drafts.py` | Résumé reader, draft text |
| `jobs/outreach.py` | Matching a job, claims, existing conversations, outcomes, follow-ups |
| `jobs/sources/` | `base.py`, `greenhouse.py`, `lever.py`, `gmail.py`, `manual.py` |
| `jobs/notify.py` | Local notification, idempotent |
| `jobs/sync.py` | Orchestration, lock, dry run |
| `jobs/review.py`, `jobs/commands.py` | Queue rendering, CLI subcommands |

## Interfaces

```python
# jobs/settings.py
load_settings(path=None) -> dict      # defaults merged with jobs_config.json

# jobs/filters.py
evaluate(job: JobPosting, settings: dict, now=None) -> FilterResult

# jobs/contacts.py
refresh_facts(conn, settings) -> None
rank_contacts(conn, job_row, settings) -> dict   # {"primary": c, "backup": c, "recruiter": c}, absent if none
search_links(company: str, role_family: str | None, settings) -> list[tuple[str, str]]
add_contact(conn, name, profile_url, company, settings, *, title=None, kind=None,
            connected=False, verified=False, ccny=False, mutual=None, team=None) -> int

# jobs/outreach.py
prepare_job(conn, job_id: int, settings: dict, now=None, force_new=False) -> dict
    # {"drafts": [ids], "existing": [outreach ids already contacted], "links": [...]}
record_outcome(conn, event, settings, *, job_id=None, outreach_id=None, note=None, now=None) -> None
queue_due_follow_ups(conn, settings, now=None) -> list[int]

# jobs/sources/base.py
class Source(Protocol):
    name: str                                  # unique, e.g. "greenhouse:acme"
    def fetch(self) -> list[JobPosting]: ...   # raise on failure

# jobs/notify.py
notify_new_jobs(conn, settings, send=None, now=None) -> int   # send(title, body) injectable

# jobs/sync.py
ingest(conn, posting, settings, now=None) -> tuple[int, bool]
    # upsert_job -> evaluate -> save_assessment -> prepare_job when accepted
run_sync(settings, db_path=None, sources=None, dry_run=False, send=None, now=None) -> dict
```

## Settings (`jobs_config.json`, gitignored)

```jsonc
{
  "graduation": "YYYY-MM",            // your expected graduation month; null skips the graduation rules
  "college_names": ["Your University"], // legacy spelling "College_names" is still read
  "filters": {
    "role_families": ["backend","platform","developer_tools","product","applied_ai","ml","security","general"],
    "employment_types": ["internship","new_grad"],
    "locations": [],                    // empty = anywhere
    "workplace": [],                    // subset of remote/hybrid/onsite; empty = any
    "max_age_days": 45,
    "title_include": [], "title_exclude": []
  },
  "high_fit_score": 70,
  "urgency": { "near_deadline_days": 7, "fresh_posting_days": 3, "fast_moving_companies": [] },
  "company_aliases": { "Example Holdings": "Example" },
  "sources": {
    "greenhouse": [ { "company": "Example Corp", "board": "example" } ],
    "lever": [ { "company": "Example Corp", "site": "example" } ],
    "gmail": { "enabled": false, "label": "job-alerts",
               "credentials_file": "~/.linkedin-outreach/gmail_client.json",
               "token_file": "~/.linkedin-outreach/gmail_token.json", "max_messages": 50 }
  },
  "watchlist": ["Example Corp"],
  "resume_dir": "~/Documents/Resumes",
  "resumes": { "backend": "backend_resume.docx", "general": "general_resume.docx" },
  "projects": { "backend": "Project A", "platform": "Project A", "developer_tools": "Project B",
                "security": "Project C", "applied_ai": "Project C", "product": null,
                "ml": null, "general": "Project A" },
  "sender_name": "Your Name",
  "school_short": "Your School",
  "connection_note_limit": 300,
  "follow_up_days": 7,
  "notify": { "enabled": true },
  "sync_interval_minutes": 60,
  "priority_window_days": 3,
  "pause_rotation_for_new_openings": true
}
```

`"*"` (or a list containing it) in any `filters` field switches that filter off;
`employment_types: "*"` also drops the early-career-signal requirement below. The
other hard rejects are not configurable and still apply. `load_settings` raises on
`"*"` anywhere else.

## Rules

**Filters.** Hard reject: seniority titles (senior, staff, principal, lead,
manager, II, III), required years of experience of 2 or more, PhD/Master's
required, a stated graduation window that excludes the configured graduation month, an internship for a
summer after graduation, a non-engineering title, a disabled role
family, location/workplace/age outside the configured filter. `unclear` (never
rejected): no graduation statement, no description, or level not determinable
for a posting with no description. A described posting with no internship or
early-career signal is rejected. "Preferred"/"plus" wording is not a
requirement. Role family comes from title first, then description evidence.
Every decision appends a human-readable reason.

**Employer evidence**, strongest first: `user` with verified=1; `headline`
("@ X" or "at X" for the *current* role, so not "Former", "ex-", "Incoming",
or a school); `search` (`prospects.company`, only the old search target).
Only the user sets verified.

**Ranking.** Verified employer, then evidence strength, then relationship
(messaged/replied > connected > invite pending > never contacted), a shared school or
named mutual connection, team/role relevance of the headline. Recruiters are
ranked separately: university/early-career first for internship and new_grad,
otherwise recruiters naming the function. Closed (dismissed) threads are skipped.

**Drafts.** Connected -> `referral_request`. Never contacted -> `connection_note`
(within the limit). Recruiter -> `recruiter_message`. Each names the exact job
title and company. A project sentence is derived from a bullet in that role
family's résumé for the mapped project; if the résumé is missing or has no such
project, leave it out. Mention shared-school overlap or a mutual only when recorded.
Never quote a number that is not in the chosen résumé bullet.

**Duplicate outreach.** An invite already pending, or anyone at the employer
already messaged (from `prospects` or `job_events`), is surfaced in
`existing` and no new first-touch draft is created for that company unless
`force_new`. A pending invite blocks only that person. One open first-touch
draft per person per employer; later openings link to the same thread.

**Outcomes.** `connection_requested`, `accepted` (sets `connected_at`, distinct
from `replied`), `message_sent` (sets `messaged_at`, marks the open draft sent,
schedules one follow-up), `replied`, `referral_submitted`, `applied`,
`interview`, `follow_up_sent`, `dismissed`. Reply, referral and dismissal
cancel the follow-up for that thread. Timestamps use COALESCE: an existing value
is never overwritten. Recording `accepted` replaces an open connection note with
a referral request. Recording the same event twice changes nothing.

**Notifications.** Only accepted jobs with score >= `high_fit_score`, one per
job ever. Claim the `notifications` row first, release it if sending fails.
Content: title, company, posting URL, recommended contact (or "no contact yet"),
deadline if stated, urgency flag, policy warning, and `python cli.py
review-jobs --job ID`.

**Advice line.** Verified `referral_before_application` -> "Get the referral
before applying (verified policy)". Otherwise, near deadline or fresh posting ->
"Apply now; keep the referral request going". Unverified policy is never
asserted.

**Priority over rotation.** New high-fit openings with nothing recorded yet,
first seen within `priority_window_days`, sort first in the queue, and the
rotation scheduler skips its broad slot (it sends nothing for those companies).

## CLI

`sync-jobs [--dry-run] [--source NAME] [--eml-dir DIR]`,
`add-job URL [--title --company --location --description-file --deadline]`,
`view-jobs [--status ...]`, `review-jobs [--job ID]`, `edit-draft DRAFT_ID [--text]`,
`record-outcome EVENT [--job ID] [--thread ID] [--note]`,
`add-contact NAME PROFILE_URL --company X [--job ID] [...]`,
`confirm-contact PROSPECT_ID --company X [--kind --mutual --team --ccny]`,
`set-company-policy COMPANY --referral-before-apply yes|no --evidence TEXT`,
`job-watchlist`, `gmail-login`.
