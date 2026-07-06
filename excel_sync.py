"""
excel_sync.py — two-way sync between CSV files and outreach_tracker.xlsx

EXPORT (CSVs → Excel):
  Builds a formatted Excel workbook with 4 sheets:
    • Tracker      — all people, all statuses, color-coded by stage
    • Queue        — targets.csv (ready to draft)
    • Missing      — missing_emails.csv (need email)
    • Drafted      — drafted.csv (full history + sent/replied/follow-up)

IMPORT (Excel → CSVs):
  Reads the Drafted sheet back and syncs any manual edits
  (sent, replied, followed_up columns) into drafted.csv.
  This is what lets you update statuses in Excel and have runner.py pick them up.

Usage:
  python3 excel_sync.py           # export CSVs → Excel
  python3 excel_sync.py --import  # import Excel edits → drafted.csv

Runner.py calls both automatically on every run.
"""

import argparse
import csv
from datetime import date, datetime
from pathlib import Path

try:
    import openpyxl
    from openpyxl.styles import (
        PatternFill, Font, Alignment, Border, Side
    )
    from openpyxl.utils import get_column_letter
    HAS_OPENPYXL = True
except ImportError:
    HAS_OPENPYXL = False

TARGETS_CSV  = "targets.csv"
DRAFTED_CSV  = "drafted.csv"
MISSING_CSV  = "missing_emails.csv"
EXCEL_FILE   = "outreach_tracker.xlsx"

DRAFTED_FIELDS = [
    "name", "role", "institution", "research_area", "email", "notes",
    "drafted_date", "subject", "draft_id", "sent", "replied",
    "followed_up", "follow_up_date",
]
TARGETS_FIELDS = ["name", "role", "institution", "research_area", "email", "notes"]

# ── Colours ────────────────────────────────────────────────────────────────
HEADER_FILL   = PatternFill("solid", fgColor="1F4E79")   # dark blue
REPLIED_FILL  = PatternFill("solid", fgColor="C6EFCE")   # green
SENT_FILL     = PatternFill("solid", fgColor="FFEB9C")   # yellow
DRAFT_FILL    = PatternFill("solid", fgColor="DDEBF7")   # light blue
MISSING_FILL  = PatternFill("solid", fgColor="FCE4D6")   # peach
QUEUE_FILL    = PatternFill("solid", fgColor="F2F2F2")   # light grey
HEADER_FONT   = Font(bold=True, color="FFFFFF", size=11)
BODY_FONT     = Font(size=10)
CENTER        = Alignment(horizontal="center", vertical="center", wrap_text=True)
LEFT          = Alignment(horizontal="left",   vertical="center", wrap_text=True)


def thin_border():
    s = Side(style="thin", color="BFBFBF")
    return Border(left=s, right=s, top=s, bottom=s)


# ── CSV helpers ────────────────────────────────────────────────────────────

def read_csv(path: str) -> list[dict]:
    p = Path(path)
    if not p.exists():
        return []
    with open(p, newline="") as f:
        return list(csv.DictReader(f))


def write_csv(path: str, rows: list[dict], fields: list[str]):
    with open(path, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fields)
        w.writeheader()
        for row in rows:
            w.writerow({k: row.get(k, "") for k in fields})


# ── Priority label ─────────────────────────────────────────────────────────

def days_since(date_str: str) -> int:
    try:
        return (date.today() - datetime.strptime(date_str, "%Y-%m-%d").date()).days
    except Exception:
        return 0


def priority_label(row: dict) -> str:
    sent      = row.get("sent", "").lower() in ("yes", "y")
    replied   = row.get("replied", "").lower() in ("yes", "y")
    followed  = row.get("followed_up", "").lower() in ("yes", "y")
    drafted_d = row.get("drafted_date", "")
    elapsed   = days_since(drafted_d) if drafted_d else 0

    if replied:
        return "✅ Replied"
    if followed:
        return "↩️ Followed Up"
    if sent and elapsed >= 7:
        return "🔴 Overdue Follow-Up"
    if sent and elapsed >= 5:
        return "🟡 Follow-Up Ready"
    if sent:
        return "📤 Sent — Awaiting Reply"
    return "📝 Draft — Not Sent Yet"


def priority_fill(label: str) -> PatternFill:
    if "Replied"      in label: return REPLIED_FILL
    if "Overdue"      in label: return PatternFill("solid", fgColor="FFC7CE")  # red
    if "Follow-Up Ready" in label: return PatternFill("solid", fgColor="FFEB9C")
    if "Followed"     in label: return PatternFill("solid", fgColor="E2EFDA")
    if "Sent"         in label: return SENT_FILL
    return DRAFT_FILL


# ── Sheet builder ──────────────────────────────────────────────────────────

def style_header_row(ws, col_count: int):
    for col in range(1, col_count + 1):
        cell = ws.cell(row=1, column=col)
        cell.fill   = HEADER_FILL
        cell.font   = HEADER_FONT
        cell.alignment = CENTER
        cell.border = thin_border()


