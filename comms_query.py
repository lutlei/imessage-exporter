#!/usr/bin/env python3
"""
comms_query.py
--------------
AI-agent tool for querying the communications timeline stored in Supabase.
Connects via DATABASE_URL (direct Postgres, bypasses RLS).

Query modes
-----------
  --date 2025-03-15
      All communications on that calendar date (UTC).

  --date 2025-03-15 --nearest-time
      The closest-in-time logged communication to that date.

  --from 2025-01-01 --to 2025-03-31
      All communications in a date range (inclusive).

  --contact "John"
      Search by contact name (case-insensitive partial match).

  --contact-id "+4791234567"
      Exact match on raw contact ID (phone / email).

  --source imessage|sms|call|facetime_audio|facetime_video
      Filter by source type.

  --direction sent|received|incoming|outgoing|missed
      Filter by direction.

  --search "keyword"
      Full-text search in message content.

  --chat-id "chat123"
      Fetch all messages in a specific conversation thread.

  --stats
      Summary of all communications by source and direction.

Output
------
  Default: human-readable summary lines.
  --json:  machine-readable JSON array.
  --limit N (default 20)

Usage examples
--------------
  python comms_query.py --date 2025-03-15
  python comms_query.py --date 2025-03-15 --json
  python comms_query.py --contact "Pål" --from 2024-06-01 --to 2024-06-30
  python comms_query.py --source call --direction missed
  python comms_query.py --search "meeting"
  python comms_query.py --stats
"""

import argparse
import json
import os
import sys
from datetime import datetime, timezone, timedelta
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


def get_conn():
    return psycopg2.connect(DATABASE_URL, cursor_factory=psycopg2.extras.RealDictCursor)


# ── Query builders ────────────────────────────────────────────────────────────

