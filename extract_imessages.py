#!/usr/bin/env python3
"""
extract_imessages.py
--------------------
Reads ~/Library/Messages/chat.db (iMessage / SMS) and outputs a JSON file
ready for push_communications.py.

Also attempts to resolve contact names from the macOS Address Book
(~/Library/Application Support/AddressBook/Sources/*/AddressBook-v22.abcddb).
Requires Full Disk Access in System Settings → Privacy & Security → Full Disk Access.

Output fields (per message)
---------------------------
  source          : "imessage" | "sms"
  occurred_at     : ISO 8601 UTC string
  direction       : "sent" | "received"
  contact_id      : raw handle ID (phone number or email)
  contact_name    : resolved display name (may be None)
  chat_id         : chat_identifier from the chat table
  chat_name       : group chat display name (None for 1:1)
  is_group        : bool
  content         : message text (None if empty / attachment-only)
  has_attachment  : bool
  service         : "iMessage" | "SMS" | etc.
  raw_meta        : dict with rowid, guid, handle_id

Usage
-----
  python extract_imessages.py
  python extract_imessages.py --output my_messages.json
  python extract_imessages.py --since 2024-01-01
  python extract_imessages.py --dry-run       # print first 10 rows, no file
"""

import argparse
import glob
import json
import os
import re
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

# ── Apple epoch offset ───────────────────────────────────────────────────────
# iMessage stores timestamps as nanoseconds since 2001-01-01 00:00:00 UTC
APPLE_EPOCH_OFFSET = 978307200  # seconds between Unix epoch and Apple epoch
NS_PER_SEC = 1_000_000_000


def apple_ns_to_utc(ns: int) -> datetime | None:
    """Convert Apple nanosecond timestamp → UTC datetime. Returns None if 0."""
    if not ns:
        return None
    unix_sec = (ns / NS_PER_SEC) + APPLE_EPOCH_OFFSET
    return datetime.fromtimestamp(unix_sec, tz=timezone.utc)


# ── Address Book contact resolver ────────────────────────────────────────────

def build_contacts_map() -> dict[str, str]:
    """
    Returns a dict mapping normalised phone / email → display name.
    Searches all AddressBook SQLite sources under ~/Library/Application Support/AddressBook.
    Falls back to empty dict if not accessible.
    """
    ab_pattern = os.path.expanduser(
        "~/Library/Application Support/AddressBook/Sources/*/AddressBook-v22.abcddb"
    )
    db_paths = glob.glob(ab_pattern)
    if not db_paths:
        print("[contacts] No AddressBook databases found — names will be empty.", file=sys.stderr)
        return {}

    contacts: dict[str, str] = {}

    for db_path in db_paths:
        try:
            con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
            con.row_factory = sqlite3.Row
            cur = con.cursor()

            # Phone numbers
            cur.execute("""
                SELECT
                    r.ZFIRSTNAME, r.ZLASTNAME, r.ZORGANIZATION,
                    r.ZNICKNAME,
                    p.ZFULLNUMBER
                FROM ZABCDRECORD r
                JOIN ZABCDPHONENUMBER p ON p.ZOWNER = r.Z_PK
                WHERE p.ZFULLNUMBER IS NOT NULL
            """)
            for row in cur.fetchall():
                name = _display_name(row)
                raw = row["ZFULLNUMBER"]
                normalised = normalise_phone(raw)
                if name and normalised:
                    contacts[normalised] = name
                    contacts[raw] = name  # also store raw form
                    if len(normalised) >= 8:
                        contacts[normalised[-8:]] = name

            # Email addresses
            cur.execute("""
                SELECT
                    r.ZFIRSTNAME, r.ZLASTNAME, r.ZORGANIZATION,
                    r.ZNICKNAME,
                    e.ZADDRESS
                FROM ZABCDRECORD r
                JOIN ZABCDEMAILADDRESS e ON e.ZOWNER = r.Z_PK
                WHERE e.ZADDRESS IS NOT NULL
            """)
            for row in cur.fetchall():
                name = _display_name(row)
                email = (row["ZADDRESS"] or "").strip().lower()
                if name and email:
                    contacts[email] = name

            con.close()
        except Exception as e:
            print(f"[contacts] Could not read {db_path}: {e}", file=sys.stderr)

    print(f"[contacts] Loaded {len(contacts)} contact mappings.", file=sys.stderr)
    return contacts


def _display_name(row) -> str:
    """Build display name from address book row."""
    first = (row["ZFIRSTNAME"] or "").strip()
    last = (row["ZLASTNAME"] or "").strip()
    nick = (row["ZNICKNAME"] or "").strip()
    org = (row["ZORGANIZATION"] or "").strip()
    if first or last:
        return f"{first} {last}".strip()
    if nick:
        return nick
    return org


def normalise_phone(phone: str) -> str:
    """Strip non-digit characters for fuzzy matching."""
    return "".join(c for c in phone if c.isdigit())