def auto_width(ws):
    for col in ws.columns:
        max_len = 0
        col_letter = get_column_letter(col[0].column)
        for cell in col:
            try:
                max_len = max(max_len, len(str(cell.value or "")))
            except Exception:
                pass
        ws.column_dimensions[col_letter].width = min(max_len + 4, 50)


def write_sheet_tracker(wb, drafted: list[dict], targets: list[dict], missing: list[dict]):
    ws = wb.create_sheet("📊 Tracker", 0)
    headers = [
        "Priority", "Name", "Institution", "Email",
        "Subject", "Drafted", "Sent?", "Replied?",
        "Followed Up?", "Follow-Up Date", "Notes",
    ]
    ws.append(headers)
    style_header_row(ws, len(headers))
    ws.row_dimensions[1].height = 20

    # Drafted people
    for row in drafted:
        label = priority_label(row)
        ws.append([
            label,
            row.get("name", ""),
            row.get("institution", ""),
            row.get("email", ""),
            row.get("subject", ""),
            row.get("drafted_date", ""),
            row.get("sent", ""),
            row.get("replied", ""),
            row.get("followed_up", ""),
            row.get("follow_up_date", ""),
            row.get("notes", ""),
        ])
        fill = priority_fill(label)
        for col in range(1, len(headers) + 1):
            cell = ws.cell(row=ws.max_row, column=col)
            cell.fill      = fill
            cell.font      = BODY_FONT
            cell.alignment = LEFT
            cell.border    = thin_border()

    # Queued
    for row in targets:
        ws.append([
            "⏳ Queued",
            row.get("name", ""),
            row.get("institution", ""),
            row.get("email", ""),
            "", "", "", "", "", "",
            row.get("notes", ""),
        ])
        for col in range(1, len(headers) + 1):
            cell = ws.cell(row=ws.max_row, column=col)
            cell.fill      = QUEUE_FILL
            cell.font      = BODY_FONT
            cell.alignment = LEFT
            cell.border    = thin_border()

    # Missing email
    for row in missing:
        ws.append([
            "📭 Missing Email",
            row.get("name", ""),
            row.get("institution", ""),
            "",
            "", "", "", "", "", "",
            row.get("notes", ""),
        ])
        for col in range(1, len(headers) + 1):
            cell = ws.cell(row=ws.max_row, column=col)
            cell.fill      = MISSING_FILL
            cell.font      = BODY_FONT
            cell.alignment = LEFT
            cell.border    = thin_border()

    # Freeze header
    ws.freeze_panes = "A2"
    auto_width(ws)


def write_sheet_drafted(wb, drafted: list[dict]):
    ws = wb.create_sheet("✉️ Drafted")
    headers = DRAFTED_FIELDS + ["priority"]
    ws.append(headers)
    style_header_row(ws, len(headers))

    for row in drafted:
        label = priority_label(row)
        ws.append([row.get(k, "") for k in DRAFTED_FIELDS] + [label])
        fill = priority_fill(label)
        for col in range(1, len(headers) + 1):
            cell = ws.cell(row=ws.max_row, column=col)
            cell.fill      = fill
            cell.font      = BODY_FONT
            cell.alignment = LEFT
            cell.border    = thin_border()

    ws.freeze_panes = "A2"
    auto_width(ws)


def write_sheet_queue(wb, targets: list[dict]):
    ws = wb.create_sheet("📋 Queue")
    ws.append(TARGETS_FIELDS)
    style_header_row(ws, len(TARGETS_FIELDS))
    for row in targets:
        ws.append([row.get(k, "") for k in TARGETS_FIELDS])
        for col in range(1, len(TARGETS_FIELDS) + 1):
            cell = ws.cell(row=ws.max_row, column=col)
            cell.fill      = QUEUE_FILL
            cell.font      = BODY_FONT
            cell.alignment = LEFT
            cell.border    = thin_border()
    ws.freeze_panes = "A2"
    auto_width(ws)


def write_sheet_missing(wb, missing: list[dict]):
    ws = wb.create_sheet("📭 Missing Emails")
    ws.append(TARGETS_FIELDS)
    style_header_row(ws, len(TARGETS_FIELDS))
    for row in missing:
        ws.append([row.get(k, "") for k in TARGETS_FIELDS])
        for col in range(1, len(TARGETS_FIELDS) + 1):
            cell = ws.cell(row=ws.max_row, column=col)
            cell.fill      = MISSING_FILL
            cell.font      = BODY_FONT
            cell.alignment = LEFT
            cell.border    = thin_border()
    ws.freeze_panes = "A2"
    auto_width(ws)


