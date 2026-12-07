# LinkedIn Outreach CLI

A single-user command-line tool that runs LinkedIn outreach and job-referral
workflows on **your own** LinkedIn account. It sends a small number of connection
requests to people at companies you choose (engineers, and optionally recruiters),
follows up once after a connection is accepted, and helps you find and draft
outreach for job openings.

It is not a SaaS product: no multi-tenancy, no billing, no hosted service. Everything
runs locally against your own config files, SQLite database and saved session. See
[CLAUDE.md](CLAUDE.md) for the design constraints.

> **Read this first.** This tool automates actions in LinkedIn's browser UI, which
> LinkedIn's User Agreement restricts. Running it can lead to restrictions or account
> loss. By using it you accept that risk for your own account. The tool keeps volume
> low, adds randomized delays, and stops on any CAPTCHA or checkpoint, but none of
> that eliminates the risk. It never tries to solve or bypass a challenge.

## Prerequisites

- **Python 3.13 or newer** (`python --version`).
- **Google Chrome installed** on the machine. The tool drives your real Chrome
  (`channel="chrome"`), not Playwright's bundled Chromium.
- **A LinkedIn account** you can sign into by hand, including any 2FA prompt.
- **Platform support:** the command-line tool runs on Windows, macOS and Linux.
  The optional desktop app in [desktop/](desktop) is built for Windows only.

## Setup

1. **Install Python packages and the Chrome driver channel**

   ```powershell
   python -m pip install -r requirements.txt
   python -m playwright install chrome
   ```

   ```bash
   python3 -m pip install -r requirements.txt
   python3 -m playwright install chrome
   ```

   `requirements.txt` lists `playwright`, `python-dotenv` and `pytest`.

2. **Create your config files** from the examples. Both real files are gitignored.

   PowerShell:

   ```powershell
   Copy-Item config.example.json config.json
   Copy-Item jobs_config.example.json jobs_config.json
   ```

   macOS / Linux:

   ```bash
   cp config.example.json config.json
   cp jobs_config.example.json jobs_config.json
   ```

   Edit both files with your own targets and details. `jobs_config.json` is only
   needed for the job workflow, but the job commands read it with defaults if it is
   missing.

3. **(Optional) Create a `.env` file** from [.env.example](.env.example) to change
   where the config, database and session files live. Leave it out to use the
   defaults.

4. **Sign in once, by hand**

   ```bash
   python cli.py login
   ```

   This opens a headed Chrome window. Sign in and complete any 2FA yourself. The
   login form is never scripted, because LinkedIn fingerprints automated sign-ins far
   more aggressively than ordinary browsing. On success the session is saved to
   `storage_state.json` (or the path in `STORAGE_STATE`). Every other command reuses
   that file. **That file is your logged-in session.** Anyone who has it can act as
   you, so keep it private and out of version control.

5. **Run the daily sequence** when you are ready:

   ```bash
   python cli.py daily-sequence
   ```

   This runs search, connect, check-replies and send-messages in order, each within
   the caps in `config.json`. Run the steps manually for a while before scheduling
   anything.

## Configuration: `config.json`

Keys and their defaults come from [config.py](config.py). Unknown keys are not
rejected, and keys starting with an underscore are ignored, so you can leave notes
in them.

| Key | Default | Meaning and bounds |
|---|---|---|
| `target_companies` | none (required to search) | Company names to search for. Non-empty strings. |
| `titles` | none (required to search) | Job titles to search for. Combined with companies using OR. |
| `daily_connection_limit` | `10` | Connection requests per day. Whole number, 0 or more. **Clamped to a maximum of 10** whatever you set. |
| `daily_message_limit` | `5` | Follow-up messages per day. Whole number, 0 or more. |
| `wait_days_before_message` | `2` | Days to wait after acceptance before the follow-up. Number, 0 or more. |
| `find_users` | unset | People to pull per search run. When unset, only the current results page is read. Whole number, 1 or more, or `null`. |
| `connection_search_keywords` | `"Engineer"` | Keywords for sweeping your existing 1st-degree connections. Non-empty string. |
| `message_template` | none (required for messaging) | Follow-up text. Allowed placeholders: `{first_name}`, `{company}`, `{role}` and `{article}` ("a"/"an" to match the role). Company and role are read live from the person's first Experience entry; if no current role is found the person is skipped, not messaged. Write a literal brace as `{{` or `}}`. |
| `connected` | `false` | `true` limits the search to your existing network (`connectionOf=me`). |
| `state_db_path` | `null` | Location of `state.db`. `null` keeps it in the repo root. Relative paths resolve against the repo root. The `STATE_DB` environment variable overrides this. |
| `pacing` | see below | Gaps in seconds as `[low, high]`. Values can only be made longer, never shorter, than the floors. |
| `browser.timezone_id` | `"America/New_York"` | IANA timezone for the browser. Set it to your own timezone, for example `"Europe/London"`. |
| `browser.viewport` | `{"width": 1920, "height": 1080}` | Width 800 to 7680, height 600 to 4320. |
| `browser.channel` | `"chrome"` | Browser channel. Keep `chrome`. |

