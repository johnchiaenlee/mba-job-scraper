#!/usr/bin/env python3
"""
Weekly job-status checker.

For every row in the sheet where Status = "Open", ping the LinkedIn job URL.
If the job is no longer available, update Status → "Closed".

Signals that a job is closed:
  - HTTP 404
  - LinkedIn redirects away from /jobs/view/ (e.g. ?trk=expired_jd_redirect)
  - Response contains "No longer accepting applications"
  - Response contains "This job is no longer available"
  - Response contains "job has expired"

Pacing: one request every REQUEST_SLEEP seconds. A job LinkedIn rate-limits
(429/999) is moved to the end of the queue and tried once more; retrying the
same link right away keeps getting blocked. If LinkedIn blocks
MAX_LIMITED_IN_A_ROW jobs in a row, the run pauses COOLDOWN_MIN; after
MAX_COOLDOWNS pauses it saves what it has and fails.
Server errors (5xx, network) are retried. Jobs that still can't be checked
are "unknown" and left Open; the run fails if too many are unknown, so a
blocked run can't pass silently.

Long runs: only jobs posted in the last MAX_AGE_DAYS are checked, results are
saved every SAVE_EVERY checks, and the run stops cleanly after TIME_BUDGET_MIN
(GitHub kills jobs at 6h), so a slow week never loses what it already found.
"""

import json
import os
import re
import sys
import time
from collections import deque
from datetime import datetime, timedelta

import gspread
import requests
from google.oauth2.service_account import Credentials

# ── Config ────────────────────────────────────────────────────────────────────

SHEET_ID       = "1M5SaGYmAFZAbtxCYwDRz68jXddnBlcvuZNbhnSKFIg8"
SHEET_TAB      = "Sheet1"
REQUEST_SLEEP  = 20     # seconds between URL checks; at 3s LinkedIn blocked every other job
REQUEST_TIMEOUT = 10    # seconds
LIMITED_STATUSES = {429, 999}           # 999 = LinkedIn bot block
RETRY_STATUSES  = {500, 502, 503, 504}  # server errors: retried in place
MAX_RETRIES     = 2
RETRY_BACKOFF   = 30    # seconds, multiplied by attempt number
MAX_LIMITED_IN_A_ROW = 5  # this many blocks in a row → pause, then carry on
COOLDOWN_MIN    = 10      # length of that pause
MAX_COOLDOWNS   = 3       # still blocked after this many pauses → stop and fail
MAX_CHECKS      = int(os.environ.get("MAX_CHECKS") or 0)  # 0 = no limit (manual test runs set it)
MAX_UNKNOWN_PCT = 10    # fail the run if more than this % couldn't be checked
MAX_AGE_DAYS    = 90    # skip jobs posted longer ago than this (column H)
SAVE_EVERY      = 50    # write "Closed" results to the sheet every N checks
TIME_BUDGET_MIN = 300   # stop checking after 5h; GitHub cancels the job at 6h

CLOSED_PHRASES = [
    # LinkedIn
    "no longer accepting applications",
    "this job is no longer available",
    "job has expired",
    "this position has been filled",
    "application deadline has passed",
    # MBA-Exchange: "We regret the job is no more available."
    "the job is no more available",
]

# LinkedIn redirects removed jobs away from /jobs/view/XXX — originally to
# /jobs/search/?currentJobId=XXX, now to /jobs/<keyword>-jobs?trk=expired_jd_redirect
LINKEDIN_JOB_PATH = "/jobs/view/"
LINKEDIN_CLOSED_REDIRECTS = ["/jobs/search/", "trk=expired_jd_redirect"]

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "en-US,en;q=0.9",
}

# ── Helpers ───────────────────────────────────────────────────────────────────

def get_worksheet() -> gspread.Worksheet:
    creds = Credentials.from_service_account_info(
        json.loads(os.environ["GOOGLE_CREDENTIALS_JSON"]),
        scopes=[
            "https://spreadsheets.google.com/feeds",
            "https://www.googleapis.com/auth/drive",
        ],
    )
    gc = gspread.authorize(creds)
    return gc.open_by_key(SHEET_ID).worksheet(SHEET_TAB)


