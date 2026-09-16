---
Last updated: 2026-03-25
name: ukos-communications
description: >
  Query Øystein's personal communications timeline stored in Supabase.
  Use when asked "who did I talk to on [date]?", "did I message [person] about [topic]?",
  "were there any calls from [contact] around [event]?", "show me missed calls on [date]",
  "find messages mentioning [keyword]", or any question about historical iMessages,
  SMS, or phone/FaceTime calls. Also use to cross-reference communication evidence
  with location data or calendar events.
---

# ukos-communications

AI agent skill for querying a personal communications database.
The database holds iMessages, SMS messages, and call history (incoming, outgoing, missed)
extracted from macOS iMessage and CallHistory databases, with contact names resolved
from the Address Book.

## Database coverage

| Source           | Description                          |
|------------------|--------------------------------------|
| imessage         | iMessage conversations               |
| sms              | SMS / MMS messages                   |
| call             | Regular phone calls                  |
| facetime_audio   | FaceTime Audio calls                 |
| facetime_video   | FaceTime Video calls                 |

**Planned:** facebook_messenger (once Takeout export is downloaded)

## Quick-start: how to answer communications questions

### "Who did I talk to on [date]?"
```bash
cd ~/repositories/imessage-exporter
.venv/bin/python3 comms_query.py --date 2025-07-15
```

### "What did I say to [contact] around [date]?"
```bash
.venv/bin/python3 comms_query.py --contact "Pål" --from 2025-07-10 --to 2025-07-20
```

### "Were there any missed calls on [date]?"
```bash
.venv/bin/python3 comms_query.py --date 2025-07-15 --source call --direction missed
```

### "Find messages mentioning [keyword]"
```bash
.venv/bin/python3 comms_query.py --search "møte" --from 2025-06-01 --to 2025-07-01
```

### "Show all calls from [phone number]"
```bash
.venv/bin/python3 comms_query.py --contact-id "+4791234567"
```

### "What calls/messages happened on [date]?" (nearest-time fallback)
```bash
.venv/bin/python3 comms_query.py --date 2025-07-15 --nearest-time --limit 5
```

### Cross-reference with location: "Was I in Oslo when I got that call?"
```bash
# Step 1: find the communication
.venv/bin/python3 comms_query.py --contact "Boss" --date 2025-05-10 --json

# Step 2: check location at that time
cd ~/repositories/ukos-user-location-search
.venv/bin/python3 location_query.py --date 2025-05-10 --json
```

### Machine-readable output
Add `--json` to any command:
```bash
.venv/bin/python3 comms_query.py --date 2025-07-15 --json
```

### Database coverage summary
```bash
.venv/bin/python3 comms_query.py --stats
```

---

## Tool reference: comms_query.py

**Location:** `~/repositories/imessage-exporter/comms_query.py`

**Python:** `.venv/bin/python3` (uv-managed venv)

**Connection:** Reads `DATABASE_URL` from `.env` → direct Postgres to Supabase

### Flags

| Flag | Description |
|------|-------------|
| `--date YYYY-MM-DD` | Target date; used alone for exact match or with `--nearest-time` |
| `--nearest-time` | Find closest-in-time events to `--date` |
| `--from YYYY-MM-DD` | Range start (inclusive) |
| `--to YYYY-MM-DD` | Range end (inclusive) |
| `--contact NAME` | Case-insensitive partial match on `contact_name` |
| `--contact-id PHONE_OR_EMAIL` | Exact match on raw contact ID |
| `--search KEYWORD` | Case-insensitive substring search in `content` |
| `--chat-id CHAT_ID` | All messages in a specific conversation thread |
| `--source TYPE` | Filter: `imessage` · `sms` · `call` · `facetime_audio` · `facetime_video` |
| `--direction DIR` | Filter: `sent` · `received` · `incoming` · `outgoing` · `missed` |
| `--limit N` | Max results (default: 20) |
| `--json` | Output as JSON array |
| `--stats` | Database coverage summary |

### Output fields