**Pacing floors** (the minimum each gap can be):

| Key | Floor `[low, high]` seconds | Between |
|---|---|---|
| `action_gap_seconds` | `[20, 60]` | Connection requests and messages |
| `page_gap_seconds` | `[2, 5]` | Search-result pages |
| `search_gap_seconds` | `[3, 8]` | Per-job people searches |
| `company_gap_seconds` | `[5, 15]` | Employers in the job sequence |

**Locale is fixed to `en-US`** and cannot be configured. Every LinkedIn selector
matches English UI text. The browser fingerprint (viewport, locale, timezone) is
pinned for each run and never randomized.

**Connection caps:** the 10-per-day clamp is a safety limit. Start low (3 to 5 a day)
and raise it only if your account stays healthy.

## Configuration: `jobs_config.json`

Defaults come from [jobs/settings.py](jobs/settings.py). Your file is deep-merged over
them. A missing file means all defaults. A malformed file is an error, so typos are
not silently ignored. Pass `--config PATH` on job commands to use another file.

**Identity and drafting** (empty by default, so drafts stay generic until you fill
these in):

| Key | Default | Meaning |
|---|---|---|
| `graduation` | `null` | Your expected graduation month as `"YYYY-MM"`. `null` skips the graduation rules. |
| `college_names` | `[]` | Schools you attended, used for shared-school matching. The legacy spelling `College_names` is still read. |
| `school_short` | `""` | Short school name for messages. Falls back to the first `college_names` entry. |
| `sender_name` | `""` | Your name, used in sign-offs and introductions. |
| `resume_dir` | `""` | Folder containing your résumé `.docx` files. Draft claims come only from these. |
| `resumes` | `{}` | Map of role family to résumé filename, for example `{"backend": "backend.docx", "general": "general.docx"}`. `general` is the fallback. |
| `projects` | `{}` | Map of role family to a project name from that résumé. A project sentence is included only when the résumé has that project. |
| `templates` | `{}` | Optional wording overrides; see [Draft templates](#draft-templates). |
| `notify.backend` | `"auto"` | `auto`, `windows`, `macos`, `linux` or `none`. `auto` picks the platform's notifier. |
| `notify.enabled` | `true` | `false` turns desktop notifications off. |

**Filtering and sources:**

| Key | Default | Meaning |
|---|---|---|
| `filters.role_families` | backend, platform, developer_tools, product, applied_ai, ml, security, general | Role families to keep. |
| `filters.employment_types` | `["internship", "new_grad"]` | Employment types to keep. |
| `filters.locations` | `[]` | Locations to keep. Empty means anywhere. |
| `filters.workplace` | `[]` | Subset of `remote`, `hybrid`, `onsite`. Empty means any. |
| `filters.max_age_days` | `45` | Drop postings older than this. |
| `filters.title_include` / `title_exclude` | `[]` / `[]` | Extra title keywords to require or exclude. |
| `high_fit_score` | `70` | Score from which a job counts as high fit and can notify. |
| `urgency.near_deadline_days` | `7` | A deadline within this many days flags the job as urgent. |
| `urgency.fresh_posting_days` | `3` | A posting first seen within this many days counts as fresh. |
| `urgency.fast_moving_companies` | `[]` | Companies flagged as fast-moving for priority ranking. |
| `company_aliases` | `{}` | Map alternate company names to a canonical one. |
| `sources.greenhouse` | `[]` | Entries like `{"company": "Example Corp", "board": "example"}`. The board is the slug in `boards.greenhouse.io/<board>`. |
| `sources.lever` | `[]` | Entries like `{"company": "Example Corp", "site": "example"}`, from `jobs.lever.co/<site>`. |
| `sources.gmail` | disabled | Optional Gmail job-alert import. See [Gmail job alerts](#gmail-job-alerts). |
| `watchlist` | `[]` | Companies to network with before roles open. |

**Timing and limits:**

| Key | Default | Meaning |
|---|---|---|
| `connection_note_limit` | `300` | Maximum characters for a connection note in drafts. |
| `follow_up_days` | `7` | Days until a follow-up on a job thread is due, counted from the first message. |
| `max_notifications_per_run` | `5` | Most notifications sent per run, best score first. |
| `sync_interval_minutes` | `60` | Reserved. The code does not read it yet. |
| `priority_window_days` | `3` | Accepted high-fit jobs first seen within this many days are prioritized. |
| `pause_rotation_for_new_openings` | `true` | Skip a company-rotation slot while untouched high-fit openings exist. |

Use `"*"` (or a list containing it) in a `filters` field to switch that filter off,
for example `"filters": {"locations": "*", "employment_types": "*", "max_age_days": "*"}`.
`"*"` is refused anywhere outside `filters`.

Two defaults to check: `locations` is empty, so roles abroad come through, and
`max_age_days` is 45, which drops many roles that are older but still listed.

### Draft templates

`templates` can override any of these keys. An unknown key is an error. Each value is
a Python `str.format` string.

| Key | Used for |
|---|---|
| `connection_note` | Connection note with the role and optional warmth line |
| `connection_note_short` | Shorter connection note |
| `referral_request` | Referral ask to an engineer at the company |
| `recruiter_message` | Message to a recruiter |
| `follow_up` | Follow-up after no reply |
| `shared_school` | Shared-school sentence (used inside other drafts) |
| `shared_mutual` | Mutual-connection sentence (used inside other drafts) |

Placeholders the drafts fill in: `{first}`, `{sender}`, `{school}`, `{grad}`,
`{company}`, `{job_title}`, `{team}`, `{project}`, `{warmth}`, `{warmth_lead}`, `{who}`,
`{who_interested}`, `{intro}`, `{team_sentence}`, `{mutual}`. Any other placeholder
is rejected. Empty optional values disappear, so a missing school or project leaves
no gap.

## Job discovery and referrals

Finds relevant openings, picks who to ask for a referral, drafts the message and
tracks it through to interview. **It never sends anything on LinkedIn.** You open the
profile, paste and send, then log it. Design:
[docs/job-workflow-design.md](docs/job-workflow-design.md).

### Search LinkedIn Jobs directly

With a saved session from `python cli.py login`, run:

```bash
python cli.py sync-jobs --source linkedin
```

This searches LinkedIn Jobs using the employment types, title keywords, locations,
workplace types and posting age from `jobs_config.json`. It reads up to ten distinct
listings per search, applies the local job filters, and adds openings to the review
queue. Use `--dry-run` to preview matches without writing to the job database. Gmail
is not needed for this source.

Run `python cli.py view-jobs` for job IDs, then
`python cli.py connect-for-job ID --limit 5` to preview people at a matching employer:
engineers in a similar role, alternating with recruiters. Add `--send` to invite them
within the daily cap.

### Full workflow: jobs, then people

`python cli.py job-sequence` runs the whole loop in one go:

1. Search LinkedIn Jobs using `jobs_config.json`.
2. For up to five employers with open jobs (`--companies N` to change), run the same
   people search `daily-sequence` runs, using that employer and the job's role type,
   and add the results to the connection queue.
3. Send connection requests, check accepted ones and send due follow-ups, exactly as
   `daily-sequence` does, within the caps in `config.json`.

**It sends invites and messages without asking.** Preview the people searches for
jobs already stored with `python cli.py job-sequence --dry-run`.

- Later runs search the employers searched least recently. Employers listed as
  stealth or confidential are skipped.
- The queue is oldest first, so people already waiting are invited before new ones.
- Like `daily-sequence`, the search matches keywords. It does not verify that a result
  works there, and each search returns at most `find_users` people.
- People it finds stay in the automatic flow. Job syncs don't claim them or draft for
  them until their follow-up has been sent. Running `add-contact`, `confirm-contact` or
  `connect-for-job` on one of them moves them to the job workflow, where you send by
  hand.
- If the job search fails or LinkedIn shows a checkpoint, the run stops.

For employer-checked contacts tied to one job, use `connect-for-job` instead.

### Gmail job alerts

Gmail syncing is optional and disabled by default. To import LinkedIn job alerts from
Gmail, you supply your own Google OAuth client. Nothing here is shared with other
users.

1. In Google Cloud, enable the Gmail API. For a personal Gmail account, configure the
   OAuth consent screen with an **External** audience in **Testing**, add the Gmail
   address that receives your alerts as a test user, and add the scope
   `https://www.googleapis.com/auth/gmail.readonly`.
   [Google's OAuth consent guide](https://developers.google.com/workspace/guides/configure-oauth-consent)
2. Create a **Desktop app** OAuth client and save its JSON as
   `~/.linkedin-outreach/gmail_client.json`. To use another path, set
   `sources.gmail.credentials_file` in `jobs_config.json`.
   [Google's Gmail API quickstart](https://developers.google.com/workspace/gmail/api/quickstart/python)
3. In Gmail, create a label (default `job-alerts`) and a filter that applies it to
   LinkedIn job-alert mail. Set `sources.gmail.enabled` to `true`. If you use another
   label, set `sources.gmail.label` to match.
4. Run `python cli.py gmail-login` and approve read-only access in your browser. The
   token is saved locally at `~/.linkedin-outreach/gmail_token.json` by default.

If `gmail-login` reports that the credentials file is missing or unreadable, check
that the OAuth client JSON is at the configured path. With an **External** app in
**Testing**, authorization expires after seven days. Run `gmail-login` again to renew
it. [Google's app audience documentation](https://support.google.com/cloud/answer/15549945)

The alert parser has only been tested on synthetic emails. Check it against your own
alerts: run `python cli.py sync-jobs` and compare `view-jobs` with the alert. Dry runs
skip Gmail. You can also test saved messages with `--eml-dir FOLDER`.

### Daily use

| Command | What it does |
|---|---|
| `python cli.py sync-jobs [--dry-run] [--source NAME]` | Fetch, filter, dedupe, draft, queue follow-ups, notify. |
| `python cli.py add-job URL [--title --company --description-file --deadline --force]` | Paste a posting. Greenhouse and Lever board URLs fill themselves in; others need `--title` and `--company`. |
| `python cli.py job-sequence [--companies N] [--dry-run]` | Search jobs, queue people at those employers, then connect, check replies and message. |
| `python cli.py view-jobs [--status STATUS]` | List jobs. |
| `python cli.py connect-for-job JOB_ID [--limit N] [--send]` | Search for unconnected engineers and recruiters at the job's company. Preview by default; `--send` sends and logs invites. |
| `python cli.py review-jobs [--job ID] [--no-interactive]` | One pass through the queue: copy, open, edit, log the send, dismiss. |
| `python cli.py edit-draft DRAFT_ID [--text TEXT]` | Change a draft. |
| `python cli.py draft-job JOB_ID [--force-new]` | Redraft; `--force-new` overrides the existing-conversation block. |
| `python cli.py record-outcome EVENT [--job ID] [--thread ID]` | `connection_requested`, `accepted`, `message_sent`, `replied`, `referral_submitted`, `applied`, `interview`, `follow_up_sent`, `dismissed`. |
| `python cli.py add-contact NAME PROFILE_URL --company X [--job ID --connected --verified --ccny --mutual NAME --team T --kind recruiter]` | Add someone you picked. `--ccny` marks a shared-school connection. |
| `python cli.py confirm-contact PROSPECT_ID --company X` | Confirm an employer (otherwise it stays unverified). |
| `python cli.py set-company-policy X --referral-before-apply yes --evidence "..."` | Record a referral-first policy you verified. |
| `python cli.py job-watchlist` | Openings, known contacts and search links for watched companies. |

Use `python cli.py <command> --help` for the options of any command.

To find new referral contacts for job 42:

```bash
python cli.py connect-for-job 42
python cli.py connect-for-job 42 --send
python cli.py check-replies
python cli.py review-jobs --job 42
```

The search uses your saved LinkedIn session and checks engineering headlines for the
job's company. Sending uses your daily connection cap and sends invitations without a
note. After `check-replies` confirms an acceptance, the referral message appears in
the review queue for you to send.

### How it interacts with the auto-send flow

Anyone linked to a job draft, or added by hand, is marked `outreach_owner = 'jobs'`
and skipped by the general queue's automated connect and message steps. The
job-specific command logs its invites under the job. A queued person also moves to
status `manual` when claimed for a draft. Dismissing an untouched thread hands them
back.

The first run of any command adds that column to `state.db` and saves a copy as
`state.db.pre-jobs.bak`.

### Scheduling

The repository does not include a scheduler. If you want the job sync to run on a
timer, set up your own scheduled task (Windows Task Scheduler, cron or launchd) that
runs `python cli.py sync-jobs` from the repo folder. Company rotation is paused for
a slot while untouched high-fit openings exist (`pause_rotation_for_new_openings`).

### Notifications and clipboard

- **Notifications** for high-fit jobs use the platform's notifier, chosen by
  `notify.backend`: a Windows toast (PowerShell), `osascript` on macOS, or
  `notify-send` on Linux. With `auto`, no notifier is used if none is available. Set
  `notify.backend` to `none` to turn them off.
- **Copying drafts** in `review-jobs` uses `clip.exe` on Windows, `pbcopy` on macOS,
  or `wl-copy` / `xclip` on Linux. If none exists, the text is printed for you to copy.
- **Editing drafts** opens `$VISUAL`, or else `$EDITOR`, or on Windows `notepad.exe`.

## CLI surface

| Command | What it does |
|---|---|
| `python cli.py login` | One-time manual sign-in; saves the session to `storage_state.json`. |
| `python cli.py search` | Opens the configured LinkedIn search interactively and queues new prospects. |
| `python cli.py daily-sequence` | Collect prospects, send connection requests, check accepted invites, send due follow-ups. |
| `python cli.py continue` | Sends connection requests to queued prospects (respects the daily cap). |
| `python cli.py check-replies` | Scans your Connections page and promotes accepted invites to `connected`. |
| `python cli.py send-messages` | Sends the one follow-up message to connections past `wait_days_before_message`. |
| `python cli.py view_queue [--status STATUS ...]` | Prints the local prospect queue as a table; repeat `--status` to filter. |
| `python cli.py job-sequence`, `sync-jobs`, job commands | See [Job discovery and referrals](#job-discovery-and-referrals). |

## How it works

- **Browser automation:** [browser_actions.py](browser_actions.py) wraps Playwright,
  driving a real Chrome install (`channel="chrome"`) with a pinned fingerprint. Auth
  rides on `storage_state.json`, not a copied Chrome profile. Profile copying does not
  work because Chrome's cookie encryption is tied to the local OS account.
- **State:** [db.py](db.py) is a small SQLite layer (`state.db`, gitignored) that
  tracks each prospect through a status pipeline:

  ```
  queued → connection_sent → connected → messaged → replied
  ```

  If LinkedIn asks for a member's email before it will send the invite, that person
  moves out of the queue into the `blacklist` table. They no longer appear in search
  results and cannot be queued or added again.

  Daily caps are enforced by counting rows already timestamped since midnight, not by
  an in-memory counter, so the cap survives restarts.
- **Search targeting:** [config.py](config.py) builds a LinkedIn people-search URL by
  ORing every `title × company` combination from `config.json`.
- **Safety stop:** any CAPTCHA or security checkpoint raises
  `browser_actions.CheckpointError` and halts immediately. The tool never attempts to
  solve or bypass one. Resolve it by hand in a normal browser, then re-run
  `python cli.py login`.

## Environment variables

Set these in the shell or in a `.env` file in the repo root (see [.env.example](.env.example)).
A relative `STATE_DB` resolves against the repo root.

| Variable | Default | Meaning |
|---|---|---|
| `STORAGE_STATE` | `storage_state.json` in the repo root | Saved LinkedIn session. Treat it like a password. |
| `CONFIG_PATH` | `config.json` in the repo root | Use a config file stored elsewhere. |
| `STATE_DB` | `state.db` in the repo root (or `state_db_path`) | Location of the SQLite database. |

## Testing

```bash
python -m pytest -q
```

Tests in [test/](test) cover URL building, prospect selection and cap logic, job
workflow, and queue formatting. They run without a real browser or account. Add new
tests alongside state-transition and non-browser logic first. Browser-driving tests
should stay opt-in and use a dedicated test account or mocked pages.

## Ban-avoidance constraints

Any change touching LinkedIn must keep:

- connection caps low (start at 3–5/day; hard maximum 10)
- randomized, jittered delays between actions, never fixed intervals
- actions spread across the day, not batched
- an immediate, hard stop on any CAPTCHA or checkpoint

See [CLAUDE.md](CLAUDE.md) for the complete list and the reasoning behind each one.
