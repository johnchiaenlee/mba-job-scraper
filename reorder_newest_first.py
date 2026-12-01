#!/usr/bin/env python3
"""
One-time reorder: flip the sheet so the most recently scraped job is on top.

The scrapers used to append new jobs at the bottom; they now insert at row 2.
This script reverses the existing rows once to match:
  1. Duplicates the tab as a backup ("Backup <date> (oldest first)")
  2. Reverses data rows 2..last (whole rows, every column, formulas included)
  3. Prints the first/last rows so the result can be checked in the run log

Refuses to run if the backup tab already exists or the sheet already looks
newest-first, so running it twice can't flip the order back.
"""

import json
import os
import re
import sys
from datetime import date, datetime

import gspread
from google.oauth2.service_account import Credentials

SHEET_ID  = "1M5SaGYmAFZAbtxCYwDRz68jXddnBlcvuZNbhnSKFIg8"
SHEET_TAB = "Sheet1"
HELPER_COL_INDEX = 13  # column N (unused) holds temporary sort keys


def get_worksheet() -> gspread.Worksheet:
    creds = Credentials.from_service_account_info(
        json.loads(os.environ["GOOGLE_CREDENTIALS_JSON"]),
        scopes=[
            "https://spreadsheets.google.com/feeds",
            "https://www.googleapis.com/auth/drive",
        ],
    )
    return gspread.authorize(creds).open_by_key(SHEET_ID).worksheet(SHEET_TAB)


def avg_posted(values: list) -> float:
    days = []
    for v in values:
        try:
            days.append(datetime.strptime(v, "%m/%d/%Y").toordinal())
        except ValueError:
            pass
    return sum(days) / len(days) if days else 0


def main() -> None:
    ws = get_worksheet()
    sh = ws.spreadsheet
    backup_name = f"Backup {date.today().isoformat()} (oldest first)"

    if any(w.title.startswith("Backup ") and "(oldest first)" in w.title for w in sh.worksheets()):
        sys.exit("[stop] A backup from a previous reorder exists — the sheet was already reordered.")

    last = max(len(ws.col_values(1)), len(ws.col_values(2)))
    n = last - 1
    if n < 2:
        sys.exit("[stop] Nothing to reorder.")
    if any(str(c).strip() for row in ws.get(f"N2:N{last}") for c in row):
        sys.exit("[stop] Helper column N is not empty.")

    posted = [r[0] if r else "" for r in ws.get(f"H2:H{last}")] + [""] * n
    posted = posted[:n]
    top, bottom = avg_posted(posted[:100]), avg_posted(posted[-100:])
    print(f"Data rows: {n} (rows 2–{last}); avg Posted top 100 vs bottom 100: "
          f"{date.fromordinal(int(top)) if top else '-'} vs {date.fromordinal(int(bottom)) if bottom else '-'}")
    if top and bottom and top > bottom:
        sys.exit("[stop] Sheet already looks newest-first.")

    # 1. Backup
    sh.duplicate_sheet(ws.id, insert_sheet_index=1, new_sheet_name=backup_name)
    print(f"✓ Backup tab created: '{backup_name}'")

    # 2. Reverse: number rows 1..n in column N, sort by it descending, clear it
    ws.update(values=[[i] for i in range(1, n + 1)], range_name=f"N2:N{last}")
    sh.batch_update({"requests": [
        {"sortRange": {
            "range": {"sheetId": ws.id, "startRowIndex": 1, "endRowIndex": last,
                      "startColumnIndex": 0, "endColumnIndex": HELPER_COL_INDEX + 1},
            "sortSpecs": [{"dimensionIndex": HELPER_COL_INDEX, "sortOrder": "DESCENDING"}],
        }},
        {"updateCells": {
            "range": {"sheetId": ws.id, "startRowIndex": 0, "endRowIndex": last,
                      "startColumnIndex": HELPER_COL_INDEX, "endColumnIndex": HELPER_COL_INDEX + 1},
            "fields": "userEnteredValue",
        }},
    ]})
    print(f"✓ Reversed {n} rows (newest scraped now on top)")

    # 3. Check
    for label, r in [("top", 2), ("top", 3), ("bottom", last - 1), ("bottom", last)]:
        a, h = ws.acell(f"A{r}").value, ws.acell(f"H{r}").value
        print(f"  {label} row {r}: {a} | posted {h}")
    formulas = ws.get(f"E{last}:I{last}", value_render_option="FORMULA")[0]
    refs = set(re.findall(r"[A-Z](\d+)", " ".join(str(f) for f in formulas if str(f).startswith("="))))
    print(f"  Formula row refs on bottom row {last}: {refs or 'none'}")
    if refs and refs != {str(last)}:
        sys.exit(f"[error] Formulas on row {last} point at other rows {refs} — restore from '{backup_name}'.")
    print("\nDone.\n")


if __name__ == "__main__":
    main()
