#!/usr/bin/env bash
# The ChampSet adapter gate: one template scrapes a live site into rows.
#
#   ./scripts/champset_gate.sh                       # wordpress.org, wordpress template
#   ./scripts/champset_gate.sh blog.example.com auto 15
#
# Starts the adapter service on a free local port (no database needed), asks it
# for rows, prints the counts, and exits non-zero unless articles came back.
set -euo pipefail
cd "$(dirname "$0")/.."

DOMAIN="${1:-wordpress.org}"
TEMPLATE="${2:-wordpress}"
MAX_PAGES="${3:-15}"
PORT="${GATE_PORT:-8099}"
export ADAPTER_API_TOKEN="${ADAPTER_API_TOKEN:-$(openssl rand -hex 16)}"

SERVICE_MODE=adapter PORT="$PORT" sh entrypoint.sh >/tmp/champset_gate.log 2>&1 &
PID=$!
trap 'kill $PID 2>/dev/null || true' EXIT

for _ in $(seq 1 60); do
  curl -fs "http://127.0.0.1:$PORT/health" >/dev/null && break
  sleep 1
done

echo "Scraping $DOMAIN with template $TEMPLATE (up to $MAX_PAGES pages)..."
curl -fsS -X POST "http://127.0.0.1:$PORT/rows" \
  -H "X-API-Key: $ADAPTER_API_TOKEN" -H 'content-type: application/json' \
  -d "{\"domain\":\"$DOMAIN\",\"template\":\"$TEMPLATE\",\"max_pages\":$MAX_PAGES}" \
  > /tmp/champset_gate.json

python3 - <<'PY'
import json, sys
d = json.load(open("/tmp/champset_gate.json"))
print("pages fetched:", d["pages_fetched"], "| rows:", d["row_count"], "| cost $", d["cost_usd"])
print("rows by type:", d["counts"])
for r in [r for r in d["rows"] if r["data_type"] == "article"][:5]:
    print("  article:", r["published_date"] or "no date", "|", r["title"], "|", r["url"])
ok = d["counts"].get("article", 0) > 0
print("GATE", "PASS" if ok else "FAIL: no article rows")
sys.exit(0 if ok else 1)
PY
