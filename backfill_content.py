#!/usr/bin/env python3
"""
backfill_content.py
-------------------
Finds communications rows with NULL content (imessage/sms) and fills them in
by re-reading the attributedBody blob from the local chat.db.

This is needed for messages imported before extract_imessages.py gained
attributedBody parsing. The raw_meta JSONB column stores the original chat.db
ROWID, so we can look each message up without re-running the full extraction.

Usage
-----
  python backfill_content.py --dry-run              # show stats, no writes
  python backfill_content.py                        # update NULL rows in batches of 200
  python backfill_content.py --force                # also overwrite garbled rows (NSDictionary garbage)
  python backfill_content.py --force --dry-run      # count garbled rows without writing
  python backfill_content.py --limit 1000           # cap rows updated
"""

import argparse
import json
import os
import re
import sqlite3
import sys
from pathlib import Path

# ── Load .env ──────────────────────────────────────────────────────────────────
_env = Path(__file__).parent / ".env"
if _env.exists():
    for line in _env.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, _, v = line.partition("=")
            os.environ.setdefault(k.strip(), v.strip())

try:
    import psycopg2
    import psycopg2.extras
except ImportError:
    sys.exit("psycopg2-binary not found. Run: uv sync")

DATABASE_URL = os.environ.get("DATABASE_URL")
if not DATABASE_URL:
    sys.exit("DATABASE_URL not set in .env")

CHAT_DB = os.path.expanduser("~/Library/Messages/chat.db")


# ── attributedBody parser (shared with extract_imessages.py) ─────────────────

from extract_imessages import parse_attributed_body  # noqa: E402


def load_attributed_bodies(db_path: str, rowids: list[int]) -> dict[int, bytes | None]:
    """Fetch attributedBody blobs for the given ROWIDs from chat.db."""
    if not rowids:
        return {}
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    placeholders = ",".join("?" * len(rowids))
    result: dict[int, bytes | None] = {}
    for row in con.execute(
        f"SELECT ROWID, attributedBody FROM message WHERE ROWID IN ({placeholders})",
        rowids,
    ):
        result[row[0]] = row[1]
    con.close()
    return result


def main():
    parser = argparse.ArgumentParser(description="Backfill NULL content from attributedBody")
    parser.add_argument("--db", default=CHAT_DB, help="Path to chat.db")
    parser.add_argument("--dry-run", action="store_true", help="Show what would change, no writes")
    parser.add_argument("--limit", type=int, default=0, help="Max rows to update (0 = unlimited)")
    parser.add_argument("--batch-size", type=int, default=200, help="Rows per batch (default 200)")
    parser.add_argument("--force", action="store_true",
                        help="Also overwrite rows where content contains garbled attributedBody garbage")
    args = parser.parse_args()

    if not os.path.exists(args.db):
        sys.exit(f"[error] chat.db not found at: {args.db}")

    conn = psycopg2.connect(DATABASE_URL)

    # ── Content filter: NULL only, or NULL + garbled rows ────────────────────
    # Garbled rows from a previous bad parse contain NSObjective-C class names.
    # --force catches those too so they can be re-written with the correct parser.
    if args.force:
        content_filter = (
            "(content IS NULL OR content LIKE '%NSDictionary%' OR content LIKE '%NSValue%')"
        )
    else:
        content_filter = "content IS NULL"

    # ── Count affected rows ───────────────────────────────────────────────────
    with conn.cursor() as cur:
        cur.execute(
            f"SELECT COUNT(*) FROM public.communications "
            f"WHERE {content_filter} AND source IN ('imessage', 'sms') "
            f"AND raw_meta IS NOT NULL"
        )
        total_null = cur.fetchone()[0]

    label = "NULL or garbled" if args.force else "NULL"
    print(f"[info] {total_null} rows with {label} content in communications table.")

    if total_null == 0:
        print("[done] Nothing to backfill.")
        conn.close()
        return

    if args.dry_run:
        print("[dry-run] Would attempt to fill these rows. Re-run without --dry-run to apply.")
        conn.close()
        return

    # ── Fetch rows to backfill ────────────────────────────────────────────────
    limit_clause = f"LIMIT {args.limit}" if args.limit > 0 else ""
    with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
        cur.execute(
            f"SELECT id, raw_meta FROM public.communications "
            f"WHERE {content_filter} AND source IN ('imessage', 'sms') "
            f"AND raw_meta IS NOT NULL "
            f"ORDER BY id "
            f"{limit_clause}"
        )
        rows = cur.fetchall()

    print(f"[info] Processing {len(rows)} rows…")

    updated = 0
    skipped = 0

    for batch_start in range(0, len(rows), args.batch_size):
        batch = rows[batch_start:batch_start + args.batch_size]

        # Map comm_id → chat.db rowid
        id_to_rowid: dict[int, int] = {}
        for row in batch:
            meta = row["raw_meta"]
            if isinstance(meta, str):
                try:
                    meta = json.loads(meta)
                except Exception:
                    continue
            rowid = meta.get("rowid")
            if rowid is not None:
                id_to_rowid[row["id"]] = int(rowid)

        if not id_to_rowid:
            skipped += len(batch)
            continue

        # Fetch attributedBody from chat.db
        bodies = load_attributed_bodies(args.db, list(id_to_rowid.values()))

        # Parse and collect updates
        updates: list[tuple[str, int]] = []  # (content, comm_id)
        for comm_id, rowid in id_to_rowid.items():
            blob = bodies.get(rowid)
            text = parse_attributed_body(blob)
            if text:
                updates.append((text, comm_id))
            else:
                skipped += 1

        if updates:
            with conn.cursor() as cur:
                psycopg2.extras.execute_batch(
                    cur,
                    "UPDATE public.communications SET content = %s WHERE id = %s",
                    updates,
                )
            conn.commit()
            updated += len(updates)

        print(
            f"  batch {batch_start // args.batch_size + 1}: "
            f"{len(updates)} updated, {len(batch) - len(updates)} skipped"
        )

    conn.close()
    print(f"[done] Updated {updated} rows, skipped {skipped} (no attributedBody text).")


if __name__ == "__main__":
    main()
