#!/bin/bash
# run_comms.sh — Full iMessage + Call History extraction pipeline
#
# Requires:
#   - Full Disk Access granted to Terminal in System Settings → Privacy & Security
#   - .env with DATABASE_URL pointing to Supabase
#   - uv installed (brew install uv)
#
# Usage:
#   ./run_comms.sh              # Full extraction (all history)
#   ./run_comms.sh --since 2024-01-01
#   ./run_comms.sh --messages-only
#   ./run_comms.sh --calls-only
#   ./run_comms.sh --dry-run    # Preview, no database writes

set -euo pipefail
cd "$(dirname "$0")"

SINCE=""
MESSAGES=true
CALLS=true
DRY_RUN=""

for arg in "$@"; do
  case "$arg" in
    --since=*)  SINCE="${arg#--since=}" ;;
    --since)    shift; SINCE="$1" ;;
    --messages-only) CALLS=false ;;
    --calls-only)    MESSAGES=false ;;
    --dry-run)  DRY_RUN="--dry-run" ;;
  esac
done

# ── Setup venv ──────────────────────────────────────────────────────────────
if [ ! -d .venv ]; then
  echo "→ Creating virtual environment..."
  uv venv
fi

echo "→ Installing dependencies..."
uv sync --quiet

PYTHON=".venv/bin/python3"
SINCE_FLAG=""
[ -n "$SINCE" ] && SINCE_FLAG="--since $SINCE"

# ── Ensure schema ───────────────────────────────────────────────────────────
echo ""
echo "→ Ensuring Supabase schema..."
$PYTHON push_communications.py --create-table-only

# ── Extract & push iMessages ─────────────────────────────────────────────────
if [ "$MESSAGES" = true ]; then
  echo ""
  echo "→ Extracting iMessages / SMS..."
  $PYTHON extract_imessages.py --output communications_imessages.json $SINCE_FLAG

  echo "→ Pushing iMessages to Supabase..."
  $PYTHON push_communications.py --input communications_imessages.json $DRY_RUN
fi

# ── Extract & push Call History ──────────────────────────────────────────────
if [ "$CALLS" = true ]; then
  echo ""
  echo "→ Extracting Call History..."
  $PYTHON extract_calls.py --output communications_calls.json $SINCE_FLAG

  echo "→ Pushing calls to Supabase..."
  $PYTHON push_communications.py --input communications_calls.json $DRY_RUN
fi

# ── Summary ──────────────────────────────────────────────────────────────────
if [ -z "$DRY_RUN" ]; then
  echo ""
  echo "→ Database summary:"
  $PYTHON comms_query.py --stats
fi

echo ""
echo "✓ Done."
