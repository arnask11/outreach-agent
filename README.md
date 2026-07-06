# Outreach Agent — Arnas Kumar

A personal job outreach bot that finds ML professors and AI startup founders, writes cold emails on your behalf, and tracks everything — automatically.

---

## What It Does

1. **Finds targets** — searches the internet and CSRankings.org for ML/AI professors and startup founders
2. **Writes emails** — drafts a personalized cold email for each person using Claude AI
3. **Saves to Gmail** — puts each draft in your Gmail Drafts folder (nothing sends automatically)
4. **Tracks everything** — logs who got drafted, who you sent to, who replied, who needs a follow-up
5. **Learns over time** — analyzes what's working and improves future emails automatically

You stay in control. Nothing leaves your inbox without you reviewing it first.

---

## File Map

```
outreach-agent/
│
├── CLAUDE.md             # The AI's brain — all rules for writing emails
├── examples.md           # Example emails for reference (not loaded during runs)
├── memory.md             # AI memory — tracks past performance and tone corrections
│
├── scraper.py            # Finds professors and founders, fills targets.csv
├── runner.py             # Writes emails, creates Gmail drafts, manages pipeline
├── excel_sync.py         # Exports data to Excel / imports your edits back
│
├── targets.csv           # Queue — people found with emails, ready to draft
├── missing_emails.csv    # People found but no email yet — needs manual research
├── drafted.csv           # Everyone who got a Gmail draft — full history
├── blacklist.csv         # People to never contact — add names here
├── outreach_log.csv      # Master log of every person and their status
├── outreach_tracker.xlsx # Excel workbook — open this for the best view
│
└── .env                  # Your API keys (never commit this)
```

---

## Setup (one time only)

### 1. Install dependencies

```bash
pip3 install anthropic google-auth google-auth-oauthlib google-api-python-client python-dotenv requests openpyxl
```

### 2. Add your API key

Create a `.env` file in the project folder:

```
ANTHROPIC_API_KEY=your_key_here
```

### 3. Set up Gmail access

