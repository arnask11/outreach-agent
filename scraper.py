"""
scraper.py — finds ML/AI professors and startup founders.

Sources:
  1. CSRankings.org — downloads the public faculty CSV, filters for ML/AI
     areas at target schools, then visits each professor's homepage to find
     their email address.
  2. Web search — Claude + live web search for professors at target schools
     and early-stage AI startup founders.

Run: python3 scraper.py
Requires: ANTHROPIC_API_KEY in .env, requests + anthropic packages
"""

import os
import csv
import re
import time
import io
from html import unescape
from typing import Optional
from pathlib import Path
from urllib.parse import urljoin, urlparse
from dotenv import load_dotenv
import anthropic

try:
    import requests
    HAS_REQUESTS = True
except ImportError:
    HAS_REQUESTS = False

load_dotenv()
ANTHROPIC_API_KEY = os.getenv("ANTHROPIC_API_KEY")

TARGET_CSV   = "targets.csv"
DRAFTED_CSV  = "drafted.csv"
MISSING_CSV  = "missing_emails.csv"
BLACKLIST    = "blacklist.csv"
MEMORY_MD    = "memory.md"
CSV_FIELDS   = ["name", "role", "institution", "research_area", "email", "notes"]
SCRAPER_MODEL = "claude-sonnet-4-5"

CSRANKINGS_CSV_URL = (
    "https://raw.githubusercontent.com/emeryberger/CSrankings/gh-pages/csrankings.csv"
)

# ML/AI area codes used by CSRankings
CSRANKINGS_ML_AREAS = {"ai", "vision", "mlmining", "nlp", "ir"}

# Areas CSV maps scholar IDs to area tags
CSRANKINGS_AREAS_URL = (
    "https://raw.githubusercontent.com/emeryberger/CSrankings/gh-pages/generated/faculty-with-areas.csv"
)

TARGET_SCHOOLS_CSRANKINGS = {
    # California
    "stanford university":                        "Stanford University",
    "uc berkeley":                                "UC Berkeley",
    "university of california, berkeley":         "UC Berkeley",
    "university of california, los angeles":      "UCLA",
    "university of california, san diego":        "UCSD",
    "university of southern california":          "USC",
    "california institute of technology":         "Caltech",
    "university of california, santa barbara":    "UC Santa Barbara",
    "university of california, davis":            "UC Davis",
    "university of california, irvine":           "UC Irvine",
    # Big Ten / Midwest
    "university of michigan":                     "University of Michigan",
    "michigan state university":                  "Michigan State University",
    "university of wisconsin–madison":            "University of Wisconsin",
    "university of wisconsin-madison":            "University of Wisconsin",
    "university of illinois at urbana-champaign": "UIUC",
    "university of illinois urbana-champaign":    "UIUC",
    "ohio state university":                      "Ohio State University",
    "the ohio state university":                  "Ohio State University",
    "purdue university":                          "Purdue University",
    "pennsylvania state university":              "Penn State",
    "penn state":                                 "Penn State",
    "indiana university":                         "Indiana University",
    "university of minnesota":                    "University of Minnesota",
    "northwestern university":                    "Northwestern University",
    "rutgers university":                         "Rutgers University",
    # Northeast
    "massachusetts institute of technology":      "MIT",
    "mit":                                        "MIT",
    "carnegie mellon university":                 "Carnegie Mellon",
    "cornell university":                         "Cornell University",
    "princeton university":                       "Princeton University",
    "columbia university":                        "Columbia University",
    "new york university":                        "NYU",
    "nyu":                                        "NYU",
    "boston university":                          "Boston University",
    "northeastern university":                    "Northeastern University",
    "university of massachusetts amherst":        "UMass Amherst",
    "umass amherst":                              "UMass Amherst",
    "yale university":                            "Yale University",
    "harvard university":                         "Harvard University",
    # South / Southeast
    "georgia institute of technology":            "Georgia Tech",
    "georgia tech":                               "Georgia Tech",
    "university of texas at austin":              "UT Austin",
    "ut austin":                                  "UT Austin",
    "duke university":                            "Duke University",
    "university of north carolina at chapel hill":"UNC Chapel Hill",
    "rice university":                            "Rice University",
    "university of maryland":                     "University of Maryland",
    "university of maryland, college park":       "University of Maryland",
    # Pacific Northwest / Mountain
    "university of washington":                   "University of Washington",
    "uw":                                         "University of Washington",
    "university of colorado boulder":             "CU Boulder",
    "arizona state university":                   "Arizona State University",
    # Other strong programs
    "university of pennsylvania":                 "UPenn",
    "upenn":                                      "UPenn",
    "johns hopkins university":                   "Johns Hopkins",
    "university of chicago":                      "University of Chicago",
    "brown university":                           "Brown University",
    "dartmouth college":                          "Dartmouth",
    "virginia tech":                              "Virginia Tech",
    "university of virginia":                     "UVA",
    "stony brook university":                     "Stony Brook",
    "university of california, santa cruz":       "UC Santa Cruz",
}