def resolve_name(handle_id: str, contacts: dict[str, str]) -> str | None:
    """Try to find a contact name for a raw handle ID."""
    if not handle_id:
        return None
    # Try exact match first (emails / already-normalised)
    if handle_id in contacts:
        return contacts[handle_id]
    # Try normalised phone digits
    key = normalise_phone(handle_id)
    if key and key in contacts:
        return contacts[key]
    # Last-8 only — a full scan of every stored key per message was O(contacts ×
    # messages) and made companion's first chat.db-load take tens of seconds
    # (client timeout → BrokenPipe → retry → several GB of leftover arenas).
    if key and len(key) >= 8:
        return contacts.get(key[-8:])
    return None


# ── attributedBody parser ────────────────────────────────────────────────────

# Legacy streamtyped boundaries (matches imessage-database streamtyped::parse).
_STREAMTYPED_START = bytes([0x01, 0x2B])  # SOH + '+'
_STREAMTYPED_END = bytes([0x86, 0x84])


def _parse_streamtyped_legacy(blob: bytes) -> str | None:
    """
    Parse attributedBody blobs that use Apple's streamtyped NSArchiver layout.

    Received SMS and many iMessage rows store body text this way (no \\x01\\x94
    marker). Format: ... \\x01+ <payload> \\x86\\x84 ...
    """
    start_idx: int | None = None
    for idx in range(len(blob) - 1):
        if blob[idx : idx + 2] == _STREAMTYPED_START:
            start_idx = idx + 2
            break
    if start_idx is None:
        return None

    body = blob[start_idx:]
    end_idx: int | None = None
    for idx in range(1, len(body) - 1):
        if body[idx : idx + 2] == _STREAMTYPED_END:
            end_idx = idx
            break
    if end_idx is None:
        return None

    chunk = body[:end_idx]
    try:
        text = chunk.decode("utf-8")
        # Valid UTF-8: one prefix char before the real message (Rust drop_chars(1)).
        text = text[1:] if len(text) > 1 else text
    except UnicodeDecodeError:
        text = chunk.decode("utf-8", errors="replace")
        # Invalid UTF-8: three prefix chars (Rust drop_chars(3)).
        text = text[3:] if len(text) > 3 else text

    text = text.strip()
    return text or None


def _parse_typedstream_0194(blob: bytes) -> str | None:
    """
    Parse newer typedstream blobs after the \\x01\\x94 marker.

    After the marker:
      optional framing bytes, then '+' type indicator
      N  (compact integer: string byte-length)
      [N bytes of UTF-8 text]
    """
    pos = blob.find(b"\x01\x94")
    if pos == -1:
        return None

    offset = pos + 2

    # Some sent SMS blobs insert \\x84\\x01 between the marker and '+'.
    if offset + 1 < len(blob) and blob[offset : offset + 2] == b"\x84\x01":
        offset += 2

    if offset < len(blob) and blob[offset] == ord("+"):
        offset += 1

    if offset >= len(blob):
        return None

    b = blob[offset]
    if b < 0x80:
        length = b
        offset += 1
    elif b == 0x81:
        if offset + 3 > len(blob):
            return None
        length = int.from_bytes(blob[offset + 1 : offset + 3], "big")
        offset += 3
    elif b == 0x83:
        if offset + 5 > len(blob):
            return None
        length = int.from_bytes(blob[offset + 1 : offset + 5], "big")
        offset += 5
    else:
        return None

    if length == 0 or offset + length > len(blob):
        return None

    text = blob[offset : offset + length].decode("utf-8", errors="replace").strip()
    return text or None


def parse_attributed_body(blob: bytes | None) -> str | None:
    """
    Extract plain text from iMessage's attributedBody typedstream blob.

    Modern macOS stores the message body in attributedBody when `text` is empty.
    Tries the \\x01\\x94 typedstream layout first, then the legacy streamtyped
    parser (required for most received SMS).
    """
    if not blob:
        return None
    try:
        return _parse_typedstream_0194(blob) or _parse_streamtyped_legacy(blob)
    except Exception:
        return None


# ── iMessage database reader ─────────────────────────────────────────────────