def check_status(url: str) -> tuple[str, str]:
    """
    Return (status, reason) for a job URL, where status is
    "closed", "open", "limited" (LinkedIn rate limit; the caller retries later)
    or "unknown" (couldn't get a usable response).

    Detection signals:
      1. HTTP 404
      2. LinkedIn redirect to a job-search page (job removed); any other
         redirect away from /jobs/view/ (e.g. sign-in wall) is "unknown"
      3. Page body contains known "closed" phrases
    """
    for attempt in range(MAX_RETRIES + 1):
        if attempt:
            time.sleep(RETRY_BACKOFF * attempt)
        try:
            resp = requests.get(url, headers=HEADERS, timeout=REQUEST_TIMEOUT,
                                allow_redirects=True)
        except Exception as e:
            reason = f"request failed ({e})"
            continue
        if resp.status_code in LIMITED_STATUSES:
            return "limited", f"HTTP {resp.status_code}"
        if resp.status_code in RETRY_STATUSES:
            reason = f"HTTP {resp.status_code}"
            continue
        break
    else:
        return "unknown", reason

    # Signal 1: 404
    if resp.status_code == 404:
        return "closed", "HTTP 404"

    # Signal 2: LinkedIn redirected away from the job page
    if LINKEDIN_JOB_PATH in url and LINKEDIN_JOB_PATH not in resp.url:
        if any(r in resp.url for r in LINKEDIN_CLOSED_REDIRECTS):
            return "closed", f"redirected → {resp.url[:80]}"
        return "unknown", f"unexpected redirect → {resp.url[:80]}"

    # Signal 3: Closed phrases in body
    body = resp.text.lower()
    for phrase in CLOSED_PHRASES:
        if phrase in body:
            return "closed", f'phrase: "{phrase}"'

    if resp.status_code != 200:
        return "unknown", f"HTTP {resp.status_code}"
    return "open", ""


def closed_updates_for(ws: gspread.Worksheet, urls: list) -> list[dict]:
    """
    Turn job URLs into "Closed" cell updates, looking up each URL's row right
    before writing. New jobs are inserted at the top of the sheet, so a row
    number read at the start of a long check can be stale by the time we write.
    """
    formulas = ws.get("B2:B5000", value_render_option="FORMULA")
    rows_of = {}
    for i, row in enumerate(formulas):
        m = re.search(r'HYPERLINK\("([^"]+)"', str(row[0])) if row else None
        if m:
            rows_of.setdefault(m.group(1), []).append(i + 2)
    return [{"range": f"E{r}", "values": [["Closed"]]} for u in urls for r in rows_of.get(u, [])]


# ── Main ──────────────────────────────────────────────────────────────────────