PROFESSOR_SCHOOLS = list({v for v in TARGET_SCHOOLS_CSRANKINGS.values()})

# US-based AI/ML focus areas for web search queries
_US_PROFESSOR_FOCUS = (
    "LLM safety, agentic AI, RAG systems, ML systems, applied deep learning, "
    "NLP, computer vision, or AI evaluation. "
    "Only include professors at US universities with active labs and recent papers (2023-2025)."
)

FOUNDER_QUERIES = [
    (
        "Find 4-5 founders of early-stage AI startups based in the United States "
        "(seed to Series A, founded 2022-2025) working on agentic AI, LLM infrastructure, "
        "RAG pipelines, or AI safety. US-based companies only. "
        "Include company name, founder role, and professional email if available."
    ),
    (
        "Find 3-4 AI startup founders from YC batches 2023-2025 based in the United States, "
        "building developer tools, LLM applications, or AI agents. "
        "US-based only. Include names, companies, and contact info."
    ),
    (
        "Find 3-4 founders of US-based AI startups (founded 2023-2025) that have raised "
        "seed or Series A funding, focused on AI infrastructure, model evaluation, "
        "or applied LLMs. Include founder names, company names, and emails."
    ),
]

RETRY_ATTEMPTS = 3
RETRY_BACKOFF  = [2, 5, 10]  # seconds between retries

EMAIL_RE = re.compile(r"[a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,}")
JUNK_EMAIL_PREFIXES = (
    "university.", "information.", "homepage.", "address.", "content.",
    "explicitly.", "page.", "yale.", "tech.", "suggested.", "specifically.",
)
JUNK_EMAIL_DOMAINS = {
    "example.com", "email.com", "sentry.io", "w3.org", "schema.org",
    "google.com", "github.com", "youtube.com", "twitter.com", "facebook.com",
}
CONTACT_PATH_HINTS = ("contact", "about", "people", "team", "bio")
FETCH_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    ),
}


class ApiCreditsExhausted(Exception):
    """Anthropic API credits exhausted — stop instead of marking people as missing."""


# ── Helpers ────────────────────────────────────────────────────────────────

def load_skip_names() -> set[str]:
    """All names to skip: already in pipeline OR blacklisted."""
    names = set()

    # Pipeline files
    for path in [TARGET_CSV, DRAFTED_CSV, MISSING_CSV]:
        if not Path(path).exists():
            continue
        with open(path) as f:
            for row in csv.DictReader(f):
                n = row.get("name", "").strip().lower()
                if n:
                    names.add(n)

    # memory.md target history
    if Path(MEMORY_MD).exists():
        in_history = False
        with open(MEMORY_MD) as f:
            for line in f:
                if "## Target history" in line:
                    in_history = True
                    continue
                if in_history and line.startswith("##"):
                    break
                if in_history and line.strip().startswith("-"):
                    parts = line.strip().lstrip("- ").split("|")
                    if parts:
                        names.add(parts[0].strip().lower())

    return names


