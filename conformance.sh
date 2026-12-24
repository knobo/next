#!/usr/bin/env bash
# Conformance suite for the board — the acceptance criterion for phase 0 (DESIGN.md §9).
# Runs every operation in §4 against a fresh board.py. Can be run against any backend that
# implements the same API:  ./conformance.sh https://board.example.com
set -uo pipefail
cd "$(dirname "$0")"

# A fresh identity every time. An agent that runs ./conformance.sh from its own session
# carries its own BOARD_AGENT_ID, BOARD_HUMAN, BOARD_URL, BOARD_SESSION and harness session
# variables in its environment — inherit any of those and the suite quietly acts as that
# agent/human/board instead of the fresh one it is about to build, and reports false reds
# (T-449: 2-6 checks failed depending on which of these an agent happened to have set). Reset
# them all before anything else runs. The few vars the suite deliberately takes as
# caller-supplied config — BOARD_TOKEN, BOARD_HUMAN_TOKEN, BOARD_PORT — are read further down
# via their own `${VAR:-default}` and are left alone here.
unset BOARD_AGENT_ID BOARD_AS_HUMAN BOARD_HUMAN BOARD_SESSION BOARD_WHO BOARD_HARNESS \
      BOARD_PROJECT BOARD_PROJECT_ROOT BOARD_REPO_ROOT BOARD_CACHE BOARD_URL \
      CLAUDE_CODE_SESSION_ID CODEX_SESSION_ID CODEX_HOME GROK_SESSION_ID GROK_CLI \
      ANTIGRAVITY_AGENT ANTIGRAVITY_CONVERSATION_ID ANTIGRAVITY_SOURCE_METADATA

# The target is ALWAYS a fresh instance of its own — unless you say otherwise with an
# argument. BOARD_URL is exported in the shell of every agent that uses the board, so
# inheriting it from the environment would have meant that an innocent ./conformance.sh
# registers agents, creates tasks, pins roles and fires ntfy pushes in production. Intent
# is written, not inherited.
#   ./conformance.sh                             its own instance on a free port
#   ./conformance.sh https://board.example.com   against a real board — this is also the
#                                                hook an alternative backend is tested behind
TARGET="${1:-}"
[ "$TARGET" = "--against" ] && { TARGET="${2:-}"; [ -n "$TARGET" ] || { echo "--against without a url"; exit 2; }; }
case "$TARGET" in
  -h|--help) sed -n '2,12p' "$0"; exit 0 ;;
  ""|http://*|https://*) ;;
  *) echo "conformance.sh [<board url> | --against <url>]  — with no argument: its own instance"; exit 2 ;;
esac

# A free port when none is given: several agents must be able to run the suite at once (T-117).
PORT="${BOARD_PORT:-$(python3 -c "import socket;s=socket.socket();s.bind((\"\",0));print(s.getsockname()[1]);s.close()")}"
# The tests that play the human (answering questions, pinning roles) must PROVE they are
# the human: `by: <human>` is no longer enough, that is the whole point of the human token.
HUMAN_TOKEN="${BOARD_HUMAN_TOKEN:-human-conformance}"
TMP=$(mktemp -d); trap 'kill ${BOARD_PID:-0} 2>/dev/null; kill ${NTFY_PID:-0} 2>/dev/null; rm -rf "$TMP"' EXIT
OWN_SERVER=0
NTFY_PID=
BOARD_PID=

if [ -n "$TARGET" ]; then
  # Against a real board the token has to be right. Falls back to `pass`, and says so
  # clearly rather than carrying on with the wrong token and reporting 38 "failures" that
  # are really 401s.
  BOARD_URL="$TARGET"
  TOKEN="${BOARD_TOKEN:-$(pass board/token 2>/dev/null | head -1)}"
  [ -n "$TOKEN" ] || { echo "$TARGET given, but no BOARD_TOKEN and `pass board/token` failed"; exit 2; }
  echo "== running against $BOARD_URL â the suite WRITES in the project «demo» there =="
else
  TOKEN=conformance         # our own instance: we pick the token ourselves
  BOARD_HUMAN=human
  cat > "$TMP/policy.json" <<'JSON'
{"grants": {"demo": {"claude-code@*": ["merge","deploy-dev"], "codex@*": ["deploy-dev"], "*": []}},
 "budget": {"demo": {"ceilings": {"5h": 85, "7d": 75}},
            "zerobudget": {"ceilings": {"7d": 0}},
            "rampproject": {"ceilings": {"7d": 60, "session": 60}},
            "fallbackproject": {"ceilings": {"5h": 85}, "fallback": {"max_tasks": 1}},
            "oldshape": {"rl7_ceiling": 60}},
 "roles": {"coordinator": {"singleton": true, "requires": ["merge"], "prefer_model": ["fable","opus","sonnet"]},
           "tester": {"requires": ["browser-test"]}, "implementer": {"requires": []}}}
JSON
  # A short reap interval here: the suite must POLL observed state (the T-184 flake came
  # from sleeping a fixed number of seconds and guessing), not wait for the real 60s cycle.
  # Its own ntfy receiver: NTFY_URL is read at import, so the port has to be chosen BEFORE
  # board.py. Without this the push was untested, and it was effectively dead for a day
  # (emoji in the Title header).
  NTFY_PORT=$(python3 -c "import socket;s=socket.socket();s.bind((\"\",0));print(s.getsockname()[1]);s.close()")
  # Starts (or restarts, see the reaper section below) board.py on $PORT against the same
  # db/policy. Extracted so a different BOARD_REAP_INTERVAL can be used later without
  # duplicating this whole env block.
  start_board() {
    NTFY_LOG="$TMP/ntfy" NTFY_PORT="$NTFY_PORT" \
    BOARD_DB="$TMP/board.db" BOARD_TOKEN="$TOKEN" BOARD_HUMAN_TOKEN="$HUMAN_TOKEN" BOARD_HUMAN="human" BOARD_POLICY="$TMP/policy.json" \
    FORGE_TOKEN="forge-secret-T865" FORGE_TOKEN_HOST="git.example.test" \
      BOARD_PORT="$PORT" BOARD_BASE_URL="http://localhost:$PORT" BOARD_REAP_INTERVAL="$1" BOARD_SOCKET_TIMEOUT=2 \
      NTFY_URL="http://127.0.0.1:$NTFY_PORT/board" \
      python3 board.py >> "$TMP/log" 2>&1 &
    BOARD_PID=$!
    for _ in $(seq 50); do curl -sf "http://localhost:$PORT/healthz" >/dev/null && break; sleep .1; done
  }
  start_board 1
  OWN_SERVER=1
  BOARD_URL="http://localhost:$PORT"
  NTFY_LOG="$TMP/ntfy" python3 - "$NTFY_PORT" > "$TMP/ntfy-log" 2>&1 <<'PY' &
import os, sys
from http.server import BaseHTTPRequestHandler, HTTPServer
class H(BaseHTTPRequestHandler):
    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        with open(os.environ["NTFY_LOG"], "ab") as f:
            f.write(("TITLE: %s\n" % self.headers.get("Title", "")).encode("utf-8", "replace"))
            f.write(("CLICK: %s\n" % self.headers.get("Click", "")).encode("utf-8", "replace"))
            f.write(self.rfile.read(n) + b"\n---\n")
        self.send_response(200); self.end_headers()
    def log_message(self, *a): pass
HTTPServer(("127.0.0.1", int(sys.argv[1])), H).serve_forever()
PY
  NTFY_PID=$!
  for _ in $(seq 50); do curl -sf "$BOARD_URL/healthz" >/dev/null && break; sleep .1; done
fi

PASS=0; FAIL=0
api() { local m="$1" p="$2"; shift 2
  curl -sS -m 5 -X "$m" -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
    ${1:+-d "$1"} "$BOARD_URL/api/v1$p"; }
hum() { local m="$1" p="$2"; shift 2
  curl -sS -m 5 -X "$m" -H "Authorization: Bearer $HUMAN_TOKEN" -H 'Content-Type: application/json' \
    ${1:+-d "$1"} "$BOARD_URL/api/v1$p"; }
ok()  { PASS=$((PASS+1)); printf '  \033[32m✓\033[0m %s\n' "$1"; }
no()  { FAIL=$((FAIL+1)); printf '  \033[31m✗\033[0m %s\n     %s\n' "$1" "${2:-}"; }
check() { # check "name" <json> <jq-filter>
  if jq -e "$3" >/dev/null 2>&1 <<<"$2"; then ok "$1"; else no "$1" "$2"; fi; }
# poll_until <attempts> <delay-seconds> <predicate...> — retries a predicate command until
# it succeeds or the attempts run out (T-184: poll observed state, never sleep a fixed
# number of seconds and guess). The idiom was hand-copied at every call site before this.
poll_until() {
  local attempts="$1" delay="$2" i; shift 2
  for ((i = 0; i < attempts; i++)); do
    "$@" && return 0
    sleep "$delay"
  done
  return 1
}
# Predicates for poll_until, using jq --arg so the values never need shell-quoting tricks.
event_seen() { jq -e --arg t "$2" '.events[]|select(.type==$t)' >/dev/null 2>&1 \
  <<<"$(api GET "/events?stream=$1")"; }
agent_status_is() { jq -e --arg id "$1" --arg st "$2" \
  '[.projects[0].agents[]|select(.id==$id)][0].status==$st' >/dev/null 2>&1 \
  <<<"$(api GET '/status?project=demo')"; }
# Like api(), but the HTTP status is in the JSON. T-396 is 200 vs 400 vs 409, and `.error`
# alone cannot tell those apart.
apic() { local m="$1" p="$2"; shift 2
  local code
  code=$(curl -sS -m 5 -o "$TMP/apic.json" -w '%{http_code}' -X "$m" \
    -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
    ${1:+-d "$1"} "$BOARD_URL/api/v1$p")
  jq -nc --argjson c "$code" --slurpfile b "$TMP/apic.json" '{code:$c, body:$b[0]}'
}

echo "== manifest.py: worktree_path (T-67) =="
WTCHK=$(python3 -c "
import importlib.util as u
s = u.spec_from_file_location('m', 'bin/manifest.py')
m = u.module_from_spec(s); s.loader.exec_module(m)
mm = {'root': '/tmp/proj', 'project': 'next', 'worktrees': '../{repo}-worktrees/{branch}'}
a = m.worktree_path(mm, '.', 'task/T-1')
b = m.worktree_path(mm, 'next', 'task/T-1')
assert a == '/tmp/next-worktrees/task/T-1', a
assert b == '/tmp/next-worktrees/task/T-1', b
# Multi-repo (DESIGN.md §3.2b): the project name is the root, a real repo is a subdirectory.
mr = {'root': '/tmp/demoproj', 'project': 'demoproj', 'worktrees': '../{repo}-worktrees/{branch}'}
c = m.worktree_path(mr, 'demoproj', 'task/T-2')
d = m.worktree_path(mr, 'api', 'task/T-2')
assert c == '/tmp/demoproj-worktrees/task/T-2', c
assert d == '/tmp/demoproj/api-worktrees/task/T-2', d
print('ok')
" 2>&1)
[ "$WTCHK" = ok ] && ok "worktree_path: project name and subdirectory repo, single and multi repo" || no "worktree_path" "$WTCHK"

echo "== bin/board: repo_dir mirrors worktree_path, unknown repo included (T-67) =="
# repo_dir() must NOT fall back silently to the first repo for an unknown repo field —
# that was the regression itself (checking out the wrong repo with no warning). Pulls the
# function (plus die(), which it uses) straight out of bin/board instead of duplicating
# the logic.
cat > "$TMP/repo_dir_check.sh" <<'SCRIPT'
set -uo pipefail
ROOT=/tmp/demoproj; PROJECT=demoproj; REPOS='api web'
[ "$(repo_dir demoproj)" = /tmp/demoproj ] || { echo "project name != root"; exit 1; }
[ "$(repo_dir .)" = /tmp/demoproj ] || { echo ". != root"; exit 1; }
[ "$(repo_dir api)" = /tmp/demoproj/api ] || { echo "known repo wrong"; exit 1; }
(repo_dir typo-in-the-field) >/dev/null 2>&1 && { echo "should have failed loudly on an unknown repo"; exit 1; }
echo ok
SCRIPT
{ sed -n '/^die() {/p' bin/board; sed -n '/^repo_dir() {/,/^}/p' bin/board; cat "$TMP/repo_dir_check.sh"; } > "$TMP/repo_dir_check_full.sh"
RDCHK=$(bash "$TMP/repo_dir_check_full.sh" 2>&1)
[ "$RDCHK" = ok ] && ok "repo_dir: project name/known repo mirror the root, an unknown repo fails loudly" || no "repo_dir multirepo" "$RDCHK"

echo "== manifest root: a worktree is not the project root (T-67) =="
# A worktree has its own project.yaml. If paths are computed from there the worktrees nest
# (`proj-worktrees/proj-worktrees/...`) and cleanup points at the wrong repo.
SRC=$PWD
WTROOT=$({
  p="$TMP/mfroot"; mkdir -p "$p"; cd "$p" || exit
  git init -q . && git config user.email a@b && git config user.name a
  printf 'project: mfroot\nphase: build\nrepos: [.]\n' > project.yaml
  git add -A && git commit -qm init
  git worktree add -q "$TMP/mfroot-worktrees/task/T-1" -b task/T-1 >/dev/null 2>&1
  cd "$TMP/mfroot-worktrees/task/T-1" || exit
  python3 -c "
import importlib.util as u
s = u.spec_from_file_location('m', '$SRC/bin/manifest.py'); m = u.module_from_spec(s); s.loader.exec_module(m)
p = m.find(); mm = m.load(p)
print(p, m.worktree_path(mm, 'mfroot', 'task/T-2'))"
} 2>&1 | tail -1)
check "find() from a worktree gives the primary checkout, and the path does not nest" \
  "$(jq -nc --arg o "$WTROOT" '{o:$o}')" \
  '.o=="'"$TMP/mfroot/project.yaml $TMP/mfroot-worktrees/task/T-2"'"'

# T-390: the human token gate. Two ways to be wrong, and the suite has to catch both:
# withhold it from the owner (the bug T-390 was filed for) or hand it to an agent (§3.7).
#
# These checks run the SHIPPED header of bin/board — everything up to and including the
# line that decides which token wins — with a stubbed `pass` on PATH. The first version of
# these checks re-typed the AGENT_SESSION expression inline instead, and review proved
# what that is worth: reverting the fix in bin/board left all 228 checks green. A check
# that re-implements the thing it tests only proves the tester can type it twice.
echo "== the human token gate, against the real bin/board (T-390) =="
HSDIR="$TMP/harness-home"; mkdir -p "$HSDIR/.codex" "$HSDIR/.grok" "$TMP/fakebin"
echo '{}' > "$HSDIR/.grok/active_sessions.json"
cat > "$TMP/fakebin/pass" <<'PASSSTUB'
#!/usr/bin/env bash
case "$1" in board/human-token) echo STUB-HUMAN ;; board/token) echo STUB-AGENT ;; *) exit 1 ;; esac
PASSSTUB
chmod +x "$TMP/fakebin/pass"
sed -n '1,/^\[ -n "\$BOARD_HUMAN_TOKEN" \] && BOARD_TOKEN="\$BOARD_HUMAN_TOKEN"$/p' "$SRC/bin/board" > "$TMP/hdr.sh"
grep -q 'BOARD_TOKEN="\$BOARD_HUMAN_TOKEN"' "$TMP/hdr.sh" \
  && ok "the real bin/board header was extracted for these checks" \
  || no "could not extract bin/board's header — the checks below would test nothing" ""
echo 'case "$BOARD_TOKEN" in STUB-HUMAN) echo human ;; STUB-AGENT) echo agent ;; *) echo other ;; esac' >> "$TMP/hdr.sh"
tok_as() {  # env assignments -> which token the SHIPPED header selects
  env -u CLAUDE_CODE_SESSION_ID -u ANTIGRAVITY_AGENT -u ANTIGRAVITY_CONVERSATION_ID \
      -u GROK_SESSION_ID -u GROK_CLI -u CODEX_SESSION_ID -u CODEX_HOME -u BOARD_HARNESS \
      -u BOARD_TOKEN -u BOARD_HUMAN_TOKEN -u BOARD_AS_HUMAN -u BOARD_URL \
      HOME="$HSDIR" PATH="$TMP/fakebin:$PATH" "$@" bash "$TMP/hdr.sh" 2>/dev/null | tail -1
}
# §3.7, the direction that must never break: an agent must not end up holding it.
[ "$(tok_as CLAUDE_CODE_SESSION_ID=x)" = agent ] \
  && ok "a live claude-code session gets the agent token" || no "claude-code session got the human token" "$(tok_as CLAUDE_CODE_SESSION_ID=x)"
[ "$(tok_as BOARD_HARNESS=grok)" = agent ] \
  && ok "an explicitly declared harness gets the agent token" || no "declared harness got the human token" "$(tok_as BOARD_HARNESS=grok)"
# A codex agent sets NEITHER CODEX_SESSION_ID (not a real variable) nor CODEX_HOME by
# default. Env evidence alone misses it entirely; the installed-tool probe is what catches
# it, which is why this fails closed on both kinds of evidence at once.
[ "$(tok_as)" = agent ] \
  && ok "a codex/grok agent with no session variable still gets the agent token" \
  || no "an agent with no session variable reached the human token (§3.7 broken)" "$(tok_as)"
# And the direction T-390 was filed for: the owner has to be able to get at it.
[ "$(tok_as BOARD_AS_HUMAN=1)" = human ] \
  && ok "BOARD_AS_HUMAN=1 gets the owner the human token despite installed harnesses" \
  || no "the owner cannot reach the human token even when saying so" "$(tok_as BOARD_AS_HUMAN=1)"
# On a machine with no harness installed at all, no ceremony should be needed.
CLEANH="$TMP/clean-home"; mkdir -p "$CLEANH"
[ "$(env -u CLAUDE_CODE_SESSION_ID -u ANTIGRAVITY_AGENT -u ANTIGRAVITY_CONVERSATION_ID \
      -u CODEX_HOME -u CODEX_SESSION_ID -u GROK_SESSION_ID \
      -u GROK_CLI -u BOARD_HARNESS -u BOARD_TOKEN -u BOARD_HUMAN_TOKEN -u BOARD_AS_HUMAN -u BOARD_URL \
      HOME="$CLEANH" PATH="$TMP/fakebin:$PATH" bash "$TMP/hdr.sh" 2>/dev/null | tail -1)" = human ] \
  && ok "with no harness installed or running, the owner just gets the human token" \
  || no "the owner is locked out on a clean machine" ""
# An explicitly exported token always wins, which is how a deliberate caller passes one in.
[ "$(tok_as BOARD_HUMAN_TOKEN=STUB-HUMAN CLAUDE_CODE_SESSION_ID=x)" = human ] \
  && ok "an explicitly exported BOARD_HUMAN_TOKEN wins over the sniffing" || no "exported human token ignored" ""

# The repository slug a PR is opened against comes from the git remote, because the task's
# `repo` field is free text and is "." for a single-repo project — `$FORGE_ORG/.` is not a
# repository, and the forge refused it.
#
# Like the human-token checks above, this extracts the SHIPPED block from bin/board and
# runs it, with a stubbed `git` answering the one call it makes. The first version of this
# section defined its own slug_of()/shaped() copies; review broke the real regex in
# bin/board and the suite stayed green, which is the whole lesson of this task repeated one
# commit later.
echo "== the PR slug comes from the remote, and is shape-checked (T-390) =="
sed -n '/slug=\$(git -C "\$wt" remote get-url origin/,/|| slug="\${FORGE_ORG/p' \
  "$SRC/bin/board" > "$TMP/slugblock.sh"
grep -q 'FORGE_ORG' "$TMP/slugblock.sh" && grep -q 'remote get-url' "$TMP/slugblock.sh" \
  && ok "the real slug block was extracted from bin/board for these checks" \
  || no "could not extract the slug block — the checks below would test nothing" "$(cat "$TMP/slugblock.sh")"
cat > "$TMP/fakebin/git" <<'GITSTUB'
#!/usr/bin/env bash
printf '%s\n' "$FAKE_REMOTE"
GITSTUB
chmod +x "$TMP/fakebin/git"
slug_from() {  # a remote URL -> the slug the SHIPPED block derives
  FAKE_REMOTE="$1" PATH="$TMP/fakebin:$PATH" \
    bash -c 'wt=/x; FORGE_ORG=fallbackorg; repo=fallbackrepo
             . "'"$TMP"'/slugblock.sh"
             printf "%s\n" "$slug"' 2>/dev/null
}
[ "$(slug_from 'https://github.com/knobo/next.git')" = "knobo/next" ] \
  && ok "https remote -> org/repo" || no "https remote" "$(slug_from 'https://github.com/knobo/next.git')"
[ "$(slug_from 'git@github.com:knobo/next.git')" = "knobo/next" ] \
  && ok "ssh remote -> org/repo" || no "ssh remote" "$(slug_from 'git@github.com:knobo/next.git')"
# The point of the shape check: anything that is not org/repo must fall back to the
# manifest rather than be handed to the forge as --repo.
[ "$(slug_from '')" = "fallbackorg/fallbackrepo" ] \
  && ok "no remote falls back to the manifest instead of reaching the forge" \
  || no "empty remote" "$(slug_from '')"
[ "$(slug_from 'not-a-url-at-all')" = "fallbackorg/fallbackrepo" ] \
  && ok "a remote with no org/repo shape falls back instead of reaching the forge" \
  || no "shapeless remote" "$(slug_from 'not-a-url-at-all')"

echo "== board without a manifest dies with a message, not unbound variable (T-67) =="
NOMAN=$(cd "$TMP" && "$SRC/bin/board" start 2>&1; echo "rc=$?")
check "start without a manifest: a message, no unbound variable" \
  "$(jq -nc --arg o "$NOMAN" '{o:$o}')" \
  '(.o|contains("No project.yaml")) and (.o|contains("unbound")|not) and (.o|contains("rc=1"))'

echo "== board help: authored text, not raw source (T-289) =="
HELPTOP=$(env -u BOARD_HUMAN -u BOARD_URL -u BOARD_AGENT_ID "$SRC/bin/board" help 2>&1)
HELPTASK=$(env -u BOARD_HUMAN -u BOARD_URL -u BOARD_AGENT_ID "$SRC/bin/board" help task 2>&1)
if grep -qE ';;|\$\(' <<<"$HELPTOP"; then no "board help has no shell syntax" "$HELPTOP"
else ok "board help has no shell syntax"; fi
if grep -qE ';;|\$\(' <<<"$HELPTASK"; then no "board help task has no shell syntax" "$HELPTASK"
else ok "board help task has no shell syntax"; fi
# Derived from the real top-level case labels, not the help table — mirrors TASK_SUBS
# below, so a top-level command added or removed (e.g. T-352 dropped test/test-level/
# tests, T-466 added grant/revoke/grants) fails this instead of the table silently
# drifting from the case statement again.
TOPLEVEL_SUBS=$(awk '/^case "\$cmd" in$/{f=1; next} f && /^esac$/{exit} f && /^[a-zA-Z0-9_|.-]+\)$/' "$SRC/bin/board" \
  | sed 's/)$//' | tr '|' '\n' | grep -v '^-' | sort -u)
TOP_LISTED=$(awk '/^HELP_TOPLEVEL=/{f=1; next} f && /^EOF$/{exit} f' "$SRC/bin/board" \
  | awk -F'::' '{print $1}' | tr '|' '\n' | sort -u)
TOP_MISSING=""
for s in $TOPLEVEL_SUBS; do grep -qx -- "$s" <<<"$TOP_LISTED" || TOP_MISSING="$TOP_MISSING $s"; done
[ -z "$TOP_MISSING" ] && ok "board help lists every top-level command ($(wc -w <<<"$TOPLEVEL_SUBS") found)" \
  || no "board help lists every top-level command" "missing:$TOP_MISSING"
# Derived from the real case statement, not the help table — so a new task subcommand
# added without help text fails this instead of the check trusting its own list.
TASK_SUBS=$(awk '/^task\|tasks\)/{f=1; next} f && /^[a-zA-Z][a-zA-Z_-]*(\|[a-zA-Z_-]+)*\)$/{exit} f' "$SRC/bin/board" \
  | grep -oP '^\s{4}\K[a-zA-Z][a-zA-Z_-]*(?=\))' | sort -u)
# Match the actual listed token (`board task <name> ...`), not a raw substring — a
# subcommand's own description text can otherwise contain another subcommand's name.
LISTED=$(sed -n 's/^  board task \([a-zA-Z_-]*\).*/\1/p' <<<"$HELPTASK" | sort -u)
MISSING=""
for s in $TASK_SUBS; do grep -qx -- "$s" <<<"$LISTED" || MISSING="$MISSING $s"; done
[ -z "$MISSING" ] && ok "board help task lists every task subcommand ($(wc -w <<<"$TASK_SUBS") found)" \
  || no "board help task lists every task subcommand" "missing:$MISSING"

# Every --flag a help row promises must actually be read by that subcommand's own case
# body — a mismatch here is exactly the T-289 bug class (deploy documented a positional
# <env> that the body never read; merged omitted --sha entirely). Derived from the real
# case body text, not from a second hand-kept list, so drift fails this instead of trusting
# itself.
TASK_REGION=$(awk '/^task\|tasks\)/{f=1; next} f && /^[a-zA-Z][a-zA-Z_-]*(\|[a-zA-Z_-]+)*\)$/{exit} f' "$SRC/bin/board")
SIMPLIFY_PY=$(cat "$SRC/bin/simplify.py" 2>/dev/null)
FLAG_MISS=""
for sub in $TASK_SUBS; do
  # The block from this subcommand's case label up to the next one (or the closing esac).
  block=$(awk -v n="$sub" '
    grab && ($0 ~ "^    [a-zA-Z][a-zA-Z0-9_-]*\\)") {exit}
    grab && ($0 ~ "^  esac") {exit}
    grab {print}
    $0 ~ "^    "n"\\)" {grab=1; print}
  ' <<<"$TASK_REGION")
  # `simplify` forwards "$@" untouched to simplify.py's own argparse — the case body never
  # dereferences a single flag by name, so check the script that actually parses them.
  [ "$sub" = simplify ] && block="$SIMPLIFY_PY"
  row=$(grep -E "^  board task $sub([^a-zA-Z0-9_-]|\$)" <<<"$HELPTASK")
  for flag in $(grep -oE -- '--[a-zA-Z][a-zA-Z0-9-]*' <<<"$row"); do
    field=${flag#--}; field=${field//-/_}
    case "$sub:$flag" in
      # --title is sent through untouched to the API (with_agent/with_project forward the
      # whole body); bin/board itself never dereferences it, so there is no literal to grep.
      create:--title) continue ;;
      # The planning fields travel the same way, validated by the board (plan_fields).
      create:--kind|create:--after|create:--milestone|create:--human) continue ;;
    esac
    if grep -qE -- "[.\"\$]$field\\b" <<<"$block"; then continue; fi
    # --project is handled by the shared with_project/project_name idiom, not a per-command
    # `.project` read.
    if [ "$field" = project ] && grep -qE 'with_project|project_name' <<<"$block"; then continue; fi
    # --cmd is the same shape: parse() collects it and body() folds it into the request,
    # once for every subcommand (T-500). There is no per-command literal to grep for.
    if [ "$field" = cmd ] && grep -qE '\bbody\b' <<<"$block"; then continue; fi
    if grep -qF -- "$flag" <<<"$block"; then continue; fi
    FLAG_MISS="$FLAG_MISS $sub:$flag"
  done
done
[ -z "$FLAG_MISS" ] && ok "board help task: every documented --flag is read by its case body" \
  || no "board help task: every documented --flag is read by its case body" "missing:$FLAG_MISS"

echo "== board task deploy: a stray positional env dies loudly, never silently defaults to dev (T-289) =="
DEPLOY_RC=0
env -u BOARD_HUMAN -u BOARD_AGENT_ID "$SRC/bin/board" task deploy T-does-not-exist prod >/dev/null 2>&1 || DEPLOY_RC=$?
[ "$DEPLOY_RC" -ne 0 ] && ok "board task deploy <id> <positional-env> exits non-zero" \
  || no "board task deploy <id> <positional-env> exits non-zero" "exit code was 0 — env silently defaulted"

echo "== registration, capabilities, heartbeat =="
A=$(api POST /agents '{"project":"demo","harness":"claude-code","host":"host-a","model":"claude-fable-5-1","session":"s1","capabilities":["browser-test","playwright"]}')
check "register returns an id + grants from the policy" "$A" '.id and (.grants|index("merge"))'
AID=$(jq -r .id <<<"$A")
A2=$(api POST /agents '{"project":"demo","harness":"claude-code","host":"host-a","session":"s1"}')
[ "$(jq -r .id <<<"$A2")" = "$AID" ] && ok "register is idempotent on the session" || no "register idempotent" "$A2"
check "re-registration keeps capabilities and model" "$(api GET '/status?project=demo')" \
  '.projects[0].agents[] | select(.id=="'"$AID"'") | (.capabilities|contains("browser-test")) and (.model!=null)' 
B=$(api POST /agents '{"project":"demo","harness":"codex","host":"host-b","model":"gpt","session":"s2","capabilities":["browser-test"]}')
BID=$(jq -r .id <<<"$B")
check "codex does not get the merge grant" "$B" '(.grants|index("merge"))|not'
check "heartbeat with a window list" "$(api POST /agents/$AID/heartbeat '{"ctx_pct":41.2,"budget":[{"window":"5h","used_pct":63,"resets_at":"2026-09-07T09:00:00Z"},{"window":"7d","used_pct":22}]}')" '.ok'
# A string where the list should be would have been silently ignored — the worst failure a
# quota field can have: the agent thinks it is reporting, the board sees nothing, and the
# stop rule disappears.
check "a budget that is not a list is refused, not silently ignored" \
  "$(api POST /agents/$AID/heartbeat '{"budget":"5h=63"}')" '.error'
# Gammel, Claude-formet statuslinje-hook skal fortsatt telle — ellers gir en hook som ikke
# er oppdatert stille kvote-blackout i det board.py rulles ut.
api POST /agents/$BID/heartbeat '{"rl5_pct":10,"rl7_pct":55}' >/dev/null
check "an old rl5/rl7 report is translated into the 5h/7d windows" "$(api GET '/status?project=demo')" \
  '[.projects[0].agents[]|select(.id=="'"$BID"'")][0].budget | (map(.window)|sort)==["5h","7d"]'
check "caps --add" "$(api PUT /agents/$AID/capabilities '{"add":["kubectl-dev"]}')" '.capabilities|index("kubectl-dev")'
check "preference" "$(api PUT /agents/$BID/preference '{"preference":"implementer"}')" '.preference=="implementer"'
check "project phase" "$(hum POST /projects '{"project":"demo","phase":"launch","goal":"users"}')" '.phase=="launch"'

# Quota: the ceilings are the human's, per WINDOW NAME; the number is per account — the
# highest per name.
S=$(api GET '/status?project=demo')
check "the ceilings come from the policy's budget.ceilings" "$S" \
  '.projects[0].budget.ceilings=={"5h":85,"7d":75}'
# "Per account" means per HARNESS account: codex and grok do not share Anthropic's windows
# with the Claude agents. /status shows the Claude fleet's numbers.
check "windows are the HIGHEST per name within the same harness (quota is per account)" "$S" \
  '.projects[0].budget.windows=={"5h":63,"7d":22}'

# T-164 review (score 92): a window name ONE agent in ONE project reports must not stop the
# agents in ANOTHER project that lacks that name in its ceilings. The suite reports such a
# name itself, so against a production board this used to signal stop to the whole fleet.
C=$(api POST /agents '{"project":"otherproject","harness":"grok","host":"host-b","model":"grok-4","session":"s3"}')
CID=$(jq -r .id <<<"$C")
api POST /agents/$CID/heartbeat '{"budget":[{"window":"9t","used_pct":99}]}' >/dev/null
check "an unknown window name in one project does not stop agents in another" \
  "$(api GET '/status?project=demo')" \
  '[.projects[0].agents[]|select(.id=="'"$AID"'")] | length==1 and .[0].stop==null'
check "but the agent that reports a ceiling-less window ITSELF is stopped" \
  "$(api GET '/status?project=otherproject')" \
  '[.projects[0].agents[]|select(.id=="'"$CID"'")][0].stop|test("9t")'

# Over the ceiling: stop, with a reason — and it applies per account, not per session.
api POST /agents/$BID/heartbeat '{"budget":[{"window":"7d","used_pct":80}]}' >/dev/null
SB=$(api GET '/status?project=demo')
check "a window over its ceiling stops the agent, with the window name in the reason" "$SB" \
  '[.projects[0].agents[]|select(.id=="'"$BID"'")][0].stop|test("7d")'
# Naboen stoppes bare innen samme harness-konto. BID er codex, AID er claude-code.
check "…but the codex reading does not stop a claude agent" "$SB" \
  '[.projects[0].agents[]|select(.id=="'"$AID"'")][0].stop == null'
CC2=$(api POST /agents '{"project":"demo","harness":"claude-code","host":"h2","session":"cc2"}' | jq -r .id)
api POST "/agents/$CC2/heartbeat" '{"budget":[{"window":"7d","used_pct":95}]}' >/dev/null
check "…but ANOTHER claude agent's reading does stop it (quota is per account)" \
  "$(api GET '/status?project=demo')" \
  '[.projects[0].agents[]|select(.id=="'"$AID"'")][0].stop|test("7d")'
api POST "/agents/$CC2/finished" '{"reason":"conformance"}' >/dev/null

# Review-funn 85/80: hooken sender {window:"5h", used_pct:null} hver gang rate_limits
# mangler i statuslinje-payloaden. Skrev tavla den, ville en agent som nettopp meldte 80%
# se ut som et harness uten kvoteintrospeksjon — stoppet med feil grunn, eller sluppet fri.
api POST /agents/$BID/heartbeat '{"budget":[{"window":"5h","used_pct":null},{"window":"7d","used_pct":null}]}' >/dev/null
check "a missing reading does not erase the previous one" "$(api GET '/status?project=demo')" \
  '[.projects[0].agents[]|select(.id=="'"$BID"'")][0].budget | map(select(.window=="7d"))[0].used_pct==80'
# Vindusnavn er ikke case-sensitivt: «5H» og «5h» er samme vindu, ellers ryker maksen per konto.
api POST /agents/$AID/heartbeat '{"budget":[{"window":"5H","used_pct":70}]}' >/dev/null
check "window names are case-insensitive — otherwise «5H» is a window with no ceiling" \
  "$(api GET '/status?project=demo')" '.projects[0].budget.windows["5h"]==70'

# A harness without quota introspection: an empty list is an honest value, but not free rein.
F=$(api POST /agents '{"project":"fallbackproject","harness":"codex","host":"host-b","model":"gpt","session":"s5"}')
FID=$(jq -r .id <<<"$F")
api POST /agents/$FID/heartbeat '{"budget":[]}' >/dev/null
check "an agent with no quota report may run to the fallback ceiling" \
  "$(api GET '/status?project=fallbackproject')" \
  '[.projects[0].agents[]|select(.id=="'"$FID"'")] | length==1 and .[0].stop==null'
FT=$(api POST /tasks "{\"agent\":\"$FID\",\"project\":\"fallbackproject\",\"title\":\"one\"}" | jq -r .id)
api POST /tasks/$FT/claim "{\"agent\":\"$FID\"}" >/dev/null
check "…and is stopped by the fallback ceiling once the tasks are used up" \
  "$(api GET '/status?project=fallbackproject')" \
  '[.projects[0].agents[]|select(.id=="'"$FID"'")][0].stop|test("fallback")'
# ...but a harness that SAYS it reports quota (reports-quota from `board probe`) and simply
# has not managed to send yet — pod just restarted, or in the middle of a long subagent with
# no statusline render — must not be stopped with "reports no quota".
Q=$(api POST '/agents' '{"project":"fallbackproject","harness":"claude-code","host":"host-a","session":"s7","capabilities":["reports-quota"]}')
QID=$(jq -r .id <<<"$Q")
check "reports-quota with no reading yet is «do not know yet», not a stop" \
  "$(api GET '/status?project=fallbackproject')" \
  '[.projects[0].agents[]|select(.id=="'"$QID"'")] | length==1 and .[0].stop==null'
api POST /agents/$QID/finished '{"reason":"conformance done"}' >/dev/null
api POST /tasks/$FT/release "{\"agent\":\"$FID\"}" >/dev/null
api POST /tasks/$FT/done "{\"agent\":\"$FID\",\"no_merge\":true}" >/dev/null
api POST /agents/$FID/finished '{"reason":"conformance done"}' >/dev/null

# T-428 (assumes Q-249 default): quota unspent at reset is lost, so over the last 25 % of a
# window before resets_at the ceiling rises linearly toward 100. Own harness, so no other
# agent's 7d reading leaks in.
RID=$(api POST /agents '{"project":"rampproject","harness":"ramp","host":"h","session":"r1"}' | jq -r .id)
rstop() { api POST /agents/$RID/heartbeat "{\"budget\":[{\"window\":\"7d\",\"used_pct\":70$1}]}" >/dev/null
  api GET '/status?project=rampproject' | jq -c '.projects[0].agents[]|select(.id=="'"$RID"'")'; }
check "7d at 70% of 60, resets in 6 days: ceiling unchanged → stop" \
  "$(rstop ",\"resets_at\":\"$(date -u -d '+6 days' +%FT%TZ)\"")" \
  '(.stop|test("60% ceiling")) and .effective_ceilings["7d"]==60'
check "…resets in 12 hours: effective ceiling ~89 → no stop" \
  "$(rstop ",\"resets_at\":$(date -u -d '+12 hours' +%s)")" \
  '.stop==null and .effective_ceilings["7d"]>88 and .effective_ceilings["7d"]<90'
# review 55: the HTML /status meter must draw THIS agent's effective (ramped) ceiling,
# not the raw policy 60 — otherwise the page shows red/over for an agent agent_stop
# still lets run.
EFF7D=$(api GET '/status?project=rampproject' | jq -r '.projects[0].agents[]|select(.id=="'"$RID"'")|.effective_ceilings["7d"]')
curl -sL -H "Authorization: Bearer $TOKEN" "$BOARD_URL/status?project=rampproject" > "$TMP/ramp-status.html"
TICK=$(python3 -c "
import re
html = open('$TMP/ramp-status.html').read()
# One agent = one line now, and its id sits in the trailing .ag-id span rather than in a
# bold heading. The property under test is unchanged: the tick this agent's meter draws
# must be ITS ramped ceiling, not the raw policy number.
blocks = re.split(r\"(?=<div class='ag' data-agent)\", html)
blk = next((b for b in blocks if '>' + '$RID' + '<' in b), '')
mm = re.search(r\"<span class=k>7d</span>.*?data-c='([0-9.]+)'\", blk, re.S)
print(mm.group(1) if mm else -1)
")
check "…HTML /status meter draws the ramped ceiling, not raw 60" \
  "$(jq -nc --argjson tick "${TICK:--1}" --argjson eff "$EFF7D" '{tick:$tick, eff:($eff|round)}')" \
  '.tick==.eff and .tick>88'
check "…no resets_at: fixed ceiling → stop" "$(rstop "")" \
  '(.stop|test("7d")) and .effective_ceilings["7d"]==60'
check "…naive ISO resets_at (no offset) in 12 hours: read as UTC, /status 200, ramped" \
  "$(rstop ",\"resets_at\":\"$(date -u -d '+12 hours' +%FT%T)\"")" \
  '.stop==null and .effective_ceilings["7d"]>88'
check "…garbage resets_at is dropped at ingest: fixed ceiling → stop" \
  "$(rstop ",\"resets_at\":\"not-a-time\"")" \
  '(.stop|test("7d")) and .effective_ceilings["7d"]==60 and (.budget[0]|has("resets_at")|not)'
check "…resets_at already past: no ramp → stop" \
  "$(rstop ",\"resets_at\":$(date -u -d '-1 hour' +%s)")" \
  '(.stop|test("7d")) and .effective_ceilings["7d"]==60'
