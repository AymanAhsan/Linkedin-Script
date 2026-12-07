# Outreach Desk

Outreach Desk is a Windows Electron interface for the existing LinkedIn outreach
and job referral CLI. It reads the selected checkout's SQLite database and runs
the original CLI with the checkout as its working directory. No command runs on
launch.

## Open the Windows build

Build the app with `npm run package` (see below). It writes an unpacked Windows x64
app folder under `desktop/dist`; there is no installer or ZIP. Start `Outreach Desk.exe`
from inside that folder and keep the packaged files together. In **Settings**, choose the
checkout that contains `cli.py` and `jobs/commands.py`. The app uses `python` on
PATH by default. To use a virtual environment, choose its `python.exe` in
**Settings**.

Set up Python, Playwright, Chrome, and the local configuration as described in
the [CLI README](../README.md). The Electron distribution includes the interface
and the SQLite reader. Python, Chrome, the CLI checkout and its configuration
are separate. The app reuses the checkout's `state.db` and saved sessions. It
stores only the selected paths in its own settings file.

## Workflows

- **Overview** shows connections recorded in the last 30 days, pending
  invitations, recorded message sends and recorded replies.
- **People** filters the prospect queue and runs existing LinkedIn commands.
  **Check accepted invitations** reads LinkedIn's connections list. To record a
  message reply, open the corresponding contact in **Jobs**.
- **Jobs** filters openings, shows review cards, copies and edits drafts, and
  records manually sent outreach and subsequent outcomes. Use **Watchlist** for
  qualifying openings and known contacts at configured companies.
- **Find referral contacts**, on a job's review card, searches LinkedIn for
  unconnected engineers at that company. **Preview contacts** lists candidates in
  Activity and sends nothing. **Send invitations** runs a new search, sends
  requests without a note up to your limit and the daily connection cap, and logs
  them to the job. Use **Check accepted invitations** on the same card to prepare
  the referral request after someone accepts. The action is unavailable for
  rejected and dismissed jobs.
- **Activity** streams command output. For LinkedIn sign-in, finish in Chrome
  and confirm in Activity. After Search LinkedIn queues its results, choose
  **Queue only** or **Send queued invitations**. Once finished inspecting the
  Chrome search, use **Close search** in Activity.
- **Settings** selects the checkout and interpreter and starts LinkedIn or
  Gmail sign-in. Gmail uses the credentials configured in the CLI checkout.

## Develop and build

From the checkout root:

```powershell
cd desktop
npm ci
npm start
npm test
npm run package
```

The packaging command produces the unpacked Windows x64 app directory in
`desktop/dist`. Archive the entire directory to distribute it. Use a synthetic
workspace for GUI testing. `OUTREACH_DESK_WORKSPACE` can set the default checkout
and `OUTREACH_DESK_USER_DATA` can isolate settings for smoke tests.
