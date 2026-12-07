# LinkedIn Outreach CLI

A personal, single-user CLI that automates LinkedIn connection requests plus a
single follow-up message to SWE/eng employees at specific target companies, to
get referrals.

Low volume by design (single-digit connects/day). Not a SaaS product — no
multi-tenancy, no billing, no per-user proxies. See [CLAUDE.md](CLAUDE.md) for
the full design rationale and constraints.

## Quick start

1. **Install dependencies**

   ```bash
   pip install playwright python-dotenv pytest
   playwright install chrome
   ```

2. **Sign in once, by hand**

   ```bash
   python cli.py login
   ```

   Opens a headed Chrome window. Sign in and complete any 2FA yourself —
   the login form is never scripted, since LinkedIn fingerprints automated
   sign-ins far more aggressively than ordinary browsing. On success this
   writes `storage_state.json` (cookies + localStorage), which every other
   command reuses. That file *is* your logged-in session — keep it out of
   version control and treat it like a credential.

3. **Configure targeting**

   Create `config.json` in the repo root (gitignored):

   ```json
   {
     "target_companies": ["Meta"],
     "titles": ["Software Engineer", "SWE Intern"],
     "daily_connection_limit": 15,
     "daily_message_limit": 1,
     "wait_days_before_message": 2,
     "find_users": 5,
     "message_template": "Hey {first_name}, I saw you work at {company} as {article} {role}. ..."
   }
   ```

4. **Run the daily sequence**

   ```bash
   python cli.py daily-sequence
   ```

   Runs search → connect → check-replies → send-messages in order, each
   respecting the caps in `config.json`.

## CLI surface

| Command | What it does |
|---|---|
| `python cli.py login` | One-time manual sign-in; saves the session to `storage_state.json`. |
| `python cli.py search` | Opens the configured LinkedIn search interactively and queues new prospects. |
| `python cli.py daily-sequence` | Runs the full workflow: collect prospects → send connection requests → check for accepted invites → send due follow-ups. |
| `python cli.py continue` | Sends connection requests to queued prospects (respects the daily cap). |
| `python cli.py check-replies` | Scans your Connections page and promotes accepted invites to `connected`. |
| `python cli.py send-messages` | Sends the one follow-up message to connections that are past `wait_days_before_message`. |
| `python cli.py view_queue [--status STATUS ...]` | Prints the local prospect queue as a table; repeat `--status` to filter. |

## How it works

- **Browser automation**: [browser_actions.py](browser_actions.py) wraps
  Playwright, driving a real Chrome install (`channel="chrome"`) with a
  pinned fingerprint (fixed viewport/locale/timezone) rather than the
  bundled Chromium. Auth rides on `storage_state.json`, not a copied Chrome
  profile — profile copying was ruled out because Chrome's cookie
  encryption is DPAPI-bound to the Windows account and, from Chrome 127+,
  further protected by App-Bound Encryption.
- **State**: [db.py](db.py) is a small SQLite layer (`state.db`, gitignored)
  tracking each prospect through a status pipeline:

  ```
  queued → connection_sent → connected → messaged → replied
  ```

  If LinkedIn asks for a member's email before it will send the invite, that
  person is moved out of the queue into the `blacklist` table. They no longer
  appear in search results and cannot be queued or added again.

  Daily caps are enforced by counting rows already timestamped since
  midnight, not by an in-memory counter, so the cap survives restarts.
- **Search targeting**: [config.py](config.py) builds a LinkedIn people-search
  URL by ORing every `title × company` combination from `config.json`.
- **Safety stop**: any CAPTCHA or security checkpoint raises
  `browser_actions.CheckpointError` and halts immediately — the tool never
  attempts to solve or bypass one. Resolve it by hand in a normal browser,
  then re-run `python cli.py login`.

## Configuration reference (`config.json`)

| Key | Purpose |
|---|---|
| `target_companies` | List of company names to search for. |
| `titles` | List of job titles to search for; combined with companies via OR. |
| `daily_connection_limit` | Max connection requests sent per calendar day. |
| `daily_message_limit` | Max follow-up messages sent per calendar day. |
| `wait_days_before_message` | Days to wait after a connection is accepted before sending the follow-up. |
| `find_users` | How many search results to pull per `search`/`daily-sequence` run. |
| `message_template` | Follow-up message text; supports `{first_name}`, `{company}`, `{role}` and `{article}` ("a"/"an" to match the role). Company and role are read live from the first Experience entry; if no current role is found the person is skipped, not messaged. |

`config.json`, `state.db`, and `storage_state.json` all hold personal data and
are gitignored — never commit them.

## Testing

```bash
python -m pytest
```

Tests in [test/](test) cover URL building, prospect selection/cap logic, and
queue formatting without touching a real browser or account. Add new tests
alongside state-transition and non-browser logic first — browser-driving
tests should stay opt-in against a dedicated test account.

## Ban-avoidance constraints