- Go to [Google Cloud Console](https://console.cloud.google.com)
- Create a project → Enable Gmail API
- Create OAuth 2.0 credentials → Download as `credentials.json`
- Place `credentials.json` in the project folder

The first time you run `runner.py` it will open a browser window asking you to log in to Gmail. After that it saves a `token.json` and never asks again.

---

## The Workflow — Step by Step

### Step 1 — Find targets

```bash
python3 scraper.py
```

**What it does:**
- Downloads the CSRankings.org faculty list and filters for ML/AI professors at Stanford, Berkeley, UCLA, UCSD, USC, Caltech, Michigan, MSU, Wisconsin, UIUC, and Ohio State
- Visits each professor's homepage to find their email
- Also runs web searches for early-stage AI startup founders (YC, Seed-Series A)
- Skips anyone already in your pipeline or blacklist
- Saves people with emails → `targets.csv`
- Saves people without emails → `missing_emails.csv`

**How long it takes:** 5–15 minutes depending on how many new people are found

**After this step:**
- Open `targets.csv` to see who was found
- Open `missing_emails.csv` to see who needs a manual email lookup

---

### Step 2 — Fill in missing emails (optional)

Open `missing_emails.csv` and fill in the `email` column for anyone you want to reach.

**Where to find emails:**
- Google their name → go to their faculty page
- Hunter.io — paste a company domain
- LinkedIn → Contact Info
- University directory

Once you add an email and save the file, `runner.py` will automatically move that person into `targets.csv` on the next run.

---

### Step 3 — Draft emails

```bash
python3 runner.py
```

Or limit how many drafts to create at once:

```bash
python3 runner.py --limit 5
```

**What it does:**
1. Picks up any edits you made in Excel (`outreach_tracker.xlsx`) and syncs them back
2. Checks Gmail for sent/replied status and auto-updates `drafted.csv`
3. Promotes anyone from `missing_emails.csv` who now has an email
4. Skips anyone already in `drafted.csv` — never double-drafts
5. Skips duplicate email addresses
6. For each person in `targets.csv`: writes a personalized cold email using Claude (Haiku model — fast and cheap)
7. Saves each email as a Gmail Draft
8. Moves drafted people from `targets.csv` → `drafted.csv`
9. Updates `outreach_log.csv` and `outreach_tracker.xlsx`

**After this step:**
- Open Gmail → Drafts
- Review each email
- Edit anything that feels off
- Hit Send when ready

---

### Step 4 — Review and send

Open Gmail Drafts. Read each email carefully. Every email was written specifically for that person based on their actual work.

Things to check before sending:
- Does the hook reference something real about their work?
- Does it sound like a human wrote it?
- Is the ask at the end low-pressure?

Send the ones you're happy with. Delete or edit the ones that miss.

---

### Step 5 — Track status

```bash
python3 excel_sync.py
```

Opens `outreach_tracker.xlsx` with 5 sheets:

| Sheet | What it shows |
|---|---|
| 📊 Tracker | Everyone in one view, color-coded by status |
| ✉️ Drafted | Full history — drafted, sent, replied, followed up |
| 📋 Queue | People ready to be drafted next run |
| 📭 Missing Emails | People still needing an email address |
| 🗂 Legend | What every color and column means |

**Color guide:**
- 🟢 Green — replied
- 🟡 Yellow — sent, waiting for reply
- 🔴 Red — sent 7+ days ago, no reply, overdue follow-up
- 🔵 Light blue — draft created, not sent yet
- ⚫ Grey — queued, not drafted yet
- 🟠 Peach — missing email

**Sent and replied status updates automatically** — just run `runner.py` and it checks Gmail.

---

### Step 6 — Send follow-ups

After 5+ days with no reply, run:

```bash
python3 runner.py --followup
```

**What it does:**
- Checks `drafted.csv` for anyone where `sent=yes`, `replied=no`, `followed_up=no`, and at least 5 days have passed since the draft
- Writes a short follow-up (under 60 words) for each person
- Saves it as a Gmail Draft
- Marks `followed_up=yes` in `drafted.csv`

Follow-ups are automatically shorter and lower pressure than the first email.

---

### Step 7 — Run again for new targets

```bash
python3 scraper.py   # find more people
python3 runner.py    # draft for new people only (skips anyone already drafted)
```

The pipeline is designed to be run repeatedly. Every run only touches new people.

---

## Commands Reference

| Command | What it does |
|---|---|
| `python3 scraper.py` | Find new professors and founders |
| `python3 runner.py` | Draft emails for everyone in targets.csv |
| `python3 runner.py --limit 5` | Draft only 5 emails this run |
| `python3 runner.py --followup` | Create follow-up drafts for non-replies |
| `python3 runner.py --sync` | Sync Gmail status only, no new drafts |
| `python3 runner.py --queue-unsent` | Move unsent drafts back to targets.csv |
| `python3 excel_sync.py` | Export fresh Excel workbook |
| `python3 excel_sync.py --import` | Import Excel edits → drafted.csv |

---

## How the AI Improves Over Time

`memory.md` is the agent's persistent memory. It has four sections:

- **Email performance log** — every email drafted, with subject and outcome
- **What's working** — patterns that got replies
- **What to avoid** — patterns that didn't work
- **Tone corrections** — anything you corrected mid-session

Every time `runner.py` syncs a reply from Gmail, it runs an analysis with Claude and automatically writes new insights into `memory.md`. On the next drafting run, those insights are injected into the system prompt — so the AI actually learns from your results over time.

You can also add notes manually. For example:
```
## Tone corrections
- Don't start with the Meta credential — lead with the specific project instead
```

---

## Blacklist

To permanently exclude someone from ever being found or drafted:

Open `blacklist.csv` and add a row:
```
name,reason
John Smith,not relevant
Jane Doe,met in person already
```

The scraper checks this before adding anyone to the pipeline.

---

## Notes

- **Nothing sends automatically.** Every email goes to Gmail Drafts first. You always review before sending.
- **Never re-drafts.** Once someone is in `drafted.csv`, they are never drafted again regardless of how many times you run the script.
- **Emails are ~$0.002 each** using Claude Haiku with prompt caching. A batch of 20 costs roughly $0.05 total.
- **Scraper uses Sonnet** (slightly more expensive) because it needs to navigate multiple web pages to find emails.
