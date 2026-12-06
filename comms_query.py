#!/usr/bin/env python3
"""
comms_query.py

Spør den lokale kommunikasjonstidslinjen via UkOS-companion
(FastAPI på http://127.0.0.1:8005, `GET /communications`).

Ingen sky: meldinger, anrop og lokasjon ligger lokalt på MacBook Pro
(~/.ukos/communications.db, chat.db, CallHistoryDB, Mail) og leses bare
gjennom companion. Overstyr adressen med UKOS_COMPANION_URL.

Bare standardbibliotek. Kjør med `python3 comms_query.py …`.

Query modes
-----------
  --date 2025-03-15                 alt på den datoen (Europe/Oslo)
  --date 2025-03-15 --nearest-time  nærmeste hendelser i tid (±12 t)
  --from 2025-01-01 --to 2025-03-31 dato-intervall (inklusivt)
  --contact "Navn"                  delvis treff på kontakt-/chatnavn
  --contact-id "+4791234567"        eksakt treff på rå kontakt-ID
  --search "ord"                    fritekst i innhold
  --chat-id "chat123"               én samtale
  --source imessage|sms|call|...    kilde (også alias: anrop, messenger, epost)
  --direction sent|received|incoming|outgoing|missed
  --stats                           antall per kilde (fra companion)
  --locations                       lokasjonspunkter i samme tidsvindu (GET /locations)

Output: menneskelesbare linjer, eller --json. --limit N (standard 20).
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

COMPANION = os.environ.get("UKOS_COMPANION_URL", "http://127.0.0.1:8005").rstrip("/")
TZ = ZoneInfo("Europe/Oslo")


class CompanionError(RuntimeError):
    pass


def get(path: str, params: dict | None = None):
    q = {k: v for k, v in (params or {}).items() if v is not None and v != ""}
    url = f"{COMPANION}{path}" + (f"?{urllib.parse.urlencode(q)}" if q else "")
    try:
        with urllib.request.urlopen(url, timeout=60) as resp:
            return json.load(resp)
    except urllib.error.URLError as exc:
        raise CompanionError(
            f"Får ikke kontakt med companion på {COMPANION} ({exc}).\n"
            "Start UkOS-companion (~/Developer/ukos/agents/companion). "
            "Det finnes ingen sky-reserve."
        ) from exc


def day_bounds(d: str) -> tuple[datetime, datetime]:
    start = datetime.combine(date.fromisoformat(d), time.min, TZ)
    return start, start + timedelta(days=1)


def iso(dt: datetime) -> str:
    return dt.isoformat()


def fetch(args) -> tuple[list[dict], list | None]:
    params: dict = {
        "source": args.source,
        "direction": args.direction,
        "chat_id": args.chat_id,
        "content_search": args.search,
        "contact_search": args.contact or args.contact_id,
        "limit": args.limit if not args.contact_id and not args.nearest_time else None,
        "order": "asc" if (args.date or args.from_date or args.chat_id) else "desc",
    }
    target = None
    if args.date and args.nearest_time:
        target = datetime.combine(date.fromisoformat(args.date), time(12), TZ)
        params["since"], params["until"] = iso(target - timedelta(hours=12)), iso(target + timedelta(hours=12))
    elif args.date:
        s, u = day_bounds(args.date)
        params["since"], params["until"] = iso(s), iso(u)
    else:
        if args.from_date:
            params["since"] = iso(day_bounds(args.from_date)[0])
        if args.to_date:
            params["until"] = iso(day_bounds(args.to_date)[1])

    res = get("/communications", params)
    rows = res.get("rows", [])
    if args.contact_id:
        rows = [r for r in rows if (r.get("contact_id") or "") == args.contact_id]
    if target is not None:
        for r in rows:
            r["time_delta_sec"] = abs(
                (datetime.fromisoformat(str(r["occurred_at"]).replace("Z", "+00:00")) - target).total_seconds()
            )
        rows.sort(key=lambda r: r["time_delta_sec"])
    return rows[: args.limit], res.get("degraded")


def fetch_locations(args) -> list[dict]:
    if args.date:
        s, u = day_bounds(args.date)
    else:
        s = day_bounds(args.from_date)[0] if args.from_date else None
        u = day_bounds(args.to_date)[1] if args.to_date else None
    res = get("/locations", {"since": s and iso(s), "until": u and iso(u), "limit": args.limit, "order": "asc"})
    return res.get("rows", [])


def print_stats() -> None:
    print("── Lokal kommunikasjon (companion) ─────────────────────────────")
    for path in ("/store/stats", "/chatdb/stats", "/callhistory/stats", "/mail/stats", "/locations/stats"):
        try:
            data = get(path)
        except CompanionError as exc:
            print(f"  {path}: {exc}")
            continue
        by_source = data.get("by_source") or {}
        total = data.get("total", data.get("count"))
        detail = ", ".join(f"{k} {v:,}" for k, v in sorted(by_source.items())) if by_source else ""
        print(f"  {path:<20} total {total}  {detail}")


def human_duration(seconds: int) -> str:
    if seconds < 60:
        return f"{seconds}s"
    if seconds < 3600:
        return f"{seconds // 60}m {seconds % 60}s"
    return f"{seconds // 3600}h {(seconds % 3600) // 60}m"


def format_row(row: dict) -> str:
    ts_str = str(row.get("occurred_at", ""))[:16].replace("T", " ")
    source = row.get("source", "?")
    direction = row.get("direction", "?")
    contact = row.get("contact_name") or row.get("chat_name") or row.get("contact_id") or "ukjent"
    duration = row.get("duration_sec")
    if duration is not None and source in ("call", "facetime_audio", "facetime_video"):
        detail = f"[{human_duration(int(duration))}]"
    else:
        content = (row.get("content") or "")[:80]
        detail = f'"{content}"' if content else "[uten innhold]"
    delta = row.get("time_delta_sec")
    delta_str = f"  Δ{human_duration(int(delta))}" if delta is not None else ""
    return f"{ts_str}  {source:<18} {direction:<10} {contact:<30} {detail}{delta_str}"


def format_location(row: dict) -> str:
    ts_str = str(row.get("occurred_at", ""))[:16].replace("T", " ")
    place = row.get("place_name") or f"{row.get('lat')}, {row.get('lon')}"
    return f"{ts_str}  {row.get('source', '?'):<18} {place}"


def main() -> None:
    p = argparse.ArgumentParser(description="Spør lokal kommunikasjon via UkOS-companion")
    p.add_argument("--date", metavar="YYYY-MM-DD")
    p.add_argument("--nearest-time", action="store_true")
    p.add_argument("--from", dest="from_date", metavar="YYYY-MM-DD")
    p.add_argument("--to", dest="to_date", metavar="YYYY-MM-DD")
    p.add_argument("--contact", metavar="NAME")
    p.add_argument("--contact-id", metavar="PHONE_OR_EMAIL")
    p.add_argument("--search", metavar="KEYWORD")
    p.add_argument("--chat-id", metavar="CHAT_ID")
    p.add_argument("--source", help="Kanonisk kilde eller alias (se GET /communications/sources)")
    p.add_argument("--direction", choices=["sent", "received", "incoming", "outgoing", "missed"])
    p.add_argument("--limit", type=int, default=20)
    p.add_argument("--json", dest="as_json", action="store_true")
    p.add_argument("--stats", action="store_true")
    p.add_argument("--locations", action="store_true", help="Vis lokasjonspunkter i samme tidsvindu")
    args = p.parse_args()

    try:
        if args.stats:
            print_stats()
            return
        if not any([args.date, args.from_date, args.to_date, args.contact, args.contact_id, args.search, args.chat_id]):
            p.error("Oppgi minst én av --date, --from/--to, --contact, --contact-id, --search, --chat-id eller --stats")
        if args.locations:
            locs = fetch_locations(args)
            if args.as_json:
                print(json.dumps(locs, indent=2, ensure_ascii=False, default=str))
            else:
                print(f"{len(locs)} lokasjonspunkter")
                for r in locs:
                    print(format_location(r))
            return
        rows, degraded = fetch(args)
    except CompanionError as exc:
        sys.exit(str(exc))

    if args.as_json:
        print(json.dumps(rows, indent=2, ensure_ascii=False, default=str))
    else:
        print(f"{len(rows)} treff")
        for r in rows:
            print(format_row(r))
    if degraded:
        print(f"Merk: companion nådde ikke alle kilder: {degraded}", file=sys.stderr)


if __name__ == "__main__":
    main()
