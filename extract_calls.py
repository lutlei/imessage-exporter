#!/usr/bin/env python3
"""
extract_calls.py
----------------
Reads ~/Library/Application Support/CallHistoryDB/CallHistory.storedata
(a CoreData SQLite database) and outputs a JSON file ready for
push_communications.py.

Also reuses the Address Book contact resolver from extract_imessages.py.

Requires Full Disk Access in System Settings → Privacy & Security.

Output fields (per call)
------------------------
  source          : "call" | "facetime_audio" | "facetime_video"
  occurred_at     : ISO 8601 UTC string
  direction       : "incoming" | "outgoing" | "missed"
  contact_id      : raw address (phone number)
  contact_name    : resolved display name (may be None)
  chat_id         : None (calls don't have chat threads)
  chat_name       : None
  is_group        : False
  content         : None (calls have no text)
  duration_sec    : call duration in seconds (0 for missed)
  has_attachment  : False
  service         : "Phone" | "FaceTime Audio" | "FaceTime Video"
  raw_meta        : dict with call_type, answered, originated

Call types (ZCALLTYPE bitmask)
------------------------------
  1   = Phone
  4   = FaceTime Video
  8   = FaceTime Audio
  16  = FaceTime Video (another encoding)

Usage
-----
  python extract_calls.py
  python extract_calls.py --output my_calls.json
  python extract_calls.py --since 2024-01-01
  python extract_calls.py --dry-run
"""

import argparse
import json
import os
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

# Import contact resolver from extract_imessages
from extract_imessages import build_contacts_map, resolve_name

# ── Apple Core Data epoch (seconds, not nanoseconds) ─────────────────────────
APPLE_EPOCH_OFFSET = 978307200  # seconds between Unix epoch and Apple epoch


def apple_sec_to_utc(sec: float) -> datetime | None:
    """Convert Apple Core Data second timestamp → UTC datetime."""
    if not sec:
        return None
    unix_sec = sec + APPLE_EPOCH_OFFSET
    return datetime.fromtimestamp(unix_sec, tz=timezone.utc)


# ── Call type classifier ─────────────────────────────────────────────────────

def classify_call(call_type: int) -> tuple[str, str]:
    """Returns (source, service) tuple from ZCALLTYPE value."""
    if call_type in (4, 16):
        return "facetime_video", "FaceTime Video"
    if call_type == 8:
        return "facetime_audio", "FaceTime Audio"
    return "call", "Phone"


# ── CallHistory reader ───────────────────────────────────────────────────────

DEFAULT_DB = os.path.expanduser(
    "~/Library/Application Support/CallHistoryDB/CallHistory.storedata"
)


def read_calls(db_path: str, since_dt: datetime | None) -> list[dict]:
    """Read call records from CallHistory.storedata."""
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row

    since_sec = 0.0
    if since_dt:
        since_sec = since_dt.timestamp() - APPLE_EPOCH_OFFSET

    query = """
        SELECT
            ZDATE,
            ZDURATION,
            ZADDRESS,
            ZANSWERED,
            ZORIGINATED,
            ZCALLTYPE,
            ZISO_COUNTRY_CODE
        FROM ZCALLRECORD
        WHERE ZDATE > ?
        ORDER BY ZDATE ASC
    """

    rows = []
    try:
        for row in con.execute(query, (since_sec,)):
            rows.append(dict(row))
    except sqlite3.OperationalError as e:
        sys.exit(f"[error] Could not query CallHistory.storedata: {e}\n"
                 "The database schema may differ. Try: sqlite3 {db_path} .schema")

    con.close()
    print(f"[calls] Read {len(rows)} call records from database.", file=sys.stderr)
    return rows


def transform_calls(rows: list[dict], contacts: dict[str, str]) -> list[dict]:
    """Transform raw call rows into communications records."""
    records = []

    for row in rows:
        ts = apple_sec_to_utc(row["ZDATE"])
        if ts is None:
            continue

        address = (row["ZADDRESS"] or "").strip()
        answered = bool(row["ZANSWERED"])
        originated = bool(row["ZORIGINATED"])
        duration = row["ZDURATION"] or 0.0
        call_type = row["ZCALLTYPE"] or 1

        # Direction: ZORIGINATED=1 means outgoing, 0 means incoming
        if originated:
            direction = "outgoing"
        elif answered:
            direction = "incoming"
        else:
            direction = "missed"

        source, service = classify_call(call_type)
        contact_name = resolve_name(address, contacts) if address else None

        records.append({
            "source": source,
            "occurred_at": ts.isoformat(),
            "direction": direction,
            "contact_id": address or None,
            "contact_name": contact_name,
            "chat_id": None,
            "chat_name": None,
            "is_group": False,
            "content": None,
            "duration_sec": int(duration),
            "has_attachment": False,
            "service": service,
            "raw_meta": json.dumps({
                "call_type": call_type,
                "answered": answered,
                "originated": originated,
                "country_code": row.get("ZISO_COUNTRY_CODE"),
            }),
        })

    return records


# ── CLI ──────────────────────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(description="Extract call history to JSON")
    parser.add_argument("--db", default=DEFAULT_DB,
                        help="Path to CallHistory.storedata")
    parser.add_argument("--output", default="communications_calls.json",
                        help="Output JSON file")
    parser.add_argument("--since", metavar="YYYY-MM-DD",
                        help="Only extract calls after this date")
    parser.add_argument("--dry-run", action="store_true",
                        help="Print first 10 records, do not write file")
    args = parser.parse_args()

    if not os.path.exists(args.db):
        sys.exit(f"[error] CallHistory.storedata not found at: {args.db}\n"
                 "Grant Full Disk Access to Terminal in System Settings → Privacy & Security.")

    since_dt = None
    if args.since:
        since_dt = datetime.fromisoformat(args.since).replace(tzinfo=timezone.utc)

    contacts = build_contacts_map()
    rows = read_calls(args.db, since_dt)
    records = transform_calls(rows, contacts)

    if args.dry_run:
        print(json.dumps(records[:10], indent=2))
        print(f"\n[dry-run] Total records: {len(records)}")
        return

    out_path = Path(args.output)
    out_path.write_text(json.dumps(records, indent=2))
    print(f"[done] Wrote {len(records)} records → {out_path}")


if __name__ == "__main__":
    main()