def main():
    print("\n=== Job Status Checker ===\n")

    ws = get_worksheet()
    started = time.monotonic()
    cutoff = datetime.now() - timedelta(days=MAX_AGE_DAYS)

    # Read columns B (URL formula), E (Status) and H (Posted), starting from row 2
    b_col = ws.get("B2:B5000", value_render_option="FORMULA")
    e_col = ws.get("E2:E5000")
    h_col = ws.get("H2:H5000")

    def cell_at(col, i):
        return str(col[i][0]).strip() if i < len(col) and col[i] else ""

    pending = []   # closed URLs not yet written to the sheet
    closed = skipped = unknown = too_old = 0
    stop_reason = ""

    def save():
        if pending:
            ws.batch_update(closed_updates_for(ws, pending))
            print(f"    ✓ Saved {len(pending)} Closed to the sheet")
            pending.clear()

    queue = deque()   # (sheet_row, url) of Open LinkedIn jobs to check, newest first
    for i, b_row in enumerate(b_col):
        sheet_row = i + 2  # 1-indexed; row 1 is header

        # Only check rows with Status = "Open"
        if cell_at(e_col, i) != "Open":
            continue

        # Skip old postings (rows without a readable date are still checked)
        try:
            if datetime.strptime(cell_at(h_col, i), "%m/%d/%Y") < cutoff:
                too_old += 1
                continue
        except ValueError:
            pass

        # Extract LinkedIn URL from HYPERLINK formula
        b_val = b_row[0] if b_row else ""
        m = re.search(r'HYPERLINK\("([^"]+)"', str(b_val))
        if not m:
            continue

        url = m.group(1)

        # MBA-Exchange URLs require login — handled by scraper_mbaexchange.py
        if "mba-exchange.com" in url:
            continue

        queue.append((sheet_row, url))

    print(f"Open jobs to check: {len(queue)} ({too_old} Open jobs posted > {MAX_AGE_DAYS} days ago skipped)\n")

    retried = set()
    requests_made = limited_in_a_row = cooldowns = 0
    while queue:
        if time.monotonic() - started > TIME_BUDGET_MIN * 60:
            stop_reason = f"time budget of {TIME_BUDGET_MIN} min reached"
            break
        if MAX_CHECKS and requests_made >= MAX_CHECKS:
            stop_reason = f"MAX_CHECKS={MAX_CHECKS} reached (test run)"
            break

        sheet_row, url = queue.popleft()
        print(f"  Checking row {sheet_row}: {url[:70]}...")
        requests_made += 1

        status, reason = check_status(url)
        limited_in_a_row = limited_in_a_row + 1 if status == "limited" else 0
        if status == "limited" and url not in retried:
            retried.add(url)
            queue.append((sheet_row, url))
            print(f"    → RATE-LIMITED ({reason}) — will retry at the end")
        elif status == "closed":
            pending.append(url)
            print(f"    → CLOSED ({reason})")
            closed += 1
        elif status in ("unknown", "limited"):
            print(f"    → UNKNOWN ({reason}) — left Open")
            unknown += 1
        else:
            print(f"    → Still open")
            skipped += 1

        if requests_made % SAVE_EVERY == 0:
            save()

        if limited_in_a_row >= MAX_LIMITED_IN_A_ROW:
            if cooldowns >= MAX_COOLDOWNS:
                stop_reason = (f"LinkedIn blocked {limited_in_a_row} checks in a row "
                               f"after {cooldowns} pauses")
                break
            cooldowns += 1
            limited_in_a_row = 0
            save()
            print(f"    … {MAX_LIMITED_IN_A_ROW} blocked in a row — pausing {COOLDOWN_MIN} min "
                  f"({cooldowns}/{MAX_COOLDOWNS})")
            time.sleep(COOLDOWN_MIN * 60)
            continue

        time.sleep(REQUEST_SLEEP)

    # Write whatever is left (rows looked up now, see closed_updates_for)
    save()
    checked = closed + skipped + unknown
    if closed:
        print(f"\n✓ Marked {closed} jobs as Closed (out of {checked} checked).")
    else:
        print(f"\nAll {checked} checked jobs are still open.")

    print(f"Summary: {checked} checked | {closed} closed | {skipped} open | {unknown} unknown"
          f" | {too_old} skipped (posted > {MAX_AGE_DAYS} days ago)")
    if stop_reason:
        print(f"::warning::Stopped early ({stop_reason}); {len(queue)} Open jobs not checked this run.")
    if stop_reason.startswith("LinkedIn blocked"):
        print("\n[error] LinkedIn is blocking this run. Results so far are saved. Failing run.")
        sys.exit(1)
    if checked and unknown * 100 / checked > MAX_UNKNOWN_PCT:
        print(f"\n[error] {unknown}/{checked} jobs couldn't be checked "
              f"(> {MAX_UNKNOWN_PCT}%) — likely rate-limited. Failing run.")
        sys.exit(1)

    print("\nDone.\n")


if __name__ == "__main__":
    main()