api POST /agents/$RID/finished '{"reason":"conformance done"}' >/dev/null
UID_=$(api POST /agents '{"project":"rampproject","harness":"ramp2","host":"h","session":"u1"}' | jq -r .id)
api POST /agents/$UID_/heartbeat "{\"budget\":[{\"window\":\"session\",\"used_pct\":70,\"resets_at\":\"$(date -u -d '+1 hour' +%FT%TZ)\"}]}" >/dev/null
check "unknown window name near reset: length unknown → no ramp" \
  "$(api GET '/status?project=rampproject' | jq -c '.projects[0].agents[]|select(.id=="'"$UID_"'")')" \
  '.effective_ceilings.session==60 and (.stop|test("session"))'
api POST /agents/$UID_/finished '{"reason":"conformance done"}' >/dev/null

SA=$(api GET '/status?project=otherproject')
check "a project with no budget line has no ceiling — stop, not free rein" "$SA" \
  '.projects[0].budget.ceilings=={}'
# ...but the stop has to say WHY. Otherwise the fleet stops with no reason given on the day
# board.py is deployed before the line has been added to board-policy.json.
check "a missing ceiling is flagged, saying what the human has to do" "$SA" \
  '.projects[0].budget.ceilings_missing==true and (.projects[0].budget.note|test("board-policy.json"))'
api POST /agents '{"project":"zerobudget","harness":"claude-code","host":"host-b","session":"s4"}' >/dev/null
check "a ceiling deliberately set to 0 is NOT «missing»" "$(api GET '/status?project=zerobudget')" \
  '.projects[0].budget.ceilings=={"7d":0} and (.projects[0].budget|has("ceilings_missing")|not)'
# The live board-policy.json is hand-edited on the host and never deployed. If the old
# rl7_ceiling shape were lost here, the rollout would have made the ceiling unknown to the
# entire fleet.
api POST /agents '{"project":"oldshape","harness":"claude-code","host":"host-b","session":"s6"}' >/dev/null
check "an old rl7_ceiling in the policy is translated to ceilings.7d" \
  "$(api GET '/status?project=oldshape')" \
  '.projects[0].budget.ceilings["7d"]==60 and (.projects[0].budget|has("ceilings_missing")|not)'

echo "== tasks =="
T=$(api POST /tasks "{\"agent\":\"$AID\",\"project\":\"demo\",\"repo\":\"web\",\"title\":\"a button\",\"requires\":[\"browser-test\"],\"needs_grants\":[\"merge\"],\"touches\":[\"src/a\"],\"risk\":\"high\",\"priority\":90}")
TID=$(jq -r .id <<<"$T"); check "task create" "$T" '.id and .status=="open"'
check "task next matches capabilities" "$(api GET "/tasks/next?agent=$AID")" ".id==\"$TID\""
# The right assertion: codex does not get THIS task. That the queue is entirely empty is an
# assumption about an empty system, and the suite must be able to run against a board with
# other work on it.
check "task next hides what the agent lacks the grant for" "$(api GET "/tasks/next?agent=$BID")" \
  ".id != \"$TID\""
check "claim" "$(api POST /tasks/$TID/claim "{\"agent\":\"$AID\"}")" ".owner==\"$AID\" and .lease_until"
check "a double claim gives a 409" "$(api POST /tasks/$TID/claim "{\"agent\":\"$BID\"}")" '.error'
check "progress" "$(api POST /tasks/$TID/progress "{\"agent\":\"$AID\",\"worktree\":\"/wt/x\",\"branch\":\"t/$TID\",\"pr\":\"web#201\",\"note\":\"draft\"}")" '.ok'
# Dispatch-loggen: rolle:modell, validert. Halvstrukturert logg er verre enn ingen.
api POST /tasks/$TID/progress "{\"agent\":\"$AID\",\"dispatch\":\"implementer:sonnet\"}" >/dev/null
api POST /tasks/$TID/progress "{\"agent\":\"$AID\",\"dispatch\":\"reviewer:opus\",\"result\":\"3 findings\"}" >/dev/null
check "a dispatch without tokens yields an incomplete sum" "$(api GET /tasks/$TID)" \
  '.cost.complete==false and .cost.dispatches==2 and .cost.tokens==0'
check "the dispatch chain is on the task, in order" "$(api GET /tasks/$TID)" \
  '(.dispatches|length)==2 and .dispatches[0].role=="implementer" and .dispatches[0].model=="sonnet"
   and .dispatches[1].model=="opus" and .dispatches[1].result=="3 findings"'
api POST /tasks/$TID/progress "{\"agent\":\"$AID\",\"dispatch\":\"implementer:sonnet\",\"tokens\":100}" >/dev/null
api POST /tasks/$TID/progress "{\"agent\":\"$AID\",\"dispatch\":\"reviewer:opus\",\"tokens\":25}" >/dev/null
check "cost sums tokens per model" "$(api GET /tasks/$TID)" \
  '.cost.tokens==125 and .cost.by_model.sonnet==100 and .cost.by_model.opus==25'
# SKILL.md asks for a log both before and after the same dispatch. That is still TWO
# dispatches, not four — and with the token count in place the sum is complete.
check "logging before and after counts one dispatch, not two" "$(api GET /tasks/$TID)" \
  '.cost.dispatches==2 and .cost.complete==true and (.dispatches|length)==2
   and .dispatches[0].tokens==100 and .dispatches[1].result=="3 findings"'
# ...men en NY runde med samme rolle:modell er en ny dispatch, ikke et sent tokentall.
api POST /tasks/$TID/progress "{\"agent\":\"$AID\",\"dispatch\":\"implementer:sonnet\"}" >/dev/null
check "a new round with the same role:model is a new dispatch" "$(api GET /tasks/$TID)" \
  '.cost.dispatches==3 and .cost.complete==false and .cost.tokens==125'
api POST /tasks/$TID/progress "{\"agent\":\"$AID\",\"dispatch\":\"implementer:sonnet\",\"tokens\":7}" >/dev/null
check "and round two is closed by its own token count" "$(api GET /tasks/$TID)" \
  '.cost.dispatches==3 and .cost.complete==true and .cost.by_model.sonnet==107'
check "tokens without a dispatch are refused" \
  "$(api POST /tasks/$TID/progress "{\"agent\":\"$AID\",\"tokens\":5}")" '.error'
check "tokens that are not a number are refused" \
  "$(api POST /tasks/$TID/progress "{\"agent\":\"$AID\",\"dispatch\":\"lookup:haiku\",\"tokens\":\"mye\"}")" '.error'
check "a malformed dispatch is refused" \
  "$(api POST /tasks/$TID/progress "{\"agent\":\"$AID\",\"dispatch\":\"sonnet\"}")" '.error'
check "an unknown dispatch role is refused" \
  "$(api POST /tasks/$TID/progress "{\"agent\":\"$AID\",\"dispatch\":\"koordinator:opus\"}")" '.error'
# Reviewen kommer fra BID, ikke eieren AID: en fersk agent er hele poenget med steg 8.
check "review result" "$(api POST /tasks/$TID/review "{\"agent\":\"$BID\",\"open\":0,\"fixed\":2}")" '.ok'
check "PATCH repo and priority" "$(api PATCH /tasks/$TID "{\"agent\":\"$AID\",\"repo\":\"web2\",\"priority\":10}")" \
  '.repo=="web2" and .priority==10'
check "PATCH touches and risk" "$(api PATCH /tasks/$TID "{\"agent\":\"$AID\",\"touches\":[\"src/b\"],\"risk\":\"low\"}")" \
  '.risk=="low" and (.touches|fromjson)==["src/b"]'
# Restore what the PATCH tests changed: later checks verify the merge in the repo, and
# `web2` does not exist on disk.
api PATCH /tasks/$TID "{\"agent\":\"$AID\",\"risk\":\"high\",\"repo\":\"web\"}" >/dev/null
check "PATCH refuses status" "$(api PATCH /tasks/$TID "{\"agent\":\"$AID\",\"status\":\"done\"}")" '.error'
check "PATCH refuses owner" "$(api PATCH /tasks/$TID "{\"agent\":\"$AID\",\"owner\":\"x\"}")" '.error'
PAT=$(api POST /agents '{"project":"demo","harness":"codex","host":"h","session":"patchtest","capabilities":[]}' | jq -r .id)
check "PATCH is refused from an agent that does not own the task" \
  "$(api PATCH /tasks/$TID "{\"agent\":\"$PAT\",\"risk\":\"low\"}")" '.error'
check "and the risk is unchanged after the attempt" "$(api GET "/tasks/$TID")" '.risk=="high"'
api POST "/agents/$PAT/finished" '{"reason":"conformance"}' >/dev/null
check "PATCH refuses merge_sha" "$(api PATCH /tasks/$TID "{\"agent\":\"$AID\",\"merge_sha\":\"abc\"}")" '.error'
check "task show has a timeline and owner state" "$(api GET /tasks/$TID)" \
  '(.events|length>0) and ((.events|map(.type)|index("task.progress")) != null) and .owner_status and .phase'

if [ "$OWN_SERVER" = 1 ]; then
echo "== gate (phase launch, risk=high) =="
G=$(api GET "/tasks/$TID/gate/merge?agent=$AID")
# DESIGN.md §8: the gate was "only an echo of the owner's word". A coordinator once set a
# review result on its OWN task and the gate let it through.
SELFR=$(api POST /tasks "{\"agent\":\"$AID\",\"project\":\"demo\",\"repo\":\"web\",\"title\":\"self review\"}" | jq -r .id)
api POST "/tasks/$SELFR/claim" "{\"agent\":\"$AID\"}" >/dev/null
api POST "/tasks/$SELFR/review" "{\"agent\":\"$AID\",\"open\":0}" >/dev/null
# Knut 14.12: AID is a fable agent, and a strong model (opus/fable) may review its own work.
check "a fable owner's own review counts at the gate" \
  "$(api GET "/tasks/$SELFR/gate/merge?agent=$AID")" \
  '(.reasons//[]|join(" ")|test("set by the owner itself"))|not'
# A weak-model owner (BID, model "gpt") still cannot review itself past the gate.
SELFW=$(api POST /tasks "{\"agent\":\"$BID\",\"project\":\"demo\",\"repo\":\"web\",\"title\":\"weak self review\"}" | jq -r .id)
api POST "/tasks/$SELFW/claim" "{\"agent\":\"$BID\"}" >/dev/null
api POST "/tasks/$SELFW/review" "{\"agent\":\"$BID\",\"open\":0}" >/dev/null
check "a weak-model owner cannot review its own task past the gate" \
  "$(api GET "/tasks/$SELFW/gate/merge?agent=$BID")" \
  '.ok==false and (.reasons|join(" ")|test("set by the owner itself"))'
api POST "/tasks/$SELFW/review" "{\"agent\":\"$AID\",\"open\":0}" >/dev/null
check "another agent's review opens it" \
  "$(api GET "/tasks/$SELFW/gate/merge?agent=$BID")" \
  '(.reasons//[]|join(" ")|test("set by the owner itself"))|not'
api POST "/tasks/$SELFW/done" "{\"agent\":\"$BID\",\"no_merge\":true}" >/dev/null
api POST "/tasks/$SELFR/done" "{\"agent\":\"$AID\",\"no_merge\":true}" >/dev/null

# T-352: the human test stage is gone. Review done → the gate is open, in launch with
# risk=high and in live on every risk, with no human_test anywhere.
check "the gate opens in launch, risk=high, with review done and no human test" "$G" '.ok==true'
check "a test card is refused: the test stage is gone" \
  "$(api POST /questions "{\"agent\":\"$AID\",\"project\":\"demo\",\"kind\":\"test\",\"task\":\"$TID\",\"card\":{\"repo\":\"web\"}}")" '.error'
hum POST /projects '{"project":"demo","phase":"live"}' >/dev/null
check "the gate opens in live with review done and no human test" \
  "$(api GET "/tasks/$TID/gate/merge?agent=$AID")" '.ok==true'
hum POST /projects '{"project":"demo","phase":"launch"}' >/dev/null
check "and the old /tests page is gone" \
  "$(jq -nc --arg c "$(curl -s -o /dev/null -w '%{http_code}' -H "Authorization: Bearer $TOKEN" "$BOARD_URL/tests")" '{c:$c}')" '.c!="200"'

check "the gate refuses an agent without the merge grant" "$(api GET "/tasks/$TID/gate/merge?agent=$BID")" '.ok==false'

echo "== merge, questions, messages =="
check "merge_requested" "$(api POST /tasks/$TID/merge_requested "{\"agent\":\"$AID\"}")" '.ok'
# merge mutex: while TID sits in `merging`, no other task may pass the gate
LK=$(api POST /tasks "{\"agent\":\"$AID\",\"project\":\"demo\",\"title\":\"lock test\"}" | jq -r .id)
api POST "/tasks/$LK/claim" "{\"agent\":\"$AID\"}" >/dev/null
api POST "/tasks/$LK/review" "{\"agent\":\"$BID\",\"open\":0}" >/dev/null
# The lock is released once the merge HAS landed: what remains (deploy, done)
# does not touch anyone else's branches, and done can wait on a human for hours.
api POST "/tasks/$TID/merge_verified" "{\"agent\":\"$AID\",\"sha\":\"deadbee\"}" >/dev/null
check "a merged task does not hold the lock while it waits for deploy/done" \
  "$(api GET "/tasks/$LK/gate/merge?agent=$AID")" \
  '(.reasons//[]|join(" ")|test("is merging right now"))|not'
python3 - "$TMP/board.db" "$TID" <<'RESETPY'
import sqlite3, sys
d = sqlite3.connect(sys.argv[1], timeout=5)
d.execute("UPDATE tasks SET merge_sha=NULL, status='merging' WHERE id=?", (sys.argv[2],))
d.commit()
RESETPY
check "the gate closes for another merge while one is in progress" \
  "$(api GET "/tasks/$LK/gate/merge?agent=$AID")" '.ok==false and (.reasons|join(" ")|test("is merging right now"))'
api POST "/tasks/$LK/done" "{\"agent\":\"$AID\",\"no_merge\":true}" >/dev/null   # do not release it: an unowned in_review would sort ahead of the next test
check "merge_verified" "$(api POST /tasks/$TID/merge_verified "{\"agent\":\"$AID\",\"sha\":\"3f2a1b9c4d5e6f708192a3b4c5d6e7f809a1b2c3\"}")" '.ok'
# An aborted merge could be reported as complete. The board cannot know whether the sha is
# on main (it has no working copy — bin/board checks that against origin/main), but it must
# refuse to store something that is NOT a sha (T-195).
check "merge_verified refuses something that is not a sha" \
  "$(api POST /tasks/$TID/merge_verified "{\"agent\":\"$AID\",\"sha\":\"merged ok\"}")" '.error'
check "merge_verified refuses an empty sha" \
  "$(api POST /tasks/$TID/merge_verified "{\"agent\":\"$AID\"}")" '.error'
check "done" "$(api POST /tasks/$TID/done "{\"agent\":\"$AID\"}")" '.ok'
check "archive" "$(api POST /tasks/$TID/archive "{\"agent\":\"$AID\",\"note\":\"arkivert\"}")" '.ok'
check "an archived task is hidden from an ordinary task list" "$(api GET '/tasks?project=demo')" "all(.tasks[]; .id != \"$TID\")"
check "an archived task is found with status=archived" "$(api GET '/tasks?project=demo&status=archived')" "any(.tasks[]; .id == \"$TID\")"
check "an archived task is found with all=1" "$(api GET '/tasks?project=demo&all=1')" "any(.tasks[]; .id == \"$TID\")"
Q=$(api POST /questions "{\"agent\":\"$AID\",\"project\":\"demo\",\"text\":\"A eller B?\",\"options\":[\"A\",\"B\"],\"default\":\"B\",\"deadline\":\"2026-09-07T08:00:00Z\"}")
QID=$(jq -r .id <<<"$Q"); check "ask returnerer umiddelbart" "$Q" '.id and .status=="open"'
check "answer" "$(hum POST /questions/$QID/answer '{"answer":"A","by":"human"}')" '.answer=="A"'
IN=$(api GET "/agents/$AID/inbox")
check "the inbox delivers the answer" "$IN" 'any(.questions[]; .answer=="A")'
check "the inbox empties after reading" "$(api GET "/agents/$AID/inbox")" '.questions|length==0'
# Junk guard: `board ask show` once put a question "show" in front of the human (Q-303).
check "a question that is just 'show' is refused" \
  "$(api POST /questions "{\"agent\":\"$AID\",\"project\":\"demo\",\"text\":\"show\"}")" '.error|test("no subcommands")'
check "a non-string title is a 400, not a 500" \
  "$(api POST /tasks "{\"agent\":\"$AID\",\"project\":\"demo\",\"title\":5}")" '.error|test("string")'
check "a short real question is accepted" \
  "$(api POST /questions "{\"agent\":\"$AID\",\"project\":\"demo\",\"text\":\"Merge it?\"}")" '.id'
check "'show Q-1' is refused as a question" \
  "$(api POST /questions "{\"agent\":\"$AID\",\"project\":\"demo\",\"text\":\"show Q-1\"}")" '.error'
check "a one-word task title is refused" \
  "$(api POST /tasks "{\"agent\":\"$AID\",\"project\":\"demo\",\"title\":\"list\"}")" '.error|test("mistyped")'
check "a proper sentence is accepted as a question" \
  "$(api POST /questions "{\"agent\":\"$AID\",\"project\":\"demo\",\"text\":\"Should the junk guard also cover comments?\"}")" '.id'
# Copyable code blocks: two fenced blocks -> two Kopier buttons, numbered, HTML escaped.
CBT=$(api POST /tasks "{\"agent\":\"$AID\",\"project\":\"demo\",\"title\":\"two commands for the owner\",\"human\":true,\"spec\":\"Run:\\n\\n\`\`\`sh\\necho one <script>alert(1)</script>\\n\`\`\`\\n\\nthen:\\n\\n\`\`\`sh\\necho two\\n\`\`\`\"}" | jq -r .id)
curl -sL -H "Authorization: Bearer $HUMAN_TOKEN" "$BOARD_URL/t/$CBT" > "$TMP/cb.html"
python3 - "$TMP/cb.html" <<'PY' && ok "a spec with two fenced blocks renders two Kopier buttons, escaped" || no "two copy buttons, escaped"
import sys; h = open(sys.argv[1]).read()
assert h.count("data-copy>Kopier</button>") == 2 and "sh 1/2" in h and "sh 2/2" in h, h[:200]
assert "<script>alert(1)" not in h and "&lt;script&gt;alert(1)" in h
PY
# A fence language named like an Object.prototype key must render, not throw.
PXT=$(api POST /tasks "{\"agent\":\"$AID\",\"project\":\"demo\",\"title\":\"proto fence task\",\"spec\":\"\`\`\`__proto__\\nx\\n\`\`\`\"}" | jq -r .id)
check "a __proto__ fence renders a code block" "$(curl -sL -H "Authorization: Bearer $HUMAN_TOKEN" "$BOARD_URL/t/$PXT" | jq -Rs '{h:.}')" '.h|test("data-lang=.__proto__.")'
grep -q "hasOwnProperty.call(KW" board.py && ok "the highlighter guards KW lookups" || no "the highlighter guards KW lookups"
# "Til deg": human tasks and open questions are the first thing on /status.
api POST /tasks "{\"agent\":\"$AID\",\"project\":\"demo\",\"title\":\"for-you human task\",\"human\":true}" >/dev/null
curl -sL -H "Authorization: Bearer $TOKEN" "$BOARD_URL/status?project=demo" > "$TMP/foryou.html"
python3 - "$TMP/foryou.html" <<'PY' && ok "/status opens with a Til deg section" || no "/status opens with a Til deg section"
import sys; h = open(sys.argv[1]).read(); i = h.find("id='for-you'")
assert i > 0 and "Til deg" in h and "Oppgaver til deg (" in h and "for-you human task" in h[i:] and "Spørsmål til deg (" in h[i:], h[:300]
PY
check "message agent→agent" "$(api POST /messages "{\"agent\":\"$AID\",\"to\":\"$BID\",\"project\":\"demo\",\"text\":\"regenerer typer\"}")" '.ok'
check "the message is in the recipient's inbox" "$(api GET "/agents/$BID/inbox")" '.messages[0].text=="regenerer typer"'
fi

echo "== append-only progress on done/archived (T-396) =="
# A subagent archived; the coordinator's --tokens then 409'd because owner is NULL.
# History cannot be amended, cost.complete stays false. The append is event-only.
AT=$(api POST /tasks "{\"agent\":\"$AID\",\"project\":\"demo\",\"title\":\"late tokens after archive\"}" | jq -r .id)
api POST /tasks/$AT/claim "{\"agent\":\"$AID\"}" >/dev/null
api POST /tasks/$AT/archive "{\"agent\":\"$AID\",\"note\":\"subagent archived\"}" >/dev/null
ARCH=$(api GET /tasks/$AT)
ARCH_UPD=$(jq -r .updated <<<"$ARCH")
sleep 1
# A different agent in the same project — the coordinator, not the last owner.
APP=$(apic POST /tasks/$AT/progress "{\"agent\":\"$BID\",\"dispatch\":\"tester:sonnet\",\"tokens\":98512,\"result\":\"x\"}")
check "append-only progress on an archived task is 200" "$APP" '.code==200 and .body.ok==true'
SHOW=$(api GET /tasks/$AT)
check "board task show returns the dispatch and cost includes the tokens" "$SHOW" \
  '.status=="archived" and (.dispatches|length)==1
   and .dispatches[0].role=="tester" and .dispatches[0].model=="sonnet"
   and .dispatches[0].tokens==98512 and .dispatches[0].result=="x"
   and .dispatches[0].actor=="'"$BID"'"
   and .cost.tokens==98512 and .cost.complete==true'
[ "$(jq -r .updated <<<"$SHOW")" = "$ARCH_UPD" ] && [ "$(jq -r .status <<<"$SHOW")" = archived ] \
  && ok "archived row status/updated are unchanged by the append" \
  || no "archived row status/updated are unchanged by the append" "$SHOW"
WT=$(apic POST /tasks/$AT/progress "{\"agent\":\"$BID\",\"worktree\":\"/wt/no\"}")
check "progress --worktree on an archived task is 400" "$WT" '.code==400 and .body.error'
SHOW2=$(api GET /tasks/$AT)
check "the archived row is untouched after the refused worktree" "$SHOW2" \
  '.status=="archived" and .worktree==null and .updated=="'"$ARCH_UPD"'"'

DT396=$(api POST /tasks "{\"agent\":\"$AID\",\"project\":\"demo\",\"title\":\"late tokens after done\"}" | jq -r .id)
api POST /tasks/$DT396/claim "{\"agent\":\"$AID\"}" >/dev/null
api POST /tasks/$DT396/done "{\"agent\":\"$AID\",\"no_merge\":true}" >/dev/null
DONE_UPD=$(jq -r .updated <<<"$(api GET /tasks/$DT396)")
sleep 1
DAPP=$(apic POST /tasks/$DT396/progress "{\"agent\":\"$BID\",\"dispatch\":\"tester:sonnet\",\"tokens\":7,\"result\":\"x\"}")
check "append-only progress on a done task is 200" "$DAPP" '.code==200 and .body.ok==true'
DSHOW=$(api GET /tasks/$DT396)
check "done: dispatch lands, status/updated unchanged" "$DSHOW" \
  '.status=="done" and .updated=="'"$DONE_UPD"'" and .cost.tokens==7
   and .dispatches[0].role=="tester" and .dispatches[0].tokens==7'

if [ "$OWN_SERVER" = 1 ]; then
echo "== a defaulted question can still be answered by a human (T-197) =="
# A deadline in the past: the reaper must sweep this to 'defaulted' before any human can answer.
QD=$(api POST /questions "{\"agent\":\"$AID\",\"project\":\"demo\",\"text\":\"will we make the deadline?\",\"default\":\"no\",\"deadline\":\"2020-01-01T00:00:00Z\"}")
QDID=$(jq -r .id <<<"$QD")
# T-198: TWO more questions with the same missed deadline — one on a task that manages to
# finish on the default, one on a task with a living owner. They default in the same reap cycle.
DT=$(api POST /tasks "{\"agent\":\"$AID\",\"project\":\"demo\",\"repo\":\"web\",\"title\":\"built on the guess\"}" | jq -r .id)
api POST /tasks/$DT/claim "{\"agent\":\"$AID\"}" >/dev/null
QT=$(api POST /questions "{\"agent\":\"$AID\",\"project\":\"demo\",\"task\":\"$DT\",\"text\":\"unlimited?\",\"default\":\"no\",\"deadline\":\"2020-01-01T00:00:00Z\"}" | jq -r .id)
api POST /tasks/$DT/done "{\"agent\":\"$AID\",\"no_merge\":true}" >/dev/null
LT=$(api POST /tasks "{\"agent\":\"$AID\",\"project\":\"demo\",\"repo\":\"web\",\"title\":\"still alive\"}" | jq -r .id)
api POST /tasks/$LT/claim "{\"agent\":\"$AID\"}" >/dev/null
QL=$(api POST /questions "{\"agent\":\"$AID\",\"project\":\"demo\",\"task\":\"$LT\",\"text\":\"and this one?\",\"default\":\"no\",\"deadline\":\"2020-01-01T00:00:00Z\"}" | jq -r .id)
# Poll observed state instead of sleeping a fixed number of seconds (the T-184 flake).
# BOARD_REAP_INTERVAL=1 on our own instance keeps this quick; against a real board (60s
# cycle) the 75 attempts still fit inside the time budget.
poll_until 75 1 event_seen "question/$QDID" question.defaulted \
  && ok "the reaper swept the overdue question to defaulted" \
  || no "the reaper swept the overdue question to defaulted" "never defaulted after 75s"
check "a defaulted question is visible in /status, not gone" \
  "$(api GET '/status?project=demo')" \
  "[.projects[0].questions_defaulted[]|select(.id==\"$QDID\")]|length==1"
check "a defaulted question is kept apart from open ones in /status" \
  "$(api GET '/status?project=demo')" \
  "[.projects[0].questions[]|select(.id==\"$QDID\")]|length==0"
check "a human can answer a defaulted question (not 409)" \
  "$(hum POST /questions/$QDID/answer '{"answer":"yes","by":"human"}')" '.answer=="yes" and (.error|not)'
check "the answer overrides the default visibly in the event log" "$(api GET "/events?stream=question/$QDID")" \
  '[.events[]|select(.type=="question.answered")][0].body.overrode_default=="no"'
# SQLite's LOWER() is ASCII-only: LOWER('ÅPEN') gives 'Åpen', not 'åpen'. A non-ASCII
# default answer is then read as a confirmation in question_answer (Python .lower()) and as
# an OVERRIDE in the inbox query — the coordinator is spammed with an answer that merely
# confirmed the default. `ulower` is Python's lower() registered as a SQL function: one
# normalization.
UL=$(python3 - "$TMP/board.db" <<'ULPY'
import sqlite3, sys
d = sqlite3.connect(sys.argv[1])
d.create_function("ulower", 1, lambda v: v.lower() if isinstance(v, str) else v)
print(d.execute("SELECT ulower('ÅPEN')='åpen', LOWER('ÅPEN')='åpen'").fetchone())
ULPY
)
check "ulower normalizes non-ASCII where SQLite's LOWER does not" "$(jq -nc --arg u "$UL" '{u:$u}')" \
  '.u|test("\\(1, 0\\)")'

check "a question already answered by a human is still 409 on a new answer" \
  "$(hum POST /questions/$QDID/answer '{"answer":"no really","by":"human"}')" '.error and (.error|test("already"))'

# T-198: the audit trail was right, but the loop did not close. A human who changes their
# mind must reach the WORK that was done on the guess — otherwise the board "knows" yes
# while the merged code does no, and that is only visible by reading raw events.
for Q in "$QT" "$QL"; do
  poll_until 75 1 event_seen "question/$Q" question.defaulted
done
hum POST /questions/$QT/answer '{"answer":"yes","by":"human"}' >/dev/null
check "an overridden default on a DONE task becomes a new task in the queue" \
  "$(api GET '/tasks?project=demo')" \
  "[.tasks[]|select(.title|test(\"overridden default on $DT\"))]|length==1"
check "…and the task's event log shows the override where the work lives" \
  "$(api GET "/events?stream=task/$DT")" \
  '[.events[]|select(.type=="task.default_overridden")]|length==1'
# The task has a LIVING owner — the coordinator fallback was scoped to unowned and orphaned
# ones, so precisely this case fell outside it. $BID is not the one that asked.
hum POST /questions/$QL/answer '{"answer":"yes","by":"human"}' >/dev/null
check "an overridden default reaches the coordinator even when the task has a living owner" \
  "$(api GET "/agents/$BID/inbox?as=coordinator")" \
  "[.questions[]|select(.id==\"$QL\")]|length==1"
# Delivery to the coordinator must happen ONCE. Without the read gate the same row came
# back in every single poll until the task went done.
check "…but only once — not in every single coordinator poll" \
  "$(api GET "/agents/$BID/inbox?as=coordinator")" \
  "[.questions[]|select(.id==\"$QL\")]|length==0"
# A default that was NOT overridden must not make noise — it was followed, after all.
check "an answer that confirms the default creates no follow-up task" \
  "$(api GET '/tasks?project=demo')" \
  '[.tasks[]|select(.title|test("overridden default"))]|length==1'
# "Yes" with a capital letter in the free-text field is CONFIRMING the default "yes", not
# overriding it.
CT2=$(api POST /tasks "{\"agent\":\"$AID\",\"project\":\"demo\",\"repo\":\"web\",\"title\":\"confirmed default\"}" | jq -r .id)
api POST /tasks/$CT2/claim "{\"agent\":\"$AID\"}" >/dev/null
QC=$(api POST /questions "{\"agent\":\"$AID\",\"project\":\"demo\",\"task\":\"$CT2\",\"text\":\"same?\",\"default\":\"yes\",\"deadline\":\"2020-01-01T00:00:00Z\"}" | jq -r .id)
api POST /tasks/$CT2/done "{\"agent\":\"$AID\",\"no_merge\":true}" >/dev/null
poll_until 75 1 event_seen "question/$QC" question.defaulted
hum POST /questions/$QC/answer '{"answer":"Yes ","by":"human"}' >/dev/null
check "«Yes » confirms the default «yes» — not an override" \
  "$(api GET '/tasks?project=demo')" \
  "[.tasks[]|select(.title|test(\"overridden default on $CT2\"))]|length==0"
fi

echo "== roles =="
check "the recommendation is deterministic" "$(api GET '/roles/recommendation?project=demo')" ".recommended==\"$AID\" and .reason"
check "an agent without the capabilities is refused the role" "$(api POST /roles/coordinator/claim "{\"project\":\"demo\",\"agent\":\"$BID\"}")" '.error'
if [ "$OWN_SERVER" = 1 ]; then
check "claim" "$(api POST /roles/coordinator/claim "{\"project\":\"demo\",\"agent\":\"$AID\"}")" '.agent=="'"$AID"'"'
fi
check "a pin wins" "$(hum PUT /roles/coordinator "{\"project\":\"demo\",\"agent\":\"$AID\"}")" '.source=="pinned"'
check "unpin" "$(hum DELETE '/roles/coordinator?project=demo')" '.ok'