def read_imessages(db_path: str, since_dt: datetime | None) -> list[dict]:
    """Read messages from chat.db, return list of raw row dicts."""
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row

    # Build handle cache: rowid → handle_id string (phone / email)
    handles: dict[int, str] = {}
    for row in con.execute("SELECT ROWID, id FROM handle"):
        handles[row["ROWID"]] = row["id"]

    # Build chat cache: chat rowid → (chat_identifier, display_name, service_name)
    chats: dict[int, dict] = {}
    for row in con.execute("SELECT ROWID, chat_identifier, display_name, service_name FROM chat"):
        chats[row["ROWID"]] = {
            "chat_identifier": row["chat_identifier"],
            "display_name": row["display_name"],
            "service_name": row["service_name"],
        }

    # Build chat participant count to detect group chats
    chat_participant_count: dict[int, int] = {}
    for row in con.execute(
        "SELECT chat_id, COUNT(DISTINCT handle_id) as cnt FROM chat_handle_join GROUP BY chat_id"
    ):
        chat_participant_count[row["chat_id"]] = row["cnt"]

    # Main message query
    since_ns = 0
    if since_dt:
        since_ns = int((since_dt.timestamp() - APPLE_EPOCH_OFFSET) * NS_PER_SEC)

    query = """
        SELECT
            m.ROWID,
            m.guid,
            m.text,
            m.attributedBody,
            m.service,
            m.handle_id,
            m.date,
            m.is_from_me,
            m.item_type,
            m.group_title,
            cmj.chat_id,
            (SELECT COUNT(*) FROM message_attachment_join a WHERE m.ROWID = a.message_id) as num_attachments
        FROM message m
        LEFT JOIN chat_message_join cmj ON m.ROWID = cmj.message_id
        WHERE m.date > ? AND m.item_type = 0
        ORDER BY m.date ASC
    """

    rows = []
    for row in con.execute(query, (since_ns,)):
        d = dict(row)
        # Drop the typedstream blob immediately: holding ~105k attributedBody
        # copies alongside the parsed records doubled the peak heap on every
        # chat.db reload (mtime bumps on each new iMessage).
        blob = d.pop("attributedBody", None)
        if not d.get("text") and blob:
            d["text"] = parse_attributed_body(blob)
        rows.append(d)

    con.close()
    print(f"[imessages] Read {len(rows)} messages from database.", file=sys.stderr)
    return rows, handles, chats, chat_participant_count


def transform_messages(
    rows: list[dict],
    handles: dict[int, str],
    chats: dict[int, dict],
    chat_participant_count: dict[int, int],
    contacts: dict[str, str],
) -> list[dict]:
    """Transform raw DB rows into communications records."""
    records = []

    for row in rows:
        ts = apple_ns_to_utc(row["date"])
        if ts is None:
            continue

        handle_id_raw = handles.get(row["handle_id"]) if row["handle_id"] else None
        chat_info = chats.get(row["chat_id"]) if row["chat_id"] else {}
        participant_count = chat_participant_count.get(row["chat_id"], 1) if row["chat_id"] else 1

        is_from_me = bool(row["is_from_me"])
        direction = "sent" if is_from_me else "received"

        # Source classification
        service = row["service"] or chat_info.get("service_name") or "iMessage"
        source = "sms" if service.upper() in ("SMS", "MMS") else "imessage"

        # For sent messages, handle_id is NULL; contact comes from chat_identifier
        if is_from_me and not handle_id_raw:
            chat_identifier = chat_info.get("chat_identifier", "")
            # For 1:1 chats, identifier IS the phone/email
            if participant_count <= 1 or not chat_identifier.startswith("chat"):
                handle_id_raw = chat_identifier

        contact_name = resolve_name(handle_id_raw, contacts) if handle_id_raw else None

        is_group = participant_count > 2 or bool(row.get("group_title")) or (
            chat_info.get("display_name") is not None
        )

        records.append({
            "source": source,
            "occurred_at": ts.isoformat(),
            "direction": direction,
            "contact_id": handle_id_raw,
            "contact_name": contact_name,
            "chat_id": chat_info.get("chat_identifier"),
            "chat_name": chat_info.get("display_name") or row.get("group_title"),
            "is_group": is_group,
            "content": row["text"] or parse_attributed_body(row.get("attributedBody")),
            "duration_sec": None,
            "has_attachment": row["num_attachments"] > 0,
            "service": service,
            "raw_meta": json.dumps({
                "rowid": row["ROWID"],
                "guid": row["guid"],
                "handle_id": row["handle_id"],
                "chat_rowid": row["chat_id"],
            }),
        })

    return records


# ── CLI ──────────────────────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(description="Extract iMessages/SMS to JSON")
    parser.add_argument("--db", default=os.path.expanduser("~/Library/Messages/chat.db"),
                        help="Path to chat.db (default: ~/Library/Messages/chat.db)")
    parser.add_argument("--output", default="communications_imessages.json",
                        help="Output JSON file")
    parser.add_argument("--since", metavar="YYYY-MM-DD",
                        help="Only extract messages after this date")
    parser.add_argument("--dry-run", action="store_true",
                        help="Print first 10 records, do not write file")
    args = parser.parse_args()

    if not os.path.exists(args.db):
        sys.exit(f"[error] chat.db not found at: {args.db}\n"
                 "Grant Full Disk Access to Terminal in System Settings → Privacy & Security.")

    since_dt = None
    if args.since:
        since_dt = datetime.fromisoformat(args.since).replace(tzinfo=timezone.utc)

    contacts = build_contacts_map()
    rows, handles, chats, participant_counts = read_imessages(args.db, since_dt)
    records = transform_messages(rows, handles, chats, participant_counts, contacts)

    if args.dry_run:
        print(json.dumps(records[:10], indent=2))
        print(f"\n[dry-run] Total records: {len(records)}")
        return

    out_path = Path(args.output)
    out_path.write_text(json.dumps(records, indent=2))
    print(f"[done] Wrote {len(records)} records → {out_path}")


if __name__ == "__main__":
    main()