| Field | Description |
|-------|-------------|
| `id` | Row ID in `communications` |
| `source` | Communication type |
| `occurred_at` | ISO timestamp (UTC) |
| `direction` | `sent` / `received` / `incoming` / `outgoing` / `missed` |
| `contact_id` | Raw phone number or email |
| `contact_name` | Resolved display name from Contacts |
| `chat_id` | Conversation thread identifier |
| `chat_name` | Group chat name (if applicable) |
| `is_group` | Whether this is a group conversation |
| `content` | Message text (NULL for calls) |
| `duration_sec` | Call duration in seconds |
| `has_attachment` | Whether message has attachments |
| `service` | `iMessage` / `SMS` / `Phone` / `FaceTime Audio` / `FaceTime Video` |

---

## Decision flow for agents

```
User asks about communication at/near a date
              │
              ▼
   Run --date YYYY-MM-DD
              │
         Results?
    ┌─────────┴──────────┐
   Yes                   No
    │                     │
  Report          Run --date YYYY-MM-DD --nearest-time --limit 5
                          │
                    Report with time_delta
```

For contact search:
```
  Run --contact "Name" (optionally with --from/--to)
  If too many results → narrow with --source or --direction
```

For keyword/topic search:
```
  Run --search "keyword" (optionally with date range)
  Useful for: finding project references, meeting confirmations, etc.
```

---

## Supabase schema

```sql
communications (
  id            BIGSERIAL PRIMARY KEY,
  source        TEXT,           -- 'imessage' | 'sms' | 'call' | 'facetime_audio' | 'facetime_video'
  occurred_at   TIMESTAMPTZ,
  direction     TEXT,           -- 'sent' | 'received' | 'incoming' | 'outgoing' | 'missed'
  contact_id    TEXT,           -- raw phone / email
  contact_name  TEXT,           -- resolved from Contacts
  chat_id       TEXT,           -- conversation thread identifier
  chat_name     TEXT,           -- group chat name
  is_group      BOOLEAN,
  content       TEXT,           -- message text (NULL for calls)
  duration_sec  INTEGER,        -- call duration (NULL for messages)
  has_attachment BOOLEAN,
  service       TEXT,           -- 'iMessage' | 'SMS' | 'Phone' | 'FaceTime Audio' | etc.
  raw_meta      JSONB,
  created_at    TIMESTAMPTZ
)

-- Unique key: (source, occurred_at, contact_id, chat_id)
-- Indexes on: occurred_at, contact_name, source, direction
```

**Direct DB access:** `DATABASE_URL` in `.env` → Postgres on Tailscale (same as location project)

---

## Ingestion pipeline

### First-time setup
```bash
cd ~/repositories/imessage-exporter
cp .env.template .env
# Edit .env — copy DATABASE_URL from ukos-user-location-search/.env
uv sync
```

### Full extraction (all history)
```bash
./run_comms.sh
```

### Incremental update (new messages since a date)
```bash
./run_comms.sh --since 2025-01-01
```

### Messages only or calls only
```bash
./run_comms.sh --messages-only
./run_comms.sh --calls-only
```

### Dry-run (preview without writing)
```bash
./run_comms.sh --dry-run
```

### Adding Facebook Messenger (future)
Once you download your Facebook Takeout:
1. Extract the ZIP → find `messages/inbox/` directory
2. Run: `python extract_facebook.py --input ~/Downloads/facebook-takeout/messages/inbox/`
3. Run: `python push_communications.py --input communications_facebook.json`

---

## Prerequisites

- **Full Disk Access** for Terminal in System Settings → Privacy & Security → Full Disk Access
  (needed to read `~/Library/Messages/chat.db` and `CallHistory.storedata`)
- **Tailscale** active (for Supabase Postgres connection)
- **uv** installed (`brew install uv`)
- **`.env`** file with `DATABASE_URL` (copy from ukos-user-location-search)

---

## .env reference

```
DATABASE_URL=postgresql://postgres:...@YOUR_HOST:5432/postgres
```
