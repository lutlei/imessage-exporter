#!/usr/bin/env python3
"""
push_communications.py
----------------------
Creates the `communications` table in Supabase (if it doesn't exist) and
pushes records from a JSON file produced by extract_imessages.py or
extract_calls.py.

Safe to re-run: duplicate records (same source + occurred_at + contact_id +
chat_id) are skipped via ON CONFLICT DO NOTHING.

Usage
-----
  python push_communications.py --input communications_imessages.json
  python push_communications.py --input communications_calls.json
  python push_communications.py --input communications_imessages.json --dry-run
  python push_communications.py --input communications_imessages.json --create-table-only
"""

import argparse
import json
import os
import sys
from datetime import datetime, timezone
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
    sys.exit("DATABASE_URL not set in .env — copy it from the ukos-user-location-search project")


# ── DDL: create table and indexes ────────────────────────────────────────────

CREATE_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS public.communications (
    id            BIGSERIAL PRIMARY KEY,
    source        TEXT        NOT NULL,
    occurred_at   TIMESTAMPTZ NOT NULL,
    direction     TEXT,
    contact_id    TEXT,
    contact_name  TEXT,
    chat_id       TEXT,
    chat_name     TEXT,
    is_group      BOOLEAN     DEFAULT FALSE,
    content       TEXT,
    duration_sec  INTEGER,
    has_attachment BOOLEAN    DEFAULT FALSE,
    service       TEXT,
    raw_meta      JSONB,
    created_at    TIMESTAMPTZ DEFAULT now()
);

-- Deduplication index: same event should not be inserted twice
CREATE UNIQUE INDEX IF NOT EXISTS communications_dedup
    ON public.communications (source, occurred_at, COALESCE(contact_id, ''), COALESCE(chat_id, ''));

-- Query indexes
CREATE INDEX IF NOT EXISTS communications_occurred_at
    ON public.communications (occurred_at);
CREATE INDEX IF NOT EXISTS communications_contact_name
    ON public.communications (contact_name);
CREATE INDEX IF NOT EXISTS communications_source
    ON public.communications (source);
CREATE INDEX IF NOT EXISTS communications_direction
    ON public.communications (direction);
"""

# ── Upsert SQL ───────────────────────────────────────────────────────────────

INSERT_SQL = """
    INSERT INTO public.communications
        (source, occurred_at, direction, contact_id, contact_name,
         chat_id, chat_name, is_group, content, duration_sec,
         has_attachment, service, raw_meta)
    VALUES
        (%(source)s, %(occurred_at)s, %(direction)s, %(contact_id)s, %(contact_name)s,
         %(chat_id)s, %(chat_name)s, %(is_group)s, %(content)s, %(duration_sec)s,
         %(has_attachment)s, %(service)s, %(raw_meta)s::jsonb)
    ON CONFLICT (source, occurred_at, COALESCE(contact_id, ''), COALESCE(chat_id, ''))
    DO NOTHING
"""


def create_table(conn) -> None:
    with conn.cursor() as cur:
        cur.execute(CREATE_TABLE_SQL)
    conn.commit()
    print("[schema] communications table and indexes ensured.")


def push_records(conn, records: list[dict], dry_run: bool = False) -> tuple[int, int]:
    """Insert records. Returns (inserted, skipped)."""
    if dry_run:
        print(f"[dry-run] Would insert up to {len(records)} records.")
        print(json.dumps(records[:3], indent=2))
        return 0, 0

    inserted = 0
    skipped = 0
    batch_size = 500

    with conn.cursor() as cur:
        for i in range(0, len(records), batch_size):
            batch = records[i : i + batch_size]
            # Prepare rows — ensure raw_meta is a JSON string
            rows = []
            for r in batch:
                row = dict(r)
                if isinstance(row.get("raw_meta"), dict):
                    row["raw_meta"] = json.dumps(row["raw_meta"])
                rows.append(row)

            before = cur.rowcount if cur.rowcount >= 0 else 0
            psycopg2.extras.execute_batch(cur, INSERT_SQL, rows, page_size=batch_size)
            conn.commit()
            # psycopg2 doesn't easily give us skipped count, so we approximate
            inserted += len(batch)
            print(f"  pushed batch {i // batch_size + 1} ({len(batch)} rows)…")

    return inserted, skipped


def load_records(path: str) -> list[dict]:
    data = json.loads(Path(path).read_text())
    if not isinstance(data, list):
        sys.exit(f"[error] Expected a JSON array in {path}")
    return data


# ── Stats ─────────────────────────────────────────────────────────────────────

def print_stats(conn) -> None:
    with conn.cursor() as cur:
        cur.execute("""
            SELECT source, direction, COUNT(*) as cnt
            FROM public.communications
            GROUP BY source, direction
            ORDER BY source, direction
        """)
        rows = cur.fetchall()

    print("\n── Communications table summary ──────────────────────────")
    for source, direction, cnt in rows:
        print(f"  {source:<20} {direction:<12} {cnt:>8,}")
    print()


# ── CLI ──────────────────────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(description="Push communications JSON to Supabase")
    parser.add_argument("--input", required=False,
                        help="JSON file to push (from extract_imessages.py or extract_calls.py)")
    parser.add_argument("--dry-run", action="store_true",
                        help="Show what would be inserted, do not write")
    parser.add_argument("--create-table-only", action="store_true",
                        help="Only create/ensure the table schema, do not push data")
    parser.add_argument("--stats", action="store_true",
                        help="Print table summary after pushing")
    args = parser.parse_args()

    if not args.create_table_only and not args.input:
        parser.error("--input is required unless --create-table-only is set")

    conn = psycopg2.connect(DATABASE_URL)

    create_table(conn)

    if args.create_table_only:
        print("[done] Table schema created/verified.")
        conn.close()
        return

    records = load_records(args.input)
    print(f"[push] Loaded {len(records)} records from {args.input}")

    inserted, _ = push_records(conn, records, dry_run=args.dry_run)

    if not args.dry_run:
        print(f"[done] Pushed {inserted} records.")

    if args.stats and not args.dry_run:
        print_stats(conn)

    conn.close()


if __name__ == "__main__":
    main()