def write_sheet_legend(wb):
    ws = wb.create_sheet("🗂 Legend")
    entries = [
        ("Color",        "Meaning"),
        ("Green",        "✅ Replied — they wrote back"),
        ("Yellow",       "📤 Sent — waiting for reply"),
        ("Orange/Red",   "🔴 Overdue — 7+ days, no reply, no follow-up"),
        ("Light yellow", "🟡 Follow-Up Ready — 5+ days, send a follow-up"),
        ("Light blue",   "📝 Draft created — not sent yet"),
        ("Light grey",   "⏳ Queued — not yet drafted"),
        ("Peach",        "📭 Missing email — can't draft yet"),
        ("",             ""),
        ("How to update status:", ""),
        ("sent",         "Type 'yes' in Sent? (Tracker) or sent (Drafted) after sending"),
        ("replied",      "Type 'yes' in Replied? / replied if they reply"),
        ("followed_up",  "Filled automatically when follow-up draft is created"),
        ("",             ""),
        ("To sync back to CSVs:", "Close Excel, then run: python3 runner.py --sync"),
        ("Or import only:",       "python3 excel_sync.py --import"),
        ("Runner auto-syncs:",    "python3 runner.py imports Excel + checks Gmail + refreshes Excel"),
    ]
    ws.column_dimensions["A"].width = 30
    ws.column_dimensions["B"].width = 55
    for i, (a, b) in enumerate(entries, 1):
        ws.cell(row=i, column=1, value=a).font = Font(bold=bool(a and not b.startswith("Type")), size=10)
        ws.cell(row=i, column=2, value=b).font = Font(size=10)


# ── Export ─────────────────────────────────────────────────────────────────

def export_to_excel():
    if not HAS_OPENPYXL:
        print("⚠️  openpyxl not installed. Run: pip install openpyxl")
        return

    drafted = read_csv(DRAFTED_CSV)
    targets = read_csv(TARGETS_CSV)
    missing = read_csv(MISSING_CSV)

    wb = openpyxl.Workbook()
    wb.remove(wb.active)  # remove default sheet

    write_sheet_tracker(wb, drafted, targets, missing)
    write_sheet_drafted(wb, drafted)
    write_sheet_queue(wb, targets)
    write_sheet_missing(wb, missing)
    write_sheet_legend(wb)

    wb.save(EXCEL_FILE)
    total = len(drafted) + len(targets) + len(missing)
    print(f"📊 Excel workbook saved: {EXCEL_FILE} ({total} people across 5 sheets)")


SYNC_COLS = ["sent", "replied", "followed_up", "follow_up_date"]

HEADER_ALIASES = {
    "name": "name",
    "sent": "sent",
    "replied": "replied",
    "followed up": "followed_up",
    "follow up date": "follow_up_date",
}


def normalize_header(h: str) -> str:
    key = " ".join(
        h.strip().lower().rstrip("?").replace("_", " ").replace("-", " ").split()
    )
    return HEADER_ALIASES.get(key, key.replace(" ", "_"))


def read_status_edits(wb) -> dict[str, dict]:
    """Read sent/replied edits from Drafted and Tracker sheets (Tracker wins on conflict)."""
    excel_data: dict[str, dict] = {}

    for sheet_name in wb.sheetnames:
        if not any(tag in sheet_name.lower() for tag in ("drafted", "tracker")):
            continue
        ws = wb[sheet_name]
        rows_iter = iter(ws.rows)
        try:
            header = [normalize_header(str(cell.value or "")) for cell in next(rows_iter)]
        except StopIteration:
            continue

        for row in rows_iter:
            values = [str(cell.value or "").strip() for cell in row]
            if not any(values):
                continue
            row_dict = dict(zip(header, values))
            name = row_dict.get("name", "").strip().lower()
            if not name or name in ("name",):
                continue
            excel_data[name] = {k: row_dict.get(k, "") for k in SYNC_COLS if k in row_dict}

    return excel_data


def import_from_excel():
    """
    Read Drafted + Tracker sheets and sync manual edits back to drafted.csv.
    Only syncs: sent, replied, followed_up, follow_up_date columns.
    Edits on the Tracker sheet (Sent? / Replied? columns) are supported.
    """
    if not HAS_OPENPYXL:
        print("⚠️  openpyxl not installed. Run: pip install openpyxl")
        return False

    if not Path(EXCEL_FILE).exists():
        return False

    try:
        wb = openpyxl.load_workbook(EXCEL_FILE, read_only=True, data_only=True)
    except PermissionError:
        print(f"⚠️  Could not open {EXCEL_FILE} — close it in Excel first, then re-run.")
        return False
    except Exception as e:
        print(f"⚠️  Could not open {EXCEL_FILE}: {e}")
        return False

    excel_data = read_status_edits(wb)
    if not excel_data:
        return False

    drafted = read_csv(DRAFTED_CSV)
    changed = 0

    for row in drafted:
        name = row.get("name", "").strip().lower()
        if name not in excel_data:
            continue
        excel_row = excel_data[name]
        for col in SYNC_COLS:
            excel_val = excel_row.get(col, "").strip().lower()
            csv_val   = row.get(col, "").strip().lower()
            if excel_val and excel_val != csv_val:
                row[col] = excel_row.get(col, "").strip()
                changed += 1

    if changed:
        write_csv(DRAFTED_CSV, drafted, DRAFTED_FIELDS)
        print(f"📥 Imported {changed} update(s) from Excel → drafted.csv")
        return True
    return False


# ── CLI ────────────────────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--import", dest="do_import", action="store_true",
                        help="Import Excel edits back into drafted.csv")
    args = parser.parse_args()

    if args.do_import:
        import_from_excel()
    else:
        export_to_excel()


if __name__ == "__main__":
    main()