This automates actions against LinkedIn's User Agreement, accepted as a known
personal risk. To keep the risk in check, any change touching LinkedIn must
keep:

- connection caps low (start at 3–5/day)
- randomized, jittered delays between actions — never fixed intervals
- actions spread across the day, not batched
- an immediate, hard stop on any CAPTCHA or checkpoint

See [CLAUDE.md](CLAUDE.md) for the complete list of constraints and the
reasoning behind each one.


## Job discovery and referrals

Finds relevant openings, picks who to ask for a referral, drafts the message and
tracks it through to interview. It **never sends anything on LinkedIn**: you
open the profile, paste and send, then log it. Design: [docs/job-workflow-design.md](docs/job-workflow-design.md).

### Setup

```powershell
Copy-Item jobs_config.example.json jobs_config.json
```

Edit `jobs_config.json` (gitignored):

- `sources.greenhouse`: `{"company": "Datadog", "board": "datadog"}`. The board is the slug in `boards.greenhouse.io/<board>`.
- `sources.lever`: `{"company": "Palantir", "site": "palantir"}`, from `jobs.lever.co/<site>`.
- `watchlist`: a few companies to network with before roles open.
- `resume_dir`: the folder of role-specific résumés. Draft claims come only from these.
- `filters`: role families, `employment_types`, `locations` (empty means anywhere), `workplace`, `max_age_days`, `title_include`, `title_exclude`. A `jobs_config.json` value replaces the default list.
- `high_fit_score`, `follow_up_days`, `urgency`, `company_aliases`, `sync_interval_minutes`.

Put `"*"` (or `["*"]`) in any `filters` field to leave that category unfiltered:

```json
"filters": {"locations": "*", "employment_types": "*", "max_age_days": "*"}
```

- `employment_types: "*"` also admits postings with no intern or new-grad wording. With no graduation statement either, these score below the default `high_fit_score` of 70, so they reach the review queue without a notification or priority.
- `title_exclude: "*"` excludes nothing, including the default `high school`.
- Non-engineering titles, senior titles, 2+ years of required experience, a required advanced degree, and a graduation window or internship year that rules you out are still rejected.
- `"*"` in any setting outside `filters` is an error. Sources must name each company's board.
- A previously rejected job is re-checked the next time a sync sees it.

Two defaults worth checking: `locations` is empty, so roles abroad come through,
and `max_age_days` is 45, which drops many roles that are older but still listed.

### Search LinkedIn Jobs directly

Run `python cli.py login` once to save a LinkedIn session, then run
`python cli.py sync-jobs --source linkedin`. This searches LinkedIn Jobs using
the employment types, title keywords, locations, workplace types and posting age
from `jobs_config.json`. It reads up to ten distinct listings per search and applies
the full local job filters before adding openings to the review queue. Use
`--dry-run` to preview matches without writing to the job database. Gmail is
unnecessary for this source.

Run `python cli.py view-jobs` for job IDs, then `python cli.py connect-for-job ID --limit 5`
to preview people at a matching employer: engineers in a similar role, alternating
with recruiters. Add `--send` to invite them within the daily cap. In Outreach Desk, enter `linkedin` in
the **Source name or kind** field on **Jobs → Sync job sources**.

### Full workflow: jobs, then people

`python cli.py job-sequence` runs the whole loop in one go:

1. Search LinkedIn Jobs using `jobs_config.json`.
2. For up to five employers with open jobs (`--companies N` to change), run the
   same people search `daily-sequence` runs, using that employer and the job's role
   type, and add the results to the connection queue.
3. Send connection requests, check accepted ones and send due follow-ups, exactly
   as `daily-sequence` does, within the caps in `config.json`.

**It sends invites and messages without asking.** Preview the people searches for
jobs already stored with `python cli.py job-sequence --dry-run`.

- Later runs search the employers searched least recently. Employers listed as
  stealth or confidential are skipped.
- The queue is oldest first, so people already waiting are invited before the new ones.
- Like `daily-sequence`, the search matches keywords. It does not verify that a
  result works there, and each search returns at most `find_users` people.
- People it finds stay in the automatic flow: later job syncs don't claim them or
  draft for them until their follow-up has been sent. Running `add-contact`,
  `confirm-contact` or `connect-for-job` on one of them moves them to the job
  workflow, where you send by hand.
- If the job search fails or LinkedIn shows a checkpoint, the run stops.

For employer-checked contacts tied to one job, use `connect-for-job` instead.

### Gmail job alerts

Gmail syncing is optional and disabled by default. If you want to import LinkedIn
job alerts from Gmail, the current release requires you to supply your own Google
OAuth client.

