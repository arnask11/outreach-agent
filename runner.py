"""
runner.py — drafts cold outreach emails and manages the full pipeline.

Usage:
  python3 runner.py                  # draft everyone in targets.csv
  python3 runner.py --limit 5        # draft only 5 people
  python3 runner.py --name "Ion Stoica"  # draft one specific person
  python3 runner.py --followup       # create follow-up drafts for non-replies
  python3 runner.py --queue-unsent   # move unsent drafted rows back to targets.csv
  python3 runner.py --sync           # sync sent/replied status from Gmail + auto-learn

File flow:
  targets.csv        → drafted here → moved to drafted.csv
  missing_emails.csv → email filled in → promoted to targets.csv → drafted
  drafted.csv        → source of truth for who already got a draft
  outreach_log.csv   → master log: every person, every status, updated each run
"""

import argparse
import os
import re
import csv
import json
from datetime import datetime, date, timedelta
from pathlib import Path
from dotenv import load_dotenv
import anthropic

# Gmail imports
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build
import base64
from email.mime.text import MIMEText

# ── Setup ──────────────────────────────────────────────────────────────────
load_dotenv()
ANTHROPIC_API_KEY = os.getenv("ANTHROPIC_API_KEY")
SCOPES = [
    "https://www.googleapis.com/auth/gmail.compose",
    "https://www.googleapis.com/auth/gmail.readonly",
]

TARGETS_CSV      = "targets.csv"
DRAFTED_CSV      = "drafted.csv"
MISSING_CSV      = "missing_emails.csv"
OUTREACH_LOG     = "outreach_log.csv"
MEMORY_MD        = "memory.md"
CLAUDE_MD        = "Claude.md"

TARGETS_FIELDS  = ["name", "role", "institution", "research_area", "email", "notes"]
DRAFTED_FIELDS  = ["name", "role", "institution", "research_area", "email", "notes",
                   "drafted_date", "subject", "draft_id", "sent", "replied", "followed_up", "follow_up_date"]
LOG_FIELDS      = ["name", "institution", "email", "status", "subject",
                   "drafted_date", "sent", "replied", "followed_up", "follow_up_date", "notes"]

TODAY = date.today().isoformat()


class ApiCreditsExhausted(Exception):
    """Anthropic API credits depleted."""


def is_billing_error(exc: Exception) -> bool:
    text = str(exc).lower()
    return "credit balance" in text or "purchase credits" in text


def billing_error_message() -> str:
    return (
        "Anthropic API credits exhausted.\n"
        "   Add credits: https://console.anthropic.com/settings/billing\n"
        "   Then re-run: python3 runner.py"
    )


def check_api_credits() -> None:
    """Fail fast with a clear message before drafting a large batch."""
    try:
        get_client().messages.create(
            model=DRAFT_MODEL,
            max_tokens=1,
            messages=[{"role": "user", "content": "ping"}],
        )
    except anthropic.BadRequestError as e:
        if is_billing_error(e):
            raise ApiCreditsExhausted(billing_error_message()) from e
        raise
    except Exception as e:
        if is_billing_error(e):
            raise ApiCreditsExhausted(billing_error_message()) from e
        raise


# ── CSV helpers ────────────────────────────────────────────────────────────

def read_csv(path: str) -> list[dict]:
    p = Path(path)
    if not p.exists():
        return []
    with open(p, newline="") as f:
        return list(csv.DictReader(f))