def load_blacklist() -> set[str]:
    """Return lowercase names from blacklist.csv."""
    if not Path(BLACKLIST).exists():
        return set()
    with open(BLACKLIST) as f:
        return {row.get("name", "").strip().lower() for row in csv.DictReader(f) if row.get("name")}


def is_valid_email(value: str) -> bool:
    v = value.strip()
    return bool(re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", v))


def clean_email_field(value: str) -> str:
    v = value.strip()
    if not v:
        return ""
    if is_valid_email(v):
        v = strip_junk_email_prefix(v)
        return v if is_valid_email(v) else ""
    found = EMAIL_RE.search(v)
    if not found:
        return ""
    v = strip_junk_email_prefix(found.group(0))
    return v if is_valid_email(v) else ""


def strip_junk_email_prefix(email: str) -> str:
    e = email.strip()
    low = e.lower()
    for prefix in JUNK_EMAIL_PREFIXES:
        if low.startswith(prefix):
            e = e[len(prefix):]
            break
    return e


def is_plausible_professor_email(email: str) -> bool:
    e = email.strip().lower()
    if not is_valid_email(e):
        return False
    local, domain = e.split("@", 1)
    if domain in JUNK_EMAIL_DOMAINS:
        return False
    if any(ext in local for ext in (".png", ".jpg", ".gif", ".svg", ".css", ".js")):
        return False
    if local in {"info", "admin", "webmaster", "support", "help", "contact", "office"}:
        return False
    return True


def name_email_hints(name: str) -> set[str]:
    """Tokens from a professor name useful for matching email local parts."""
    cleaned = re.sub(r"\s+\d{4}$", "", name.strip())
    cleaned = re.sub(r"\s+\d+$", "", cleaned)
    parts = [p.lower() for p in re.findall(r"[A-Za-z]+", cleaned) if len(p) > 1]
    hints: set[str] = set()
    for part in parts:
        hints.add(part)
        hints.add(part[0])
    if len(parts) >= 2:
        first, last = parts[0], parts[-1]
        hints.update({last, first, f"{first[0]}{last}", f"{first}.{last}", f"{last}.{first[0]}"})
    return hints


def score_email_for_name(email: str, name: str) -> int:
    if not is_plausible_professor_email(email):
        return -1
    local = email.split("@", 1)[0].lower()
    domain = email.split("@", 1)[1].lower()
    score = 0
    if domain.endswith(".edu"):
        score += 3
    hints = name_email_hints(name)
    for hint in hints:
        if len(hint) >= 2 and hint in local:
            score += 4
        elif len(hint) == 1 and local.startswith(hint):
            score += 1
    if len(local) <= 12:
        score += 1
    return score


def pick_best_email(candidates: list[str], name: str) -> str:
    best, best_score = "", -1
    for raw in candidates:
        email = clean_email_field(raw)
        if not email:
            continue
        score = score_email_for_name(email, name)
        if score > best_score:
            best, best_score = email, score
    return best if best_score >= 0 else ""


def extract_emails_from_html(html: str) -> list[str]:
    html = unescape(html)
    found: list[str] = []
    for match in re.finditer(r'mailto:([^"\'>\s?]+)', html, re.I):
        found.append(match.group(1))
    found.extend(EMAIL_RE.findall(html))
    # Obfuscated forms: name [at] domain [dot] edu
    for match in re.finditer(
        r"([a-zA-Z0-9._%+\-]+)\s*(?:\[at\]|@|\(at\))\s*([a-zA-Z0-9.\-]+)\s*(?:\[dot\]|\.|\(dot\))\s*([a-zA-Z]{2,})",
        html,
        re.I,
    ):
        found.append(f"{match.group(1)}@{match.group(2)}.{match.group(3)}")
    return found


def fetch_page(url: str) -> str:
    if not HAS_REQUESTS or not url:
        return ""
    try:
        resp = requests.get(url, timeout=12, headers=FETCH_HEADERS, allow_redirects=True)
        resp.raise_for_status()
        if "text/html" not in resp.headers.get("Content-Type", "text/html"):
            return ""
        return resp.text
    except Exception:
        return ""


def discover_contact_urls(base_url: str, html: str, limit: int = 3) -> list[str]:
    if not base_url or not html:
        return []
    base_host = urlparse(base_url).netloc.lower()
    urls: list[str] = []
    seen: set[str] = set()
    for match in re.finditer(r'href=["\']([^"\']+)["\']', html, re.I):
        href = match.group(1).strip()
        if href.startswith("#") or href.startswith("mailto:"):
            continue
        full = urljoin(base_url, href)
        host = urlparse(full).netloc.lower()
        if host and host != base_host:
            continue
        path = urlparse(full).path.lower()
        if not any(hint in path for hint in CONTACT_PATH_HINTS):
            continue
        if full not in seen:
            seen.add(full)
            urls.append(full)
        if len(urls) >= limit:
            break
    return urls


def scrape_email_from_homepage(name: str, homepage: str) -> str:
    """Fetch a professor homepage (and linked contact pages) and extract an email — no API."""
    if not homepage or not HAS_REQUESTS:
        return ""

    pages = [homepage]
    root_html = fetch_page(homepage)
    if root_html:
        pages.extend(discover_contact_urls(homepage, root_html))

    candidates: list[str] = []
    seen_pages: set[str] = set()
    for url in pages:
        if url in seen_pages:
            continue
        seen_pages.add(url)
        html = root_html if url == homepage and root_html else fetch_page(url)
        if html:
            candidates.extend(extract_emails_from_html(html))
        time.sleep(0.15)

    return pick_best_email(candidates, name)


def append_to_csv(rows: list[dict]):
    """Route rows: valid email → targets.csv, no email → missing_emails.csv."""
    with_email    = [r for r in rows if r.get("email", "").strip()]
    without_email = [r for r in rows if not r.get("email", "").strip()]

    for path, batch in [(TARGET_CSV, with_email), (MISSING_CSV, without_email)]:
        if not batch:
            continue
        exists = Path(path).exists()
        with open(path, "a", newline="") as f:
            w = csv.DictWriter(f, fieldnames=CSV_FIELDS)
            if not exists:
                w.writeheader()
            for row in batch:
                w.writerow({k: row.get(k, "") for k in CSV_FIELDS})


def parse_targets_from_text(text: str) -> list[dict]:
    targets = []
    blocks = re.split(r"\n---+\n?", text)
    for block in blocks:
        block = block.strip()
        if not block:
            continue
        row = {}
        for pattern, key in [
            (r"NAME:\s*(.+)",          "name"),
            (r"ROLE:\s*(.+)",          "role"),
            (r"INSTITUTION:\s*(.+)",   "institution"),
            (r"RESEARCH_AREA:\s*(.+)", "research_area"),
            (r"EMAIL:\s*(.+)",         "email"),
            (r"NOTES:\s*(.+)",         "notes"),
        ]:
            m = re.search(pattern, block, re.IGNORECASE)
            if m:
                row[key] = m.group(1).strip()

        if not row.get("name") or not row.get("institution"):
            continue

        raw_email = row.get("email", "")
        row["email"] = clean_email_field(raw_email)
        if raw_email and not row["email"]:
            row["notes"] = f"{row.get('notes', '')} | email hint: {raw_email}".strip(" |")

        targets.append(row)
    return targets


# ── Retry wrapper ──────────────────────────────────────────────────────────

def is_billing_error(exc: Exception) -> bool:
    text = str(exc).lower()
    return "credit balance" in text or "purchase credits" in text


def with_retry(fn, label: str):
    """Call fn(), retrying up to RETRY_ATTEMPTS times on transient errors."""
    for attempt in range(RETRY_ATTEMPTS):
        try:
            return fn()
        except anthropic.RateLimitError:
            wait = RETRY_BACKOFF[min(attempt, len(RETRY_BACKOFF) - 1)]
            print(f"  ⚠️  Rate limit on {label}. Waiting {wait}s... (attempt {attempt+1}/{RETRY_ATTEMPTS})")
            time.sleep(wait)
        except Exception as e:
            if is_billing_error(e):
                raise ApiCreditsExhausted(str(e)) from e
            wait = RETRY_BACKOFF[min(attempt, len(RETRY_BACKOFF) - 1)]
            print(f"  ⚠️  Error on {label}: {e}. Retrying in {wait}s...")
            time.sleep(wait)
    print(f"  ❌ Giving up on {label} after {RETRY_ATTEMPTS} attempts.")
    return None


# ── Claude web-search ──────────────────────────────────────────────────────

SEARCH_SYSTEM = """You are a research assistant finding outreach targets for a CS grad job search.
For each person you find, output their info in EXACTLY this format (one block per person):

NAME: Full Name
ROLE: Professor / Founder / Research Scientist / etc.
INSTITUTION: University or Company name
RESEARCH_AREA: 1-2 sentence description of their ML/AI focus
EMAIL: their professional email if findable, else leave blank
NOTES: any relevant detail (recent paper, funding, lab size, etc.)
---

Only include people clearly working on ML/AI. Be specific about research areas.
If you cannot find a real email, leave EMAIL blank — do not guess or invent one."""


def search_for_targets(client: anthropic.Anthropic, query: str) -> list[dict]:
    def _call():
        response = client.messages.create(
            model=SCRAPER_MODEL,
            max_tokens=2000,
            system=SEARCH_SYSTEM,
            tools=[{"type": "web_search_20250305", "name": "web_search", "max_uses": 5}],
            messages=[{"role": "user", "content": query}],
        )
        full_text = "".join(b.text for b in response.content if hasattr(b, "text"))
        return parse_targets_from_text(full_text)

    result = with_retry(_call, label=query[:60])
    return result if isinstance(result, list) else []


# ── CSRankings ─────────────────────────────────────────────────────────────

def fetch_csrankings_faculty() -> list[dict]:
    """
    Download the CSRankings faculty CSV and return rows for ML/AI faculty
    at target schools. Each row: {name, affiliation, homepage, scholarid}.
    """
    if not HAS_REQUESTS:
        print("  ⚠️  'requests' not installed — skipping CSRankings download.")
        print("       Run: pip install requests")
        return []

    print("📥 Fetching CSRankings faculty list...")
    try:
        resp = requests.get(CSRANKINGS_CSV_URL, timeout=15)
        resp.raise_for_status()
    except Exception as e:
        print(f"  ⚠️  Could not fetch CSRankings CSV: {e}")
        return []

    faculty = []
    reader = csv.DictReader(io.StringIO(resp.text))
    for row in reader:
        affil = row.get("affiliation", "").strip().lower()
        canonical = TARGET_SCHOOLS_CSRANKINGS.get(affil)
        if not canonical:
            continue
        faculty.append({
            "name":        row.get("name", "").strip(),
            "affiliation": canonical,
            "homepage":    row.get("homepage", "").strip(),
            "scholarid":   row.get("scholarid", "").strip(),
        })

    print(f"  Found {len(faculty)} faculty at target schools in CSRankings")
    return faculty


def fetch_email_via_ai(client: anthropic.Anthropic, name: str,
                       institution: str, homepage: str) -> Optional[str]:
    """Use Claude web search as fallback. Returns None if the API call failed."""
    def _call():
        response = client.messages.create(
            model=SCRAPER_MODEL,
            max_tokens=200,
            tools=[{"type": "web_search_20250305", "name": "web_search", "max_uses": 4}],
            messages=[{
                "role": "user",
                "content": (
                    f'Find the professional email address for professor {name} at {institution}.\n\n'
                    f'Step 1: Search Google for: {name} {institution} faculty email\n'
                    f'Step 2: Open the first result (usually their faculty profile page).\n'
                    f'Step 3: Read the email address listed on that page.\n'
                    f'Step 4: If not found there, also try their homepage: {homepage}\n\n'
                    f'Reply with ONLY the email address (e.g. jsmith@stanford.edu), '
                    f'or "not found" if genuinely not listed anywhere.\n'
                    f'Do not guess. Do not construct an email. Only return one explicitly shown on a page.'
                ),
            }],
        )
        text = "".join(b.text for b in response.content if hasattr(b, "text")).strip()
        if not text or text.lower().startswith("not found"):
            return ""
        return clean_email_field(text)

    result = with_retry(_call, label=f"email:{name}")
    if result is None:
        return None
    return result if isinstance(result, str) else None


def fetch_email_for_professor(client: Optional[anthropic.Anthropic], name: str,
                              institution: str, homepage: str,
                              use_ai: bool = True) -> Optional[str]:
    """
    Find a professor's email.
    1. Scrape CSRankings homepage (free, no API)
    2. Optionally fall back to Claude web search

    Returns:
      str  — email found, or "" if lookup completed but no email on page
      None — API unavailable (do NOT add person to pipeline)
    """
    email = scrape_email_from_homepage(name, homepage)
    if email:
        return email
    if not use_ai or client is None:
        return ""
    return fetch_email_via_ai(client, name, institution, homepage)


def search_csrankings(client: Optional[anthropic.Anthropic], skip: set[str],
                      limit: int = None, use_ai: bool = True) -> list[dict]:
    """
    Pull faculty from CSRankings, filter to ML/AI at target schools,
    then fetch emails from their homepages.
    Returns new target rows.
    """
    faculty = fetch_csrankings_faculty()
    if not faculty:
        return []

    new_rows = []
    print(f"\n🔍 Looking up emails for CSRankings faculty not yet in pipeline...")
    if not use_ai:
        print("  (homepage scraping only — no Anthropic API)")

    for prof in faculty:
        if limit is not None and len(new_rows) >= limit:
            print(f"  Reached limit of {limit} — stopping CSRankings early.")
            break

        name_lower = prof["name"].lower()
        if name_lower in skip:
            continue

        print(f"  → {prof['name']} ({prof['affiliation']})", end="", flush=True)

        try:
            email = fetch_email_for_professor(
                client, prof["name"], prof["affiliation"], prof["homepage"], use_ai=use_ai
            )
        except ApiCreditsExhausted as e:
            print(" — (API credits exhausted)")
            print(f"\n❌ Stopping early: {e}")
            print("   Progress saved. Re-run with --no-ai to continue without API credits.")
            break

        if email is None:
            print(" — (lookup failed — API error, not saved)")
            continue

        print(f" — {email if email else '(no email found)'}")

        row = {
            "name":          prof["name"],
            "role":          "Professor",
            "institution":   prof["affiliation"],
            "research_area": "ML/AI (see CSRankings)",
            "email":         email,
            "notes":         f"CSRankings faculty | homepage: {prof['homepage']}",
        }
        new_rows.append(row)
        skip.add(name_lower)
        append_to_csv([row])
        time.sleep(0.2)

    return new_rows


# ── Fill missing emails ────────────────────────────────────────────────────

def fill_missing_emails(client: Optional[anthropic.Anthropic], use_ai: bool = True):
    """
    Go through every row in missing_emails.csv and try to find their email
    by Googling '[name] [institution] faculty email' — same approach as
    fetch_email_for_professor.
    Rows that get an email are moved to targets.csv automatically.
    """
    rows = []
    if not Path(MISSING_CSV).exists():
        print("missing_emails.csv is empty or doesn't exist.")
        return

    with open(MISSING_CSV) as f:
        rows = list(csv.DictReader(f))

    if not rows:
        print("No entries in missing_emails.csv.")
        return

    print(f"🔍 Attempting to find emails for {len(rows)} people in missing_emails.csv...\n")

    resolved   = []  # rows that now have an email
    unresolved = []  # rows still without

    for row in rows:
        name        = row.get("name", "").strip()
        institution = row.get("institution", "").strip()
        notes       = row.get("notes", "").strip()

        if not name:
            unresolved.append(row)
            continue

        # Extract homepage hint from notes if CSRankings added one
        homepage = ""
        homepage_match = re.search(r"homepage:\s*(https?://\S+)", notes)
        if homepage_match:
            homepage = homepage_match.group(1)

        print(f"  → {name} ({institution})", end="", flush=True)
        try:
            email = fetch_email_for_professor(client, name, institution, homepage, use_ai=use_ai)
        except ApiCreditsExhausted as e:
            print(" — (API credits exhausted)")
            unresolved.append(row)
            print(f"\n❌ Stopping early: {e}")
            break

        if email is None:
            print(" — (lookup failed — skipped)")
            unresolved.append(row)
            continue

        print(f" — {email if email else '(not found)'}")

        if email:
            row["email"] = email
            resolved.append(row)
        else:
            unresolved.append(row)

        time.sleep(0.5)

    # Write resolved rows to targets.csv
    if resolved:
        append_to_csv(resolved)
        print(f"\n✅ {len(resolved)} email(s) found and moved to targets.csv:")
        for r in resolved:
            print(f"   + {r['name']} | {r['institution']} | {r['email']}")

    # Rewrite missing_emails.csv with only the still-unresolved rows
    with open(MISSING_CSV, "w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=CSV_FIELDS)
        writer.writeheader()
        for row in unresolved:
            writer.writerow({k: row.get(k, "") for k in CSV_FIELDS})

    print(f"\n📭 {len(unresolved)} still unresolved — remaining in missing_emails.csv")
    if unresolved:
        for r in unresolved:
            print(f"   • {r['name']} — {r['institution']}")


# ── Main ───────────────────────────────────────────────────────────────────

def main():
    import argparse
    parser = argparse.ArgumentParser(description="Find ML/AI professors and founders")
    parser.add_argument("--limit", type=int, default=None,
                        help="Stop after finding this many NEW people (default: no limit)")
    parser.add_argument("--no-csrankings", action="store_true",
                        help="Skip the CSRankings source (faster, web search only)")
    parser.add_argument("--founders-only", action="store_true",
                        help="Only search for startup founders, skip professors")
    parser.add_argument("--fill-missing", action="store_true",
                        help="Find emails for everyone in missing_emails.csv, then exit")
    parser.add_argument("--no-ai", action="store_true",
                        help="Scrape homepages only — no Anthropic API (free, works without credits)")
    args = parser.parse_args()

    use_ai = not args.no_ai

    # ── Fill missing emails mode — run this alone, then exit ─────────────────
    if args.fill_missing:
        client = anthropic.Anthropic(api_key=ANTHROPIC_API_KEY) if use_ai else None
        fill_missing_emails(client, use_ai=use_ai)
        return

    client = anthropic.Anthropic(api_key=ANTHROPIC_API_KEY) if use_ai else None
    skip      = load_skip_names()
    blacklist = load_blacklist()
    skip      |= blacklist

    print(f"Pipeline already has {len(skip)} names (skipping all of them)")
    if blacklist:
        print(f"Blacklist: {len(blacklist)} name(s) permanently excluded")
    if args.limit:
        print(f"Limit: stopping after {args.limit} new people")
    if args.no_ai:
        print("Mode: homepage scraping only (no Anthropic API)")
    print()

    all_new: list[dict] = []

    def at_limit() -> bool:
        return args.limit is not None and len(all_new) >= args.limit

    # ── 1. CSRankings ────────────────────────────────────────────────────────
    if not args.no_csrankings and not args.founders_only:
        print("=" * 60)
        print("SOURCE 1: CSRankings.org")
        print("=" * 60)
        csrankings_results = search_csrankings(client, skip, limit=args.limit, use_ai=use_ai)
        all_new.extend(csrankings_results)
        print(f"  CSRankings: {len(csrankings_results)} new professor(s) found\n")
    else:
        print("⏭  Skipping CSRankings (--no-csrankings or --founders-only)\n")

    # ── 2. Web search — professors (requires API credits) ─────────────────────
    if not args.founders_only and not at_limit() and use_ai:
        print("=" * 60)
        print("SOURCE 2: Web search — professors")
        print("=" * 60)
        school_chunks = [PROFESSOR_SCHOOLS[i:i+3] for i in range(0, len(PROFESSOR_SCHOOLS), 3)]
        for chunk in school_chunks:
            if at_limit():
                break
            schools_str = ", ".join(chunk)
            query = (
                f"Find 2-3 ML/AI professors at {schools_str} who work on {_US_PROFESSOR_FOCUS} "
                "Include their faculty page email address if listed on their profile page."
            )
            print(f"  Searching: {schools_str}")
            try:
                results = search_for_targets(client, query)
            except ApiCreditsExhausted as e:
                print(f"\n❌ API credits exhausted during professor search: {e}")
                break
            new = [r for r in results if r["name"].lower() not in skip]
            for r in new:
                skip.add(r["name"].lower())
            if new:
                append_to_csv(new)
            all_new.extend(new)
            print(f"  → {len(results)} found, {len(new)} new")
            time.sleep(1)

    elif not args.founders_only and not at_limit() and not use_ai:
        print("⏭  Skipping web search (--no-ai)\n")

    # ── 3. Web search — founders (requires API credits) ─────────────────────
    if not at_limit() and use_ai:
        print()
        print("=" * 60)
        print("SOURCE 3: Web search — startup founders")
        print("=" * 60)
        for query in FOUNDER_QUERIES:
            if at_limit():
                break
            print(f"  Searching founders...")
            try:
                results = search_for_targets(client, query)
            except ApiCreditsExhausted as e:
                print(f"\n❌ API credits exhausted during founder search: {e}")
                break
            new = [r for r in results if r["name"].lower() not in skip]
            for r in new:
                skip.add(r["name"].lower())
            if new:
                append_to_csv(new)
            all_new.extend(new)
            print(f"  → {len(results)} found, {len(new)} new")
            time.sleep(1)

    # ── Summary (rows already saved incrementally above) ─────────────────────
    print()
    print("=" * 60)
    if all_new:
        with_email    = [r for r in all_new if r.get("email", "").strip()]
        without_email = [r for r in all_new if not r.get("email", "").strip()]

        print(f"✅ {len(with_email)} added to targets.csv (have email — ready to draft):")
        for r in with_email:
            print(f"   + {r['name']} | {r['institution']} | {r['email']}")

        if without_email:
            print(f"\n📭 {len(without_email)} added to missing_emails.csv (no email found):")
            for r in without_email:
                print(f"   + {r['name']} | {r['institution']}")
    else:
        print("No new targets found.")

    # Full missing summary
    if Path(MISSING_CSV).exists():
        with open(MISSING_CSV) as f:
            all_missing = list(csv.DictReader(f))
        if all_missing:
            print(f"\n{'=' * 60}")
            print(f"📭 {len(all_missing)} total in missing_emails.csv:")
            for t in all_missing:
                print(f"   • {t['name']} — {t['institution']}")
                hint = t.get("notes", "")[:80]
                if hint:
                    print(f"     {hint}")
            print("\n👉 Fill in emails, then run runner.py.")

    print("\nDone.")


if __name__ == "__main__":
    main()
