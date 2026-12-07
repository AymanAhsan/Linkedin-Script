# LinkedIn Outreach Tool — Project Spec (original design)

> Historical design spec. Where it differs from the shipped code, the code and
> [README.md](README.md) win. In particular, the browser now authenticates with a saved
> `storage_state.json` session, not a copied Chrome profile (see [CLAUDE.md](CLAUDE.md)).

## Goal
A single-user tool to automate LinkedIn connection requests + follow-up messages to
SWE/eng employees at specific target companies, for the purpose of getting referrals.
Not a product, not multi-tenant — built for one account at a time, low volume.

---

## Key Decisions

### 1. Scope: single-user tool, not a SaaS product
Skipping everything a multi-tenant tool like Expandi/Waalaxy needs (per-user dedicated
IPs, billing, reverse-engineered API fallback, ban-avoidance infra for thousands of
accounts). At low volume (targeting specific companies, ~5-15 connects/day) this is a
weekend-scale project, not a startup.

### 2. Automation approach: Playwright with a saved session
Standard `chromium.launch()` gets fingerprinted and blocked fast (fresh context, no
cookie/history, `navigator.webdriver` flags, etc.). The shipped tool drives a real
Chrome install (`channel="chrome"`) with a pinned fingerprint and a saved
`storage_state.json` session. The first draft of this spec copied the real Chrome
profile; that was dropped because Chrome's cookie encryption is bound to the local
OS account and cannot travel off the machine.

**This reduces detection risk. It does not eliminate it.** LinkedIn's detection is
also behavioral, not just fingerprint-based — this matters regardless of which browser
identity is used:
- Action velocity (fixed-interval clicking is a signature)
- Volume/pattern over time (account-level anomaly detection across days/weeks)
- DOM interaction patterns (real humans scroll/hover irregularly)
- Checkpoint/CAPTCHA challenges triggered by risk score, independent of fingerprint

### 3. Claude in Chrome vs. standalone Playwright
Claude in Chrome only runs live during an active chat turn — no scheduling, no cron,
no unattended background runs. It's useful as a **dev tool** for prototyping LinkedIn
DOM selectors and flows interactively, but it can't be the persistent automation
itself.

**Decision:** Use Claude in Chrome to work out selectors/flows during development.
Build the actual persistent tool as a standalone Playwright CLI script that runs
without a live Claude session.

### 4. State: SQLite, not a flat file
Need to query things like "connected 2+ days ago, not yet messaged" — trivial in SQL,
annoying in JSON once the queue passes ~20 prospects.

### 5. Targeting: company-based, not broad "ideal customer" search
Search LinkedIn (Sales Navigator if available, else standard search) filtered by
target company + title (e.g. "Software Engineer", "SWE Intern") rather than a generic
ICP search. Optionally filter toward shared-school or alumni overlap for warmer intros.

### 6. Sequence: single follow-up, not a multi-step drip
For referral asks, the pattern that works is: connect → wait for acceptance → one
personalized message a couple days later asking about their team/experience — not a
cold "can you refer me" ask, and not a multi-touch drip campaign (that's for sales
outreach, not referral asks).

### 7. Compliance line
This automates actions against LinkedIn's User Agreement. Each operator accepts that
risk for their own account. Explicitly **not** building anything to defeat
CAPTCHAs/checkpoints — if one appears, the tool stops and the operator solves it
manually.

---

## Architecture

```
linkedin-outreach/
├── config.example.json  # copy to config.json: search params, caps, message template
├── state.db             # SQLite: prospect queue + status (created on first run)
├── cli.py               # entry point
└── browser_actions.py   # Playwright wrappers (search, connect, message, check status)
```

### config.json (example)
```json
{
  "target_companies": ["Example Corp", "Sample Labs"],
  "titles": ["Software Engineer", "Software Engineering Intern"],
  "daily_connection_limit": 5,
  "wait_days_before_message": 2,
  "message_template": "Hi {first_name}, I came across your profile and your work at {company} caught my eye. I'd value hearing a bit about your team and experience there."
}
```

### state.db schema (prospects table)
- `id`, `name`, `profile_url`, `company`, `title`
- `status`: `queued` → `connection_sent` → `connected` → `messaged` → `replied`
- `connected_at`, `messaged_at` timestamps

### CLI commands (original proposal)
The shipped CLI has grown beyond this list (for example `daily-sequence`, `job-sequence`
and the job commands). Run `python cli.py --help` or see the README for the current set.
```bash
python cli.py search          # run LinkedIn search from config, add new people to queue
python cli.py connect         # send today's batch of connection requests (respects cap)
python cli.py check-replies   # poll for accepted connections, queue follow-ups
python cli.py send-messages   # send due follow-up messages
python cli.py status          # show queue breakdown
```

---

## Ban-Avoidance Practices (non-negotiable, not optional polish)
- Conservative daily cap: 5-10 connection requests/day, well under LinkedIn's own soft limits
- Randomized delays between actions (seconds, jittered) — never fixed intervals
- Spread actions across the day, not batched
- Don't run on a fixed identical schedule every day (vary the run time)
- Mix with normal manual LinkedIn usage on the same account/session
- Stop immediately on any CAPTCHA/checkpoint and resolve manually — never automate past one

---

## Build Order / Next Steps (original plan, now complete)
1. Use Claude in Chrome to prototype and confirm selectors for: search results page,
   "Connect" button flow, connection-status check, messaging a 1st-degree connection
2. Port confirmed selectors into `browser_actions.py` using Playwright with a saved session
3. Build SQLite schema + `cli.py search` and `cli.py status` first (read-only, safest to test)
4. Add `cli.py connect` with a low cap (start at 3-5/day) and delay jitter
5. Add `cli.py check-replies` (poll connections list, diff against state)
6. Add `cli.py send-messages` with template personalization
7. Run manually for a week before considering scheduled runs; watch for any checkpoint prompts