def write_csv(path: str, rows: list[dict], fields: list[str]):
    with open(path, "w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fields)
        writer.writeheader()
        for row in rows:
            writer.writerow({k: row.get(k, "") for k in fields})


def append_csv(path: str, rows: list[dict], fields: list[str]):
    exists = Path(path).exists()
    with open(path, "a", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fields)
        if not exists:
            writer.writeheader()
        for row in rows:
            writer.writerow({k: row.get(k, "") for k in fields})


# ── Dedup: all names already in the pipeline ──────────────────────────────

def all_known_names() -> set[str]:
    """Everyone already drafted, queued, or missing — no duplicates."""
    names = set()
    for path in [TARGETS_CSV, DRAFTED_CSV, MISSING_CSV]:
        for row in read_csv(path):
            n = row.get("name", "").strip().lower()
            if n:
                names.add(n)
    return names


# ── Gmail auth ─────────────────────────────────────────────────────────────

def get_gmail_service():
    creds = None
    token_path = "token.json"
    if Path(token_path).exists():
        creds = Credentials.from_authorized_user_file(token_path, SCOPES)
    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            creds.refresh(Request())
        else:
            flow = InstalledAppFlow.from_client_secrets_file("credentials.json", SCOPES)
            creds = flow.run_local_server(port=0)
        with open(token_path, "w") as f:
            f.write(creds.to_json())
    return build("gmail", "v1", credentials=creds)


# ── System prompt ──────────────────────────────────────────────────────────

def get_system_prompt() -> str:
    base = Path(CLAUDE_MD).read_text()

    # Self-improvement: inject performance data from memory.md
    perf = load_performance_context()
    if perf:
        base += f"\n\n---\n\n## Performance data from past emails\n\n{perf}"
    return base


def load_performance_context() -> str:
    """Read memory.md and extract what's worked and what hasn't."""
    if not Path(MEMORY_MD).exists():
        return ""
    content = Path(MEMORY_MD).read_text()
    sections = ["## What's working", "## What to avoid", "## Tone corrections", "## Email performance log"]
    output = []
    lines = content.split("\n")
    capture = False
    current_section = ""
    for line in lines:
        if any(line.strip().startswith(s) for s in sections):
            capture = True
            current_section = line.strip()
            output.append(line)
            continue
        if capture and line.startswith("## "):
            capture = False
        if capture:
            output.append(line)
    result = "\n".join(output).strip()
    # Only return if there's actual content (not just section headers)
    meaningful = [l for l in result.split("\n") if l.strip() and not l.startswith("##") and not l.startswith("<!--")]
    return result if meaningful else ""


# ── Claude drafting ────────────────────────────────────────────────────────
# Model choices (cheapest effective option per task):
#   Haiku  — drafting emails. Rules are explicit; Haiku follows them well.
#   Haiku  — follow-ups. Short and structured.
#   Haiku  — auto-learning analysis.
# Prompt caching: system prompt is marked cache_control="ephemeral" so after
# the first call in a batch it's cached. Subsequent calls pay ~10% input price.

DRAFT_MODEL    = "claude-haiku-4-5-20251001"
ANALYSIS_MODEL = "claude-haiku-4-5-20251001"
_client = None  # reuse single client instance across all calls


def get_client() -> anthropic.Anthropic:
    global _client
    if _client is None:
        _client = anthropic.Anthropic(api_key=ANTHROPIC_API_KEY)
    return _client


def draft_email(target: dict, system_prompt: str) -> str:
    prompt = (
        f"Draft a cold outreach email for this target:\n\n"
        f"Name: {target['name']}\n"
        f"Role: {target['role']}\n"
        f"Institution: {target['institution']}\n"
        f"Research/Company focus: {target['research_area']}\n"
        f"Email: {target['email']}\n"
        f"Notes: {target.get('notes', '')}\n\n"
        f"Follow all tone rules and formatting in your instructions exactly."
    )

    msg = get_client().messages.create(
        model=DRAFT_MODEL,
        max_tokens=700,
        system=[
            {
                "type": "text",
                "text": system_prompt,
                "cache_control": {"type": "ephemeral"},  # cache system prompt
            }
        ],
        messages=[{"role": "user", "content": prompt}],
    )
    return msg.content[0].text


def draft_followup(target: dict, system_prompt: str) -> str:
    prompt = (
        f"Write a short follow-up email for someone who didn't reply.\n\n"
        f"Name: {target['name']}\n"
        f"Institution: {target['institution']}\n"
        f"Original subject: {target.get('subject', '')}\n"
        f"Original drafted: {target.get('drafted_date', '')}\n\n"
        f"Follow-up rules from your instructions. Under 60 words. "
        f"No guilt. No 'just following up'. End with the 3-line signature."
    )

    msg = get_client().messages.create(
        model=DRAFT_MODEL,
        max_tokens=200,
        system=[
            {
                "type": "text",
                "text": system_prompt,
                "cache_control": {"type": "ephemeral"},
            }
        ],
        messages=[{"role": "user", "content": prompt}],
    )
    return msg.content[0].text


# ── Parse + sanitize Claude output ────────────────────────────────────────

# Small words that stay lowercase in title case
_LOWERCASE_WORDS = {"a","an","the","and","but","or","for","nor","on","at",
                    "to","by","in","of","up","as","is","it"}


def fix_emdash(text: str) -> str:
    """
    Replace em dashes cleanly.
    'word — Word' → 'word. Word'   (capitalise after dash if next word is capitalisable)
    'word — word' → 'word, word'   (comma if continuation flows naturally)
    """
    def _replace(m):
        before = m.group(1)
        after  = m.group(2)
        # If what follows starts with a capital or is a proper continuation, use period+space
        if after and after[0].isupper():
            return before + ". " + after
        # Otherwise use a comma
        return before + ", " + after
    return re.sub(r"(\S)\s*[—–]\s*(\S)", _replace, text)


def title_case_subject(subject: str) -> str:
    """Proper title case, preserving known uppercase abbreviations."""
    _PRESERVE_UPPER = {"llm", "llms", "rag", "nlp", "ai", "ml", "rl", "api",
                       "apis", "gpt", "phi", "pii", "rlhf", "crfm"}
    words = subject.split()
    result = []
    for i, word in enumerate(words):
        clean = word.lower().rstrip(".,:")
        if clean in _PRESERVE_UPPER:
            # Restore uppercase and reattach any trailing punctuation
            suffix = word[len(clean):]
            result.append(clean.upper() + suffix)
        elif i == 0 or clean not in _LOWERCASE_WORDS:
            result.append(word.capitalize())
        else:
            result.append(word.lower())
    return " ".join(result)


_META_LINE = re.compile(
    r"^(match reason|relevance score|suggested resume|angle used)", re.I
)


def parse_email(raw: str) -> tuple[str, str]:
    lines = raw.strip().split("\n")
    subject, body_lines, in_body = "", [], False

    # Pass 1: strict format — Subject: / --- / body / ---
    for line in lines:
        if line.lower().startswith("subject:"):
            subject = line.split(":", 1)[1].strip()
        elif line.strip() == "---":
            if not in_body and subject:
                in_body = True
            elif in_body:
                break
        elif in_body:
            body_lines.append(line)

    # Pass 2: subject found but no body — delimiters were missing
    if subject and not body_lines:
        past_subject = False
        for line in lines:
            if line.lower().startswith("subject:"):
                past_subject = True
                continue
            if past_subject:
                if _META_LINE.match(line):
                    break
                body_lines.append(line)
        while body_lines and not body_lines[0].strip():
            body_lines.pop(0)

    # Pass 3: nothing found at all — try to salvage subject from first short line
    # and body from the rest
    if not subject and not body_lines:
        non_empty = [l for l in lines if l.strip()]
        if non_empty:
            first = non_empty[0].strip()
            # Use first line as subject if it looks like one (short, no full stop mid-line)
            if len(first) < 80 and not first.endswith("."):
                subject = first
                rest = lines[lines.index(non_empty[0]) + 1:]
            else:
                rest = lines
            body_lines = [l for l in rest if not _META_LINE.match(l)]
            # Drop leading blanks
            while body_lines and not body_lines[0].strip():
                body_lines.pop(0)

    body = "\n".join(body_lines).strip()
    body = fix_emdash(body)
    subject = title_case_subject(fix_emdash(subject)) if subject else ""
    return subject, body


SIGNATURE = "Arnas Kumar\nkumararnas264@gmail.com\nMSU CS '26 | ex-Meta"
_GREETING_PREFIXES = ("hi ", "hey ", "dear ", "hello ")


def sanitize_body(body: str, first_name: str) -> str:
    body = fix_emdash(body).strip()

    # ── Fix double greeting ───────────────────────────────────────────────
    # If the model wrote both "Hi X," and "Dear Professor Y," back to back,
    # keep only the more formal one (Dear Professor).
    lines = body.split("\n")
    greeting_indices = [
        i for i, l in enumerate(lines)
        if l.strip().lower().startswith(_GREETING_PREFIXES)
    ]
    if len(greeting_indices) >= 2:
        # Two greetings in the first 4 lines — drop the first one
        first_g, second_g = greeting_indices[0], greeting_indices[1]
        if second_g <= 3:
            # Remove first greeting and any blank lines immediately after it
            del lines[first_g]
            while lines and lines[first_g:first_g+1] == [""]:
                del lines[first_g]
            body = "\n".join(lines).strip()

    # ── Add greeting if missing ───────────────────────────────────────────
    first_line = body.split("\n")[0].strip().lower()
    if not first_line.startswith(_GREETING_PREFIXES) and first_name:
        body = f"Hi {first_name},\n\n{body}"

    # ── Enforce signature ─────────────────────────────────────────────────
    if "kumararnas264@gmail.com" not in body:
        # Strip any partial/malformed signature attempts first
        for partial in ["Arnas Kumar", "MSU CS", "ex-Meta", "kumararnas264"]:
            # Remove trailing lines that are partial signature fragments
            tail_lines = body.rstrip().split("\n")
            while tail_lines and partial.lower() in tail_lines[-1].lower():
                tail_lines.pop()
            body = "\n".join(tail_lines).rstrip()
        body = body + "\n\n" + SIGNATURE

    return body


# ── Gmail draft creation ───────────────────────────────────────────────────

def create_gmail_draft(service, to_email: str, subject: str, body: str) -> str:
    msg = MIMEText(body)
    msg["to"] = to_email
    msg["subject"] = subject
    raw = base64.urlsafe_b64encode(msg.as_bytes()).decode()
    draft = service.users().drafts().create(
        userId="me", body={"message": {"raw": raw}}
    ).execute()
    return draft["id"]


# ── Promote missing_emails.csv rows that now have emails ──────────────────

def promote_missing_emails():
    rows = read_csv(MISSING_CSV)
    ready = [r for r in rows if r.get("email", "").strip()]
    still_missing = [r for r in rows if not r.get("email", "").strip()]

    if not ready:
        return

    append_csv(TARGETS_CSV, ready, TARGETS_FIELDS)
    write_csv(MISSING_CSV, still_missing, TARGETS_FIELDS)

    print(f"📬 Promoted {len(ready)} from missing_emails.csv → targets.csv")
    for r in ready:
        print(f"   + {r['name']} ({r['email']})")
    print()


# ── Move drafted rows from targets.csv to drafted.csv ─────────────────────

def graduate_to_drafted(drafted_results: list[dict]):
    """
    For each successfully drafted person:
    - Remove their row from targets.csv
    - Add enriched row to drafted.csv
    """
    drafted_names = {r["target"].strip().lower() for r in drafted_results if r["status"] == "drafted"}
    if not drafted_names:
        return

    targets = read_csv(TARGETS_CSV)
    remaining  = [t for t in targets if t.get("name","").strip().lower() not in drafted_names]
    graduating = [t for t in targets if t.get("name","").strip().lower() in drafted_names]

    # Enrich with draft metadata
    result_map = {r["target"].strip().lower(): r for r in drafted_results if r["status"] == "drafted"}
    enriched = []
    for t in graduating:
        meta = result_map.get(t["name"].strip().lower(), {})
        enriched.append({
            **t,
            "drafted_date": TODAY,
            "subject":      meta.get("subject", ""),
            "draft_id":     meta.get("draft_id", ""),
            "sent":         "",
            "replied":      "",
            "followed_up":  "",
            "follow_up_date": "",
        })

    write_csv(TARGETS_CSV, remaining, TARGETS_FIELDS)
    append_csv(DRAFTED_CSV, enriched, DRAFTED_FIELDS)


# ── Update outreach_log.csv ────────────────────────────────────────────────

def update_outreach_log():
    """
    Rebuild outreach_log.csv from all sources:
      drafted.csv  → status = drafted / sent / replied / followed_up
      targets.csv  → status = queued
      missing_emails.csv → status = missing email
    """
    log_rows = []

    for row in read_csv(DRAFTED_CSV):
        if row.get("replied", "").strip().lower() in ("yes", "y"):
            status = "replied"
        elif row.get("followed_up", "").strip().lower() in ("yes", "y"):
            status = "followed up"
        elif row.get("sent", "").strip().lower() in ("yes", "y"):
            status = "sent — awaiting reply"
        else:
            status = "draft created — not sent yet"
        log_rows.append({
            "name":            row.get("name", ""),
            "institution":     row.get("institution", ""),
            "email":           row.get("email", ""),
            "status":          status,
            "subject":         row.get("subject", ""),
            "drafted_date":    row.get("drafted_date", ""),
            "sent":            row.get("sent", ""),
            "replied":         row.get("replied", ""),
            "followed_up":     row.get("followed_up", ""),
            "follow_up_date":  row.get("follow_up_date", ""),
            "notes":           row.get("notes", ""),
        })

    for row in read_csv(TARGETS_CSV):
        log_rows.append({
            "name":        row.get("name", ""),
            "institution": row.get("institution", ""),
            "email":       row.get("email", ""),
            "status":      "queued — draft not yet created",
            "notes":       row.get("notes", ""),
        })

    for row in read_csv(MISSING_CSV):
        log_rows.append({
            "name":        row.get("name", ""),
            "institution": row.get("institution", ""),
            "email":       "",
            "status":      "missing email — research needed",
            "notes":       row.get("notes", ""),
        })

    write_csv(OUTREACH_LOG, log_rows, LOG_FIELDS)
    print(f"📊 outreach_log.csv updated ({len(log_rows)} total people tracked)\n")


# ── memory.md helpers ─────────────────────────────────────────────────────

def _memory_section_lines(content: str, section: str) -> set[str]:
    """Return existing bullet lines in a memory.md section (for dedup)."""
    lines = content.split("\n")
    capture = False
    bullets = set()
    for line in lines:
        if line.strip().startswith(section):
            capture = True
            continue
        if capture and line.startswith("## "):
            break
        if capture and line.strip().startswith("- "):
            bullets.add(line.strip())
    return bullets


def _append_bullets_to_section(content: str, section: str, bullets: list[str]) -> str:
    """Append new bullets under a section, skipping duplicates."""
    existing = _memory_section_lines(content, section)
    new = [b for b in bullets if b.strip() not in existing]
    if not new or section not in content:
        return content
    return content.replace(section, section + "\n" + "\n".join(new), 1)


def update_memory(drafted_results: list[dict]):
    if not Path(MEMORY_MD).exists():
        return
    content = Path(MEMORY_MD).read_text()
    new_entries = []
    for r in drafted_results:
        if r["status"] == "drafted":
            line = f"- {r['target']} | draft created | {TODAY} | subject: {r['subject']}"
            if line not in _memory_section_lines(content, "## Email performance log"):
                new_entries.append(line)

    if not new_entries:
        return

    content = _append_bullets_to_section(content, "## Email performance log", new_entries)
    Path(MEMORY_MD).write_text(content)


def _msg_header(msg: dict, name: str) -> str:
    for h in msg.get("payload", {}).get("headers", []):
        if h["name"].lower() == name:
            return h["value"]
    return ""


def sync_gmail_status(service) -> bool:
    """Check Gmail for sent/replied status and update drafted.csv automatically."""
    drafted = read_csv(DRAFTED_CSV)
    if not drafted:
        return False

    changed = False
    for row in drafted:
        email = row.get("email", "").strip().lower()
        if not email:
            continue

        sent = row.get("sent", "").strip().lower() in ("yes", "y")
        replied = row.get("replied", "").strip().lower() in ("yes", "y")

        if not sent:
            result = service.users().messages().list(
                userId="me", q=f"to:{email} in:sent", maxResults=1
            ).execute()
            if result.get("messages"):
                row["sent"] = "yes"
                sent = True
                changed = True
                print(f"   📤 {row['name']}: marked sent (found in Gmail)")

        if sent and not replied:
            result = service.users().messages().list(
                userId="me", q=f"to:{email} in:sent", maxResults=1
            ).execute()
            msgs = result.get("messages", [])
            if not msgs:
                continue
            msg = service.users().messages().get(
                userId="me", id=msgs[0]["id"], format="minimal"
            ).execute()
            thread = service.users().threads().get(
                userId="me", id=msg["threadId"], format="metadata",
                metadataHeaders=["From"],
            ).execute()
            thread_msgs = thread.get("messages", [])
            if len(thread_msgs) > 1:
                for tmsg in thread_msgs[1:]:
                    from_addr = _msg_header(tmsg, "from").lower()
                    if email in from_addr or email.split("@")[0] in from_addr:
                        row["replied"] = "yes"
                        changed = True
                        print(f"   💬 {row['name']}: marked replied")
                        break

    if changed:
        write_csv(DRAFTED_CSV, drafted, DRAFTED_FIELDS)
        _sync_performance_log(drafted)
    return changed


def _sync_performance_log(drafted: list[dict]):
    """Update performance log entries with sent/replied outcomes."""
    if not Path(MEMORY_MD).exists():
        return
    content = Path(MEMORY_MD).read_text()
    updates = []
    for row in drafted:
        name = row.get("name", "").strip()
        if not name:
            continue
        if row.get("replied", "").lower() in ("yes", "y"):
            status = "replied"
        elif row.get("sent", "").lower() in ("yes", "y"):
            status = "sent — no reply yet"
        else:
            continue
        line = f"- {name} | {status} | {row.get('drafted_date', TODAY)} | subject: {row.get('subject', '')}"
        if line not in content and f"| {status} |" not in content.split(name)[-1][:120] if name in content else True:
            updates.append(line)

    if updates:
        content = _append_bullets_to_section(content, "## Email performance log", updates)
        Path(MEMORY_MD).write_text(content)


def auto_learn_from_outcomes():
    """Use Claude to analyze sent/reply data and write insights to memory.md automatically."""
    drafted = read_csv(DRAFTED_CSV)
    sent_rows = [r for r in drafted if r.get("sent", "").lower() in ("yes", "y")]
    if len(sent_rows) < 2:
        print("🧠 Not enough sent emails yet to auto-learn (need at least 2).\n")
        return

    summary_lines = []
    for r in sent_rows:
        outcome = "replied" if r.get("replied", "").lower() in ("yes", "y") else "no reply"
        summary_lines.append(
            f"- {r['name']} | {r.get('institution', '')} | subject: {r.get('subject', '')} | {outcome}"
        )

    existing = load_performance_context()
    client = get_client()
    prompt = f"""Analyze this cold outreach performance data and extract actionable patterns.

OUTCOMES:
{chr(10).join(summary_lines)}

EXISTING NOTES (do not repeat these):
{existing or "(none yet)"}

Output EXACTLY three markdown sections with 1-4 specific bullet points each.
Be concrete: reference actual subject lines, hook types, and what correlated with replies vs silence.
If data is thin, note patterns to watch for rather than inventing conclusions.

## What's working
- ...

## What to avoid
- ...

## Tone corrections
- ..."""

    msg = client.messages.create(
        model=ANALYSIS_MODEL,
        max_tokens=800,
        messages=[{"role": "user", "content": prompt}],
    )
    analysis = msg.content[0].text

    if not Path(MEMORY_MD).exists():
        return

    content = Path(MEMORY_MD).read_text()
    for section in ["## What's working", "## What to avoid", "## Tone corrections"]:
        if section not in analysis:
            continue
        # Extract bullets from this section in the analysis
        lines = analysis.split("\n")
        capture = False
        bullets = []
        for line in lines:
            if line.strip().startswith(section):
                capture = True
                continue
            if capture and line.startswith("## "):
                break
            if capture and line.strip().startswith("- "):
                bullets.append(line.strip())

        content = _append_bullets_to_section(content, section, bullets)

    Path(MEMORY_MD).write_text(content)
    print("🧠 Auto-learned from outcomes → updated memory.md\n")


def queue_unsent_for_redraft() -> int:
    """Move drafted-but-not-sent rows from drafted.csv back to targets.csv."""
    drafted = read_csv(DRAFTED_CSV)
    sent_rows = [r for r in drafted if r.get("sent", "").strip().lower() in ("yes", "y")]
    unsent_rows = [r for r in drafted if r.get("sent", "").strip().lower() not in ("yes", "y")]

    if not unsent_rows:
        print("No unsent rows to re-queue.\n")
        return 0

    to_queue = [{k: r.get(k, "") for k in TARGETS_FIELDS} for r in unsent_rows]
    existing = read_csv(TARGETS_CSV)
    existing_names = {r.get("name", "").strip().lower() for r in existing}
    new_targets = existing + [
        t for t in to_queue if t.get("name", "").strip().lower() not in existing_names
    ]

    write_csv(TARGETS_CSV, new_targets, TARGETS_FIELDS)
    write_csv(DRAFTED_CSV, sent_rows, DRAFTED_FIELDS)
    update_outreach_log()

    print(f"↩️  Moved {len(unsent_rows)} unsent row(s) → targets.csv (ready to re-draft)")
    print(f"📁 {len(sent_rows)} sent row(s) kept in drafted.csv\n")
    return len(unsent_rows)


def requeue_one(name: str) -> bool:
    """Move one unsent person from drafted.csv → targets.csv for re-drafting."""
    name_key = name.strip().lower()
    drafted = read_csv(DRAFTED_CSV)
    match = next((r for r in drafted if r.get("name", "").strip().lower() == name_key), None)
    if not match:
        return False
    if match.get("sent", "").strip().lower() in ("yes", "y"):
        print(f"⚠️  {match['name']} is already marked sent — won't re-draft.\n")
        return False

    remaining = [r for r in drafted if r.get("name", "").strip().lower() != name_key]
    write_csv(DRAFTED_CSV, remaining, DRAFTED_FIELDS)

    target_row = {k: match.get(k, "") for k in TARGETS_FIELDS}
    existing = [r for r in read_csv(TARGETS_CSV) if r.get("name", "").strip().lower() != name_key]
    write_csv(TARGETS_CSV, [target_row] + existing, TARGETS_FIELDS)
    print(f"↩️  Re-queued {match['name']} from drafted.csv → targets.csv\n")
    return True


# ── Follow-up mode ─────────────────────────────────────────────────────────

FOLLOWUP_WAIT_DAYS = 5


def days_since(date_str: str) -> int:
    """Return days elapsed since a YYYY-MM-DD date string. Returns 0 on parse error."""
    try:
        return (date.today() - datetime.strptime(date_str, "%Y-%m-%d").date()).days
    except Exception:
        return 0


def run_followups(service, system_prompt: str):
    drafted = read_csv(DRAFTED_CSV)

    # Target: sent, no reply, not yet followed up, AND at least FOLLOWUP_WAIT_DAYS have passed
    too_soon = []
    candidates = []
    for r in drafted:
        sent      = r.get("sent", "").strip().lower() in ("yes", "y")
        replied   = r.get("replied", "").strip().lower() in ("yes", "y")
        followed  = r.get("followed_up", "").strip().lower() in ("yes", "y")
        if not sent or replied or followed:
            continue
        elapsed = days_since(r.get("drafted_date", ""))
        if elapsed >= FOLLOWUP_WAIT_DAYS:
            candidates.append(r)
        else:
            too_soon.append((r["name"], FOLLOWUP_WAIT_DAYS - elapsed))

    if too_soon:
        print("⏳ Too soon to follow up with:")
        for name, days_left in too_soon:
            print(f"   • {name} — {days_left} more day(s) to wait")
        print()

    if not candidates:
        print("📭 No follow-ups ready right now.")
        print(f"   (Minimum wait: {FOLLOWUP_WAIT_DAYS} days after drafted_date, sent=yes, replied=no)\n")
        return

    print(f"📨 Creating follow-up drafts for {len(candidates)} person(s)...\n")
    updated = []
    for row in drafted:
        name = row.get("name", "").strip().lower()
        match = next((c for c in candidates if c.get("name","").strip().lower() == name), None)
        if match:
            print(f"✍️  Follow-up for: {row['name']}")
            try:
                raw = draft_followup(row, system_prompt)
            except ApiCreditsExhausted as e:
                print(f"\n❌ {e}\n")
                updated.append(row)
                break
            except anthropic.BadRequestError as e:
                if is_billing_error(e):
                    print(f"\n❌ {billing_error_message()}\n")
                    updated.append(row)
                    break
                raise
            # Follow-ups don't have a Subject:/--- wrapper — parse directly
            body = raw.strip().replace("—", ". ")
            first_name = row["name"].split()[0]
            body = sanitize_body(body, first_name)
            subject = f"Re: {row.get('subject', 'following up')}"
            draft_id = create_gmail_draft(service, row["email"], subject, body)
            print(f"   ✅ Follow-up draft created (Gmail draft ID: {draft_id})\n")
            row["followed_up"]    = "yes"
            row["follow_up_date"] = TODAY
        updated.append(row)

    write_csv(DRAFTED_CSV, updated, DRAFTED_FIELDS)
    finalize_run()
    print("Done. Review follow-up drafts in Gmail → Drafts.\n")


# ── Excel helpers ──────────────────────────────────────────────────────────

def import_excel_edits():
    try:
        from excel_sync import import_from_excel
        import_from_excel()
    except PermissionError:
        print("⚠️  Could not read Excel — close outreach_tracker.xlsx and re-run.\n")
    except Exception as e:
        print(f"⚠️  Excel import failed: {e}\n")


def refresh_excel():
    try:
        from excel_sync import export_to_excel
        export_to_excel()
    except PermissionError:
        print("⚠️  Could not save outreach_tracker.xlsx — close it in Excel, then run: python3 excel_sync.py\n")
    except Exception as e:
        print(f"⚠️  Excel export failed: {e}\n")


def finalize_run():
    """Rebuild outreach_log.csv and refresh Excel after any runner.py run."""
    update_outreach_log()
    refresh_excel()


# ── Main ───────────────────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(description="Draft outreach emails and manage the pipeline")
    parser.add_argument("--limit",        type=int,  default=None, help="Max drafts to create this run")
    parser.add_argument("--name",         type=str,  default=None, help="Draft one person by name (re-queues from drafted.csv if needed)")
    parser.add_argument("--followup",     action="store_true",    help="Create follow-up drafts for sent/no-reply")
    parser.add_argument("--queue-unsent", action="store_true",    help="Move unsent drafted rows back to targets.csv")
    parser.add_argument("--sync",         action="store_true",    help="Sync sent/reply status from Gmail and auto-learn")
    args = parser.parse_args()

    if args.queue_unsent:
        queue_unsent_for_redraft()
        return

    # Pick up any manual edits made in Excel before doing anything else
    import_excel_edits()

    print("\n🔐 Connecting to Gmail...")
    service = get_gmail_service()
    print("✅ Gmail connected\n")

    system_prompt = get_system_prompt()

    # Sync Gmail status + auto-learn before every run
    print("🔄 Syncing sent/reply status from Gmail...")
    if sync_gmail_status(service):
        try:
            auto_learn_from_outcomes()
        except ApiCreditsExhausted:
            print("🧠 Skipped auto-learn — API credits exhausted.\n")
        except anthropic.BadRequestError as e:
            if is_billing_error(e):
                print("🧠 Skipped auto-learn — API credits exhausted.\n")
            else:
                raise
    else:
        print("   No status changes.\n")

    if args.sync:
        finalize_run()
        return

    # Follow-up mode
    if args.followup:
        run_followups(service, system_prompt)
        return

    # Promote any newly-filled missing emails into targets.csv
    promote_missing_emails()

    if args.name:
        requeue_one(args.name)

    # Load targets — skip anyone already in drafted.csv (by name OR email)
    drafted_rows  = read_csv(DRAFTED_CSV)
    drafted_names = {r.get("name", "").strip().lower() for r in drafted_rows}
    drafted_emails= {r.get("email", "").strip().lower() for r in drafted_rows if r.get("email", "").strip()}
    all_targets   = read_csv(TARGETS_CSV)

    seen_emails_this_run: set[str] = set()
    to_draft = []
    for t in all_targets:
        name  = t.get("name", "").strip().lower()
        email = t.get("email", "").strip().lower()
        if not email:
            continue
        if name in drafted_names or email in drafted_emails:
            continue
        if email in seen_emails_this_run:
            print(f"⚠️  Skipping {t['name']} — duplicate email address ({t['email']})")
            continue
        seen_emails_this_run.add(email)
        to_draft.append(t)

    if args.name:
        name_key = args.name.strip().lower()
        to_draft = [t for t in to_draft if t.get("name", "").strip().lower() == name_key]
        if not to_draft:
            print(f"❌ No match for '{args.name}' in targets.csv (or already sent).\n")
            finalize_run()
            return

    if args.limit:
        to_draft = to_draft[:args.limit]

    print(f"📋 {len(to_draft)} target(s) queued for drafting")
    print(f"📁 {len(drafted_names)} already drafted (in drafted.csv — will not re-draft)")
    print("=" * 60 + "\n")

    if not to_draft:
        print("Nothing new to draft. Add people to targets.csv or fill in missing_emails.csv.\n")
        finalize_run()
        return

    try:
        check_api_credits()
    except ApiCreditsExhausted as e:
        print(f"\n❌ {e}\n")
        finalize_run()
        return

    results = []
    for target in to_draft:
        name  = target.get("name", "").strip()
        email = target.get("email", "").strip()
        if not name or not email:
            continue

        print(f"✍️  Drafting: {name} at {target.get('institution', '')}")
        try:
            raw = draft_email(target, system_prompt)
        except ApiCreditsExhausted as e:
            print(f"\n❌ {e}")
            print(f"   Stopped after {len([r for r in results if r.get('status') == 'drafted'])} draft(s).")
            print("   Remaining targets stay in targets.csv.\n")
            break
        except anthropic.BadRequestError as e:
            if is_billing_error(e):
                print(f"\n❌ {billing_error_message()}")
                print(f"   Stopped after {len([r for r in results if r.get('status') == 'drafted'])} draft(s).")
                print("   Remaining targets stay in targets.csv.\n")
                break
            raise
        subject, body = parse_email(raw)

        if not subject or not body:
            print(f"⚠️  Parse error for {name}\n")
            results.append({"target": name, "status": "parse_error", "raw": raw})
            continue

        body     = sanitize_body(body, name.split()[0])
        draft_id = create_gmail_draft(service, email, subject, body)

        print(f"   ✅ Draft created — Subject: {subject}")
        print(f"   To: {email}\n")

        results.append({
            "target":   name,
            "email":    email,
            "subject":  subject,
            "status":   "drafted",
            "draft_id": draft_id,
        })

    # Move drafted rows from targets.csv → drafted.csv
    graduate_to_drafted(results)

    # Update memory.md performance log
    update_memory(results)

    # Rebuild outreach_log.csv + refresh Excel
    finalize_run()

    drafted_count = len([r for r in results if r["status"] == "drafted"])
    print("=" * 60)
    print(f"\n🎉 Done! {drafted_count} draft(s) created in Gmail.")
    print("👉 Go to Gmail → Drafts to review and send.")
    print("👉 Sent/reply status syncs automatically from Gmail on next run.")
    print("👉 Run with --followup after a few days to chase non-replies.\n")

    # Still-missing report
    missing = read_csv(MISSING_CSV)
    if missing:
        print(f"📭 {len(missing)} still need an email address (in missing_emails.csv):")
        for t in missing:
            print(f"   • {t['name']} — {t['institution']}")
        print()


if __name__ == "__main__":
    main()
