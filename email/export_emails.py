#!/usr/bin/env python3
"""
Extract all email addresses from the CSV into a plain text file.
One email address per line, no other data.

Usage:
  python3 email/export_emails.py                        # reads data/foodyas_uk_restaurants.csv
  python3 email/export_emails.py --csv other.csv        # custom CSV
  python3 email/export_emails.py --out my_emails.txt    # custom output file
  python3 email/export_emails.py --filter-email gmail   # only matching addresses
  python3 email/export_emails.py --include-invalid      # keep addresses verify.py marked bad

Addresses that email/verify.py tagged "invalid" or "no_mx" are left out by
default. Re-run this after verifying to regenerate a clean list.
"""

import csv
import json
import sys
from pathlib import Path

PROJECT_ROOT = str(Path(__file__).resolve().parent.parent)
CSV_FILE = f"{PROJECT_ROOT}/data/foodyas_uk_restaurants.csv"
OUT_FILE = f"{PROJECT_ROOT}/data/emails.txt"
VERIFY_FILE = f"{PROJECT_ROOT}/data/email_verification.json"
BLOCK_STATUSES = {"invalid", "no_mx"}

args = sys.argv[1:]

csv_path     = CSV_FILE
out_path     = OUT_FILE
email_filter = None
include_invalid = "--include-invalid" in args

if "--csv" in args:
    idx = args.index("--csv")
    csv_path = args[idx + 1]

if "--out" in args:
    idx = args.index("--out")
    out_path = args[idx + 1]

if "--filter-email" in args:
    idx = args.index("--filter-email")
    email_filter = args[idx + 1].lower().strip()

if not Path(csv_path).exists():
    print(f"❌  CSV not found: {csv_path}")
    sys.exit(1)

with open(csv_path, encoding="utf-8-sig") as f:
    rows = list(csv.DictReader(f))

emails = [
    r["email"].strip().lower()
    for r in rows
    if r.get("email", "").strip()
    and (email_filter is None or email_filter in r["email"].strip().lower())
]

# Addresses verify.py marked bad
blocked = set()
if not include_invalid and Path(VERIFY_FILE).exists():
    with open(VERIFY_FILE, encoding="utf-8") as f:
        blocked = {
            em.strip().lower()
            for em, v in json.load(f).items()
            if v.get("status") in BLOCK_STATUSES
        }

# Deduplicate while preserving order
seen = set()
unique = []
excluded = 0
for e in emails:
    if e in seen:
        continue
    seen.add(e)
    if e in blocked:
        excluded += 1
        continue
    unique.append(e)

with open(out_path, "w", encoding="utf-8") as f:
    f.write("\n".join(unique) + "\n")

print(f"✅  {len(unique)} emails written to {out_path}")
if email_filter:
    print(f"   (filtered to addresses containing '{email_filter}')")
if excluded:
    print(f"   ({excluded} invalid / no_mx addresses left out — use --include-invalid to keep them)")