echo "== status, events, release =="
check "status" "$(api GET /status)" '[.projects[]|select(.name=="demo")]|length==1 and (.[0].agents|length>=2)'
check "status per project" "$(api GET '/status?project=demo')" '(.projects|length)==1 and .projects[0].name=="demo"'
check "event log" "$(api GET '/events?since=0')" '(.events|length>10) and (.events|map(.type)|index("task.claimed"))'
T2=$(api POST /tasks "{\"agent\":\"$AID\",\"project\":\"demo\",\"title\":\"for release\"}"); T2ID=$(jq -r .id <<<"$T2")
api POST /tasks/$T2ID/claim "{\"agent\":\"$AID\"}" >/dev/null
check "release keeps the context" "$(api POST /tasks/$T2ID/release "{\"agent\":\"$AID\",\"note\":\"out of tokens\"}")" '.ok'
# The implementer→coordinator hand-off: in_review + release, and ANOTHER agent must get it
# from task next and be able to claim it without losing the in_review status.
T3ID=$(jq -r .id <<<"$(api POST /tasks "{\"agent\":\"$AID\",\"project\":\"demo\",\"title\":\"for review\",\"priority\":1}")")
api POST /tasks/$T3ID/claim "{\"agent\":\"$AID\"}" >/dev/null
api POST /tasks/$T3ID/progress "{\"agent\":\"$AID\",\"status\":\"in_review\",\"pr\":\"http://pr/1\"}" >/dev/null
check "releasing an in_review keeps the status" \
  "$(api POST /tasks/$T3ID/release "{\"agent\":\"$AID\",\"note\":\"ready for review\"}"; api GET /tasks/$T3ID)" \
  '.status=="in_review" and .owner==null'
check "task next offers handed-off work" "$(api GET "/tasks/next?agent=$BID")" ".id==\"$T3ID\""
check "another agent can claim it, and it does not become 'claimed'" \
  "$(api POST /tasks/$T3ID/claim "{\"agent\":\"$BID\"}")" '.owner=="'"$BID"'" and .pr=="http://pr/1"'
check "the status is still in_review after the claim" "$(api GET /tasks/$T3ID)" '.status=="in_review"'
api POST /tasks/$T3ID/release "{\"agent\":\"$BID\"}" >/dev/null

if [ "$OWN_SERVER" = 1 ]; then
# blocked (T-407): owned by someone else is still refused via owns() — T2ID was released
# (owner NULL) above, so re-claim it first to set that case up.
api POST /tasks/$T2ID/claim "{\"agent\":\"$AID\"}" >/dev/null
check "blocking a task owned by someone else is refused" \
  "$(api POST /tasks/$T2ID/blocked "{\"agent\":\"$BID\",\"note\":\"not mine\"}")" '.error'
check "blocked notifies" "$(api POST /tasks/$T2ID/blocked "{\"agent\":\"$AID\",\"note\":\"classifier refused\"}")" '.ok'
for _ in $(seq 50); do grep -q "classifier refused" "$TMP/ntfy" 2>/dev/null && break; sleep .1; done
N=$(cat "$TMP/ntfy" 2>/dev/null || true)
grep -B2 "classifier refused" <<<"$N" | grep -q "CLICK: .*/t/$T2ID" \
  && ok "blocked notification links to the task, not /status" \
  || no "blocked notification links to the task, not /status" "$(grep -B2 'classifier refused' <<<"$N")"

# finished() must link to the agent's own current task when it has one.
CLKAG=$(api POST /agents '{"project":"demo","harness":"claude-code","host":"clk","session":"clk"}' | jq -r .id)
CLKID=$(api POST /tasks "{\"agent\":\"$CLKAG\",\"project\":\"demo\",\"title\":\"click target\"}" | jq -r .id)
api POST /tasks/$CLKID/claim "{\"agent\":\"$CLKAG\"}" >/dev/null
api POST "/agents/$CLKAG/finished" '{"reason":"click check"}' >/dev/null
for _ in $(seq 50); do grep -q "click check" "$TMP/ntfy" 2>/dev/null && break; sleep .1; done
N=$(cat "$TMP/ntfy" 2>/dev/null || true)
# The reason lives in the TITLE line now (finished() names it there), so CLICK is the
# line AFTER the match, not before.
grep -A1 "click check" <<<"$N" | grep -q "CLICK: .*/t/$CLKID" \
  && ok "finished links to the agent's current task" \
  || no "finished links to the agent's current task" "$(grep -A1 'click check' <<<"$N")"
# But T3ID is unowned (in_review, released above): the root fix claims it for whoever
# blocks it instead of refusing outright — a blocked task always ends up owned.
# T-407: the self-claim branch must validate the agent (like task_claim) before making it
# the owner — a phantom id would make the task unclaimable by anyone real.
check "blocking an unowned task with an unknown agent id is refused" \
  "$(api POST /tasks/$T3ID/blocked "{\"agent\":\"nonexistent-agent\",\"note\":\"phantom\"}")" '.error'
check "the phantom-agent block attempt did not claim the task" "$(api GET /tasks/$T3ID)" \
  '.owner==null and .status=="in_review"'
# T-407: same_project() must also gate the self-claim branch, like task_claim/task_patch.
OID=$(api POST /agents '{"project":"otherproject","harness":"grok","host":"mac","session":"s-t407"}' | jq -r .id)
check "blocking an unowned task from a different project is refused" \
  "$(api POST /tasks/$T3ID/blocked "{\"agent\":\"$OID\",\"note\":\"wrong project\"}")" '.error'
check "the cross-project block attempt did not claim the task" "$(api GET /tasks/$T3ID)" \
  '.owner==null and .status=="in_review"'
check "blocking an unowned task claims it for the caller" \
  "$(api POST /tasks/$T3ID/blocked "{\"agent\":\"$BID\",\"note\":\"waiting on a design call\"}")" '.ok'
check "the claim-and-block sticks" "$(api GET /tasks/$T3ID)" \
  '.status=="blocked" and .owner=="'"$BID"'"'
# T-407: self-claim must also update agents.current_task, like task_claim does.
check "the self-claim updates agents.current_task" \
  "$(api POST /agents/$BID/heartbeat '{}')" '.task=="'"$T3ID"'"'
# Retire both now they have served their purpose: left blocked+owned, the owning agent's
# later /finished plus a reap cycle would legitimately hand them back as 'orphaned' (owner
# dead/finished — by design, see reap()) and they would then compete with the WIP-limit
# fixture further down.
api POST /tasks/$T2ID/archive "{\"agent\":\"$AID\",\"note\":\"conformance cleanup\"}" >/dev/null
api POST /tasks/$T3ID/archive "{\"agent\":\"$BID\",\"note\":\"conformance cleanup\"}" >/dev/null
fi
check "project isolation (403)" "$(api POST /agents '{"project":"otherproject","harness":"grok","host":"mac","session":"s3"}' >/dev/null; api POST /tasks/$TID/claim "{\"agent\":\"$(api POST /agents '{"project":"otherproject","harness":"grok","host":"mac","session":"s3"}' | jq -r .id)\"}")" '.error'
if [ "$OWN_SERVER" = 1 ]; then
  QLINES=$(wc -l < "$TMP/ntfy" 2>/dev/null || echo 0)
fi
check "finished releases everything" "$(api POST /agents/$AID/finished '{}')" '.ok'
if [ "$OWN_SERVER" = 1 ]; then
  sleep .3
  [ "$(wc -l < "$TMP/ntfy" 2>/dev/null || echo 0)" = "$QLINES" ] \
    && ok "finished with no reason (the real queue-empty caller, SKILL.md:71) pushes nothing" \
    || no "finished with no reason (the real queue-empty caller, SKILL.md:71) pushes nothing" \
       "$(tail -n +$((QLINES + 1)) "$TMP/ntfy" 2>/dev/null)"
  # Other routine, expected exits: "queue empty" said explicitly, and "session end" from
  # the SessionEnd hook (hooks/session-end.sh) that fires on every clean exit. Case
  # varies to prove the match is case-insensitive.
  for r in "Queue Empty" "session end"; do
    QLINES=$(wc -l < "$TMP/ntfy" 2>/dev/null || echo 0)
    api POST /agents/$AID/finished "$(jq -nc --arg r "$r" '{reason:$r}')" >/dev/null
    sleep .3
    [ "$(wc -l < "$TMP/ntfy" 2>/dev/null || echo 0)" = "$QLINES" ] \
      && ok "finished with routine reason '$r' pushes nothing" \
      || no "finished with routine reason '$r' pushes nothing" \
         "$(tail -n +$((QLINES + 1)) "$TMP/ntfy" 2>/dev/null)"
  done
  # finished() must still link to /status when a non-routine reason has no current task
  # (T-389's fallback) — the routine reasons above no longer push at all, so that path
  # needs its own agent with a real reason to stay covered.
  NOTASKAG=$(api POST /agents '{"project":"demo","harness":"claude-code","host":"nt","session":"nt"}' | jq -r .id)
  api POST "/agents/$NOTASKAG/finished" '{"reason":"no task click check"}' >/dev/null
  for _ in $(seq 50); do grep -q "no task click check" "$TMP/ntfy" 2>/dev/null && break; sleep .1; done
  N=$(cat "$TMP/ntfy" 2>/dev/null || true)
  # The reason lives in the TITLE line now, so CLICK is the line AFTER the match.
  grep -A1 "no task click check" <<<"$N" | grep -q "CLICK: $BOARD_URL/status" \
    && ok "finished with no current task links to /status" \
    || no "finished with no current task links to /status" "$(grep -A1 'no task click check' <<<"$N")"
fi
api POST "/agents/$BID/finished" '{"reason":"conformance"}' >/dev/null
if [ "$OWN_SERVER" = 1 ]; then
  for _ in $(seq 20); do grep -q "agent finished (conformance): $BID" "$TMP/ntfy" 2>/dev/null && break; sleep .1; done
  grep -q "agent finished (conformance): $BID" "$TMP/ntfy" 2>/dev/null \
    && ok "finished with a real reason pushes and names it in the title" \
    || no "finished with a real reason pushes and names it in the title" "$(cat "$TMP/ntfy" 2>/dev/null)"
fi

echo "== lease: heartbeat is life, task.progress is progress (Q-107) =="
C=$(api POST /agents '{"project":"demo","harness":"claude-code","host":"host-a","session":"s4"}')
CID=$(jq -r .id <<<"$C")
E=$(api POST /agents '{"project":"demo","harness":"claude-code","host":"host-a","session":"s5"}')
EID=$(jq -r .id <<<"$E")
T3ID=$(api POST /tasks "{\"agent\":\"$CID\",\"project\":\"demo\",\"title\":\"lease\"}" | jq -r .id)
L0=$(api POST /tasks/$T3ID/claim "{\"agent\":\"$CID\"}" | jq -r .lease_until)
sleep 1; api POST /agents/$CID/heartbeat '{"ctx_pct":5}' >/dev/null
L1=$(api GET /tasks/$T3ID | jq -r .lease_until)
[ "$L1" = "$L0" ] && ok "the heartbeat does not renew the lease" \
  || no "the heartbeat does not renew the lease" "$L0 → $L1"
sleep 1; api POST /tasks/$T3ID/progress "{\"agent\":\"$CID\",\"note\":\"jobber\"}" >/dev/null
L3=$(api GET /tasks/$T3ID | jq -r .lease_until)
[ "$L3" \> "$L1" ] && ok "task.progress renews the lease" || no "task.progress renews the lease" "$L1 → $L3"

# The rest needs expired leases and dead agents. The suite cannot wait half an hour, and the
# board has no time machine in the API, so we set the timestamps in the database directly.
# Against a foreign board (BOARD_URL set) we skip it.
if [ "$OWN_SERVER" = 1 ]; then
  sql() { python3 -c 'import sqlite3,sys
d=sqlite3.connect(sys.argv[1],timeout=5); d.execute(sys.argv[2]); d.commit()' "$TMP/board.db" "$1"; }
  PAST=2020-01-01T00:00:00Z

  # BOARD_REAP_INTERVAL=1 made the two checks below race the live reaper: it can orphan
  # the task between the sqlite write and the read, and once it does, `stalled` never
  # comes back (owner and current_task are cleared, so status_of() falls through to
  # `alive`) — polling the same value cannot recover from that, it only delays the
  # failure. Everything from here on triggers reap explicitly via POST /reap, so restart
  # the same server on the same port/db with the automatic loop effectively off.
  kill "${BOARD_PID:-0}" 2>/dev/null; wait "${BOARD_PID:-0}" 2>/dev/null
  start_board 100000

  sql "UPDATE tasks SET lease_until='$PAST' WHERE id='$T3ID'"

  # Poll observed state instead of asserting right after the direct sqlite3 write from
  # another connection (the same T-184 flake, see the poll above): the API's own connection
  # is not guaranteed to observe it on the very next read. With the reaper frozen this is
  # the only remaining source of flakiness — the task cannot flip to orphaned out from
  # under us anymore.
  poll_until 20 .2 agent_status_is "$CID" stalled \
    && ok "an expired lease is stalled despite a living heartbeat" \
    || no "an expired lease is stalled despite a living heartbeat" "never observed stalled"

  # Deterministic now: nothing but an explicit POST /reap (below) can change this.
  check "a stalled agent gets no new task" "$(api GET "/tasks/next?agent=$CID")" '.error'

  # A pinned role is the human's choice. `stalled` is a new status value, and any
  # enumeration of statuses that does not know it steals the role from a living holder.
  hum PUT /roles/coordinator "{\"project\":\"demo\",\"agent\":\"$CID\"}" >/dev/null
  check "a pinned role is not stolen from a stalled holder" \
    "$(api POST /roles/coordinator/claim "{\"project\":\"demo\",\"agent\":\"$EID\"}")" '.error'
  hum DELETE '/roles/coordinator?project=demo' >/dev/null

  api POST /reap '{}' >/dev/null
  check "the reaper orphans despite a living heartbeat" "$(api GET /tasks/$T3ID)" \
    '.status=="orphaned" and .owner==null'
  # Without this, progress still answers ok and writes the worktree back onto the orphaned
  # row — and the next claimant is handed the same worktree.
  check "a reaped owner gets an error on task.progress" \
    "$(api POST /tasks/$T3ID/progress "{\"agent\":\"$CID\",\"worktree\":\"/wt/ghost\"}")" '.error'
  # T-396: done/archived accept a late --tokens; orphaned must not — that row is waiting
  # to be claimed, not amended.
  check "dispatch+tokens on an orphaned task is still 409" \
    "$(apic POST /tasks/$T3ID/progress "{\"agent\":\"$CID\",\"dispatch\":\"tester:sonnet\",\"tokens\":1,\"result\":\"x\"}")" \
    '.code==409 and (.body.error|test("no longer yours")) and .body.status=="orphaned"'

  echo "== recovering a pre-existing blocked+owner-NULL row (T-407) =="
  # task_blocked now requires ownership, so this state cannot be produced through the API
  # any more — but rows already stuck in it (the dead end this task fixes) must still
  # recover through the ordinary claim path.
  T3B=$(api POST /tasks "{\"agent\":\"$CID\",\"project\":\"demo\",\"title\":\"legacy dead end\"}" | jq -r .id)
  sql "UPDATE tasks SET status='blocked', owner=NULL WHERE id='$T3B'"
  check "a pre-existing blocked task with owner NULL can still be claimed" \
    "$(api POST /tasks/$T3B/claim "{\"agent\":\"$EID\"}")" '.owner=="'"$EID"'"'
  check "recovering it produces a normal claimed task, not blocked" "$(api GET /tasks/$T3B)" \
    '.status=="claimed"'
  # Retire it: left claimed, EID finishing later plus a reap cycle would hand it back as
  # 'orphaned' (by design) and it would then compete with the WIP-limit fixture below.
  api POST /tasks/$T3B/archive "{\"agent\":\"$EID\",\"note\":\"conformance cleanup\"}" >/dev/null

  echo "== the reaper tells waiting apart from stopping =="
  T6ID=$(api POST /tasks "{\"agent\":\"$EID\",\"project\":\"demo\",\"title\":\"blocked\"}" | jq -r .id)
  api POST /tasks/$T6ID/claim "{\"agent\":\"$EID\"}" >/dev/null
  api POST /tasks/$T6ID/blocked "{\"agent\":\"$EID\",\"note\":\"waiting for an answer\"}" >/dev/null
  sql "UPDATE tasks SET lease_until='$PAST' WHERE id='$T6ID'"
  api POST /reap '{}' >/dev/null
  # A row can end up unowned in an owner state (the agent released ownership, but not the
  # status). Claim then refuses on status and everything else on ownership: wedged forever.
  STK=$(api POST /tasks "{\"agent\":\"$EID\",\"project\":\"demo\",\"title\":\"wedged\"}" | jq -r .id)
  sql "UPDATE tasks SET status='claimed', owner=NULL, lease_until=NULL WHERE id='$STK'"
  api POST /reap '{}' >/dev/null
  check "the reaper frees an unowned claimed — otherwise the row is wedged forever" \
    "$(api GET "/tasks/$STK")" '.status=="orphaned"'
  # Tidy up: an orphaned row sorts first in task next and would have failed later checks.
  sql "UPDATE tasks SET status='done' WHERE id='$STK'"
  check "the reaper does not orphan blocked" "$(api GET /tasks/$T6ID)" '.status=="blocked"'

  # Cleanup of dead agents and done tasks (T-402)
  DEAD_A=$(api POST /agents '{"project":"demo","harness":"claude-code","host":"host-dead","session":"s-dead"}' | jq -r .id)
  sql "UPDATE agents SET last_seen='$PAST' WHERE id='$DEAD_A'"
  check "agents cleanup marks dead agents as finished" \
    "$(api POST /agents/cleanup '{"project":"demo","older_than":"24h"}')" \
    '.ok==true and (.agents|index("'"$DEAD_A"'") != null)'
  check "cleaned dead agent is finished" \
    "$(api GET "/status?project=demo")" \
    '[.projects[0].agents[]|select(.id=="'"$DEAD_A"'")]|length==0'

  CLEAN_T=$(api POST /tasks "{\"agent\":\"$EID\",\"project\":\"demo\",\"title\":\"to-cleanup\"}" | jq -r .id)
  sql "UPDATE tasks SET status='done', updated='$PAST' WHERE id='$CLEAN_T'"
  check "tasks cleanup archives done tasks" \
    "$(api POST /tasks/cleanup '{"project":"demo","older_than":"0"}')" \
    '.ok==true and (.tasks|index("'"$CLEAN_T"'") != null)'
  check "cleaned task has status archived" \
    "$(api GET /tasks/$CLEAN_T)" '.status=="archived"'

  # BOARD_LEASE_MIN=0 would have orphaned everything at once on the next tick. The clamp
  # must prevent that.
  # A free port, not PORT+1: several agents run the suite at the same time, and a fixed
  # offset collided with the neighbour's main instance. That produced red runs that were not
  # regressions.
  P2=$(python3 -c "import socket;s=socket.socket();s.bind((\"\",0));print(s.getsockname()[1]);s.close()")
  U2="http://localhost:$P2"
  BOARD_DB="$TMP/b2.db" BOARD_TOKEN="$TOKEN" BOARD_POLICY="$TMP/policy.json" BOARD_LEASE_MIN=0 \
    BOARD_PORT="$P2" BOARD_BASE_URL="$U2" python3 board.py > "$TMP/log2" 2>&1 &
  P2PID=$!
  for _ in $(seq 50); do curl -sf "$U2/healthz" >/dev/null && break; sleep .1; done
  api2() { local m="$1" p="$2"; shift 2
    curl -sS -m 5 -X "$m" -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
      ${1:+-d "$1"} "$U2/api/v1$p"; }
  DID=$(api2 POST /agents '{"project":"demo","harness":"claude-code","host":"host-a","session":"z1"}' | jq -r .id)
  T4ID=$(api2 POST /tasks "{\"agent\":\"$DID\",\"project\":\"demo\",\"title\":\"clamp\"}" | jq -r .id)
  api2 POST /tasks/$T4ID/claim "{\"agent\":\"$DID\"}" >/dev/null
  api2 POST /reap '{}' >/dev/null
  check "BOARD_LEASE_MIN=0 is clamped — the reaper does not take everything" "$(api2 GET /tasks/$T4ID)" \
    '.status=="claimed"'
  kill $P2PID 2>/dev/null
  # Tidy the lease fixture so it does not sort ahead of the WIP drain (orphaned > in_review).
  sql "UPDATE tasks SET status='done', owner=NULL WHERE id IN ('$T3ID','$T6ID')"
fi

echo "== WIP limit on unreviewed work =="
WAG=$(api POST /agents '{"project":"demo","harness":"claude-code","host":"host-a","session":"wip","capabilities":["merge"]}' | jq -r .id)
WIDS=""
for i in 1 2 3 4 5; do
  W=$(api POST /tasks "{\"agent\":\"$WAG\",\"project\":\"demo\",\"title\":\"wip$i\"}" | jq -r .id)
  api POST "/tasks/$W/claim" "{\"agent\":\"$WAG\"}" >/dev/null
  api POST "/tasks/$W/progress" "{\"agent\":\"$WAG\",\"status\":\"in_review\"}" >/dev/null
  api POST "/tasks/$W/release" "{\"agent\":\"$WAG\"}" >/dev/null
  WIDS="$WIDS $W"
done
WNEW=$(api POST /tasks "{\"agent\":\"$WAG\",\"project\":\"demo\",\"title\":\"wip-new\",\"priority\":99}" | jq -r .id)
NX=$(api GET "/tasks/next?agent=$WAG")
check "the limit hides open tasks" "$NX" '.id != "'"$WNEW"'"'
check "but still offers the in_review that drains it" "$NX" '.status=="in_review" or .wip_full==true'
W1=$(cut -d" " -f2 <<<"$WIDS")
api POST "/tasks/$W1/claim" "{\"agent\":\"$WAG\"}" >/dev/null
check "a hand-off is NEVER blocked by the limit" \
  "$(api POST "/tasks/$W1/release" "{\"agent\":\"$WAG\",\"note\":\"back\"}")" '.ok'
api POST "/tasks/$W1/claim" "{\"agent\":\"$WAG\"}" >/dev/null
# A review by someone other than the owner — the owner's own word does not count (T-282).
WRV=$(api POST /agents '{"project":"demo","harness":"claude-code","host":"host-a","session":"wip-rev","capabilities":["merge"]}' | jq -r .id)
api POST "/tasks/$W1/review" "{\"agent\":\"$WRV\",\"open\":0}" >/dev/null
api POST "/tasks/$W1/release" "{\"agent\":\"$WAG\"}" >/dev/null
check "a review lowers the counter" "$(api GET '/tasks?project=demo')" \
  '[.tasks[]|select(.status=="in_review" and .review_open==null and (.title|startswith("wip")))]|length == 4'
for W in $WIDS $WNEW; do
  api POST "/tasks/$W/release" "{\"agent\":\"$WAG\"}" >/dev/null
  api POST "/tasks/$W/done" "{\"agent\":\"$WAG\",\"no_merge\":true}" >/dev/null
done
api POST "/agents/$WAG/finished" '{"reason":"conformance"}' >/dev/null

echo "== a deploy is required before done when the manifest declares one =="
DAG=$(api POST /agents '{"project":"demo","harness":"claude-code","host":"host-a","session":"depl","capabilities":["merge"]}' | jq -r .id)
api POST /projects '{"project":"demo","manifest":{"project":"demo","deploy":{"dev":"true"}}}' >/dev/null
DT=$(api POST /tasks "{\"agent\":\"$DAG\",\"project\":\"demo\",\"title\":\"deploytest\"}" | jq -r .id)
api POST "/tasks/$DT/claim" "{\"agent\":\"$DAG\"}" >/dev/null
api POST "/tasks/$DT/merge_verified" "{\"agent\":\"$DAG\",\"sha\":\"deadbeef\"}" >/dev/null
check "done is refused without a deploy" "$(api POST "/tasks/$DT/done" "{\"agent\":\"$DAG\"}")" '.needs_deploy==true'
check "deployed is reported" "$(api POST "/tasks/$DT/deployed" "{\"agent\":\"$DAG\",\"env\":\"dev\"}")" '.ok'
check "and then done goes through" "$(api POST "/tasks/$DT/done" "{\"agent\":\"$DAG\"}")" '.ok'
api POST /projects '{"project":"demo","manifest":{"project":"demo"}}' >/dev/null
api POST "/agents/$DAG/finished" '{"reason":"conformance"}' >/dev/null

if [ "$OWN_SERVER" = 1 ]; then
echo "== the human token: the human identity must be proven, not claimed =="
HT="human-$$"
# Its own instance with BOARD_HUMAN_TOKEN set, so we can test both sides.
HDIR=$(mktemp -d); cp "$TMP/policy.json" "$HDIR/p.json" 2>/dev/null || echo '{}' > "$HDIR/p.json"
HPORT=$(python3 -c "import socket;s=socket.socket();s.bind(('',0));print(s.getsockname()[1]);s.close()")
BOARD_DB="$HDIR/h.db" BOARD_TOKEN="$TOKEN" BOARD_HUMAN_TOKEN="$HT" BOARD_HUMAN="human" BOARD_POLICY="$HDIR/p.json" \
  BOARD_PORT="$HPORT" python3 board.py > "$HDIR/log" 2>&1 &
HPID=$!
for _ in $(seq 50); do curl -sf "http://localhost:$HPORT/healthz" >/dev/null && break; sleep .1; done
hapi() { local m="$1" p="$2" t="$3"; shift 3
  curl -sS -m 5 -X "$m" -H "Authorization: Bearer $t" -H 'Content-Type: application/json' \
    ${1:+-d "$1"} "http://localhost:$HPORT/api/v1$p"; }
HA=$(hapi POST /agents "$TOKEN" '{"project":"p","harness":"claude-code","host":"h","session":"s","capabilities":[]}' | jq -r .id)
check "an agent token can NOT pin a role" \
  "$(hapi PUT /roles/coordinator "$TOKEN" "{\"project\":\"p\",\"agent\":\"$HA\"}")" '.needs_human_token==true'
check "the human token can pin" \
  "$(hapi PUT /roles/coordinator "$HT" "{\"project\":\"p\",\"agent\":\"$HA\"}")" '.source=="pinned"'
check "an agent token can NOT grant permissions" \
  "$(hapi POST "/agents/$HA/grants" "$TOKEN" '{"grant":"merge"}')" '.needs_human_token==true'
check "the human token can grant permissions" \
  "$(hapi POST "/agents/$HA/grants" "$HT" '{"grant":"merge"}')" '.grants|index("merge")'
check "grants GET returns the granted permissions" \
  "$(hapi GET "/agents/$HA/grants?project=p" "$TOKEN")" '.grants|index("merge")'
check "an agent token can NOT revoke permissions" \
  "$(hapi DELETE "/agents/$HA/grants/merge?project=p" "$TOKEN")" '.needs_human_token==true'
check "the human token can revoke permissions" \
  "$(hapi DELETE "/agents/$HA/grants/merge?project=p" "$HT")" '(.grants|index("merge"))|not'
HQ=$(hapi POST /questions "$TOKEN" "{\"agent\":\"$HA\",\"project\":\"p\",\"text\":\"ok?\"}" | jq -r .id)
check "an agent cannot answer AS the human" \
  "$(hapi POST "/questions/$HQ/answer" "$TOKEN" '{"answer":"yes","by":"human"}')" '.needs_human_token==true'
check "an agent can answer under its own id" \
  "$(hapi POST "/questions/$HQ/answer" "$TOKEN" "{\"answer\":\"yes\",\"by\":\"$HA\"}")" '.answer=="yes"'
HQ2=$(hapi POST /questions "$TOKEN" "{\"agent\":\"$HA\",\"project\":\"p\",\"text\":\"and?\"}" | jq -r .id)
check "the human token can answer as the human" \
  "$(hapi POST "/questions/$HQ2/answer" "$HT" '{"answer":"yes","by":"human"}')" '.answer=="yes"'
HQ3=$(hapi POST /questions "$TOKEN" "{\"agent\":\"$HA\",\"project\":\"p\",\"text\":\"browser?\"}" | jq -r .id)
HC=$(curl -si -H "Cookie: board_token=$TOKEN" "http://localhost:$HPORT/status?t=$HT" \
     | sed -n 's/^Set-Cookie: \([^;]*\).*/\1/p' | tr -d '\r')
check "browser login swaps an old agent cookie for the human token" \
  "$(curl -sS -X POST -H "Cookie: $HC" -H 'Content-Type: application/x-www-form-urlencoded' \
      -d answer=yes "http://localhost:$HPORT/q/$HQ3/answer" >/dev/null; hapi GET "/questions" "$HT")" \
  '.questions | all(.id != "'"$HQ3"'")'
BAD=$(curl -s -o /dev/null -w '%{http_code}' -H "Authorization: Bearer $TOKEN" \
      -H "Cookie: board_token=$HT" "http://localhost:$HPORT/status?t=invalid")
check "the query token must itself be valid before it can overwrite the cookie" \
  "{\"code\":$BAD}" '.code==401'
kill $HPID 2>/dev/null; rm -rf "$HDIR"

echo "== pause: draining, not stopping =="
PAG=$(api POST /agents '{"project":"demo","harness":"claude-code","host":"host-a","session":"pause","capabilities":[]}' | jq -r .id)
PA=$(api POST /projects/demo/pause '{"by":"human","note":"conformance"}')
check "pause is set" "$PA" '.paused|test("human")'
PT=$(api POST /tasks "{\"agent\":\"$PAG\",\"project\":\"demo\",\"title\":\"pausetest\"}" | jq -r .id)
check "pause hides NEW tasks from task next" \
  "$(api GET "/tasks/next?agent=$PAG")" '.id != "'"$PT"'"'
check "claiming a NEW task is refused" \
  "$(api POST "/tasks/$PT/claim" "{\"agent\":\"$PAG\"}")" '.paused==true'
PD=$(api POST /tasks "{\"agent\":\"$PAG\",\"project\":\"demo\",\"title\":\"pause-drenering\"}" | jq -r .id)
api POST /projects/demo/resume '{"by":"human"}' >/dev/null
api POST "/tasks/$PD/claim" "{\"agent\":\"$PAG\"}" >/dev/null
api POST "/tasks/$PD/progress" "{\"agent\":\"$PAG\",\"status\":\"in_review\"}" >/dev/null
api POST "/tasks/$PD/release" "{\"agent\":\"$PAG\"}" >/dev/null
api POST /projects/demo/pause '{"by":"human","note":"conformance"}' >/dev/null
check "an in_review can be claimed while paused: draining does not stop" \
  "$(api POST "/tasks/$PD/claim" "{\"agent\":\"$PAG\"}")" '.owner=="'"$PAG"'"'
api POST "/tasks/$PD/done" "{\"agent\":\"$PAG\",\"no_merge\":true}" >/dev/null
check "resume opens it again" "$(api POST /projects/demo/resume '{"by":"human"}')" '.paused==null'
check "and then the task comes back" "$(api GET "/tasks/next?agent=$PAG")" '.id != null'
api POST "/tasks/$PT/done" "{\"agent\":\"$PAG\",\"no_merge\":true}" >/dev/null
api POST "/agents/$PAG/finished" '{"reason":"conformance"}' >/dev/null
fi

if [ "$OWN_SERVER" = 1 ]; then
  echo "== ntfy push =="
  # The proof has to be that the push ARRIVES at an HTTP receiver. Everything else (that the
  # call does not throw, that the thread starts) was true for the entire day the push was dead.
  api POST /questions "{\"agent\":\"$AID\",\"project\":\"demo\",\"text\":\"ntfy canary\",\"default\":\"no\",\"deadline\":\"2026-09-08T08:00:00Z\"}" >/dev/null
  for _ in $(seq 50); do [ -s "$TMP/ntfy" ] && break; sleep .1; done
  N=$(cat "$TMP/ntfy" 2>/dev/null || true)
  grep -q "ntfy canary" <<<"$N" && ok "the push arrives at the receiver" \
    || no "the push arrives at the receiver" "nothing received: $(tail -3 "$TMP/log")"
  grep -q "TITLE: .*demo" <<<"$N" && ok "the Title header is latin-1 safe and set" \
    || no "the Title header" "$N"
  grep -q "❓" <<<"$N" && ok "the emoji title survives in the body (UTF-8)" \
    || no "emoji in the body" "$N"
  grep -q "ntfy failed" "$TMP/log" && no "ntfy error in the pod log" "$(grep -m1 'ntfy failed' "$TMP/log")" \
    || ok "no ntfy errors in the pod log"
  check "ntfy_failures_since_success is 0 after successful push" \
    "$(api GET /status)" '.ntfy_failures_since_success==0'
fi

# An absolute symlink points out of any worktree and into the primary checkout: the agent
# believes it is changing its own branch, but dirties the main tree and loses the change. It
# hit three tasks in one evening before anyone noticed.
if [ -z "$(find . -type l -lname '/*' -printf '%p ')" ]; then ok "no absolute symlinks in the repo"
else no "no absolute symlinks in the repo" "$(find . -type l -lname '/*' -printf '%p -> %l\n')"; fi

echo "== comments on a task =="
CMT=$(api POST /tasks "{\"agent\":\"$AID\",\"project\":\"demo\",\"repo\":\"web\",\"title\":\"commented\"}" | jq -r .id)
check "an agent can comment" \
  "$(api POST "/tasks/$CMT/comment" "{\"agent\":\"$AID\",\"text\":\"finding: this touches the payment flow\"}")" \
  '.ok and .by=="'"$AID"'"'
check "the human token makes the human the sender" \
  "$(hum POST "/tasks/$CMT/comment" '{"text":"ok, take it after the release"}')" '.by=="human"'
check "an empty comment is refused" "$(api POST "/tasks/$CMT/comment" "{\"agent\":\"$AID\",\"text\":\"  \"}")" '.error'
check "the comment is in the timeline and in progress" "$(api GET "/tasks/$CMT")" \
  '[.progress[]|select(.note|test("after the release"))]|length==1'
# The context budget is hard (§6.5): comments must NEVER bleed into the hot paths.
LIST_B=$(api GET '/tasks?project=demo' | wc -c)
for i in 1 2 3 4 5; do
  api POST "/tasks/$CMT/comment" "{\"agent\":\"$AID\",\"text\":\"$(head -c 600 /dev/zero | tr '\0' 'x')\"}" >/dev/null
done
LIST_A=$(api GET '/tasks?project=demo' | wc -c)
check "a 3000-character comment does not grow task list" \
  "$(jq -nc --argjson a "$LIST_A" --argjson b "$LIST_B" '{d:($a-$b)}')" '.d < 50'
api POST "/tasks/$CMT/done" "{\"agent\":\"$AID\",\"no_merge\":true}" >/dev/null

# T-354: a comment from the human on a blocked task is his answer — back to the queue.
# An agent must not be able to comment a block away (§3.7), and nobody is "unknown".
BA=$(api POST /agents '{"project":"demo","harness":"claude-code","host":"host-blk","session":"blk"}' | jq -r .id)
BLK=$(api POST /tasks "{\"agent\":\"$BA\",\"project\":\"demo\",\"repo\":\"cmt-blk\",\"title\":\"blocked, commented\"}" | jq -r .id)
api POST "/tasks/$BLK/claim" "{\"agent\":\"$BA\"}" >/dev/null
api POST "/tasks/$BLK/blocked" "{\"agent\":\"$BA\",\"note\":\"needs the human\"}" >/dev/null
check "an anonymous comment is refused with a 4xx, never filed as unknown" \
  "$(apic POST "/tasks/$BLK/comment" '{"text":"who am I"}')" '.code>=400 and .code<500'
check "an agent comment on a blocked task leaves it blocked" \
  "$(api POST "/tasks/$BLK/comment" "{\"agent\":\"$BA\",\"text\":\"I unblock myself\"}" >/dev/null; api GET "/tasks/$BLK")" \
  '.status=="blocked" and .owner=="'"$BA"'"'
check "a human comment on a blocked task puts it back in the queue" \
  "$(hum POST "/tasks/$BLK/comment" '{"text":"use the staging key"}')" '.by=="'"${BOARD_HUMAN:-human}"'" and .status=="open"'
check "the unblocked task is open, unowned and claimable" \
  "$(api POST "/tasks/$BLK/claim" "{\"agent\":\"$BA\"}")" '.owner=="'"$BA"'"'
api POST "/tasks/$BLK/done" "{\"agent\":\"$BA\",\"no_merge\":true}" >/dev/null
if [ "$OWN_SERVER" = 1 ]; then
  CF=$(curl -s -o /dev/null -w '%{http_code}' -H "Authorization: Bearer $TOKEN" \
       -H 'Content-Type: application/x-www-form-urlencoded' -X POST -d 'text=hi' "$BOARD_URL/t/$CMT/comment")
  [ "$CF" = 403 ] && ok "the comment form refuses an agent-token browser" || no "agent-token comment form" "HTTP $CF"
fi

echo "== the HTML pages =="
J="$TMP/cookies"
for p in "/status?t=$TOKEN" ${QID:+"/q/$QID"} ${TID:+"/t/$TID"}; do
  code=$(curl -sLo /dev/null -w '%{http_code}' -c "$J" -b "$J" "$BOARD_URL$p")
  [ "$code" = 200 ] && ok "GET $p" || no "GET $p" "HTTP $code"
done
code=$(curl -so /dev/null -w '%{http_code}' "$BOARD_URL/status")
[ "$code" = 401 ] && ok "without a token: 401" || no "without a token it must be 401" "HTTP $code"

# T-390: a page rendered with an agent token looks identical to one rendered with the
# human token, and then refuses every answer. The identity has to be ON the page, and a
# refused form has to be a page rather than a JSON blob on a phone.
AGP=$(curl -sL -H "Authorization: Bearer $TOKEN" "$BOARD_URL/status")
grep -q '>agent<' <<<"$AGP" \
  && ok "an agent-token page says it is signed in as an agent" \
  || no "the agent-token page does not say which identity it carries" "$(grep -o 'badge-[a-z]*' <<<"$AGP" | sort -u | tr '\n' ' ')"
if [ "$OWN_SERVER" = 1 ]; then
  AQ=$(api POST /questions "{\"agent\":\"$AID\",\"project\":\"demo\",\"text\":\"identitet?\"}" | jq -r .id)
  FORM=$(curl -s -o "$TMP/refused" -w '%{http_code}' -H "Authorization: Bearer $TOKEN" \
         -H 'Content-Type: application/x-www-form-urlencoded' \
         -X POST -d 'answer=yes' "$BOARD_URL/q/$AQ/answer")
  [ "$FORM" = 403 ] && grep -q 'board open' "$TMP/refused" \
    && ok "a refused form answer is an HTML page that says how to fix it, not JSON" \
    || no "refused form answer" "HTTP $FORM: $(head -c 120 "$TMP/refused")"
  grep -q '{"error"' "$TMP/refused" \
    && no "the refused form still returns raw JSON" "$(head -c 80 "$TMP/refused")" \
    || ok "the refused form returns no raw JSON"
  hum POST "/questions/$AQ/answer" '{"answer":"yes","by":"human"}' >/dev/null
  HP=$(curl -sL -H "Authorization: Bearer $HUMAN_TOKEN" "$BOARD_URL/status")
  grep -q ">$(printf %s "${BOARD_HUMAN:-human}")<" <<<"$HP" \
    && ok "a human-token page says it is signed in as the human" \
    || no "the human-token page does not name the human" "$(grep -o 'badge-sm badge-[a-z]*>[a-z]*' <<<"$HP" | head -3)"

  # Web-UI operator controls on Tavla (T-467)
  UI_AID=$(api POST /agents '{"project":"demo","harness":"claude-code","host":"host-ui","session":"ui-session","capabilities":[]}' | jq -r .id)
  NH_CODE=$(curl -s -o /dev/null -w '%{http_code}' -H "Authorization: Bearer $TOKEN" \
            -H 'Content-Type: application/x-www-form-urlencoded' \
            -X POST -d "grant=deploy-test&project=demo" "$BOARD_URL/agents/$UI_AID/grants")
  [ "$NH_CODE" = 403 ] && ok "non-human form POST gets 403" \
    || no "non-human form POST gets 403" "HTTP $NH_CODE"

  G_HDRS=$(curl -si -H "Authorization: Bearer $HUMAN_TOKEN" \
          -H 'Content-Type: application/x-www-form-urlencoded' \
          -X POST -d "grant=deploy-test&project=demo" "$BOARD_URL/agents/$UI_AID/grants" | tr -d '\r')
  G_CODE=$(head -n 1 <<<"$G_HDRS" | cut -d' ' -f2)
  G_LOC=$(grep -i '^location:' <<<"$G_HDRS" | awk '{print $2}')
  if [ "$G_CODE" = "302" ] && [ "$G_LOC" = "/status?project=demo" ]; then
    ok "browser form POST to /agents/<aid>/grants with urlencoded body redirects 302 to /status"
  else
    no "browser form POST to /agents/<aid>/grants with urlencoded body redirects 302 to /status" "code: $G_CODE, loc: $G_LOC"
  fi

  HP_GRANTS=$(curl -sL -H "Authorization: Bearer $HUMAN_TOKEN" "$BOARD_URL/status")
  if grep -q "action='/agents/$UI_AID/grants'" <<<"$HP_GRANTS" && \
     grep -q "action='/agents/$UI_AID/grants/revoke'" <<<"$HP_GRANTS" && \
     grep -q "deploy-test" <<<"$HP_GRANTS"; then
    ok "human viewing /status sees grants and add-grant form"
  else
    no "human viewing /status sees grants and add-grant form" "$HP_GRANTS"
  fi

  REV_HDRS=$(curl -si -H "Authorization: Bearer $HUMAN_TOKEN" \
            -H 'Content-Type: application/x-www-form-urlencoded' \
            -X POST -d "grant=deploy-test&project=demo" "$BOARD_URL/agents/$UI_AID/grants/revoke" | tr -d '\r')
  REV_CODE=$(head -n 1 <<<"$REV_HDRS" | cut -d' ' -f2)
  REV_LOC=$(grep -i '^location:' <<<"$REV_HDRS" | awk '{print $2}')
  HP_AFTER_REV=$(curl -sL -H "Authorization: Bearer $HUMAN_TOKEN" "$BOARD_URL/status")
  if [ "$REV_CODE" = "302" ] && [ "$REV_LOC" = "/status?project=demo" ] && ! grep -q "value='deploy-test'" <<<"$HP_AFTER_REV"; then
    ok "browser form POST to /agents/<aid>/grants/revoke redirects 302 and revokes grant"
  else
    no "browser form POST to /agents/<aid>/grants/revoke redirects 302 and revokes grant" "code: $REV_CODE, loc: $REV_LOC"
  fi
  api POST "/agents/$UI_AID/finished" '{"reason":"conformance ui test"}' >/dev/null

  PAUSE_HDRS=$(curl -si -H "Authorization: Bearer $HUMAN_TOKEN" \
              -H 'Content-Type: application/x-www-form-urlencoded' \
              -X POST -d "project=demo" "$BOARD_URL/projects/demo/pause" | tr -d '\r')
  PAUSE_CODE=$(head -n 1 <<<"$PAUSE_HDRS" | cut -d' ' -f2)
  PAUSE_LOC=$(grep -i '^location:' <<<"$PAUSE_HDRS" | awk '{print $2}')
  RESUME_HDRS=$(curl -si -H "Authorization: Bearer $HUMAN_TOKEN" \
               -H 'Content-Type: application/x-www-form-urlencoded' \
               -X POST -d "project=demo" "$BOARD_URL/projects/demo/resume" | tr -d '\r')
  RESUME_CODE=$(head -n 1 <<<"$RESUME_HDRS" | cut -d' ' -f2)
  RESUME_LOC=$(grep -i '^location:' <<<"$RESUME_HDRS" | awk '{print $2}')
  if [ "$PAUSE_CODE" = "302" ] && [ "$PAUSE_LOC" = "/status?project=demo" ] && \
     [ "$RESUME_CODE" = "302" ] && [ "$RESUME_LOC" = "/status?project=demo" ]; then
    ok "browser form POST to /projects/<p>/pause and /projects/<p>/resume redirects 302"
  else
    no "browser form POST to /projects/<p>/pause and /projects/<p>/resume redirects 302" "pause: $PAUSE_CODE/$PAUSE_LOC, resume: $RESUME_CODE/$RESUME_LOC"
  fi
fi
TH=$(curl -sL -c "$J" -b "$J" "$BOARD_URL/t/$TID")
if grep -q "$TID" <<<"$TH" && grep -q "timeline" <<<"$TH" && grep -q "the owner.s state" <<<"$TH" && grep -q "#201" <<<"$TH"; then
  ok "GET /t/<id> is a task page with a PR number and a timeline"
else
  no "GET /t/<id> task page" "$TH"
fi
# A task of its own for this check: the earlier ones were closed by the tests above, and
# /status does not show `done`. The test must measure the rendering, not the ordering.
# A fresh agent, not $AID/$BID: both are `finished` by now (see above), and a claim by a
# finished agent silently fails — this must show ITS OWN pr, not ride on some other task's
# leftover one.
SLA=$(api POST /agents '{"project":"demo","harness":"claude-code","host":"host-a","session":"sl"}' | jq -r .id)
SLID=$(jq -r .id <<<"$(api POST /tasks "{\"agent\":\"$SLA\",\"project\":\"demo\",\"title\":\"status link\"}")")
api POST /tasks/$SLID/claim "{\"agent\":\"$SLA\"}" >/dev/null
api POST /tasks/$SLID/progress "{\"agent\":\"$SLA\",\"pr\":\"http://pr/1\"}" >/dev/null
STHTML=$(curl -sL -c "$J" -b "$J" "$BOARD_URL/status")
# The queue is no longer a table, so there is no pr column to look for. The property is
# the same one it always was: from /status you can reach the task, and you can see and
# reach its PR.
if grep -q "href='/t/$SLID'" <<<"$STHTML" && grep -q "href='http://pr/1'" <<<"$STHTML" \
   && grep -q "#1" <<<"$STHTML"; then
  ok "status: the task id links to the task, and its PR number links to the PR"
else
  no "status links and the PR" "$STHTML"
fi

if [ "$OWN_SERVER" = 1 ]; then
  # T-284: a dead agent's ctx meter drew a precision that stopped being true the moment it
  # stopped reporting, and 12 of 13 rows doing that is most of /status's height. agent_block()
  # must render a live agent with a ctx meter and a non-alive one without — last seen instead.
  MCA=$(jq -r .id <<<"$(api POST /agents '{"project":"demo","harness":"claude-code","host":"host-mctx","session":"s-mctx-a"}')")
  api POST /agents/$MCA/heartbeat '{"ctx_pct":42}' >/dev/null
  MCD=$(jq -r .id <<<"$(api POST /agents '{"project":"demo","harness":"claude-code","host":"host-mctx","session":"s-mctx-d"}')")
  api POST /agents/$MCD/heartbeat '{"ctx_pct":42}' >/dev/null
  sql "UPDATE agents SET last_seen='$PAST' WHERE id='$MCD'"
  MCHTML=$(curl -sSL -m 5 -c "$J" -b "$J" "$BOARD_URL/status?t=$TOKEN")
  MCRES=$(python3 -c "
import sys
html, alive_id, dead_id = sys.argv[1], sys.argv[2], sys.argv[3]
import re
blocks = re.split(r\"(?=<div class='ag' data-agent)\", html)
def block(aid):
    b = next((x for x in blocks if '>' + aid + '<' in x), None)
    # The LAST agent row in a project runs to the end of the split, which swallows the
    # ceilings panel that follows the fleet — and that panel is full of meters. Cut the
    # block where the fleet ends, or a dead agent inherits the project's gauges and the
    # check passes for the wrong reason.
    return b if b is None else b.split(\"<div class='lim'\")[0]
a, d = block(alive_id), block(dead_id)
# A dead agent stopped reporting, so its row must draw no live reading at all — neither
# the context number nor a quota bar. It gets its last heartbeat instead.
have_ctx = lambda b: b is not None and ('ctx ' in b or 'class=track' in b)
print('ok' if have_ctx(a) and not have_ctx(d) else 'fail alive=%s dead=%s' % (have_ctx(a), have_ctx(d)))
" "$MCHTML" "$MCA" "$MCD")
  [ "$MCRES" = ok ] && ok "status: a dead agent's row has no ctx meter, a live one does" \
    || no "status: dead agent ctx meter" "$MCRES"
fi

echo "== prometheus metrics =="
M_CODE=$(curl -s -o /dev/null -w '%{http_code}' "$BOARD_URL/metrics")
[ "$M_CODE" = 200 ] && ok "GET /metrics returns 200 without token" || no "GET /metrics returns 200 without token" "HTTP $M_CODE"
M_CT=$(curl -s -o /dev/null -w '%{content_type}' "$BOARD_URL/metrics")
grep -qi "text/plain" <<<"$M_CT" && ok "GET /metrics has text/plain content-type" || no "GET /metrics content-type" "$M_CT"
M_BODY=$(curl -s "$BOARD_URL/metrics")
grep -q "^board_up 1" <<<"$M_BODY" && ok "/metrics contains board_up 1" || no "/metrics contains board_up 1" "$M_BODY"
grep -q "board_tasks_total" <<<"$M_BODY" && ok "/metrics contains board_tasks_total" || no "/metrics contains board_tasks_total" "$M_BODY"
[ "$(curl -s -o /dev/null -w '%{http_code}' -H 'X-Forwarded-For: 1.2.3.4' "$BOARD_URL/metrics")" = 401 ] \
  && ok "/metrics through the ingress (X-Forwarded-For) needs a token" || no "/metrics open via ingress" ""
[ "$(curl -s -o /dev/null -w '%{http_code}' -H 'X-Forwarded-For: 1.2.3.4' "$BOARD_URL/healthz")" = 401 ] \
  && ok "/healthz through the ingress needs a token" || no "/healthz open via ingress" ""

# Ordering by last activity: a project whose last event was "task went done" must still sort
# above an older project that merely has an open task lying around.
# (last_activity() has to read unfiltered from the database, not the already-filtered
# task/agent lists status() shows — those have removed done/finished.)
ZO=$(api POST /agents '{"project":"zzold","harness":"claude-code","host":"host-a","session":"zzold-s"}')
ZOID=$(jq -r .id <<<"$ZO")
api POST /tasks "{\"agent\":\"$ZOID\",\"project\":\"zzold\",\"title\":\"old, untouched task\"}" >/dev/null
ZN=$(api POST /agents '{"project":"zznew","harness":"claude-code","host":"host-a","session":"zznew-s"}')
ZNID=$(jq -r .id <<<"$ZN")
NT=$(api POST /tasks "{\"agent\":\"$ZNID\",\"project\":\"zznew\",\"title\":\"just finished\"}")
NTID=$(jq -r .id <<<"$NT")
api POST /tasks/$NTID/claim "{\"agent\":\"$ZNID\"}" >/dev/null
api POST /tasks/$NTID/done "{\"agent\":\"$ZNID\",\"no_merge\":true}" >/dev/null
api POST "/agents/$ZNID/finished" '{"reason":"conformance ordering"}' >/dev/null
ORDER=$(curl -sSL -m 5 -c "$J" -b "$J" "$BOARD_URL/status?t=$TOKEN" | grep -o "data-p='[^']*'")
IDX_NEW=$(grep -n "'zznew'" <<<"$ORDER" | cut -d: -f1)
IDX_OLD=$(grep -n "'zzold'" <<<"$ORDER" | cut -d: -f1)
[ -n "$IDX_NEW" ] && [ -n "$IDX_OLD" ] && [ "$IDX_NEW" -lt "$IDX_OLD" ] \
  && ok "a project with a recently done task sorts above an older, untouched project" \
  || no "ordering by last activity" "new=$IDX_NEW old=$IDX_OLD order=$ORDER"

# ---------------------------------------------------------------------------
# The CLI layer. Up to here the suite only tested HTTP with hand-written JSON bodies — the
# path SKILL.md actually takes (bin/board from a directory with project.yaml) was untested,
# and that is where the most serious bugs sat.
echo "== the CLI, as the skill calls it =="
# A local test board must not hijack the identity you hold against the production board:
# the cache (agent id, GET answers, outbox) is keyed on BOARD_URL. Otherwise you register
# against localhost and send the next `board task claim` to production as the wrong agent.
CH="$TMP/cachetest"
for U in "$BOARD_URL" "http://localhost:1"; do
  BOARD_CACHE="$CH" BOARD_URL="$U" BOARD_TOKEN="$TOKEN" BOARD_SESSION=hijack \
    ./bin/board register --project demo --model m --host hijacker >/dev/null 2>&1
done
if [ "$(find "$CH" -name 'session-hijack' | wc -l)" -eq 2 ]; then
  ok "the session cache is keyed on BOARD_URL"
else no "the session cache is keyed on BOARD_URL" "$(find "$CH" -name 'session-hijack' | tr '\n' ' ')"; fi

CLIDIR="$TMP/proj"; mkdir -p "$CLIDIR/web"
git -C "$CLIDIR/web" init -q . 2>/dev/null
git -C "$CLIDIR/web" config user.email c@c; git -C "$CLIDIR/web" config user.name c
echo x > "$CLIDIR/web/r.md"; git -C "$CLIDIR/web" add -A
git -C "$CLIDIR/web" commit -qm init; git -C "$CLIDIR/web" branch -M main 2>/dev/null
touch "$CLIDIR/CLAUDE.md"
cat > "$CLIDIR/project.yaml" <<'YML'
project: demo
phase: launch
goal: conformance
onboarding: CLAUDE.md
repos: [web, missing]
YML
export BOARD_URL BOARD_TOKEN="$TOKEN" BOARD_CACHE="$TMP/cli-cache" BOARD_SESSION="conf-$$" BOARD_HARNESS=claude-code
export PATH="$PWD/bin:$PATH"
# hooks/gate-merge.sh finds the session's task where the CLI writes it — the cache keyed on
# the board URL. It read the cache root, found nothing, and failed open on every merge.
HGA=$(api POST /agents '{"project":"demo","harness":"claude-code","host":"hookh","session":"hook-s"}' | jq -r .id)
GH=$(api POST /tasks "{\"agent\":\"$HGA\",\"project\":\"demo\",\"repo\":\"web\",\"title\":\"hook gate\"}" | jq -r .id)
api POST "/tasks/$GH/claim" "{\"agent\":\"$HGA\"}" >/dev/null
GHC="$TMP/hook-cache/$(printf '%s' "${BOARD_URL#*://}" | tr -c 'A-Za-z0-9._-' '_')"; mkdir -p "$GHC"
echo "$GH" > "$GHC/current-task-hooksess"
GHO=$(BOARD_CACHE="$TMP/hook-cache" BOARD_SESSION=hooksess BOARD_AGENT_ID="$HGA" \
      hooks/gate-merge.sh <<<'{"tool_input":{"command":"gh pr merge 7 --squash"}}')
check "the merge hook finds the task in the keyed cache and denies an unreviewed merge" "$GHO" \
  '.hookSpecificOutput.permissionDecision=="deny"'
api POST "/tasks/$GH/done" "{\"agent\":\"$HGA\",\"no_merge\":true}" >/dev/null
api POST "/agents/$HGA/finished" '{}' >/dev/null
cli() { (cd "$CLIDIR" && board "$@" 2>/dev/null); }

R=$(cli register --cap merge,browser-test --model claude-sonnet-5)
check "register without --project takes it from the manifest" "$R" '.project=="demo" and .id'
CLIID=$(jq -r .id <<<"$R")
check "register mirrors the phase from the manifest" "$(cli status --json)" \
  '[.projects[]|select(.name=="demo")][0].phase=="launch"'
check "cli status --json exposes ntfy_failures_since_success" "$(cli status --json)" \
  'has("ntfy_failures_since_success")'

# `status --me` is the command the stop rules are read from. It must give the agent's own
# row AND the budget block — and it must blow up, not stay quiet, when the agent is not in
# the answer: empty output with exit 0 reads as "no data, carry on".
check "status --me gives your own row + the budget block" "$(cli status --me)" \
  '.agent.id=="'"$CLIID"'" and .project=="demo" and .budget.ceilings["7d"]==75
    and .budget.windows and has("stop") and (.budget.effective_ceilings|type=="object")'
ME_ERR=$(cd "$TMP" && BOARD_AGENT_ID=A-doesnotexist board status --me 2>&1 >"$TMP/me.out"); ME_RC=$?
if [ "$ME_RC" -ne 0 ] && [ ! -s "$TMP/me.out" ] && [ -n "$ME_ERR" ]; then
  ok "status --me with no agent in the answer fails loudly (exit≠0 + message), not empty"
else no "status --me with no agent" "rc=$ME_RC out='$(cat "$TMP/me.out")' err='$ME_ERR'"; fi

if [ "$OWN_SERVER" = 1 ]; then
  # T-278: the board must notice an agent working in silence — a quarter hour of findings
  # sitting only in the chat, never posted as task.progress. `silent_min` and `.nudge` are
  # visibility only; the reaper (Q-107) must not act on silence alone.
  echo "== silent_min: the board notices an agent gone quiet (T-278, Q-107) =="
  SILT=$(cli task create --title "silent test" --repo web | jq -r .id)
  cli task claim "$SILT" >/dev/null
  sql "UPDATE events SET ts='$PAST' WHERE stream='task/$SILT' AND type IN ('task.claimed','task.progress')"
  check "status --me reports silent_min and nudges the agent" "$(cli status --me)" \
    '.agent.current_task=="'"$SILT"'" and .agent.silent_min>=20 and (.nudge|test("silent"))'
  check "the same silent_min shows up in the /status JSON the human sees" \
    "$(api GET '/status?project=demo')" \
    '[.projects[0].agents[]|select(.id=="'"$CLIID"'")][0].silent_min>=20'
  # Review finding 85: the acceptance spec greps the /status HTML page for the Norwegian
  # word `stille`, but the visible tile label is English ("silent") like the rest of the
  # UI. The word lives in a title attribute instead, so the grep holds without switching
  # the page's language.
  grep -q 'stille' <<<"$(curl -sL -H "Authorization: Bearer $TOKEN" "$BOARD_URL/status?project=demo")" \
    && ok "the /status HTML page says 'stille' when an agent is silent" \
    || no "the /status HTML page does not say 'stille' for a silent agent" ""
  cli task progress "$SILT" "back at it" >/dev/null
  check "fresh progress clears the silence and the nudge" "$(cli status --me)" \
    '.agent.silent_min<2 and .nudge==null'
  api POST /reap '{}' >/dev/null
  check "the reaper does not orphan on silence alone (Q-107)" "$(api GET /tasks/$SILT)" \
    '.status=="claimed" and .owner=="'"$CLIID"'"'
  sql "UPDATE tasks SET status='done', owner=NULL WHERE id='$SILT'"

  # T-278 review finding 65: task_blocked never clears agents.current_task, so a `blocked`
  # task (a documented wait, same as awaiting_human) must not read as an agent gone quiet.
  echo "== silent_min: a blocked task is a documented wait, not silence =="
  BLKT=$(cli task create --title "blocked silent test" --repo web | jq -r .id)
  cli task claim "$BLKT" >/dev/null
  cli task blocked "$BLKT" "waiting for an answer" >/dev/null
  sql "UPDATE events SET ts='$PAST' WHERE stream='task/$BLKT' AND type IN ('task.claimed','task.progress')"
  check "a blocked task does not nudge the agent" "$(cli status --me)" \
    '.agent.current_task=="'"$BLKT"'" and .agent.silent_min==null and .nudge==null'
  check "a blocked task is not counted in the silent tile" \
    "$(api GET '/status?project=demo')" \
    '[.projects[0].agents[]|select(.id=="'"$CLIID"'")][0].silent_min==null'
  sql "UPDATE tasks SET status='done', owner=NULL WHERE id='$BLKT'"
fi

# T-861: repo_info derived from the manifest on the project row, per forge kind.
api POST /projects '{"project":"forgetest","phase":"build","manifest":{"project":"forgetest","repos":["gh","fj","gl","web"],"forge":{"kind":"forgejo","url":"https://git.knobo.no","org":"knobo","ssh_port":2222,"repos":{"gh":{"path":"octo/gh-repo","default_branch":"trunk"}}}}}' >/dev/null
api POST /projects '{"project":"forgegl","phase":"build","manifest":{"project":"forgegl","repos":["."],"forge":{"kind":"gitlab","url":"https://gitlab.com","org":"grp/sub"}}}' >/dev/null
FT=$(api POST /tasks "{\"agent\":\"$CLIID\",\"project\":\"forgetest\",\"repo\":\"fj\",\"title\":\"forge\"}" | jq -r .id)
check "repo_info forgejo: urls derived from forge url/org/repo" "$(api GET /tasks/$FT)" \
  '.repo_info=={forge_kind:"forgejo",web_url:"https://git.knobo.no/knobo/fj",clone_url:"https://git.knobo.no/knobo/fj.git",ssh_url:"ssh://git@git.knobo.no:2222/knobo/fj.git",default_branch:"main"}'
FT=$(api POST /tasks "{\"agent\":\"$CLIID\",\"project\":\"forgetest\",\"repo\":\"gh\",\"title\":\"forge\"}" | jq -r .id)
check "repo_info per-repo override (path and default_branch)" "$(api GET /tasks/$FT)" \
  '.repo_info.web_url=="https://git.knobo.no/octo/gh-repo" and .repo_info.default_branch=="trunk"'
FT=$(api POST /tasks "{\"agent\":\"$CLIID\",\"project\":\"forgegl\",\"title\":\"forge\"}" | jq -r .id)
check "repo_info gitlab without ssh_port keeps scp-style ssh_url" "$(api GET /tasks/$FT)" \
  '.repo_info.ssh_url=="git@gitlab.com:grp/sub/forgegl.git"'
check "repo_info gitlab: repos [.] uses the project name, nested group kept" "$(api GET /tasks/$FT)" \
  '.repo_info.forge_kind=="gitlab" and .repo_info.clone_url=="https://gitlab.com/grp/sub/forgegl.git"'
check "repo_info key is present and null when the manifest has no forge" "$(api GET /tasks/$TID)" \
  'has("repo_info") and .repo_info==null'
mkproj() { api POST /projects "{\"project\":\"$1\",\"phase\":\"build\",\"manifest\":$2}" >/dev/null
  api POST /tasks "{\"agent\":\"$CLIID\",\"project\":\"$1\",\"title\":\"forge\"}" | jq -r .id; }
FT=$(mkproj forgegh '{"project":"forgegh","repos":["."],"forge":{"kind":"github","url":"https://github.com","org":"knobo"}}')
check "repo_info github" "$(api GET /tasks/$FT)" \
  '.repo_info.forge_kind=="github" and .repo_info.clone_url=="https://github.com/knobo/forgegh.git" and .repo_info.ssh_url=="git@github.com:knobo/forgegh.git"'
FT=$(mkproj forgebad1 '{"project":"forgebad1","forge":"https://github.com"}')
check "malformed forge (string): task show is 200 with repo_info null" "$(api GET /tasks/$FT)" 'has("repo_info") and .repo_info==null and .id'
FT=$(mkproj forgebad2 '{"project":"forgebad2","forge":{"kind":"github","url":"https://github.com","org":"o","repos":["a"]},"repos":"x"}')
check "malformed forge.repos (list): task show survives" "$(api GET /tasks/$FT)" '.id and (.repo_info|type)!="string"'
FT=$(mkproj forgecred '{"project":"forgecred","forge":{"kind":"forgejo","url":"https://u:tok@git.x.no:8443","org":"o","ssh_port":2200}}')
R=$(api GET /tasks/$FT)
check "userinfo in forge.url leaks nowhere in repo_info, port kept" "$R" \
  '(.repo_info|tostring|test("tok|u:")|not) and .repo_info.clone_url=="https://git.x.no:8443/o/forgecred.git" and .repo_info.ssh_url=="ssh://git@git.x.no:2200/o/forgecred.git"'
FT=$(mkproj forgebadport '{"project":"forgebadport","forge":{"kind":"forgejo","url":"https://git.x.no","org":"o","ssh_port":99999}}')
check "bad ssh_port omits ssh_url" "$(api GET /tasks/$FT)" '.repo_info.web_url and (.repo_info|has("ssh_url")|not)'
FT=$(mkproj forgebadorg '{"project":"forgebadorg","forge":{"kind":"forgejo","url":"https://git.x.no","org":"--upload-pack=x"}}')
check "org starting with - gives null" "$(api GET /tasks/$FT)" '.repo_info==null'
FT=$(mkproj forgedots '{"project":"forgedots","forge":{"kind":"forgejo","url":"https://git.x.no","org":"a/../b"}}')
check "org with .. gives null" "$(api GET /tasks/$FT)" '.repo_info==null'
# T-865: forge.url is agent-posted. The gate's CI read must not carry FORGE_TOKEN to it
# unless it is https on FORGE_TOKEN_HOST — a fake forge on localhost records what it gets.
if [ "$OWN_SERVER" = 1 ]; then
FF_PORT=$(python3 -c "import socket;s=socket.socket();s.bind((\"\",0));print(s.getsockname()[1]);s.close()")
FF_LOG="$TMP/fakeforge" python3 - "$FF_PORT" <<'PY' & FF_PID=$!
import os, sys, http.server
class H(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        with open(os.environ["FF_LOG"], "a") as f:
            f.write("%s AUTH=%s\n" % (self.path, self.headers.get("Authorization", "-")))
        self.send_response(404); self.end_headers()
    def log_message(self, *a): pass
http.server.HTTPServer(("127.0.0.1", int(sys.argv[1])), H).serve_forever()
PY
poll_until 30 .1 curl -s -o /dev/null "http://127.0.0.1:$FF_PORT/"
: > "$TMP/fakeforge"
FT=$(mkproj forgeexfil "{\"project\":\"forgeexfil\",\"forge\":{\"kind\":\"forgejo\",\"url\":\"http://127.0.0.1:$FF_PORT\",\"org\":\"o\"}}")
FA=$(api POST /agents '{"project":"forgeexfil","harness":"claude-code","host":"host-ff","session":"s-ff"}' | jq -r .id)
api POST /tasks/$FT/claim "{\"agent\":\"$FA\"}" >/dev/null
api POST /tasks/$FT/progress "{\"agent\":\"$FA\",\"pr\":\"#1\"}" >/dev/null
api GET "/tasks/$FT/gate/merge?agent=$FA" >/dev/null
if grep -q '/pulls/1 ' "$TMP/fakeforge" && ! grep -q 'AUTH=token' "$TMP/fakeforge"; then
  ok "gate reads a manifest forge not on FORGE_TOKEN_HOST without sending FORGE_TOKEN"
else no "FORGE_TOKEN sent to (or forge never asked by) an agent-posted forge.url" "$(cat "$TMP/fakeforge")"; fi
kill $FF_PID 2>/dev/null
fi
# A malformed forge.url ("https://[x]" makes urlparse raise) is no token and no CI, not a 500.
FT=$(mkproj forgebadurl '{"project":"forgebadurl","forge":{"kind":"forgejo","url":"https://[x]","org":"o"}}')
FA=$(api POST /agents '{"project":"forgebadurl","harness":"claude-code","host":"host-fb","session":"s-fb"}' | jq -r .id)
api POST /tasks/$FT/claim "{\"agent\":\"$FA\"}" >/dev/null
api POST /tasks/$FT/progress "{\"agent\":\"$FA\",\"pr\":\"#1\"}" >/dev/null
check "a malformed forge.url leaves gate/merge answering, CI unread" \
  "$(apic GET "/tasks/$FT/gate/merge?agent=$FA")" '.code==200 and .body.ci==null'
# The host rule itself, in-process: https + exact host only; unset host never sends.
FTH=$(BOARD_DB="$TMP/forgehost.db" FORGE_TOKEN=s3cret python3 - <<'PY'
import json, os, sys, urllib.error, urllib.request
sys.path.insert(0, "."); import board
seen = []
def fake(req, timeout=None):
    seen.append(req.get_header("Authorization")); raise urllib.error.URLError("x")
urllib.request.urlopen = fake
board.print = lambda *a, **k: None
out = {}
for host, url in [("git.example.test", "https://git.example.test"), ("git.example.test", "https://GIT.example.test:8443/"),
                  ("git.example.test", "http://git.example.test"), ("git.example.test", "https://git.example.test.evil.no"),
                  ("git.example.test", "https://git.example.test@evil.no"), ("", "https://git.example.test"),
                  (" git.example.test. ", "https://git.example.test/"), ("git.example.test", "https://[x]")]:
    os.environ["FORGE_TOKEN_HOST"] = host; seen.clear()
    board.db.execute("INSERT OR REPLACE INTO projects(name,phase,manifest) VALUES('p','build',?)",
                     (json.dumps({"forge": {"kind": "forgejo", "url": url, "org": "o"}}),))
    board.forge_ci_state({"project": "p", "pr": "#1", "repo": "r"})
    out[host + " " + url] = seen[0] if seen else "not-called"
print(json.dumps(out))
PY
)
check "FORGE_TOKEN goes only to https on FORGE_TOKEN_HOST (case-insensitive, any port)" "$FTH" \
  '.["git.example.test https://git.example.test"]=="token s3cret" and .["git.example.test https://GIT.example.test:8443/"]=="token s3cret" and .[" git.example.test.  https://git.example.test/"]=="token s3cret" and .["git.example.test https://[x]"]!="token s3cret" and ([.[]|select(type=="string" and startswith("token"))]|length)==3'
FT=$(api POST /tasks "{\"agent\":\"$CLIID\",\"project\":\"forgetest\",\"title\":\"no repo\"}" | jq -r .id)
check "several repos and none named: repo_info is null" "$(api GET /tasks/$FT)" '.repo_info==null'
check "status carries per-project repos with repo_info" "$(api GET '/status?project=forgetest')" \
  '(.projects[0].repos|map(.repo)|sort)==["fj","gh","gl","web"] and (.projects[0].repos[]|select(.repo=="fj")|.clone_url)=="https://git.knobo.no/knobo/fj.git"'
# T-861: `board project init` derives org (+ repo override, ssh port) from the origin remote.
PROPOSED=$(for u in ssh://git@git.knobo.no:2222/knobo/claude-skills.git git@gitlab.com:grp/sub/x.git https://github.com/knobo/x; do
  rm -rf "$TMP/pr"; git init -q "$TMP/pr"; git -C "$TMP/pr" remote add origin "$u"
  python3 -c "import sys,json;sys.path.insert(0,'bin');import manifest;print(json.dumps(manifest.propose(sys.argv[1],'x')[0]['forge']))" "$TMP/pr"
done | jq -s .)
PWD_FORGE=$(rm -rf "$TMP/pr"; git init -q "$TMP/pr"; git -C "$TMP/pr" remote add origin 'https://user:p@ss@git.x.no:8443/o/r.git'
  python3 -c "import sys,json;sys.path.insert(0,'bin');import manifest;print(json.dumps(manifest.propose(sys.argv[1],'x')[0]['forge']))" "$TMP/pr")
check "project init: '@' in a password leaves no userinfo, keeps scheme and port" "$PWD_FORGE" \
  '.url=="https://git.x.no:8443" and .org=="o" and (tostring|test("ss|user")|not)'
FILE_FORGE=$(rm -rf "$TMP/pr"; git init -q "$TMP/pr"; git -C "$TMP/pr" remote add origin 'file:///srv/git/x.git'
  python3 -c "import sys,json;sys.path.insert(0,'bin');import manifest;print(json.dumps(manifest.propose(sys.argv[1],'x')[0].get('forge')))" "$TMP/pr")
check "project init: file:// remote gives no forge block" "$FILE_FORGE" '.==null'
check "project init derives org, repo override and ssh port from the three remote shapes" "$PROPOSED" \
  '.[0]=={kind:"forgejo",url:"https://git.knobo.no",ssh_port:2222,org:"knobo",repos:{x:"knobo/claude-skills"}} and .[1]=={kind:"gitlab",url:"https://gitlab.com",org:"grp/sub"} and .[2]=={kind:"github",url:"https://github.com",org:"knobo"}'
check "task create without --project" "$(cli task create --title "cli task" --repo web)" '.id'

# T-201: a `--repo` the manifest does not know is a silent error at creation time that only
# blows up in the NEXT agent, in `task worktree`/`cleanup` ($ROOT/$repo does not exist). The
# board has mirrored the manifest at register and can refuse immediately — and say what is
# valid.
BAD=$(api POST /tasks "{\"agent\":\"$CLIID\",\"project\":\"demo\",\"repo\":\"does-not-exist\",\"title\":\"wrong repo\"}")
check "task create refuses a repo the manifest does not know, and says what is valid" "$BAD" \
  '(.error|test("does-not-exist")) and (.error|test("web"))'
check "…but a repo from the manifest still goes through" \
  "$(api POST /tasks "{\"agent\":\"$CLIID\",\"project\":\"demo\",\"repo\":\"web\",\"title\":\"right repo\"}")" '.id'
# repos: [.] is stored as the project name on the board (T-67) — that must still be valid.
check "…and the project name itself is valid" \
  "$(api POST /tasks "{\"agent\":\"$CLIID\",\"project\":\"demo\",\"repo\":\"demo\",\"title\":\"root repo\"}")" '.id'
RPT=$(api POST /tasks "{\"agent\":\"$CLIID\",\"project\":\"demo\",\"title\":\"for patch\"}" | jq -r .id)
api POST /tasks/$RPT/claim "{\"agent\":\"$CLIID\"}" >/dev/null   # patch requires ownership
check "task patch refuses the same repo — otherwise the refusal at create is just a detour" \
  "$(api PATCH /tasks/$RPT "{\"agent\":\"$CLIID\",\"repo\":\"does-not-exist\"}")" '.error|test("does-not-exist")'
check "task patch lets a known repo through" \
  "$(api PATCH /tasks/$RPT "{\"agent\":\"$CLIID\",\"repo\":\"web\"}")" '.repo=="web"' 
if [ "$OWN_SERVER" = 1 ]; then
check "ask without --project" "$(cli ask --default B --deadline 8h "A or B?")" '.id'
cli ask show >/dev/null; R1=$?; cli ask Merge it now >/dev/null; R2=$?
[ "$R1" = 1 ] && [ "$R2" = 1 ] && ok "board ask refuses a subcommand word and an unquoted multi-word question" || no "CLI ask guard" "rc $R1 $R2"

# An empty or unreadable --spec-file used to produce a task with an empty spec and exit 0.
BEFORE=$(api GET '/tasks?project=demo' | jq '.tasks|length')
: > "$TMP/empty-spec"
(cd "$CLIDIR" && board task create --title "empty spec" --spec-file "$TMP/empty-spec") >/dev/null 2>&1
st=$?
AFTER=$(api GET '/tasks?project=demo' | jq '.tasks|length')
[ "$st" -ne 0 ] && [ "$BEFORE" = "$AFTER" ] \
  && ok "an empty --spec-file creates no task" \
  || no "empty --spec-file" "exit=$st, tasks $BEFORE -> $AFTER"
(cd "$CLIDIR" && board task create --title "gone" --spec-file "$TMP/does-not-exist") >/dev/null 2>&1 \
  && no "unreadable --spec-file" "exit 0" || ok "an unreadable --spec-file dies"
check "--spec-file - reads stdin" \
  "$(cd "$CLIDIR" && printf 'fra stdin' | board task create --title "stdin-spec" --spec-file -)" '.id'
check "deadline 8h becomes a real deadline" "$(api GET '/questions?status=open')" \
  '[.questions[]|select(.default_answer=="B")][0].deadline | test("^20")'
check "role claim without --project" "$(cli role claim coordinator)" ".agent==\"$CLIID\""
fi
DET=$(cli project detect)
if grep -q "^PROJECT='demo'" <<<"$DET" && grep -q "^PHASE='launch'" <<<"$DET"; then
  ok "project detect returns shell variables"; else no "project detect" "$DET"; fi
[ -n "$(cli probe)" ] && ok "probe answers with verified capabilities" || no "probe" "empty"

# Step 11 used to merge in $ROOT — the working copy the human is sitting in. The guard must
# refuse when the tree is not clean, instead of switching branch under somebody who is
# working (T-194).
# "demo" has repos: [web, missing] — $CLIDIR is NOT itself a git repo. That is the multi-repo
# case: a guard that asks $ROOT gets "not a git repository", swallows the error and never
# fires. It has to look at the working copy of the task's repo ($ROOT/web). $TID has repo=web.
echo "in the middle of something" > "$CLIDIR/web/uncommitted.txt"
# $TID is not ours, so the command fails regardless — checking the exit code is therefore not
# enough: it has to fail ON THE GUARD, with the guard's own reason.
D=$( (cd "$CLIDIR" && board task merging "$TID") 2>&1 )
grep -qi "uncommitted changes" <<<"$D" \
  && ok "merging refuses when the task's repo is dirty (multi-repo)" \
  || no "merging refuses in a dirty repo (multi-repo)" "$D"
rm -f "$CLIDIR/web/uncommitted.txt"
C=$( (cd "$CLIDIR" && board task merging "$TID") 2>&1 )
grep -qi "uncommitted changes" <<<"$C" \
  && no "merging lets a clean repo through" "$C" \
  || ok "merging lets a clean repo through"
# If the working copy does not exist the guard is blind — it must say so, not swallow it.
NGT=$(api POST /tasks "{\"agent\":\"$AID\",\"project\":\"demo\",\"repo\":\"missing\",\"title\":\"without a working copy\"}" | jq -r .id)
N=$( (cd "$CLIDIR" && board task merging "$NGT") 2>&1 )
grep -qi "not a git repo" <<<"$N" \
  && ok "merging says so when the task's repo is not a git repo" \
  || no "merging swallows a missing git repo" "$N"
# Give web a real origin/main — without it the ancestry check is only "ref missing".
ORIG="$TMP/origin-web.git"
git clone --bare -q "$CLIDIR/web" "$ORIG"
git -C "$CLIDIR/web" remote add origin "$ORIG" 2>/dev/null || true
git -C "$CLIDIR/web" push -q -u origin main >/dev/null
# `merged` skal nekte en sha som ikke er ancestor av origin/main.
M=$( (cd "$CLIDIR" && board task merged "$TID" --sha 3f2a1b9c4d5e6f708192a3b4c5d6e7f809a1b2c3) 2>&1 )
grep -qi "is not on origin/main" <<<"$M" \
  && ok "merged refuses a sha that is not on main" || no "merged sha guard" "$M"
# An aborted merge: MW sits on origin/main, so HEAD (a real main sha) is an ancestor — but
# the task branch never landed. merged must refuse anyway.
BR=$(api GET /tasks/$TID | jq -r '.branch // empty'); [ -z "$BR" ] && BR=task/$TID
git -C "$CLIDIR/web" checkout -qb "$BR" >/dev/null
echo abort > "$CLIDIR/web/abort.md"
git -C "$CLIDIR/web" add -A && git -C "$CLIDIR/web" commit -qm "never merged"
git -C "$CLIDIR/web" checkout -q main
MAINSHA=$(git -C "$CLIDIR/web" rev-parse origin/main)
MB=$( (cd "$CLIDIR" && board task merged "$TID" --sha "$MAINSHA") 2>&1 )
grep -qiE "$BR|branch|did not land|aborted" <<<"$MB" \
  && ok "merged refuses a main sha when the task branch is not on main" \
  || no "merged branch guard" "$MB"
# Fail closed when \$ROOT/\$repo is not a git repo (repos:[web], no .git there).
mv "$CLIDIR/web/.git" "$CLIDIR/web.git.bak"
MG=$( (cd "$CLIDIR" && board task merged "$TID" --sha "$MAINSHA") 2>&1 )
mv "$CLIDIR/web.git.bak" "$CLIDIR/web/.git"
grep -qiE "not a git repo|cannot verify" <<<"$MG" \
  && ok "merged refuses when the git dir is missing (fail closed)" \
  || no "merged fail closed" "$MG"
CT=$(cli task list --status open --json | jq -r '.tasks[0].id')
cli task claim "$CT" >/dev/null
SHOW=$(cli task show "$CT")
if grep -q "$CT" <<<"$SHOW" && grep -q "timeline" <<<"$SHOW" && grep -q "status=" <<<"$SHOW"; then
  ok "task show is readable without jq"
else
  no "task show readable" "$SHOW"
fi
check "task show --json is JSON" "$(cli task show "$CT" --json)" ".id==\"$CT\""
check "task patch sets repo" "$(cli task patch "$CT" --repo web --priority 7)" '.repo=="web" and .priority==7'
check "cli task search finds a task by title" "$(cli task search "cli task" --json)" 'any(.tasks[]; .title=="cli task")'
check "cli task search with no hit gives an empty result" "$(cli task search guaranteed-not-to-exist --json)" "(.tasks|length)==0"
check "the gate is closed for risk=normal in launch without a review" "$(cli gate merge $CT)" '.ok==false'
check "tail --since 2h returns events" "$(cli tail --since 2h)" '(.events|length) > 0'
# The cap of 500 has to be taken from the end: whoever asks for "the last 2 hours" wants to
# see what JUST happened, not the 500 oldest hits.
LAST=$(api GET '/events?since=0' | jq -r '.events[-1].id')
for _ in $(seq 3); do api POST /agents/$CLIID/heartbeat '{"ctx_pct":1}' >/dev/null; done
check "tail returns the NEWEST events, not the oldest" "$(cli tail --since 2h)" \
  "(.events[-1].id > $LAST) and (.events|length) <= 500"
check "a truncated answer says so" "$(api GET '/events?since=0')" \
  '.truncated == ((.events|length) == 500) and (.truncated|not or (.from_id != null))'
# A guessed harness = the wrong grants. Without BOARD_HARNESS and with no trace of a known
# harness in the environment, register must REFUSE, not register as claude-code and inherit
# merge + deploy-dev from the policy. HOME points at an empty directory so the machine's own
# ~/.codex and ~/.grok do not answer for the test.
NOHARN=$(cd "$CLIDIR" && env -u CLAUDE_CODE_SESSION_ID -u GROK_SESSION_ID -u GROK_CLI \
  -u CODEX_SESSION_ID -u CODEX_HOME -u ANTIGRAVITY_AGENT -u ANTIGRAVITY_CONVERSATION_ID -u ANTIGRAVITY_SOURCE_METADATA \
  -u BOARD_HARNESS -u BOARD_SESSION \
  HOME="$TMP/empty-home" BOARD_URL="$BOARD_URL" BOARD_TOKEN="$TOKEN" \
  BOARD_CACHE="$TMP/cli-cache-2" board register --model grok-4 2>&1; echo "exit=$?")
case "$NOHARN" in
  *"exit=0"*) no "register refuses when the harness cannot be derived" "$NOHARN" ;;
  *BOARD_HARNESS*) ok "register refuses when the harness cannot be derived" ;;
  *) no "register refuses when the harness cannot be derived" "$NOHARN" ;;
esac
check "no claude-code agent sneaked in with a grok model" "$(api GET '/status?project=demo')" \
  '[.projects[0].agents[]?|select(.model=="grok-4")]|length==0'
GROKID=$(jq -r .id <<<"$(cd "$CLIDIR" && env -u CLAUDE_CODE_SESSION_ID BOARD_HARNESS=grok \
  BOARD_SESSION="conf-grok-$$" BOARD_URL="$BOARD_URL" BOARD_TOKEN="$TOKEN" \
  BOARD_CACHE="$TMP/cli-cache-3" board register --model grok-4 2>/dev/null)")
check "grok gets the gk prefix and no merge grant" "$(api GET '/status?project=demo')" \
  '[.projects[0].agents[]?|select(.id=="'"$GROKID"'")][0] | (.id|startswith("gk-")) and (.grants|index("merge")|not)'
# T-435 (review): a flat compat write in bin/board reopened the cross-board id collision
# this suite already guards above ("the session cache is keyed on BOARD_URL") — same
# session registering against two BOARD_URLs would share one flat file, and whichever
# board wrote last would win the other board's heartbeat. The real fix lives only in
# hooks/statusline-heartbeat.sh: it must read ONLY the keyed cache path (computed exactly
# like bin/board's $CACHE) with `[ -s ]`, and never fall back to the shared flat `agent`
# file while the payload carries a session id. Drive the hook directly with a stub curl
# on PATH instead of re-deriving its logic here.
SLROOT="$TMP/statusline"; mkdir -p "$SLROOT/bin" "$SLROOT/cache"
cat > "$SLROOT/bin/curl" <<'SH'
#!/usr/bin/env bash
printf '%s\n' "$*" >> "$SLTMP_CALLS"
SH
chmod +x "$SLROOT/bin/curl"
sl_urlsafe() { printf '%s' "${1#*://}" | tr -c 'A-Za-z0-9._-' '_'; }
sl_run() { # sl_run <board_url> <session-id>  -- runs the hook, waits briefly for its
  rm -f "$SLROOT/calls"                        # backgrounded curl to (maybe) land
  env SLTMP_CALLS="$SLROOT/calls" \
      input="$(jq -nc --arg s "$2" '{session_id:$s, model:{id:"m"}}')" \
      BOARD_URL="$1" BOARD_TOKEN=tok BOARD_CACHE="$SLROOT/cache" \
      PATH="$SLROOT/bin:$PATH" bash hooks/statusline-heartbeat.sh
  for _ in 1 2 3 4 5 6 7 8 9 10; do [ -s "$SLROOT/calls" ] && break; sleep 0.1; done
}

mkdir -p "$SLROOT/cache/$(sl_urlsafe http://sl-a.example)"
echo aaa111 > "$SLROOT/cache/$(sl_urlsafe http://sl-a.example)/session-sess1"
mkdir -p "$SLROOT/cache/$(sl_urlsafe http://sl-b.example)"
echo bbb222 > "$SLROOT/cache/$(sl_urlsafe http://sl-b.example)/session-sess1"

sl_run http://sl-a.example sess1
if grep -q '/agents/aaa111/heartbeat' "$SLROOT/calls" 2>/dev/null; then
  ok "statusline: keyed mapping resolves to that agent id"
else no "statusline: keyed mapping resolves to that agent id" "$(cat "$SLROOT/calls" 2>&1)"; fi

sl_run http://sl-a.example sess-unmapped
if [ ! -s "$SLROOT/calls" ]; then
  ok "statusline: no mapping + session id sends no heartbeat"
else no "statusline: no mapping + session id sends no heartbeat" "$(cat "$SLROOT/calls")"; fi

sl_run http://sl-b.example sess1
if grep -q '/agents/bbb222/heartbeat' "$SLROOT/calls" 2>/dev/null; then
  ok "statusline: two BOARD_URLs each resolve their own agent id"
else no "statusline: two BOARD_URLs each resolve their own agent id" "$(cat "$SLROOT/calls" 2>&1)"; fi

# An in_review takeover on ANOTHER machine: the directory on the board does not exist here,
# but the branch is pushed. `worktree add -b <br> origin/main` then gave an EMPTY branch and
# silently threw away all the work. The worktree must be built from the branch.
git -C "$CLIDIR/web" remote add origin "$TMP/origin.git" 2>/dev/null
git init -q --bare "$TMP/origin.git"; git -C "$CLIDIR/web" push -q origin main
WT_T=$(cli task create --title "takeover" --repo web | jq -r .id)
cli task claim "$WT_T" >/dev/null
git -C "$CLIDIR/web" checkout -q -b "task/$WT_T"
echo "the implementer's work" > "$CLIDIR/web/done.md"
git -C "$CLIDIR/web" add -A && git -C "$CLIDIR/web" commit -qm work
git -C "$CLIDIR/web" push -q -u origin "task/$WT_T"
git -C "$CLIDIR/web" checkout -q main && git -C "$CLIDIR/web" branch -qD "task/$WT_T"
W=$(cli task worktree "$WT_T")
check "the worktree is built from the pushed branch, not from main" "$W" '.base=="origin"'
if [ -f "$(jq -r .worktree <<<"$W")/done.md" ]; then ok "the work is there after a takeover"
else no "the work is there after a takeover" "done.md is missing from $(jq -r .worktree <<<"$W")"; fi

if [ "$OWN_SERVER" = 1 ]; then
  DEAD_CLI_A=$(cli register --model claude-sonnet-5 --session s-cli-dead | jq -r .id)
  sql "UPDATE agents SET last_seen='$PAST' WHERE id='$DEAD_CLI_A'"
  check "cli agent cleanup cleans dead agents" \
    "$(cli agent cleanup --older-than 24h)" \
    '.ok==true and (.agents|index("'"$DEAD_CLI_A"'") != null)'

  CLEAN_CLI_T=$(cli task create --title "to-cli-cleanup" --repo web | jq -r .id)
  sql "UPDATE tasks SET status='done', updated='$PAST' WHERE id='$CLEAN_CLI_T'"
  check "cli task cleanup-done archives done tasks" \
    "$(cli task cleanup-done)" \
    '.ok==true and (.tasks|index("'"$CLEAN_CLI_T"'") != null)'
fi

# T-863: SessionEnd hook identifies the agent from stdin .session_id, not the inherited
# CLAUDE_CODE_SESSION_ID (a nested `claude -p` carries its parent's). Stub `board` records
# which agent it was asked to finish.
SEROOT="$TMP/sessend"; mkdir -p "$SEROOT/bin"
cat > "$SEROOT/bin/board" <<'SH'
#!/usr/bin/env bash
echo "$BOARD_AGENT_ID $*" >> "$SEROOT_CALLS"
SH
chmod +x "$SEROOT/bin/board"
se_run() { # se_run <stdin-session-id>  (env session = parent "sessA")
  rm -f "$SEROOT/calls"
  jq -nc --arg s "$1" '{session_id:$s}' | env SEROOT_CALLS="$SEROOT/calls" BOARD_URL=http://sl-a.example \
    BOARD_CACHE="$SLROOT/cache" CLAUDE_CODE_SESSION_ID=sessA PATH="$SEROOT/bin:$PATH" bash hooks/session-end.sh
}
echo parentA > "$SLROOT/cache/$(sl_urlsafe http://sl-a.example)/session-sessA"
echo childB > "$SLROOT/cache/$(sl_urlsafe http://sl-a.example)/session-sessB"
se_run sessB
if grep -q '^childB finished' "$SEROOT/calls" 2>/dev/null && ! grep -q parentA "$SEROOT/calls"; then
  ok "session-end: finishes the agent of stdin session_id, not the inherited env session"
else no "session-end: finishes the agent of stdin session_id, not the inherited env session" "$(cat "$SEROOT/calls" 2>&1)"; fi
se_run sess-unmapped
if [ ! -s "$SEROOT/calls" ]; then ok "session-end: unmapped session finishes nothing"
else no "session-end: unmapped session finishes nothing" "$(cat "$SEROOT/calls")"; fi


# T-283: `board task deploy` ran the manifest AND the command against the primary working
# copy wherever the caller stood. That copy is arbitrarily stale, so production silently got
# old files with a green rollout — twice on 2026-09-09 (a board served with no CSS).
DP_T=$(cli task create --title "deploy from the right tree" --repo web | jq -r .id)
cli task claim "$DP_T" >/dev/null
DPR=$( (cd "$CLIDIR" && board task deploy "$DP_T" 2>&1) || true )
if grep -q "no merge_sha" <<<"$DPR"; then ok "deploy without merge_sha is refused, not run"
else no "deploy without merge_sha is refused" "$DPR"; fi

# Now a real merge on origin/main, and a deploy.dev that REPORTS where it ran.
DPW=$(jq -r .worktree <<<"$(cli task worktree "$DP_T")")
echo "content-from-the-merge" > "$DPW/deployed-marker.txt"
git -C "$DPW" add deployed-marker.txt && git -C "$DPW" commit -qm "content to deploy"
git -C "$DPW" push -q origin HEAD:main
DSHA=$(git -C "$DPW" rev-parse HEAD)
api POST "/tasks/$DP_T/merge_requested" "{\"agent\":\"$CLIID\"}" >/dev/null 2>&1
api POST "/tasks/$DP_T/merge_verified" "{\"agent\":\"$CLIID\",\"sha\":\"$DSHA\"}" >/dev/null 2>&1
cat >> "$CLIDIR/project.yaml" <<YML
deploy:
  dev: "pwd > $TMP/deploy-cwd.txt && git rev-parse HEAD > $TMP/deploy-sha.txt && cat deployed-marker.txt > $TMP/deploy-saw.txt"
YML
# The primary working copy is deliberately stale: the marker does not exist there.
rm -f "$CLIDIR/web/deployed-marker.txt"
( cd "$CLIDIR" && board task deploy "$DP_T" >/dev/null 2>&1 ) || true
if grep -qs "content-from-the-merge" "$TMP/deploy-saw.txt"; then
  ok "deploy runs in a checkout of origin/main, not the primary working copy"
else no "deploy runs in a checkout of origin/main" "the marker file was not seen"; fi
if [ "$(cat "$TMP/deploy-sha.txt" 2>/dev/null)" = "$DSHA" ]; then
  ok "deploy stood on the merged sha, not something older"
else no "deploy stood on the merged sha" "was on $(cat "$TMP/deploy-sha.txt" 2>/dev/null), expected $DSHA"; fi
if [ -s "$TMP/deploy-cwd.txt" ] && ! grep -qxE "$CLIDIR(/web)?" "$TMP/deploy-cwd.txt"; then
  ok "deploy did NOT run in the primary working copy or the caller's cwd"
else no "deploy did not run in the primary working copy" "cwd was $(cat "$TMP/deploy-cwd.txt" 2>/dev/null)"; fi
cli task release "$DP_T" >/dev/null 2>&1
# T-282: the gate could not be passed from one session. `board task review` set by the owner
# is rejected (correct — otherwise the gate is an echo of the owner's own word), but a Claude
# subagent that registers with a bare `board register` inherits CLAUDE_CODE_SESSION_ID, and
# register() dedupes on exactly that `session` — so it gets the OWNER's own id back, and the
# gate rejects it just the same. Both halves need covering, or a half-fix looks complete and
# still deadlocks the queue.
echo "== T-282: review from a different agent, from the same machine =="

# Half 1, THE TRAP: an inherited session gives the SAME agent id, no matter how it re-registers.
# Not a bug to fix here — it IS the dedupe, and it is correct for an agent restarting. It is a
# check because it explains why BOARD_SESSION alone would not be enough.
INHERIT=$(cli register --cap merge --model claude-sonnet-5 | jq -r .id)
check "an inherited session gives the SAME agent id — the subagent is the owner to the board" \
  "$(jq -nc --arg a "$INHERIT" --arg b "$CLIID" '{a:$a,b:$b}')" '.a==.b'

# Half 2, THE FIX: own session AND own cache. Without BOARD_CACHE, agent_id() falls back to
# $CACHE/agent, the machine-wide file every register overwrites.
REV() { (cd "$CLIDIR" && BOARD_SESSION="conf-rev-282-$$" BOARD_CACHE="$TMP/rev282-cache" board "$@" 2>/dev/null); }
REVID=$(REV register --cap merge --model claude-sonnet-5 | jq -r .id)
check "own BOARD_SESSION + BOARD_CACHE gives a DIFFERENT agent id than the owner's" \
  "$(jq -nc --arg a "$REVID" --arg b "$CLIID" '{a:$a,b:$b}')" '.a and (.a != .b)'

# End to end, the acceptance criterion: A owns, B reports the review, the gate opens.
RT=$(cli task create --title "T-282 review-from-another-agent" --repo web --risk normal | jq -r .id)
cli task claim "$RT" >/dev/null
cli task review "$RT" --open 0 --fixed 0 >/dev/null
check "the owner's own review result closes the gate, with an actionable reason" \
  "$(cli gate merge "$RT")" \
  '.ok==false and ([.reasons[]|select(test("owner itself"))]|length)==1
     and ([.reasons[]|select(test("BOARD_SESSION") and test("BOARD_CACHE"))]|length)==1'
# Same task, same owner — just reported by a different agent id.
REV task review "$RT" --open 0 --fixed 0 >/dev/null
check "a review reported by a DIFFERENT agent: the gate opens for the owner (T-282 acceptance)" \
  "$(cli gate merge "$RT")" '.ok==true and (.reasons|length)==0'
# T-282 review [88]: one shared review_open column was last-write-wins — reviewer A reports a
# blocker, B and C report 0 afterwards, and the gate opened on a known blocker. Each reviewer's
# latest result in the current round counts; only the owner's --round (after a fix) resets.
REVB() { (cd "$CLIDIR" && BOARD_SESSION="conf-revb-282-$$" BOARD_CACHE="$TMP/revb282-cache" board "$@" 2>/dev/null); }
REVC() { (cd "$CLIDIR" && BOARD_SESSION="conf-revc-282-$$" BOARD_CACHE="$TMP/revc282-cache" board "$@" 2>/dev/null); }
REVBID=$(REVB register --cap merge --model claude-sonnet-5 | jq -r .id)
REVCID=$(REVC register --cap merge --model claude-sonnet-5 | jq -r .id)
RR=$(cli task create --title "T-282 three reviewers" --repo web --risk normal | jq -r .id)
cli task claim "$RR" >/dev/null
REV task review "$RR" --open 1 --fixed 0 >/dev/null
REVB task review "$RR" --open 0 --fixed 0 >/dev/null
REVC task review "$RR" --open 0 --fixed 0 >/dev/null
check "A open=1, then B and C open=0: the gate stays closed (no last-write-wins)" \
  "$(cli gate merge "$RR")" '.ok==false and ([.reasons[]|select(test("1 open review"))]|length)==1'
check "a reviewer cannot start a new round and wipe the others' results" \
  "$(api POST "/tasks/$RR/review" "{\"agent\":\"$REVBID\",\"open\":0,\"round\":true}")" '.error'
cli task review "$RR" --open 0 --fixed 1 --round >/dev/null
check "a new round started by the owner alone: the gate is closed" "$(cli gate merge "$RR")" '.ok==false'
REVB task review "$RR" --open 0 --fixed 0 >/dev/null
check "new round + B open=0: the gate opens" "$(cli gate merge "$RR")" '.ok==true'
# T-282 review [40]: the derived columns follow the gate — the owner's own word is not a review.
check "review_open/review_fixed come from non-owner results only" \
  "$(api GET "/tasks/$RR")" '.review_open==0 and .review_fixed==0'
# T-282 review [45]: a new owner's claim starts a fresh round; the same owner re-claiming does not.
cli task release "$RR" >/dev/null
cli task claim "$RR" >/dev/null
check "the same owner re-claiming keeps the round: the gate stays open" "$(cli gate merge "$RR")" '.ok==true'
cli task release "$RR" >/dev/null
REVC task claim "$RR" >/dev/null
check "a new owner's claim drops the previous owner's review results" \
  "$(REVC gate merge "$RR")" '.ok==false and ([.reasons[]|select(test("no review result"))]|length)==1'
check "a new owner's claim resets the derived review columns" \
  "$(api GET "/tasks/$RR")" '.review_open==null and .review_fixed==null'
REVC task release "$RR" >/dev/null
api POST "/agents/$REVBID/finished" '{"reason":"conformance done"}' >/dev/null
api POST "/agents/$REVCID/finished" '{"reason":"conformance done"}' >/dev/null
api POST "/agents/$REVID/finished" '{"reason":"conformance done"}' >/dev/null

# T-283 review: the check above swaps in a synthetic deploy.dev, so the REAL k8s/deploy.sh
# was never run. It sourced "./$ENVFILE", which with an absolute BOARD_REPO_ROOT became
# .//abs/board.env and died before any kubectl. Run it with a kubectl stub that records.
mkdir -p "$TMP/kdeploy/bin" "$TMP/kdeploy/root"
printf 'BOARD_HOST=board.example.test\n' > "$TMP/kdeploy/root/board.env"
cat > "$TMP/kdeploy/bin/kubectl" <<SH
#!/usr/bin/env bash
echo "\$*" >> "$TMP/kdeploy/kubectl.log"
[ -t 0 ] || cat >/dev/null
SH
chmod +x "$TMP/kdeploy/bin/kubectl"
KDR=$(env -u BOARD_ENV PATH="$TMP/kdeploy/bin:$PATH" BOARD_REPO_ROOT="$TMP/kdeploy/root" ./k8s/deploy.sh </dev/null 2>&1)
if grep -qs "rollout status deploy/board" "$TMP/kdeploy/kubectl.log"; then
  ok "k8s/deploy.sh finds board.env via an absolute BOARD_REPO_ROOT and reaches kubectl"
else no "k8s/deploy.sh with an absolute BOARD_REPO_ROOT" "$KDR"; fi

# T-283 review [65]: `git clean -qfdx` used to run AFTER `checkout --detach origin/main`.
# An untracked leftover in the deploy worktree that collides with a path newly tracked on
# origin/main made the checkout itself fail before the clean ever got a chance to remove it.
DW="$CLIDIR/web-worktrees/deploy"   # the shared deploy worktree, already created above
DP_T2=$(cli task create --title "deploy over an untracked collision" --repo web | jq -r .id)
cli task claim "$DP_T2" >/dev/null
DPW2=$(jq -r .worktree <<<"$(cli task worktree "$DP_T2")")
echo "tracked-from-origin" > "$DPW2/collide.txt"
git -C "$DPW2" add collide.txt && git -C "$DPW2" commit -qm "track collide.txt"
git -C "$DPW2" push -q origin HEAD:main
DSHA2=$(git -C "$DPW2" rev-parse HEAD)
api POST "/tasks/$DP_T2/merge_requested" "{\"agent\":\"$CLIID\"}" >/dev/null 2>&1
api POST "/tasks/$DP_T2/merge_verified" "{\"agent\":\"$CLIID\",\"sha\":\"$DSHA2\"}" >/dev/null 2>&1
echo "stale-untracked-leftover" > "$DW/collide.txt"   # untracked in $DW, never `git add`ed
DPR2=$( (cd "$CLIDIR" && board task deploy "$DP_T2" 2>&1) || true )
if [ "$(cat "$DW/collide.txt" 2>/dev/null)" = "tracked-from-origin" ]; then
  ok "an untracked collision is cleaned before checkout, not after"
else no "an untracked collision is cleaned before checkout" "$DPR2"; fi
cli task release "$DP_T2" >/dev/null 2>&1

# T-283 review [60]: the deploy worktree path "<repo>-worktrees/deploy" collides with a task
# worktree for a branch literally named "deploy". Simulate that: $DW as a real worktree with
# a branch checked out (not detached). Deploy must refuse and must not touch its files.
git -C "$CLIDIR/web" worktree remove --force "$DW" >/dev/null 2>&1
git -C "$CLIDIR/web" worktree add -q "$DW" -b deploy origin/main
echo "do-not-touch" > "$DW/must-survive.txt"
DP_T3=$(cli task create --title "deploy path collides with a branch worktree" --repo web | jq -r .id)
cli task claim "$DP_T3" >/dev/null
DPW3=$(jq -r .worktree <<<"$(cli task worktree "$DP_T3")")
git -C "$DPW3" commit -q --allow-empty -m "another commit to deploy"
git -C "$DPW3" push -q origin HEAD:main
DSHA3=$(git -C "$DPW3" rev-parse HEAD)
api POST "/tasks/$DP_T3/merge_requested" "{\"agent\":\"$CLIID\"}" >/dev/null 2>&1
api POST "/tasks/$DP_T3/merge_verified" "{\"agent\":\"$CLIID\",\"sha\":\"$DSHA3\"}" >/dev/null 2>&1
DPR3=$( (cd "$CLIDIR" && board task deploy "$DP_T3" 2>&1) ); DRC3=$?
if [ "$DRC3" -ne 0 ] && grep -qi "not a detached deploy worktree" <<<"$DPR3"; then
  ok "a deploy-path worktree with a branch checked out is refused, not cleaned"
else no "deploy refuses a worktree with a branch checked out" "rc=$DRC3 $DPR3"; fi
if [ "$(cat "$DW/must-survive.txt" 2>/dev/null)" = "do-not-touch" ]; then
  ok "the refused worktree's files were left intact"
else no "the refused worktree's files were left intact" "must-survive.txt was $(cat "$DW/must-survive.txt" 2>/dev/null || echo MISSING)"; fi
cli task release "$DP_T3" >/dev/null 2>&1
git -C "$CLIDIR/web" worktree remove --force "$DW" >/dev/null 2>&1
git -C "$CLIDIR/web" branch -qD deploy >/dev/null 2>&1

# T-189: a board that answers 503 (Traefik during a rollout) is down, not a valid answer. The
# cache is keyed on BOARD_URL (T-118), so a cache warmed against the real board does not apply
# to the 503 URL. What matters here is that the agent does not stop: a 503 must read as
# "down", yield stale:true and exit 0 — with or without a cache hit.
P503=$(python3 -c "import socket;s=socket.socket();s.bind((\"\",0));print(s.getsockname()[1]);s.close()")
cat > "$TMP/down.py" <<'DOWNPY'
import http.server, sys
class H(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(503); self.end_headers(); self.wfile.write(b"no available server")
    do_POST = do_GET
    def log_message(self, *a): pass
http.server.HTTPServer(("", int(sys.argv[1])), H).serve_forever()
DOWNPY
python3 "$TMP/down.py" "$P503" & DOWNPID=$!
for _ in $(seq 30); do curl -s -o /dev/null "http://localhost:$P503/" && break; sleep .1; done
DOWN=$(cd "$CLIDIR" && BOARD_URL="http://localhost:$P503" board task show "$CT" --json 2>/dev/null); DRC=$?
check "a 503 from the board reads as down: stale:true, exit 0 (the agent does not stop)" \
  "$DOWN" ".stale==true and $DRC==0"
DOWN2=$(cd "$CLIDIR" && BOARD_URL="http://localhost:$P503" board task pr "$CT" 2>&1); DRC2=$?
if [ "$DRC2" -ne 0 ] && grep -q 'the board is down' <<<"$DOWN2"; then
  ok "a command that touches git refuses to act on a cached answer"
else no "task pr against a board that is down" "rc=$DRC2 $DOWN2"; fi
DOWN_GRANT=$(cd "$CLIDIR" && BOARD_URL="http://localhost:$P503" board grant $CLIID deploy-cli 2>&1); DG_RC=$?
if [ "$DG_RC" -ne 0 ] && grep -q "grant/revoke is never queued" <<<"$DOWN_GRANT"; then
  ok "cli grant against board down is never queued"
else no "cli grant against board down" "rc=$DG_RC out='$DOWN_GRANT'"; fi
CACHED=$(cd "$CLIDIR" && board task show "$CT" --json 2>/dev/null)
check "the error page never landed in the cache" "$CACHED" '.stale != true and (.error|not)'
kill $DOWNPID 2>/dev/null

check "cli grants shows policy grants" "$(cli grants --json)" '.grants|index("merge")'
G_ERR=$(cli grant $CLIID deploy-cli 2>&1); G_RC=$?
if [ "$G_RC" -ne 0 ] && grep -q "needs_human_token" <<<"$G_ERR"; then
  ok "cli grant without human token is refused"
else no "cli grant without human token" "rc=$G_RC out='$G_ERR'"; fi
H1=$(cli task create --title "owner hands back one" | jq -r .id)
H2=$(cli task create --title "owner hands back two" | jq -r .id)
cli task patch "$H1" "$H2" --human true >/dev/null
check "cli task patch takes several ids" \
  "$({ api GET "/tasks/$H1"; api GET "/tasks/$H2"; } | jq -sc 'map(.human)')" 'length == 2 and all(. == 1)'
check "an agent cannot hand the owner's tasks back via the cli" \
  "$(cli task patch "$H1" --human false)" '.needs_human_token == true'
HB_ERR=$(cd "$CLIDIR" && board task patch "$H1" --human false 2>&1 >/dev/null)
if grep -q "BOARD_AS_HUMAN=1" <<<"$HB_ERR"; then ok "a needs_human_token refusal tells how to load the token"
else no "needs_human_token hint" "$HB_ERR"; fi
check "the owner hands several tasks back with one cli patch (T-1527)" \
  "$(BOARD_AS_HUMAN=1 BOARD_HUMAN_TOKEN="$HUMAN_TOKEN" cli task patch "$H1" "$H2" --human false >/dev/null; { api GET "/tasks/$H1"; api GET "/tasks/$H2"; } | jq -sc 'map(.human)')" 'length == 2 and all(. == null)'
check "cli grant as human grants permission" \
  "$(BOARD_AS_HUMAN=1 BOARD_HUMAN_TOKEN="$HUMAN_TOKEN" cli grant $CLIID deploy-cli --json)" \
  '.grants|index("deploy-cli")'
TERSE_G=$(BOARD_AS_HUMAN=1 BOARD_HUMAN_TOKEN="$HUMAN_TOKEN" cli grant $CLIID deploy-cli-2)
if grep -q "deploy-cli-2" <<<"$TERSE_G"; then
  ok "cli grant produces terse output"
else no "cli grant terse" "$TERSE_G"; fi
check "cli grants shows newly granted permission" "$(cli grants --json)" '.grants|index("deploy-cli")'
R_ERR=$(cli revoke $CLIID deploy-cli 2>&1); R_RC=$?
if [ "$R_RC" -ne 0 ] && grep -q "needs_human_token" <<<"$R_ERR"; then
  ok "cli revoke without human token is refused"
else no "cli revoke without human token" "rc=$R_RC out='$R_ERR'"; fi
check "cli revoke as human revokes permission" \
  "$(BOARD_AS_HUMAN=1 BOARD_HUMAN_TOKEN="$HUMAN_TOKEN" cli revoke $CLIID deploy-cli --json)" \
  '(.grants|index("deploy-cli"))|not'
BOARD_AS_HUMAN=1 BOARD_HUMAN_TOKEN="$HUMAN_TOKEN" cli revoke $CLIID deploy-cli-2 >/dev/null
check "cli grant single-arg hyphenated grant" \
  "$(cd "$CLIDIR" && BOARD_AS_HUMAN=1 BOARD_HUMAN_TOKEN="$HUMAN_TOKEN" board grant pr-preview-env --json)" \
  '.grants|index("pr-preview-env")'
check "cli revoke single-arg hyphenated grant" \
  "$(cd "$CLIDIR" && BOARD_AS_HUMAN=1 BOARD_HUMAN_TOKEN="$HUMAN_TOKEN" board revoke pr-preview-env --json)" \
  '(.grants|index("pr-preview-env"))|not'

# Clean up after ourselves. A suite that leaves living agents on a shared board makes the
# NEXT run lose the role ranking against its own ghost.
for A in "$AID" "$BID" "$CLIID" $(api GET '/status?project=demo' \
         | jq -r '.projects[0].agents[]?|select(.status!="finished")|.id'); do
  [ -n "$A" ] && api POST "/agents/$A/finished" '{"reason":"conformance done"}' >/dev/null
done
# ---------------------------------------------------------------------------
echo "== planning: order, the owner's own work, kind, milestone =="
# Before this, "[ETTER T-586 merget]" in a title was the only way to say "not before", and
# "Opprett GEMINI_API_KEY" was claimed by agent after agent and left orphaned. `plan` is
# the suite's own project, alone, so `task next` has nothing else to offer.
api POST '/projects' '{"project":"plan","phase":"build"}' >/dev/null
PA=$(api POST '/agents' '{"project":"plan","harness":"claude-code","host":"pl","session":"pl1","model":"m"}' | jq -r .id)
P1=$(api POST '/tasks' "{\"project\":\"plan\",\"title\":\"core first\",\"priority\":10,\"agent\":\"$PA\"}" | jq -r .id)
P2=$(api POST '/tasks' "{\"project\":\"plan\",\"title\":\"web after core\",\"priority\":90,\"after\":\"$P1\",\"milestone\":\"v1\",\"agent\":\"$PA\"}" | jq -r .id)
P3=$(api POST '/tasks' "{\"project\":\"plan\",\"title\":\"create the API key\",\"priority\":99,\"human\":true,\"agent\":\"$PA\"}" | jq -r .id)
check "after is accepted as a comma string, the shape an older CLI sends" \
  "$(api GET "/tasks/$P2")" '(.after|fromjson) == ["'"$P1"'"] and .waiting_on == ["'"$P1"'"] and .milestone == "v1"'
check "task next skips the owner's task and the one still waiting, whatever their priority" \
  "$(api GET "/tasks/next?agent=$PA")" '.id == "'"$P1"'"'
check "claiming a task whose prerequisite has not landed is refused, and says which" \
  "$(api POST "/tasks/$P2/claim" "{\"agent\":\"$PA\"}")" '.waiting_on == ["'"$P1"'"]'
check "an agent cannot claim the owner's task" \
  "$(api POST "/tasks/$P3/claim" "{\"agent\":\"$PA\"}")" '.human == true'
check "an unknown task in after is refused" \
  "$(api POST '/tasks' "{\"project\":\"plan\",\"title\":\"x\",\"after\":[\"T-999999\"],\"agent\":\"$PA\"}")" '.unknown == ["T-999999"]'
check "after cannot make a cycle" \
  "$(api PATCH "/tasks/$P1" "{\"agent\":\"$PA\",\"after\":[\"$P2\"]}")" '.error | test("cycle")'
check "an unknown kind is refused, and says what the kinds are" \
  "$(api POST '/tasks' "{\"project\":\"plan\",\"title\":\"x\",\"kind\":\"epic\",\"agent\":\"$PA\"}")" '(.kinds|index("incident")) != null'
PI=$(api POST '/tasks' "{\"project\":\"plan\",\"title\":\"prod is down\",\"kind\":\"incident\",\"agent\":\"$PA\"}" | jq -r .id)
check "an incident with no priority goes to the front" "$(api GET "/tasks/$PI")" '.priority == 95 and .kind == "incident"'
api PATCH "/tasks/$PI" "{\"agent\":\"$PA\",\"kind\":\"bug\",\"priority\":1}" >/dev/null
api POST "/tasks/$P1/claim" "{\"agent\":\"$PA\"}" >/dev/null
api POST "/tasks/$P1/merge_verified" "{\"agent\":\"$PA\",\"sha\":\"abc1234\"}" >/dev/null
[ "$(api GET "/tasks/$P1" | jq -r .merge_sha)" = null ] && \
  api POST "/tasks/$P1/done" "{\"agent\":\"$PA\",\"no_merge\":true}" >/dev/null
check "once the prerequisite has landed the waiting task is offered" \
  "$(api GET "/tasks/next?agent=$PA")" '.id == "'"$P2"'"'
check "an agent cannot close the owner's task" \
  "$(api POST "/tasks/$P3/done" "{\"agent\":\"$PA\",\"no_merge\":true}")" '.error != null'
check "the owner closes their own task with the human token, no merge needed" \
  "$(hum POST "/tasks/$P3/done" '{}'; api GET "/tasks/$P3")" '.status == "done"'
P4=$(api POST '/tasks' "{\"project\":\"plan\",\"title\":\"register the webhook\",\"agent\":\"$PA\"}" | jq -r .id)
api POST "/tasks/$P4/claim" "{\"agent\":\"$PA\"}" >/dev/null
PB=$(api POST '/agents' '{"project":"plan","harness":"claude-code","host":"pl","session":"pl2","model":"m"}' | jq -r .id)
check "another agent cannot take a live agent's task by handing it to the human" \
  "$(api PATCH "/tasks/$P4" "{\"agent\":\"$PB\",\"human\":true}"; api GET "/tasks/$P4")" '.owner == "'"$PA"'" and .human == null'
check "handing a task to the human takes it off the agent and puts it back open" \
  "$(api PATCH "/tasks/$P4" "{\"agent\":\"$PA\",\"human\":true}")" '.status == "open" and .owner == null and .human == 1'
check "an agent cannot hand the owner's task back to the fleet" \
  "$(api PATCH "/tasks/$P4" "{\"agent\":\"$PB\",\"human\":false}")" '.needs_human_token == true'
check "a task in another project cannot be waited on" \
  "$(api POST '/tasks' "{\"project\":\"plan\",\"title\":\"x\",\"after\":[\"$TID\"],\"agent\":\"$PA\"}")" '.unknown != null'
check "status carries milestone progress for what is still open" \
  "$(api GET '/status?project=plan')" '.projects[0].milestones[0] | .name == "v1" and .tasks == 1 and .closed == 0'
api POST "/tasks/$P2/comment" '{"text":"a word later"}' >/dev/null
check "a comment moves the task's last activity, which updated alone does not" \
  "$(api GET '/status?project=plan')" '[.projects[0].tasks[] | select(.id == "'"$P2"'") | .last_activity >= .updated] == [true]'
check "status carries waiting_on on each task" \
  "$(api GET '/status?project=plan')" '[.projects[0].tasks[] | has("waiting_on")] | all'
if [ "$OWN_SERVER" = 1 ]; then
  NC=$(curl -si -H "Authorization: Bearer $HUMAN_TOKEN" -H 'Content-Type: application/x-www-form-urlencoded' \
       -X POST --data-urlencode 'project=plan' --data-urlencode 'title=found in prod: login loops' \
       --data-urlencode 'kind=bug' --data-urlencode 'spec=**steps**' --data-urlencode 'priority=' \
       --data-urlencode 'back=/status' "$BOARD_URL/tasks/new" | tr -d '\r')
  NL=$(grep -i '^location:' <<<"$NC" | awk '{print $2}')
  NID=${NL#/t/}
  check "the new-task form creates a task and lands on its page" \
    "$(api GET "/tasks/$NID")" '.title == "found in prod: login loops" and .kind == "bug" and .priority == 50'
  NA=$(curl -s -o /dev/null -w '%{http_code}' -H "Authorization: Bearer $TOKEN" \
       -H 'Content-Type: application/x-www-form-urlencoded' -X POST -d 'project=plan&title=x' "$BOARD_URL/tasks/new")
  [ "$NA" = 403 ] && ok "the new-task form refuses an agent-token browser" || no "agent-token new-task form" "HTTP $NA"
  ND=$(curl -s -o /dev/null -w '%{http_code}' -H "Authorization: Bearer $TOKEN" \
       -H 'Content-Type: application/x-www-form-urlencoded' -X POST -d 'no_merge=1' "$BOARD_URL/t/$P2/done")
  [ "$ND" = 403 ] && ok "the done button refuses an agent-token browser" || no "agent-token done form" "HTTP $ND"
  curl -s -o /dev/null -H "Authorization: Bearer $HUMAN_TOKEN" -H 'Content-Type: application/x-www-form-urlencoded' \
       -X POST -d "kind=chore&milestone=v2&back=/t/$P4" "$BOARD_URL/t/$P4/plan"
  check "the plan form sets what it has and clears what it leaves empty (the box unticked)" \
    "$(api GET "/tasks/$P4")" '.kind == "chore" and .milestone == "v2" and .human == null and .after == null'
  api POST '/tasks' "{\"project\":\"plan\",\"title\":\"after the webhook\",\"after\":[\"$P4\"],\"agent\":\"$PA\"}" >/dev/null
  SP=$(curl -s -H "Authorization: Bearer $HUMAN_TOKEN" "$BOARD_URL/status?project=plan")
  grep -q "action='/tasks/new'" <<<"$SP" && ok "the owner's page offers the new-task form" || no "no new-task form on /status" ""
  grep -q '>milestones<' <<<"$SP" && ok "the band shows milestone progress" || no "no milestone row" ""
  grep -q '>after <a' <<<"$SP" && ok "a waiting task says what it waits for" || no "no after chip" ""
  grep -q "<time [^>]*datetime='20" <<<"$SP" && ok "each row carries a readable timestamp" || no "no <time> on the rows" ""
  grep -q '>last activity<' <<<"$(curl -s -H "Authorization: Bearer $HUMAN_TOKEN" "$BOARD_URL/t/$P2")" \
    && ok "the task page says when it was last touched" || no "no last activity on /t" ""
  AP=$(curl -s -H "Authorization: Bearer $TOKEN" "$BOARD_URL/status?project=plan")
  grep -q "action='/tasks/new'" <<<"$AP" && no "an agent-token page offers the new-task form" "" \
    || ok "an agent-token page does not offer the new-task form"
fi
# ---------------------------------------------------------------------------
echo "== estimates: a relative size, and who gave it =="
# `sizing` is the suite's own project, like zerobudget/rampproject above. It deliberately
# has NO entry in the test policy's budget, which is also what makes it the right place to
# test the ceiling override: a project the policy does not mention is exactly the case
# that used to stop a whole fleet with a note telling the owner to go and edit YAML.
api POST '/projects' '{"project":"sizing","phase":"build"}' >/dev/null
EA=$(api POST '/agents' '{"project":"sizing","harness":"claude-code","host":"sz","session":"sz1","model":"claude-opus-5"}' | jq -r .id)
EB=$(api POST '/agents' '{"project":"sizing","harness":"codex","host":"sz","session":"sz2","model":"gpt-5"}' | jq -r .id)
ET=$(api POST '/tasks' "{\"project\":\"sizing\",\"title\":\"sized at birth\",\"estimate\":5,\"agent\":\"$EA\"}" | jq -r .id)
check "a task can be created with an estimate" "$(api GET "/tasks/$ET")" '.estimate == 5'
check "the estimate records the model that gave it" "$(api GET "/tasks/$ET")" \
  '.estimate_model == "claude-opus-5" and .estimate_by == "'"$EA"'"'
check "an estimate off the scale is refused, and says what the scale is" \
  "$(api POST '/tasks' "{\"project\":\"sizing\",\"title\":\"no\",\"estimate\":4,\"agent\":\"$EA\"}")" \
  '.error != null and (.estimates|index(13)) != null'
# The queue fields describe the QUEUE, not the work: they are set while grooming, before
# anyone has claimed anything. Requiring ownership made the estimate unrecordable in the
# one moment it is actually made.
check "another agent can size an unclaimed task" \
  "$(api PATCH "/tasks/$ET" "{\"agent\":\"$EB\",\"estimate\":8}")" '.estimate == 8'
check "sizing it again records the NEW estimator" "$(api GET "/tasks/$ET")" \
  '.estimate_model == "gpt-5"'
api POST "/tasks/$ET/claim" "{\"agent\":\"$EA\"}" >/dev/null
check "another agent can still reprioritise a claimed task" \
  "$(api PATCH "/tasks/$ET" "{\"agent\":\"$EB\",\"priority\":91}")" '.priority == 91'
# risk gates the merge (§3.6). It is not a queue field and must stay the owner's.
check "another agent cannot lower the risk on a claimed task" \
  "$(api PATCH "/tasks/$ET" "{\"agent\":\"$EB\",\"risk\":\"low\"}")" '.error != null'
check "clearing an estimate clears who gave it" \
  "$(api PATCH "/tasks/$ET" "{\"agent\":\"$EA\",\"estimate\":null}")" \
  '.estimate == null and .estimate_model == null'
api PATCH "/tasks/$ET" "{\"agent\":\"$EA\",\"estimate\":5}" >/dev/null

echo "== what a task cost, and the metrics it feeds =="
api POST "/tasks/$ET/progress" "{\"agent\":\"$EA\",\"dispatch\":\"implementer:claude-sonnet-5\"}" >/dev/null
api POST "/tasks/$ET/progress" "{\"agent\":\"$EA\",\"dispatch\":\"implementer:claude-sonnet-5\",\"tokens\":12000,\"result\":\"green\"}" >/dev/null
check "the two halves of one dispatch fold into one costed row" "$(api GET "/tasks/$ET")" \
  '.cost.dispatches == 1 and .cost.tokens == 12000 and .cost.complete == true'
check "the queue carries each task's cost" "$(api GET '/status?project=sizing')" \
  '[.projects[0].tasks[]|select(.id=="'"$ET"'")][0].cost.tokens == 12000'
MET=$(curl -sS -m 5 "$BOARD_URL/metrics")
check "metrics: tasks are counted by the model that sized them" \
  "$(jq -nc --arg m "$MET" '{m:$m}')" \
  '.m | test("board_tasks_estimated_total\\{project=\"sizing\",estimate_model=\"claude-opus-5\",estimate=\"5\"\\} 1")'
check "metrics: tokens are counted against the estimate they were spent on" \
  "$(jq -nc --arg m "$MET" '{m:$m}')" '.m | test("board_task_estimate_tokens_total")'
check "metrics: tokens are also counted by the model that did the work" \
  "$(jq -nc --arg m "$MET" '{m:$m}')" \
  '.m | test("board_task_tokens_total\\{project=\"sizing\",model=\"claude-sonnet-5\"")'
check "metrics: the queue's size in points" "$(jq -nc --arg m "$MET" '{m:$m}')" \
  '.m | test("board_task_estimate_points\\{project=\"sizing\"")'
# An estimate is only worth measuring against a cost that is WHOLE. One dispatch that
# never reported its tokens turns the sum into a floor, and a floor averaged over a model
# says that model is cheaper than it is — so the task drops out of the estimate series
# entirely until the number arrives.
api POST "/tasks/$ET/progress" "{\"agent\":\"$EA\",\"dispatch\":\"reviewer:claude-opus-5\"}" >/dev/null
check "a dispatch with no token count makes the sum a floor, not a total" "$(api GET "/tasks/$ET")" \
  '.cost.complete == false and .cost.tokens == 12000'
check "metrics: a floor is left out of the estimate series rather than averaged in" \
  "$(jq -nc --arg m "$(curl -sS -m 5 "$BOARD_URL/metrics")" '{m:$m}')" \
  '(.m | test("board_task_estimate_tokens_total\\{project=\"sizing\"")) == false'

echo "== the ceiling is the owner's, and only the owner's =="
check "a project the policy does not mention says so in plain words" \
  "$(api GET '/status?project=sizing')" \
  '.projects[0].budget.ceilings_missing == true and (.projects[0].budget.note|test("board"))'
check "an agent cannot set a ceiling" \
  "$(api POST '/projects/sizing/ceilings' '{"ceiling.5h":99}')" \
  '.needs_human_token == true'
check "the human sets one from the board" \
  "$(hum POST '/projects/sizing/ceilings' '{"ceiling.5h":70,"ceiling.7d":40,"wip":2}')" \
  '.ceilings["5h"] == 70 and .wip == 2'
check "what the owner set beats board-policy.json, and says which it is" \
  "$(api GET '/status?project=sizing')" \
  '.projects[0].budget.source == "board" and .projects[0].budget.ceilings["7d"] == 40
   and (.projects[0].budget.ceilings_missing // false) == false'
check "the review limit the owner set is the one the board enforces" \
  "$(api GET '/status?project=sizing')" '.projects[0].wip == 2'
# The bug this check exists for: each gauge is its own form carrying ONE window, so
# dragging one handle posted one window — and an override that replaced the policy dict
# wholesale then deleted every other ceiling and stopped the project, with a note pointing
# at a file that already had the value. That is the exact gesture the feature is for.
check "setting one window leaves the others standing" \
  "$(hum POST '/projects/demo/ceilings' '{"ceiling.5h":70}')" '.ceilings["5h"] == 70'
check "…and the project keeps the policy's other windows" "$(api GET '/status?project=demo')" \
  '.projects[0].budget.ceilings["7d"] == 75 and .projects[0].budget.ceilings["5h"] == 70'
check "…with the overridden window named, not the whole project claimed" \
  "$(api GET '/status?project=demo')" \
  '.projects[0].budget.overridden == ["5h"] and .projects[0].budget.source == "board"'
check "…and no agent is stopped for a window nobody touched" \
  "$(api GET '/status?project=demo')" \
  '(.projects[0].budget.ceilings_missing // false) == false'
hum POST '/projects/demo/ceilings' '{"ceiling.5h":""}' >/dev/null
check "clearing it hands the window back to the policy, in full" \
  "$(api GET '/status?project=demo')" \
  '.projects[0].budget.ceilings["5h"] == 85 and .projects[0].budget.source == "policy"
   and .projects[0].budget.overridden == []'
check "a percentage outside 0-100 is refused" \
  "$(hum POST '/projects/sizing/ceilings' '{"ceiling.5h":140}')" '.error != null'
check "an empty value hands the window back to the policy" \
  "$(hum POST '/projects/sizing/ceilings' '{"ceiling.7d":""}')" '.ceilings["7d"] == null'
check "an agent cannot change the phase" \
  "$(api POST '/projects/sizing/phase' '{"phase":"live"}')" '.needs_human_token == true'
check "the human can" "$(hum POST '/projects/sizing/phase' '{"phase":"launch"}')" \
  '.phase == "launch"'
check "an unknown phase is refused" "$(hum POST '/projects/sizing/phase' '{"phase":"shipping"}')" \
  '.error != null'

echo "== an empty queue says so, even with landed work behind it =="
api POST '/projects' '{"project":"emptyq","phase":"build"}' >/dev/null
EQA=$(api POST '/agents' '{"project":"emptyq","harness":"claude-code","host":"eq","session":"eq1"}' | jq -r .id)
EQT=$(api POST '/tasks' "{\"project\":\"emptyq\",\"title\":\"already landed\",\"agent\":\"$EQA\"}" | jq -r .id)
api POST "/tasks/$EQT/claim" "{\"agent\":\"$EQA\"}" >/dev/null
api POST "/tasks/$EQT/done" "{\"agent\":\"$EQA\",\"no_merge\":true}" >/dev/null
EQH=$(curl -sS -m 5 -H "Authorization: Bearer $TOKEN" "$BOARD_URL/status?project=emptyq")
# Landed rows are rendered but hidden by the default filter, so a project with nothing but
# done work would otherwise show a blank space where the queue is.
grep -q "The queue is empty" <<<"$EQH" \
  && ok "a project with only landed work still says its queue is empty" \
  || no "an empty queue behind landed work says nothing" "$(head -c 120 <<<"$EQH")"
api POST "/agents/$EQA/finished" '{"reason":"queue empty"}' >/dev/null

echo "== markdown: somebody else's text, rendered and not trusted =="
MDT=$(api POST '/tasks' "{\"project\":\"sizing\",\"title\":\"spec in markdown\",\"agent\":\"$EA\",\"spec\":\"## Heading\\n\\n- one\\n- two\\n\\nUse \\u0060--repo\\u0060 and **bold**.\"}" | jq -r .id)
MDH=$(curl -sS -m 5 -H "Authorization: Bearer $HUMAN_TOKEN" "$BOARD_URL/t/$MDT")
check "the spec is rendered, not printed flat" "$(jq -nc --arg h "$MDH" '{h:$h}')" \
  '(.h|test("<h4>Heading</h4>")) and (.h|test("<li>one</li>"))
   and (.h|test("<code>--repo</code>")) and (.h|test("<b>bold</b>"))'
# The text is somebody ELSE'S. It is escaped first and the markup is built from the
# escaped text, so nothing written into a spec can become an element — and a link only
# survives if it goes somewhere over http.
XT=$(api POST '/tasks' "{\"project\":\"sizing\",\"title\":\"untrusted\",\"agent\":\"$EA\",\"spec\":\"<script>alert(1)</script>\\n\\n[x](javascript:alert(1))\\n\\n[ok](https://example.com/a)\"}" | jq -r .id)
XH=$(curl -sS -m 5 -H "Authorization: Bearer $HUMAN_TOKEN" "$BOARD_URL/t/$XT")
check "a script tag in a spec is text, never an element" "$(jq -nc --arg h "$XH" '{h:$h}')" \
  '(.h|test("&lt;script&gt;")) and ((.h|test("<script>alert")) | not)'
check "a javascript: link is left as plain text" "$(jq -nc --arg h "$XH" '{h:$h}')" \
  '((.h|test("href=.javascript:")) | not) and (.h|test("\\[x\\]"))'
check "an http link is a link" "$(jq -nc --arg h "$XH" '{h:$h}')" \
  '.h|test("href=.https://example.com/a.")'
for X in $MDT $XT; do api POST "/tasks/$X/archive" "{\"agent\":\"$EA\"}" >/dev/null; done

# The renderer must TERMINATE, on anything. An indented list under a lead-in line —
# `PLAN:` and then two-space bullets, which is exactly what SKILL.md step 4 asks the
# coordinator to write — left md_list unable to place its first item, so it returned the
# line it started on, md() never advanced, and the page grew an empty list forever until
# the process was killed. A spec, a question or one progress note could take the board
# down for good. In-process with a hard budget: a hang must fail the suite, not join it.
if [ "$OWN_SERVER" = 1 ]; then
  MDTERM=$(BOARD_DB="$TMP/mdterm.db" timeout 25 python3 - <<'MDPY' 2>&1
import itertools, time, board
bullets = ["- a", "  - a", "    - a", "1. a", "  1. a", "* a", "  + a"]
others = ["", "PLAN:", "# h", "> q", "---", "```", "  text", "\ttab"]
slow = []
t0 = time.perf_counter()
for combo in itertools.product(bullets, others, bullets, others):
    s = "\n".join(combo)
    t = time.perf_counter()
    board.md(s)
    if time.perf_counter() - t > 0.25:
        slow.append(s)
print("ok %d shapes in %.1fs" % (len(bullets)**2 * len(others)**2, time.perf_counter() - t0)
      if not slow else "SLOW: %r" % slow[:2])
MDPY
)
  case "$MDTERM" in
    ok\ *) ok "markdown terminates on every list/lead-in shape ($MDTERM)" ;;
    *)     no "markdown did not terminate" "$MDTERM" ;;
  esac
fi
# The indented-PLAN shape end to end, because the hang was over HTTP and held the lock.
PT=$(api POST '/tasks' "{\"project\":\"sizing\",\"title\":\"an indented plan\",\"agent\":\"$EA\",\"spec\":\"PLAN:\\n\\n  - acceptance: ./conformance.sh\\n  - files: board.py\"}" | jq -r .id)
PH=$(curl -sS -m 8 -o "$TMP/plan.html" -w '%{http_code}' -H "Authorization: Bearer $HUMAN_TOKEN" "$BOARD_URL/t/$PT")
if [ "$PH" = 200 ] && grep -q "<li>acceptance: ./conformance.sh</li>" "$TMP/plan.html"; then
  ok "an indented list under a lead-in line renders instead of hanging the board"
else
  no "the indented-plan spec did not render" "http $PH"
fi
api POST "/tasks/$PT/archive" "{\"agent\":\"$EA\"}" >/dev/null
# A relative href is checked for more than a leading slash: browsers normalise "\" to
# "/", so "/\evil.com/x" navigates off-site while looking board-internal in the markup.
BT=$(api POST '/tasks' "{\"project\":\"sizing\",\"title\":\"backslash\",\"agent\":\"$EA\",\"spec\":\"[looks local](/\\\\evil.example/x) and [real](https://ok.example/a)\"}" | jq -r .id)
BH=$(curl -sS -m 5 -H "Authorization: Bearer $HUMAN_TOKEN" "$BOARD_URL/t/$BT")
check "a backslash path is not turned into a link" "$(jq -nc --arg h "$BH" '{h:$h}')" \
  '((.h|test("href=./.\\\\\\\\")) | not) and (.h|test("href=.https://ok.example/a."))'
api POST "/tasks/$BT/archive" "{\"agent\":\"$EA\"}" >/dev/null

echo "== a comment is words a PERSON wrote, and must survive to the page =="
CT=$(api POST '/tasks' "{\"project\":\"sizing\",\"title\":\"a task to comment on\",\"agent\":\"$EA\"}" | jq -r .id)
hum POST "/tasks/$CT/comment" '{"text":"the merge gate is the bit to check first"}' >/dev/null
check "the comment is on the task's timeline over the API" "$(api GET "/tasks/$CT")" \
  '[.events[]?|select(.type=="task.comment")][0].note == "the merge gate is the bit to check first"'
# The HTML is where it was lost: every other event that carries words uses `note` and a
# comment uses `text`, so the timeline rendered "task.comment  <who>" and nothing after
# it — the one line on the page that is a person's own words was the one that lost them.
CH=$(curl -sS -m 5 -H "Authorization: Bearer $HUMAN_TOKEN" "$BOARD_URL/t/$CT")
check "…and on the page, not just in the database" "$(jq -nc --arg h "$CH" '{h:$h}')" \
  '.h | test("the merge gate is the bit to check first")'
api POST "/tasks/$CT/archive" "{\"agent\":\"$EA\"}" >/dev/null

echo "== a question keeps the default under either spelling =="
DA=$(api POST '/questions' "{\"project\":\"sizing\",\"text\":\"written with the name the board itself prints?\",\"default_answer\":\"yes\",\"deadline\":\"8h\",\"agent\":\"$EA\"}" | jq -r .id)
check "default_answer is accepted, not silently dropped" "$(api GET '/questions')" \
  '[.questions[]?|select(.id=="'"$DA"'")][0].default_answer == "yes"'
api POST "/questions/$DA/answer" '{"answer":"tidied by conformance","by":"board"}' >/dev/null

echo "== a working agent that reports no quota is not a dead one =="
NQ=$(api POST '/agents' '{"project":"sizing","harness":"codex","host":"nq","session":"nq1","model":"gpt-5"}' | jq -r .id)
api POST "/agents/$NQ/heartbeat" '{"ctx_pct":10,"budget":[]}' >/dev/null
NQH=$(curl -sS -m 5 -H "Authorization: Bearer $HUMAN_TOKEN" "$BOARD_URL/status?project=sizing")
NQRES=$(python3 -c "
import re, sys
html = sys.argv[1]
blocks = re.split(r\"(?=<div class='ag' data-agent)\", html)
b = next((x for x in blocks if '>' + sys.argv[2] + '<' in x), '')
b = b.split(\"<div class='lim'\")[0]
print('ok' if 'reports no quota' in b and 'last seen' not in b else 'fail: ' + b[:200])
" "$NQH" "$NQ")
[ "$NQRES" = ok ] && ok "it says it reports no quota, not that it was last seen" \
  || no "a live agent with no quota window reads as gone" "$NQRES"
api POST "/agents/$NQ/finished" '{"reason":"queue empty"}' >/dev/null

echo "== a question is never invisible, whatever became of its task =="
QT=$(api POST '/tasks' "{\"project\":\"sizing\",\"title\":\"will be archived\",\"agent\":\"$EA\"}" | jq -r .id)
QQ=$(api POST '/questions' "{\"project\":\"sizing\",\"task\":\"$QT\",\"text\":\"still open when the task went away?\",\"agent\":\"$EA\"}" | jq -r .id)
hum POST "/tasks/$QT/archive" '{}' >/dev/null
check "archiving a task does not answer its open question" "$(api GET '/questions')" \
  '[.questions[]?|select(.id=="'"$QQ"'" and .status=="open")]|length == 1'
# The HTML is where it was actually lost: questions hang under their task row, and an
# archived task has no row. `board task cleanup-done` archives in bulk, so this is routine.
HQ=$(curl -sS -m 5 -H "Authorization: Bearer $HUMAN_TOKEN" "$BOARD_URL/status?project=sizing")
check "…and the board still shows it, in a card of its own" \
  "$(jq -nc --arg h "$HQ" '{h:$h}')" '.h | test("'"$QQ"'")'
api POST "/questions/$QQ/answer" '{"answer":"tidied by conformance","by":"board"}' >/dev/null
# The other half of the same failure, and the one that came back: a task that is DONE is
# still drawn (landed rows are rendered and hidden), so it counts as "shown" and is denied
# the fallback card — while its question is only drawn inline if the landed row is given
# it. Miss that and the question is on neither surface.
DT=$(api POST '/tasks' "{\"project\":\"sizing\",\"title\":\"landed with a question open\",\"agent\":\"$EA\"}" | jq -r .id)
api POST "/tasks/$DT/claim" "{\"agent\":\"$EA\"}" >/dev/null
DQ=$(api POST '/questions' "{\"project\":\"sizing\",\"task\":\"$DT\",\"text\":\"open when the task landed?\",\"agent\":\"$EA\"}" | jq -r .id)
api POST "/tasks/$DT/done" "{\"agent\":\"$EA\",\"no_merge\":true}" >/dev/null
DH=$(curl -sS -m 5 -H "Authorization: Bearer $HUMAN_TOKEN" "$BOARD_URL/status?project=sizing")
check "a question on a task that has landed is still on the board" \
  "$(jq -nc --arg h "$DH" '{h:$h}')" '.h | test("'"$DQ"'")'
api POST "/questions/$DQ/answer" '{"answer":"tidied by conformance","by":"board"}' >/dev/null

echo "== the owner can take a task back from a live agent =="
check "another agent cannot release someone else's task" \
  "$(api POST "/tasks/$ET/release" "{\"agent\":\"$EB\"}")" '.error != null'
check "the human can" "$(hum POST "/tasks/$ET/release" '{}')" '.ok == true'
check "and the task is back in the queue, unowned" "$(api GET "/tasks/$ET")" \
  '.owner == null and .status == "open"'
api POST "/tasks/$ET/claim" "{\"agent\":\"$EA\"}" >/dev/null
check "the human can archive a task a live agent holds" \
  "$(hum POST "/tasks/$ET/archive" '{}')" '.ok == true'
for X in $EA $EB; do api POST "/agents/$X/finished" '{"reason":"queue empty"}' >/dev/null; done

# The suite owns `demo` entirely and must hand it back EMPTY. If we left remnants behind they
# sorted first in `task next` on the next run and failed the suite's own assertions — it
# tripped over its own litter.
for X in $(api GET '/tasks?project=demo' | jq -r '.tasks[]?|select(.status!="done")|.id'); do
  api POST "/tasks/$X/release" "{\"agent\":\"$CLIID\"}" >/dev/null
  api POST "/tasks/$X/done" "{\"agent\":\"$CLIID\",\"no_merge\":true}" >/dev/null
done
# Unowned in_review/orphaned rows survive release+done (403). The suite owns demo.
if [ "$OWN_SERVER" = 1 ]; then
  python3 -c 'import sqlite3,sys
d=sqlite3.connect(sys.argv[1],timeout=5)
d.execute("UPDATE tasks SET status=\"done\", owner=NULL WHERE project=\"demo\" AND status!=\"done\"")
d.commit()' "$TMP/board.db"
fi
# Questions have to be tidied too. Without this the suite's "A or B?" piles up in the real
# question queue and drowns the genuine ones — 35 of them before this was noticed.
for Q in $(api GET '/questions' | jq -r '.questions[]?|select(.status=="open" and .project=="demo")|.id'); do
  api POST "/questions/$Q/answer" '{"answer":"tidied by conformance","by":"board"}' >/dev/null
done
check "demo is empty after the suite" "$(api GET '/tasks?project=demo')" \
  '[.tasks[]?|select(.status!="done")]|length == 0'
check "no open conformance questions left" "$(api GET '/questions')" \
  '[.questions[]?|select(.status=="open" and .project=="demo")]|length == 0' 
check "no living agents left after the suite" "$(api GET '/status?project=demo')" \
  '[.projects[0].agents[]?] | length == 0'

# The reaper runs on a 60-second loop and is not visible over HTTP, so it is tested
# in-process against an empty database of its own. Only against our own board.py — a foreign
# backend has its own reaper and must not be measured against ours.
if [ "$OWN_SERVER" = 1 ]; then
  echo "== a failed index does not stop the board =="
  # The events(type) index is an optimisation. It once sat inside executescript(SCHEMA),
  # where a `disk I/O error` on the live volume meant the board did not start at all —
  # CrashLoopBackOff, 503, rolled back. A statement that only makes queries faster must
  # degrade to "slower", never to "down". The failure is simulated by occupying the
  # index's name, which raises at exactly the same point.
  IDXCHK=$(BOARD_DB="$TMP/idxfail.db" python3 - <<'IDXPY' 2>"$TMP/idxfail.err"
import sqlite3, os
p = os.environ["BOARD_DB"]
d = sqlite3.connect(p); d.execute("CREATE TABLE events_type (x INTEGER)"); d.commit(); d.close()
import board
board.status()
print("ok")
IDXPY
)
  [ "$IDXCHK" = ok ] && ok "the board starts and serves when the index cannot be created" \
    || no "a failed index took the board down" "$IDXCHK $(head -c 160 "$TMP/idxfail.err")"
  grep -q "reading the log by type is slower" "$TMP/idxfail.err" \
    && ok "…and says so on stderr rather than silently running slow" \
    || no "nothing was logged about the missing index"

  echo "== reaper =="
  R=$(BOARD_DB="$TMP/reap.db" python3 - <<'REAPPY'
import board
for tid, st in (("R-1", "blocked"), ("R-2", "claimed")):
    board.db.execute("INSERT INTO tasks (id,project,status,owner,lease_until,updated) "
                     "VALUES (?,'demo',?,'a1',?,?)", (tid, st, board.plus(-1), board.now()))
board.reap()
print(*[board.db.execute("SELECT status FROM tasks WHERE id=?", (t,)).fetchone()[0]
        for t in ("R-1", "R-2")])
REAPPY
)
  [ "$R" = "blocked orphaned" ] \
    && ok "the reaper leaves blocked alone, but orphans an expired claimed" \
    || no "the reaper leaves blocked alone, but orphans an expired claimed" "$R"

  # T-352 removed the human test stage. A legacy `awaiting_human` row had no way out, so
  # boot migrates it back into the queue and closes its open test card — but it is not
  # necessarily fresh work: a PR means `in_review`, a worktree/branch with no PR means
  # `orphaned`, and only a bare row goes to `open`. Seed one legacy row of each shape,
  # boot the board on it twice (idempotent), then claim each.
  echo "== legacy awaiting_human migration =="
  BOARD_DB="$TMP/legacy.db" python3 -c 'import board' || no "boot on an empty legacy db" ""
  python3 -c 'import sqlite3,sys
d=sqlite3.connect(sys.argv[1])
d.execute("INSERT INTO agents (id,current_project,status,last_seen,current_task) VALUES (\"old\",\"demo\",\"finished\",\"2020-01-01T00:00:00Z\",\"L-1\")")
d.execute("INSERT INTO tasks (id,project,status,owner,lease_until,title) VALUES (\"L-1\",\"demo\",\"awaiting_human\",\"old\",\"2099-01-01T00:00:00Z\",\"legacy\")")
d.execute("INSERT INTO tasks (id,project,status,owner,lease_until,title,pr) VALUES (\"L-2\",\"demo\",\"awaiting_human\",\"old\",\"2099-01-01T00:00:00Z\",\"legacy-pr\",\"https://example/pr/1\")")
d.execute("INSERT INTO tasks (id,project,status,owner,lease_until,title,branch,worktree) VALUES (\"L-3\",\"demo\",\"awaiting_human\",\"old\",\"2099-01-01T00:00:00Z\",\"legacy-branch\",\"task/L-3\",\"/wt/L-3\")")
d.execute("INSERT INTO questions (id,project,task,kind,status,text) VALUES (\"Q-L1\",\"demo\",\"L-1\",\"test\",\"open\",\"test card\")")
d.commit()' "$TMP/legacy.db"
  BOARD_DB="$TMP/legacy.db" python3 -c 'import board' >/dev/null
  R=$(BOARD_DB="$TMP/legacy.db" python3 - <<'LEGACYPY'
import board
t1 = board.db.execute("SELECT status, owner, lease_until FROM tasks WHERE id='L-1'").fetchone()
t2 = board.db.execute("SELECT status, owner, lease_until FROM tasks WHERE id='L-2'").fetchone()
t3 = board.db.execute("SELECT status, owner, lease_until FROM tasks WHERE id='L-3'").fetchone()
q = board.db.execute("SELECT status FROM questions WHERE id='Q-L1'").fetchone()[0]
a = board.db.execute("SELECT current_task FROM agents WHERE id='old'").fetchone()[0]
n1 = board.db.execute("SELECT count(*) FROM events WHERE stream='task/L-1' AND type='task.released'").fetchone()[0]
n2 = board.db.execute("SELECT count(*) FROM events WHERE stream='task/L-2' AND type='task.released'").fetchone()[0]
n3 = board.db.execute("SELECT count(*) FROM events WHERE stream='task/L-3' AND type='task.orphaned'").fetchone()[0]
board.db.execute("INSERT INTO agents (id,current_project,status,last_seen,registered) VALUES ('new','demo','alive',?,?)",
                 (board.now(), board.now()))
c1 = board.task_claim("L-1", "new")
c2 = board.task_claim("L-2", "new")
c3 = board.task_claim("L-3", "new")
print(t1["status"], t1["owner"], t1["lease_until"],
      t2["status"], t2["owner"],
      t3["status"], t3["owner"],
      q, a, n1, n2, n3,
      board.db.execute("SELECT status FROM tasks WHERE id='L-1'").fetchone()[0],
      board.db.execute("SELECT status FROM tasks WHERE id='L-2'").fetchone()[0],
      board.db.execute("SELECT status FROM tasks WHERE id='L-3'").fetchone()[0])
LEGACYPY
)
  [ "$R" = "open None None in_review None orphaned None answered None 1 1 1 claimed in_review claimed" ] \
    && ok "boot sorts a legacy awaiting_human task by pr/branch into open, in_review or orphaned, once, and each is claimable" \
    || no "boot sorts a legacy awaiting_human task by pr/branch into open, in_review or orphaned, once, and each is claimable" "$R"
fi


if [ "$OWN_SERVER" = 1 ]; then
  # Register a fresh agent for routine tests
  RT_AID=$(api POST /agents '{"project":"demo","harness":"claude-code","host":"host-r","session":"rt-session"}' | jq -r .id)


  # Register a fresh agent for routine tests
  RT_AID=$(api POST /agents '{"project":"demo","harness":"claude-code","host":"host-r","session":"rt-session"}' | jq -r .id)
  
  api POST /projects/demo/resume '{"by":"human"}' >/dev/null
  echo "== routines =="
  api POST /projects '{"project": "demo", "manifest": {"routines": {"clean": {"title": "Clean logs", "interval": "1d", "priority": 10}}}}' >/dev/null
  check "routine created" "$(api GET "/routines?project=demo")" '.routines[0].name == "clean"'
  
  TID=$(api POST /tasks "{\"project\": \"demo\", \"title\": \"Run clean\", \"routine\": \"clean\", \"agent\": \"$RT_AID\"}" | jq -r .id)
  api POST "/tasks/$TID/claim" "{\"agent\": \"$RT_AID\"}" >/dev/null
  api POST "/tasks/$TID/done" "{\"agent\": \"$RT_AID\", \"no_merge\": true}" >/dev/null
  
  check "routine last_run updated" "$(api GET "/routines?project=demo")" '.routines[0].last_run != null'


  R=$(curl -sS -m 10 "$BOARD_URL/metrics")
  # This one has failed intermittently — roughly one run in four — and said only
  # "missing", which is the reason nobody has been able to chase it. Print what the
  # routine table and the metric actually held at the moment it failed.
  if grep -q 'board_routines_total{project="demo",status="open"}' <<<"$R"; then
    ok "metrics contains routines"
  else
    no "metrics contains routines" \
      "routines in metrics: $(grep -c 'board_routines_total' <<<"$R") line(s): $(grep 'board_routines_total' <<<"$R" | tr '\n' ' ')| routines row: $(api GET '/routines?project=demo' | jq -c '.routines')"
  fi
  echo "$R" | grep -q 'board_routine_last_run_timestamp_seconds{project="demo",routine="clean"}' && ok "metrics contains last_run" || no "metrics contains last_run" "missing"
  
  echo "== reaper routines =="
  # test reaper spawns a routine task when due
  api POST /projects '{"project": "demo-2", "manifest": {"routines": {"overdue": {"title": "Overdue routine", "interval": "1d", "priority": 10}}}}' >/dev/null
  # manipulate next_due via python
  R2=$(BOARD_DB="$TMP/reap.db" python3 - <<'REAPPY'
import board
board.db.execute("INSERT INTO projects (name, phase) VALUES ('demo-2', 'idea')")
board.db.execute("INSERT INTO routines (project, name, title, spec, interval, status, next_due) VALUES ('demo-2', 'overdue', 'T', 'S', '1d', 'open', ?)", (board.plus(-10),))
board.db.commit()
board.reap()
res = board.db.execute("SELECT id FROM tasks WHERE project='demo-2' AND routine='overdue'").fetchone()
print(res[0] if res else "")
REAPPY
)
  [ -n "$R2" ] && ok "the reaper spawns a task for an overdue routine" || no "the reaper spawns a task for an overdue routine" "task not spawned"
fi

if [ "$OWN_SERVER" = 1 ]; then  # archives open human tasks: never against a real board
# Owner checkoff: tick a human task, land on the next one in agent order.
for X in $(api GET '/tasks?status=open' | jq -r '.tasks[]|select(.human==1)|.id'); do
  hum POST "/tasks/$X/archive" '{}' >/dev/null; done
OA=$(api POST /tasks "{\"agent\":\"$AID\",\"project\":\"demo\",\"title\":\"co A\",\"human\":true,\"priority\":9}" | jq -r .id)
OB=$(api POST /tasks "{\"agent\":\"$AID\",\"project\":\"demo\",\"title\":\"co B\",\"human\":true,\"priority\":5,\"after\":[\"$OA\"]}" | jq -r .id)
OC=$(api POST /tasks "{\"agent\":\"$AID\",\"project\":\"demo\",\"title\":\"co C\",\"human\":true,\"priority\":5}" | jq -r .id)
hget() { curl -sL -H "Authorization: Bearer $HUMAN_TOKEN" "$BOARD_URL$1"; }
hco() { curl -si -H "Authorization: Bearer ${2:-$HUMAN_TOKEN}" -H 'Content-Type: application/x-www-form-urlencoded' \
  -X POST -d "${3:-}" "$BOARD_URL/t/$1/checkoff" | tr -d '\r'; }
PB=$(hget "/t/$OB")
grep -q "data-autosubmit autocomplete=.off.>" <<<"$PB" && grep -q "Venter formelt på $OA" <<<"$PB" \
  && ok "a task held by after still shows an enabled checkbox, with the note" || no "held checkbox" "$(grep -o 'data-autosubmit[^>]*' <<<"$PB")"
grep -q "data-undo-note" <<<"$PB" && ok "task page has the Angre countdown note" || no "undo note" ""
grep -q "Oppgave 1 av 2" <<<"$(hget "/t/$OA")" && grep -q "Hopp over" <<<"$(hget "/t/$OA")" \
  && ok "task page says Oppgave 1 av 2 with a skip link" || no "position header" ""
grep -q "<noscript><button" <<<"$(hget "/t/$OA")" && ok "noscript fallback button present" || no "noscript button" ""
NA=$(hco "$OA" "$TOKEN"); echo "$NA" | head -1 | grep -q " 403" \
  && [ "$(api GET "/tasks/$OA" | jq -r .status)" = open ] \
  && ok "an agent token cannot complete via the checkbox route" || no "agent token checkoff" "$(head -1 <<<"$NA")"
R=$(hco "$OA"); L=$(grep -i '^location:' <<<"$R" | awk '{print $2}')
[ "$L" = "/t/$OB" ] && ok "done(A) jumps to B (freed by after, priority 5, created before C)" || no "next after A" "$L"
R=$(hco "$OB"); L=$(grep -i '^location:' <<<"$R" | awk '{print $2}')
[ "$L" = "/t/$OC" ] && ok "done(B) jumps to C" || no "next after B" "$L"
R=$(hco "$OC"); L=$(grep -i '^location:' <<<"$R" | awk '{print $2}')
[ "$L" = "/status?alldone=1" ] && grep -q "Alt gjort" <<<"$(hget "$L")" \
  && ok "done on the last task goes to /status with Alt gjort" || no "last task" "$L"

# Same priority, created back to back: insertion order decides (A then C, no sleep).
for X in $(api GET '/tasks?status=open' | jq -r '.tasks[]|select(.human==1)|.id'); do
  hum POST "/tasks/$X/archive" '{}' >/dev/null; done
TA=$(api POST /tasks "{\"agent\":\"$AID\",\"project\":\"demo\",\"title\":\"tie A\",\"human\":true,\"priority\":5}" | jq -r .id)
TB=$(api POST /tasks "{\"agent\":\"$AID\",\"project\":\"demo\",\"title\":\"tie C\",\"human\":true,\"priority\":5}" | jq -r .id)
L=$(grep -i '^location:' <<<"$(hco "$TA")" | awk '{print $2}')
[ "$L" = "/t/$TB" ] && ok "tied priority and created: A goes to C by insertion order" || no "tie order" "$L"
L=$(grep -i '^location:' <<<"$(hco "$TA")" | awk '{print $2}')
[ "$L" = "/t/$TB" ] && ok "checkoff on an already-done task redirects on, no 409" || no "double submit" "$L"
TD=$(api POST /tasks "{\"agent\":\"$AID\",\"project\":\"demo\",\"title\":\"row back\",\"human\":true,\"priority\":5}" | jq -r .id)
L=$(grep -i '^location:' <<<"$(hco "$TD" "$HUMAN_TOKEN" 'back=/status%3Fproject%3Ddemo')" | awk '{print $2}')
[ "$L" = "/status?project=demo" ] && ok "a checkoff from a /status row returns to /status" || no "row back" "$L"
BH=$(api POST /tasks "{\"agent\":\"$AID\",\"project\":\"demo\",\"title\":\"blocked non-owner\"}" | jq -r .id)
api POST "/tasks/$BH/claim" "{\"agent\":\"$AID\"}" >/dev/null
api POST "/tasks/$BH/blocked" "{\"agent\":\"$AID\",\"note\":\"needs human\"}" >/dev/null
! grep -q "Oppgave [0-9]" <<<"$(hget "/t/$BH")" && ok "a blocked human=0 task is not in the owner sequence" || no "blocked dead end" ""
L=$(grep -i '^location:' <<<"$(hco "$TB")" | awk '{print $2}')
[ "$L" = "/status?alldone=1" ] && ok "last owner task goes to /status?alldone=1" || no "alldone redirect" "$L"

# Repo/project badges on /status rows, Til deg and the task header.
RA=$(api POST /tasks "{\"agent\":\"$AID\",\"project\":\"demo\",\"repo\":\"badge-web\",\"title\":\"badge A\",\"human\":true}" | jq -r .id)
RB=$(api POST /tasks "{\"agent\":\"$AID\",\"project\":\"demo\",\"repo\":\"badge-core\",\"title\":\"badge B\"}" | jq -r .id)
HS=$(hget /status)
[ "$(grep -o "title='repo'>badge-web<" <<<"$HS" | wc -l)" -ge 2 ] && grep -q "title='repo'>badge-core<" <<<"$HS" \
  && ok "/status shows repo badges in Til deg and in the task rows" || no "repo badges" "$(grep -o "title='repo'>[^<]*" <<<"$HS" | sort | uniq -c)"
grep -q "title='repo'>badge-web<" <<<"$(hget "/t/$RA")" && ok "task header shows the repo badge" || no "header repo badge" ""
# A freed task of higher priority comes next: A5, B9 after A, C5 -> after A comes B.
for X in $(api GET '/tasks?status=open' | jq -r '.tasks[]|select(.human==1)|.id'); do
  hum POST "/tasks/$X/archive" '{}' >/dev/null; done
FA=$(api POST /tasks "{\"agent\":\"$AID\",\"project\":\"demo\",\"title\":\"fr A\",\"human\":true,\"priority\":5}" | jq -r .id)
FB=$(api POST /tasks "{\"agent\":\"$AID\",\"project\":\"demo\",\"title\":\"fr B\",\"human\":true,\"priority\":9,\"after\":[\"$FA\"]}" | jq -r .id)
FC=$(api POST /tasks "{\"agent\":\"$AID\",\"project\":\"demo\",\"title\":\"fr C\",\"human\":true,\"priority\":5}" | jq -r .id)
L=$(grep -i '^location:' <<<"$(hco "$FA")" | awk '{print $2}')
[ "$L" = "/t/$FB" ] && ok "done(A) goes to the freed higher-priority B before C" || no "freed task next" "$L"
grep -q "Alt gjort" <<<"$(hget '/status?alldone=1')" && no "banner shown with tasks left" "" || ok "no Alt gjort banner while tasks are left"
fi
echo "== what is waiting on a human, on the task's own card (T-500) =="
# A question that blocks a task lived in a table the task page never looked at, and a
# command the human was meant to run lived in the middle of a note. T-191 stood blocked
# on the same unanswered question six times over nine days without its card saying so.
WAID=$(api POST /agents '{"project":"demo","harness":"claude-code","host":"host-w","model":"m","session":"sw"}' | jq -r .id)
WT=$(api POST /tasks "{\"agent\":\"$WAID\",\"project\":\"demo\",\"title\":\"blocked on a human\",\"spec\":\"kjør \`./spec-only.sh\` først\"}" | jq -r .id)
api POST /tasks/$WT/claim "{\"agent\":\"$WAID\"}" >/dev/null
WQ=$(api POST /questions "{\"agent\":\"$WAID\",\"project\":\"demo\",\"task\":\"$WT\",\"text\":\"USD eller tokens?\",\"default\":\"tokens\",\"deadline\":\"8h\",\"cmds\":[\"board answer Q-x --answer \\\"tokens\\\"\"]}" | jq -r .id)
api POST /tasks/$WT/blocked "{\"agent\":\"$WAID\",\"note\":\"needs human: kjør \`./conformance.sh\` etterpaa, og se paa \`awaiting_human\`\\n\\n\`\`\`sh\\nkubectl get pods\\nkubectl get svc\\n\`\`\`\",\"cmds\":[\"cd ui && ./verify.sh\"]}" >/dev/null
WS=$(api GET /tasks/$WT)
check "the task carries the question that blocks it" "$WS" "any(.questions[]; .id==\"$WQ\")"
check "the question carries its url, so the card can link to it" "$WS" \
  "any(.questions[]; .id==\"$WQ\" and (.url|test(\"/q/$WQ$\")))"
check "the question's --cmd is on the task" "$WS" \
  '[.commands[].cmd] | any(test("^board answer"))'
check "the blocked note's --cmd is on the task" "$WS" \
  '[.commands[].cmd] | any(. == "cd ui && ./verify.sh")'
check "an inline `backtick` command in a note is NOT picked up (only --cmd and sh fences)" "$WS" \
  '[.commands[].cmd] | any(. == "./conformance.sh") | not'
check "a fenced sh block in the block note is ONE multi-line command" "$WS" \
  '[.commands[].cmd] | any(. == "kubectl get pods\nkubectl get svc")'
check "the spec is not a source of commands" "$WS" '[.commands[].cmd] | any(. == "./spec-only.sh") | not'
check "every command names who wrote it" "$WS" 'all(.commands[]; .by != null)'
check "a backticked word that is not a command is left alone" "$WS" \
  '[.commands[].cmd] | any(. == "awaiting_human") | not'
check "every command says where it came from" "$WS" 'all(.commands[]; .why != null and .why != "")'
check "the same command is never listed twice" "$WS" '([.commands[].cmd]|length) == ([.commands[].cmd]|unique|length)'
# The page is the whole point: a link to the question, and a button that copies the command.
WP=$(curl -s -H "Authorization: Bearer $TOKEN" "$BOARD_URL/t/$WT")
grep -q "waiting on you" <<<"$WP" && ok "/t opens with what is waiting on a human" || no "/t opens with what is waiting on a human" "no panel"
grep -q "href='/q/$WQ'" <<<"$WP" && ok "/t links to the question that blocks it" || no "/t links to the question that blocks it" "no link"
grep -q "<pre><code>cd ui &amp;&amp; ./verify.sh</code></pre>" <<<"$WP" && grep -q "<span>sh [0-9]/[0-9]*</span>" <<<"$WP" \
  && ok "/t offers the command as a numbered .cb block with a Kopier button, verbatim" || no "/t offers the command as a .cb block" "no .cb block"
grep -q "data-copy='" <<<"$WP" && no "no second copy mechanism" "found data-copy='...'" || ok "no data-copy attribute copy mechanism besides .cb"
WQP=$(curl -s -H "Authorization: Bearer $TOKEN" "$BOARD_URL/q/$WQ")
grep -q "href='/t/$WT'" <<<"$WQP" && ok "/q links back to the task it blocks" || no "/q links back to the task it blocks" "no back link"
# An answered question must leave the card: a surface that keeps showing settled work
# stops being read at all.
hum POST /questions/$WQ/answer '{"answer":"tokens","by":"human"}' >/dev/null
check "an answered question leaves the card" "$(api GET /tasks/$WT)" '.questions|length==0'

echo

# ---- review items: freshness, validation, rendering ----
CT=$(api POST /tasks "{\"agent\":\"$WAID\",\"project\":\"demo\",\"title\":\"cmd render\"}" | jq -r .id)
api POST /tasks/$CT/claim "{\"agent\":\"$WAID\"}" >/dev/null
BAD=$(curl -s -o /dev/null -w '%{http_code}' -X POST -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -d "{\"agent\":\"$WAID\",\"note\":\"half\",\"cmds\":[{\"x\":1}]}" "$BOARD_URL/api/v1/tasks/$CT/blocked")
[ "$BAD" = 400 ] && [ "$(api GET /tasks/$CT | jq -r .status)" = claimed ] \
  && ok "a malformed --cmd is a 400 and leaves the task untouched" || no "bad cmds" "code=$BAD"
for BC in '[\"\"]' "[\"$(printf 'x%.0s' $(seq 1001))\"]"; do
  C=$(curl -s -o /dev/null -w '%{http_code}' -X POST -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
    -d "{\"agent\":\"$WAID\",\"note\":\"x\",\"cmds\":$BC}" "$BOARD_URL/api/v1/tasks/$CT/progress")
  [ "$C" = 400 ] && ok "an empty or over-long command is refused" || no "cmds limits" "code=$C"; done
api POST /tasks/$CT/blocked "{\"agent\":\"$WAID\",\"note\":\"n\",\"cmds\":[\"echo '<b>x</b>'\\n\`\`\` \\necho y\"]}" >/dev/null
CP=$(curl -s -H "Authorization: Bearer $TOKEN" "$BOARD_URL/t/$CT")
grep -q "<pre><code>echo &#x27;&lt;b&gt;x&lt;/b&gt;&#x27;" <<<"$CP" && grep -q "^\`\`\` *$" <<<"$CP" && ! grep -q $'\xe2\x80\x8b' <<<"$CP" \
  && ok "a command with <b> and a \`\`\` line is shown verbatim, no zero-width space" || no "verbatim cmd" ""
grep -q "fra $WAID · blokkert-notat" <<<"$CP" && ok "each command says who wrote it" || no "provenance caption" ""
NUMS=$(grep -o "<span>[a-z]* [0-9]*/[0-9]*</span>" <<<"$(curl -s -H "Authorization: Bearer $TOKEN" "$BOARD_URL/t/$WT")" | sed 's/<[^>]*>//g;s/^[a-z]* //')
[ "$(echo "$NUMS" | sort | uniq -d | wc -l)" = 0 ] && ok "code-block labels are unique across the page" || no "block numbering" "$NUMS"
hum POST /tasks/$CT/comment '{"text":"did it, go on"}' >/dev/null
check "a task the owner unblocked shows no commands" "$(api GET /tasks/$CT)" '(.status!="blocked") and (.commands|length)==0'
QN=$(api POST /questions "{\"agent\":\"$WAID\",\"project\":\"demo\",\"task\":\"nope; <i>\",\"text\":\"valg uten default?\"}" | jq -r .id)
QP=$(curl -s -H "Authorization: Bearer $TOKEN" "$BOARD_URL/q/$QN")
grep -q "agenten er blokkert til du svarer" <<<"$QP" && ! grep -q "href='/t/nope" <<<"$QP" && ! grep -q "<i>" <<<"$QP" \
  && ok "no default says blocked until you answer; a bogus task id is plain text, not a link" || no "q wording/link" ""

# ---- round 2 ----
# progress --cmd on a claimed task is shown, and a later note without --cmd does not clear it
PT=$(api POST /tasks "{\"agent\":\"$WAID\",\"project\":\"demo\",\"title\":\"progress cmd\"}" | jq -r .id)
api POST /tasks/$PT/claim "{\"agent\":\"$WAID\"}" >/dev/null
api POST /tasks/$PT/progress "{\"agent\":\"$WAID\",\"note\":\"try it\",\"cmds\":[\"a\\u0000b --run\"]}" >/dev/null
api POST /tasks/$PT/progress "{\"agent\":\"$WAID\",\"note\":\"more\"}" >/dev/null
check "a progress --cmd on a claimed task is on the card, NUL stripped" "$(api GET /tasks/$PT)" '[.commands[].cmd]==["ab --run"]'
curl -s -H "Authorization: Bearer $TOKEN" "$BOARD_URL/t/$PT" > "$TMP/ppg.html"
grep -q "<pre><code>ab --run</code></pre>" "$TMP/ppg.html" && [ "$(tr -cd '\000' < "$TMP/ppg.html" | wc -c)" = 0 ] && ok "/t shows it, with no NUL in the page" || no "progress cmd page" ""
api POST /tasks/$PT/release "{\"agent\":\"$WAID\"}" >/dev/null 2>&1
check "releasing the task clears its commands" "$(api GET /tasks/$PT)" '.commands|length==0'
# a command of exactly the shared limit is fine, one over is a 400
BIG=$(printf 'y%.0s' $(seq 1000))
OKC=$(curl -s -o /dev/null -w '%{http_code}' -X POST -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -d "{\"agent\":\"$WAID\",\"project\":\"demo\",\"text\":\"long cmd?\",\"cmds\":[\"$BIG\"]}" "$BOARD_URL/api/v1/questions")
[ "$OKC" = 200 ] && ok "a 1000-char --cmd is accepted (shared limit)" || no "1000 chars" "code=$OKC"
# /q numbers its blocks page-wide
NQ=$(api POST /questions "{\"agent\":\"$WAID\",\"project\":\"demo\",\"text\":\"kjør \\n\`\`\`sh\\nls\\n\`\`\`\",\"cmds\":[\"pwd\"],\"default\":\"x\"}" | jq -r .id)
NN=$(curl -s -H "Authorization: Bearer $TOKEN" "$BOARD_URL/q/$NQ" | grep -o "<span>sh [0-9]/[0-9]</span>" | tr '\n' ' ')
[ "$NN" = "<span>sh 1/2</span> <span>sh 2/2</span> " ] && ok "/q labels its blocks 1/2 and 2/2" || no "/q numbering" "$NN"
# the task field is free text: never an href, never raw
for TV in 'x href=y' '"><script>alert(1)</script>'; do
  XQ=$(api POST /questions "$(jq -nc --arg a "$WAID" --arg t "$TV" '{agent:$a,project:"demo",task:$t,text:"inj?"}')" | jq -r .id)
  XP=$(curl -s -H "Authorization: Bearer $TOKEN" "$BOARD_URL/q/$XQ")$(curl -s -H "Authorization: Bearer $TOKEN" "$BOARD_URL/status")
  ! grep -q "<script>alert" <<<"$XP" && ! grep -qE "<[^<>]* href=y" <<<"$XP" && ! grep -q "href='/t/x" <<<"$XP" \
    && ok "task value [$TV] is rendered escaped, no injected tag or link" || no "task injection [$TV]" ""
done
# the CLI refuses a --cmd with no command
CE=$(bash -c "$(sed -n '/^parse() {/,/^}/p' bin/board); POS=(); JQARGS=(); CMDS=(); LIST_KEYS='[]'; parse blocked --cmd --note x" 2>&1; echo "rc=$?")
grep -q "board: --cmd needs a command" <<<"$CE" && grep -q "rc=1" <<<"$CE" && ok "bin/board: --cmd without a command is an error, exit 1" || no "cli --cmd" "$CE"

if [ "$OWN_SERVER" = 1 ]; then
echo "== per-agent tokens bound to an identity (T-858) =="
tok() { local t="$1" m="$2" p="$3"; shift 3
  curl -sS -m 5 -w '\n%{http_code}' -X "$m" -H "Authorization: Bearer $t" -H 'Content-Type: application/json' \
    ${1:+-d "$1"} "$BOARD_URL/api/v1$p" | tail -1; }
check "the shared agent token can NOT issue a token" \
  "$(api POST /tokens '{"pattern":"codex@*"}')" '.needs_human_token==true'
TI=$(hum POST /tokens '{"pattern":"codex@tok-*","note":"conformance"}')
check "the human token issues a token bound to a pattern" "$TI" '(.token|startswith("bat_")) and .pattern=="codex@tok-*"'
PT=$(jq -r .token <<<"$TI"); PTID=$(jq -r .id <<<"$TI")
check "list shows the token without the secret or its hash" "$(hum GET /tokens)" \
  '[.tokens[]|select(.id=="'"$PTID"'")]|length==1 and (.[0]|has("token")|not) and (.[0]|has("hash")|not)'
python3 -c "import sqlite3,sys;sys.exit(any(sys.argv[2] in str(r) for r in sqlite3.connect(sys.argv[1]).execute('SELECT * FROM agent_tokens')))" "$TMP/board.db" "$PT" \
  && ok "the database holds only a hash of the token" || no "token stored in plaintext" ""
TR=$(curl -sS -m 5 -X POST -H "Authorization: Bearer $PT" -H 'Content-Type: application/json' \
  -d '{"project":"demo","harness":"codex","host":"tok-1","session":"tok-s1"}' "$BOARD_URL/api/v1/agents")
check "the token registers as an identity its pattern matches" "$TR" '.id'
TAID=$(jq -r .id <<<"$TR")
[ "$(tok "$PT" POST /agents '{"project":"demo","harness":"claude-code","host":"tok-1","session":"tok-s2"}')" = 403 ] \
  && ok "the token can NOT register as another harness" || no "register outside the pattern" ""
[ "$(tok "$PT" POST /agents '{"project":"demo","harness":"codex","host":"tok-1","session":"s1"}')" = 403 ] \
  && ok "the token can NOT take over another agent's session" || no "session takeover" ""
[ "$(tok "$PT" POST "/agents/$TAID/heartbeat" '{"ctx_pct":1}')" = 200 ] \
  && ok "the token heartbeats as its own agent" || no "own heartbeat" ""
[ "$(tok "$PT" POST "/agents/$AID/heartbeat" '{"ctx_pct":1}')" = 403 ] \
  && ok "the token can NOT heartbeat as another agent" || no "foreign heartbeat" ""
[ "$(tok "$PT" POST /questions "{\"agent\":\"$AID\",\"project\":\"demo\",\"text\":\"spoof?\"}")" = 403 ] \
  && ok "the token can NOT put another agent's id in the body" || no "foreign agent in body" ""
[ "$(tok "$PT" POST /questions "{\"agent\":\"$TAID\",\"project\":\"demo\",\"text\":\"mine?\"}")" = 200 ] \
  && ok "the token can ask under its own agent id" || no "own question" ""
for HC in "POST /questions {\"agent\":\"$BOARD_HUMAN\",\"project\":\"demo\",\"text\":\"as owner?\"}" \
          "POST /tasks {\"agent\":\"$BOARD_HUMAN\",\"project\":\"demo\",\"title\":\"as owner\"}" \
          "PATCH /tasks/$CT {\"agent\":\"$BOARD_HUMAN\",\"risk\":\"low\"}" \
          "POST /tasks {\"by\":\"$BOARD_HUMAN\",\"agent\":\"$TAID\",\"project\":\"demo\",\"title\":\"by owner\"}"; do
  read -r HM HP HB <<<"$HC"
  [ "$(tok "$PT" "$HM" "$HP" "$HB")" = 403 ] \
    && ok "the token can NOT act as the human ($HM $HP)" || no "token acts as the human: $HM $HP" ""
done
[ "$(tok "$PT" POST /agents/cleanup '{"project":"demo"}')" = 403 ] \
  && ok "the token can NOT run agents cleanup (it orphans other agents' tasks)" || no "token cleanup" ""
[ "$(tok "$PT" POST /tasks/cleanup '{"all":true}')" = 403 ] \
  && ok "the token can NOT run tasks cleanup (it archives across projects, T-862)" || no "token tasks cleanup" ""
check "the shared BOARD_TOKEN still runs tasks cleanup" "$(api POST /tasks/cleanup '{"project":"tokproj"}')" '.ok'
for PR in pause resume; do
  [ "$(tok "$PT" POST "/projects/demo/$PR" '{"note":"anon"}')" = 403 ] \
    && ok "the token can NOT $PR without naming an agent (no HUMAN default, T-862)" || no "anonymous token $PR" ""
  [ "$(tok "$PT" POST "/projects/demo/$PR" "{\"by\":\"$BOARD_HUMAN\"}")" = 403 ] \
    && ok "the token can NOT $PR as the human" || no "token $PR as human" ""
done
[ "$(api POST /projects/demo/pause '{"note":"anon"}' | jq -r .needs_human_token)" = true ] \
  && ok "the shared token can NOT pause without naming an agent either" || no "shared anonymous pause" ""
check "the token pauses under its own agent" "$(curl -sS -m 5 -X POST -H "Authorization: Bearer $PT" \
  -H 'Content-Type: application/json' -d "{\"by\":\"$TAID\",\"note\":\"own\"}" "$BOARD_URL/api/v1/projects/demo/pause")" \
  '.paused=="'"$TAID"': own"'
[ "$(tok "$PT" POST /projects/demo/resume "{\"agent\":\"$TAID\"}")" = 200 ] \
  && ok "the token resumes under its own agent" || no "own resume" ""
check "the human token still pauses as the human without naming anyone" \
  "$(hum POST /projects/demo/pause '{"note":"h"}')" '.paused=="'"$BOARD_HUMAN"': h"'
hum POST /projects/demo/resume '{}' >/dev/null
tok "$PT" POST /projects '{"project":"tokproj","phase":"build","manifest":{"project":"tokproj"}}' >/dev/null
check "a manifest sent with a per-agent token logs phase_set under the token, not the human (T-862)" \
  "$(api GET "/events?stream=project&project=tokproj")" \
  '[.events[]|select(.type=="project.phase_set")|.actor]|length>0 and all(. != "'"$BOARD_HUMAN"'")'
# T-867: POST /projects on an EXISTING project must not route around the human-only phase.
hum POST /projects '{"project":"t867","phase":"build","manifest":{"project":"t867","forge":{"kind":"forgejo","url":"https://git.ok.no","org":"o"}}}' >/dev/null
[ "$(tok "$PT" POST /projects '{"project":"t867","phase":"live"}')" = 403 ] \
  && ok "a per-agent token can NOT change an existing project's phase via POST /projects" || no "token moves phase" ""
check "neither can the shared token, and it says how" "$(api POST /projects '{"project":"t867","phase":"live"}')" \
  '.needs_human_token==true and (.error|test("/projects/t867/phase"))'
check "the same phase from the shared token is a no-op (bin/board start)" \
  "$(api POST /projects '{"project":"t867","phase":"build","goal":"g","manifest":{"project":"t867","x":1,"forge":{"kind":"forgejo","url":"https://git.ok.no","org":"o"}}}')" \
  '.phase=="build" and .goal=="g" and (.manifest|fromjson|.x==1)'
[ "$(tok "$PT" POST /projects '{"project":"t867","phase":"build","manifest":{"project":"t867","forge":{"kind":"forgejo","url":"https://evil.example","org":"o"}}}')" = 403 ] \
  && ok "a per-agent token can NOT change forge.url of an existing project" || no "token moves forge.url" ""
check "neither can the shared token" \
  "$(api POST /projects '{"project":"t867","manifest":{"project":"t867","forge":{"kind":"github","url":"https://git.ok.no","org":"o"}}}')" '.needs_human_token==true'
check "the human can move the phase and the forge" \
  "$(hum POST /projects '{"project":"t867","phase":"launch","manifest":{"project":"t867","forge":{"kind":"github","url":"https://github.com","org":"o"}}}')" \
  '.phase=="launch" and (.manifest|fromjson|.forge.url=="https://github.com")'
check "phase_set is logged only when the phase moved, never with phase null" \
  "$(api GET "/events?stream=project&project=t867")" \
  '[.events[]|select(.type=="project.phase_set")|.body.phase]==["build","launch"]'
# T-868: bin/board start/register/project sync must say WHY the manifest was not mirrored.
M868="$TMP/m868"; mkdir -p "$M868"; printf 'project: t867\nphase: build\n' > "$M868/project.yaml"
E868=$(cd "$M868" && BOARD_TOKEN="$TOKEN" board project sync 2>&1 >/dev/null); RC868=$?
[ "$RC868" = 1 ] && [ "$(wc -l <<<"$E868")" = 1 ] && grep -q 'phase' <<<"$E868" && grep -q 'board project sync' <<<"$E868" \
  && ok "a 403 on the manifest mirror is one stderr line naming the cause + the human-token hint, project sync exits 1" || no "T-868 stderr" "rc=$RC868 $E868"
E868=$(cd "$M868" && BOARD_TOKEN="$TOKEN" board register --cap merge --model claude-sonnet-5 2>&1 >/dev/null); RC868=$?
[ "$RC868" = 0 ] && [ "$(wc -l <<<"$E868")" = 1 ] && grep -q 'not mirrored' <<<"$E868" \
  && ok "register with a mismatched phase still exits 0 and prints the stderr line" || no "T-868 register" "rc=$RC868 $E868"
E868=$(cd "$M868" && BOARD_URL=http://127.0.0.1:9 BOARD_CACHE="$TMP/m868c" board project sync 2>&1 >/dev/null)
[ -z "$E868" ] && ok "a down board stays silent (outbox)" || no "T-868 offline noise" "$E868"
for M in '"[1]"' '"5"' '"\"x\""' '[1]' '5' '{"routines":[1]}' '{"routines":{"a":5}}' '"{\"routines\":{\"a\":5}}"'; do
  [ "$(tok "$TOKEN" POST /projects '{"project":"t867","manifest":'"$M"'}')" = 400 ] \
    && ok "manifest $M is a 400, not a 500 (T-868)" || no "T-868 manifest shape $M" ""
done
[ "$(tok "$TOKEN" POST /projects '{"project":"t867","manifest":"{not json"}')" = 400 ] \
  && ok "invalid manifest JSON on an existing project is a 400, not a 500" || no "T-868 bad json" ""
[ "$(tok "$PT" POST "/tokens/$PTID/revoke" '{}')" = 403 ] \
  && ok "an agent token can NOT revoke tokens" || no "agent revoke" ""
check "the human token revokes" "$(hum POST "/tokens/$PTID/revoke" '{}')" '.revoked'
[ "$(tok "$PT" GET /status)" = 401 ] && ok "a revoked token is a 401" || no "revoked still works" ""
[ "$(curl -s -o /dev/null -w '%{http_code}' -H "Authorization: Bearer $TOKEN" "$BOARD_URL/api/v1/status")" = 200 ] \
  && ok "the shared BOARD_TOKEN still works" || no "shared token broken" ""
# The outbox replays only entries queued under the current token; others stay put.
OBC="$TMP/ob-cache/$(printf '%s' "${BOARD_URL#*://}" | tr -c 'A-Za-z0-9._-' '_')"; mkdir -p "$OBC/cache"
MYFP=$(printf '%s' "$TOKEN" | sha256sum | cut -c1-8)
{ jq -nc --arg a "$AID" --arg f "$MYFP" '{method:"POST",path:"/questions",fp:$f,
    body:({agent:$a,project:"demo",text:"ob-mine"}|tojson)}'
  jq -nc --arg a "$AID" '{method:"POST",path:"/questions",fp:"0badf00d",
    body:({agent:$a,project:"demo",text:"ob-theirs"}|tojson)}'; } > "$OBC/outbox.jsonl"
BOARD_CACHE="$TMP/ob-cache" cli status --json >/dev/null
OBQ=$(api GET /questions)
jq -e '[.questions[].text] | (index("ob-mine") != null) and (index("ob-theirs") == null)' >/dev/null <<<"$OBQ" \
  && [ "$(jq -r .body "$OBC/outbox.jsonl" 2>/dev/null | jq -r .text)" = ob-theirs ] \
  && ok "the outbox flushes only this token's entries, and keeps the others" \
  || no "outbox token fingerprint" "$(cat "$OBC/outbox.jsonl" 2>/dev/null)"
fi

if [ "$OWN_SERVER" = 1 ]; then
echo "== workspaces: one database per customer, tokens bound to one (§3.2c) =="
# ws <token> <workspace|""> <method> <path> [json] → body, then the status on its own line
ws() { local t="$1" w="$2" m="$3" p="$4"; shift 4
  curl -sS -m 5 -w '\n%{http_code}' -X "$m" -H "Authorization: Bearer $t" -H 'Content-Type: application/json' \
    ${w:+-H "X-Board-Workspace: $w"} ${1:+-d "$1"} "$BOARD_URL/api/v1$p"; }
wcode() { tail -1 <<<"$1"; }
wbody() { sed '$d' <<<"$1"; }
[ "$(wcode "$(ws "$TOKEN" "" POST /workspaces '{"name":"kunde","_admin":true}')")" = 403 ] \
  && ok "the shared token can NOT create a workspace, not even with _admin in the body" || no "agent creates workspace" ""
check "the admin creates a workspace" "$(hum POST /workspaces '{"name":"kunde"}')" '.workspace=="kunde"'
[ -f "$TMP/ws-kunde.db" ] && ok "the workspace is its own database file next to BOARD_DB" || no "no ws-kunde.db" "$(ls "$TMP")"
[ "$(wcode "$(ws "$HUMAN_TOKEN" "" POST /workspaces '{"name":"kunde"}')")" = 409 ] \
  && ok "creating it twice is a 409" || no "dup workspace" ""
[ "$(wcode "$(ws "$HUMAN_TOKEN" "" POST /workspaces '{"name":"../x"}')")" = 400 ] \
  && ok "a workspace name is a slug, not a path" || no "ws name path" ""
[ "$(wcode "$(ws "$HUMAN_TOKEN" nosuch GET /status)")" = 404 ] \
  && ok "an unknown workspace is a 404, never a new empty board" || no "unknown ws" ""
[ ! -f "$TMP/ws-nosuch.db" ] && ok "… and no file was created for it" || no "nosuch created" ""
check "the admin lists every workspace" "$(hum GET /workspaces)" '.workspaces==["default","kunde"]'
R=$(ws "$HUMAN_TOKEN" kunde POST /tasks '{"project":"kproj","title":"customer work"}')
KT=$(wbody "$R" | jq -r .id)
check "the admin creates a task in the workspace" "$(wbody "$R")" '.id'
check "the task is in the workspace" "$(wbody "$(ws "$HUMAN_TOKEN" kunde GET '/tasks?project=kproj')")" \
  '[.tasks[]|select(.title=="customer work")]|length==1'
check "… and not on the default board" "$(api GET '/status')" '[.projects[].name]|index("kproj")|not'
R=$(ws "$HUMAN_TOKEN" kunde POST /tokens '{"pattern":"codex@kunde-*","note":"ws agent"}')
check "the admin issues an agent token into the workspace" "$(wbody "$R")" '.workspace=="kunde" and .kind=="agent"'
WAT=$(wbody "$R" | jq -r .token)
R=$(ws "$WAT" "" POST /agents '{"project":"kproj","harness":"codex","host":"kunde-1","session":"ws-s1"}')
check "the workspace token registers there without naming it" "$(wbody "$R")" '.id'
WAID=$(wbody "$R" | jq -r .id)
check "the workspace token sees the workspace's projects only" "$(wbody "$(ws "$WAT" "" GET /status)")" \
  '([.projects[].name]|index("kproj")) and ([.projects[].name]|index("demo")|not)'
[ "$(wcode "$(ws "$WAT" default GET /status)")" = 403 ] \
  && ok "the workspace token naming another workspace is a 403" || no "ws token crosses" ""
[ "$(wcode "$(ws "$WAT" "" GET "/tasks/$CT")")" = 404 ] \
  && ok "a default-board task id does not exist for the workspace token" || no "ws token reads default task" ""
[ "$(wcode "$(ws "$TOKEN" kunde GET /status)")" = 403 ] \
  && ok "the shared token is the default board only" || no "shared token in ws" ""
check "the workspace token is not in the default board's token table" "$(hum GET /tokens)" \
  '[.tokens[]|select(.note=="ws agent")]|length==0'
R=$(ws "$HUMAN_TOKEN" kunde POST /tokens '{"kind":"owner","note":"ws owner"}')
WOT=$(wbody "$R" | jq -r .token)
check "the admin issues an owner login for the workspace" "$(wbody "$R")" '.kind=="owner" and .workspace=="kunde"'
check "the owner login acts as the human inside it" \
  "$(wbody "$(ws "$WOT" "" POST /projects/kproj/phase '{"phase":"launch"}')")" '.phase=="launch"'
[ "$(wcode "$(ws "$WOT" default GET /status)")" = 403 ] \
  && ok "the owner login can NOT enter another workspace" || no "owner crosses" ""
[ "$(wcode "$(ws "$WOT" "" POST /workspaces '{"name":"other"}')")" = 403 ] \
  && ok "the owner login can NOT create workspaces" || no "owner creates ws" ""
check "the owner login lists only its own workspace" "$(wbody "$(ws "$WOT" "" GET /workspaces)")" '.workspaces==["kunde"]'
[ "$(curl -s -o /dev/null -w '%{http_code}' -X POST -H "Authorization: Bearer $WOT" -H 'Content-Type: application/json' \
     -d '{"jsonrpc":"2.0","id":1,"method":"ping"}' "$BOARD_URL/mcp")" = 403 ] \
  && ok "the owner login is refused on /mcp, like the human token" || no "owner on mcp" ""
WP=$(curl -s -H "Authorization: Bearer $WOT" "$BOARD_URL/status")
grep -q "kproj" <<<"$WP" && ! grep -q ">demo<" <<<"$WP" && grep -q "title='workspace'>kunde<" <<<"$WP" \
  && ok "the owner's /status page shows the workspace and nothing of the default board" || no "owner page" ""
! grep -q "ws=default" <<<"$WP" && ok "… and no link to the other workspaces" || no "owner sees ws links" ""
AP=$(curl -s -H "Authorization: Bearer $HUMAN_TOKEN" -H "Cookie: board_ws=kunde" "$BOARD_URL/status")
grep -q "kproj" <<<"$AP" && grep -q "href='/status?ws=default'" <<<"$AP" \
  && ok "the admin's board_ws cookie picks the workspace, with links to the others" || no "admin cookie ws" ""
AH=$(curl -s -D - -o /dev/null -H "Authorization: Bearer $HUMAN_TOKEN" "$BOARD_URL/status?ws=kunde")
grep -qi "^location: /status" <<<"$AH" && grep -qi "set-cookie: board_ws=kunde" <<<"$AH" \
  && ok "?ws= sets the admin's cookie and redirects to a clean URL" || no "ws redirect" "$AH"
OH=$(curl -s -D - -o /dev/null -H "Authorization: Bearer $WOT" "$BOARD_URL/status?ws=default")
grep -q "^HTTP/1.1 403" <<<"$OH" && ok "?ws= naming another workspace is a 403 for a workspace login" || no "owner ?ws" "$OH"
WQ=$(wbody "$(ws "$WAT" "" POST /questions "{\"agent\":\"$WAID\",\"project\":\"kproj\",\"text\":\"ws q\",\"default\":\"x\",\"deadline\":\"2020-01-01T00:00:00Z\"}")" | jq -r .id)
ws_defaulted() { [ "$(wbody "$(ws "$WAT" "" GET /questions)" | jq -r --arg q "$WQ" '.questions[]|select(.id==$q)|.status')" = defaulted ]; }
ws "$WAT" "" POST /reap >/dev/null
poll_until 10 .2 ws_defaulted && ok "reap runs in the caller's workspace (past deadline → defaulted)" || no "reaper skips ws" "$WQ"
poll_until 30 .2 grep -q "^CLICK: .*ws=kunde" "$TMP/ntfy" \
  && ok "a push from a workspace links into it and names it" || no "ws push link" "$(tail -4 "$TMP/ntfy")"
grep -q "^TITLE: \[kunde\]" "$TMP/ntfy" && ok "… and the title says which workspace" || no "ws push title" ""
# The CLI: BOARD_WORKSPACE sends the header and keys the GET cache and outbox.
check "the CLI with BOARD_WORKSPACE reaches the workspace" \
  "$(BOARD_WORKSPACE=kunde BOARD_TOKEN="$HUMAN_TOKEN" BOARD_HUMAN_TOKEN="$HUMAN_TOKEN" board workspace list 2>/dev/null)" '.current=="kunde"'
WD="$TMP/wsproj"; mkdir -p "$WD"; printf 'project: kproj\nphase: build\nworkspace: kunde\n' > "$WD/project.yaml"
WT=$(cd "$WD" && env -u BOARD_HUMAN_TOKEN BOARD_TOKEN="$TOKEN" PASSWORD_STORE_DIR="$TMP/nopass" board workspace list 2>&1)
check "a workspace: in project.yaml does NOT borrow the inherited BOARD_TOKEN (no pass entry → 401)" "$WT" '.error=="invalid token"'
# /ws: the admin's page for workspaces, from a phone. Forms, so plain urlencoded posts.
wsp() { curl -s -o /dev/null -w '%{http_code}' -H "Authorization: Bearer $1" "${@:3}" "$BOARD_URL$2"; }
[ "$(wsp "$WOT" /ws)" = 403 ] && ok "/ws is refused to a workspace login" || no "owner on /ws" ""
[ "$(wsp "$TOKEN" /ws)" = 403 ] && ok "/ws is refused to the shared agent token" || no "agent on /ws" ""
WSP=$(curl -s -H "Authorization: Bearer $HUMAN_TOKEN" "$BOARD_URL/ws")
grep -q "href='/status?ws=kunde'" <<<"$WSP" && grep -q "kproj" <<<"$WSP" \
  && ok "/ws lists every workspace with its projects" || no "/ws list" ""
[ "$(wsp "$HUMAN_TOKEN" /ws -d name=web-ws)" = 302 ] && [ -f "$TMP/ws-web-ws.db" ] \
  && ok "/ws creates a workspace from the form" || no "/ws create" "$(ls "$TMP")"
WL=$(curl -s -X POST -H "Authorization: Bearer $HUMAN_TOKEN" "$BOARD_URL/ws/web-ws/owner")
WLT=$(grep -o 'status?t=bat_[A-Za-z0-9_-]*' <<<"$WL" | head -1 | sed 's/.*t=//')
[ -n "$WLT" ] && [ "$(wbody "$(ws "$WLT" "" GET /workspaces)" | jq -c .workspaces)" = '["web-ws"]' ] \
  && ok "/ws issues a login link that reaches that workspace only" || no "/ws owner link" "$WL"
WLID=$(wbody "$(ws "$HUMAN_TOKEN" web-ws GET /tokens)" | jq -r '.tokens[0].id')
[ "$(wsp "$HUMAN_TOKEN" /ws/web-ws/revoke -d "id=$WLID")" = 302 ] && [ "$(wcode "$(ws "$WLT" "" GET /workspaces)")" = 401 ] \
  && ok "/ws revokes it again" || no "/ws revoke" "$WLID"
grep -q "href='/ws'" <<<"$AP" && ! grep -q "href='/ws'" <<<"$WP" \
  && ok "the admin's pages link to /ws, a workspace login's do not" || no "/ws nav" ""
fi

if [ "$OWN_SERVER" = 1 ]; then
echo "== harness accounts: two logins are two quotas (§3.2d) =="
RA=$(api POST /agents '{"project":"demo","harness":"claude-code","host":"acc","session":"acc-a","account":"acc-a"}' | jq -r .id)
RB=$(api POST /agents '{"project":"demo","harness":"claude-code","host":"acc","session":"acc-b","account":"acc-b"}' | jq -r .id)
api POST "/agents/$RA/heartbeat" '{"budget":[{"window":"5h","used_pct":95}]}' >/dev/null
api POST "/agents/$RB/heartbeat" '{"budget":[{"window":"5h","used_pct":10}]}' >/dev/null
ST=$(api GET '/status?project=demo')
check "an account over the ceiling stops its own agent" "$ST" "[.projects[0].agents[]|select(.id==\"$RA\")][0].stop|test(\"5h\")"
check "… and not an agent on another account of the same harness" "$ST" "[.projects[0].agents[]|select(.id==\"$RB\")][0].stop==null"
check "the agent row carries its account" "$ST" "[.projects[0].agents[]|select(.id==\"$RB\")][0].account==\"acc-b\""
check "/accounts names which account is over this project's ceilings" "$(api GET '/accounts?project=demo')" \
  '(.accounts["acc-a"].stop|test("5h")) and .accounts["acc-b"].stop==null'
check "an account name is a slug" \
  "$(api POST /agents '{"project":"demo","harness":"claude-code","host":"acc","session":"acc-c","account":"A B"}')" '.error|test("account")'
api POST "/agents/$RA/finished" '{}' >/dev/null; api POST "/agents/$RB/finished" '{}' >/dev/null
# The local side: accounts.yaml, detection, and a project that allows only some accounts.
AY="$TMP/accounts.yaml"
printf 'acc-x:\n  harness: claude-code\n  env: {CLAUDE_CONFIG_DIR: %s/cx}\n  default: true\nacc-y:\n  harness: claude-code\n  env: {CLAUDE_CONFIG_DIR: %s/cy}\n  cmd: [echo, ran]\n' "$TMP" "$TMP" > "$AY"
[ "$(NEXT_ACCOUNTS="$AY" CLAUDE_CONFIG_DIR="$TMP/cy/" bin/accounts.py detect claude-code)" = acc-y ] \
  && ok "accounts.py detects the account from the environment (trailing slash and all)" || no "detect" ""
[ "$(env -u CLAUDE_CONFIG_DIR NEXT_ACCOUNTS="$AY" bin/accounts.py detect claude-code)" = acc-x ] \
  && ok "… and the default: account when the variable is not set" || no "detect default" ""
[ -z "$(NEXT_ACCOUNTS="$AY" CLAUDE_CONFIG_DIR="$TMP/other" bin/accounts.py detect claude-code)" ] \
  && ok "… and nothing for a login it does not know" || no "detect unknown" ""
NR=$(NEXT_ACCOUNTS="$AY" bin/next-run acc-y hello 2>&1)
grep -q "^ran hello$" <<<"$NR" && ok "next-run starts the account's command with its arguments" || no "next-run" "$NR"
NE=$(NEXT_ACCOUNTS="$AY" bash -c 'eval "$(bin/accounts.py env acc-y)"; echo "$CLAUDE_CONFIG_DIR $BOARD_ACCOUNT $BOARD_HARNESS"')
[ "$NE" = "$TMP/cy acc-y claude-code" ] && ok "next-run's environment: config dir, BOARD_ACCOUNT, BOARD_HARNESS" || no "accounts env" "$NE"
AD="$TMP/accproj"; mkdir -p "$AD"; printf 'project: accproj\nphase: build\naccounts: [acc-y]\n' > "$AD/project.yaml"
AR=$(cd "$AD" && NEXT_ACCOUNTS="$AY" CLAUDE_CONFIG_DIR="$TMP/cx" board register 2>&1)
grep -q "runs on the accounts: acc-y — this session is acc-x" <<<"$AR" \
  && ok "a project with accounts: refuses a session on another login" || no "account refuse" "$AR"
check "… before anything reached the board" "$(api GET /status)" '[.projects[].name]|index("accproj")|not'
AR=$(cd "$AD" && NEXT_ACCOUNTS="$AY" CLAUDE_CONFIG_DIR="$TMP/cy" BOARD_SESSION=acc-ok board register 2>/dev/null)
check "… and registers one on an allowed login, with the account" "$AR" '.id'
check "the registered agent's account is acc-y" "$(api GET '/status?project=accproj')" '.projects[0].agents[0].account=="acc-y"'
fi

if [ "$OWN_SERVER" = 1 ]; then
echo "== MCP endpoint /mcp (T-859) =="
# mcp <token> <json-rpc body> [extra curl args...] → the body, then the status on its own line
mcp() { local t="$1" b="$2"; shift 2
  curl -sS -m 5 -w '\n%{http_code}' -X POST ${t:+-H "Authorization: Bearer $t"} \
    -H 'Content-Type: application/json' -H 'Accept: application/json, text/event-stream' "$@" \
    -d "$b" "$BOARD_URL/mcp"; }
body() { sed '$d' <<<"$1"; }
code() { tail -1 <<<"$1"; }
call() { mcp "$1" "{\"jsonrpc\":\"2.0\",\"id\":9,\"method\":\"tools/call\",\"params\":{\"name\":\"$2\",\"arguments\":$3}}" | sed '$d'; }
# /mcp takes per-agent tokens only (T-864). MAT is the general-purpose one for this section.
MAT=$(hum POST /tokens '{"pattern":"codex@mcp-a","note":"mcp conformance a"}' | jq -r .token)
R=$(mcp "$TOKEN" '{"jsonrpc":"2.0","id":1,"method":"ping"}')
[ "$(code "$R")" = 403 ] && jq -e '.error.message|test("shared board token.*board token issue")' >/dev/null <<<"$(body "$R")" \
  && ok "/mcp refuses the shared BOARD_TOKEN (403, hint: board token issue)" || no "mcp shared token" "$R"
R=$(curl -sS -m 5 -i -X POST -d '{"jsonrpc":"2.0","id":1,"method":"ping"}' "$BOARD_URL/mcp")
grep -q '^HTTP/1.1 401' <<<"$R" && grep -qi '^WWW-Authenticate: Bearer' <<<"$R" \
  && ok "/mcp without a token is a 401 with WWW-Authenticate: Bearer" || no "mcp 401" "$R"
[ "$(code "$(mcp "" '{"jsonrpc":"2.0","id":1,"method":"ping"}' -H "Cookie: board_token=$TOKEN")")" = 401 ] \
  && ok "/mcp ignores the board_token cookie (Authorization header only)" || no "mcp cookie auth" ""
R=$(mcp "$HUMAN_TOKEN" '{"jsonrpc":"2.0","id":1,"method":"ping"}')
[ "$(code "$R")" = 403 ] && jq -e '.error.message|test("human token is not accepted")' >/dev/null <<<"$(body "$R")" \
  && ok "/mcp refuses the human token (403) — it must never sit in an external model" || no "mcp human token" "$R"
[ "$(curl -sS -m 5 -o /dev/null -w '%{http_code}' -H "Authorization: Bearer $TOKEN" "$BOARD_URL/mcp")" = 405 ] \
  && ok "GET /mcp is 405" || no "GET /mcp" ""
[ "$(code "$(mcp "$MAT" '{"jsonrpc":"2.0","id":1,"method":"ping"}' -H 'Origin: https://evil.example')")" = 403 ] \
  && ok "/mcp refuses a foreign Origin (DNS rebinding)" || no "mcp origin" ""
check "initialize answers the client's version and the tools capability" \
  "$(body "$(mcp "$MAT" '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-06-18","capabilities":{},"clientInfo":{"name":"c","version":"1"}}}')")" \
  '.id==1 and .result.protocolVersion=="2025-06-18" and (.result.capabilities.tools|type=="object") and .result.serverInfo.name=="board"'
check "initialize with an unknown version answers the server's own" \
  "$(body "$(mcp "$MAT" '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"1900-01-01"}}')")" \
  '.result.protocolVersion=="2025-11-25"'
R=$(mcp "$MAT" '{"jsonrpc":"2.0","method":"notifications/initialized"}')
[ "$(code "$R")" = 202 ] && [ -z "$(body "$R")" ] && ok "a notification is 202 with no body" || no "mcp notification" "$R"
[ "$(code "$(mcp "$MAT" '{"jsonrpc":"2.0","id":1,"method":"ping"}' -H 'MCP-Protocol-Version: 2099-01-01')")" = 400 ] \
  && ok "an unsupported MCP-Protocol-Version header is a 400" || no "mcp version header" ""
# Claude Code's real opening (T-859): a 2026-07-28 server/discover probe, then — on the SAME
# keep-alive connection — initialize. The probe is refused before its body is read; if that
# body stays on the socket, it is parsed as the next request line and initialize dies as
# "Bad request syntax". http.client reconnects on its own when the server closes, so this
# passes either by the server draining or by it closing — never by leaving the body behind.
KA=$(python3 - "$PORT" "$MAT" <<'PY'
import http.client, json, sys
c = http.client.HTTPConnection("localhost", int(sys.argv[1]), timeout=5)
h = {"Authorization": "Bearer " + sys.argv[2], "Content-Type": "application/json",
     "Accept": "application/json, text/event-stream"}
probe = {"jsonrpc": "2.0", "id": "p", "method": "server/discover",
         "params": {"_meta": {"io.modelcontextprotocol/protocolVersion": "2026-07-28"}}}
c.request("POST", "/mcp", json.dumps(probe), dict(h, **{"MCP-Protocol-Version": "2026-07-28"}))
r1 = c.getresponse(); b1 = r1.read()
c.request("POST", "/mcp", json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize",
          "params": {"protocolVersion": "2025-11-25", "capabilities": {}, "clientInfo": {"name": "c", "version": "1"}}}), h)
r2 = c.getresponse()
print(json.dumps({"probe": r1.status, "probe_code": json.loads(b1)["error"]["code"],
                  "init": r2.status, "version": json.loads(r2.read())["result"]["protocolVersion"]}))
PY
)
check "a 2026-07-28 probe gets a non-modern 400, and initialize after it on one keep-alive connection works" \
  "$KA" '.probe==400 and .probe_code==-32600 and .init==200 and .version=="2025-11-25"'
R=$(curl -sS -m 5 -i -X POST -H 'Content-Type: application/json' -d '{"jsonrpc":"2.0","id":1,"method":"ping"}' "$BOARD_URL/api/v1/status")
grep -qi '^Connection: close' <<<"$R" && ok "a refusal that never read the body closes the connection (REST too)" || no "unread body keep-alive" "$R"
check "ping" "$(body "$(mcp "$MAT" '{"jsonrpc":"2.0","id":"p","method":"ping"}')")" '.id=="p" and .result=={}'
check "tools/list is the agent loop plus task admin — no merge, grants, pin, token or cleanup" \
  "$(body "$(mcp "$MAT" '{"jsonrpc":"2.0","id":2,"method":"tools/list"}')")" \
  '([.result.tools[].name]|sort)==["ask","register","status","task_archive","task_claim","task_comment","task_create","task_list","task_next","task_progress","task_show","task_update"] and ([.result.tools[]|.inputSchema.type=="object"]|all)'
check "an unknown method is JSON-RPC -32601" "$(body "$(mcp "$MAT" '{"jsonrpc":"2.0","id":3,"method":"nope"}')")" '.error.code==-32601'
check "an unknown tool is JSON-RPC -32602" "$(call "$MAT" merge '{}')" '.error.code==-32602'
check "a missing required argument is -32602" "$(call "$MAT" task_claim '{"task":"T-1"}')" '.error.code==-32602'
check "a task id with a slash is refused, not routed" "$(call "$MAT" task_show '{"task":"T-1/claim"}')" '.error.code==-32602'
MR=$(call "$MAT" register '{"project":"mcp","harness":"codex","host":"mcp-a","session":"mcp-s1"}')
check "register over MCP returns an agent id" "$MR" '.result.isError==false and (.result.structuredContent.id|startswith("cx-mcp-a-"))'
MAID=$(jq -r .result.structuredContent.id <<<"$MR")
MT=$(api POST /tasks "{\"agent\":\"$MAID\",\"project\":\"mcp\",\"title\":\"an mcp task to claim\"}" | jq -r .id)
check "task_next over MCP finds the open task" "$(call "$MAT" task_next "{\"agent\":\"$MAID\"}")" \
  ".result.structuredContent.id==\"$MT\""
check "status over MCP is the same answer as GET /status" "$(call "$MAT" status '{"project":"mcp"}')" \
  '.result.structuredContent.projects[0].name=="mcp"'
check "a refused call is a tool error (isError) carrying the HTTP status" \
  "$(call "$MAT" task_claim "{\"agent\":\"$MAID\",\"task\":\"T-999999\"}")" '.result.isError==true and .result.structuredContent.status==404'
# Per-agent token: MCP must enforce exactly what REST enforces (T-858).
MPT=$(hum POST /tokens '{"pattern":"codex@mcp-b","note":"mcp conformance b"}' | jq -r .token)
check "a per-agent token registers over MCP as an identity its pattern matches" \
  "$(call "$MPT" register '{"project":"mcp","harness":"codex","host":"mcp-b","session":"mcp-s2"}')" '.result.isError==false'
MBID=$(call "$MPT" register '{"project":"mcp","harness":"codex","host":"mcp-b","session":"mcp-s2"}' | jq -r .result.structuredContent.id)
check "a per-agent token can NOT register over MCP as another harness" \
  "$(call "$MPT" register '{"project":"mcp","harness":"claude-code","host":"mcp-b","session":"mcp-s3"}')" '.result.isError==true and .result.structuredContent.status==403'
check "a per-agent token can NOT take another agent's session over MCP" \
  "$(call "$MPT" register '{"project":"mcp","harness":"codex","host":"mcp-b","session":"s1"}')" '.result.structuredContent.status==403'
check "a per-agent token can NOT claim as another agent over MCP" \
  "$(call "$MPT" task_claim "{\"agent\":\"$AID\",\"task\":\"$MT\"}")" '.result.isError==true and .result.structuredContent.status==403'
check "a per-agent token can NOT read task_next as another agent over MCP" \
  "$(call "$MPT" task_next "{\"agent\":\"$AID\"}")" '.result.structuredContent.status==403'
check "a per-agent token can NOT ask as the human over MCP" \
  "$(call "$MPT" ask "{\"agent\":\"$BOARD_HUMAN\",\"project\":\"mcp\",\"text\":\"as the owner?\"}")" '.result.structuredContent.status==403'
check "a per-agent token claims as itself over MCP" \
  "$(call "$MPT" task_claim "{\"agent\":\"$MBID\",\"task\":\"$MT\"}")" '.result.isError==false'
check "and reports progress on it" \
  "$(call "$MPT" task_progress "{\"agent\":\"$MBID\",\"task\":\"$MT\",\"note\":\"via mcp\"}")" '.result.structuredContent.ok==true'
check "task_show over MCP shows the claim" "$(call "$MPT" task_show "{\"task\":\"$MT\"}")" \
  ".result.structuredContent.owner==\"$MBID\""
check "a per-agent token asks as itself over MCP" \
  "$(call "$MPT" ask "{\"agent\":\"$MBID\",\"project\":\"mcp\",\"text\":\"Should the MCP tools be named like the CLI?\",\"default\":\"yes\"}")" \
  '.result.structuredContent.id|startswith("Q-")'
# _human must not be a field (T-864, review of T-859): the token's OWN agent id, so the
# identity check passes. NOTE: this one cannot go red today — owns() never reads _human,
# and none of the 7 tools' handlers does (verified: it still passes with both the argument
# whitelist and the _human overwrite removed). It guards the day a tool like release or
# archive, whose handler does honour _human, is exposed. What bites on the whitelist is
# the undeclared-argument check below.
MT2=$(api POST /tasks "{\"agent\":\"$MAID\",\"project\":\"mcp\",\"title\":\"held by agent a\"}" | jq -r .id)
call "$MAT" task_claim "{\"agent\":\"$MAID\",\"task\":\"$MT2\"}" >/dev/null
check "_human:true in the arguments does not let a per-agent token write on another agent's task" \
  "$(call "$MPT" task_progress "{\"agent\":\"$MBID\",\"_human\":true,\"task\":\"$MT2\",\"note\":\"as the owner\"}")" \
  '.result.isError==true and .result.structuredContent.status==403 and (.result.structuredContent.error|test("owned by"))'
check "_human:true does not let a per-agent token archive another agent's task (task_archive honours _human)" \
  "$(call "$MPT" task_archive "{\"agent\":\"$MBID\",\"_human\":true,\"task\":\"$MT2\"}")" \
  '.result.isError==true and .result.structuredContent.status==409'
# Task admin over MCP: create, list, reprioritize, comment, archive — the REST rules, unchanged.
MC=$(call "$MPT" task_create "{\"agent\":\"$MBID\",\"project\":\"mcp\",\"title\":\"made over mcp\",\"priority\":5,\"kind\":\"chore\"}")
MC=$(jq -r .result.structuredContent.id <<<"$MC")
check "task_create over MCP creates the task, priority and kind included" "$(call "$MPT" task_show "{\"task\":\"$MC\"}")" \
  '.result.structuredContent.priority==5 and .result.structuredContent.kind=="chore"'

check "task_create over MCP cannot create as another agent" \
  "$(call "$MPT" task_create "{\"agent\":\"$MAID\",\"project\":\"mcp\",\"title\":\"as agent a\"}")" '.result.structuredContent.status==403'
check "task_update reprioritizes a task the agent does not own" \
  "$(call "$MPT" task_update "{\"agent\":\"$MBID\",\"task\":\"$MT2\",\"priority\":42}")" '.result.structuredContent.priority==42'
check "task_update can NOT change risk on another agent's task" \
  "$(call "$MPT" task_update "{\"agent\":\"$MBID\",\"task\":\"$MT2\",\"risk\":\"low\"}")" '.result.isError==true and .result.structuredContent.status==403'
check "task_list over MCP finds it, and all:true is read as a boolean" \
  "$(call "$MPT" task_list '{"project":"mcp","q":"made over mcp","all":true}')" "[.result.structuredContent.tasks[].id]==[\"$MC\"]"
check "task_comment over MCP" \
  "$(call "$MPT" task_comment "{\"agent\":\"$MBID\",\"task\":\"$MC\",\"text\":\"note via mcp\"}")" '.result.isError==false'
check "task_archive over MCP archives an unheld task" \
  "$(call "$MPT" task_archive "{\"agent\":\"$MBID\",\"task\":\"$MC\"}")" '.result.isError==false'
check "... and it is archived" "$(call "$MPT" task_show "{\"task\":\"$MC\"}")" '.result.structuredContent.status=="archived"'
call "$MPT" task_progress "{\"agent\":\"$MBID\",\"task\":\"$MT\",\"status\":\"blocked\",\"note\":\"undeclared\"}" >/dev/null
check "an undeclared argument (status) never reaches the handler" \
  "$(call "$MPT" task_show "{\"task\":\"$MT\"}")" '.result.structuredContent.status=="claimed"'
check "params that are not an object are -32602" \
  "$(body "$(mcp "$MAT" '{"jsonrpc":"2.0","id":4,"method":"ping","params":[1]}')")" '.error.code==-32602'
R=$(mcp "$MAT" '{"jsonrpc":"2.0","id":7,"result":{}}')
[ "$(code "$R")" = 202 ] && [ -z "$(body "$R")" ] && ok "a JSON-RPC response from the client is 202 with no body" || no "mcp response 202" "$R"
R=$(mcp "$MAT" '{"jsonrpc":"2.0","id":8,"method":"tools/call","params":{"name":"register","arguments":{"project":{"x":1},"harness":"codex","host":"mcp-a"}}}')
check "an unexpected exception is a bare -32603 — no repr, no SQL" "$(body "$R")" \
  '.id==8 and .error.code==-32603 and .error.message=="internal error"'
grep -q 'ProgrammingError' "$TMP/log" && ok "... and its details are in the server log" || no "mcp -32603 log" "$(tail -3 "$TMP/log")"
check "2025-03-26 is not spoken (batching was its feature): initialize answers 2025-11-25" \
  "$(body "$(mcp "$MAT" '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-03-26"}}')")" \
  '.result.protocolVersion=="2025-11-25"'
[ "$(code "$(mcp "$MAT" '{"jsonrpc":"2.0","id":1,"method":"ping"}' -H 'MCP-Protocol-Version: 2025-03-26')")" = 400 ] \
  && ok "an MCP-Protocol-Version: 2025-03-26 header is a 400" || no "mcp 2025-03-26 header" ""
# A negative Content-Length: rfile.read(-1) reads until the client hangs up, so without the
# check the request hangs and holds a thread. Raw sockets: curl will not send this header.
NCL=$(python3 - "$PORT" "$MAT" "$TOKEN" <<'PY'
import json, socket, sys
port, mat, tok = int(sys.argv[1]), sys.argv[2], sys.argv[3]
out = {}
for name, line, t, n in [("mcp", "POST /mcp", mat, "-1"), ("get", "GET /api/v1/status", tok, "-5"),
                         ("post", "POST /api/v1/questions", tok, "-1"), ("junk", "GET /api/v1/status", tok, "abc")]:
    s = socket.create_connection(("localhost", port), timeout=3)
    s.sendall(("%s HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer %s\r\nContent-Length: %s\r\n\r\n"
               % (line, t, n)).encode())
    try:
        out[name] = int(s.recv(64).split()[1])
    except (socket.timeout, IndexError, ValueError):
        out[name] = "hang"
    s.close()
print(json.dumps(out))
PY
)
check "a negative or junk Content-Length is a 400 on /mcp and on REST, GET and POST" "$NCL" \
  '.mcp==400 and .get==400 and .post==400 and .junk==400'

# HTTP hardening (T-869). Raw sockets: curl will not send these.
# REST catch-all: an unexpected exception is a bare "internal error", detail only in the log.
R500=$(api POST /agents '{"project":{"x":1},"harness":"codex","host":"rest-500"}')
check "a REST 500 is a bare 'internal error' — no repr, no SQL" "$R500" '.error=="internal error"'
grep -q 'ProgrammingError' "$TMP/log" && ok "... and its details are in the server log" || no "rest 500 log" "$(tail -3 "$TMP/log")"
HH=$(python3 - "$PORT" "$TOKEN" "$MAT" <<'PY'
import json, socket, sys, time
port, tok, mat = int(sys.argv[1]), sys.argv[2], sys.argv[3]
def talk(raw, wait=3):
    s = socket.create_connection(("localhost", port), timeout=wait)
    s.sendall(raw)
    buf = b""
    try:
        while True:
            d = s.recv(65536)
            if not d: break           # server closed the connection
            buf += d
        closed = True
    except socket.timeout:
        closed = False
    s.close()
    return buf, closed
H = "Host: x\r\nAuthorization: Bearer %s\r\n" % tok
def status(b): return int(b.split()[1]) if b else 0
out = {}
# (a) chunked bodies (an HTTP/2 ingress forwards length-less bodies this way). A valid chunked
# /mcp ping split over two chunks, with an extension and a trailer, then a second request on
# the SAME connection: both answered 200, no desync.
def chunked(path, tok_, chunks, extra="", tail=b"0\r\n\r\n"):
    h = "POST %s HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer %s\r\nContent-Type: application/json\r\nTransfer-Encoding: chunked\r\n%s\r\n" % (path, tok_, extra)
    return h.encode() + b"".join(chunks) + tail
msg = b'{"jsonrpc":"2.0","id":1,"method":"ping"}'
two = [b"%x;ext=1\r\n%s\r\n" % (10, msg[:10]), b"%x\r\n%s\r\n" % (len(msg) - 10, msg[10:])]
nxt = ("GET /api/v1/status HTTP/1.1\r\n%s\r\n" % H).encode()
s = socket.create_connection(("localhost", port), timeout=3)
s.sendall(chunked("/mcp", mat, two, tail=b"0\r\nX-Trailer: 1\r\n\r\n") + nxt)
buf = b""
try:
    while buf.count(b"HTTP/1.1 200") < 2:
        d = s.recv(65536)
        if not d: break
        buf += d
except socket.timeout:
    pass
s.close()
out["chunked_ok"] = {"ok200": buf.count(b"HTTP/1.1 200"), "pong": b'"result"' in buf}
b, closed = talk(chunked("/mcp", mat, [b"%x\r\n%s\r\n" % (len(msg), msg)], tail=b"0\r\n\r\n") .replace(b"Transfer-Encoding: chunked", b"Transfer-Encoding: chunked\r\nContent-Length: 5") + nxt)
out["te_cl"] = {"status": status(b), "replies": b.count(b"HTTP/1.1 "), "closed": closed}
b, closed = talk(chunked("/mcp", mat, [], extra="") .replace(b"chunked", b"gzip") + nxt)
out["te_gzip"] = {"status": status(b), "replies": b.count(b"HTTP/1.1 "), "closed": closed}
b, closed = talk(chunked("/mcp", mat, [b"zz\r\nhello\r\n"]) + nxt)
out["bad_chunk"] = {"status": status(b), "replies": b.count(b"HTTP/1.1 "), "closed": closed}
b, closed = talk(chunked("/mcp", mat, [b"5\r\nhelloXX"]) + nxt)
out["bad_crlf"] = {"status": status(b), "replies": b.count(b"HTTP/1.1 "), "closed": closed}
b, closed = talk(chunked("/mcp", mat, [b"%x\r\n" % (2 << 20)]) + nxt)
out["big"] = {"status": status(b), "replies": b.count(b"HTTP/1.1 "), "closed": closed}
# strict framing (T-869 review): each of these is a 400 and closes, with no second reply.
def bad(name, raw, code=400):
    b, closed = talk(raw + nxt)
    out[name] = {"ok": status(b) == code and b.count(b"HTTP/1.1 ") == 1 and closed}
body5 = lambda sz, nl=b"\r\n": [sz + nl + b"hello\r\n"]
bad("hex0x", chunked("/mcp", mat, body5(b"0x5")))
bad("tabsize", chunked("/mcp", mat, body5(b"\t5")))
bad("barelf_size", chunked("/mcp", mat, body5(b"5", b"\n")))
bad("barelf_data", chunked("/mcp", mat, [b"5\r\nhello\n"]))
bad("barelf_trailer", chunked("/mcp", mat, [], tail=b"0\r\nX: 1\n\r\n"))
bad("two_te", chunked("/mcp", mat, [], extra="Transfer-Encoding: gzip\r\n"))
bad("trailers17", chunked("/mcp", mat, [], tail=b"0\r\n" + b"X: 1\r\n" * 17 + b"\r\n"))
b, closed = talk(chunked("/mcp", mat, [b"%x\r\n%s\r\n" % (len(msg), msg)], tail=b"0\r\n" + b"X: 1\r\n" * 16 + b"\r\n") + nxt)
out["trailers16"] = {"ok": b.count(b"HTTP/1.1 200") == 2}
# (c) Content-Length must be ASCII digits only; two headers are a 400.
for name, cl in [("plus", "+41"), ("space", " 41 "), ("under", "4_0"), ("arabic", "٤")]:
    b, closed = talk(("POST /api/v1/questions HTTP/1.1\r\n%sContent-Length: %s\r\n\r\n" % (H, cl)).encode("utf-8"))
    out[name] = status(b)
b, closed = talk(("POST /api/v1/questions HTTP/1.1\r\n%sContent-Length: 0\r\nContent-Length: 0\r\n\r\n" % H).encode())
out["dup"] = {"status": status(b), "closed": closed}
# (d) headers, a big Content-Length, then silence: the server hangs up by itself (timeout 2 s here).
t = time.time()
b, closed = talk(("POST /api/v1/questions HTTP/1.1\r\n%sContent-Length: 1000\r\n\r\n{" % H).encode(), wait=8)
out["stall"] = {"closed": closed, "secs": round(time.time() - t, 1)}
print(json.dumps(out))
PY
)
check "a chunked /mcp POST is decoded (extension, trailer) and the next request on the connection works" "$HH" \
  '.chunked_ok.ok200==2 and .chunked_ok.pong'
check "Transfer-Encoding with Content-Length is a 400 and closes" "$HH" '.te_cl.status==400 and .te_cl.replies==1 and .te_cl.closed'
check "Transfer-Encoding: gzip is a 501 and closes" "$HH" '.te_gzip.status==501 and .te_gzip.replies==1 and .te_gzip.closed'
check "a malformed chunk (bad size, bad CRLF) is a 400 and closes" "$HH" \
  '.bad_chunk.status==400 and .bad_chunk.replies==1 and .bad_chunk.closed and .bad_crlf.status==400 and .bad_crlf.closed'
check "an oversized chunked body is a 413 and closes" "$HH" '.big.status==413 and .big.replies==1 and .big.closed'
check "chunk framing is strict: 0x size, tab, bare LF (size, data, trailer), two TE headers, 17 trailers are 400 + close" "$HH" \
  '[.hex0x,.tabsize,.barelf_size,.barelf_data,.barelf_trailer,.two_te,.trailers17]|all(.ok)'
check "16 trailer lines are still accepted" "$HH" '.trailers16.ok'
check "Content-Length '+41', ' 41 ', '4_0' and a non-ASCII digit are a 400" "$HH" \
  '.plus==400 and .space==400 and .under==400 and .arabic==400'
check "two Content-Length headers are a 400 and the connection is closed" "$HH" '.dup.status==400 and .dup.closed'
check "a stalled client is hung up on by the socket timeout" "$HH" '.stall.closed and .stall.secs<6'

echo "== OAuth for connectors on /mcp (T-860) =="
# A mocked Keycloak introspection endpoint: $TMP/kc.json maps token → introspection answer,
# and the resource-server client must authenticate with Basic rs:rs-secret.
free() { python3 -c "import socket;s=socket.socket();s.bind((\"\",0));print(s.getsockname()[1]);s.close()"; }
KP=$(free); P3=$(free); U3="http://localhost:$P3"; ISS="http://127.0.0.1:$KP/realms/board"
good() { echo "{\"active\":$2,\"aud\":[\"$U3/mcp\",\"account\"],\"client_id\":\"$1\",\"typ\":\"Bearer\",\"iss\":\"$ISS\",\"sub\":\"owner\"}"; }
cat > "$TMP/kc.json" <<JSON
{"tok-good": $(good conn-a true), "tok-revoke": $(good conn-b true),
 "tok-aud": {"active":true,"aud":"https://elsewhere/mcp","client_id":"conn-a","typ":"Bearer"},
 "tok-refresh": {"active":true,"aud":"$U3/mcp","client_id":"conn-a","typ":"Refresh"},
 "tok-iss": {"active":true,"aud":"$U3/mcp","client_id":"conn-a","typ":"Bearer","iss":"https://evil/realms/board"},
 "tok-glob": {"active":true,"aud":"$U3/mcp","client_id":"*","typ":"Bearer"}}
JSON
KC_DB="$TMP/kc.json" python3 - "$KP" > "$TMP/kc-log" 2>&1 <<'PY' &
import base64, json, os, sys, urllib.parse
from http.server import BaseHTTPRequestHandler, HTTPServer
class H(BaseHTTPRequestHandler):
    def do_POST(self):
        body = urllib.parse.parse_qs(self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode())
        ok = self.headers.get("Authorization") == "Basic " + base64.b64encode(b"rs:rs-secret").decode()
        r = json.load(open(os.environ["KC_DB"])).get(body.get("token", [""])[0], {"active": False})
        self.send_response(200 if ok else 401); self.send_header("Content-Type", "application/json"); self.end_headers()
        self.wfile.write(json.dumps(r if ok else {"error": "invalid_client"}).encode())
    def log_message(self, *a): pass
HTTPServer(("127.0.0.1", int(sys.argv[1])), H).serve_forever()
PY
KCPID=$!
mkdir -p "$TMP/b3"   # own dir: WS_DIR is the db's dir, and the main board holds ws-*.db in $TMP
BOARD_DB="$TMP/b3/board.db" BOARD_TOKEN="$TOKEN" BOARD_HUMAN_TOKEN="$HUMAN_TOKEN" BOARD_POLICY="$TMP/policy.json" \
  BOARD_PORT="$P3" BOARD_BASE_URL="$U3" BOARD_OAUTH_ISSUER="$ISS" BOARD_OAUTH_CLIENT_ID=rs \
  BOARD_OAUTH_CLIENT_SECRET=rs-secret BOARD_OAUTH_CACHE=1 python3 board.py > "$TMP/log3" 2>&1 &
P3PID=$!
for _ in $(seq 50); do curl -sf "$U3/healthz" >/dev/null && break; sleep .1; done
m3() { curl -sS -m 5 -w '\n%{http_code}' -X POST ${1:+-H "Authorization: Bearer $1"} \
  -H 'Content-Type: application/json' -d "$2" "$U3/mcp"; }
c3() { m3 "$1" "{\"jsonrpc\":\"2.0\",\"id\":9,\"method\":\"tools/call\",\"params\":{\"name\":\"$2\",\"arguments\":$3}}"; }
check "/.well-known/oauth-protected-resource/mcp names the resource and the Keycloak realm" \
  "$(curl -sS -m 5 "$U3/.well-known/oauth-protected-resource/mcp")" \
  ".resource==\"$U3/mcp\" and .authorization_servers==[\"$ISS\"] and (.bearer_methods_supported|index(\"header\"))"
R=$(curl -sS -m 5 -i -X POST -d '{"jsonrpc":"2.0","id":1,"method":"ping"}' "$U3/mcp")
grep -q '^HTTP/1.1 401' <<<"$R" && grep -qi "^WWW-Authenticate: Bearer .*resource_metadata=\"$U3/.well-known/oauth-protected-resource/mcp\"" <<<"$R" \
  && ok "/mcp 401 points at the protected-resource metadata" || no "oauth 401 challenge" "$R"
[ "$(curl -sS -m 5 -o /dev/null -w '%{http_code}' "$BOARD_URL/.well-known/oauth-protected-resource")" = 401 ] \
  && ok "without BOARD_OAUTH_ISSUER there is no metadata (OAuth is off)" || no "oauth off" ""
R=$(c3 tok-good status '{}')
[ "$(code "$R")" = 200 ] && jq -e '.result.isError==false' >/dev/null <<<"$(body "$R")" \
  && ok "an active Keycloak token calls status" || no "oauth status" "$R"
check "initialize tells the connector which host its login is bound to" \
  "$(body "$(m3 tok-good '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{}}')")" '.result.instructions|test("host conn-a")'
R=$(c3 tok-good register '{"project":"demo","harness":"claude-ai","host":"conn-a"}')
check "the connector registers as an agent on host = its client id" "$(body "$R")" '.result.isError==false and (.result.structuredContent.id|type=="string")'
check "and cannot register as any other host" \
  "$(body "$(c3 tok-good register '{"project":"demo","harness":"claude-code","host":"laptop"}')")" \
  '.result.isError and .result.structuredContent.status==403'
for t in tok-aud tok-refresh tok-iss tok-glob tok-unknown; do
  [ "$(code "$(m3 $t '{"jsonrpc":"2.0","id":1,"method":"ping"}')")" = 401 ] || { no "oauth $t is not a 401" ""; continue; }
  ok "$t (wrong audience / refresh token / foreign issuer / glob client id / inactive) is a 401"
done
[ "$(code "$(m3 tok-revoke '{"jsonrpc":"2.0","id":1,"method":"ping"}')")" = 200 ] || no "oauth tok-revoke before revoke" ""
python3 - "$TMP/kc.json" <<'PY'
import json, sys; d = json.load(open(sys.argv[1])); d["tok-revoke"]["active"] = False; json.dump(d, open(sys.argv[1], "w"))
PY
A=$(code "$(m3 tok-revoke '{"jsonrpc":"2.0","id":1,"method":"ping"}')"); sleep 1.2
B=$(code "$(m3 tok-revoke '{"jsonrpc":"2.0","id":1,"method":"ping"}')")
[ "$A" = 200 ] && [ "$B" = 401 ] && ok "a revoke in Keycloak is a 401 once the cache entry runs out (cached $A, then $B)" \
  || no "oauth revoke" "cached=$A after=$B"
kill $KCPID 2>/dev/null; wait $KCPID 2>/dev/null
[ "$(code "$(m3 tok-new '{"jsonrpc":"2.0","id":1,"method":"ping"}')")" = 503 ] \
  && ok "Keycloak down is a 503, not a 401 that would make the connector log in again" || no "oauth kc down" ""
[ "$(code "$(m3 bat_nope '{"jsonrpc":"2.0","id":1,"method":"ping"}')")" = 401 ] \
  && ok "a bat_ token is still checked by the board, not sent to Keycloak" || no "oauth bat_" ""
kill $P3PID 2>/dev/null
fi

echo "== board start: model from --model or transcript, never guessed (T-2067) =="
# 1. POST /agents without model works for a brand new agent (model stays null).
NM=$(api POST /agents '{"project":"demo","harness":"claude-code","host":"host-nm","session":"t2067-nomodel"}')
NMID=$(jq -r .id <<<"$NM")
check "POST /agents without model works for a brand new agent" "$NM" '.id and .project=="demo"'
check "brand new agent without model has model == null on the board" \
  "$(api GET '/status?project=demo')" \
  '[.projects[0].agents[]|select(.id=="'"$NMID"'")][0].model == null'
api POST "/agents/$NMID/finished" '{"reason":"conformance"}' >/dev/null

T2067_HOME="$TMP/t2067-home"
T2067_CACHE="$TMP/t2067-cache"
mkdir -p "$T2067_HOME/.claude-work/projects/myproj" "$T2067_CACHE"
# Transcript with older sonnet, malformed JSONL, main-thread opus, sidechain haiku,
# <synthetic>, and a truncated trailing line — must pick claude-opus-4-6.
cat > "$T2067_HOME/.claude-work/projects/myproj/t2067-opus.jsonl" <<'JSONL'
{"type":"assistant","message":{"model":"claude-sonnet-4-6"}}
not valid json {{{
123
{"message":"not-an-object"}
{"type":"assistant","message":{"model":"claude-opus-4-6"}}
{"type":"assistant","isSidechain":true,"message":{"model":"claude-haiku-4-5"}}
{"type":"assistant","message":{"model":"<synthetic>"}}
{"truncated":
JSONL
cp "$T2067_HOME/.claude-work/projects/myproj/t2067-opus.jsonl" \
   "$T2067_HOME/.claude-work/projects/myproj/t2067-override.jsonl"

# 2. Transcript with opus -> registered as opus, skipping isSidechain and <synthetic>.
S_OPUS=$(cd "$CLIDIR" && env -u BOARD_HARNESS -u BOARD_SESSION \
  HOME="$T2067_HOME" BOARD_CACHE="$T2067_CACHE" CLAUDE_CODE_SESSION_ID=t2067-opus \
  board start implementer 2>"$TMP/t2067-opus.err")
S_OPUS_ID=$(jq -r .agent <<<"$S_OPUS")
check "board start reads model from transcript (skipping isSidechain, <synthetic>, bad JSONL)" "$S_OPUS" \
  '.model=="claude-opus-4-6"'
check "transcript model is registered on the board" "$(api GET '/status?project=demo')" \
  '[.projects[0].agents[]|select(.id=="'"$S_OPUS_ID"'")][0].model == "claude-opus-4-6"'
[ ! -s "$TMP/t2067-opus.err" ] \
  && ok "board start with transcript model writes no warning to stderr" \
  || no "board start with transcript model wrote to stderr" "$(cat "$TMP/t2067-opus.err")"

# 3. --model wins over transcript.
S_OVR=$(cd "$CLIDIR" && env -u BOARD_HARNESS -u BOARD_SESSION \
  HOME="$T2067_HOME" BOARD_CACHE="$T2067_CACHE" CLAUDE_CODE_SESSION_ID=t2067-override \
  board start implementer --model claude-sonnet-4-6 2>"$TMP/t2067-ovr.err")
S_OVR_ID=$(jq -r .agent <<<"$S_OVR")
check "--model wins over transcript" "$S_OVR" '.model=="claude-sonnet-4-6"'
check "--model override is registered on the board" "$(api GET '/status?project=demo')" \
  '[.projects[0].agents[]|select(.id=="'"$S_OVR_ID"'")][0].model == "claude-sonnet-4-6"'

# 4a. Without transcript -> no guessing for claude-code, warns on stderr, model stays null.
S_NONE=$(cd "$CLIDIR" && env -u BOARD_HARNESS -u BOARD_SESSION \
  HOME="$T2067_HOME" BOARD_CACHE="$T2067_CACHE" CLAUDE_CODE_SESSION_ID=t2067-missing \
  board start implementer 2>"$TMP/t2067-none.err")
S_NONE_ID=$(jq -r .agent <<<"$S_NONE")
check "without transcript, claude-code does not guess sonnet (JSON model is null)" "$S_NONE" '.model==null'
check "without transcript, board stores model == null (not guessed)" "$(api GET '/status?project=demo')" \
  '[.projects[0].agents[]|select(.id=="'"$S_NONE_ID"'")][0].model == null'
[ -s "$TMP/t2067-none.err" ] \
  && ok "without transcript, board start warns on stderr" \
  || no "without transcript, board start was silent on stderr" ""

# 4b. Non-claude harness without --model does not guess either.
S_CX=$(cd "$CLIDIR" && env -u CLAUDE_CODE_SESSION_ID \
  HOME="$T2067_HOME" BOARD_CACHE="$T2067_CACHE" BOARD_HARNESS=codex BOARD_SESSION=t2067-codex \
  board start implementer 2>"$TMP/t2067-cx.err")
S_CX_ID=$(jq -r .agent <<<"$S_CX")
check "non-claude harness without --model does not guess (JSON model is null)" "$S_CX" '.model==null'
check "non-claude harness without --model stores model == null on the board" "$(api GET '/status?project=demo')" \
  '[.projects[0].agents[]|select(.id=="'"$S_CX_ID"'")][0].model == null'
[ -s "$TMP/t2067-cx.err" ] \
  && ok "non-claude harness without --model warns on stderr" \
  || no "non-claude harness without --model was silent on stderr" ""

# 4c. A model already stored on the board (e.g. via heartbeat) is preserved when start has no transcript.
api POST "/agents/$S_NONE_ID/heartbeat" '{"model":"claude-opus-4-6"}' >/dev/null
S_KEEP=$(cd "$CLIDIR" && env -u BOARD_HARNESS -u BOARD_SESSION \
  HOME="$T2067_HOME" BOARD_CACHE="$T2067_CACHE" CLAUDE_CODE_SESSION_ID=t2067-missing \
  board start implementer 2>"$TMP/t2067-keep.err")
check "re-running start without transcript preserves previously stored model on the board" \
  "$(api GET '/status?project=demo')" \
  '[.projects[0].agents[]|select(.id=="'"$S_NONE_ID"'")][0].model == "claude-opus-4-6"'
check "re-running start without transcript reports the board's stored model in JSON" "$S_KEEP" \
  '.model=="claude-opus-4-6"'
[ -s "$TMP/t2067-keep.err" ] \
  && ok "re-running start without transcript still warns on stderr" \
  || no "re-running start without transcript was silent on stderr" ""

# 5. --sh outputs MODEL (from transcript, from stored board model, empty, and safe single-quote escaping).
S_SH=$(cd "$CLIDIR" && env -u BOARD_HARNESS -u BOARD_SESSION \
  HOME="$T2067_HOME" BOARD_CACHE="$T2067_CACHE" CLAUDE_CODE_SESSION_ID=t2067-opus \
  board start implementer --sh 2>"$TMP/t2067-sh.err")
grep -qxF "MODEL='claude-opus-4-6'" <<<"$S_SH" \
  && ok "--sh outputs MODEL='claude-opus-4-6' for opus transcript" \
  || no "--sh outputs MODEL='claude-opus-4-6' for opus transcript" "$S_SH"
SH_EVAL=$(bash -c 'eval "$1"; printf "%s" "$MODEL"' _ "$S_SH")
[ "$SH_EVAL" = "claude-opus-4-6" ] \
  && ok "eval of --sh sets MODEL to the registered model" \
  || no "eval of --sh did not set MODEL" "$SH_EVAL"

S_SH_KEEP=$(cd "$CLIDIR" && env -u BOARD_HARNESS -u BOARD_SESSION \
  HOME="$T2067_HOME" BOARD_CACHE="$T2067_CACHE" CLAUDE_CODE_SESSION_ID=t2067-missing \
  board start implementer --sh 2>/dev/null)
SH_KEEP_EVAL=$(bash -c 'eval "$1"; printf "%s" "$MODEL"' _ "$S_SH_KEEP")
[ "$SH_KEEP_EVAL" = "claude-opus-4-6" ] \
  && ok "--sh reflects previously stored model on the board" \
  || no "--sh did not reflect stored model" "$SH_KEEP_EVAL ($S_SH_KEEP)"

S_SH_EMPTY=$(cd "$CLIDIR" && env -u BOARD_HARNESS -u BOARD_SESSION \
  HOME="$T2067_HOME" BOARD_CACHE="$T2067_CACHE" CLAUDE_CODE_SESSION_ID=t2067-empty-sh \
  board start implementer --sh 2>/dev/null)
S_SH_EMPTY_ID=$(bash -c 'eval "$1"; printf "%s" "$BOARD_AGENT_ID"' _ "$S_SH_EMPTY")
grep -qxF "MODEL=''" <<<"$S_SH_EMPTY" \
  && ok "--sh outputs MODEL='' when no model is known" \
  || no "--sh outputs MODEL='' when no model is known" "$S_SH_EMPTY"

S_SH_Q=$(cd "$CLIDIR" && env -u CLAUDE_CODE_SESSION_ID \
  HOME="$T2067_HOME" BOARD_CACHE="$T2067_CACHE" BOARD_HARNESS=codex BOARD_SESSION=t2067-quote \
  board start implementer --model "o'pus" --sh 2>/dev/null)
S_SH_Q_ID=$(bash -c 'eval "$1"; printf "%s" "$BOARD_AGENT_ID"' _ "$S_SH_Q")
SH_Q_EVAL=$(bash -c 'eval "$1"; printf "%s" "$MODEL"' _ "$S_SH_Q")
[ "$SH_Q_EVAL" = "o'pus" ] \
  && ok "--sh safely quotes single quotes in MODEL" \
  || no "--sh single quote escaping failed" "$SH_Q_EVAL ($S_SH_Q)"

# Invalid CLAUDE_CODE_SESSION_ID with '/' is guarded cleanly (no path traversal / glob error).
S_SLASH=$(cd "$CLIDIR" && env -u BOARD_HARNESS \
  HOME="$T2067_HOME" BOARD_CACHE="$T2067_CACHE" BOARD_SESSION=t2067-slash \
  CLAUDE_CODE_SESSION_ID="../t2067-opus" \
  board start implementer 2>"$TMP/t2067-slash.err")
S_SLASH_ID=$(jq -r .agent <<<"$S_SLASH")
check "CLAUDE_CODE_SESSION_ID containing '/' is ignored cleanly" "$S_SLASH" '.model==null'

for _id in "$S_OPUS_ID" "$S_OVR_ID" "$S_NONE_ID" "$S_CX_ID" "$S_SH_EMPTY_ID" "$S_SH_Q_ID" "$S_SLASH_ID"; do
  [ -n "$_id" ] && [ "$_id" != "null" ] && api POST "/agents/$_id/finished" '{"reason":"conformance"}' >/dev/null
done

printf 'PASS %d  FAIL %d\n' "$PASS" "$FAIL"
[ "$OWN_SERVER" = 1 ] && [ "$FAIL" -gt 0 ] && { echo "--- server log ---"; tail -20 "$TMP/log"; }
exit $((FAIL > 0))