1. Enable the Gmail API in your Google Cloud project. For a personal Gmail
   account, configure the OAuth consent screen with an **External** audience in
   **Testing** and add the Gmail address that receives your alerts as a test user.
   Under **Data Access**, add `https://www.googleapis.com/auth/gmail.readonly`.
   [Google's OAuth consent guide](https://developers.google.com/workspace/guides/configure-oauth-consent)
2. Create a **Desktop app** OAuth client and save its downloaded JSON as
   `~/.linkedin-outreach/gmail_client.json`. To use a different path, set
   `sources.gmail.credentials_file` in `jobs_config.json`.
   [Google's Gmail API quickstart](https://developers.google.com/workspace/gmail/api/quickstart/python)
3. In Gmail, create the label `job-alerts` and a filter that applies it to LinkedIn
   job-alert mail. Set `sources.gmail.enabled` to `true` in `jobs_config.json`.
   If you use a different label, set `sources.gmail.label` to match.
4. Run `python cli.py gmail-login` and approve read-only access in your browser.
   The CLI saves your account's token locally at
   `~/.linkedin-outreach/gmail_token.json` by default.

If `gmail-login` reports that the credentials file is missing or unreadable,
check that the downloaded OAuth client JSON is at the configured path. The CLI
needs that file before it can open the browser. With an **External** app in
**Testing**, authorization expires after seven days. Run `gmail-login` again to
renew it. [Google's app audience documentation](https://support.google.com/cloud/answer/15549945)

The alert parser has only been tested on synthetic emails. Check it against your
own: `python cli.py sync-jobs` and compare `view-jobs` with the alert. Dry runs
skip Gmail. You can also test saved messages with `--eml-dir FOLDER`.

For a future public release, maintainers could provide an official Desktop OAuth
client so users could skip Google Cloud setup. Each user would still sign in and
authorize access to their own mailbox, with their token stored locally. Google
classifies `gmail.readonly` as a restricted scope, so a public production release
would generally require OAuth verification. Forks can continue to supply their
own clients. [Google's restricted scope verification guide](https://developers.google.com/identity/protocols/oauth2/production-readiness/restricted-scope-verification)

### Daily use

| Command | What it does |
|---|---|
| `python cli.py sync-jobs [--dry-run] [--source NAME]` | Fetch, filter, dedupe, draft, queue follow-ups, notify. |
| `python cli.py add-job URL [--title --company --description-file --deadline --force]` | Paste a posting. Greenhouse and Lever board URLs fill themselves in; others need `--title` and `--company`. |
| `python cli.py job-sequence [--companies N] [--dry-run]` | Search jobs, queue people at those employers, then connect, check replies and message. |
| `python cli.py view-jobs [--status STATUS]` | List jobs. |
| `python cli.py connect-for-job JOB_ID [--limit N] [--send]` | Search for unconnected engineers and recruiters at the job's company. Preview one candidate by default or pass `--send` to send and log invites. |
| `python cli.py review-jobs [--job ID] [--no-interactive]` | One pass through the queue: copy, open, edit, log the send, dismiss. |
| `python cli.py edit-draft DRAFT_ID [--text TEXT]` | Change a draft. |
| `python cli.py draft-job JOB_ID [--force-new]` | Redraft; `--force-new` overrides the existing-conversation block. |
| `python cli.py record-outcome EVENT [--job ID] [--thread ID]` | `connection_requested`, `accepted`, `message_sent`, `replied`, `referral_submitted`, `applied`, `interview`, `follow_up_sent`, `dismissed`. |
| `python cli.py add-contact NAME PROFILE_URL --company X [--job ID --connected --verified --ccny --mutual NAME --team T --kind recruiter]` | Add someone you picked. |
| `python cli.py confirm-contact PROSPECT_ID --company X` | Confirm an employer (otherwise it stays unverified). |
| `python cli.py set-company-policy X --referral-before-apply yes --evidence "..."` | Record a referral-first policy you verified. |
| `python cli.py job-watchlist` | Openings, known contacts and search links for watched companies. |

Use `python cli.py <command> --help` to see the options for any job command.

To find new referral contacts for job 42:

```powershell
python cli.py connect-for-job 42
python cli.py connect-for-job 42 --send
python cli.py check-replies
python cli.py review-jobs --job 42
```

The search uses your saved LinkedIn session and checks engineering headlines
for the job's company. Sending uses your existing daily connection cap and
sends invitations without a note. After `check-replies` confirms an acceptance,
the referral message appears in the review queue for you to send.

### How it interacts with the auto-send flow

Anyone linked to a job draft, or added by hand, is marked
`outreach_owner = 'jobs'` and skipped by the general queue's automated connect
and message steps. The job-specific command logs its invites under the job.
A queued person also moves to status `manual` when claimed for a draft.
Dismissing an untouched thread hands them back.

The first run of any command adds that column to `state.db` and saves a copy as
`state.db.pre-jobs.bak`.

### Scheduling

The two Windows scheduled tasks, `LinkedIn Company Rotation - Slot 1` and
`Slot 2`, now run `python cli.py job-sequence` from this folder instead of the
old `linkedin-scheduler\run_daily.py` rotation. Their daily triggers are
unchanged. Disable or remove them in Task Scheduler to stop the automation.