def query_by_date(conn, date_str: str, nearest_time: bool, limit: int) -> list[dict]:
    target = datetime.fromisoformat(date_str).replace(tzinfo=timezone.utc)

    if not nearest_time:
        day_start = target.replace(hour=0, minute=0, second=0)
        day_end = target.replace(hour=23, minute=59, second=59)
        with conn.cursor() as cur:
            cur.execute("""
                SELECT *, ABS(EXTRACT(EPOCH FROM (occurred_at - %s))) as time_delta_sec
                FROM public.communications
                WHERE occurred_at BETWEEN %s AND %s
                ORDER BY occurred_at
                LIMIT %s
            """, (target, day_start, day_end, limit))
            return cur.fetchall()
    else:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT *,
                    ABS(EXTRACT(EPOCH FROM (occurred_at - %s))) as time_delta_sec
                FROM public.communications
                ORDER BY ABS(EXTRACT(EPOCH FROM (occurred_at - %s)))
                LIMIT %s
            """, (target, target, limit))
            return cur.fetchall()


def query_range(conn, from_str: str, to_str: str, filters: dict, limit: int) -> list[dict]:
    from_dt = datetime.fromisoformat(from_str).replace(tzinfo=timezone.utc)
    to_dt = datetime.fromisoformat(to_str).replace(tzinfo=timezone.utc).replace(
        hour=23, minute=59, second=59
    )

    clauses = ["occurred_at BETWEEN %s AND %s"]
    params = [from_dt, to_dt]

    clauses, params = apply_filters(clauses, params, filters)

    with conn.cursor() as cur:
        cur.execute(
            f"SELECT * FROM public.communications WHERE {' AND '.join(clauses)} "
            f"ORDER BY occurred_at LIMIT %s",
            params + [limit],
        )
        return cur.fetchall()


def query_contact(conn, name: str, filters: dict, limit: int) -> list[dict]:
    clauses = ["contact_name ILIKE %s"]
    params = [f"%{name}%"]
    clauses, params = apply_filters(clauses, params, filters)

    with conn.cursor() as cur:
        cur.execute(
            f"SELECT * FROM public.communications WHERE {' AND '.join(clauses)} "
            f"ORDER BY occurred_at DESC LIMIT %s",
            params + [limit],
        )
        return cur.fetchall()


def query_contact_id(conn, contact_id: str, filters: dict, limit: int) -> list[dict]:
    clauses = ["contact_id = %s"]
    params = [contact_id]
    clauses, params = apply_filters(clauses, params, filters)

    with conn.cursor() as cur:
        cur.execute(
            f"SELECT * FROM public.communications WHERE {' AND '.join(clauses)} "
            f"ORDER BY occurred_at DESC LIMIT %s",
            params + [limit],
        )
        return cur.fetchall()


def query_search(conn, keyword: str, filters: dict, limit: int) -> list[dict]:
    clauses = ["content ILIKE %s"]
    params = [f"%{keyword}%"]
    clauses, params = apply_filters(clauses, params, filters)

    with conn.cursor() as cur:
        cur.execute(
            f"SELECT * FROM public.communications WHERE {' AND '.join(clauses)} "
            f"ORDER BY occurred_at DESC LIMIT %s",
            params + [limit],
        )
        return cur.fetchall()


def query_chat(conn, chat_id: str, limit: int) -> list[dict]:
    with conn.cursor() as cur:
        cur.execute(
            "SELECT * FROM public.communications WHERE chat_id = %s "
            "ORDER BY occurred_at LIMIT %s",
            (chat_id, limit),
        )
        return cur.fetchall()


def apply_filters(clauses: list, params: list, filters: dict) -> tuple:
    if filters.get("source"):
        clauses.append("source = %s")
        params.append(filters["source"])
    if filters.get("direction"):
        clauses.append("direction = %s")
        params.append(filters["direction"])
    if filters.get("from_date") and "occurred_at BETWEEN" not in " ".join(clauses):
        clauses.append("occurred_at >= %s")
        params.append(datetime.fromisoformat(filters["from_date"]).replace(tzinfo=timezone.utc))
    if filters.get("to_date") and "occurred_at BETWEEN" not in " ".join(clauses):
        clauses.append("occurred_at <= %s")
        params.append(
            datetime.fromisoformat(filters["to_date"]).replace(tzinfo=timezone.utc)
            .replace(hour=23, minute=59, second=59)
        )
    return clauses, params


# ── Stats ─────────────────────────────────────────────────────────────────────

def print_stats(conn) -> None:
    with conn.cursor() as cur:
        cur.execute("""
            SELECT source, direction, COUNT(*) as cnt,
                   MIN(occurred_at)::date as earliest,
                   MAX(occurred_at)::date as latest
            FROM public.communications
            GROUP BY source, direction
            ORDER BY source, direction
        """)
        rows = cur.fetchall()

    print("── Communications table summary ──────────────────────────────────")
    for r in rows:
        print(f"  {r['source']:<20} {r['direction']:<12} "
              f"{r['cnt']:>8,}   {r['earliest']} → {r['latest']}")

    with conn.cursor() as cur:
        cur.execute("SELECT COUNT(*) as total FROM public.communications")
        total = cur.fetchone()["total"]

    print(f"\n  Total: {total:,} records")


# ── Formatting ────────────────────────────────────────────────────────────────

def format_row(row: dict) -> str:
    ts = row.get("occurred_at")
    if hasattr(ts, "isoformat"):
        ts_str = ts.strftime("%Y-%m-%d %H:%M")
    else:
        ts_str = str(ts)[:16]

    source = row.get("source", "?")
    direction = row.get("direction", "?")
    contact = row.get("contact_name") or row.get("contact_id") or "unknown"
    content = (row.get("content") or "")[:80]
    duration = row.get("duration_sec")

    delta = row.get("time_delta_sec")
    delta_str = f"  Δ{human_duration(int(delta))}" if delta is not None else ""

    if duration is not None and source in ("call", "facetime_audio", "facetime_video"):
        detail = f"[{human_duration(duration)}]"
    else:
        detail = f'"{content}"' if content else "[no content]"

    return f"{ts_str}  {source:<18} {direction:<10} {contact:<30} {detail}{delta_str}"


def human_duration(seconds: int) -> str:
    if seconds < 60:
        return f"{seconds}s"
    if seconds < 3600:
        return f"{seconds // 60}m {seconds % 60}s"
    h = seconds // 3600
    m = (seconds % 3600) // 60
    return f"{h}h {m}m"


# ── CLI ──────────────────────────────────────────────────────────────────────

def rows_to_json(rows: list[dict]) -> str:
    out = []
    for row in rows:
        r = dict(row)
        # Serialize datetime objects
        for k, v in r.items():
            if hasattr(v, "isoformat"):
                r[k] = v.isoformat()
        out.append(r)
    return json.dumps(out, indent=2, default=str)


def main():
    parser = argparse.ArgumentParser(
        description="Query the communications timeline in Supabase"
    )
    parser.add_argument("--date", metavar="YYYY-MM-DD", help="Target date")
    parser.add_argument("--nearest-time", action="store_true",
                        help="Find closest-in-time event to --date")
    parser.add_argument("--from", dest="from_date", metavar="YYYY-MM-DD",
                        help="Range start")
    parser.add_argument("--to", dest="to_date", metavar="YYYY-MM-DD",
                        help="Range end")
    parser.add_argument("--contact", metavar="NAME",
                        help="Partial match on contact_name")
    parser.add_argument("--contact-id", metavar="PHONE_OR_EMAIL",
                        help="Exact match on contact_id")
    parser.add_argument("--search", metavar="KEYWORD",
                        help="Full-text search in message content")
    parser.add_argument("--chat-id", metavar="CHAT_ID",
                        help="All messages in a conversation thread")
    parser.add_argument("--source",
                        choices=["imessage", "sms", "call", "facetime_audio", "facetime_video"],
                        help="Filter by source")
    parser.add_argument("--direction",
                        choices=["sent", "received", "incoming", "outgoing", "missed"],
                        help="Filter by direction")
    parser.add_argument("--limit", type=int, default=20, help="Max results")
    parser.add_argument("--json", dest="as_json", action="store_true",
                        help="Output as JSON")
    parser.add_argument("--stats", action="store_true",
                        help="Show table summary")
    args = parser.parse_args()

    conn = get_conn()

    if args.stats:
        print_stats(conn)
        conn.close()
        return

    filters = {
        "source": args.source,
        "direction": args.direction,
        "from_date": args.from_date,
        "to_date": args.to_date,
    }

    rows = []

    if args.chat_id:
        rows = query_chat(conn, args.chat_id, args.limit)
    elif args.search:
        rows = query_search(conn, args.search, filters, args.limit)
    elif args.contact_id:
        rows = query_contact_id(conn, args.contact_id, filters, args.limit)
    elif args.contact:
        rows = query_contact(conn, args.contact, filters, args.limit)
    elif args.date:
        rows = query_by_date(conn, args.date, args.nearest_time, args.limit)
    elif args.from_date and args.to_date:
        rows = query_range(conn, args.from_date, args.to_date, filters, args.limit)
    else:
        parser.print_help()
        conn.close()
        sys.exit(0)

    conn.close()

    if args.as_json:
        print(rows_to_json(rows))
    else:
        if not rows:
            print("No results found.")
        else:
            print(f"{'Timestamp':<17} {'Source':<18} {'Direction':<10} {'Contact':<30} Content")
            print("─" * 110)
            for row in rows:
                print(format_row(dict(row)))
            print(f"\n{len(rows)} result(s)")


if __name__ == "__main__":
    main()
