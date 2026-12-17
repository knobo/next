#!/usr/bin/env bash
# The board locally, with made-up data, for looking at and clicking through the pages.
#   cd ui && npm install && npm run dev          # http://localhost:8099/p/nextivo
#   DEV_PORT=8100 npm run dev                    # another port
#   DEV_FRESH=1 npm run dev                      # throw away the data and seed again
# The data lives in ui/.dev/board.db and survives a restart, so what you click (answers,
# priorities, grants) is still there next time. Nothing here touches a real board.
set -euo pipefail
cd "$(dirname "$0")"
W="$(cd .. && pwd)"
PORT="${DEV_PORT:-8099}"
DIR="$PWD/.dev"; DB="$DIR/board.db"
AT=dev-agent; HT=dev-knut
mkdir -p "$DIR"
[ "${DEV_FRESH:-}" = 1 ] && rm -f "$DIR/.seeded"
# The marker, not the db file: board.py creates the file on start, so a run that died
# mid-seed would otherwise leave a half-filled board that is never seeded again.
SEED=0; [ -f "$DIR/.seeded" ] || { SEED=1; rm -f "$DB" "$DB"-wal "$DB"-shm; }
[ -f node_modules/mermaid/dist/mermaid.min.js ] \
  || echo "mermaid missing: run npm install in ui/ — diagrams will show as source" >&2
# Agents get no grants from a policy, so a task that needs merge shows up as "Gi merge".
echo '{"budget": {"*": {"ceilings": {"5h": 85, "7d": 75}}}, "grants": {}}' > "$DIR/policy.json"

BOARD_DB="$DB" BOARD_POLICY="$DIR/policy.json" BOARD_PORT="$PORT" BOARD_TOKEN=$AT \
  BOARD_HUMAN_TOKEN=$HT BOARD_HUMAN=knut BOARD_BASE_URL="http://localhost:$PORT" \
  python3 "$W/board.py" &
SRV=$!
trap 'kill $SRV 2>/dev/null' EXIT INT TERM
for _ in $(seq 50); do curl -sf "http://127.0.0.1:$PORT/healthz" >/dev/null && break; sleep .1; done
curl -sf "http://127.0.0.1:$PORT/healthz" >/dev/null || { echo "the board did not start on :$PORT" >&2; exit 1; }

if [ $SEED = 1 ]; then
  B="http://127.0.0.1:$PORT/api/v1"
  A(){ curl -sf -H "Authorization: Bearer $AT" -H 'Content-Type: application/json' "$@"; }
  A -X POST "$B/projects" -d '{"project":"nextivo","phase":"build","goal":"Klippehuset i drift før jul"}' >/dev/null
  A -X POST "$B/projects" -d '{"project":"board","phase":"build"}' >/dev/null
  ag(){ A -X POST "$B/agents" -d "{\"project\":\"$1\",\"harness\":\"$2\",\"host\":\"dev\",\"session\":\"s$RANDOM\"}" | jq -r .id; }
  A1=$(ag nextivo claude-code); A2=$(ag nextivo codex)
  t(){ A -X POST "$B/tasks" -d "$1" | jq -r .id; }
  T1=$(t '{"project":"nextivo","title":"Plattformgebyr bak en innstilling","priority":80,"milestone":"penger","agent":"dev"}')
  T2=$(t '{"project":"nextivo","title":"Prod-utrulling: discovery, core, management, web","priority":99,"milestone":"klippehuset","needs_grants":["merge"],"agent":"dev"}')
  H1=$(t '{"project":"nextivo","title":"Fullfør Stripe test-onboarding (5 min)","priority":60,"human":true,"milestone":"klippehuset","agent":"dev"}')
  t "{\"project\":\"nextivo\",\"title\":\"Live-test av betalt bestilling\",\"priority\":70,\"after\":[\"$H1\"],\"milestone\":\"klippehuset\",\"agent\":\"dev\"}" >/dev/null
  t '{"project":"nextivo","title":"Roter det lekkede ntfy-passordet i prod","priority":95,"human":true,"agent":"dev"}' >/dev/null
  t '{"project":"nextivo","title":"Møte med regnskapsfører","priority":99,"human":true,"milestone":"penger","agent":"dev"}' >/dev/null
  t '{"project":"nextivo","title":"Registrer Nextivo i oppgavegiverregisteret","priority":55,"human":true,"milestone":"dpi","agent":"dev"}' >/dev/null
  t '{"project":"nextivo","title":"Kvartalstall per selger til DPI","priority":40,"milestone":"dpi","agent":"dev"}' >/dev/null
  A -X POST "$B/tasks/$T1/claim" -d "{\"agent\":\"$A1\"}" >/dev/null
  # T2 needs merge and no agent has it, so nobody may claim it: it shows as "Gi merge".
  A -X POST "$B/questions" -d "$(jq -n --arg t "$T1" --arg a "$A1" '{project:"nextivo",task:$t,agent:$a,deadline:"8h",default:"0 nå, prosent + fast før første ekte salg",options:["0","2 %","2 % + 2 kr"],text:"**Hva er dette:** gebyret Nextivo trekker av hver betaling før resten går til selgeren.\n\n```mermaid\nflowchart LR\n  K[Kunde] -->|kort| S[Stripe]\n  S -->|beløp minus gebyr| SE[Selger]\n  S -.->|gebyr| N[Nextivo]\n```\n\n**Anbefaling:** 0 nå, fordi det ikke er kunder."}')" >/dev/null
  A -X POST "$B/questions" -d "$(jq -n --arg a "$A1" '{project:"nextivo",agent:$a,deadline:"24h",default:"Følg ordbruken eieren har valgt",text:"«Time» eller «bestilling» for hentetidsordre?"}')" >/dev/null
  touch "$DIR/.seeded"
fi

echo
echo "  board (dev):  http://localhost:$PORT/p/nextivo?t=$HT"
echo "  data:         $DB   (DEV_FRESH=1 to reseed)"
echo "  stop:         Ctrl+C"
echo
wait $SRV
