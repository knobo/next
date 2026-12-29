#!/usr/bin/env python3
"""board — coordination board for AI agents. Phase 0 of DESIGN.md (§3.4 schema, §4 API).

Stdlib only: http.server + sqlite3. One writer, one pod (do not scale to 2 replicas).
Run:  BOARD_TOKEN=... BOARD_DB=/data/board.db python3 board.py
"""
import base64, fnmatch, hashlib, hmac, json, mimetypes, os, re, secrets, sqlite3, sys, threading, time
import urllib.request, urllib.parse, urllib.error
from datetime import datetime, timedelta, timezone
from html import escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

DB_PATH   = os.environ.get("BOARD_DB", "board.db")
TOKEN     = os.environ.get("BOARD_TOKEN", "")
POLICY    = os.environ.get("BOARD_POLICY", "board-policy.json")
NTFY_URL  = os.environ.get("NTFY_URL", "")
NTFY_AUTH = os.environ.get("NTFY_AUTH", "")
# A token only the human holds. Without it `by: "<human>"` is a claim any agent can
# write, and then it can pin itself as coordinator or answer its own question in the
# human's name (T-71, T-72, T-143, Q-156).
HUMAN_TOKEN = os.environ.get("BOARD_HUMAN_TOKEN", "")          # "Bearer tk_..." or "Basic ..."
# The human's name on the board: the actor string that shows up in events,
# `answered_by`, `pinned_by` and on the HTML pages. Configurable because the owner of
# a board is a person with a name, not a hardcoded string — but it MUST stay stable
# for a given board: change it and the history rows stop matching the new identity,
# and the human gate (as_human) no longer recognizes old answers as human answers.
HUMAN     = os.environ.get("BOARD_HUMAN", "human")
BASE_URL  = os.environ.get("BOARD_BASE_URL", "http://localhost:8080")
PORT      = int(os.environ.get("BOARD_PORT", "8080"))
# Simplification: configurable so conformance.sh can set it low and poll instead of
# sleeping 60s against a fresh instance — the reap logic itself is unchanged.
REAP_INTERVAL = int(os.environ.get("BOARD_REAP_INTERVAL", "60"))

NTFY_LOCK = threading.Lock()
ntfy_failures_since_success = 0

STALE_MIN, DEAD_MIN = 5, 60
# The lease is also the threshold for `stalled`. It is renewed by claim and
# task.progress, never by heartbeat (Q-107): a process that has sat for more than one
# 5-hour window without progress is not out of quota — something else is wrong, and
# another agent must be able to take over. Clamped: 0 would orphan everything at once
# on the next tick.
LEASE_MIN = max(1, min(1440, int(os.environ.get("BOARD_LEASE_MIN", "300"))))
# T-278: silence is not the same failure as an expired lease. `stalled` (below) only
# catches a task sitting untouched for LEASE_MIN (hours); an agent can go quiet for a
# quarter hour with the findings sitting only in its own chat, and nothing on the board
# says so until the lease itself runs out. This is visibility, not enforcement — the
# reaper (Q-107) never reads it, only `status`/`status --me` and the agent's own nudge do.
SILENT_MIN = max(1, min(1440, int(os.environ.get("BOARD_SILENT_MIN", "15"))))
PHASES = ("idea", "build", "launch", "live")

SCHEMA = """
CREATE TABLE IF NOT EXISTS events (
  id INTEGER PRIMARY KEY, ts TEXT NOT NULL, project TEXT NOT NULL, stream TEXT NOT NULL,
  type TEXT NOT NULL, actor TEXT NOT NULL, body TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS events_stream ON events(project, stream, id);
CREATE TABLE IF NOT EXISTS projects (
  name TEXT PRIMARY KEY, phase TEXT NOT NULL, goal TEXT, manifest TEXT,
  manifest_host TEXT, manifest_path TEXT, updated TEXT);
-- projects.ceilings/.wip are the OWNER'S OVERRIDE of board-policy.json, set from the
-- board itself (the gauges on /status) instead of by hand-editing the ConfigMap on the
-- host. The policy file stays the default; this wins when it is set. The reason it is a
-- table and not the file: the file is deliberately never deployed (k8s/board.yaml), so
-- the only way to raise a ceiling at 3am was to ssh in — and a project the file has no
-- entry for stops the whole fleet with a note telling the owner to go edit YAML. Written
-- ONLY behind the human token (§3.7): a ceiling an agent can raise is not a ceiling.
CREATE TABLE IF NOT EXISTS agents (
  id TEXT PRIMARY KEY, harness TEXT, host TEXT, model TEXT, session TEXT,
  current_project TEXT, capabilities TEXT, preference TEXT,
  last_seen TEXT, status TEXT, registered TEXT,
  ctx_pct REAL, budget TEXT, current_task TEXT);
-- Per-agent tokens (T-858). Only the sha256 of the token is stored; the token itself is
-- shown once, at issue. `pattern` is a glob over "harness@host" — the identities the
-- token may register as and act as. No expiry: revoking is the only way out.
CREATE TABLE IF NOT EXISTS agent_tokens (
  id TEXT PRIMARY KEY, hash TEXT UNIQUE NOT NULL, pattern TEXT NOT NULL, note TEXT,
  created TEXT, revoked TEXT);
CREATE TABLE IF NOT EXISTS grants (
  agent TEXT, project TEXT, grant_name TEXT, source TEXT DEFAULT 'policy', PRIMARY KEY (agent, project, grant_name));
-- tasks.human_test and questions.kind='test'/card are legacy from the removed test stage
-- (T-352). Kept so old databases load; nothing reads or writes them any more.
CREATE TABLE IF NOT EXISTS tasks (
  id TEXT PRIMARY KEY, project TEXT, repo TEXT, title TEXT, spec TEXT, status TEXT,
  requires TEXT, needs_grants TEXT, touches TEXT, risk TEXT, owner TEXT, lease_until TEXT,
  worktree TEXT, branch TEXT, pr TEXT, merge_sha TEXT, review_open INTEGER, review_fixed INTEGER,
  human_test TEXT, created TEXT, updated TEXT, priority INTEGER);
CREATE TABLE IF NOT EXISTS questions (
  id TEXT PRIMARY KEY, project TEXT, task TEXT, asked_by TEXT, kind TEXT NOT NULL, card TEXT,
  text TEXT, options TEXT, default_answer TEXT, deadline TEXT, status TEXT,
  answer TEXT, answered_by TEXT, answered TEXT, read INTEGER DEFAULT 0, cmds TEXT,
  created TEXT);
CREATE TABLE IF NOT EXISTS roles (
  project TEXT, role TEXT, agent TEXT, source TEXT, pinned_by TEXT, since TEXT, lease_until TEXT,
  PRIMARY KEY (project, role, agent));
CREATE UNIQUE INDEX IF NOT EXISTS roles_singleton ON roles(project, role) WHERE role = 'coordinator';
CREATE TABLE IF NOT EXISTS routines (
  project TEXT, name TEXT, title TEXT, spec TEXT, interval TEXT, deadline TEXT,
  repo TEXT, priority INTEGER, role TEXT, last_run TEXT, next_due TEXT, status TEXT,
  PRIMARY KEY (project, name));
CREATE TABLE IF NOT EXISTS messages (
  id INTEGER PRIMARY KEY, project TEXT, to_agent TEXT, from_agent TEXT,
  text TEXT, task TEXT, read INTEGER DEFAULT 0, ts TEXT);
"""

# Simplification: one global lock around every handler. SQLite serializes writes
# anyway and the load is 5 agents; per-table locking if it ever becomes a bottleneck.
LOCK = threading.Lock()
def open_db(path):
    """One workspace's database, schema and migrations applied. Sets the global `db`
    too: everything below the request layer reads that one name (see use_ws)."""
    global db
    db = sqlite3.connect(path, check_same_thread=False)
    db.row_factory = sqlite3.Row
    # SQLite's own LOWER() is ASCII-only — LOWER('ÅPEN') yields 'Åpen'. A non-ASCII
    # default answer is then read as confirmation one way and as an override the other.
    # One normalization, Python's, on both sides.
    db.create_function("ulower", 1, lambda v: v.lower() if isinstance(v, str) else v)
    db.executescript(SCHEMA)
    for _tbl, _col, _decl in (("projects", "paused", "TEXT"),
                              ("agents", "budget", "TEXT"),
                              ("tasks", "routine", "TEXT"),
                              ("grants", "source", "TEXT DEFAULT 'policy'"),
                              # The estimate is a RELATIVE size, not hours, and the point of
                              # keeping who/what estimated is that the board can then answer
                              # "which model estimates well" — the model on the agent row is
                              # not enough, because agents are cleaned up and a session can
                              # change model. Snapshot both at the moment the number is given.
                              ("tasks", "estimate", "INTEGER"),
                              ("tasks", "estimate_by", "TEXT"),
                              ("tasks", "estimate_model", "TEXT"),
                              ("projects", "ceilings", "TEXT"),
                              ("projects", "wip", "INTEGER"),
                              # Planning (see PLAN_FIELDS). `after` held in the title before
                              # this — "[ETTER T-586 merget]" — where no agent could see it and
                              # nothing stopped the task being picked first. `human` marks work
                              # only the owner can do; agents claimed those and let them orphan.
                              ("tasks", "after", "TEXT"),
                              ("tasks", "human", "INTEGER"),
                              ("tasks", "kind", "TEXT"),
                              ("tasks", "milestone", "TEXT"),
                              ("questions", "cmds", "TEXT"),
                          # 'owner' = the human inside ONE workspace (workspace login).
                          ("agent_tokens", "kind", "TEXT"),
                          # Which LOGIN at the vendor: two Claude accounts are two quotas.
                          ("agents", "account", "TEXT")):

        try:                                # database from before the column existed
            db.execute("ALTER TABLE %s ADD COLUMN %s %s" % (_tbl, _col, _decl))
        except sqlite3.OperationalError:
            pass
    # Reading the log BY TYPE: the cost of a task is folded out of its task.progress events,
    # and both /status and /metrics do it — /metrics under the global lock, where every agent
    # call waits behind it. Measured against the live board's own database: /status 726 ms →
    # 214 ms, /metrics 95 ms → 24 ms.
    #
    # OUT of SCHEMA and into a try, deliberately. An index is an optimisation: the board ran
    # without this one for its whole life and merely scanned more rows. Inside executescript()
    # it was load-bearing instead — the first deploy of it met a `disk I/O error` on the live
    # volume, which I have not been able to reproduce anywhere since (same code against a copy
    # of that database, same securityContext with no writable temp directory, a concurrent
    # writer: all fine), and because the statement sat in the fatal block the board did not
    # start at all. Four restarts, CrashLoopBackOff, the board 503 until it was rolled back.
    # Whatever that I/O error was, the fault worth fixing is that a slower query was allowed
    # to become an outage.
    try:
        db.execute("CREATE INDEX IF NOT EXISTS events_type ON events(type, project, id)")
    except sqlite3.Error as _e:
        # The EXTENDED code, not just "disk I/O error". SQLITE_IOERR is a family — _WRITE,
        # _FSYNC, _SHMOPEN, _GETTEMPPATH and a dozen more — and they have entirely different
        # causes. The plain message is what this failure has offered so far, and it is not
        # enough to act on. sqlite_errorcode/sqlite_errorname are Python 3.11+, hence getattr.
        print("could not create the events(type) index — the board runs, reading the log by "
              "type is slower: %s (%s/%s)" % (
                  _e, getattr(_e, "sqlite_errorname", "?"),
                  getattr(_e, "sqlite_errorcode", "?")), file=sys.stderr, flush=True)

    _cols = {r[1] for r in db.execute("PRAGMA table_info(agents)")}
    if {"rl5_pct", "rl7_pct"} <= _cols:      # T-164: existing database, old columns still there
        for _r in db.execute("SELECT id,rl5_pct,rl5_reset,rl7_pct FROM agents WHERE budget IS NULL "
                             "AND (rl5_pct IS NOT NULL OR rl7_pct IS NOT NULL)").fetchall():
            _ws = ([{"window": "5h", "used_pct": _r["rl5_pct"], "resets_at": _r["rl5_reset"]}]
                   if _r["rl5_pct"] is not None else [])
            if _r["rl7_pct"] is not None:
                _ws.append({"window": "7d", "used_pct": _r["rl7_pct"]})
            db.execute("UPDATE agents SET budget=? WHERE id=?", (json.dumps(_ws), _r["id"]))
    # T-352: the human test stage is gone, and nothing moves a task out of `awaiting_human`
    # any more. These rows are not fresh work: a PR means the task is `in_review`, a
    # worktree/branch with no PR means it was `orphaned` (matches how the reaper and
    # task_claim already treat existing work — see agents_cleanup and task_next). Only a
    # row with neither goes back to `open`. Idempotent: a second boot finds no rows.
    _NOW = "strftime('%Y-%m-%dT%H:%M:%SZ','now')"
    for _r in db.execute("SELECT id, project, pr, branch, worktree FROM tasks "
                         "WHERE status='awaiting_human'").fetchall():
        if _r["pr"]:
            _status = "in_review"
        elif _r["branch"] or _r["worktree"]:
            _status = "orphaned"
        else:
            _status = "open"
        db.execute("UPDATE tasks SET status=?, owner=NULL, lease_until=NULL, updated=%s "
                   "WHERE id=?" % _NOW, (_status, _r["id"]))
        db.execute("UPDATE agents SET current_task=NULL WHERE current_task=?", (_r["id"],))
        db.execute("INSERT INTO events (ts,project,stream,type,actor,body) VALUES (%s,?,?,?,?,?)" % _NOW,
                   (_r["project"] or "_global", "task/" + _r["id"],
                    "task.orphaned" if _status == "orphaned" else "task.released", "board",
                    json.dumps({"note": "human test stage removed (T-352)", "status": _status})))
    db.execute("UPDATE questions SET status='answered', answered_by='board', read=1, answered=%s, "
               "answer='withdrawn: human test stage removed (T-352)' "
               "WHERE kind='test' AND status='open'" % _NOW)
    db.commit()
    return db


# ---------- workspaces ----------------------------------------------------
# A workspace is a DATABASE, not a column: one SQLite file per customer (or private
# area), next to BOARD_DB. Isolation is then structural — a query that forgets to filter
# cannot leak another workspace's tasks, because they are not in the file. "default" is
# BOARD_DB itself, so a board from before workspaces is simply the default workspace.
#
# Who reaches which workspace is the TOKEN's to say:
#   BOARD_HUMAN_TOKEN  admin: every workspace, picked per request (?ws=, X-Board-Workspace,
#                      the board_ws cookie); default when none is named
#   BOARD_TOKEN        the shared agent token: default only
#   bat_ agent token   the workspace whose database holds its hash, nothing else
#   bat_ owner token   the human inside that one workspace (kind='owner')
WS_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")
WS_DIR = os.path.dirname(os.path.abspath(DB_PATH))
DBS = {"default": open_db(DB_PATH)}
CUR_WS, CUR_ADMIN = "default", False


def ws_names():
    names = {f[3:-3] for f in os.listdir(WS_DIR) if f.startswith("ws-") and f.endswith(".db")}
    return ["default"] + sorted(n for n in names if WS_RE.match(n) and n != "default")


def ws_db(name):
    """The open connection for a workspace that EXISTS. Never creates one: a typo in
    ?ws= must be a 404, not a new empty board."""
    if name not in DBS:
        if name not in ws_names():
            raise Err(404, "unknown workspace %s" % name)
        ws_open(name)
    return DBS[name]


def ws_open(name):
    global db
    prev = db                              # open_db moves the global; the caller's stays
    DBS[name] = open_db(os.path.join(WS_DIR, "ws-%s.db" % name))
    db = prev


def use_ws(name, admin=False):
    """Point the global `db` at a workspace. Only ever under LOCK — every handler runs
    under it, so no other thread can see the switch half-way."""
    global db, CUR_WS, CUR_ADMIN
    db, CUR_WS, CUR_ADMIN = ws_db(name), name, admin


def ws_url(url):
    """A link the board sends out (ntfy) names its workspace, or an admin whose browser
    sits in another workspace opens the wrong T-5."""
    if CUR_WS == "default" and len(ws_names()) == 1:
        return url
    return url + ("&" if "?" in url else "?") + "ws=" + CUR_WS


def workspace_create(b):
    if not b.get("_admin"):
        raise Err(403, "creating a workspace requires the admin (BOARD_HUMAN_TOKEN)",
                  needs_human_token=True, action="creating a workspace")
    name = (b.get("name") or "").strip()
    if not WS_RE.match(name):
        raise Err(400, "workspace name must match %s" % WS_RE.pattern)
    if name in ws_names():
        raise Err(409, "workspace %s exists" % name)
    ws_open(name)
    return {"workspace": name}


def in_ws(name, fn):
    """Run fn() against another workspace and come back: the admin page acts on every
    workspace from one request."""
    global db, CUR_WS
    prev = db, CUR_WS
    try:
        db, CUR_WS = ws_db(name), name
        return fn()
    finally:
        db, CUR_WS = prev


def workspace_list(b):
    if b.get("_admin"):
        return {"workspaces": ws_names(), "current": CUR_WS}
    return {"workspaces": [CUR_WS], "current": CUR_WS}


class Err(Exception):
    def __init__(self, code, msg, **extra):
        self.code, self.body = code, dict(error=msg, **extra)


def now():
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def ts(s):
    if not s:
        return None
    return datetime.fromisoformat(s.replace("Z", "+00:00"))



def parse_interval(s):
    if not s: return None
    s = s.strip().lower()
    try:
        if s.endswith("w"): return timedelta(days=float(s[:-1])*7)
        elif s.endswith("d"): return timedelta(days=float(s[:-1]))
        elif s.endswith("h"): return timedelta(hours=float(s[:-1]))
        elif s.endswith("m"): return timedelta(minutes=float(s[:-1]))
    except (ValueError, TypeError):
        pass
    return None


def mins_since(s):
    return 1e9 if not s else (datetime.now(timezone.utc) - ts(s)).total_seconds() / 60


def plus(minutes):
    return (datetime.now(timezone.utc) + timedelta(minutes=minutes)).replace(
        microsecond=0).isoformat().replace("+00:00", "Z")


def num(v):
    """v as float, or None. One place to answer "is this a reading at all"."""
    try:
        return None if v is None or isinstance(v, bool) else float(v)
    except (TypeError, ValueError):
        return None


def jl(s, default=None):
    try:
        return json.loads(s) if s else (default if default is not None else [])
    except (TypeError, ValueError):
        return default if default is not None else []


def pr_num(pr):
    """The PR number alone, from a URL, 'web#201' or a bare number. Never a full URL."""
    if not pr:
        return None
    s = str(pr).rstrip("/")
    if s.startswith("http") or "/" in s:
        s = s.rsplit("/", 1)[-1]
    elif "#" in s:
        s = s.rsplit("#", 1)[-1]
    return s or None


def pr_html(pr):
    n = pr_num(pr)
    if not n:
        return "—"
    label = "#" + n
    if str(pr).startswith("http"):
        return "<a href='%s'>%s</a>" % (escape(pr), escape(label))
    return escape(label)


def ev(project_, stream, type_, actor, **body):
    db.execute("INSERT INTO events (ts,project,stream,type,actor,body) VALUES (?,?,?,?,?,?)",
               (now(), project_ or "_global", stream, type_, actor, json.dumps(body)))


def policy():
    try:
        with open(POLICY) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def budget(project):
    """How much of the quota the agents may spend. The human's decision, like `phase`:
    without `budget` in the policy every ceiling is 0 — no default that is more
    permissive than stopping.

    `ceilings` is per WINDOW NAME, not per Anthropic window: {"5h": 85, "7d": 60}. A
    harness with different windows (or none) is configured without a code change.
    `fallback` applies to those that do not report quota at all (T-164).

    But "the ceiling is set to 0" and "the line is missing" must be told apart: 0 stops
    every single agent in every single project, and if that happens because the line was
    never added to board-policy.json, it must say so in plain words — not look like an
    ordinary quota stop.

    The live board-policy.json is hand-edited on the host and is NEVER deployed (see
    k8s/board.yaml). That is why the old `rl7_ceiling` shape is translated here, at the
    edge: otherwise this change would have made the ceiling unknown to the whole fleet
    the moment it rolled out.
    """
    p = policy().get("budget", {})
    p = p.get(project, p.get("*", {}))
    c = p.get("ceilings")
    if c is None and p.get("rl7_ceiling") is not None:
        c = {"7d": p["rl7_ceiling"], "5h": p.get("rl5_ceiling", 85)}
    # The owner's own setting, made on the board, beats the file — PER WINDOW, merged
    # over it, never instead of it. Each gauge on /status is its own form carrying one
    # `ceiling.<window>`, so dragging one handle posts one window: replacing the whole
    # dict meant that raising 5h from a phone deleted the 7d ceiling and stopped every
    # agent in the project, with a note pointing at a YAML file that already had the
    # value. That is the precise gesture this feature exists for.
    #
    # `source` travels with the numbers so the gauges can say which one they are drawing —
    # an override that looks identical to the policy is how you spend an hour editing the
    # ConfigMap wondering why nothing moves — and `overridden` names the windows the owner
    # has taken over, because "set here" for the project as a whole would be a lie about
    # the rest of them.
    own = ceilings_override(project)
    merged = dict(c or {}, **own)
    if not merged:
        return {"ceilings": {}, "fallback": p.get("fallback", {}), "ceilings_missing": True,
                "source": "none", "overridden": [],
                "note": "No ceiling is set for %s, so every agent here stops. Set one on "
                        "the board (the gauges under the fleet), or add "
                        "budget.%s.ceilings to board-policy.json." % (project, project)}
    return {"ceilings": merged, "fallback": p.get("fallback", {}),
            "source": "board" if own else "policy", "overridden": sorted(own)}


def ceilings_override(project):
    """The ceilings the owner set on the board itself, or {} when they set none."""
    r = db.execute("SELECT ceilings FROM projects WHERE name=?", (project,)).fetchone()
    raw = jl(r["ceilings"], {}) if r else {}
    if not isinstance(raw, dict):
        return {}
    return {win_name(k): v for k, v in raw.items() if num(v) is not None}


WIN_UNIT = {"m": 1, "h": 60, "d": 1440, "w": 10080}


def win_name(name):
    return str(name).strip().lower()


def window_minutes(name):
    """"5h" → 300. The window name IS the length of the window, and the length is the
    filter the reading is remembered within (T-192). An unknown shape is remembered for
    seven days: too long is safe, too short is a silent quota blackout."""
    return known_minutes(name) or 7 * 24 * 60


def known_minutes(name):
    """Window length when the name states it ("5h" → 300), else None."""
    m = re.fullmatch(r"(\d+)\s*([mhdw])", win_name(name))
    return int(m.group(1)) * WIN_UNIT[m.group(2)] if m else None


def windows_of(a):
    """The agent's declared windows as {name: used_percent}. Empty = "do not know", and
    that is a valid, honest value. Accepts both a database row (JSON text) and a parsed
    dict."""
    raw = a.get("budget") if isinstance(a, dict) else a["budget"]
    out = {}
    for w in (raw if isinstance(raw, list) else jl(raw)):
        pct = num(w.get("used_pct")) if isinstance(w, dict) else None
        if pct is not None and w.get("window") is not None:
            # the name is the key the max is taken per, and "5H" and "5h" are one window
            out[win_name(w["window"])] = max(out.get(win_name(w["window"]), 0.0), pct)
    return out


def resets_of(a):
    """{name: minutes until reset} for the agent's windows that report `resets_at` (ISO
    text or epoch seconds — the statusline passes on whatever the harness gives)."""
    raw = a.get("budget") if isinstance(a, dict) else a["budget"]
    out = {}
    for w in (raw if isinstance(raw, list) else jl(raw)):
        if not isinstance(w, dict) or w.get("window") is None or w.get("resets_at") in (None, ""):
            continue
        t = reset_time(w["resets_at"])
        left = (t - datetime.now(timezone.utc)).total_seconds() / 60 if t else None
        # A reset already past is a stale reading from the previous cycle: no ramp.
        if left is not None and left > 0:
            out[win_name(w["window"])] = left
    return out


def reset_time(r):
    """`resets_at` (ISO text or epoch seconds) as an aware UTC datetime, or None when it is
    not a usable time. Naive ISO is read as UTC. Never raises: one bad heartbeat must not
    break /status or the stop rules for the fleet."""
    try:
        t = (datetime.fromtimestamp(num(r), timezone.utc) if num(r) is not None
             else ts(str(r)))
        if t is None:
            return None
        return t.replace(tzinfo=timezone.utc) if t.tzinfo is None else t.astimezone(timezone.utc)
    except (ValueError, TypeError, OverflowError, OSError):
        return None


def effective_ceilings(a, ceilings):
    """«Use up the quota before reset» (T-428, assumes Q-249 default): over the last 25 %
    of a window's length before `resets_at` the ceiling rises linearly to 100 — quota left
    unspent at reset is lost anyway. A window with no `resets_at` keeps its fixed ceiling."""
    left = resets_of(a)
    out = {}
    for name, ceil in ceilings.items():
        c = float(ceil)
        if name in left and known_minutes(name):     # unknown length → no ramp
            progress = min(1.0, max(0.0, 1 - left[name] / (0.25 * known_minutes(name))))
            c += (100 - c) * progress
        out[name] = round(c, 1)
    return out


ACCOUNT_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")


def acct_key(a):
    """Whose quota an agent burns: its account when it names one (BOARD_ACCOUNT), the
    harness otherwise — which is exactly what an agent from before accounts meant."""
    return a["account"] or a["harness"] or "claude-code"


def quota_max(harness="claude-code"):
    """Quota is per account, not per session: two `/next` sessions on different machines
    or in different projects share the same windows. The stop rules must therefore read
    the HIGHEST number per WINDOW NAME across all agents in all projects (DESIGN.md §11).

    And the reading must be REMEMBERED after the agent is gone. A "currently alive"
    filter produces a loop in exactly the case the mechanism exists for: every agent hits
    the ceiling, every agent calls `board finished`, the MAX goes empty — and the next
    start believes the quota is free and burns it again. The window's own length is the
    filter, and status does not count: a finished agent's last reading is still true
    until the window has rolled (T-192).

    But "per account" means per HARNESS account. A grok or codex agent does not share
    Anthropic's windows with the Claude agents, and taking the MAX across them let a
    foreign (or a test registration's) reading stop the entire Claude fleet for up to
    seven days, with no self-correction. Window names can collide too: "7d" does not mean
    the same thing at two vendors.

    And the same holds one level down: two Claude LOGINS are two quotas. `harness` is
    therefore the account key (acct_key) — the account name when the agent has one."""
    out = {}
    for a in db.execute("SELECT budget, last_seen, harness FROM agents "
                        "WHERE budget IS NOT NULL AND COALESCE(account, harness)=?", (harness,)):
        for name, pct in windows_of(a).items():
            if mins_since(a["last_seen"]) <= window_minutes(name):
                out[name] = max(out.get(name, 0.0), pct)
    return out


def accounts(project):
    """Every account the board has a live reading for, and whether it is over this
    project's ceilings — what `next-run --auto` picks the next login from when the one in
    use has run dry. The fixed ceilings, not the ramp: the ramp belongs to one agent's
    reset time, and a fresh session has none yet."""
    ceil = {win_name(k): v for k, v in budget(project)["ceilings"].items()} if project else {}
    keys = sorted({r[0] for r in db.execute(
        "SELECT DISTINCT COALESCE(account, harness) FROM agents WHERE budget IS NOT NULL") if r[0]})
    out = {}
    for k in keys:
        w = quota_max(k)
        over = ["%s %g%% ≥ %g%%" % (n, pct, ceil[n]) for n, pct in sorted(w.items())
                if n in ceil and pct >= float(ceil[n])]
        out[k] = {"windows": w, "stop": "; ".join(over) or None}
    return {"accounts": out}


def agent_stop(a, project):
    """Should THIS agent stop? A reason, or None. Works for 0, 1 or N windows.

    Only the windows the agent itself declares count. The value measured is the highest
    reading of the same window name across all agents — quota is per account — but a
    window name the agent does not have is not the agent's problem. Otherwise one unknown
    window name from one agent in one project (the conformance suite sends one itself)
    would stop every single agent in all OTHER projects, which lack that name in their
    ceilings (T-164).

    If the agent reports nothing, the answer is still not "run freely": then the fallback
    ceiling applies, counted in something the agent actually can count. Coarse, but
    honest."""
    # Same harness as the agent itself: quota is per vendor account, not per machine.
    b, acct = budget(project), quota_max(acct_key(a))
    ceilings = {win_name(k): v for k, v in b["ceilings"].items()}
    # The ramp uses this agent's own resets_at against the account-wide max: same account
    # means same reset time, and a missing/past resets_at falls back to the fixed ceiling.
    mine, eff = windows_of(a), effective_ceilings(a, ceilings)
    for name in sorted(mine):
        pct = max(mine[name], acct.get(name, 0.0))
        ceil = eff.get(name)
        if ceil is None:
            return ("window %s has no ceiling in the policy — set budget.%s.ceilings.%s"
                    % (name, project, name))
        if pct >= ceil:
            return "%s: %g%% used of the %g%% ceiling (per account, all sessions)" % (name, pct, ceil)
    if mine:
        return None
    # `reports-quota` is self-declared (§3.7) and is set by `board probe` only when the
    # statusline hook actually exists. If the agent says it DOES report, but the reading
    # has not landed yet (pod just restarted, or the agent is inside a long subagent with
    # no statusline render), the answer is "do not know yet" — not "cannot count".
    # Stopping there would have ended the night run with a reason that is untrue.
    if "reports-quota" in jl(a["capabilities"]):
        return None
    mx = b["fallback"].get("max_tasks")
    if mx is None:
        return ("the agent reports no quota and the project has no fallback ceiling — "
                "set budget.%s.fallback.max_tasks" % project)
    n = db.execute("SELECT COUNT(*) c FROM events WHERE type='task.claimed' AND actor=? "
                   "AND ts>=?", (a["id"], a["registered"] or "")).fetchone()["c"]
    return ("fallback: %d of %s tasks used in this session (the agent reports no "
            "quota)" % (n, mx)) if n >= int(mx) else None


def grants_for(harness, host, project):
    p = policy().get("grants", {}).get(project, {})
    out = set()
    for key in ("*", "%s@*" % harness, "%s@%s" % (harness, host)):
        out |= set(p.get(key, []))
    return sorted(out)


def next_id(prefix, table):
    row = db.execute("SELECT COALESCE(MAX(CAST(SUBSTR(id,%d) AS INTEGER)),0)+1 n FROM %s"
                     % (len(prefix) + 1, table)).fetchone()
    return "%s%d" % (prefix, row["n"])


def ntfy(title, message, click=""):
    """Push to the human. Called under the lock, so the network call itself has to go
    into a thread — otherwise a slow ntfy holds the whole board for 3 s per question.

    http.client encodes headers as latin-1, and every single title here starts with an
    emoji. The Title header therefore raised UnicodeEncodeError inside the thread, and
    the push never left the process — for a full day, invisibly, because the call
    swallowed everything. The header is trimmed to ascii; the full title with the emoji
    goes in the body, which is UTF-8 and works against any HTTP receiver. Still never
    fails the board, but says so on stderr.

    Retries transient errors (DNS/URLError, timeout, 5xx HTTPError) up to 3 attempts with
    short backoff (0.1s, 0.2s). Non-transient 4xx errors are not retried. Tracks failures
    since last success in ntfy_failures_since_success."""
    if not NTFY_URL:
        return None
    click = ws_url(click) if click else click
    if CUR_WS != "default":
        title = "[%s] %s" % (CUR_WS, title)

    def send():
        global ntfy_failures_since_success
        head = title.encode("ascii", "ignore").decode().strip() or "board"
        body = message if head == title else "%s\n%s" % (title, message)
        backoffs = [0.1, 0.2]
        max_attempts = 3
        last_exc = None
        for attempt in range(max_attempts):
            req = urllib.request.Request(NTFY_URL, data=body.encode(),
                                         headers={"Title": head, "Click": click} if click
                                         else {"Title": head})
            if NTFY_AUTH:
                req.add_header("Authorization", NTFY_AUTH)
            try:
                urllib.request.urlopen(req, timeout=3).close()
                with NTFY_LOCK:
                    ntfy_failures_since_success = 0
                return
            except urllib.error.HTTPError as e:
                last_exc = e
                # Do NOT retry on 4xx client errors (400 <= code < 500)
                if 400 <= e.code < 500:
                    break
                if attempt < len(backoffs):
                    time.sleep(backoffs[attempt])
            except (urllib.error.URLError, TimeoutError, OSError) as e:
                last_exc = e
                if attempt < len(backoffs):
                    time.sleep(backoffs[attempt])
            except Exception as e:
                last_exc = e
                break

        with NTFY_LOCK:
            ntfy_failures_since_success += 1
        print("ntfy failed (%s: %s) — title %r" % (type(last_exc).__name__, last_exc, title),
              file=sys.stderr, flush=True)

    t = threading.Thread(target=send, daemon=True)
    t.start()
    return t


# ---------- agents --------------------------------------------------------

def agent(aid, alive_only=False):
    a = db.execute("SELECT * FROM agents WHERE id=?", (aid,)).fetchone()
    if not a:
        raise Err(404, "unknown agent %s" % aid)
    if alive_only and status_of(a) != "alive":
        raise Err(409, "agent %s is %s" % (aid, status_of(a)))
    return a


def status_of(a):
    """`stalled` = the process is alive, but the lease on the task has expired. The
    heartbeat does not renew the lease (Q-107), so this catches the one that has sat
    without progress for longer than LEASE_MIN (default 5 h). Visible in status, never
    `alive` for task.next or the role ranking. The reaper orphans the task on the next
    tick."""
    if a["status"] == "finished":
        return "finished"
    m = mins_since(a["last_seen"])
    if m >= STALE_MIN:
        return "stale" if m < DEAD_MIN else "dead"
    if a["current_task"]:
        t = db.execute("SELECT lease_until FROM tasks WHERE id=? AND owner=?",
                       (a["current_task"], a["id"])).fetchone()
        if t and t["lease_until"] and mins_since(t["lease_until"]) > 0:
            return "stalled"
    return "alive"


def silent_min(a):
    """Minutes since the last task.claimed/task.progress event on the task this agent
    currently owns. None when it owns no task, or the task is not `claimed` — silence is
    only measurable, and only a concern, while the agent is actually meant to be working
    it. `blocked`/`awaiting_human` are documented waits (task_blocked/human.test_requested
    never clear current_task, so without this check a blocked agent reads as gone quiet);
    `in_review`/`merging`/`done`/`archived` have moved past the agent's own coding.
    Q-107: purely informational, the reaper never reads this."""
    tid = a["current_task"]
    if not tid:
        return None
    t = db.execute("SELECT project, status FROM tasks WHERE id=?", (tid,)).fetchone()
    if not t or t["status"] != "claimed":
        return None
    # project=? lets this hit the events_stream(project, stream, id) index instead of a
    # full table scan per agent per /status render.
    r = db.execute(
        "SELECT MAX(ts) m FROM events WHERE project=? AND stream=? "
        "AND type IN ('task.claimed','task.progress')",
        (t["project"], "task/" + tid)).fetchone()
    return int(mins_since(r["m"])) if r and r["m"] else None


def caps(a):
    return set(jl(a["capabilities"]))


def agent_grants(aid, project):
    return {r["grant_name"] for r in db.execute(
        "SELECT grant_name FROM grants WHERE agent=? AND project=?", (aid, project))}


def agent_grants_get(aid, q):
    a = agent(aid)
    project = q.get("project", [None])[0] or a["current_project"]
    return {"id": aid, "project": project, "grants": sorted(agent_grants(aid, project))}


def agent_grant_add(aid, b):
    b = b or {}
    human_only(b, "granting permissions")
    a = agent(aid)
    project = b.get("project") or a["current_project"]
    ensure_project(project)
    raw = b.get("grant") or b.get("grants")
    if not raw:
        raise Err(400, "grant is required")
    if isinstance(raw, str):
        to_add = [x.strip() for x in raw.split(",") if x.strip()]
    elif isinstance(raw, list):
        to_add = [str(x).strip() for x in raw if str(x).strip()]
    else:
        to_add = [str(raw).strip()]
    if not to_add:
        raise Err(400, "grant is required")
    for g in to_add:
        db.execute(
            "INSERT INTO grants (agent, project, grant_name, source) VALUES (?, ?, ?, 'human') "
            "ON CONFLICT(agent, project, grant_name) DO UPDATE SET source='human'",
            (aid, project, g)
        )
        ev(project, "agent/" + aid, "agent.granted", HUMAN, grant=g, project=project)
    return {"id": aid, "project": project, "grants": sorted(agent_grants(aid, project))}


def agent_grant_del(aid, grant, b, q):
    human_only(b or {}, "revoking permissions")
    if not grant:
        raise Err(400, "grant is required")
    a = agent(aid)
    project = (b or {}).get("project") or q.get("project", [None])[0] or a["current_project"]
    ensure_project(project)
    db.execute("DELETE FROM grants WHERE agent=? AND project=? AND grant_name=?", (aid, project, grant))
    ev(project, "agent/" + aid, "agent.revoked", HUMAN, grant=grant, project=project)
    return {"id": aid, "project": project, "grants": sorted(agent_grants(aid, project))}


def token_hash(tok):
    return hashlib.sha256(tok.encode()).hexdigest()


def token_issue(b):
    """T-858: a token bound to the identities `pattern` matches (glob over harness@host)."""
    human_only(b, "issuing an agent token")
    # kind=owner: the human's login for THIS workspace — the browser at a customer, or a
    # demo that must not show the private projects. Issued into the current workspace.
    kind = b.get("kind") or "agent"
    if kind not in ("agent", "owner"):
        raise Err(400, "kind must be agent or owner")
    pattern = "*" if kind == "owner" else (b.get("pattern") or "").strip()
    if kind == "agent" and "@" not in pattern:
        raise Err(400, "pattern must be harness@host (glob), e.g. codex@build-*")
    tok = "bat_" + secrets.token_urlsafe(32)
    tid = next_id("AT-", "agent_tokens")
    db.execute("INSERT INTO agent_tokens (id,hash,pattern,note,created,kind) VALUES (?,?,?,?,?,?)",
               (tid, token_hash(tok), pattern, b.get("note"), now(), kind))
    return {"id": tid, "token": tok, "pattern": pattern, "kind": kind, "note": b.get("note"),
            "workspace": CUR_WS}


def token_list(b):
    human_only(b, "listing agent tokens")
    return {"tokens": [dict(r) for r in db.execute(
        "SELECT id, pattern, kind, note, created, revoked FROM agent_tokens ORDER BY created")]}


def token_revoke(tid, b):
    human_only(b, "revoking an agent token")
    if not db.execute("SELECT 1 FROM agent_tokens WHERE id=?", (tid,)).fetchone():
        raise Err(404, "unknown token %s" % tid)
    db.execute("UPDATE agent_tokens SET revoked=COALESCE(revoked, ?) WHERE id=?", (now(), tid))
    return dict(db.execute("SELECT id, pattern, note, created, revoked FROM agent_tokens WHERE id=?",
                           (tid,)).fetchone())


def token_identity_check(pattern, method, path, b, q):
    """A per-agent token acts only as identities its pattern matches — on register (the
    harness@host it registers as, and the agent a reused session points at) AND on every
    call that names an agent, so it cannot borrow another agent's id after the fact."""
    def bad(who):
        raise Err(403, "this token is bound to %s and cannot act as %s" % (pattern, who))

    def check_agent(aid):
        row = db.execute("SELECT harness, host FROM agents WHERE id=?", (aid,)).fetchone()
        if not row or not fnmatch.fnmatchcase("%s@%s" % (row["harness"], row["host"]), pattern):
            bad(aid)

    # agents cleanup orphans OTHER agents' tasks, tasks cleanup archives across projects —
    # fleet maintenance, not this agent's (T-862).
    m = re.match("^(%s)?/(agents|tasks)/cleanup$" % re.escape(API), path)
    if m:
        bad("the fleet (%s cleanup)" % m.group(2))
    b = b if isinstance(b, dict) else {}
    ids = {x for x in (b.get("agent"), b.get("by"), q.get("agent", [None])[0], q.get("by", [None])[0])
           if isinstance(x, str)}
    if method == "POST" and path == API + "/agents":
        ident = "%s@%s" % (b.get("harness", "unknown"), b.get("host", "unknown"))
        if not fnmatch.fnmatchcase(ident, pattern):
            bad(ident)
        old = db.execute("SELECT id FROM agents WHERE session=?", (b["session"],)).fetchone() \
            if b.get("session") else None
        if old:
            ids.add(old["id"])
    m = re.match("^" + API + r"/agents/([^/]+)/", path)
    if m:
        ids.add(m.group(1))
    # HUMAN is not exempt: it is no agent row, so naming it is a 403 — a per-agent token
    # must not forge the owner's authorship or slip past owner guards as the human.
    for a in ids - {""}:
        check_agent(a)


def same_project(a, project):
    """§3.2: an agent cannot touch another project's tasks by accident."""
    if project and a["current_project"] and project != a["current_project"]:
        raise Err(403, "the agent is in %s, not %s" % (a["current_project"], project))


def register(b):
    harness, host = b.get("harness", "unknown"), b.get("host", "unknown")
    project, session = b.get("project"), b.get("session")
    if not project:
        raise Err(400, "project is missing")
    account = b.get("account") or None
    if account is not None and not (isinstance(account, str) and ACCOUNT_RE.match(account)):
        raise Err(400, "account must match %s" % ACCOUNT_RE.pattern)
    old = db.execute("SELECT * FROM agents WHERE session=?", (session,)).fetchone() if session else None
    aid = old["id"] if old else "%s-%s-%s" % (
        {"claude-code": "cc", "codex": "cx", "grok": "gk", "antigravity": "ag"}.get(harness, harness[:2]),
        host, secrets.token_hex(2))
    db.execute("""INSERT INTO agents (id,harness,host,model,session,current_project,capabilities,
                    preference,last_seen,status,registered,account) VALUES (?,?,?,?,?,?,?,?,?,'alive',?,?)
                  ON CONFLICT(id) DO UPDATE SET harness=excluded.harness, host=excluded.host,
                    account=excluded.account,
                    model=COALESCE(excluded.model, agents.model),
                    current_project=excluded.current_project,
                    capabilities=CASE WHEN excluded.capabilities='[]' THEN agents.capabilities
                                 ELSE excluded.capabilities END,
                    last_seen=excluded.last_seen, status='alive'""",
               (aid, harness, host, b.get("model"), session, project,
                json.dumps(b.get("capabilities", [])), b.get("preference"), now(), now(), account))
    ensure_project(project)
    db.execute("DELETE FROM grants WHERE agent=? AND project=? AND (source='policy' OR source IS NULL)", (aid, project))
    g = grants_for(harness, host, project)
    db.executemany("INSERT OR IGNORE INTO grants (agent, project, grant_name, source) VALUES (?,?,?,'policy')", [(aid, project, x) for x in g])
    all_g = sorted(agent_grants(aid, project))
    ev(project, "agent/" + aid, "agent.registered", aid, harness=harness, host=host,
       model=b.get("model"), capabilities=b.get("capabilities", []), grants=all_g)
    return {"id": aid, "grants": all_g, "project": project}


def ensure_project(name, phase=None, goal=None, manifest=None, host=None, path=None, actor=HUMAN,
                   human=False):
    if phase and phase not in PHASES:
        raise Err(400, "unknown phase %r (%s)" % (phase, "|".join(PHASES)))
    if isinstance(manifest, str) and manifest:
        try:
            manifest = json.loads(manifest)
        except ValueError:
            raise Err(400, "manifest is not valid JSON")
    if manifest not in (None, "") and not isinstance(manifest, dict):
        raise Err(400, "manifest must be a JSON object")
    if manifest:
        rt = manifest.get("routines", {})
        if not isinstance(rt, dict) or not all(isinstance(v, dict) for v in rt.values()):
            raise Err(400, "manifest.routines must be an object of objects")
    row = db.execute("SELECT * FROM projects WHERE name=?", (name,)).fetchone()
    if row and not human:
        # T-867: on an EXISTING project, the phase (merge gate, prod deploy) and the forge
        # block (where agents clone from) are the owner's. `bin/board` mirrors project.yaml
        # on every start, so the same phase / same forge is a no-op and must pass.
        if phase and phase != row["phase"]:
            raise Err(403, "project %s is in phase %s; only the human moves it to %s — the "
                           "phase control on /status, or POST /projects/%s/phase with "
                           "BOARD_HUMAN_TOKEN" % (name, row["phase"], phase, name),
                      needs_human_token=True, action="changing the phase")
        if manifest:
            old = jl(row["manifest"], {}) if row["manifest"] else {}
            new = manifest
            # `forge: {}` (manifest.py's default) is the same as no forge block.
            if (((old.get("forge") if isinstance(old, dict) else None) or None)
                    != ((new.get("forge") if isinstance(new, dict) else None) or None)):
                raise Err(403, "the manifest changes the forge block of project %s (where "
                               "agents clone from); only the human may — `board project "
                               "sync` with BOARD_HUMAN_TOKEN" % name,
                          needs_human_token=True, action="changing the forge")
    if not row:
        db.execute("INSERT INTO projects (name,phase,updated) VALUES (?,?,?)",
                   (name, phase or "build", now()))
        ev(name, "project", "project.phase_set", "board", phase=phase or "build")
        row = db.execute("SELECT * FROM projects WHERE name=?", (name,)).fetchone()
    if phase and phase != row["phase"]:
        db.execute("UPDATE projects SET phase=?, updated=? WHERE name=?", (phase, now(), name))
        ev(name, "project", "project.phase_set", actor, phase=phase)
    if manifest:
        m_dict = manifest
        routines = m_dict.get("routines", {})
        existing = db.execute("SELECT name FROM routines WHERE project=?", (name,)).fetchall()
        for row in existing:
            if row["name"] not in routines:
                db.execute("DELETE FROM routines WHERE project=? AND name=?", (name, row["name"]))
        for r_id, r_def in routines.items():
            title = r_def.get("title", "")
            spec = r_def.get("spec", r_def.get("description", ""))
            interval = r_def.get("interval", "")
            deadline = r_def.get("deadline", "")
            repo = r_def.get("repo", "")
            priority = int(r_def.get("priority", 50))
            role = r_def.get("role", "")
            
            exists = db.execute("SELECT name, last_run, next_due FROM routines WHERE project=? AND name=?", (name, r_id)).fetchone()
            if exists:
                db.execute("UPDATE routines SET title=?, spec=?, interval=?, deadline=?, repo=?, priority=?, role=? WHERE project=? AND name=?",
                           (title, spec, interval, deadline, repo, priority, role, name, r_id))
            else:
                db.execute("INSERT INTO routines (project, name, title, spec, interval, deadline, repo, priority, role, status) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                           (name, r_id, title, spec, interval, deadline, repo, priority, role, "open"))

    if goal or manifest:
        db.execute("UPDATE projects SET goal=COALESCE(?,goal), manifest=COALESCE(?,manifest),"
                   " manifest_host=COALESCE(?,manifest_host), manifest_path=COALESCE(?,manifest_path),"
                   " updated=? WHERE name=?",
                   (goal, json.dumps(manifest) if manifest else None, host, path, now(), name))
                   

    return db.execute("SELECT * FROM projects WHERE name=?", (name,)).fetchone()


def repo_info(manifest, repo, project):
    """T-861: where a task's code lives, derived from the manifest already on the project
    row (no new table). `forge: {kind: github|forgejo|gitlab, url, org}` gives
    <url>/<org>/<repo>; `forge.repos: {<repo>: "<path>" | {path, default_branch}}` overrides
    per repo, `forge.default_branch` (default main) for the rest. None when the manifest
    does not say enough OR is malformed — any agent can post a manifest, so this never
    raises (a 500 here would break task show for the whole project). Userinfo in the url
    is dropped; org/path/branch are restricted to a safe charset (they end up in a
    `git clone` argument). No credentials: clone_url is the plain URL."""
    try:
        forge = manifest.get("forge") if isinstance(manifest, dict) else None
        if not isinstance(forge, dict):
            return None
        kind = forge.get("kind")
        u = urllib.parse.urlsplit(str(forge.get("url") or "").strip())
        host, port = u.hostname, u.port
        if (kind not in ("github", "forgejo", "gitlab") or u.scheme not in ("http", "https")
                or not host or not re.fullmatch(r"[A-Za-z0-9.-]+", host)):
            return None
        base = "%s://%s%s" % (u.scheme, host, ":%d" % port if port else "")
        mrepos = manifest.get("repos")
        if repo in (None, "", "."):
            # several repos and none named: do not invent a URL for the project name
            if isinstance(mrepos, list) and mrepos not in ([], ["."]):
                return None
            name = project
        else:
            name = repo
        repos = forge.get("repos")
        ov = repos.get(name) if isinstance(repos, dict) else None
        ov = {"path": ov} if isinstance(ov, str) else ov if isinstance(ov, dict) else {}
        org = forge.get("org")
        path = ov.get("path") or (isinstance(org, str) and org and "%s/%s" % (org, name))
        safe = lambda x: (isinstance(x, str) and re.fullmatch(r"[A-Za-z0-9_./-]+", x)
                          and ".." not in x and not any(p.startswith("-") for p in x.split("/")))
        if not safe(path):
            return None
        br = ov.get("default_branch") or forge.get("default_branch") or "main"
        web = "%s/%s" % (base, path)
        info = {"forge_kind": kind, "web_url": web, "clone_url": web + ".git",
                "default_branch": br if safe(br) else "main"}
        sp = forge.get("ssh_port")
        if sp:
            if isinstance(sp, int) and not isinstance(sp, bool) and 1 <= sp <= 65535:
                info["ssh_url"] = "ssh://git@%s:%d/%s.git" % (host, sp, path)
        else:
            info["ssh_url"] = "git@%s:%s.git" % (host, path)
        return info
    except (ValueError, TypeError, AttributeError):
        return None


def project_repos(manifest, project):
    """repo_info for every repo the manifest lists (for /status); repos that give none are left out."""
    rl = manifest.get("repos") if isinstance(manifest, dict) else None
    rl = rl if isinstance(rl, list) and rl else ["."]
    return [dict(i, repo=r) for r in rl if isinstance(r, str) for i in [repo_info(manifest, r, project)] if i]


def check_repo(project, repo):
    """A `--repo` that does not exist in the manifest is a silent error at creation time
    that only blows up several steps later, in a different agent: `board task worktree`
    and `cleanup` compute `$ROOT/$repo`, and a task with repo="next" in a project with
    `repos: ['.']` produced `<root>/next/next` — no such directory (T-201).

    Valid is what the manifest says: "", ".", the project name (the board stores project
    names, not manifest repos — same rule as worktree_path/repo_dir), or a name in
    `repos`. If the project has not mirrored any manifest there is nothing to validate
    against, and then we let it through: refusing would lock out a project before its
    first `board register`. That hole is real — the SKILL's free-text mode runs
    `task create` BEFORE `register` — but it only restores today's behaviour (a clear
    `die` in `board task worktree`), and the alternative is to refuse the very first
    task in a new project."""
    if repo in (None, "", ".", project):
        return
    row = db.execute("SELECT manifest FROM projects WHERE name=?", (project,)).fetchone()
    repos = (jl(row["manifest"], {}) if row and row["manifest"] else {}).get("repos")
    if not isinstance(repos, list) or not repos:
        return
    if repo not in repos:
        raise Err(400, "unknown repo %r in %s — the manifest knows: %s" % (
            repo, project, ", ".join(str(r) for r in repos)))


def phase_of(project):
    row = db.execute("SELECT phase FROM projects WHERE name=?", (project,)).fetchone()
    return row["phase"] if row else "build"


def budget_in(b):
    """The quota report from a heartbeat, normalized to a window list. No report = None
    (keep the previous one); empty list = "I do not know", a valid and honest value.

    rl5_*/rl7_* is the old, Claude-shaped report. It is translated here, at the edge, so
    that a statusline hook that has not been updated yet does not cause a silent quota
    blackout."""
    if b.get("budget") is not None and not isinstance(b["budget"], list):
        raise Err(400, "budget must be a list of windows, not %s" % type(b["budget"]).__name__)
    if isinstance(b.get("budget"), list):
        ws = [w for w in b["budget"] if isinstance(w, dict) and num(w.get("used_pct")) is not None]
        for w in ws:                    # garbage resets_at is dropped here, not stored
            if w.get("resets_at") not in (None, "") and reset_time(w["resets_at"]) is None:
                del w["resets_at"]
        # A list that SHRINKS to empty is not the same as an empty list: the statusline
        # hook sends {window:"5h", used_pct:null} every time `rate_limits` is missing from
        # the payload (API key, Bedrock, or a miss). If we wrote that, an agent that just
        # reported 91% would look like a harness without quota introspection — and be
        # stopped for the wrong reason, or let loose. No reading = keep the previous one.
        return json.dumps(ws) if ws or not b["budget"] else None
    ws = []
    if b.get("rl5_pct") is not None:
        ws.append({"window": "5h", "used_pct": b["rl5_pct"], "resets_at": b.get("rl5_reset")})
    if b.get("rl7_pct") is not None:
        ws.append({"window": "7d", "used_pct": b["rl7_pct"]})
    return json.dumps(ws) if ws else None


def heartbeat(aid, b):
    a = agent(aid)
    db.execute("""UPDATE agents SET last_seen=?, status=CASE WHEN status='finished' THEN 'finished'
                  ELSE 'alive' END, ctx_pct=COALESCE(?,ctx_pct), budget=COALESCE(?,budget),
                  model=COALESCE(?,model) WHERE id=?""",
               (now(), b.get("ctx_pct"), budget_in(b), b.get("model"), aid))
    # The heartbeat proves the process is alive, not that the work is progressing (Q-107).
    bi = budget_in(b)
    ev(a["current_project"], "agent/" + aid, "agent.heartbeat", aid,
       **({"ctx_pct": b["ctx_pct"]} if b.get("ctx_pct") is not None else {}),
       **({"budget": jl(bi)} if bi is not None else {}))
    return {"ok": True, "task": a["current_task"]}


def finished(aid, b):
    a = agent(aid)
    for t in db.execute("SELECT id FROM tasks WHERE owner=? AND status IN ('claimed','in_review')", (aid,)):
        release(t["id"], aid, {"note": "agent finished: " + (b.get("reason") or "")})
    db.execute("UPDATE agents SET status='finished', current_task=NULL WHERE id=?", (aid,))
    db.execute("DELETE FROM roles WHERE agent=?", (aid,))
    ev(a["current_project"], "agent/" + aid, "agent.finished", aid, reason=b.get("reason"))
    # An agent that stands down must not do it silently — UNLESS the reason is one of the
    # routine, expected exits: no reason at all (skill/SKILL.md:71 calls `board finished`
    # bare on queue-empty — the bug this replaces compared against the literal string
    # "queue empty", which no real caller ever sent), "queue empty" said explicitly
    # (skill/SKILL.md:71 now says so), or "session end" (hooks/session-end.sh's
    # SessionEnd hook, which fires on every clean exit on top of whatever explicit call
    # already happened, and carries no diagnostic content of its own). A fleet running
    # overnight ends every session one of these ways, and a push per drain teaches the
    # human to mute the channel — which buries the one push that matters. Any other
    # reason — including the quota-stop text from `.stop` (skill/SKILL.md:67), which
    # always names a window and a ceiling — still pushes, named in the title.
    reason = (b.get("reason") or "").strip()
    if reason.lower() not in ("", "queue empty", "session end"):
        note = budget(a["current_project"]).get("note")
        click = ("%s/t/%s" % (BASE_URL, a["current_task"]) if a["current_task"]
                 else "%s/status" % BASE_URL)
        ntfy("agent finished (%s): %s" % (reason, aid), "%s%s" % (
            a["current_project"] or "?", "\n" + note if note else ""), click)
    return {"ok": True}


def agents_cleanup(project=None, older_than="24h", b=None):
    if (b or {}).get("all") or project == "all":
        project = None
    min_mins = 0
    if older_than and str(older_than).lower() not in ("0", "all", "none", "active"):
        td = parse_interval(str(older_than))
        if td:
            min_mins = td.total_seconds() / 60
        else:
            try:
                min_mins = float(older_than)
            except (ValueError, TypeError):
                raise Err(400, "invalid interval: %s" % older_than)

    q = "SELECT * FROM agents WHERE status<>'finished'"
    params = []
    if project:
        q += " AND current_project=?"
        params.append(project)

    cleaned = []
    for a in db.execute(q, params).fetchall():
        st = status_of(a)
        if st == "dead":
            m = mins_since(a["last_seen"])
            if m >= min_mins:
                for t in db.execute("SELECT id, status FROM tasks WHERE owner=?", (a["id"],)):
                    keep = t["status"] if t["status"] == "in_review" else "orphaned"
                    db.execute("UPDATE tasks SET status=?, owner=NULL, lease_until=NULL, updated=? WHERE id=?",
                               (keep, now(), t["id"]))
                    db.execute("UPDATE agents SET current_task=NULL WHERE current_task=?", (t["id"],))
                    ev(a["current_project"], "task/" + t["id"], "task." + ("released" if keep != "orphaned" else "orphaned"),
                       "board", reason="agent cleaned up: dead for %d min" % int(m))
                db.execute("UPDATE agents SET status='finished', current_task=NULL WHERE id=?", (a["id"],))
                db.execute("DELETE FROM roles WHERE agent=?", (a["id"],))
                ev(a["current_project"], "agent/" + a["id"], "agent.finished", "board",
                   reason="cleaned up: dead for %d min" % int(m))
                cleaned.append(a["id"])
    return {"ok": True, "cleaned": len(cleaned), "agents": cleaned}


def tasks_cleanup(project=None, older_than="0", b=None):
    if (b or {}).get("all") or project == "all":
        project = None
    min_mins = 0
    if older_than and str(older_than).lower() not in ("0", "all", "none", "active"):
        td = parse_interval(str(older_than))
        if td:
            min_mins = td.total_seconds() / 60
        else:
            try:
                min_mins = float(older_than)
            except (ValueError, TypeError):
                raise Err(400, "invalid interval: %s" % older_than)

    q = "SELECT * FROM tasks WHERE status='done'"
    params = []
    if project:
        q += " AND project=?"
        params.append(project)

    archived = []
    for t in db.execute(q, params).fetchall():
        m = mins_since(t["updated"] or t["created"])
        if m >= min_mins:
            db.execute("UPDATE tasks SET status='archived', owner=NULL, lease_until=NULL, updated=? WHERE id=?",
                       (now(), t["id"]))
            db.execute("UPDATE agents SET current_task=NULL WHERE current_task=?", (t["id"],))
            ev(t["project"], "task/" + t["id"], "task.archived", "board", note="cleaned up: completed task")
            archived.append(t["id"])
    return {"ok": True, "archived": len(archived), "tasks": archived}


# ---------- tasks ---------------------------------------------------------

def task(tid):
    t = db.execute("SELECT * FROM tasks WHERE id=?", (tid,)).fetchone()
    if not t:
        raise Err(404, "unknown task %s" % tid)
    return t


# What KIND of work a task is. The life of a project after launch is mostly not features:
# it is bugs found in prod, incidents, upkeep and questions from users. The kind is what
# lets the board treat an incident as one (to the front, and a push) and lets the owner
# see at a glance how much of the queue is keeping the lights on.
KINDS = ("feature", "bug", "incident", "chore", "support")
# An incident with no priority given goes to the front. Anything that is on fire and waits
# behind forty features at the default 50 is not being treated as an incident.
INCIDENT_PRIORITY = 95


def plan_fields(b, project, tid=None):
    """Validate the planning fields of a create or a patch, and return them as columns.

    `after` takes a list or a comma-separated string, because the CLI's generic flag
    parser sends `--after T-1,T-2` as one string on any CLI older than this change —
    and an older CLI is what half the fleet is running on the night this ships."""
    out = {}
    if "after" in b:
        v = b["after"]
        if isinstance(v, str):
            v = [x.strip() for x in v.split(",")]
        if v is None:
            v = []
        if not isinstance(v, list) or not all(isinstance(x, str) for x in v):
            raise Err(400, "after must be a list of task ids")
        v = sorted({x for x in v if x})
        if tid and tid in v:
            raise Err(400, "a task cannot wait for itself")
        missing = [x for x in v if not db.execute(
            "SELECT 1 FROM tasks WHERE id=? AND project=?", (x, project)).fetchone()]
        if missing:
            raise Err(400, "unknown task in after (in %s): %s" % (project, ", ".join(missing)),
                      unknown=missing)
        # A cycle would hide every task in it from `task next` for good, silently.
        if tid:
            seen, todo = set(), list(v)
            while todo:
                x = todo.pop()
                if x == tid:
                    raise Err(400, "after would make a cycle through %s" % tid)
                if x in seen:
                    continue
                seen.add(x)
                r = db.execute("SELECT after FROM tasks WHERE id=?", (x,)).fetchone()
                todo += jl(r["after"]) if r else []
        out["after"] = json.dumps(v) if v else None
    if "human" in b:
        h = b["human"]
        out["human"] = 1 if h in (True, 1, "1", "true", "on", "yes") else None
    if "kind" in b:
        k = b["kind"] or None
        if k is not None and k not in KINDS:
            raise Err(400, "unknown kind %r" % k, kinds=list(KINDS))
        out["kind"] = k
    if "milestone" in b:
        out["milestone"] = (str(b["milestone"]).strip()[:60] or None) if b["milestone"] else None
    return out


def waiting_on(t):
    """The tasks in `after` that have not landed. Landed = merged, done or archived:
    "[ETTER T-586 merget]" was the phrase in use, so merged is enough to start."""
    ids = jl(dict(t).get("after"))
    if not ids:
        return []
    marks = ",".join("?" * len(ids))
    landed = {r["id"] for r in db.execute(
        "SELECT id FROM tasks WHERE id IN (%s) AND (status IN ('done','archived') "
        "OR merge_sha IS NOT NULL)" % marks, ids)}
    return [x for x in ids if x not in landed]


def task_create(b, actor):
    project = b.get("project")
    if not project or not b.get("title"):
        raise Err(400, "project and title are mandatory")
    if not isinstance(b["title"], str):
        raise Err(400, "title must be a string")
    if actor not in ("board", HUMAN) and (m := junk_text(b["title"], "task title")):
        raise Err(400, m)
    ensure_project(project)
    plan = plan_fields(b, project)
    # Only on what comes from outside. The board itself creates follow-up tasks that
    # INHERIT the repo from a task already on the board (an overridden default on a done
    # task). If the manifest's `repos` shrinks afterwards, the human's answer must
    # not blow up with a 400 and roll back the whole write — the repo is not their input.
    if actor != "board":
        check_repo(project, b.get("repo"))
    tid = next_id("T-", "tasks")
    # Validated BEFORE the insert: a task that exists with a silently dropped estimate is
    # worse than one that was refused, because the number never comes back.
    est = estimate_fields(b.get("estimate"), actor)
    prio = b.get("priority")
    if prio in (None, ""):
        prio = INCIDENT_PRIORITY if plan.get("kind") == "incident" else 50
    try:
        prio = int(prio)
    except (TypeError, ValueError):
        raise Err(400, "priority must be an integer")
    db.execute("""INSERT INTO tasks (id,project,repo,title,spec,status,requires,needs_grants,touches,
                  risk,review_open,created,updated,priority,routine,estimate,estimate_by,estimate_model,
                  after,human,kind,milestone)
                  VALUES (?,?,?,?,?,'open',?,?,?,?,NULL,?,?,?,?,?,?,?,?,?,?,?)""",
               (tid, project, b.get("repo") or None, b["title"], b.get("spec") or None,
                json.dumps(b.get("requires", [])), json.dumps(b.get("needs_grants", [])),
                json.dumps(b.get("touches", [])), b.get("risk") or "normal", now(), now(),
                prio, b.get("routine"),
                est["estimate"], est["estimate_by"], est["estimate_model"],
                plan.get("after"), plan.get("human"), plan.get("kind"), plan.get("milestone")))
    ev(project, "task/" + tid, "task.created", actor, title=b["title"], repo=b.get("repo"),
       risk=b.get("risk", "normal"), from_project=b.get("from_project"),
       estimate=est["estimate"], **{k: b[k] for k in PLAN_FIELDS if b.get(k)})
    if plan.get("kind") == "incident":
        ntfy("🚨 %s %s incident" % (project, tid), b["title"], "%s/t/%s" % (BASE_URL, tid))
    return {"id": tid, "status": "open"}


def dispatches_of(rows):
    """Who dispatched what on one task, oldest first. `rows` are that task's
    `task.progress` events in id order.

    SKILL.md asks the coordinator to log the same dispatch TWICE: once before the
    subagent starts, and once when it returns with --tokens. One event = one dispatch
    therefore counted every dispatch twice, and `complete` could never become true — the
    "before" row stands forever without a token count. The closing entry is folded into
    the open row for the same role:model instead. A NEW round with the same role:model
    begins with a new "before" row, and therefore counts as its own dispatch — that is
    where `ts` tells them apart.

    Lifted out of task_show because /metrics needs precisely the same fold, and a second
    implementation of it would be a second set of numbers that disagree with the page."""
    out = []
    for r in rows:
        body = jl(r["body"], {})
        x = body.get("dispatch")
        if not x:
            continue
        res = body.get("result")
        open_row = next((p for p in reversed(out)
                         if p["role"] == x["role"] and p["model"] == x["model"]
                         and p["tokens"] is None), None)
        if open_row is not None and (x.get("tokens") is not None or res is not None):
            open_row["tokens"] = x.get("tokens")
            open_row["result"] = res if res is not None else open_row["result"]
            continue
        out.append({"ts": r["ts"], "actor": r["actor"], "role": x["role"],
                    "model": x["model"], "tokens": x.get("tokens"), "result": res})
    return out


def cost_of(dispatches):
    """What a task cost in subagents. Tokens is the number every harness has, unlike the
    vendor's percentage windows (T-164). `complete` is false as soon as one dispatch is
    missing the number — a sum that pretends to be whole is worse than one that says it
    is not, and the estimate-vs-actual panels on Grafana are only honest if they can
    leave the incomplete ones out."""
    toks = [x.get("tokens") for x in dispatches]
    by_model = {}
    for x in dispatches:
        if x.get("tokens"):
            by_model[x["model"]] = by_model.get(x["model"], 0) + x["tokens"]
    return {"dispatches": len(toks), "tokens": sum(t for t in toks if t),
            "by_model": by_model, "complete": all(t is not None for t in toks)}


def task_costs(project=None):
    """{task id: cost} for every task that has dispatches, in one pass.

    One query, not one per task: the queue page shows the cost on every row, and forty
    tasks meant forty scans of the event log while the global lock was held."""
    where, args = "type='task.progress'", []
    if project:                          # hits the events(project, stream, id) index
        where += " AND project=?"
        args.append(project)
    per = {}
    for r in db.execute("SELECT stream, ts, actor, body FROM events WHERE %s "
                        "AND json_extract(body, '$.dispatch') IS NOT NULL "
                        "ORDER BY id" % where, args):
        per.setdefault(r["stream"].split("/", 1)[-1], []).append(r)
    return {tid: cost_of(dispatches_of(rows)) for tid, rows in per.items()}


# A command the human is meant to run has to be ON the card, ready to paste — not
# reconstructed from prose on a phone (T-500). Two sources, in this order:
#   1. what an agent attached explicitly: `board ask --cmd`, `board task blocked --cmd`,
#      `board task progress --cmd`.
#   2. what it wrote in backticks in a note or a spec. That is where every command on
#      the board sat before the flag existed, so without this every card written until
#      now stays as unusable as it was — and that is nearly all of them.
CMD_MAX, CMD_N = 1000, 10        # one limit, for --cmd and for fenced extraction alike
CMD_FENCE = re.compile(r"(?ms)^[ \t]*(```+)[ \t]*([A-Za-z0-9_+-]*)[ \t]*\n(.*?)\n?^[ \t]*\1`*[ \t]*$")
SH_LANGS = ("sh", "bash", "zsh", "shell", "console")


def cmds_in(text):
    """Fenced ```sh blocks in a piece of text, in order — each ONE (multi-line) command.

    Only fences. Inline `backtick` spans were extracted too, and an agent describing what
    it had DONE (`git push`) then got a "waiting on you" copy button on a card where
    nothing waits: this surface must only show what the author marked as a thing to run."""
    out = []
    for m in CMD_FENCE.finditer((text or "").replace("\0", "")):
        c = m.group(3).strip()
        if m.group(2).lower() in SH_LANGS and c and len(c) <= CMD_MAX:
            out.append(c)
    return out[:CMD_N]


def as_cmds(v):
    """`cmds` off the wire: a list of strings, or one command per line in a single string.
    Anything else is a 400 — call it BEFORE the first write, so a bad flag cannot leave a
    half-applied transition behind."""
    if v is None:
        return []
    if isinstance(v, str):
        v = [c for c in v.replace("\0", "").splitlines() if c.strip()]
    if not isinstance(v, list) or not all(isinstance(c, str) for c in v):
        raise Err(400, "cmds must be a string or a list of strings")
    out = [c.replace("\0", "").strip() for c in v]      # NUL is the code-block label's slot
    if not all(out) or len(out) > CMD_N or any(len(c) > CMD_MAX for c in out):
        raise Err(400, "cmds: at most %d non-empty commands of at most %d characters each — "
                       "put a longer one in a ```sh block in the note" % (CMD_N, CMD_MAX))
    return out


def stored_cmds(v):
    """Commands read back from a stored event/row: tolerant, they were validated on the way in."""
    v = v if isinstance(v, list) else []
    return [c.replace("\0", "").strip() for c in v if isinstance(c, str) and c.replace("\0", "").strip()]


CMD_RESET = ("task.unblocked", "task.merge_verified", "task.done", "task.archived",
             "task.released", "task.orphaned")


def task_cmds(d, rows):
    """The commands waiting on a human right now, deduplicated, each with who wrote it and
    where. Nothing for a done or archived task. Three sources, all explicit:
      - the open questions' own --cmd, and the ```sh blocks in their text;
      - the --cmd on the task's LATEST progress/blocked event. A later note without --cmd
        does not clear it (the owner still has not run it); an unblock, a merge, a release
        or someone else claiming the task does;
      - the ```sh blocks in the latest block note, while the task is blocked.
    `rows` are the events task_show already loaded (chronological, with `body`)."""
    if d["status"] in ("done", "archived"):
        return []
    out, seen = [], set()

    def add(cmds, why, by):
        for c in (cmds or [])[-CMD_N:]:
            c = (c or "").strip()
            if c and c not in seen:
                seen.add(c)
                out.append({"cmd": c, "why": why, "by": by})
    for q in d.get("questions") or []:
        add(stored_cmds(q.get("cmds")), q["id"], q.get("asked_by"))
        add(cmds_in(q["text"]), q["id"] + " tekst", q.get("asked_by"))
    last = next((i for i in range(len(rows) - 1, -1, -1)
                 if rows[i]["type"] in ("task.progress", "task.blocked")
                 and stored_cmds(rows[i]["body"].get("cmds"))), None)
    if last is not None:
        r = rows[last]
        cleared = any(x["type"] in CMD_RESET or
                      (x["type"] == "task.claimed" and x["actor"] != r["actor"])
                      for x in rows[last + 1:])
        if not cleared:
            add(stored_cmds(r["body"]["cmds"]),
                "blokkert-notat" if r["type"] == "task.blocked" else "fremdriftsnotat", r["actor"])
    if d["status"] == "blocked":
        r = next((x for x in reversed(rows) if x["type"] == "task.blocked"), None)
        if r:
            add(cmds_in(r["body"].get("note")), "blokkert-notat", r["actor"])
    return out


def task_questions(tid):
    """The questions that are still waiting on a human for THIS task. They were only ever
    reachable from /status, which lists every project's — so a card that had been blocked
    on the same question for nine days said nothing about it (T-191)."""
    return [{"id": r["id"], "kind": r["kind"], "status": r["status"], "text": r["text"],
             "default_answer": r["default_answer"], "deadline": r["deadline"],
             "answer": r["answer"], "asked_by": r["asked_by"],
             "url": "%s/q/%s" % (BASE_URL, r["id"]),
             "cmds": jl(r["cmds"], [])}
            for r in db.execute("SELECT * FROM questions WHERE task=? AND "
                                "status IN ('open','defaulted') ORDER BY id", (tid,))]


def task_show(tid):
    """Everything another agent needs to take over, including the last progress note —
    reference/takeover.md asks for it, and before this it only lived in the event log."""
    t = task(tid)
    d = dict(t)
    notes = [dict(r, body=jl(r["body"], {})) for r in db.execute(
        "SELECT * FROM events WHERE stream=? "
        "AND type IN ('task.progress','task.blocked','task.comment') "
        "ORDER BY id DESC LIMIT 3", ("task/" + tid,))]
    # `text` for comments, `note` for progress — both are "what happened", and a taker-
    # over must see what the HUMAN said, not only what the agent did.
    d["progress"] = [{"ts": n["ts"], "actor": n["actor"],
                      "note": n["body"].get("note") or n["body"].get("text")}
                     for n in notes if n["body"].get("note") or n["body"].get("text")]
    # Who dispatched what, all the way back — this is what makes a takeover and a cost
    # possible to unravel after the fact.
    # SKILL.md asks the coordinator to log the same dispatch TWICE: once before the
    # subagent starts, and once when it returns with --tokens. One event = one dispatch
    # therefore counted every dispatch twice, and `complete` could never become true — the
    # "before" row stands forever without a token count. The closing entry is folded into
    # the open row for the same role:model instead. A NEW round with the same role:model
    # begins with a new "before" row, and therefore counts as its own dispatch — that is
    # where `ts` tells them apart.
    d["dispatches"] = dispatches_of(db.execute(
        "SELECT ts, actor, body FROM events WHERE stream=? AND type='task.progress' "
        "ORDER BY id", ("task/" + tid,)))
    d["cost"] = cost_of(d["dispatches"])
    d["phase"] = phase_of(d["project"])
    # `text` as well as `note`. A comment stores its words under `text` (task_comment),
    # every other event that carries words uses `note` — and the timeline read only
    # `note`. So the one line on the page that is a PERSON'S own words was the one line
    # that lost them: "task.comment  knut" and nothing after it. The `progress` list
    # above has always read both, and says why in its own comment; this one never did.
    rows = [dict(r, body=jl(r["body"], {})) for r in db.execute(
        # LIMIT: the whole request holds the global lock, so a task with
        # thousands of events would stall every other agent's call while the
        # page renders. The last 200 are what anyone actually reads.
        "SELECT ts, type, actor, body FROM events WHERE stream=? AND type<>'agent.heartbeat' "
        "ORDER BY id DESC LIMIT 200", ("task/" + tid,))][::-1]
    d["events"] = [{"ts": r["ts"], "type": r["type"], "actor": r["actor"],
                    "note": r["body"].get("note") or r["body"].get("text")} for r in rows]
    d["waiting_on"] = waiting_on(t)
    d["questions"] = task_questions(tid)
    d["commands"] = task_cmds(d, rows)
    d["url"] = "%s/t/%s" % (BASE_URL, tid)
    ost, oa = owner_view(t)
    d["owner_status"] = ost
    d["owner_agent"] = oa
    prow = db.execute("SELECT manifest FROM projects WHERE name=?", (d["project"],)).fetchone()
    d["repo_info"] = repo_info(jl(prow["manifest"], {}) if prow and prow["manifest"] else {},
                               d.get("repo"), d["project"])
    return d


def owner_view(t):
    """The owner's signs of life — heartbeat, ctx, budget. None when the task is
    unowned."""
    if not t["owner"]:
        return None, None
    a = db.execute("SELECT * FROM agents WHERE id=?", (t["owner"],)).fetchone()
    if not a:
        return "unknown", None
    st = status_of(a)
    ceilings = {win_name(k): v for k, v in budget(t["project"])["ceilings"].items()}
    return st, {"last_seen": a["last_seen"], "ctx_pct": a["ctx_pct"],
                "budget": windows_of(a), "model": a["model"], "status": st,
                "effective_ceilings": effective_ceilings(a, ceilings)}


def brief(t):
    """Lists drop `spec`. 20 tasks at 1k tokens of spec would blow the coordinator's
    context budget every time it ran `board status` (DESIGN.md §6.5)."""
    d = dict(t)
    if d.get("spec"):
        d["spec"] = "(%d chars — board task show %s)" % (len(d["spec"]), d["id"])
    return d



def routine_list(q):
    project = q.get("project", [None])[0]
    st = q.get("status", [None])[0]
    
    query = "SELECT * FROM routines WHERE 1=1"
    args = []
    if project:
        query += " AND project=?"
        args.append(project)
    if st:
        query += " AND status=?"
        args.append(st)
        
    rows = [dict(r) for r in db.execute(query, args).fetchall()]
    return {"routines": rows}

def task_list(q):
    where, args = ["1=1"], []
    for field in ("project", "repo", "status", "owner"):
        if q.get(field):
            where.append("%s=?" % field)
            args.append(q[field][0])
    if q.get("exclude_status"):
        where.append("status != ?")
        args.append(q["exclude_status"][0])
    elif not q.get("status") and not (q.get("all") and q["all"][0] in ("1", "true")):
        where.append("status != 'archived'")
    if q.get("q"):
        term = "%" + q["q"][0] + "%"
        where.append("(id LIKE ? OR title LIKE ? OR spec LIKE ?)")
        args.extend([term, term, term])
    return {"tasks": [brief(t) for t in db.execute(
        "SELECT * FROM tasks WHERE %s ORDER BY priority DESC, created" % " AND ".join(where), args)]}


DEFAULT_WIP = 5


def wip_limit(project):
    """Max number of finished-but-unreviewed tasks waiting for review. The human's
    number, in the policy. The default is a LIMIT, not a free pass: without a limit the
    queue grows until production has outrun the review, which is exactly what happened
    once."""
    r = db.execute("SELECT wip FROM projects WHERE name=?", (project,)).fetchone()
    if r and r["wip"] is not None:        # the owner's own number, set on the board
        return int(r["wip"])
    p = policy().get("limits", {})
    return int(p.get(project, p.get("*", {})).get("unreviewed", DEFAULT_WIP))


def unreviewed(project):
    return db.execute("SELECT COUNT(*) c FROM tasks WHERE project=? AND status='in_review' "
                      "AND review_open IS NULL", (project,)).fetchone()["c"]


def paused(project):
    r = db.execute("SELECT paused FROM projects WHERE name=?", (project,)).fetchone()
    return r["paused"] if r else None


def task_next(aid, q):
    a = agent(aid)
    if status_of(a) == "stalled":
        raise Err(409, "agent %s is stalled on %s — report task.progress first"
                  % (aid, a["current_task"]))
    project = a["current_project"]
    # Drain, not stop: whoever holds a task finishes and merges it. Nobody may start
    # anything new, so the loop lands on "queue empty" and ends itself.
    # Pause means "no NEW tasks", not "no work". Finished work must still be reviewable
    # and mergeable — otherwise pause is a full stop, and the queue never drains.
    # Same shape as the WIP limit: `open` disappears, draining continues.
    # WIP limit on UNREVIEWED work. Once reached, `open` disappears from the queue and
    # only work that DRAINS it is offered. No deadlock: review requires no grant (only
    # merge does), so any living agent can empty the queue.
    # The limit never blocks a hand-off — releasing an in_review always goes through.
    full = paused(project) or unreviewed(project) >= wip_limit(project)
    mine = caps(a)
    grants = agent_grants(aid, project)
    taken = set()
    # An unowned `in_review` is not busy — it was just handed off for review, and must
    # not lock itself out on its own `touches`.
    for r in db.execute("SELECT repo, touches FROM tasks WHERE project=? AND owner IS NOT NULL "
                        "AND status IN ('claimed','in_review','merging')", (project,)):
        taken |= {(r["repo"], x) for x in jl(r["touches"])}
    # Finished work waiting for review is worth more than new work: orphaned, then
    # in_review (the implementer's hand-off), then open.
    rows = db.execute("""SELECT * FROM tasks WHERE project=? AND owner IS NULL
                         AND status IN ('open','orphaned','in_review')
                         AND (? = 1 OR status <> 'open')
                         ORDER BY status='orphaned' DESC, status='in_review' DESC,
                                  priority DESC, created""", (project, 0 if full else 1))
    want_repo = q.get("repo", [None])[0]
    for t in rows:
        if want_repo and t["repo"] != want_repo:
            continue
        if not set(jl(t["requires"])) <= mine:
            continue
        if not set(jl(t["needs_grants"])) <= grants:
            continue
        if {(t["repo"], x) for x in jl(t["touches"])} & taken:
            continue
        # The owner's work, and work whose prerequisites have not landed, are not on
        # offer. Both only for `open`: a row already in flight is finished whatever it
        # says, or the fleet deadlocks on a patch made halfway through.
        if t["status"] == "open" and (t["human"] or waiting_on(t)):
            continue
        return dict(t)
    if full:
        return {"wip_full": True, "unreviewed": unreviewed(project),
                "limit": wip_limit(project), "paused": paused(project),
                "note": "%d finished tasks are waiting for review, the limit is %d. "
                        "No new tasks are handed out until some are reviewed. Review "
                        "requires no grant: take an in_review, run step 8, set board task "
                        "review. If all are taken, write ENTRY and board finished."
                        % (unreviewed(project), wip_limit(project))}
    return {}


def task_claim(tid, aid):
    a = agent(aid, alive_only=True)
    t = task(tid)
    same_project(a, t["project"])
    # While paused: only NEW tasks are refused. Taking an in_review or orphaned is
    # draining work that already exists, and that is exactly what the pause must let
    # through.
    if paused(t["project"]) and t["owner"] != aid and t["status"] == "open":
        raise Err(409, "the project is paused (%s): no NEW tasks. Take an in_review or "
                       "an orphaned one and get it across the line." % paused(t["project"]),
                  paused=True)
    if not set(jl(t["requires"])) <= caps(a):
        raise Err(409, "missing capabilities", requires=jl(t["requires"]))
    if not set(jl(t["needs_grants"])) <= agent_grants(aid, t["project"]):
        raise Err(409, "missing grants", needs_grants=jl(t["needs_grants"]))
    if t["status"] == "open" and t["human"]:
        raise Err(409, "%s is marked for %s — only the owner can do it. Take the next "
                       "task; the owner closes this one from the board." % (tid, HUMAN),
                  human=True)
    if t["status"] == "open" and waiting_on(t):
        raise Err(409, "%s waits for %s to land first" % (tid, ", ".join(waiting_on(t))),
                  waiting_on=waiting_on(t))
    # An `in_review` keeps its status through a claim: the new owner is to review what is
    # there, not start the task over. Worktree, branch and PR are on the board.
    # 'blocked' is here only for owner IS NULL: a task blocked by a live owner is never
    # claimable this way — the reaper orphans it once the owner dies (reap() orphans on
    # owner death regardless of status; it only exempts awaiting_human/blocked from lease
    # expiry, not from a dead owner), and from there it is taken over as 'orphaned', not
    # reassigned in place. owner IS NULL + blocked cannot happen going forward (task_blocked
    # now claims the task when it blocks one nobody owns) but existing rows in that state —
    # the dead end this task fixes — recover through the ordinary claim path instead of a
    # bespoke repair command.
    cur = db.execute("UPDATE tasks SET status=CASE status WHEN 'in_review' THEN 'in_review'"
                     " ELSE 'claimed' END, owner=?, lease_until=?, updated=? "
                     "WHERE id=? AND owner IS NULL AND status IN ('open','orphaned','in_review','blocked')",
                     (aid, plus(LEASE_MIN), now(), tid)).rowcount
    if not cur:
        raise Err(409, "the task is taken", owner=t["owner"], status=t["status"])
    db.execute("UPDATE agents SET current_task=? WHERE id=?", (tid, aid))
    # A new owner means new code under review: results given for the previous owner's work
    # must not pass the gate for this one. Same owner re-claiming keeps its round.
    prev = db.execute("SELECT actor FROM events WHERE stream=? AND type='task.claimed' "
                      "ORDER BY id DESC LIMIT 1", ("task/" + tid,)).fetchone()
    if prev and prev["actor"] != aid:
        ev(t["project"], "task/" + tid, "task.review_round", aid, reason="new owner")
        db.execute("UPDATE tasks SET review_open=NULL, review_fixed=NULL WHERE id=?", (tid,))
    ev(t["project"], "task/" + tid, "task.claimed", aid, lease_until=plus(LEASE_MIN))
    return {"id": tid, "owner": aid, "lease_until": plus(LEASE_MIN),
            "worktree": t["worktree"], "branch": t["branch"], "pr": t["pr"]}


def owns(t, aid):
    """Only the owner touches task state — but only for as long as the owner is ALIVE.
    Without that last part a `blocked` task owned by a dead agent becomes impossible to
    take over forever: the reaper only orphans claimed/in_review/merging, and everyone
    else is locked out."""
    if not aid or t["owner"] == aid:
        return
    if not t["owner"]:
        # The reaper has taken the task. Without this task.progress still answers ok and
        # writes worktree/branch into the orphaned row — and the next claimant is handed
        # exactly the same worktree.
        raise Err(409, "the task is no longer yours (%s) — claim it again" % t["status"],
                  status=t["status"])
    o = db.execute("SELECT * FROM agents WHERE id=?", (t["owner"],)).fetchone()
    if o is None or status_of(o) in ("dead", "finished"):
        return
    raise Err(403, "the task is owned by %s (%s)" % (t["owner"], status_of(o)), owner=t["owner"])


DISPATCH_ROLES = ("implementer", "reviewer", "tester", "lookup")


def dispatch_of(b):
    """`--dispatch reviewer:sonnet` — role:model, validated. Free text in the note field
    was useless for what this exists for: who took over what, and what the subagents
    cost. A half-structured log is worse than none, so a malformed value is refused
    instead."""
    d = b.get("dispatch")
    tok = b.get("tokens")
    if d is None:
        # A token count without a dispatch has nothing to belong to, and would have
        # vanished silently into the event. A 400 beats a sum that is missing an entry.
        if tok is not None:
            raise Err(400, "--tokens belongs to a --dispatch")
        return None
    role, _, model = str(d).partition(":")
    if role not in DISPATCH_ROLES or not model.strip():
        raise Err(400, "dispatch must be role:model", roles=list(DISPATCH_ROLES))
    out = {"role": role, "model": model.strip()}
    if tok is not None:
        try:
            out["tokens"] = int(tok)
        except (TypeError, ValueError):
            raise Err(400, "tokens must be a whole number")
        if out["tokens"] < 0:
            raise Err(400, "tokens must be a whole number")
    return out


def task_progress(tid, aid, b):
    cmds = as_cmds(b.get("cmds"))          # before any write
    t = task(tid)
    # done/archived clear the owner, so owns() would 409 every late append — a
    # subagent archives, the coordinator's --tokens never lands, cost.complete
    # stays false forever (T-396). Append-only (note/dispatch/tokens/result)
    # writes the event and leaves the row alone. worktree/branch/pr/status
    # still mutate the row, so they stay refused. orphaned keeps the 409:
    # that guard exists so progress does not write a worktree into a row the
    # reaper took.
    if t["status"] in ("done", "archived"):
        same_project(agent(aid), t["project"])
        locked = [k for k in ("worktree", "branch", "pr", "status") if k in b]
        if locked:
            raise Err(400, "cannot set %s on a %s task — append-only (note, dispatch, tokens, result)"
                      % (", ".join(locked), t["status"]))
        dispatch = dispatch_of(b)
        ev(t["project"], "task/" + tid, "task.progress", aid, note=b.get("note"),
           dispatch=dispatch, result=b.get("result"),
           cmds=cmds or None)
        return {"ok": True}
    owns(t, aid)
    dispatch = dispatch_of(b)
    # `status` is set by the dedicated transitions, not by a free-text field in progress.
    st = b.get("status") if b.get("status") in ("in_review", "blocked") else None
    db.execute("""UPDATE tasks SET worktree=COALESCE(?,worktree), branch=COALESCE(?,branch),
                  pr=COALESCE(?,pr), status=COALESCE(?,status), lease_until=?, updated=? WHERE id=?""",
               (b.get("worktree"), b.get("branch"), b.get("pr"), st,
                plus(LEASE_MIN), now(), tid))
    ev(t["project"], "task/" + tid, "task.progress", aid, note=b.get("note"),
       worktree=b.get("worktree"), branch=b.get("branch"), pr=b.get("pr"),
       dispatch=dispatch, result=b.get("result"),
       cmds=cmds or None)
    return {"ok": True}


PLAN_FIELDS = ("after", "human", "kind", "milestone")
PATCHABLE = ("repo", "touches", "risk", "priority", "estimate") + PLAN_FIELDS
PATCH_LOCKED = ("status", "owner", "merge_sha")
# Two kinds of field, and they do not have the same owner.
#   repo/touches/risk describe THE WORK: where it lands and how dangerous it is. `risk`
#   is what triggers the human gate before a merge (§3.6), so it stays the owner's — that
#   guard is the reason task_patch checks ownership at all.
#   priority/estimate describe THE QUEUE: what should be picked up next, and how big we
#   think it is. Both are set while grooming, BEFORE anyone has claimed anything, so
#   demanding ownership for them made an estimate impossible to record in the one moment
#   it is actually made ("the task is no longer yours (open)" on a task nobody held).
# The planning fields are queue fields too: they say WHEN and BY WHOM, not what the work
# is. And a task marked for the human has no agent owner by design, so an ownership check
# on them would make them unsettable by anyone but the owner of the board.
QUEUE_FIELDS = ("priority", "estimate") + PLAN_FIELDS
# Relative sizes, not hours. A closed set, because the whole point of the number is that
# it is comparable ACROSS agents and models — "how well does this model size its own
# work" is unanswerable if every agent invents its own scale. Fibonacci-ish: the gaps
# widen as the uncertainty does.
ESTIMATES = (1, 2, 3, 5, 8, 13)


def estimate_fields(value, aid):
    """The estimate, plus WHO gave it and on which model.

    The model is copied here rather than read back off the agent row later, for two
    reasons that both actually happen: `board agent cleanup` deletes nothing but the
    agent rows go stale and get reused, and a session can come back on a different model
    after a restart. Reading it later answers "what does that agent run now", which is
    not the question. The question is what the estimate was worth when it was made."""
    if value in (None, ""):
        return {"estimate": None, "estimate_by": None, "estimate_model": None}
    try:
        n = int(value)
    except (TypeError, ValueError):
        raise Err(400, "an estimate is one of %s" % ", ".join(str(x) for x in ESTIMATES))
    if n not in ESTIMATES:
        raise Err(400, "an estimate is one of %s — relative size, not hours"
                  % ", ".join(str(x) for x in ESTIMATES), estimates=list(ESTIMATES))
    a = db.execute("SELECT model FROM agents WHERE id=?", (aid,)).fetchone()
    return {"estimate": n, "estimate_by": aid,
            "estimate_model": (a["model"] if a else None) or ("human" if aid == HUMAN else None)}


def task_patch(tid, aid, b):
    """Correct metadata that describes the task. State (status/owner/merge_sha) is owned
    by the transitions."""
    t = task(tid)
    if as_human(b) and not (b or {}).get("agent"):
        # The owner reordering the queue from the board has no agent id, and is not
        # bound by ownership — it is their board. Everything below still applies.
        aid = HUMAN
    else:
        a = agent(aid)
        same_project(a, t["project"])
        # Ownership, for the fields that describe the work. Without this any agent in the
        # project could lower `risk` from high to low on SOMEONE ELSE'S task — and risk is
        # exactly what triggers the human gate before merge (§3.6). That is, a detour
        # around the one mechanical safeguard the design rests on. The queue fields are
        # not part of that: see QUEUE_FIELDS.
        if any(k in b for k in PATCHABLE if k not in QUEUE_FIELDS):
            owns(t, aid)
    locked = [k for k in PATCH_LOCKED if k in b]
    if locked:
        raise Err(400, "cannot be set with PATCH: %s — they are owned by the transitions"
                  % ", ".join(locked))
    fields = {k: b[k] for k in PATCHABLE if k in b}
    if not fields:
        raise Err(400, "nothing to change (%s)" % ", ".join(PATCHABLE))
    if "touches" in fields:
        v = fields["touches"]
        if isinstance(v, str):
            v = [x for x in v.split(",") if x]
        if not isinstance(v, list):
            raise Err(400, "touches must be a list")
        fields["touches"] = json.dumps(v)
    if "priority" in fields:
        try:
            fields["priority"] = int(fields["priority"])
        except (TypeError, ValueError):
            raise Err(400, "priority must be an integer")
    if "estimate" in fields:
        fields.update(estimate_fields(fields.pop("estimate"), aid))
    if "risk" in fields and fields["risk"] not in (None, "low", "normal", "high"):
        raise Err(400, "unknown risk %r" % fields["risk"])
    if "repo" in fields:
        check_repo(t["project"], fields["repo"])
    for k in PLAN_FIELDS:
        fields.pop(k, None)
    fields.update(plan_fields(b, t["project"], tid))
    # Handing a task to the human takes it off whichever agent had let it orphan: an
    # orphaned row is offered FIRST by `task next`, which is how "Opprett GEMINI_API_KEY"
    # went round the fleet. Back to open, unowned — it waits for the owner now.
    # Only the owner of the board may hand a task BACK to the fleet: an agent that could
    # clear `human` could clear it and claim the owner's task.
    if "human" in fields and not fields["human"] and t["human"] and aid != HUMAN:
        raise Err(403, "only %s can hand their own task back to the agents" % HUMAN,
                  needs_human_token=True, action="handing a task back to the agents")
    if fields.get("human") and t["status"] in ("orphaned", "claimed", "blocked") \
            and not t["merge_sha"] and not t["pr"]:
        # Taking a task off an agent: the same rule as every other state change — its
        # holder, or anyone once the holder is dead, or the owner of the board. Without
        # it an agent could flip `human` on a rival's live task and have it for itself.
        if t["owner"] and aid != HUMAN:
            owns(t, aid)
        fields.update(status="open", owner=None, lease_until=None)
        db.execute("UPDATE agents SET current_task=NULL WHERE current_task=?", (tid,))
    db.execute("UPDATE tasks SET %s, updated=? WHERE id=?" % (", ".join("%s=?" % k for k in fields)),
               list(fields.values()) + [now(), tid])
    ev(t["project"], "task/" + tid, "task.patched", aid,
       **{k: b[k] for k in PATCHABLE if k in b})
    return task_show(tid)


def task_blocked(tid, aid, b):
    cmds = as_cmds(b.get("cmds"))          # before any write
    t = task(tid)
    # Ownership, like every other state change (task_patch, task_progress, release,
    # gate_merge) — a task owned by someone else is refused via owns() below. But a task
    # nobody owns yet (open/orphaned/in_review with owner IS NULL — e.g. an orphaned task
    # found via takeover.md before it was ever claimed) is the one case owns() cannot be
    # used for unchanged: it reads NULL owner as "no longer yours" and refuses outright,
    # leaving no way to block work nobody owns. So blocking it claims it in the same step —
    # a blocked task always has an owner afterwards, and the old dead end (blocked with no
    # owner, unclaimable and unannotatable) cannot arise going forward. Legacy rows already
    # stuck in it recover through task_claim instead (see task_claim's comment), not here.
    if t["owner"] is None and t["status"] in ("open", "orphaned", "in_review"):
        # Same validation task_claim does: an unknown or dead agent id must not become
        # the owner (a phantom owner makes the task unclaimable by anyone real), and a
        # project mismatch must not let an agent block work outside its own project.
        a = agent(aid, alive_only=True)
        same_project(a, t["project"])
        cur = db.execute("UPDATE tasks SET status='blocked', owner=?, updated=? "
                         "WHERE id=? AND owner IS NULL",
                         (aid, now(), tid)).rowcount
        if not cur:
            raise Err(409, "the task is taken", owner=t["owner"], status=t["status"])
        db.execute("UPDATE agents SET current_task=? WHERE id=?", (tid, aid))
    else:
        owns(t, aid)
        db.execute("UPDATE tasks SET status='blocked', updated=? WHERE id=?", (now(), tid))
    ev(t["project"], "task/" + tid, "task.blocked", aid, note=b.get("note"),
       cmds=cmds or None)
    ntfy("⛔ %s %s blocked" % (t["project"], tid), b.get("note") or t["title"],
         "%s/t/%s" % (BASE_URL, tid))
    return {"ok": True}


def review_round(tid):
    """Latest result per reviewer in the CURRENT round: {actor: {"open","fixed"}}.
    One shared column was last-write-wins: reviewer A reports 1 blocker, B and C report 0
    afterwards, and the gate opened on a known blocker. A round starts when the owner
    records a fix with --round; that drops the old results, which is safe because the owner
    cannot add a non-owner result."""
    res = {}
    for e in db.execute("SELECT type, actor, body FROM events WHERE stream=? AND type IN "
                        "('task.review_round','task.review_result') ORDER BY id", ("task/" + tid,)):
        if e["type"] == "task.review_round":
            res = {}
        else:
            res[e["actor"]] = json.loads(e["body"] or "{}")
    return res


# Knut 14.12: a strong model reviews its own PR well enough; the self-review ban stays for the rest.
SELF_REVIEW_MODELS = ("opus", "fable")


def self_review_ok(aid):
    a = db.execute("SELECT model FROM agents WHERE id=?", (aid,)).fetchone()
    return bool(a) and any(n in (a["model"] or "").lower() for n in SELF_REVIEW_MODELS)


def counted_reviews(tid, owner):
    """Results in the current round the gate counts: other agents', and the owner's own when it
    was reported by a strong model (`self_ok`, recorded at review time)."""
    return [r for a, r in review_round(tid).items() if a != owner or r.get("self_ok")]


def task_review(tid, aid, b):
    t = task(tid)
    if b.get("round"):
        if aid != t["owner"]:
            raise Err(403, "only the owner starts a new review round (--round), after a fix")
        ev(t["project"], "task/" + tid, "task.review_round", aid)
    ev(t["project"], "task/" + tid, "task.review_result", aid,
       open=int(b.get("open", 0)), fixed=int(b.get("fixed", 0)), sha=b.get("sha"),
       self_ok=(aid == t["owner"] and self_review_ok(aid)) or None)
    # The columns are derived (UI, status, WIP counter): the worst COUNTED result in this
    # round, same as the gate. Only a weak owner's own word → NULL, i.e. still unreviewed.
    rs = counted_reviews(tid, t["owner"])
    # T-751: a review on a finished task is history only; don't reopen it.
    if t["status"] in ("done", "merged", "archived"):
        return {"ok": True}
    db.execute("UPDATE tasks SET review_open=?, review_fixed=?, status='in_review', updated=? WHERE id=?",
               (max((r.get("open", 0) for r in rs), default=None),
                max((r.get("fixed", 0) for r in rs), default=None), now(), tid))
    return {"ok": True}


def gate_merge(tid, aid):
    t, reasons = task(tid), []
    phase = phase_of(t["project"])
    if t["status"] not in ("claimed", "in_review", "merging"):
        reasons.append("the task is %s, not ready for merge" % t["status"])
    try:
        owns(t, aid)
    except Err as e:
        reasons.append(e.body["error"])
    # "One PR merged at a time" is a prompt rule PER agent. With several agents in the
    # same project a mechanical mutex is needed: two simultaneous merges invalidate each
    # other's worktrees and leave a rebase tangle nobody asked for. The lock is released
    # by `done`, and by the reaper if whoever held it died.
    # The lock covers the merge window itself, not the rest of the task. If merge_sha is
    # set the merge HAS landed — what remains (deploy, done) does not touch anyone
    # else's branches, and holding the lock through it locked the queue for everyone.
    other = db.execute("SELECT id, owner FROM tasks WHERE project=? AND status='merging' "
                       "AND merge_sha IS NULL AND id<>?", (t["project"], tid)).fetchone()
    if other:
        # The reason must say what the agent should DO. "wait" reads as foreground
        # waiting, and three agents waiting at once is exactly what DESIGN.md §7 forbids.
        reasons.append("%s is merging right now (%s) — write progress and take ANOTHER "
                       "task; come back to this one later. Do not wait in the foreground."
                       % (other["id"], other["owner"] or "unowned"))
    rs = review_round(tid)
    others = counted_reviews(tid, t["owner"])
    if not rs:
        reasons.append("no review result reported in this round (board task review)")
    elif not others:
        # DESIGN.md §8 admits the hole: "an agent that writes board task review --open 0
        # without having run a review". Phase 3 was to require that the review event comes
        # from a DIFFERENT agent id than the owner's. That rule was missing, and a
        # coordinator reviewed its own task — the gate let it through on its own word.
        # Not watertight: an agent can still log a review it never ran. But it can no
        # longer do so on WORK IT OWNS ITSELF, and that is the common failure.
        # The reason must say what to DO, not just what is wrong. "a fresh agent must
        # review" is true, but a Claude subagent inherits the coordinator's session,
        # and register() above dedupes on exactly that — so the obvious fix (let the
        # subagent report) silently comes back as the owner's own id, and the reader
        # concludes the gate itself is broken. That happened and stalled the queue.
        reasons.append("the review result was set by the owner itself (%s), and only an "
                       "opus/fable owner may review its own work — a fresh "
                       "agent must review, otherwise the gate is only an echo of the "
                       "owner's word. A subagent inherits your session: set BOTH "
                       "BOARD_SESSION and BOARD_CACHE before it registers, and let it "
                       "run `board task review` itself" % t["owner"])
    else:
        # Every reviewer's latest word counts, not just the last one to write.
        n = max(r.get("open", 0) for r in others)
        if n > 0 and phase != "idea":
            reasons.append("%d open review findings" % n)
    if aid:
        if "merge" not in agent_grants(aid, t["project"]):
            reasons.append("the agent lacks the merge grant in %s" % t["project"])
        if not set(jl(t["needs_grants"])) <= agent_grants(aid, t["project"]):
            reasons.append("missing grants: %s" % ",".join(jl(t["needs_grants"])))
    ci = forge_ci_state(t)
    if ci in ("failure", "error"):
        reasons.append("CI on the PR head is %s — fix the build before merging" % ci)
    elif ci == "pending":
        reasons.append("CI on the PR head is still pending — take another task and come "
                       "back when it has finished. Do not wait in the foreground.")
    return {"ok": not reasons, "reasons": reasons, "phase": phase, "risk": t["risk"], "ci": ci}


def forge_ci_state(t):
    """T-638: the combined commit status of the PR's head sha on a Forgejo forge, or None
    when there is nothing to judge — no forgejo forge in the manifest, no PR, no statuses
    reported (a project without CI), or the forge could not be read. None keeps the gate
    as it was before; branch protection on the forge stays the mechanical safeguard
    (§8.1) for the case where the board cannot see it."""
    row = db.execute("SELECT manifest FROM projects WHERE name=?", (t["project"],)).fetchone()
    forge = (jl(row["manifest"], {}) if row and row["manifest"] else {}).get("forge") or {}
    pr = str(t["pr"] or "")
    if forge.get("kind") != "forgejo" or not forge.get("url") or not pr:
        return None
    # pr is free text: a full URL (.../<owner>/<repo>/pulls/<n>), "#12" or "12".
    m = re.search(r"/([^/]+)/([^/]+)/pulls?/(\d+)/?$", pr)
    if m:
        slug, num = m[1] + "/" + m[2], m[3]
    else:
        n = re.search(r"(\d+)$", pr)
        repo = t["repo"] if t["repo"] not in (None, "", ".") else t["project"]
        if not n or not forge.get("org"):
            return None
        slug, num = forge["org"] + "/" + repo, n[1]
    base = forge["url"].rstrip("/") + "/api/v1/repos/" + slug
    # T-865: forge.url comes from an agent-posted manifest. Send FORGE_TOKEN only to the
    # one forge the operator named in FORGE_TOKEN_HOST, over https; anything else gets no
    # header. FORGE_TOKEN_HOST unset = the token is never sent (fail closed).
    # One trailing dot is the same DNS name, so "git.example.com." in board.env still matches.
    allowed = os.environ.get("FORGE_TOKEN_HOST", "").strip().lower().removesuffix(".")
    try:
        u = urllib.parse.urlparse(forge["url"])
        ok_host = u.scheme == "https" and (u.hostname or "") == allowed
    except ValueError:  # "https://[x]" — a malformed URL gets no token, not a 500
        ok_host = False
    tok = os.environ.get("FORGE_TOKEN", "") if allowed and ok_host else ""

    def get(path):
        req = urllib.request.Request(base + path)
        if tok:
            # Unredirected: urllib copies ordinary headers onto a redirect to another host.
            req.add_unredirected_header("Authorization", "token " + tok)
        with urllib.request.urlopen(req, timeout=5) as r:
            return json.loads(r.read())
    try:
        sha = get("/pulls/" + num)["head"]["sha"]
        st = get("/commits/" + sha + "/status")
    except (urllib.error.URLError, TimeoutError, OSError, ValueError, KeyError, TypeError) as e:
        # ponytail: fail open on an unreadable forge, like a project without CI; the
        # stderr line is the only trace. Fail closed once FORGE_TOKEN is mandatory.
        print("gate_merge: forge status unreadable for %s#%s: %s" % (slug, num, e), file=sys.stderr)
        return None
    if not st.get("total_count") and not st.get("statuses"):
        return None
    return st.get("state") or None


def task_merge_requested(tid, aid, b):
    t = task(tid)
    owns(t, aid)
    g = gate_merge(tid, aid)
    if not g["ok"]:
        raise Err(409, "gate closed", **g)
    db.execute("UPDATE tasks SET status='merging', updated=? WHERE id=?", (now(), tid))
    ev(t["project"], "task/" + tid, "task.merge_requested", aid, pr=t["pr"])
    return g


def task_merge_verified(tid, aid, b):
    t = task(tid)
    owns(t, aid)
    # The board has no working copy and cannot know whether the sha is on main — that
    # check is done by bin/board against origin/main, where git actually exists. Here we
    # only stop something that is NOT a sha from being stored as one: an empty or
    # invented string made `done` go green, and the task stood as merged with nothing
    # landed.
    sha = (b.get("sha") or "").strip()
    if not re.fullmatch(r"[0-9a-f]{7,40}", sha):
        raise Err(400, "sha is missing or is not a git sha")
    db.execute("UPDATE tasks SET merge_sha=?, updated=? WHERE id=?", (sha, now(), tid))
    ev(t["project"], "task/" + tid, "task.merge_verified", aid, sha=sha)
    return {"ok": True}


def deploys(project):
    """Does the manifest declare a deploy for this project?"""
    row = db.execute("SELECT manifest FROM projects WHERE name=?", (project,)).fetchone()
    return bool((jl(row["manifest"], {}) if row and row["manifest"] else {}).get("deploy"))


def task_comment(tid, b):
    """Free text on a task, from human or agent. Stored as an event, not as a column:
    the timeline reads events anyway, and a comment is by definition something that
    happened at a point in time. NEVER shown in `status` or `task list` — those are hot
    paths every agent calls several times per task, and the context budget is hard
    (§6.5)."""
    t = task(tid)
    text = (b.get("text") or "").strip()
    if not text:
        raise Err(400, "empty comment")
    if len(text) > 4000:
        raise Err(400, "the comment is over 4000 characters — put it in the spec instead")
    # T-354: a comment nobody can be held to is refused, not filed as "unknown".
    if as_human(b):
        who = HUMAN
    elif b.get("agent"):
        who = agent(b["agent"])["id"]
    else:
        raise Err(400, "a comment needs an author: send agent, or the human token")
    ev(t["project"], "task/" + tid, "task.comment", who, text=text)
    # A blocked task waits on the human. His comment IS the answer, so it goes back in the
    # queue, unowned, and the next agent reads the comment. Only the human token does
    # this — an agent commenting its own block away would skip §3.7.
    if who == HUMAN and t["status"] == "blocked":
        db.execute("UPDATE tasks SET status='open', owner=NULL, lease_until=NULL, updated=? "
                   "WHERE id=?", (now(), tid))
        db.execute("UPDATE agents SET current_task=NULL WHERE current_task=?", (tid,))
        ev(t["project"], "task/" + tid, "task.unblocked", who, owner=t["owner"],
           note="the human commented on a blocked task")
        return {"ok": True, "by": who, "status": "open"}
    return {"ok": True, "by": who}


def task_deployed(tid, aid, b):
    t = task(tid)
    owns(t, aid)
    ev(t["project"], "task/" + tid, "task.deployed", aid, env=b.get("env", "dev"),
       note=b.get("note"), sha=t["merge_sha"])
    return {"ok": True, "env": b.get("env", "dev")}


def task_done(tid, aid, b):
    t = task(tid)
    # The owner's own task: something done by hand (a key created, a form filed, a test
    # run on the phone). Nothing was merged and nothing is to be deployed. Proven by the
    # human token, not by the `by` field — an agent that could close these could close
    # its own "the owner must look at this" tasks.
    # Not under a PR or a merge: an owner's "done" there would pull the task out from
    # under an agent still landing code for it.
    by_hand = (bool(t["human"]) and as_human(b) and not t["merge_sha"] and not t["pr"]
               and t["status"] in ("open", "orphaned", "blocked", "claimed", "done", "archived"))
    if by_hand:
        if t["status"] in ("done", "archived"):
            raise Err(409, "%s is already %s" % (tid, t["status"]))
        aid = HUMAN
    else:
        owns(t, aid)
    if not by_hand and not t["merge_sha"] and not b.get("no_merge"):
        raise Err(409, "missing merge_verified (use no_merge for docs-only)")
    # Merged code that is not rolled out is not done: it is invisible to the human who is
    # to test it. Requires a deploy event AFTER the merge sha.
    if t["merge_sha"] and deploys(t["project"]):
        seen = db.execute(
            """SELECT 1 FROM events WHERE stream=? AND type='task.deployed'
               AND id > COALESCE((SELECT MAX(id) FROM events WHERE stream=?
                                  AND type='task.merge_verified'), 0)""",
            ("task/" + tid, "task/" + tid)).fetchone()
        if not seen:
            raise Err(409, "the project declares a deploy: run `board task deploy %s` "
                           "(it runs the manifest's command AND reports it) before done. "
                           "Use `board task deployed %s` only when you have already rolled "
                           "out by hand." % (tid, tid), needs_deploy=True)
    db.execute("UPDATE tasks SET status='done', owner=NULL, lease_until=NULL, updated=? WHERE id=?",
               (now(), tid))
    
    db.execute("UPDATE agents SET current_task=NULL WHERE current_task=?", (tid,))
    
    if dict(t).get("routine"):
        r = db.execute("SELECT * FROM routines WHERE project=? AND name=?", (t["project"], t["routine"])).fetchone()
        if r:
            last_run = now()
            interval = parse_interval(r["interval"])
            if interval is None:
                interval = timedelta(days=1)
            next_due = (datetime.fromisoformat(last_run.replace("Z", "+00:00")) + interval).isoformat().replace("+00:00", "Z")
            db.execute("UPDATE routines SET last_run=?, next_due=? WHERE project=? AND name=?",
                       (last_run, next_due, t["project"], t["routine"]))


    ev(t["project"], "task/" + tid, "task.done", aid, sha=t["merge_sha"])
    return {"ok": True}


def task_archive(tid, aid, b):
    """Archive a task (status='archived'). Hidden from /status and ordinary searches."""
    t = task(tid)
    if t["owner"] and t["owner"] != aid and not as_human(b or {}):
        raise Err(409, "the task is owned by %s — cannot be archived while it is being "
                       "worked on" % t["owner"])
    db.execute("UPDATE tasks SET status='archived', owner=NULL, lease_until=NULL, updated=? WHERE id=?",
               (now(), tid))
    
    db.execute("UPDATE agents SET current_task=NULL WHERE current_task=?", (tid,))
    
    if dict(t).get("routine"):
        r = db.execute("SELECT * FROM routines WHERE project=? AND name=?", (t["project"], t["routine"])).fetchone()
        if r:
            last_run = now()
            interval = parse_interval(r["interval"])
            if interval is None:
                interval = timedelta(days=1)
            next_due = (datetime.fromisoformat(last_run.replace("Z", "+00:00")) + interval).isoformat().replace("+00:00", "Z")
            db.execute("UPDATE routines SET last_run=?, next_due=? WHERE project=? AND name=?",
                       (last_run, next_due, t["project"], t["routine"]))

    

    ev(t["project"], "task/" + tid, "task.archived", aid, note=b.get("note"))
    return {"ok": True}


def release(tid, aid, b):
    """Release IS the implementer→coordinator hand-off: a task that stands `in_review`
    keeps its status and merely becomes unowned. Without that, finished work with an open
    PR became invisible to `task next` and locked by `owns()` — deadlock on exactly what
    was worth the most."""
    t = task(tid)
    # The owner of the BOARD can always take a task back. owns() protects agents from
    # each other; it was never meant to leave a person watching a task sit with a live
    # owner that has stopped making progress and no way to free it but the database.
    if not as_human(b or {}):
        owns(t, aid)
    keep = t["status"] if t["status"] == "in_review" else "open"
    db.execute("UPDATE tasks SET status=?, owner=NULL, lease_until=NULL, updated=? WHERE id=?",
               (keep, now(), tid))
    
    db.execute("UPDATE agents SET current_task=NULL WHERE current_task=?", (tid,))
    

    ev(t["project"], "task/" + tid, "task.released", aid, note=b.get("note"))
    return {"ok": True}


# ---------- questions, messages -------------------------------

DUR = {"m": 1, "h": 60, "d": 1440}


def deadline_of(v):
    """`8h`/`45m`/`2d` → ISO. The reaper must never meet something it cannot parse."""
    if not v:
        return None
    v = str(v).strip()
    if v[-1:] in DUR and v[:-1].isdigit():
        return plus(int(v[:-1]) * DUR[v[-1]])
    try:
        ts(v)
    except (ValueError, TypeError):
        raise Err(400, "invalid deadline %r — use ISO-8601 or 8h/45m/2d" % v)
    return v


# An agent ran `board ask show` / `board ask list` and the human got a question "show"
# (Q-303): `ask` has no subcommands, so the first positional became the text. Refuse what
# is plainly a mistyped subcommand rather than put junk on the one list a person reads.
CLI_WORDS = {"show", "list", "ls", "status", "inbox", "answer", "get", "help", "ask", "create"}


def junk_text(text, what):
    """None if `text` can be a question/task title; else the refusal message."""
    words = (text or "").split()
    first = words[0].lower().rstrip("?:.") if words else ""
    # Refused: nothing, a lone command word, or a command word with next to nothing after it
    # ("show", "show Q-1", "ask list"). Short real questions ("Merge it?") must pass.
    if not words or (first in CLI_WORDS and len(words) < (2 if what == "task title" else 3)):
        return ("%s %r looks like a mistyped command, not %s. `board ask` takes ONE full-sentence "
                "question and has no subcommands (use `board status` / `board inbox`); `board "
                "task create` takes a descriptive title." %
                (what, " ".join(words), "a full sentence" if what == "question" else "a title"))


def question_create(b, actor):
    project = b.get("project")
    kind = b.get("kind", "question")
    if not project:
        raise Err(400, "project is missing")
    if kind == "test":
        # The human test stage is gone (T-352): whoever builds a change tests it with the
        # CLI, playwright or test code, and the human tests after deploy.
        raise Err(400, "test cards were removed — test it yourself (CLI, playwright, test "
                       "code); the human tests in dev/prod after deploy")
    if not b.get("text"):
        raise Err(400, "text is missing")
    if not isinstance(b["text"], str):
        raise Err(400, "text must be a string")
    cmds = as_cmds(b.get("cmds"))          # before any write
    if actor not in ("board", HUMAN) and (m := junk_text(b["text"], "question")):
        raise Err(400, m)
    qid = next_id("Q-", "questions")
    db.execute("""INSERT INTO questions (id,project,task,asked_by,kind,text,options,
                  default_answer,deadline,status,cmds,created)
                  VALUES (?,?,?,?,?,?,?,?,?,'open',?,?)""",
               (qid, project, b.get("task"), actor, kind,
                # Both spellings. The column, the status payload and `board status --json`
                # all say `default_answer`; only the request field said `default`. Anyone
                # who read a question and wrote one back used the name they had just seen
                # and lost their default in silence — and a question with no default never
                # self-answers, so the agent blocks on it until a human appears.
                b.get("text"), json.dumps(b.get("options", [])),
                b.get("default") or b.get("default_answer"),
                deadline_of(b.get("deadline")), json.dumps(cmds), now()))
    ev(project, "question/" + qid, "question.asked", actor, kind=kind, task=b.get("task"),
       text=b.get("text"))
    ntfy("❓ %s %s" % (project, b.get("task") or ""), b.get("text", ""),
         "%s/q/%s" % (BASE_URL, qid))
    return {"id": qid, "status": "open"}


def question_answer(qid, answer, who, note="", b=None):
    # An answer signed as the human is taken as the human's decision. The identity must
    # therefore be PROVEN: without this an agent could ask its own question and answer
    # it in the human's name, with nobody looking (T-143).
    if who == HUMAN and not as_human(b or {}):
        raise Err(403, "only the human token can answer as %s; answer under your own "
                       "agent id if you have an opinion about the question" % HUMAN,
                  needs_human_token=True)
    q = db.execute("SELECT * FROM questions WHERE id=?", (qid,)).fetchone()
    if not q:
        raise Err(404, "unknown question %s" % qid)
    # 'defaulted' is the board's own answer, not a human's — an explicit answer must
    # always be allowed to override it. 'answered' on the other hand is a human who has
    # already answered, and THAT must still be a 409 (T-197).
    if q["status"] not in ("open", "defaulted"):
        raise Err(409, "already %s" % q["status"], answer=q["answer"])
    was_defaulted = q["status"] == "defaulted"
    db.execute("UPDATE questions SET status='answered', answer=?, answered_by=?, answered=?, read=0 "
               "WHERE id=?", (answer, who, now(), qid))
    ev(q["project"], "question/" + qid, "question.answered", who, answer=answer,
       **({"overrode_default": q["answer"]} if was_defaulted else {}))
    # T-198: a human who overrides the board's own default must reach the WORK that was
    # done on the guess. Without this the loop does not close: the only delivery path was
    # inbox(), which hits EXACTLY the agent id that asked — and only if it is alive and
    # polls again. A task that finished perfectly normally is not caught by the
    # coordinator fallback (it is scoped to unowned and orphaned ones), so the board
    # "knew" yes while the merged code did no.
    # Same normalization as the SQL in inbox(): a human who confirms the default with
    # "Yes" or "yes " in the free-text field has overridden nothing, and must not trigger
    # a follow-up task at priority 90.
    if (was_defaulted and q["task"]
            and str(answer).strip().lower() != str(q["answer"] or "").strip().lower()):
        t = db.execute("SELECT * FROM tasks WHERE id=?", (q["task"],)).fetchone()
        ev(q["project"], "task/" + q["task"], "task.default_overridden", who,
           question=qid, was=q["answer"], now=answer)
        # Done and merged? Then the answer is new work, not a reopening.
        if t and t["status"] == "done":
            nid = task_create({
                "project": q["project"], "repo": t["repo"], "risk": t["risk"], "priority": 90,
                "title": "overridden default on %s: %s" % (q["task"], str(answer)[:60]),
                "spec": "%s was built and merged on the board's own default %r.\n\n%s "
                        "later answered %r (%s).\n\nOriginal task: %s\nPR: %s\nMerge: "
                        "%s\n\nGo over what was delivered and fix what rests on the "
                        "default."
                        % (q["task"], q["answer"], HUMAN, answer, qid, t["title"], t["pr"],
                           t["merge_sha"])}, "board")
            ev(q["project"], "task/" + q["task"], "task.created", "board", followup=nid["id"])
    return {"id": qid, "answer": answer}


def inbox(aid, q):
    a = agent(aid)
    rows = list(db.execute("SELECT * FROM questions WHERE asked_by=? AND status IN "
                           "('answered','defaulted') AND read=0", (aid,)))
    if q.get("as") == ["coordinator"]:
        # Including already-read answers (read=1): the asker may have died between
        # `inbox` and the next step, and then the answer is otherwise lost forever.
        rows += list(db.execute(
            """SELECT q.* FROM questions q LEFT JOIN tasks t ON t.id=q.task
               WHERE q.project=? AND q.status IN ('answered','defaulted')
               AND q.asked_by<>?
               AND (t.owner IS NULL OR t.status='orphaned'
                    -- T-198: an overridden default must reach the coordinator regardless
                    -- of owner status. The task may have finished perfectly normally, and
                    -- then there is no unowned or orphaned row to hang the answer on.
                    -- Done tasks are already delivered as a follow-up task in the queue,
                    -- so they are not repeated here.
                    -- read=0: here there IS a live recipient, unlike the unowned branch
                    -- above. Without the gate the answer came back in EVERY coordinator
                    -- poll until the task went done.
                    OR (q.read=0 AND q.default_answer IS NOT NULL AND q.answer IS NOT NULL
                        AND TRIM(ulower(q.answer))<>TRIM(ulower(q.default_answer))
                        AND (t.status IS NULL OR t.status NOT IN ('done', 'archived'))))""",
            (a["current_project"], aid)))
    msgs = list(db.execute("SELECT * FROM messages WHERE to_agent=? AND read=0", (aid,)))
    for r in rows:
        db.execute("UPDATE questions SET read=1 WHERE id=?", (r["id"],))
    for m in msgs:
        db.execute("UPDATE messages SET read=1 WHERE id=?", (m["id"],))
    return {"questions": [dict(r) for r in rows], "messages": [dict(m) for m in msgs]}


def message_send(b, actor):
    to = b.get("to")
    if not to:
        raise Err(400, "to is missing")
    agent(to)
    db.execute("INSERT INTO messages (project,to_agent,from_agent,text,task,ts) VALUES (?,?,?,?,?,?)",
               (b.get("project"), to, actor, b.get("text"), b.get("task"), now()))
    ev(b.get("project"), "agent/" + to, "message.sent", actor, task=b.get("task"), text=b.get("text"))
    return {"ok": True}


# ---------- roles ---------------------------------------------------------

def role_spec(role):
    return policy().get("roles", {}).get(role, {})


def qualifies(a, role, project):
    have = caps(a) | agent_grants(a["id"], project)
    for req in role_spec(role).get("requires", []):
        if not any(alt in have for alt in req.split("|")):
            return False
    return True


def ranking(project, role="coordinator"):
    prefer_model = role_spec(role).get("prefer_model", ["fable", "opus", "sonnet"])

    def model_rank(m):
        m = m or ""
        for i, name in enumerate(prefer_model):
            if name in m:
                return i
        return len(prefer_model)

    cands = []
    for a in db.execute("SELECT * FROM agents WHERE current_project=?", (project,)):
        if status_of(a) != "alive" or not qualifies(a, role, project):
            continue
        if a["preference"] and a["preference"] != role:
            continue
        cands.append((model_rank(a["model"]), max(windows_of(a).values() or [100]),
                      a["registered"] or "", a["id"], dict(a)))
    cands.sort(key=lambda c: c[:4])
    return [c[4] for c in cands]


def role_recommendation(project, role="coordinator"):
    r = ranking(project, role)
    if not r:
        return {"role": role, "recommended": None, "reason": "no living qualified agent"}
    top = r[0]
    reason = "%s, quota=%s, registered %s" % (top["model"], windows_of(top) or "unknown",
                                              top["registered"])
    ev(project, "role/" + role, "role.recommended", "board", agent=top["id"], reason=reason)
    return {"role": role, "recommended": top["id"], "reason": reason,
            "order": [a["id"] for a in r]}


def role_holder(project, role):
    r = db.execute("SELECT * FROM roles WHERE project=? AND role=?", (project, role)).fetchone()
    return r


def role_pin(project, role, aid, who=HUMAN, b=None):
    # §3.8: "the human's word wins". That means it must be PROVEN that the human is
    # speaking — otherwise an agent pins itself as pinned_by=<human> and becomes
    # untouchable.
    human_only(b or {}, "pinning a role")
    agent(aid)
    db.execute("DELETE FROM roles WHERE project=? AND role=?", (project, role))
    db.execute("INSERT INTO roles (project,role,agent,source,pinned_by,since,lease_until) "
               "VALUES (?,?,?,'pinned',?,?,NULL)", (project, role, aid, who, now()))
    ev(project, "role/" + role, "role.pinned", who, agent=aid)
    return {"role": role, "agent": aid, "source": "pinned"}


def role_unpin(project, role, b=None, who=HUMAN):
    human_only(b or {}, "removing a pin")
    db.execute("DELETE FROM roles WHERE project=? AND role=? AND source='pinned'", (project, role))
    ev(project, "role/" + role, "role.unpinned", who)
    return {"ok": True}


def role_claim(project, role, aid):
    a = agent(aid, alive_only=True)
    same_project(a, project)
    if not qualifies(a, role, project):
        raise Err(409, "missing capabilities for %s" % role,
                  requires=role_spec(role).get("requires", []))
    if not role_spec(role).get("singleton"):
        db.execute("INSERT OR REPLACE INTO roles (project,role,agent,source,since,lease_until) "
                   "VALUES (?,?,?,'elected',?,NULL)", (project, role, aid, now()))
        ev(project, "role/" + role, "role.claimed", aid)
        return {"role": role, "agent": aid}
    held = role_holder(project, role)
    if held and held["agent"] != aid:
        h = db.execute("SELECT * FROM agents WHERE id=?", (held["agent"],)).fetchone()
        hstatus = status_of(h) if h else "dead"
        if held["source"] == "pinned" and hstatus in ("alive", "stale", "stalled"):
            raise Err(409, "the role is pinned to %s" % held["agent"], holder=held["agent"])
        if held["source"] != "pinned" and hstatus == "alive":
            raise Err(409, "the role has a living holder", holder=held["agent"])
    rec = role_recommendation(project, role)
    if rec["recommended"] and rec["recommended"] != aid:
        raise Err(409, "the ranking points at someone else", recommended=rec["recommended"],
                  reason=rec["reason"])
    db.execute("DELETE FROM roles WHERE project=? AND role=?", (project, role))
    db.execute("INSERT INTO roles (project,role,agent,source,since,lease_until) "
               "VALUES (?,?,?,'elected',?,NULL)", (project, role, aid, now()))
    ev(project, "role/" + role, "role.claimed", aid, reason=rec["reason"])
    ntfy("👑 %s: %s is coordinator" % (project, aid), rec["reason"], "%s/status" % BASE_URL)
    return {"role": role, "agent": aid, "source": "elected"}


# ---------- reaper --------------------------------------------------------

def reap():
    """Dead agents, expired leases, defaulted questions. Runs every minute."""
    for a in db.execute("SELECT * FROM agents WHERE status<>'finished'").fetchall():
        st = status_of(a)
        if st != a["status"]:
            db.execute("UPDATE agents SET status=? WHERE id=?", (st, a["id"]))
            if st == "dead":
                ev(a["current_project"], "agent/" + a["id"], "agent.presumed_dead", "board",
                   last_seen=a["last_seen"])
                for r in db.execute("SELECT * FROM roles WHERE agent=?", (a["id"],)).fetchall():
                    db.execute("DELETE FROM roles WHERE project=? AND role=? AND agent=?",
                               (r["project"], r["role"], a["id"]))
                    ev(r["project"], "role/" + r["role"], "role.released", "board",
                       agent=a["id"], reason="dead")
                    if r["role"] == "coordinator":
                        ntfy("💀 %s: coordinator %s dead" % (r["project"], a["id"]),
                             "the role is free", "%s/status" % BASE_URL)
    dead = {r["id"] for r in db.execute("SELECT id FROM agents WHERE status IN ('dead','finished')")}
    for t in db.execute("SELECT * FROM tasks WHERE status NOT IN ('done','open','orphaned','archived')").fetchall():
        # `blocked` is a documented wait, not a stop: it waits on a human for hours and
        # must not be orphaned by the lease running out. If the owner dies (dead/finished)
        # it must still be takeable.
        expired = (t["lease_until"] and mins_since(t["lease_until"]) > 0
                   and t["status"] != "blocked")
        # An unowned row in an owner state is impossible: nobody can claim it (wrong
        # status), and everything else requires ownership. Then it is wedged forever.
        # Release it.
        stuck = t["owner"] is None and t["status"] in ("claimed", "merging")
        if expired or stuck or (t["owner"] in dead):
            db.execute("UPDATE tasks SET status='orphaned', owner=NULL, "
                       "updated=? WHERE id=?", (now(), t["id"]))
            db.execute("UPDATE agents SET current_task=NULL WHERE current_task=?", (t["id"],))
            ev(t["project"], "task/" + t["id"], "task.orphaned", "board", was_owner=t["owner"])
    for q in db.execute("SELECT * FROM questions WHERE status='open' AND kind='question' "
                        "AND deadline IS NOT NULL").fetchall():
        try:
            overdue = mins_since(q["deadline"]) > 0
        except (ValueError, TypeError):        # old row from before the validation
            db.execute("UPDATE questions SET deadline=NULL WHERE id=?", (q["id"],))
            continue
        if overdue and q["default_answer"]:
            db.execute("UPDATE questions SET status='defaulted', answer=?, answered_by='board', "
                       "answered=?, read=0 WHERE id=?", (q["default_answer"], now(), q["id"]))
            ev(q["project"], "question/" + q["id"], "question.defaulted", "board",
               answer=q["default_answer"])
            ntfy("⏱ %s: the board answered %r on %s" % (q["project"], q["default_answer"], q["id"]),
                 "the deadline passed — you can still override the answer",
                 "%s/q/%s" % (BASE_URL, q["id"]))
    
    for r in db.execute("SELECT * FROM routines WHERE status='open'").fetchall():
        is_due = False
        if r["next_due"] and mins_since(r["next_due"]) >= 0:
            is_due = True
        elif not r["next_due"] and not r["last_run"]:
            is_due = True
        
        if is_due:
            open_task = db.execute("SELECT id FROM tasks WHERE project=? AND routine=? AND status NOT IN ('done','archived','orphaned')", (r["project"], r["name"])).fetchone()
            if not open_task:
                b = {
                    "project": r["project"],
                    "title": r["title"] or r["name"],
                    "spec": r["spec"] or "Automated routine task",
                    "repo": r["repo"],
                    "priority": r["priority"] if r["priority"] is not None else 50,
                    "routine": r["name"]
                }
                tid = task_create(b, "board")["id"]
                ntfy("⏰ %s: routine %s is due" % (r["project"], r["title"]), "Spawned task %s" % tid, "%s/t/%s" % (BASE_URL, tid))

    db.commit()
    return {"ok": True}


def reap_all():
    """Every workspace, one after the other — each is its own board with its own leases."""
    for name in ws_names():
        use_ws(name)
        reap()


def reaper_loop():
    while True:
        time.sleep(REAP_INTERVAL)
        try:
            with LOCK:
                reap_all()
        except Exception as e:                       # the board must never die of the reaper
            print("reaper:", e, flush=True)


# ---------- status --------------------------------------------------------

# What the night band draws. Four marks, four meanings, and they reuse the colours the
# rest of the board already assigns: landed is green, stopped is red, waiting on you is
# amber. Nothing else earns a mark — a band with fifteen kinds of dot is a log, and the
# log is already one click away on the task.
RIBBON_KINDS = {"task.done": "landed", "task.blocked": "stopped",
                "agent.presumed_dead": "stopped", "question.asked": "asked"}
RIBBON_HOURS = 12


def ribbon_events(project, hours=RIBBON_HOURS):
    """What happened in this project over the last `hours`, for the band at the top.

    The board is read in the morning by someone whose fleet worked all night, and until
    now the page carried no time at all: it could say what IS, never what HAPPENED. The
    event log has always held the answer and was never drawn.

    Indexed by events(type, project, id) — four seeks, not a scan of the log."""
    since = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat().replace("+00:00", "Z")
    out = []
    # DESC, then put back in order. `ORDER BY ts LIMIT 300` truncates from the far end:
    # a project with more than 300 of these in twelve hours would have rendered its
    # OLDEST ones and left the last few hours — the part a morning reader opens the board
    # for — silently empty.
    for r in db.execute(
            "SELECT ts, type, stream FROM events WHERE project=? AND ts>=? AND type IN (%s) "
            "ORDER BY ts DESC LIMIT 300" % ",".join("?" * len(RIBBON_KINDS)),
            [project, since] + list(RIBBON_KINDS)):
        out.append({"ts": r["ts"], "kind": RIBBON_KINDS[r["type"]], "type": r["type"],
                    "ref": r["stream"].split("/", 1)[-1] if "/" in r["stream"] else r["stream"]})
    return out[::-1]



def milestones(project):
    """How far each milestone has come: tasks and points, closed against total.

    Closed is done or archived — a task dropped from a milestone should be moved out of
    it, not left to count as open for ever. Only milestones with something still open
    are shown: a finished one is history, and the band is for what is in progress."""
    out = []
    for r in db.execute(
            "SELECT milestone, COUNT(*) n, SUM(status IN ('done','archived')) closed, "
            "SUM(COALESCE(estimate,0)) pts, "
            "SUM(CASE WHEN status IN ('done','archived') THEN COALESCE(estimate,0) END) pts_closed, "
            "MIN(created) since FROM tasks WHERE project=? AND milestone IS NOT NULL "
            "GROUP BY milestone HAVING closed < n ORDER BY since", (project,)):
        out.append({"name": r["milestone"], "tasks": r["n"], "closed": r["closed"] or 0,
                    "points": r["pts"] or 0, "points_closed": r["pts_closed"] or 0})
    return out


def status(project=None):
    with NTFY_LOCK:
        fails = ntfy_failures_since_success
    out = {"generated": now(), "projects": [], "ntfy_failures_since_success": fails}
    names = [project] if project else [r["name"] for r in db.execute(
        "SELECT name FROM projects ORDER BY name")]
    for name in names:
        p = db.execute("SELECT * FROM projects WHERE name=?", (name,)).fetchone()
        if not p:
            continue
        agents = []
        for a in db.execute("SELECT * FROM agents WHERE current_project=? AND status<>'finished'", (name,)):
            d = dict(a)
            d["status"] = status_of(a)
            d["roles"] = [r["role"] for r in db.execute(
                "SELECT role FROM roles WHERE project=? AND agent=?", (name, a["id"]))]
            d["grants"] = sorted(agent_grants(a["id"], name))
            d["budget"] = jl(a["budget"])
            # the board answers in full: if `stop` is set, the agent must stop. Thresholds
            # belong here, not spread across every SKILL that reads the board (T-164).
            d["stop"] = agent_stop(a, name)
            d["effective_ceilings"] = effective_ceilings(
                a, {win_name(k): v for k, v in budget(name)["ceilings"].items()})
            # T-278: same idea for silence — surfaced here so the human sees it on the
            # board and the agent sees it in `status --me`, instead of it only ever
            # having existed in the chat.
            sm = d["silent_min"] = silent_min(a)
            d["nudge"] = ("you have been silent %d min on %s — post `board task "
                          "progress` with what you found before you go quiet again"
                          % (sm, a["current_task"])) if sm is not None and sm >= SILENT_MIN else None
            agents.append(d)
        costs = task_costs(name)
        # When anything last happened to each task — a comment or a progress note counts,
        # which `updated` does not (it moves only with the row's own columns).
        # MAX(id) is read off the events(project, stream, id) index alone; ts is then one
        # row per task, not one per event, under the global lock.
        touched = {r["stream"][5:]: r["ts"] for r in db.execute(
            "SELECT e.stream, e.ts FROM events e JOIN (SELECT MAX(id) id FROM events "
            "WHERE project=? AND stream >= 'task/' AND stream < 'task0' GROUP BY stream) m "
            "ON e.id = m.id", (name,))}
        out["projects"].append({
            # The fold over this project's dispatch events, done ONCE. The HTML reads it
            # again for the done rows it draws; a second call here is a second scan of
            # the event log on every page render, under the global lock.
            "costs": costs,
            "name": name, "phase": p["phase"], "goal": p["goal"], "paused": p["paused"],
            "repos": project_repos(jl(p["manifest"], {}) if p["manifest"] else {}, name),
            "wip": wip_limit(name), "unreviewed": unreviewed(name),
            "ribbon": ribbon_events(name),
            "agents": agents,
            # /status is an overview for the human: show the Claude fleet's numbers, which
            # are what drive the stop rules for most of the agents.
            "budget": dict(budget(name), windows=quota_max()),
            # The cost travels with the task, not in a separate section: "what has this
            # one already spent" is read next to "how big did we think it was", or it is
            # not read at all.
            "tasks": [dict(brief(t), cost=costs.get(t["id"]), waiting_on=waiting_on(t),
                           last_activity=touched.get(t["id"]) or t["updated"])
                      for t in db.execute(
                "SELECT * FROM tasks WHERE project=? AND status NOT IN ('done', 'archived') "
                "ORDER BY priority DESC, created", (name,))],
            "milestones": milestones(name),
            "questions": [dict(q) for q in db.execute(
                "SELECT * FROM questions WHERE project=? AND status='open' ORDER BY created", (name,))],
            # the board answered itself (the deadline ran out) — still overridable by a
            # human, so it must be visible without being mixed into "open" and confusing
            # existing readers
            "questions_defaulted": [dict(q) for q in db.execute(
                "SELECT * FROM questions WHERE project=? AND status='defaulted' ORDER BY created", (name,))],
            "roles": [dict(r) for r in db.execute("SELECT * FROM roles WHERE project=?", (name,))],
        })
    return out


# ---------- markdown ------------------------------------------------------
#
# The board renders text somebody else wrote: a task spec, a plan, a question, a comment.
# Until now all of it was escaped and printed flat, so a spec with headings and a list
# arrived as one grey wall and the structure its author gave it was thrown away.
#
# Stdlib only, like the rest of the board (DESIGN.md §10) — and deliberately a SUBSET.
# The rule that makes it safe is the order: the text is escaped FIRST and the markup is
# built out of the escaped text afterwards, so nothing an agent writes can become an
# element. `<script>` in a spec is `&lt;script&gt;` before this code ever looks at it.
# That is also why every pattern below matches on escaped text (`&lt;`, `&amp;`) and why
# the only href that survives is one this file wrote.
MD_LINK = re.compile(r"\[([^\]\n]{1,200})\]\(([^)\s]{1,500})\)")
MD_CODE = re.compile(r"(`[^`\n]+`)")
MD_BOLD = re.compile(r"\*\*([^*\n]{1,300})\*\*")
MD_ITAL = re.compile(r"(?<![*\w])\*([^*\n]{1,300})\*(?!\w)")
MD_ITAL_ = re.compile(r"(?<![_\w])_([^_\n]{1,300})_(?!\w)")
MD_HEAD = re.compile(r"^(#{1,4})\s+(.*)$")
MD_ULI = re.compile(r"^(\s*)[-*+]\s+(.*)$")
MD_OLI = re.compile(r"^(\s*)\d{1,3}[.)]\s+(.*)$")
MD_HR = re.compile(r"^\s*([-*_])(\s*\1){2,}\s*$")
MD_FENCE = re.compile(r"^\s*```+\s*([A-Za-z0-9_+-]*)\s*$")


def md_href(url):
    """The only links that survive are ones that go somewhere over http.

    `[click](javascript:…)` is the reason: a scheme check here is what keeps a task spec
    from shipping a script as a link. Relative paths are allowed because the board links
    to its own pages; anything else is left as plain text by the caller."""
    u = url.strip()
    if any(c in u for c in "\\<>\"'") or any(ord(c) < 0x20 or ord(c) == 0x7f for c in u):
        return None          # a backslash is normalised to "/" — "/\evil.com" is off-site
    low = u.lower()
    if low.startswith("http://") or low.startswith("https://"):
        return u
    if u.startswith("/") and not u.startswith("//"):
        return u
    return None


def md_inline(esc, links=True):
    """Inline marks, on text that is ALREADY escaped.

    Code spans are lifted out first and put back untouched: a backticked `**x**` is a
    literal in every markdown there is, and treating it as bold is how a spec that
    documents markdown ends up rendering its own examples."""
    out = []
    for i, part in enumerate(MD_CODE.split(esc)):
        if i % 2:
            out.append("<code>%s</code>" % part[1:-1])
            continue

        def link(m):
            if not links:
                # Inside something that is ITSELF a link — the one-line question under a
                # task row — an <a> would close the outer one at its start tag: the rest
                # of the text falls out of the row's click target, and the target becomes
                # whatever the agent wrote. The words stay, the anchor does not.
                return m.group(1)
            href = md_href(m.group(2))
            if not href:
                return m.group(0)          # not a link: leave the source text standing
            return "<a class='%s' href='%s' rel='noreferrer'>%s</a>" % (LINK, href, m.group(1))
        part = MD_LINK.sub(link, part)
        part = MD_BOLD.sub(r"<b>\1</b>", part)
        part = MD_ITAL.sub(r"<i>\1</i>", part)
        part = MD_ITAL_.sub(r"<i>\1</i>", part)
        out.append(part)
    return "".join(out)


def md_list(lines, start):
    """One list, from `start`, returning the markup and the line it stopped at. Handles
    one level of nesting — deeper than that is an outline, and an outline in a task spec
    is a sign the task wants splitting, not that the renderer wants features."""
    ordered = bool(MD_OLI.match(lines[start]))
    # The indent the list itself starts at. A list written indented under a lead-in line —
    # "PLAN:" and then two-space bullets, which is what SKILL.md step 4 asks for — has no
    # parent item to nest under, and measuring nesting from column 0 meant the first item
    # matched no branch at all: md_list returned `start`, md() never advanced, and the
    # page hung and grew until the process died. Nesting is relative to where the list
    # begins, and md() will not accept a non-advancing return either way.
    base = len((MD_OLI.match(lines[start]) or MD_ULI.match(lines[start])).group(1))
    items, i, sub = [], start, []
    while i < len(lines):
        m = MD_OLI.match(lines[i]) if ordered else MD_ULI.match(lines[i])
        other = MD_ULI.match(lines[i]) if ordered else MD_OLI.match(lines[i])
        if m and len(m.group(1)) - base < 2:
            if sub:
                items[-1] += "<ul>%s</ul>" % "".join("<li>%s</li>" % s for s in sub)
                sub = []
            items.append(md_inline(m.group(2)))
        elif (m or other) and len((m or other).group(1)) - base >= 2 and items:
            sub.append(md_inline((m or other).group(2)))
        elif other and len(other.group(1)) - base < 2:
            break            # the other kind of list at this level starts a list of its own
        elif lines[i].strip() and items and not MD_HEAD.match(lines[i]) \
                and not MD_FENCE.match(lines[i]) and not MD_HR.match(lines[i]) \
                and not lines[i].lstrip().startswith("&gt; "):
            # A lazy continuation — markdown lets a wrapped line keep belonging to the
            # item above it. Everything that starts a block of its own is excluded, or a
            # rule or a quote written straight after a list is swallowed into the list.
            items[-1] += " " + md_inline(lines[i].strip())
        else:
            break
        i += 1
    if sub:
        items[-1] += "<ul>%s</ul>" % "".join("<li>%s</li>" % s for s in sub)
    tag = "ol" if ordered else "ul"
    return "<%s>%s</%s>" % (tag, "".join("<li>%s</li>" % x for x in items), tag), i


def md(text, inline=False, links=True, number=True):
    """Markdown, for text the board did not write.

    `inline=True` gives the marks only — for a title or a goal, which live inside a line
    the page has already laid out and must not suddenly contain a heading."""
    if not text:
        return ""
    esc = escape(str(text).replace("\0", "")).replace("\r\n", "\n").replace("\r", "\n")
    if inline:
        return md_inline(esc.replace("\n", " "), links)
    lines, out, i = esc.split("\n"), [], 0
    while i < len(lines):
        line = lines[i]
        fence = MD_FENCE.match(line)
        if fence:
            body, i = [], i + 1
            while i < len(lines) and not MD_FENCE.match(lines[i]):
                body.append(lines[i])
                i += 1
            i += 1                                   # the closing fence, if there is one
            # One block, one Kopier button (see COPY_JS). `\0` is replaced below once we know
            # how many blocks there are, so "2/3" lets the owner paste them in order.
            if fence.group(1).lower() == "mermaid":
                # Drawn in the browser by /static/mermaid.min.js; the escaped source is
                # mermaid's input (it reads textContent) and stays readable if it fails.
                out.append("<pre class='mermaid'>%s</pre>" % "\n".join(body))
            else:
                out.append(cb_block(fence.group(1).lower(), "\n".join(body)))
            continue
        if not line.strip():
            i += 1
            continue
        if MD_HR.match(line):
            out.append("<hr>")
            i += 1
            continue
        h = MD_HEAD.match(line)
        if h:
            lvl = min(len(h.group(1)) + 2, 6)        # a spec's "#" is not the page's h1
            out.append("<h%d>%s</h%d>" % (lvl, md_inline(h.group(2).strip()), lvl))
            i += 1
            continue
        if MD_ULI.match(line) or MD_OLI.match(line):
            block, nxt = md_list(lines, i)
            out.append(block)
            # Never trust a helper to advance. If one ever fails to, this costs a line;
            # the version without it cost the whole board — the loop appended an empty
            # list forever and the process grew until it was killed.
            i = nxt if nxt > i else i + 1
            continue
        if line.lstrip().startswith("&gt; "):
            quote = []
            while i < len(lines) and lines[i].lstrip().startswith("&gt;"):
                quote.append(lines[i].lstrip()[4:].lstrip())
                i += 1
            out.append("<blockquote>%s</blockquote>" % md_inline(" ".join(quote)))
            continue
        para = []
        while i < len(lines) and lines[i].strip() and not MD_HEAD.match(lines[i]) \
                and not MD_ULI.match(lines[i]) and not MD_OLI.match(lines[i]) \
                and not MD_FENCE.match(lines[i]) and not MD_HR.match(lines[i]) \
                and not lines[i].lstrip().startswith("&gt; "):
            para.append(lines[i].strip())
            i += 1
        out.append("<p>%s</p>" % md_inline("<br>".join(para)))
    return number_blocks("".join(out)) if number else "".join(out)


CB_SLOT = "\0%s\0" % secrets.token_hex(8)     # md() strips every NUL from its input, and the
                                              # rest is unguessable, so text cannot forge it


def cb_block(lang, escaped_body):
    """One code block with its Kopier button. `escaped_body` is already HTML-escaped, and
    is the ONLY thing the button copies. CB_SLOT is where "i/n" goes (number_blocks)."""
    return ("<div class='cb' data-lang='%s'><div class='cb-bar'><span>%s%s</span>"
            "<button type='button' class='btn btn-outline' data-copy>Kopier</button></div>"
            "<pre><code>%s</code></pre></div>" % (lang, lang or "kode", CB_SLOT, escaped_body))


def number_blocks(html):
    """"sh 2/3" on every code block, so the owner can paste them in order. Run over a
    whole page when several md() calls (spec, commands, notes) share it, so the labels
    are unique and in reading order."""
    n = html.count(CB_SLOT)
    k = [0]

    def lab(_):
        k[0] += 1
        return " %d/%d" % (k[0], n) if n > 1 else ""
    return re.sub(re.escape(CB_SLOT), lab, html)


def prose(text, cls="", number=True):
    """A block of somebody else's text, in a container the stylesheet can reach."""
    body = md(text, number=number)
    if not body:
        return ""
    return "<div class='%s'>%s</div>" % (("md " + cls).strip(), body)


# ---------- HTML ----------------------------------------------------------

# The stylesheet is built by ui/build.sh and is CHECKED IN as board.css: the board is
# stdlib-only Python in production, and the CSP (default-src 'none') lets no CDN in. The
# filename carries the content hash, so the pages can be cached forever on the phone and
# still come back new after a deploy — they are opened from ntfy notifications.
CSS_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "board.css")
try:
    CSS_BYTES = open(CSS_PATH, "rb").read()
except OSError:
    CSS_BYTES = b""
    sys.stderr.write("board.css is missing at %s — the pages will be unstyled. "
                     "Run ui/build.sh.\n" % CSS_PATH)
CSS_URL = "/board.%s.css" % hashlib.sha256(CSS_BYTES).hexdigest()[:12]

WRAP = "mx-auto w-full max-w-6xl px-4 pb-24 pt-4 sm:px-6"
LINK = "underline decoration-base-300 decoration-2 underline-offset-4 hover:decoration-warning"
MONO = "font-mono tabular-nums"
DIM = "text-base-content/60"
LBL = "mt-6 mb-1 text-sm text-base-content/60"


# Applied BEFORE the first paint, which is the whole reason this is its own script and
# lives in <head>. VERIFIED in board.css: daisyUI guards the dark rules with
# `@media (prefers-color-scheme:dark){:root:not([data-theme])}` and emits
# `[data-theme=board-dark]` unguarded — so an explicit choice on <html> overrides the
# operating system in BOTH directions and needs no stylesheet change at all. Set from the
# bottom of the page instead, and the browser paints the wrong theme and then swaps it:
# a flash of exactly the thing the setting exists to prevent.
#
# It also handles its own clicks, by delegation on `document`, so the toggle works on
# every page — the question and task pages carry the header too, and only /status and /t
# get the filter script.
THEME_JS = """
(function(){
var K='board:theme';
function get(){try{return localStorage.getItem(K)||'system';}catch(e){return 'system';}}
function apply(t){
  var r=document.documentElement;
  if(t==='light'||t==='dark')r.setAttribute('data-theme','board-'+t);
  else r.removeAttribute('data-theme');
  var b=document.querySelectorAll('[data-theme-set]');
  for(var i=0;i<b.length;i++){
    b[i].setAttribute('aria-pressed', b[i].getAttribute('data-theme-set')===t?'true':'false');
  }
}
apply(get());
var L='board:layout';
function lay(){try{return localStorage.getItem(L)||'a';}catch(e){return 'a';}}
function layApply(v){
  var r=document.documentElement;r.classList.remove('lay-a','lay-b');r.classList.add('lay-'+v);
  var b=document.querySelectorAll('[data-lay-set]');
  for(var i=0;i<b.length;i++)b[i].setAttribute('aria-pressed',b[i].getAttribute('data-lay-set')===v?'true':'false');
}
layApply(lay());
document.addEventListener('click',function(e){
  var el=e.target&&e.target.closest?e.target.closest('[data-lay-set]'):null;
  if(!el)return;
  var v=el.getAttribute('data-lay-set');
  try{localStorage.setItem(L,v);}catch(err){}
  layApply(v);
});
document.addEventListener('DOMContentLoaded',function(){
  layApply(lay());
  var pj=document.querySelector('[data-focus-project]');
  try{
    if(pj)localStorage.setItem('board:last-project',pj.getAttribute('data-focus-project'));
    var last=localStorage.getItem('board:last-project');
    var h=document.querySelectorAll('a[data-board-home]');
    for(var i=0;last&&i<h.length;i++)h[i].setAttribute('href','/p/'+encodeURIComponent(last));
  }catch(err){}
});
document.addEventListener('click',function(e){
  var el=e.target&&e.target.closest?e.target.closest('[data-theme-set]'):null;
  if(!el)return;
  e.preventDefault();
  var t=el.getAttribute('data-theme-set');
  try{localStorage.setItem(K,t);}catch(err){}
  apply(t);
});
document.addEventListener('DOMContentLoaded',function(){apply(get());});
function reset(){
  var a=document.querySelectorAll('input[data-autosubmit],input[data-reveal]');
  for(var i=0;i<a.length;i++){
    var f=a[i].form;
    if(f&&f._t)clearInterval(f._t);
    a[i].checked=false;a[i].disabled=false;
    var n=f&&f.querySelector('[data-undo-note]');if(n)n.hidden=true;
    var b=f&&f.querySelector('[data-reveal-btn]');if(b)b.hidden=true;
  }
}
window.addEventListener('pageshow',reset);
document.addEventListener('DOMContentLoaded',reset);
document.addEventListener('change',function(e){
  var el=e.target,f=el&&el.form;
  if(!f||!el.matches)return;
  if(el.matches('input[data-reveal]')){
    var b=f.querySelector('[data-reveal-btn]');if(b)b.hidden=!el.checked;
  }else if(el.matches('input[data-autosubmit]')){
    var n=f.querySelector('[data-undo-note]'),c=n.querySelector('b'),s=4;
    clearInterval(f._t);
    if(!el.checked){n.hidden=true;return;}
    n.hidden=false;c.textContent=s;
    f._t=setInterval(function(){
      s--;c.textContent=s;
      if(s<=0){clearInterval(f._t);f.submit();el.disabled=true;}
    },1000);
  }
});
document.addEventListener('click',function(e){
  var u=e.target&&e.target.closest?e.target.closest('[data-undo]'):null;
  if(!u)return;
  var f=u.form,x=f.querySelector('input[data-autosubmit]');
  clearInterval(f._t);x.checked=false;f.querySelector('[data-undo-note]').hidden=true;
});
})();
"""
COPY_JS = r"""
(function(){
var KW={sh:'if then else elif fi for while do done case esac in function export cd echo git kubectl docker sudo curl board gradle npm make',
 yaml:'true false null yes no',json:'true false null',
 sql:'select from where insert into values update set delete create table alter drop join left right on and or not null order by group limit as',
 kotlin:'fun val var class object if else when for while return import package null true false is in override private'};
KW.bash=KW.sh;KW.zsh=KW.sh;KW.yml=KW.yaml;KW.kt=KW.kotlin;
function esc(s){return s.replace(/[.*+?^${}()|[\]\\\/]/g,'\\$&');}
function hl(code,lang){
  if(!Object.prototype.hasOwnProperty.call(KW,lang))return;var kw=KW[lang];
  var com=(lang==='sql')?'--.*':(lang==='kotlin'||lang==='kt')?'\\/\\/.*':(lang==='json')?'(?!)':'(?:^|\\s)#.*';
  var re=new RegExp('('+com+')|("(?:\\\\.|[^"\\\\\\n])*"|\'[^\'\\n]*\')|(\\$\\{?\\w+\\}?)|(\\b(?:'+kw.split(' ').map(esc).join('|')+')\\b)|(\\b\\d+\\b)|((?:^|\\s)--?[a-zA-Z][\\w-]*)',
    lang==='sql'?'gim':'gm');
  var t=code.textContent,out=document.createDocumentFragment(),last=0,m,cls=['c','s','v','k','n','f'];
  while((m=re.exec(t))){
    if(!m[0])break;
    for(var i=1;i<7;i++)if(m[i]!==undefined)break;
    if(m.index>last)out.appendChild(document.createTextNode(t.slice(last,m.index)));
    var sp=document.createElement('span');sp.className='tk-'+cls[i-1];sp.textContent=m[0];out.appendChild(sp);
    last=m.index+m[0].length;
  }
  out.appendChild(document.createTextNode(t.slice(last)));
  code.textContent='';code.appendChild(out);
}
function init(){
  var b=document.querySelectorAll('.cb');
  for(var i=0;i<b.length;i++)hl(b[i].querySelector('code'),b[i].getAttribute('data-lang'));
}
if(document.readyState==='loading')document.addEventListener('DOMContentLoaded',init);else init();
document.addEventListener('click',function(e){
  var b=e.target.closest?e.target.closest('[data-copy]'):null;
  if(!b)return;
  var t=b.closest('.cb').querySelector('code').textContent;
  function done(){b.textContent='Kopiert \u2713';setTimeout(function(){b.textContent='Kopier';},1500);}
  function fail(){b.textContent='Kopiering feilet';setTimeout(function(){b.textContent='Kopier';},1500);}
  function old(){var a=document.createElement('textarea');a.value=t;a.style.position='fixed';a.style.opacity='0';
    document.body.appendChild(a);a.select();var ok=false;try{ok=document.execCommand('copy');}catch(x){}ok?done():fail();document.body.removeChild(a);}
  if(navigator.clipboard&&navigator.clipboard.writeText)navigator.clipboard.writeText(t).then(done,old);else old();
});
})();
"""
THEME_JS += COPY_JS
THEME_CSS = """<style>
.cb{margin:.65rem 0;border:1px solid var(--color-base-300);border-radius:.5rem;overflow:hidden}
.cb-bar{display:flex;justify-content:space-between;align-items:center;padding:.15rem .5rem;
  background:var(--color-base-200);font-size:.75rem;opacity:.9}
.cb-bar .btn{min-height:1.5rem;height:1.5rem;padding:0 .5rem;font-size:.75rem}
.cb pre{margin:0!important;border:0!important;border-radius:0!important}
.tk-c{color:var(--color-base-content);opacity:.55;font-style:italic}.tk-s{color:var(--color-success)}
.tk-v{color:var(--color-info)}.tk-k{color:var(--color-secondary);font-weight:600}
.tk-n{color:var(--color-warning)}.tk-f{color:var(--color-accent)}
</style>"""
THEME_SHA = "'sha256-%s'" % base64.b64encode(
    hashlib.sha256(THEME_JS.encode()).digest()).decode()
THEME = THEME_CSS + "<script>%s</script>" % THEME_JS


def theme_toggle():
    """Follow the system, or say otherwise. Three states and not a switch, because
    "follow the system" is a real answer and a two-state switch cannot express it — once
    you flip a switch you have opted out of the operating system forever without being
    told that is what you did."""
    return ("<div class='themer' role='group' aria-label='colour theme'>%s</div>"
            % "".join("<button type='button' class='th' data-theme-set='%s' "
                      "aria-pressed='false'>%s</button>" % (k, lbl)
                      for k, lbl in (("system", "auto"), ("light", "light"), ("dark", "dark"))))


# Mermaid is ~2.5 MB: too big for the ConfigMap that carries board.py (1 MiB), so k8s
# fetches a pinned, sha256-checked copy into a volume at pod start (k8s/board.yaml) and
# the board serves it as 'self'. Missing file = diagrams stay as readable source.
MERMAID_PATH = os.environ.get("BOARD_MERMAID", os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "ui", "node_modules", "mermaid", "dist",
    "mermaid.min.js"))
UI_DIR = os.environ.get("BOARD_UI_DIR", os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "web", "build"))
_UI_CSP_CACHE = {}
_V2_MIME = {
    ".html": "text/html; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".mjs": "application/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".ico": "image/x-icon",
    ".woff2": "font/woff2",
    ".webp": "image/webp",
    ".txt": "text/plain; charset=utf-8",
}


def v2_content_type(fpath):
    ext = os.path.splitext(fpath)[1].lower()
    return _V2_MIME.get(ext) or mimetypes.guess_type(fpath)[0] or "application/octet-stream"


def v2_csp(index_path):
    """Dedicated CSP for the /v2/* SvelteKit SPA: hashes every inline <script> in
    index.html so strict CSP holds without 'unsafe-inline' on script-src. Never used on
    legacy HTML routes."""
    try:
        st = os.stat(index_path)
        key = (index_path, st.st_mtime_ns, st.st_size)
    except OSError:
        key = None
    if key and key in _UI_CSP_CACHE:
        return _UI_CSP_CACHE[key]
    hashes = []
    if key:
        try:
            with open(index_path, "r", encoding="utf-8") as f:
                html_txt = f.read()
            for m in re.finditer(r"<script(?![^>]*\bsrc=)[^>]*>(.*?)</script>",
                                 html_txt, re.S | re.I):
                h = base64.b64encode(hashlib.sha256(m.group(1).encode("utf-8")).digest()).decode()
                hashes.append("'sha256-%s'" % h)
        except OSError:
            pass
    script_src = "'self'" + (" " + " ".join(hashes) if hashes else "")
    csp = ("default-src 'self'; connect-src 'self'; style-src 'self' 'unsafe-inline'; "
           "script-src %s; img-src 'self' data:; font-src 'self'; form-action 'self'"
           % script_src)
    if key:
        _UI_CSP_CACHE.clear()
        _UI_CSP_CACHE[key] = csp
    return csp
MERMAID_INIT_JS = """
document.addEventListener('DOMContentLoaded',function(){
  if(!window.mermaid)return;
  var t=document.documentElement.getAttribute('data-theme');
  var dark=t?t==='board-dark':matchMedia('(prefers-color-scheme: dark)').matches;
  mermaid.initialize({startOnLoad:false,securityLevel:'strict',theme:dark?'dark':'default'});
  mermaid.run({querySelector:'pre.mermaid'});
});
"""
MERMAID_SHA = "'sha256-%s'" % base64.b64encode(
    hashlib.sha256(MERMAID_INIT_JS.encode()).digest()).decode()
try:  # read once at start: the initContainer has fetched the file before board.py runs
    with open(MERMAID_PATH, "rb") as _f:
        MERMAID_VER = hashlib.sha256(_f.read()).hexdigest()[:12]
except OSError:
    MERMAID_VER = "none"
# The file is cached for a year, so the URL carries its hash: a new mermaid is a new URL.
MERMAID_TAGS = ("<script src='/static/mermaid.min.js?v=%s' defer></script>" % MERMAID_VER +
                "<script>%s</script>" % MERMAID_INIT_JS)


def page(title, body):
    if "<pre class='mermaid'>" in body:
        body += MERMAID_TAGS
    return ("<!doctype html><html lang=en><meta charset=utf-8>"
            "<meta name=viewport content='width=device-width,initial-scale=1'>"
            "<title>%s</title><link rel=stylesheet href='%s'>%s"
            "<body class='bg-base-100 text-base-content font-sans antialiased'>"
            "<div class='%s'>%s</div>" % (escape(title), CSS_URL, THEME, WRAP, body))


def whoami(human):
    """Which identity the cookie in this browser carries.

    A page rendered with an agent token looks exactly like one rendered with the human
    token — the same tasks, the same answer buttons — and then
    refuses every answer. The login appears to have worked right up until the moment you
    try to use it, which is the worst possible place to find out. So the page says it,
    always, on the surface where the confusion happens: the phone."""
    if human:
        return ("<span class='badge badge-sm badge-ghost'>%s</span>" % escape(HUMAN))
    return ("<span class='badge badge-sm badge-warning' "
            "title='signed in as an agent: answers will be refused'>agent</span>")


def ws_nav():
    """Which workspace this page is, always, once there is more than one — a demo must
    be able to see at a glance that it is not on the private board. The admin also gets
    the others as links; a workspace login sees only its own name."""
    names = ws_names()
    admin = "<a class='%s' href='/ws'>workspaces</a>" % LINK if CUR_ADMIN else ""
    if len(names) == 1:
        return admin
    others = "".join("<a class='%s' href='/status?ws=%s'>%s</a>" % (LINK, escape(n), escape(n))
                     for n in names if n != CUR_WS) if CUR_ADMIN else ""
    return "<span class='badge badge-sm badge-primary' title='workspace'>%s</span>%s%s" % (escape(CUR_WS), others, admin)


def head(title, right="", nav=(("/status", "board"),), human=False):
    return ("<header class='flex flex-wrap items-baseline gap-x-3 gap-y-1 "
            "border-b-2 border-base-300 pb-3'>"
            "<h1 class='text-xl font-semibold tracking-tight sm:text-2xl'>%s</h1>%s"
            "<nav class='ml-auto flex items-center gap-4 text-sm'>%s%s%s%s</nav></header>" % (
                escape(title), right, ws_nav(),
                "".join("<a class='%s' href='%s'%s>%s</a>" % (
                    LINK, u, " data-board-home" if u == "/status" else "", escape(t))
                        for u, t in nav),
                theme_toggle(),
                whoami(human)))


def html_workspaces(issued=None):
    """The admin's page for workspaces: what exists, a new one, and the logins in each.
    A token issued here is shown once, on the page that issued it, and never again."""
    shown = ""
    if issued:
        url = "%s/status?t=%s" % (BASE_URL, issued["token"])
        what = ("Login for <b>%s</b>. Open it on the device that should see this workspace, "
                "and nothing else." % escape(issued["workspace"]) if issued["kind"] == "owner" else
                "Agent token for <b>%s</b>, bound to <code>%s</code>. Put it in "
                "<code>pass board/ws/%s/token</code>." % (
                    escape(issued["workspace"]), escape(issued["pattern"]), escape(issued["workspace"])))
        shown = ("<div class='mt-5 rounded-box border border-base-300 border-l-4 border-l-warning "
                 "bg-base-200 p-4'><p>%s Shown once.</p>"
                 "<p class='mt-2 break-all font-mono text-sm'>%s</p>%s</div>" % (
                     what, escape(url if issued["kind"] == "owner" else issued["token"]),
                     "<p class='mt-2'><a class='btn btn-outline' href='%s'>Open the login here</a></p>"
                     % escape(url) if issued["kind"] == "owner" else ""))
    rows = []
    for n in ws_names():
        projects = in_ws(n, lambda: [r[0] for r in db.execute("SELECT name FROM projects ORDER BY name")])
        toks = in_ws(n, lambda: db.execute("SELECT id, pattern, kind, note, created FROM agent_tokens "
                                           "WHERE revoked IS NULL ORDER BY created").fetchall())
        tok_html = "".join(
            "<li class='flex flex-wrap items-center gap-2'><span class='font-mono'>%s</span> %s "
            "<span class='%s'>%s</span><form method=post action='/ws/%s/revoke'>"
            "<input type=hidden name=id value='%s'><button class='btn btn-xs btn-ghost'>revoke</button>"
            "</form></li>" % (escape(t["id"]), escape(t["kind"] or "agent") + " " + escape(t["pattern"]),
                              DIM, escape(t["note"] or ""), escape(n), escape(t["id"])) for t in toks)
        rows.append(
            "<section class='mt-6 border-t border-base-300 pt-4'>"
            "<h2 class='text-lg font-semibold'><a class='%s' href='/status?ws=%s'>%s</a></h2>"
            "<p class='%s text-sm'>%s</p><ul class='mt-2 space-y-1 text-sm'>%s</ul>"
            "<div class='mt-3 flex flex-wrap gap-2'>"
            "<form method=post action='/ws/%s/owner'><button class='btn btn-sm'>new login</button></form>"
            "<form method=post action='/ws/%s/agent' class='flex gap-2'>"
            "<input name=pattern required placeholder='claude-code@host-*' "
            "class='input input-sm input-bordered w-48'><button class='btn btn-sm'>new agent token</button>"
            "</form></div></section>" % (
                LINK, escape(n), escape(n), DIM,
                escape(", ".join(projects)) or "no projects", tok_html, escape(n), escape(n)))
    form = ("<form method=post action='/ws' class='mt-5 flex gap-2'>"
            "<input name=name required pattern='[a-z0-9][a-z0-9-]{0,31}' placeholder='kunde' "
            "class='input input-bordered'><button class='btn btn-primary'>create workspace</button></form>")
    return page("workspaces", head("workspaces", human=True) + shown + form + "".join(rows))


def answer_saved_page(qid, human):
    """What you see the instant after answering, on a phone, one-handed.

    It used to be three lines of markup using a `.top` class that does not exist in the
    stylesheet — so the one page reached by pressing the one button rendered unstyled.
    ui/verify.sh never caught it because verify never POSTs an answer, so the class
    checker never saw this markup. Rendered pages are now part of that check.

    The links matter more than the styling. After answering you are either done (back to
    the board) or you have more cards waiting (back to the queue), and if the question
    belonged to a task you usually want to see what it was about. Landing on a dead end
    means finding your way back by typing a URL on a phone."""
    q = db.execute("SELECT project, task, kind FROM questions WHERE id=?", (qid,)).fetchone()
    task_link = ""
    if q and q["task"]:
        task_link = ("<a class='btn btn-outline min-h-12 flex-1' href='/t/%s'>Task %s</a>"
                     % (escape(q["task"]), escape(q["task"])))
    return page("answer saved", head("answer saved", human=human) + (
        "<div class='mt-5 max-w-[42rem] rounded-box border border-base-300 border-l-4 "
        "border-l-success bg-base-200 p-4'>"
        "<p class='text-lg leading-snug'>The answer is saved.</p>"
        "<p class='%s mt-1 text-sm'>The agent picks it up in its inbox and carries on. "
        "Nothing is waiting on you for this one.</p>"
        "<div class='mt-4 flex flex-wrap gap-3'>"
        "<a class='btn btn-primary min-h-12 flex-1' href='/status'>The board</a>"
        "%s</div></div>" % (DIM, task_link)))


def not_human_page(what):
    """A refused human action, rendered as a page rather than as raw JSON.

    The API answers `needs_human_token` and that is right for an agent. But /q/<id>/answer
    and /t/<id>/comment are HTML forms pressed by a person on a phone, and a JSON blob
    tells them nothing they can act on. Say what is wrong and the one command that fixes
    it."""
    return page("signed in as an agent", head("signed in as an agent") + (
        "<div class='mt-5 max-w-[42rem] rounded-box border border-base-300 border-l-4 "
        "border-l-warning bg-base-200 p-4'>"
        "<p class='max-w-[68ch] text-lg leading-snug'>This browser is signed in as an "
        "<b class='font-semibold'>agent</b>, so %s was refused.</p>"
        "<p class='%s mt-3 text-sm'>Everything renders, but only %s can answer. Run this "
        "in your own shell — not inside an agent session — and scan the code again:</p>"
        "<p class='mt-2'><code class='rounded bg-base-100 px-1 font-mono text-sm'>"
        "board open --qr</code></p></div>" % (escape(what), DIM, escape(HUMAN))))


def meter(label, pct, ceiling=None):
    """The meter. Quota is the only thing that stops the fleet, so the ceiling is drawn
    as a hard line with its own number beside it — hence not daisyUI's `progress`, which
    cannot draw a ceiling line, and the ceiling line is the entire point.

    Yellow five points BEFORE the ceiling is not decoration: the stop rule says that
    within five points you must not start a task you cannot finish. The rule belongs in
    the meter's colour, not only in the prose."""
    v = float(pct or 0)
    c = float(ceiling or 0)
    cls = ""
    if c > 0:
        cls = "over" if v >= c else ("warn" if v >= c - 5 else "")
    tick = ("<u data-c='%s' style='left:%s%%'></u>" % (round(c), round(min(c, 100)))) if c > 0 else ""
    return ("<div class=meter><span class=k>%s</span>"
            "<span class=track><i class='%s' style='width:%s%%'></i>%s</span>"
            "<span class=v>%s%%</span></div>" % (
                escape(label), cls, round(min(v, 100)), tick, round(v)))


def toks(n):
    """12400 → 12.4k. The queue shows one of these per row; the exact figure belongs on
    the task's own page, and six digits per row in a phone-width column is noise."""
    n = int(n or 0)
    if n >= 1000000:
        return "%.1fM" % (n / 1000000.0)
    if n >= 1000:
        return "%.1fk" % (n / 1000.0)
    return str(n)


def cost_cell(t):
    """What the task has spent so far. `~` means at least one subagent never reported its
    number, so the sum is a floor and not a total — the difference matters as soon as
    anyone divides it by the estimate."""
    c = t.get("cost") or {}
    if not c.get("dispatches"):
        return ""
    mark = "" if c.get("complete") else "~"
    return ("<span class='%s' title='%d dispatches%s'>%s%s</span>"
            % (MONO, c["dispatches"], "" if c.get("complete") else ", one is missing its token count",
               mark, toks(c.get("tokens"))))


def gauge(window, pct, ceiling, project, human, overridden=False):
    """The quota gauge: what the fleet has used, and the line it must not cross — with
    the line as a handle you can drag.

    Until now the only way to move a ceiling was to hand-edit a ConfigMap on the host,
    which is why a project missing an entry in it simply stopped, with a note telling the
    owner to go and write YAML. The handle sits ON the track, not under it: dragging it
    is reading it, and a second bar underneath would have been the same numbers twice.

    A range input rather than a drawn handle and mouse maths — it drags with a finger,
    it moves with the arrow keys, it announces itself to a screen reader, and with the
    script blocked it still moves and the Set button still saves it."""
    v = float(pct or 0)
    c = float(ceiling or 0)
    fill = "over" if c > 0 and v >= c else ("warn" if c > 0 and v >= c - 5 else "")
    tick = ("<u data-c='%s' style='left:%s%%'></u>" % (round(c), round(min(c, 100)))) if c > 0 else ""
    if not human:
        return meter(window, pct, ceiling)
    return ("<form class='meter gauge' method='POST' action='/projects/%s/ceilings'>"
            "<input type='hidden' name='project' value='%s'>"
            "<span class=k>%s</span>"
            "<span class=track><i class='%s' style='width:%s%%'></i>%s"
            "<input class='handle' type='range' name='ceiling.%s' min='0' max='100' "
            "step='1' value='%d' data-ceiling aria-label='ceiling for %s, now %d percent'>"
            "</span>"
            "<output class='%s' data-ceiling-out title='%s'>%d</output>"
            "<button type='submit' class='sr-only-btn'>Set</button>"
            "</form>" % (
                escape(project), escape(project), escape(window),
                fill, round(min(v, 100)), tick,
                escape(window), int(round(c)), escape(window), int(round(c)),
                MONO, "set here" if overridden else "from board-policy.json",
                int(round(c))))


SPINE = {"blocked": "spine-stop", "orphaned": "spine-stop",
         "merged": "spine-land", "done": "spine-land", "archived": ""}

BADGE = {"blocked": "badge-error", "orphaned": "badge-error",
         "merged": "badge-success", "done": "badge-success", "archived": "badge-ghost"}


def waiting_on_you(p):
    """What requires a human in this project: questions, and the tasks marked for them."""
    return len(p["questions"]) + len(yours(p))


def yours(p):
    return [t for t in p["tasks"] if t.get("human") and t.get("status") == "open"]


HELD = ("claimed", "in_review", "merging", "blocked")


def focus_data(project, milestone=None):
    """What /p/<project> shows, sorted into its sections. Pure over status(project):
    `blockers` is everything an agent waits on the owner for, `decisions` the rest of
    his questions, `tasks` the rest of his own tasks. `milestone` filters the three; "-"
    means tasks with none."""
    s = status(project)
    if not s["projects"]:
        raise Err(404, "unknown project %s" % project)
    p = s["projects"][0]
    tasks = {t["id"]: t for t in p["tasks"]}
    for r in db.execute("SELECT id, milestone, status, title, priority FROM tasks WHERE project=? "
                        "AND status IN ('done','archived')", (project,)):
        tasks.setdefault(r["id"], dict(r))
    prio = lambda t: 50 if (t or {}).get("priority") is None else t["priority"]
    waiters = {}
    for t in p["tasks"]:
        for x in t.get("waiting_on") or []:
            waiters[x] = waiters.get(x, 0) + 1
    questions = p["questions"] + p["questions_defaulted"]
    blockers, seen = [], set()
    for q in p["questions"]:
        t = tasks.get(q["task"])
        if t and t["status"] in HELD:
            blockers.append(dict(q, kind="question", qkind=q["kind"], title=q["text"],
                                 unblocks=1 + waiters.get(t["id"], 0), priority=prio(t), task_row=t))
            seen.add(q["id"])
    agents = []
    for a in p["agents"]:
        if a["status"] in ("dead", "finished"):
            continue
        t = tasks.get(a["current_task"])
        wq = next((q["id"] for q in p["questions"] if t and q["task"] == t["id"]), None)
        agents.append({"id": a["id"], "task": a["current_task"], "task_title": (t or {}).get("title"),
                       "task_status": (t or {}).get("status"), "alive": a["status"] not in ("stale",),
                       "status": a["status"], "waiting_on": wq, "grants": a["grants"], "row": a})
        missing = [g for g in jl((t or {}).get("needs_grants")) if g not in a["grants"]]
        if t and missing:
            blockers.append({"kind": "grant", "id": t["id"], "title": t["title"], "agent": a["id"],
                             "grant": missing[0], "unblocks": 1 + waiters.get(t["id"], 0),
                             "priority": prio(t), "task_row": t, "agent_row": a})
    # An agent without the grant cannot claim the task at all, so the usual shape is an
    # OPEN task nobody alive may take. Offer the grant to the agent seen most recently.
    live = sorted((a for a in agents if a["alive"]), key=lambda a: a["row"].get("last_seen") or "",
                  reverse=True)
    for t in p["tasks"]:
        need = jl(t.get("needs_grants"))
        if t["status"] != "open" or not need or not live:
            continue
        if any(set(need) <= set(a["grants"]) for a in live):
            continue
        a = live[0]
        blockers.append({"kind": "grant", "id": t["id"], "title": t["title"], "agent": a["id"],
                         "grant": next(g for g in need if g not in a["grants"]),
                         "unblocks": 1 + waiters.get(t["id"], 0), "priority": prio(t),
                         "task_row": t, "agent_row": a["row"]})
    notes = blocked_notes(project, [t["id"] for t in p["tasks"] if t["status"] == "blocked"])
    for t in p["tasks"]:
        if t["status"] == "blocked" and NEEDS_HUMAN.match(notes.get(t["id"], "")):
            blockers.append({"kind": "needs_human", "id": t["id"], "title": t["title"],
                             "note": notes[t["id"]], "unblocks": 1 + waiters.get(t["id"], 0),
                             "priority": prio(t), "task_row": t})
    mine = []
    for t in sorted(yours(p), key=lambda t: -prio(t)):
        if waiters.get(t["id"]):
            blockers.append({"kind": "human_task", "id": t["id"], "title": t["title"],
                             "unblocks": waiters[t["id"]], "priority": prio(t), "task_row": t})
        else:
            mine.append(t)
    blockers.sort(key=lambda b: (-b["unblocks"], -b["priority"]))
    decisions = [q for q in questions if q["id"] not in seen]

    def ms_of(x):
        t = x if "milestone" in x else tasks.get(x.get("task")) or (x.get("task_row") or {})
        return (t or {}).get("milestone")
    if milestone:
        keep = (lambda x: not ms_of(x)) if milestone == "-" else (lambda x: ms_of(x) == milestone)
        blockers = [b for b in blockers if keep(b.get("task_row") or {})]
        decisions = [q for q in decisions if keep(q)]
        mine = [t for t in mine if keep(t)]
    ms = []
    for m in p["milestones"]:
        n = sum(1 for q in questions if (tasks.get(q["task"]) or {}).get("milestone") == m["name"])
        ms.append(dict(m, open_decisions=n))
    return {"project": p, "blockers": blockers, "agents": agents, "decisions": decisions,
            "tasks": mine, "milestones": ms}


def stuck(p):
    return len([t for t in p["tasks"] if t["status"] in ("blocked", "orphaned")])


def watchline(s):
    """The top of /status answers the two questions you have at three in the morning, in
    the board's own language: is the fleet running, and is anything waiting on me? Not
    counter tiles — one sentence, with the numbers inside it and linked where you need to
    go."""
    live = sum(1 for p in s["projects"] for a in p["agents"] if a["status"] == "alive")
    wait = sum(waiting_on_you(p) for p in s["projects"])
    stop = sum(stuck(p) for p in s["projects"])
    # The number is a link, and it must hit SOMETHING — the first thing it counts, not
    # an anchor that does not exist on the page.
    first = lambda gen, dflt: next(gen, dflt)
    wait_url = first((("/q/%s" % q["id"]) for p in s["projects"] for q in p["questions"]),
                     first((("/t/%s" % t["id"]) for p in s["projects"] for t in yours(p)),
                           "/status"))
    stop_url = first((("/t/%s" % t["id"]) for p in s["projects"] for t in p["tasks"]
                      if t["status"] in ("blocked", "orphaned")), "/status")
    n = lambda v, cls, href, txt: (
        "<a class='%s underline decoration-2 underline-offset-4' href='%s'>"
        "<b class='%s font-semibold'>%s</b> %s</a>" % (cls, href, MONO, v, escape(txt)))
    parts = []
    if live:
        parts.append("<span><b class='%s font-semibold'>%s</b> %s working.</span>" % (
            MONO, live, "agent" if live == 1 else "agents"))
    else:
        parts.append("<span class='%s'>No agents are working right now.</span>" % DIM)
    if wait:
        parts.append(n(wait, "text-warning decoration-warning", wait_url,
                       "waiting on you." if wait == 1 else "waiting on you."))
    if stop:
        parts.append(n(stop, "text-error decoration-error", stop_url,
                       "is blocked." if stop == 1 else "are blocked."))
    if not wait and not stop:
        parts.append("<span class='%s'>Nothing is waiting on you.</span>" % DIM)
    return ("<p class='mt-5 flex flex-wrap gap-x-3 gap-y-1 text-lg leading-snug "
            "sm:text-2xl'>%s</p>" % "".join(parts))


NEEDS_HUMAN = re.compile(r"\s*(needs (a )?human|human needed|waiting for human)", re.I)


def blocked_notes(project, ids):
    """{task id: latest task.blocked note} in one query (project=? keeps the
    events_stream(project, stream, id) index)."""
    if not ids:
        return {}
    marks = ",".join("?" * len(ids))
    out = {}
    for r in db.execute("SELECT stream, body FROM events WHERE project=? AND type='task.blocked' "
                        "AND stream IN (%s) ORDER BY id" % marks, (project, *("task/" + i for i in ids))):
        out[r["stream"][5:]] = jl(r["body"], {}).get("note") or ""
    return out


def owner_list(project=None):
    """The tasks the owner can check off, in the order an agent would take them: his own
    open tasks (human=1), minus anything held back by `after`; priority DESC, created, then
    insertion order (rowid: ids are text, "T-10" sorts before "T-9"). No spec column."""
    return [t for t in db.execute(
        "SELECT rowid AS rn, id, project, repo, priority, created, \"after\" FROM tasks "
        "WHERE human=1 AND status='open' AND (? IS NULL OR project=?) "
        "ORDER BY COALESCE(priority, -1000000000) DESC, created, rowid", (project, project)) if not waiting_on(t)]


def owner_key(t):
    p = t["priority"]  # NULL sorts last, as in the SQL
    return (-(p if p is not None else -1000000000), t["created"] or "", t["rn"])


def multi_projects(s=None):
    """Name the project in badges only when more than one is on show: the projects of the
    status page (a ?project filter makes that one), else the live projects of the board."""
    if s is not None:
        return len(s["projects"]) > 1
    return db.execute("SELECT COUNT(DISTINCT project) FROM tasks "
                      "WHERE status NOT IN ('done','archived')").fetchone()[0] > 1


def owner_done(m, b, q, idempotent=False):
    """Close the owner's task by hand. Idempotent for the checkbox: a second press (double
    tap, stale page) finds it already closed and just moves on."""
    tid = m.group(1)
    human_only(b, "closing a task")
    t = task(tid)
    if idempotent and t["human"] and t["status"] in ("done", "archived"):
        return {"id": tid}
    return dict(task_done(tid, HUMAN, {"_human": True}), id=tid)


def owner_checkoff(m, b, q):
    """Also remembers who was takeable before, so the redirect can tell which tasks this
    completion freed."""
    human_only(b, "closing a task")
    b["_pre"] = [t["id"] for t in owner_list()]  # for after_checkoff; not in the result
    return owner_done(m, b, q, idempotent=True)


def after_checkoff(b, res):
    """Back where the press came from (a row on /status), else the next task: first any
    task this completion freed (best by owner order), else the first one after the done
    task in owner order, else the first one left, else /status."""
    back = back_to(b, "")
    if back:
        return back
    t = db.execute("SELECT rowid AS rn, id, priority, created FROM tasks WHERE id=?",
                   (res["id"],)).fetchone()
    rest = owner_list()
    k = owner_key(t)
    freed = [x for x in rest if x["id"] not in (b or {}).get("_pre", ())]
    n = (freed or [x for x in rest if owner_key(x) > k] or rest or [None])[0]
    if n:
        return "/t/" + urllib.parse.quote(n["id"])
    p = (b or {}).get("project")
    return "/status?alldone=1" + ("&project=" + urllib.parse.quote(p) if p else "")


def for_you(s, multi):
    """"Til deg": everything that is the owner's, in one block at the very top of /status —
    human tasks, tasks blocked on a human, open questions. Compact rows, links only."""
    sec = {"Oppgaver til deg": [], "Blokkert: trenger deg": [], "Spørsmål til deg": []}
    for p in s["projects"]:
        sec["Oppgaver til deg"] += [(t["id"], t["title"], t.get("created"), t.get("kind") or "task", "/t/", where_badges(t, multi))
                                 for t in yours(p)]
        notes = blocked_notes(p["name"], [t["id"] for t in p["tasks"] if t["status"] == "blocked"])
        sec["Blokkert: trenger deg"] += [
            (t["id"], t["title"], t.get("updated"), t.get("kind") or "task", "/t/", where_badges(t, multi))
            for t in p["tasks"] if t["status"] == "blocked"
            and NEEDS_HUMAN.match(notes.get(t["id"], ""))]
        sec["Spørsmål til deg"] += [(q["id"], q.get("text") or q.get("task") or "",
                                           q.get("created"), q.get("kind") or "question", "/q/", "")
                                          for q in p["questions"]]
    out = []
    for name, rows in sec.items():
        if rows:
            out.append("<h3 class='mt-3 text-sm font-semibold'>%s (%d)</h3><ul class='text-sm'>%s</ul>" % (
                escape(name), len(rows), "".join(
                    "<li class='flex flex-wrap gap-x-2'><a class='%s underline' href='%s%s'>%s</a><span>%s%s</span>%s"
                    "<span class='%s text-xs'>%s</span></li>" % (
                        MONO, base, escape(i), escape(i), wbd, md(title[:100], inline=True, links=False), when(ts), DIM, escape(kind))
                    for i, title, ts, kind, base, wbd in rows)))
    if not out:
        return ""
    return ("<section id='for-you' class='mt-4 rounded-box border border-l-4 border-base-300 "
            "border-l-warning bg-base-200 p-3'><h2 class='font-semibold'>Til deg</h2>%s</section>"
            % "".join(out))


def fleet_runway(s):
    """Quota is per HARNESS account, not per agent and not per project (§11) — so the
    runway is per harness. The ceiling drawn is the TIGHTEST ceiling among the projects
    the page shows: it is the first one the fleet hits.

    Ramped like agent_stop (T-428 review 55): each project's raw ceiling is replaced by
    the LOOSEST (max) effective ceiling among that project's own agents for the window —
    a project with no agent near reset keeps its fixed ceiling, one agent near reset
    stops the runway from showing "over" while it is still correctly working. Still the
    tightest (min) across projects, same as before."""
    ceil = {}
    for p in s["projects"]:
        for w, c in ((p.get("budget") or {}).get("ceilings") or {}).items():
            w, c = win_name(w), float(c or 0)
            eff = max([a.get("effective_ceilings", {}).get(w, c) for a in p["agents"]] or [c])
            ceil[w] = min(ceil.get(w, eff), eff)
    harnesses = sorted({acct_key(a) for p in s["projects"] for a in p["agents"]})
    rows = []
    for h in harnesses:
        ws = quota_max(h)
        if not ws:
            continue
        rows.append("<div class='min-w-0'><p class='%s mb-1 text-xs'>%s</p>%s</div>" % (
            DIM, escape(h),
            "".join(meter(w, pct, ceil.get(w)) for w, pct in sorted(ws.items()))))
    if not rows:
        return ""
    return ("<div class='mt-5 grid gap-x-8 gap-y-4 border-t border-base-300 pt-4 "
            "sm:grid-cols-2'>%s</div>" % "".join(rows))


def tell(p):
    """The counter strip in the heading: a collapsed project must still answer "is
    anything stuck, and is anything waiting on me?"."""
    n = {}
    for t in p["tasks"]:
        n[t["status"]] = n.get(t["status"], 0) + 1
    parts = [("", len(p["agents"]), "agents" if len(p["agents"]) != 1 else "agent", ""),
             ("", len(p["tasks"]), "queued", "")]
    for st, lbl, cls in (("in_review", "to review", ""),
                         ("blocked", "blocked", "text-error"),
                         ("orphaned", "unowned", "text-error")):
        if n.get(st):
            parts.append((cls, n[st], lbl, ""))
    # T-278: a task inching along is not "stuck" (that is `blocked`/`orphaned` above) but
    # nobody would otherwise notice an agent gone quiet until the lease itself expires.
    # Review finding 85: the UI stays English ("silent"), but the acceptance spec greps
    # the Norwegian word `stille` — put it in the title so the grep holds honestly rather
    # than switching the visible label.
    silent = sum(1 for a in p["agents"] if a.get("status") == "alive"
                 and a.get("silent_min") is not None and a["silent_min"] >= SILENT_MIN)
    if silent:
        parts.append(("text-warning", silent, "silent", "stille (silent)"))
    if p["questions"]:
        parts.append(("text-warning", len(p["questions"]),
                      "question" if len(p["questions"]) == 1 else "questions", ""))
    return ("<span class='flex flex-wrap justify-end gap-x-3 gap-y-1 text-xs %s'>%s</span>" % (
        DIM, "".join("<span class='%s'%s><b class='%s font-semibold'>%s</b> %s</span>" % (
            c, (" title='%s'" % escape(title)) if title else "", MONO, v, escape(l))
            for c, v, l, title in parts)))


def last_activity(p):
    """Last movement, not last manifest change. p["tasks"]/p["agents"] are already
    filtered for display (done/finished are removed there), so a project whose last event
    was precisely "task went done" would otherwise sort as dead. Ask the database
    directly instead, regardless of status."""
    name = p["name"]
    t = db.execute("SELECT MAX(updated) m FROM tasks WHERE project=?", (name,)).fetchone()["m"]
    a = db.execute("SELECT MAX(last_seen) m FROM agents WHERE current_project=?", (name,)).fetchone()["m"]
    return max(t or "", a or "", "")


# Opens the project you last looked at, drives the filter rail, and saves a control the
# moment you let go of it. The ONLY script the board serves: the CSP admits it by hash,
# so anything added here changes FOCUS_SHA and nothing else can ever be added by accident.
FOCUS_JS = """
(function(){
var LS={g:function(k,d){try{return localStorage.getItem(k)||d;}catch(e){return d;}},
        s:function(k,v){try{localStorage.setItem(k,v);}catch(e){}}};
var AGE={'1h':60,'24h':1440,'7d':10080};
var STOP={'blocked':1,'orphaned':1},FLY={'claimed':1,'merging':1};

/* Projects are bands, not <details>: nothing to open, nothing to remember. The rail's
   project filter is what narrows the board now, and it remembers its own value. */
var pjs=document.querySelectorAll('.pj');

/* links from a notification carry the filter with them */
var qs=new URLSearchParams(window.location.search);
if(qs.get('all')==='1'||qs.get('all')==='true')LS.s('board:all','1');
else if(qs.has('all'))LS.s('board:all','0');
if(qs.get('interval'))LS.s('board:age',qs.get('interval'));
if(qs.get('status'))LS.s('board:status',qs.get('status'));

function val(name,dflt){return LS.g('board:'+name,dflt);}

function apply(){
  var all=val('all','0')==='1';
  var fp=val('project','all'),fs=val('status','active'),fa=val('age','all');
  /* The project filter is remembered across pages, but /status?project=X renders ONE
     project. A filter naming a different one then hid the only row on the page: a blank
     board, a blank select and "0 shown", with nothing saying why. A stored value that
     matches nothing here is not a filter, it is a leftover. */
  if(fp!=='all'){
    var known=false;
    for(var q=0;q<pjs.length;q++){if(pjs[q].dataset.p===fp){known=true;break;}}
    if(!known){fp='all';LS.s('board:project','all');}
  }
  var sel=document.querySelectorAll('[data-f]');
  for(var s=0;s<sel.length;s++){
    var f=sel[s].getAttribute('data-f');
    sel[s].value=f==='project'?fp:(f==='status'?fs:fa);
  }
  var b=document.getElementById('btn-show-all');
  if(b){
    b.textContent=all?'Filters off':'Show everything';
    b.classList.toggle('badge-primary',all);
    b.classList.toggle('badge-ghost',!all);
  }
  var hid=0,shown=0;
  for(var p=0;p<pjs.length;p++){
    var pj=pjs[p];
    var offProject=!all&&fp!=='all'&&pj.dataset.p!==fp;
    pj.style.display=offProject?'none':'';
    var ci=pj.querySelector('[data-agent-cleanup]');
    if(ci&&AGE[fa])ci.value=fa;

    var ac=pj.querySelectorAll('[data-agent]'),ah=0;
    for(var c=0;c<ac.length;c++){
      var ag=ac[c],st=ag.getAttribute('data-status');
      var mn=parseInt(ag.getAttribute('data-mins')||'0',10);
      /* A dead agent is history, not fleet: it is hidden once it is older than the
         window you are looking at, and a day is the window when you have not said.
         Without that default one project here shows eighty-nine of them and the three
         that are working scroll off the screen. A LIVE agent is never hidden by age. */
      var off=false;
      if(!all&&st==='dead')off=(mn>(AGE[fa]||1440));
      ag.style.display=off?'none':'';
      if(off)ah++;
    }
    var ab=pj.querySelector('[data-agent-badge]');
    if(ab)ab.textContent=ah?('('+ah+' hidden)'):'';

    var rows=pj.querySelectorAll('[data-task]'),th=0;
    for(var r=0;r<rows.length;r++){
      var rw=rows[r],ts=rw.getAttribute('data-status');
      var tm=parseInt(rw.getAttribute('data-mins')||'0',10),off2=false;
      if(!all){
        if(fs==='active')off2=(ts==='done'||ts==='archived');
        else if(fs==='in_flight')off2=!FLY[ts];
        else if(fs==='in_review')off2=(ts!=='in_review');
        else if(fs==='stopped')off2=!STOP[ts];
        else if(fs==='done')off2=(ts!=='done');
        if(!off2&&AGE[fa])off2=(tm>AGE[fa]);
      }
      rw.style.display=off2?'none':'';
      if(off2)th++;else if(!offProject)shown++;
    }
    /* A group heading with every row under it hidden is a label for nothing. The
       headings are siblings of the rows, so walk forward from each one until the next
       heading and hide it when it turns out to own no visible row. */
    var grps=pj.querySelectorAll('.grp');
    for(var g=0;g<grps.length;g++){
      var any=false,sib=grps[g].nextElementSibling;
      while(sib&&!sib.classList.contains('grp')){
        if(sib.hasAttribute('data-task')&&sib.style.display!=='none'){any=true;break;}
        sib=sib.nextElementSibling;
      }
      grps[g].style.display=any?'':'none';
    }
    if(!offProject)hid+=th;
  }
  var out=document.querySelector('[data-rail-count]');
  if(out)out.textContent=shown+' shown'+(hid?', '+hid+' hidden':'');
}

var fsel=document.querySelectorAll('[data-f]');
for(var i2=0;i2<fsel.length;i2++){
  fsel[i2].addEventListener('change',function(){
    LS.s('board:'+this.getAttribute('data-f'),this.value);
    LS.s('board:all','0');
    apply();
  });
}
var sab=document.getElementById('btn-show-all');
if(sab)sab.addEventListener('click',function(e){
  e.preventDefault();
  LS.s('board:all',val('all','0')==='1'?'0':'1');
  apply();
});

/* a control you changed is a control you meant to change: save it on release, so the
   Set button beside it is the fallback and not the ritual */
var auto=document.querySelectorAll('[data-autosave]');
for(var a2=0;a2<auto.length;a2++){
  auto[a2].addEventListener('change',function(){
    if(this.form)this.form.submit();
  });
}
/* the ceiling: the number follows the handle while you drag, the save happens when you
   let go (change, not input — otherwise every pixel is a POST) */
var rng=document.querySelectorAll('[data-ceiling]');
for(var r2=0;r2<rng.length;r2++){
  rng[r2].addEventListener('input',function(){
    var o=this.parentNode.querySelector('[data-ceiling-out]');
    if(o)o.textContent=this.value;
    var tick=this.closest('.gauge').querySelector('.track > u');
    if(tick){tick.style.left=Math.min(this.value,100)+'%';tick.setAttribute('data-c',this.value);}
  });
  rng[r2].addEventListener('change',function(){this.form.submit();});
}

var cf=document.querySelectorAll('form[data-confirm]');
for(var k2=0;k2<cf.length;k2++){
  cf[k2].addEventListener('submit',function(e){
    if(!confirm(this.getAttribute('data-confirm')))e.preventDefault();
  });
}
apply();
})();
"""
# The CSP lets no script-src in; the hash keeps it exactly as tight as before.
FOCUS_SHA = "'sha256-%s'" % base64.b64encode(
    hashlib.sha256(FOCUS_JS.encode()).digest()).decode()
FOCUS = "<script>%s</script>" % FOCUS_JS


def q_inline(q, answer=None):
    """A question where it belongs: under the task it is about, in the queue, at that
    task's place in the priority order.

    It used to sit in its own block at the bottom of the project, which is the one place
    it cannot be read in context — you saw that something was waiting on you, and then
    had to go and find out which of forty tasks it was waiting on. The card at the bottom
    survives for questions about no task at all; everything else is a child of its row."""
    answered = ("<span class='badge badge-sm badge-warning'>answered by the board: %s</span>"
                % escape(answer)) if answer is not None else ""
    return ("<a class='qrow' href='/q/%s'>"
            "<span class='%s text-xs'>%s</span>"
            "<span class='max-w-[68ch]'>%s</span>%s %s</a>" % (
                escape(q["id"]), MONO, escape(q["id"]),
                md(q["text"], inline=True, links=False), answered,
                when(q.get("created"), "asked ")))


def prio_cell(t, human, back):
    """Priority, and for the owner of the board a field to change it in.

    A number rather than up/down arrows: the queue is sorted by it and forty tasks all
    sitting on the default 50 need one of them set to 80, not nudged thirty times."""
    v = int(t.get("priority") or 0)
    if not human:
        return "<span class='%s'>%d</span>" % (MONO, v)
    return ("<form method='POST' action='/t/%s/patch' class='m-0'>"
            "<input type='hidden' name='back' value='%s'>"
            "<input class='cell-num %s' type='number' name='priority' value='%d' min='0' "
            "max='100' step='5' data-autosave aria-label='priority for %s'>"
            "<button type='submit' class='sr-only-btn'>Set</button></form>" % (
                escape(t["id"]), escape(back), MONO, v, escape(t["id"])))


def size_cell(t, human, back):
    """Estimate and actual, side by side, because neither is worth much alone. The arrow
    is the whole point of the column: it is read as "we thought 5, it has cost 12.4k"."""
    c = cost_cell(t)
    if not human:
        size = ("<span class='%s' title='relative size'>%s</span>" % (MONO, t["estimate"])
                if t.get("estimate") else "")
        return "%s%s" % (size, (" " + c) if c else "")
    opts = "".join("<option value='%d'%s>%d</option>"
                   % (e, " selected" if t.get("estimate") == e else "", e)
                   for e in ESTIMATES)
    return ("<form method='POST' action='/t/%s/patch' class='m-0 flex items-baseline gap-1'>"
            "<input type='hidden' name='back' value='%s'>"
            "<select class='cell-num %s' name='estimate' data-autosave aria-label='size of %s'>"
            "<option value=''>–</option>%s</select>"
            "<button type='submit' class='sr-only-btn'>Set</button>"
            "<span class='%s'>%s</span></form>" % (
                escape(t["id"]), escape(back), MONO, escape(t["id"]), opts, DIM, c))


def cmd_list(cmds, number=True):
    """The commands as code blocks, so they get the same highlight and per-block Kopier
    button as a ```sh block in a spec — but built directly, never parsed as markdown, so
    what is copied is exactly what is stored, even if it contains a ``` line. Each says who
    wrote it and where: the owner is about to paste it into a terminal (T-500)."""
    if not cmds:
        return ""
    h = "".join(
        "<p class='%s mt-2 text-xs'>fra %s \u00b7 %s</p>%s" % (
            DIM, escape(c.get("by") or "ukjent"), escape(c.get("why") or ""),
            cb_block("sh", escape(c["cmd"])))
        for c in cmds)
    return "<div class='mt-3'>%s</div>" % (number_blocks(h) if number else h)


def task_ok(tid, known=None):
    """The task id if `tid` is one and the task exists, else None. A free-text `task` field
    must never become an href, and a dead link is a dead end for the owner. `known` is a
    set of ids from one batch lookup, so a page of cards does not query once per card."""
    t = str(tid or "")
    if not re.fullmatch(r"T-\d+", t):
        return None
    if known is not None:
        return t if t in known else None
    return t if db.execute("SELECT 1 FROM tasks WHERE id=?", (t,)).fetchone() else None


def known_tasks(qs):
    ids = sorted({q["task"] for q in qs if q["task"] and re.fullmatch(r"T-\d+", str(q["task"]))})
    return {r["id"] for r in db.execute(
        "SELECT id FROM tasks WHERE id IN (%s)" % ",".join("?" * len(ids)), ids)} if ids else set()


def task_ref(tid, known=None):
    t = task_ok(tid, known)
    return ("<a class='%s' href='/t/%s'>%s</a>" % (LINK, t, t)) if t else escape(str(tid or ""))


def q_foot(q):
    """What happens if nobody answers — one sentence, shared by the card and /q."""
    if q["status"] == "defaulted":
        return ("The deadline ran out \u2014 the board answered \u201c%s\u201d. If you answer "
                "now, that overrides it." % (q["answer"] or ""))
    if q["default_answer"]:
        return ("If you do not answer before the deadline, the agent carries on with: %s"
                % q["default_answer"])
    return "agenten er blokkert til du svarer"


def default_button(q, back):
    """The one press that answers a question with its own default — the agents are told
    to make the default what they recommend, so this is "I agree". The label carries the
    exact answer, and the route takes it from the row, not from the form, so the button
    can never answer something other than what it says."""
    q = dict(q)
    if not q.get("default_answer") or q.get("status") not in ("open", "defaulted"):
        return ""
    d = q["default_answer"]
    label = d if len(d) <= 60 else d[:59] + "\u2026"
    return ("<form method=post action='/q/%s/default' class='m-0'>"
            "<input type=hidden name=back value='%s'>"
            "<button class='btn btn-primary min-h-11'>Bruk standardsvar: \u00ab%s\u00bb</button>"
            "</form>" % (escape(q["id"]), escape(back), escape(label)))


def question_default(qid, b):
    b = b or {}
    human_only(b, "answering with the default")
    q = db.execute("SELECT * FROM questions WHERE id=?", (qid,)).fetchone()
    if not q:
        raise Err(404, "unknown question %s" % qid)
    if not q["default_answer"]:
        raise Err(400, "%s has no default answer" % qid)
    question_answer(qid, q["default_answer"], HUMAN, "", b)
    return {"id": qid, "answer": q["default_answer"]}


def waiting_q(q):
    """One open question, on the card of the task it blocks. The warning edge is the
    board's mark for 'this is a human's job' — the same one q_card uses on /status."""
    badge = ("<span class='badge badge-sm badge-warning'>board answered</span>"
             if q["status"] == "defaulted" else
             "<span class='badge badge-sm badge-ghost'>%s</span>" % escape(q["kind"] or ""))
    foot = q_foot(q)
    return ("<div class='mt-3 rounded-box border border-base-300 border-l-4 "
            "border-l-warning bg-base-200 p-4'>"
            "<h3 class='mb-2 text-base font-semibold'>"
            "<a class='%s %s' href='/q/%s'>%s</a> %s</h3>"
            "<p class='max-w-[68ch]'>%s</p>"
            "<p class='%s mt-2 text-sm'>%s</p>"
            "<a class='btn btn-outline mt-3 min-h-12' href='/q/%s'>Answer %s</a></div>" % (
                LINK, MONO, escape(q["id"]), escape(q["id"]), badge,
                escape(q["text"] or ""), DIM, escape(foot),
                escape(q["id"]), escape(q["id"])))


def waiting_block(d):
    """Everything on this task that is waiting on a human, at the top of its own card:
    the questions that block it, the note that blocked it, and the commands to run.

    They all existed before — the question in a table nothing linked to from here, the
    command in the middle of a paragraph — but the card said nothing, and T-191 stood
    blocked on the same unanswered question six times over nine days without the one page
    a human opens ever mentioning it (T-500)."""
    qs, cmds = d.get("questions") or [], d.get("commands") or []
    blocked = ""
    if d.get("status") == "blocked":
        note = next((e.get("note") for e in reversed(d.get("events") or [])
                     if e["type"] == "task.blocked" and e.get("note")), "")
        blocked = ("<div class='mt-3 rounded-box border border-base-300 border-l-4 "
                   "border-l-error bg-base-200 p-4'>"
                   "<h3 class='mb-2 text-base font-semibold'>blocked</h3>"
                   "<p class='max-w-[68ch]'>%s</p></div>"
                   % escape(note or d.get("title") or ""))
    if not (qs or cmds or blocked):
        return ""
    body = "".join(waiting_q(q) for q in qs) + blocked
    if cmds:
        body += ("<div class='mt-3 rounded-box border border-base-300 border-l-4 "
                 "border-l-warning bg-base-200 p-4'>"
                 "<h3 class='mb-2 text-base font-semibold'>commands to run</h3>"
                 "<p class='%s text-sm'>Press Kopier, paste into a terminal.</p>%s</div>"
                 % (DIM, cmd_list(cmds, number=False)))
    return "<p class='%s'>%s</p>%s" % (
        LBL, "waiting on you" if (qs or blocked) else "commands", body)


def q_card(q, answer=None, known=None):
    """The question card is the ONLY surface on the board that is a human's job, and that
    is why it is the only one that gets the accent edge. The edge carries the meaning; it
    is not decoration."""
    return ("<div class='rounded-box border border-base-300 border-l-4 border-l-warning "
            "bg-base-200 p-4'>"
            "<h3 class='mb-2 text-base font-semibold'><a class='%s %s' href='/q/%s'>%s</a>%s</h3>"
            "<dl class='mb-2 grid grid-cols-[auto_minmax(0,1fr)] gap-x-3 gap-y-0.5 text-sm'>"
            "<dt class='%s'>kind<dd>%s<dt class='%s'>task<dd class='%s'>%s"
            "<dt class='%s'>asked<dd>%s%s</dl>"
            "<div class='md'>%s</div>%s</div>" % (
                LINK, MONO, escape(q["id"]), escape(q["id"]),
                " <span class='badge badge-sm badge-warning'>board answered</span>"
                if answer is not None else "",
                DIM, escape(q["kind"]), DIM, MONO,
                task_ref(q["task"], known) if q["task"] else "—",
                DIM, when(q.get("created")) or "—",
                ("<dt class='%s'>board's answer<dd>%s" % (DIM, escape(answer)))
                if answer is not None else "",
                md(q["text"]),
                "<div class='mt-3'>%s</div>" % default_button(
                    q, "/status?project=" + urllib.parse.quote(q.get("project") or ""))
                if default_button(q, "/") else ""))


def rail(s):
    """One filter bar for the whole board, not one per project.

    Every project used to carry its own pair of selects, so "show me everything blocked"
    meant setting the same filter four times and the answer was still four separate
    lists. The rail is sticky because the board is scrolled, and the thing you are
    filtering is below the fold by the second project."""
    projects = "".join("<option value='%s'>%s</option>" % (escape(p["name"]), escape(p["name"]))
                       for p in s["projects"])
    return ("<div class='rail' role='group' aria-label='filters'>"
            "<label class='f'><span class='%s'>Project</span>"
            "<select data-f='project'><option value='all'>All</option>%s</select></label>"
            "<label class='f'><span class='%s'>Status</span>"
            "<select data-f='status'>"
            "<option value='active'>Active and open</option>"
            "<option value='in_flight'>In flight</option>"
            "<option value='in_review'>Waiting for review</option>"
            "<option value='stopped'>Blocked or unowned</option>"
            "<option value='done'>Landed</option>"
            "<option value='all'>Everything</option></select></label>"
            "<label class='f'><span class='%s'>Changed</span>"
            "<select data-f='age'><option value='all'>Any time</option>"
            "<option value='1h'>Last hour</option>"
            "<option value='24h'>Last 24 hours</option>"
            "<option value='7d'>Last 7 days</option></select></label>"
            "<button type='button' id='btn-show-all' class='badge badge-sm badge-ghost "
            "cursor-pointer font-sans select-none' "
            "title='Ignore the filters and show every row'>Show everything</button>"
            "<span data-rail-count class='%s ml-auto text-xs'></span></div>" % (
                DIM, projects, DIM, DIM, DIM))


def phase_control(p, human):
    if not human:
        return "<span class='badge badge-sm badge-ghost'>%s</span>" % escape(p["phase"])
    opts = "".join("<option value='%s'%s>%s</option>"
                   % (ph, " selected" if ph == p["phase"] else "", ph) for ph in PHASES)
    return ("<form method='POST' action='/projects/%s/phase' class='m-0 inline-flex'>"
            "<input type='hidden' name='project' value='%s'>"
            "<select name='phase' class='pill' data-autosave aria-label='phase'>%s</select>"
            "<button type='submit' class='sr-only-btn'>Set</button></form>" % (
                escape(p["name"]), escape(p["name"]), opts))


def night_band(events, hours=RIBBON_HOURS):
    """What happened while you were away, drawn on a line.

    The board had no time on it at all. It is read in the morning by someone whose fleet
    worked all night, and it could say what IS but never what HAPPENED — while the event
    log held the whole answer and was never drawn. Four kinds of mark, reusing the
    colours the rest of the board already assigns; a band with fifteen kinds of dot would
    be a log, and the log is one click away on the task itself."""
    now_ = datetime.now(timezone.utc)
    start = now_ - timedelta(hours=hours)
    span = hours * 3600.0
    marks, n = [], {"landed": 0, "stopped": 0, "asked": 0}
    for e in events:
        t = ts(e["ts"])
        if not t:
            continue
        at = (t - start).total_seconds() / span * 100.0
        if at < 0 or at > 100:
            continue
        n[e["kind"]] = n.get(e["kind"], 0) + 1
        marks.append("<i class='mk mk-%s' style='left:%.2f%%' title='%s %s at %s'></i>" % (
            e["kind"], at, escape(e["ref"]), escape(e["kind"]), escape(e["ts"][11:16])))
    # Hour ticks every three hours, labelled in the board's own UTC.
    ticks = []
    for h in range(0, hours + 1, 3):
        ticks.append("<b class='tk' style='left:%.2f%%'>%s</b>" % (
            h / float(hours) * 100.0, (start + timedelta(hours=h)).strftime("%H")))
    counts = [(n["landed"], "landed", ""), (n["stopped"], "stopped", "text-error"),
              (n["asked"], "asked", "text-warning")]
    legend = "".join("<span class='%s'><b class='%s font-semibold'>%d</b> %s</span>"
                     % (cls, MONO, v, lbl) for v, lbl, cls in counts if v)
    if not marks:
        legend = "<span class='%s'>nothing has happened in %d hours</span>" % (DIM, hours)
    return ("<div class='night'><span class='%s night-k'>last %dh</span>"
            "<span class='night-track'>%s%s</span>"
            "<span class='night-legend'>%s</span></div>" % (
                DIM, hours, "".join(ticks), "".join(marks), legend))


GRANT_VOCAB = ("merge", "deploy-dev", "deploy-prod")


def grant_chips(a, project, known, human, back=""):
    """Permissions as chips you switch on and off.

    What stood here was a text field with a datalist and a Grant button — a form for
    writing a row into a table, not a control. It could not show what permissions EXIST,
    only which had already been typed in, so the one question you actually have looking
    at an agent ("may it merge?") took reading a list and knowing what was missing from
    it. Held is filled, available is outlined, one press either way."""
    held = set(a.get("grants") or [])
    if not human:
        return "".join("<span class='chip chip-on'>%s</span>" % escape(g)
                       for g in sorted(held))
    back_in = "<input type='hidden' name='back' value='%s'>" % escape(back) if back else ""
    out = []
    for g in known:
        on = g in held
        out.append(
            "<form method='POST' action='/agents/%s/grants%s' class='inline m-0'>"
            "<input type='hidden' name='project' value='%s'>"
            "<input type='hidden' name='grant' value='%s'>%s"
            "<button type='submit' class='chip %s' aria-pressed='%s' title='%s %s'>%s</button>"
            "</form>" % (
                escape(a["id"]), "/revoke" if on else "", escape(project or ""), escape(g),
                back_in,
                "chip-on" if on else "chip-off", "true" if on else "false",
                "take back" if on else "give", escape(g), escape(g)))
    return "".join(out)


def tightest(a, ceilings):
    """The one window this agent is closest to being stopped by.

    Three meters per agent, times a dozen agents, is not density — it is the same
    drawing repeated until it stops being read. Only the binding constraint earns the
    bar; the rest are on the agent's own task page."""
    eff = a.get("effective_ceilings") or ceilings or {}
    best = None
    for w, pct in windows_of(a).items():
        c = float(eff.get(w) or ceilings.get(w) or 0)
        share = (pct / c) if c > 0 else 0
        if best is None or share > best[0]:
            best = (share, w, pct, c)
    return best


def agent_line(a, ceilings, human, project, known, back=""):
    """One agent, one line: what it runs, what it holds, what it is on, and the one
    number that can stop it."""
    st = a.get("status") or "unknown"
    mins = int(mins_since(a.get("last_seen"))) if a.get("last_seen") else 999999
    live = st in ("alive", "stalled")
    t = tightest(a, ceilings) if live else None
    if t:
        _, w, pct, c = t
        bar = meter(w, pct, c)
    elif live:
        # Reporting no quota window is a valid, honest answer (T-164) and a different
        # thing from having stopped reporting at all. The first cut printed "last seen"
        # for both, which told a working agent's row that it was dead.
        bar = "<span class='%s text-xs'>reports no quota</span>" % DIM
    else:
        bar = "<span class='%s text-xs'>last seen %s</span>" % (
            DIM, escape((a.get("last_seen") or "—")[:16].replace("T", " ")))
    ctx = a.get("ctx_pct")
    ctx_h = ""
    if live and ctx is not None:
        cls = "text-error" if ctx >= 80 else ("text-warning" if ctx >= 65 else DIM)
        ctx_h = "<span class='%s %s text-xs' title='context window'>ctx %d%%</span>" % (
            cls, MONO, round(ctx))
    task_h = ("<a class='%s %s' href='/t/%s'>%s</a>" % (
        LINK, MONO, escape(a["current_task"]), escape(a["current_task"]))
        if a.get("current_task") else "<span class='%s'>—</span>" % DIM)
    roles = " ".join(a.get("roles") or [])
    role_h = ("<span class='badge badge-sm badge-outline'>%s</span>" % escape(roles)) if roles else ""
    back_in = "<input type='hidden' name='back' value='%s'>" % escape(back) if back else ""
    if human and project:
        if "coordinator" in (a.get("roles") or []):
            role_h += ("<form method='POST' action='/roles/coordinator/unpin' class='inline m-0'>"
                       "<input type='hidden' name='project' value='%s'>%s"
                       "<button type='submit' class='chip chip-act' "
                       "title='Let the election decide again'>unpin</button></form>"
                       % (escape(project), back_in))
        elif st in ("alive", "stalled"):
            role_h += ("<form method='POST' action='/roles/coordinator/pin' class='inline m-0'>"
                       "<input type='hidden' name='project' value='%s'>"
                       "<input type='hidden' name='agent' value='%s'>%s"
                       "<button type='submit' class='chip chip-act' "
                       "title='Pin this agent as coordinator'>make coordinator</button></form>"
                       % (escape(project), escape(a["id"]), back_in))
    stop = a.get("stop")
    silent = (a.get("silent_min") is not None and a["silent_min"] >= SILENT_MIN
              and st == "alive")
    note = ""
    if stop:
        note = "<p class='ag-note text-error'>%s</p>" % escape(stop)
    elif silent:
        note = "<p class='ag-note text-warning'>silent %d min</p>" % a["silent_min"]
    return ("<div class='ag' data-agent data-status='%s' data-mins='%d'>"
            "<span class='ag-model'>%s</span>"
            "<span class='ag-task'>%s</span>"
            "<span class='ag-meter'>%s</span>"
            "<span class='ag-ctx'>%s</span>"
            "<span class='ag-grants'>%s%s</span>"
            "<span class='%s ag-id' title='%s'>%s</span>"
            "%s</div>" % (
                escape(st), mins,
                escape(a.get("model") or a.get("harness") or "?"),
                task_h, bar, ctx_h,
                grant_chips(a, project, known, human, back), role_h,
                # The id, small and dim, with the host as its tooltip — not the other way
                # round, which is how the first cut had it. What was wrong with the old
                # block was that the id SHOUTED, not that it was there: it is the handle
                # you paste into `board grant <id>`, and a row you cannot name is a row
                # you cannot act on from a shell.
                DIM + " " + MONO, escape(a.get("host") or ""), escape(a["id"]),
                note))


QUEUE_GROUPS = (
    ("stopped", "stopped", ("blocked", "orphaned")),
    ("flight", "in flight", ("claimed", "merging", "in_review")),
    ("waiting", "waiting", ("open",)),
)


def queue_card(t, human, back, questions, big, hidden=False, multi=False):
    """A task. `big` ones carry their title at reading size; the rest are one line,
    because forty rows that all look important look like a spreadsheet and get read like
    one.

    No owner column: it said `6320` — the tail of an agent id, which is not information —
    and the fleet directly below already says which agent is on which task, by model. One
    cross-reference beats a column of hashes.

    priority and size are rendered ONCE each, by the same helpers the task page uses:
    they come back as a number for a reader and as a control for the owner of the board.
    The first cut drew both, so every row showed its priority twice and its size twice."""
    st = t.get("status") or "unknown"
    mins = int(mins_since(t.get("updated") or t.get("created"))) if (t.get("updated") or t.get("created")) else 0
    pn = pr_num(t.get("pr"))
    pr_h = (("<a class='%s %s' href='%s'>#%s</a>" % (LINK, MONO, escape(t["pr"]), escape(pn))
             if str(t.get("pr", "")).startswith("http") else
             "<span class='%s'>#%s</span>" % (MONO, escape(pn))) if pn else "")
    # One container owning the grid area, not N items placed into it: named-area
    # placement does not auto-flow, so two questions on the same task landed in the
    # identical cell and drew on top of each other.
    qs = ("<div class='tk-qs'>%s</div>" % "".join(
        q_inline(q, q["answer"] if q["status"] == "defaulted" else None)
        for q in questions)) if questions else ""
    return ("<article class='tk-row %s%s' data-task data-status='%s' data-mins='%d' id='%s'%s>"
            "<span class='tk-pri'>%s</span>"
            "<a class='tk-id %s %s' href='/t/%s'>%s</a>"
            "<span class='badge badge-sm %s tk-st'>%s</span>"
            "<h4 class='tk-title'>%s%s</h4>"
            "<span class='tk-meta'>%s%s</span>"
            "%s</article>" % (
                "tk-big" if big else "", " " + SPINE.get(st, "") if SPINE.get(st) else "",
                escape(st), mins, escape(t["id"]),
                # Hidden in the markup and not only by the script at the end of <body>:
                # thirty landed rows would otherwise paint and then disappear, and stay
                # for good if the script never runs.
                " style='display:none;'" if hidden else "",
                prio_cell(t, human, back),
                LINK, MONO, escape(t["id"]), escape(t["id"]),
                BADGE.get(st, "badge-ghost"), escape(st),
                where_badges(t, multi), md(t.get("title"), inline=True),
                size_cell(t, human, back), pr_h + plan_chips(t) + " " + when(
                    t.get("last_activity") or t.get("updated") or t.get("created"),
                    "last activity ")
                + done_button(t, human, back),
                qs))


def when(ts, label=""):
    """A timestamp a person can read at a glance — "3h ago" — with the exact UTC time
    on hover and in the markup. Relative on the row, because "is this fresh" is the
    question a queue answers; exact on hover, because the log speaks UTC."""
    if not ts:
        return ""
    m = int(mins_since(ts))
    rel = ("just now" if m < 1 else "%dm ago" % m if m < 60 else
           "%dh ago" % (m // 60) if m < 48 * 60 else "%dd ago" % (m // 1440))
    return ("<time class='%s %s text-xs whitespace-nowrap' datetime='%s' title='%s%s UTC'>%s</time>"
            % (MONO, DIM, escape(ts), escape(label), escape(ts[:16].replace("T", " ")), rel))


def task_bump(tid, b):
    """▲/▼ on the owner's list: five points a press, inside 0–100. An unset priority
    counts as the board's default 50."""
    b = b or {}
    human_only(b, "changing a priority")
    d = b.get("dir")
    if d not in ("up", "down"):
        raise Err(400, "dir must be up or down")
    t = db.execute("SELECT priority FROM tasks WHERE id=?", (tid,)).fetchone()
    if not t:
        raise Err(404, "unknown task %s" % tid)
    cur = 50 if t["priority"] is None else t["priority"]
    return task_patch(tid, HUMAN, dict(b, priority=max(0, min(100, cur + (5 if d == "up" else -5)))))


def prio_buttons(t, back, human):
    """The priority, with a button either side for the owner; just the number for an agent."""
    p = 50 if t.get("priority") is None else t["priority"]
    num = "<span class='%s w-8 text-center text-sm'>%d</span>" % (MONO, p)
    if not human:
        return num
    def btn(d, sym, what):
        return ("<form method=post action='/t/%s/bump' class='m-0'>"
                "<input type=hidden name=dir value='%s'><input type=hidden name=back value='%s'>"
                "<button class='btn btn-ghost btn-sm min-h-11 min-w-11 px-0' "
                "aria-label='%s prioritet for %s'>%s</button></form>" % (
                    escape(t["id"]), d, escape(back), what, escape(t["id"]), sym))
    return ("<span class='prio inline-flex items-center'>%s%s%s</span>"
            % (btn("down", "\u25bc", "Senk"), num, btn("up", "\u25b2", "\u00d8k")))


def plan_chips(t):
    """Kind, milestone and what the task waits for — as small marks after the size.

    `feature` is the default kind and is not drawn: forty rows that all say feature say
    nothing, and the ones that say bug or incident are the ones worth seeing."""
    out = []
    k = t.get("kind")
    if k and k != "feature":
        out.append("<span class='badge badge-sm %s'>%s</span>" % (
            "badge-error" if k == "incident" else "badge-outline", escape(k)))
    if t.get("milestone"):
        out.append("<span class='badge badge-sm badge-ghost' title='milestone'>%s</span>"
                   % escape(t["milestone"]))
    w = t.get("waiting_on") or []
    if w:
        out.append("<span class='%s text-xs' title='waits for these to land'>after %s</span>"
                   % (DIM, " ".join("<a class='%s %s' href='/t/%s'>%s</a>" % (
                       LINK, MONO, escape(x), escape(x)) for x in w)))
    return "".join(" " + x for x in out)


def where_badges(t, multi):
    """Repo (and project when the page shows more than one) as small marks."""
    out = []
    if multi and t.get("project"):
        out.append("<span class='badge badge-sm badge-outline' title='project'>%s</span>"
                   % escape(t["project"]))
    if t.get("repo"):
        out.append("<span class='badge badge-sm badge-ghost' title='repo'>%s</span>"
                   % escape(t["repo"]))
    return "".join(out) + " " if out else ""


def checkoff_form(t, small=False, back="", project=""):
    """A checkbox that marks the owner's task done. On the task page ticking starts a 4 s
    countdown with Angre, then submits and jumps to the next task (THEME_JS). On a /status
    row (`back`) ticking only reveals Bekreft, and the press returns there. A task held by
    `after` can still be ticked: the owner may have done it anyway. <noscript> gets a button."""
    held = t.get("waiting_on") or []
    label = "Ferdig — gå til neste"
    why = ("<span class='text-sm text-warning'>Venter formelt på %s — kryss av hvis du har "
           "gjort det likevel</span>" % escape(" ".join(held)) if held else "")
    hidden = "<input type='hidden' name='back' value='%s'>" % escape(back) if back else ""
    hidden += "<input type='hidden' name='project' value='%s'>" % escape(project) if project else ""
    if small:
        return ("<form method='POST' action='/t/%s/checkoff' class='m-0 inline-flex items-center gap-2'>%s"
                "<input type='checkbox' class='checkbox' data-reveal autocomplete='off' aria-label='Ferdig'>"
                "<button type='submit' class='badge badge-sm badge-success cursor-pointer' data-reveal-btn hidden>Bekreft</button>"
                "<noscript><button type='submit' class='badge badge-sm badge-success cursor-pointer'>Bekreft</button></noscript>"
                "</form>" % (escape(t["id"]), hidden))
    return ("<form method='POST' action='/t/%s/checkoff' class='m-0'>"
            "%s<label class='flex min-h-12 cursor-pointer items-center gap-3 text-lg'>"
            "<input type='checkbox' class='checkbox' data-autosubmit autocomplete='off'><span>%s</span></label>"
            "<span class='text-lg' role='status' aria-live='polite' data-undo-note hidden>Ferdig ✓ — går til neste om "
            "<b>4</b> s <button type='button' class='btn btn-outline min-h-10' data-undo>Angre</button></span>"
            "%s<noscript><button type='submit' class='btn btn-primary min-h-12'>%s</button></noscript></form>"
            % (escape(t["id"]), hidden, label, why, label))


def done_button(t, human, back):
    """The one control on a task that is the owner's own work: say it is done."""
    if not (human and t.get("human") and t.get("status") not in ("done", "archived")
            and not t.get("merge_sha") and not t.get("pr")):
        return ""
    return " " + checkoff_form(t, small=True, back=back)


def queue(p, human, back, multi=False):
    """The queue, grouped by what is actually happening to the work: stopped first
    because it wants you, then what is being worked, then what is waiting.

    A single table sorted by priority could not answer "what is going on" without
    reading every row's status column. The groups answer it before you read anything,
    and priority still orders within each one."""
    by_task = {}
    for q in p["questions"] + p["questions_defaulted"]:
        if q.get("task"):
            by_task.setdefault(q["task"], []).append(q)
    shown, html = set(), []
    left = list(p["tasks"])
    # Said BEFORE the landed rows are added, and about the live queue only. Testing
    # `html` at the end instead meant a project whose only rows were `done` never got
    # this line — and since landed is hidden by the default filter, its queue read as a
    # blank space with nothing to say why.
    if not left:
        html.append("<p class='%s mt-2 text-sm'>The queue is empty. Add the next piece of "
                    "work with <code class='rounded bg-base-200 px-1 font-mono'>board task "
                    "create</code>.</p>" % DIM)
    # The owner's own tasks first, and apart: they are not "waiting" for the fleet, and
    # an agent will never pick them up. Left in the queue they read as work in hand.
    mine = yours(p)
    if mine:
        html.append("<h3 class='grp grp-stopped'>for you<span class='%s grp-n'>%d</span></h3>"
                    % (MONO, len(mine)))
        for t in mine:
            shown.add(t["id"])
            html.append(queue_card(t, human, back, by_task.get(t["id"], ()), multi=multi, big=False))
        left = [t for t in left if t["id"] not in shown]
    for key, label, statuses in QUEUE_GROUPS:
        rows = [t for t in left if (t.get("status") or "") in statuses]
        if not rows:
            continue
        html.append("<h3 class='grp grp-%s'>%s<span class='%s grp-n'>%d</span></h3>"
                    % (key, label, MONO, len(rows)))
        for i, t in enumerate(rows):
            shown.add(t["id"])
            # The first row of stopped and of in-flight is the one you are most likely to
            # act on; waiting is a queue and its front is its first row.
            html.append(queue_card(t, human, back, by_task.get(t["id"], ()), multi=multi,
                                   big=(i == 0 and key != "waiting")))
    other = [t for t in left if t["id"] not in shown]
    if other:
        html.append("<h3 class='grp'>other<span class='%s grp-n'>%d</span></h3>" % (MONO, len(other)))
        for t in other:
            shown.add(t["id"])
            html.append(queue_card(t, human, back, by_task.get(t["id"], ()), multi=multi, big=False))
    costs = p.get("costs") or {}
    done = [dict(brief(t), cost=costs.get(t["id"])) for t in db.execute(
        "SELECT * FROM tasks WHERE project=? AND status='done' ORDER BY updated DESC LIMIT 30",
        (p["name"],))]
    if done:
        # No data-task on the heading: the row loop counts every [data-task] into the
        # rail's "N shown, M hidden" readout, so the heading reported itself as a task.
        # Empty groups are hidden by the group pass, which needs no marker here.
        html.append("<h3 class='grp grp-landed'>landed<span class='%s grp-n'>%d</span></h3>"
                    % (MONO, len(done)))
        for t in done:
            shown.add(t["id"])
            # Landed rows carry their own questions like any other: a task can be done
            # with a question still open on it, and `shown` then denies it the fallback
            # card too — so it vanished from the board entirely while the API still
            # reported it open. `board task cleanup-done` makes that routine.
            html.append(queue_card(t, human, back, by_task.get(t["id"], ()), multi=multi,
                                   big=False, hidden=True))
    return "".join(html), shown


def limits_row(p, human):
    """The two numbers the owner sets, on one line under the fleet they govern."""
    b = p.get("budget") or {}
    ceilings = {win_name(k): float(v or 0) for k, v in (b.get("ceilings") or {}).items()}
    used = {win_name(k): float(v or 0) for k, v in (b.get("windows") or {}).items()}
    windows = sorted(set(list(ceilings) + list(used)) or {"5h", "7d"})
    over = set(b.get("overridden") or [])
    rows = "".join(gauge(w, used.get(w), ceilings.get(w), p["name"], human, w in over)
                   for w in windows)
    if not over:
        src_txt = "from board-policy.json"
    elif over >= set(windows):
        src_txt = "set here"
    else:
        src_txt = "%s set here" % ", ".join(sorted(over))
    wip, unrev = int(p.get("wip") or 0), int(p.get("unreviewed") or 0)
    if human:
        wip_ctl = ("<form method='POST' action='/projects/%s/ceilings' class='m-0 inline-flex items-baseline gap-1'>"
                   "<input type='hidden' name='project' value='%s'>"
                   "<input class='cell-num %s' type='number' name='wip' min='1' max='99' "
                   "value='%d' data-autosave aria-label='review limit'>"
                   "<button type='submit' class='sr-only-btn'>Set</button></form>"
                   % (escape(p["name"]), escape(p["name"]), MONO, wip))
    else:
        wip_ctl = "<span class='%s'>%d</span>" % (MONO, wip)
    return ("<div class='lim'><div class='lim-head'><span>ceilings</span>"
            "<span class='%s text-xs'>%s</span></div>%s"
            # A DIV and not a P: <form> is not allowed inside <p>, so the browser closed
            # the paragraph at the form's start tag and re-parented it as a sibling —
            # which is why the number sat on a line of its own with no rule able to pull
            # it back. Nothing in the markup showed it; only the live DOM did.
            "<div class='lim-wip'><span class='%s'>waiting for review</span>"
            "<span class='of'><span class='%s'>%d of</span>%s</span></div></div>" % (
                DIM, escape(src_txt), rows, DIM, MONO, unrev, wip_ctl))


def band_head(p, human):
    """The project's name, stuck to the top of the viewport for as long as you are
    inside that project.

    This is the fix for the complaint that started the redesign: with four projects
    stacked as identical accordions, nothing on screen told you which one you were
    reading once its heading had scrolled away. The name now stays, and a rule runs the
    full height of the band beside everything that belongs to it."""
    pause = ("<span class='badge badge-sm badge-error'>paused: %s</span>"
             % escape(p["paused"]) if p.get("paused") else "")
    btn = ""
    if human:
        act, label, cls, confirm = (
            ("resume", "Resume", "badge-success", "")
            if p.get("paused") else
            ("pause", "Pause", "badge-ghost",
             " data-confirm='Pause the project? Agents finish what they hold and take nothing new.'"))
        btn = ("<form method='POST' action='/projects/%s/%s' class='inline m-0'%s>"
               "<input type='hidden' name='project' value='%s'>"
               "<button type='submit' class='badge badge-sm %s cursor-pointer'>%s</button>"
               "</form>" % (escape(p["name"]), act, confirm, escape(p["name"]), cls, label))
    return ("<div class='band-head'><h2 class='band-name'><a href='/p/%s'>%s</a></h2>%s%s%s%s</div>" % (
        escape(urllib.parse.quote(p["name"], safe="")), escape(p["name"]), phase_control(p, human), tell(p),
        (" " + pause) if pause else "", (" " + btn) if btn else ""))


def milestone_row(p):
    """One line per milestone still in progress: how many tasks and points have closed.

    Points when the tasks are sized, because five one-point tasks closed out of six is
    not the same progress as one thirteen-point task left of six."""
    ms = p.get("milestones") or []
    if not ms:
        return ""
    rows = []
    for m in ms:
        pts = m["points"]
        pct = round(100.0 * (m["points_closed"] if pts else m["closed"]) / (pts or m["tasks"]))
        rows.append(
            "<div class='flex flex-wrap items-center gap-3 text-sm'>"
            "<b class='font-semibold'>%s</b>"
            "<progress class='progress w-32' value='%d' max='100'></progress>"
            "<span class='%s %s text-xs'>%d/%d tasks%s</span></div>" % (
                escape(m["name"]), pct, MONO, DIM, m["closed"], m["tasks"],
                (" · %d/%d pts" % (m["points_closed"], pts)) if pts else ""))
    return ("<div class='mt-2'><p class='%s'>milestones</p>%s</div>" % (LBL, "".join(rows)))


def new_task_form(p, human, back):
    """Put work on the board from the page — the phone, above all.

    The human tests after deploy (§5), in dev or in prod, and until now a bug found there
    had to wait for a terminal to become `board task create`. A support request, an
    incident, or a thing only the owner can do, all start here too."""
    if not human:
        return ""
    name = escape(p["name"])
    kinds = "".join("<option value='%s'>%s</option>" % (k, k) for k in KINDS)
    known = [m["name"] for m in p.get("milestones") or []]
    dl = "".join("<option value='%s'>" % escape(m) for m in known)
    return (
        "<details class='mt-3'><summary class='%s cursor-pointer text-sm'>+ new task</summary>"
        "<form method='POST' action='/tasks/new' class='mt-2 grid max-w-[42rem] gap-3'>"
        "<input type='hidden' name='project' value='%s'>"
        "<input type='hidden' name='back' value='%s'>"
        "<input class='input w-full' type='text' name='title' required maxlength='200' "
        "placeholder='what should happen' aria-label='title'>"
        "<textarea class='textarea w-full' name='spec' rows='4' "
        "placeholder='details, steps to reproduce, acceptance — markdown' aria-label='spec'></textarea>"
        "<div class='flex flex-wrap items-center gap-3'>"
        "<select class='select w-auto' name='kind' aria-label='kind'>%s</select>"
        "<input class='input w-24' type='number' name='priority' min='0' max='100' step='5' "
        "placeholder='prio' aria-label='priority'>"
        "<input class='input w-40' type='text' name='milestone' list='ms-%s' "
        "placeholder='milestone' aria-label='milestone'><datalist id='ms-%s'>%s</datalist>"
        "<input class='input w-40' type='text' name='after' placeholder='after T-1,T-2' "
        "aria-label='waits for'>"
        "<label class='flex items-center gap-2 text-sm'><input type='checkbox' "
        "class='checkbox' name='human' value='1'>for me, not an agent</label></div>"
        "<button type='submit' class='btn btn-primary min-h-12 w-auto justify-self-start'>"
        "Create task</button></form></details>" % (
            DIM, name, escape(back), kinds, name, name, dl))


def html_status(project, token="", human=False, alldone=False):
    s = status(project)
    h = [head("board", "<span class='%s text-xs'>%s</span>" % (
        MONO + " " + DIM, escape(s["generated"][11:16] + " UTC")), (("/v2/", "v2"),), human)]
    fy = for_you(s, multi_projects(s)) if alldone else "x"
    if alldone and not fy:  # Til deg is empty: no own tasks, none blocked on him, no questions
        h.append("<div role='status' class='mt-4 rounded-box border border-l-4 border-base-300 "
                 "border-l-success bg-base-200 p-3 font-semibold'>Alt gjort ✓</div>")
    if s.get("ntfy_failures_since_success", 0) > 0:
        fails = s["ntfy_failures_since_success"]
        h.append("<div class='mt-4 rounded-box border border-l-4 border-base-300 "
                 "border-l-error bg-base-200 p-3 text-sm'>"
                 "<b class='font-semibold text-error'>Push notifications are failing:</b> "
                 "%d %s have not gone out since the last one that did. Check NTFY_URL and "
                 "the topic's credentials.</div>" % (
                     fails, "push" if fails == 1 else "pushes"))
    if not s["projects"]:
        h.append("<div class='mt-8 rounded-box border border-dashed border-base-300 "
                 "px-4 py-10 text-center %s'>No projects yet.<br>"
                 "Run <code class='rounded bg-base-200 px-1 font-mono'>board project init</code> "
                 "in a project to put it here.</div>" % DIM)
        return page("board", "".join(h))
    h.append(watchline(s))
    multi = multi_projects(s)
    h.append(for_you(s, multi))
    # The night and the quota on one row: what happened, and what is left to spend.
    h.append("<div class='topband'>%s%s</div>" % (
        night_band([e for p in s["projects"] for e in (p.get("ribbon") or [])]),
        fleet_runway(s)))
    h.append(rail(s))
    back = "/status?project=" + urllib.parse.quote(project) if project else "/status"
    for p in sorted(s["projects"], key=last_activity, reverse=True):
        known = sorted(set(GRANT_VOCAB) | {g for a in p["agents"] for g in (a.get("grants") or [])})
        ceilings = {win_name(k): float(v or 0)
                    for k, v in ((p.get("budget") or {}).get("ceilings") or {}).items()}
        h.append("<section class='band pj' data-p='%s'>" % escape(p["name"]))
        h.append(band_head(p, human))
        h.append("<div class='band-body'>")
        if p.get("goal"):
            h.append("<p class='band-goal %s'>%s</p>" % (DIM, md(p["goal"], inline=True)))
        if (p.get("budget") or {}).get("ceilings_missing"):
            h.append("<p class='mt-2 rounded-box border border-l-4 border-base-300 "
                     "border-l-error bg-base-200 p-3 text-sm'>%s</p>"
                     % escape(p["budget"]["note"]))
        h.append(milestone_row(p))
        rows_html, shown = queue(p, human, back, multi)
        h.append(rows_html)
        h.append(new_task_form(p, human, back))
        h.append("<div class='band-foot'><div class='fleet'>"
                 "<div class='fleet-head'><span>fleet</span>"
                 "<span data-agent-badge class='%s text-xs'></span>"
                 "<form method='POST' action='/agents/cleanup' class='m-0 ml-auto' "
                 "data-confirm='Mark every agent that has been dead for a day as finished?'>"
                 "<input type='hidden' name='project' value='%s'>"
                 "<input type='hidden' name='older_than' value='24h' data-agent-cleanup>"
                 "<button type='submit' class='badge badge-sm badge-ghost cursor-pointer'>"
                 "Clear out dead</button></form></div>" % (DIM, escape(p["name"])))
        if not p["agents"]:
            h.append("<p class='%s text-sm'>No agent has registered here yet. Run "
                     "<code class='rounded bg-base-200 px-1 font-mono'>/next</code> in the "
                     "project to start one.</p>" % DIM)
        for a in p["agents"]:
            h.append(agent_line(a, ceilings, human, p["name"], known, back))
        h.append("</div>")
        h.append(limits_row(p, human))
        h.append("</div>")
        adrift = lambda q: not q.get("task") or q["task"] not in shown
        loose = [q for q in p["questions"] if adrift(q)]
        loose_d = [q for q in p["questions_defaulted"] if adrift(q)]
        kt = known_tasks(loose + loose_d)      # one lookup for all this project's cards
        if loose:
            h.append("<p class='%s'>waiting for an answer from you</p>" % LBL)
            h.append("<div class=qgrid>%s</div>" % "".join(q_card(q, known=kt) for q in loose))
        if loose_d:
            h.append("<p class='%s'>the board answered itself — you can still override it</p>" % LBL)
            h.append("<div class=qgrid>%s</div>"
                     % "".join(q_card(q, q["answer"] or "", kt) for q in loose_d))
        h.append("</div></section>")
    h.append(FOCUS)
    return page("board", "".join(h))


def cost_block(d):
    """What the task has cost so far, and who spent it.

    The estimate is shown against it on purpose: side by side they are a measurement of
    the estimator, which is the only reason a relative size is worth writing down. A
    dispatch still missing its token count is named rather than quietly dropped — the
    sum would otherwise read as a total when it is a floor."""
    ds = d.get("dispatches") or []
    c = d.get("cost") or {}
    if not ds:
        return ("<p class='%s text-sm'>No subagent has reported a cost on this task yet. "
                "The coordinator records one with "
                "<code class='rounded bg-base-200 px-1 font-mono'>board task progress "
                "--dispatch role:model --tokens N</code>.</p>" % DIM)
    rows = "".join(
        "<tr><td class='%s py-1 pr-3 align-top whitespace-nowrap text-xs'>%s"
        "<td class='py-1 pr-3 align-top'>%s<td class='%s py-1 pr-3 align-top'>%s"
        "<td class='%s py-1 pr-3 align-top text-right whitespace-nowrap'>%s"
        "<td class='%s py-1 align-top'>%s" % (
            MONO + " " + DIM, escape((x.get("ts") or "")[:16].replace("T", " ")),
            escape(x.get("role") or ""), MONO, escape(x.get("model") or ""),
            MONO, toks(x["tokens"]) if x.get("tokens") is not None else "—",
            DIM, md(x.get("result"), inline=True))
        for x in ds)
    est = d.get("estimate")
    per = ""
    if est and c.get("tokens") and c.get("complete"):
        per = " <span class='%s'>%s per point</span>" % (DIM, toks(c["tokens"] / float(est)))
    total = ("<p class='mt-2 text-sm'><b class='%s font-semibold'>%s</b> tokens over %d "
             "%s%s%s</p>" % (
                 MONO, toks(c.get("tokens")), c.get("dispatches", 0),
                 "dispatch" if c.get("dispatches") == 1 else "dispatches",
                 "" if c.get("complete") else
                 " <span class='text-warning'>— at least one has not reported its tokens, "
                 "so this is a floor</span>", per))
    return ("<div class='min-w-0 overflow-x-auto'><table class='w-full text-sm'>"
            "<thead><tr class='%s text-xs'><th class='py-1 pr-3 text-left font-semibold'>when"
            "<th class='py-1 pr-3 text-left font-semibold'>role"
            "<th class='py-1 pr-3 text-left font-semibold'>model"
            "<th class='py-1 pr-3 text-right font-semibold'>tokens"
            "<th class='py-1 text-left font-semibold'>result</thead>"
            "<tbody>%s</tbody></table></div>%s" % (DIM, rows, total))


def task_controls(d, human, project=""):
    """The two things you do to a task from outside it: take it back, or put it away.

    Both refuse for an agent that does not own the task, and both go through for the
    owner of the board — a task held by an agent that has stopped moving is exactly the
    case a person is looking at this page to fix."""
    if not human:
        return ""
    tid = escape(d["id"])
    rel = ("<form method='POST' action='/t/%s/release' class='m-0' "
           "data-confirm='Put this task back in the queue? Whoever holds it loses it.'>"
           "<input type='hidden' name='back' value='/t/%s'>"
           "<button type='submit' class='btn btn-outline min-h-10'>Put back in the queue</button>"
           "</form>" % (tid, tid)) if d.get("status") not in ("done", "archived") else ""
    arc = ("<form method='POST' action='/t/%s/archive' class='m-0' "
           "data-confirm='Archive this task? It leaves the board and the queue.'>"
           "<input type='hidden' name='back' value='/status'>"
           "<button type='submit' class='btn btn-outline min-h-10'>Archive</button></form>"
           % tid) if d.get("status") != "archived" else ""
    done = checkoff_form(d, project=project) if d.get("human") and d.get("status") not in (
                "done", "archived") and not d.get("merge_sha") and not d.get("pr") else ""
    if not (rel or arc or done):
        return ""
    return "<div class='mt-4 flex flex-wrap items-center gap-3'>%s%s%s</div>" % (done, rel, arc)


def plan_form(d, human):
    """Change when, and by whom: kind, milestone, what it waits for, whether it is the
    owner's own. The fields an agent sets from the CLI, for the person on the page."""
    if not human or d.get("status") in ("done", "archived"):
        return ""
    tid = escape(d["id"])
    kinds = "".join("<option value='%s'%s>%s</option>" % (
        k, " selected" if (d.get("kind") or "feature") == k else "", k) for k in KINDS)
    return (
        "<details class='mt-4'><summary class='%s cursor-pointer text-sm'>plan: kind, "
        "milestone, order, who</summary>"
        "<form method='POST' action='/t/%s/plan' class='mt-2 flex flex-wrap items-center gap-3'>"
        "<input type='hidden' name='back' value='/t/%s'>"
        "<select class='select w-auto' name='kind' aria-label='kind'>%s</select>"
        "<input class='input w-40' type='text' name='milestone' value='%s' "
        "placeholder='milestone' aria-label='milestone'>"
        "<input class='input w-40' type='text' name='after' value='%s' "
        "placeholder='after T-1,T-2' aria-label='waits for'>"
        "<label class='flex items-center gap-2 text-sm'><input type='checkbox' class='checkbox' "
        "name='human' value='1'%s>for %s, not an agent</label>"
        "<button type='submit' class='btn btn-outline min-h-10'>Save</button></form></details>"
        % (DIM, tid, tid, kinds, escape(d.get("milestone") or ""),
           escape(",".join(jl(d.get("after")))), " checked" if d.get("human") else "",
           escape(HUMAN)))


def owner_pos(d, human):
    """"Oppgave 2 av 7" and "Hopp over" for a task in the owner's list."""
    if not (human and d.get("human") and d.get("status") == "open"):
        return ""
    ids = [t["id"] for t in owner_list()]
    if d["id"] not in ids:
        return ""
    i = ids.index(d["id"])
    skip = ("<a class='%s text-sm' href='/t/%s'>Hopp over</a>" % (LINK, escape(ids[i + 1]))
            if i + 1 < len(ids) else "")
    return " %s<span class='%s text-sm'>Oppgave %d av %d</span> %s" % (
        where_badges(d, multi_projects()), DIM, i + 1, len(ids), skip)


def clip(text, n):
    """At most n characters, cut at a word and marked, so a title never ends mid-word."""
    return text if len(text) <= n else text[:n].rsplit(" ", 1)[0] + " \u2026"


def focus_row(ident, href, title, extra="", actions=""):
    return ("<li class='frow'><a class='%s %s' href='%s'>%s</a>"
            "<span class='ftitle'>%s</span>%s<span class='facts'>%s</span></li>" % (
                LINK, MONO, href, escape(ident), md(clip(title or "", 140), inline=True, links=False),
                extra, actions))


def html_focus(project, token="", human=False, milestone=None):
    """/p/<project>: one project, in the order the owner works it — what blocks the
    agents, the agents, his own decisions and tasks, the milestones. Layout A and B are
    the same markup; the <html> class from THEME_JS arranges it (see .focus in input.css)."""
    d = focus_data(project, milestone)
    p = d["project"]
    qp = urllib.parse.quote(project, safe="")
    back = "/p/" + qp + ("?m=" + urllib.parse.quote(milestone) if milestone else "")
    known = sorted(set(GRANT_VOCAB) | {g for a in p["agents"] for g in (a.get("grants") or [])})
    nblock = len(d["blockers"])
    names = [r["name"] for r in db.execute("SELECT name FROM projects ORDER BY name")]
    right = ("<span class='badge %s'>%d blokkert</span>"
             "<span class='plinks'>%s</span>"
             "<span class='themer' role='group' aria-label='oppsett: A én kolonne, B tre felt'>"
             "<button type='button' class='th' data-lay-set='a' aria-pressed='false'>A</button>"
             "<button type='button' class='th' data-lay-set='b' aria-pressed='false'>B</button></span>"
             % ("badge-warning" if nblock else "badge-ghost", nblock, "".join(
                 "<a class='%s%s' href='/p/%s'>%s</a>" % (
                     LINK, " font-semibold" if n == project else "",
                     escape(urllib.parse.quote(n, safe="")), escape(n)) for n in names)))
    # Not ("/status", "board"): head() marks that link for THEME_JS to point at the last
    # project, which on this page is this page. This one always goes to the overview.
    h = [head(project, right, (), human).replace(
        "<nav class='ml-auto flex items-center gap-4 text-sm'>",
        "<nav class='ml-auto flex items-center gap-4 text-sm'>"
        "<a class='%s' href='/status'>alle prosjekter</a>"
        "<a class='%s' href='/v2/p/%s'>v2</a>" % (LINK, LINK, escape(qp)), 1)]

    def mlink(key, label, extra=""):
        on = (milestone or None) == key
        href = "/p/%s%s" % (qp, "?m=" + urllib.parse.quote(key) if key else "")
        return "<a class='mlink%s' href='%s'%s>%s%s</a>" % (
            " on" if on else "", escape(href), " aria-current='true'" if on else "",
            escape(label), extra)
    ms = [mlink(None, "Alle")]
    for m in d["milestones"]:
        pts = m["points"]
        pct = round(100.0 * (m["points_closed"] if pts else m["closed"]) / ((pts or m["tasks"]) or 1))
        ms.append(mlink(m["name"], m["name"],
                        "<progress class='progress w-full' value='%d' max='100'></progress>"
                        "<span class='%s text-xs'>%d/%d oppgaver · %d beslutninger</span>" % (
                            pct, DIM, m["closed"], m["tasks"], m["open_decisions"])))
    ms.append(mlink("-", "uten milepæl"))

    def bl(b):
        if b["kind"] == "question":
            return focus_row(b["id"], "/q/" + escape(b["id"]), b["title"],
                             " <span class='%s text-xs'>venter: %s</span>" % (DIM, escape(b["task"])),
                             default_button(b, back) if human else "")
        if b["kind"] == "grant":
            act = ("<form method=post action='/agents/%s/grants' class='m-0'>"
                   "<input type=hidden name=project value='%s'><input type=hidden name=grant value='%s'>"
                   "<input type=hidden name=back value='%s'>"
                   "<button class='btn btn-primary min-h-11'>Gi %s</button></form>" % (
                       escape(b["agent"]), escape(project), escape(b["grant"]), escape(back),
                       escape(b["grant"]))) if human else ""
            return focus_row(b["id"], "/t/" + escape(b["id"]), b["title"],
                             " <span class='%s text-xs'>%s trenger %s</span>" % (
                                 DIM, escape(b["agent"]), escape(b["grant"])), act)
        if b["kind"] == "human_task":
            act = ("<form method=post action='/t/%s/done' class='m-0'>"
                   "<input type=hidden name=project value='%s'><input type=hidden name=back value='%s'>"
                   "<button class='btn btn-outline min-h-11'>Gjort</button></form>" % (
                       escape(b["id"]), escape(project), escape(back))) if human else ""
            return focus_row(b["id"], "/t/" + escape(b["id"]), b["title"],
                             " <span class='badge badge-sm badge-warning'>låser opp %d</span>" % b["unblocks"], act)
        return focus_row(b["id"], "/t/" + escape(b["id"]), b["title"],
                         " <span class='%s text-xs'>%s</span>" % (DIM, escape(b.get("note") or "")))
    blk = ("<ul class='flist'>%s</ul>" % "".join(bl(b) for b in d["blockers"])
           if d["blockers"] else "<p class='%s text-sm'>Ingenting blokkerer agentene.</p>" % DIM)

    def ag(a):
        task = ("<a class='%s %s' href='/t/%s'>%s</a> %s" % (
            LINK, MONO, escape(a["task"]), escape(a["task"]), escape(a["task_title"] or ""))
            if a["task"] else "<span class='%s'>ledig</span>" % DIM)
        wait = (" · venter på <a class='%s' href='/q/%s'>%s</a>" % (LINK, escape(a["waiting_on"]),
                escape(a["waiting_on"])) if a["waiting_on"] else "")
        return ("<li class='arow'><span class='dot %s' aria-hidden='true'></span>"
                "<b class='%s text-sm'>%s</b><span class='text-sm'>%s"
                "<span class='%s text-xs'> · %s%s</span></span>"
                "<span class='ag-grants'>%s</span></li>" % (
                    "dot-on" if a["alive"] else "dot-off", MONO, escape(a["id"]), task, DIM,
                    escape(a["task_status"] or a["status"]), wait,
                    grant_chips(a["row"], project, known, human, back)))
    ags = ("<ul class='flist'>%s</ul>" % "".join(ag(a) for a in d["agents"])
           if d["agents"] else "<p class='%s text-sm'>Ingen agenter jobber nå.</p>" % DIM)

    dec = "".join(focus_row(q["id"], "/q/" + escape(q["id"]), q["text"],
                            " <span class='badge badge-sm badge-ghost'>%s</span>" % (
                                "board svarte" if q["status"] == "defaulted" else "beslutning"),
                            default_button(q, back) if human else "")
                  for q in d["decisions"])

    def tr(t):
        mb = (" <span class='badge badge-sm badge-ghost'>%s</span>" % escape(t["milestone"])
              if t.get("milestone") else "")
        return focus_row(t["id"], "/t/" + escape(t["id"]), t["title"], mb,
                         prio_buttons(t, back, human))
    top, later = d["tasks"][:10], d["tasks"][10:]
    work = ("<ul class='flist'>%s%s</ul>%s" % (
        dec, "".join(tr(t) for t in top),
        "<details class='mt-2'><summary class='cursor-pointer text-sm'>senere (%d)</summary>"
        "<ul class='flist'>%s</ul></details>" % (len(later), "".join(tr(t) for t in later))
        if later else "")) if (dec or top) else "<p class='%s text-sm'>Ingenting venter på deg her.</p>" % DIM

    h.append("<main class='focus' data-focus-project='%s'>"
             "<section id='blockers' class='fsec fblock'><h2>Blokkerer agenter (%d)</h2>%s</section>"
             "<section id='agents' class='fsec'><h2>Agenter som jobber (%d)</h2>%s</section>"
             "<section id='work' class='fsec'><h2>Dine beslutninger og oppgaver (%d)</h2>%s</section>"
             "<nav id='milestones' class='fsec' aria-label='Milepæler'><h2>Milepæler</h2>%s</nav>"
             "</main>" % (escape(project), nblock, blk, len(d["agents"]), ags,
                          len(d["decisions"]) + len(d["tasks"]), work, "".join(ms)))
    return page(project, "".join(h))


def html_task(tid, token="", human=False, project=""):
    d = task_show(tid)
    st = d.get("status") or ""
    owner = d.get("owner") or "—"
    ost = d.get("owner_status")
    owner_h = "<span class='%s'>%s</span>%s" % (
        MONO, escape(owner),
        " <span class='%s'>(%s)</span>" % (DIM, escape(ost)) if ost else "")
    rev = "—"
    if d.get("review_open") is not None or d.get("review_fixed") is not None:
        rev = "%s open / %s fixed" % (d.get("review_open") or 0, d.get("review_fixed") or 0)
    est = d.get("estimate")
    est_h = "%s%s" % (
        ("<span class='%s'>%s</span>" % (MONO, est)) if est else "—",
        (" <span class='%s'>estimated by %s</span>" % (DIM, escape(d.get("estimate_model") or
                                                                   d.get("estimate_by") or "")))
        if est and (d.get("estimate_model") or d.get("estimate_by")) else "")
    back = "/t/" + urllib.parse.quote(d["id"])
    after = jl(d.get("after"))
    facts = (("phase", escape(d.get("phase") or "—")),
             ("kind", escape(d.get("kind") or "feature")),
             ("for", escape(HUMAN) if d.get("human") else "any agent"),
             ("milestone", escape(d.get("milestone") or "—")),
             ("after", " ".join(
                 "<a class='%s %s' href='/t/%s'>%s</a>%s" % (
                     LINK, MONO, escape(x), escape(x),
                     "" if x not in d.get("waiting_on", []) else
                     " <span class='%s text-xs'>(not landed)</span>" % DIM)
                 for x in after) or "—"),
             ("created", "%s %s" % (escape((d.get("created") or "—")[:16].replace("T", " ")),
                                     when(d.get("created")))),
             ("last activity", (lambda ts: "%s %s" % (escape((ts or "—")[:16].replace("T", " ")),
                                                       when(ts)))(
                 max([d.get("updated") or ""] + [e["ts"] or "" for e in d.get("events") or []]))),
             ("risk", escape(d.get("risk") or "—")),
             ("priority", prio_cell(d, human, back)),
             ("size", size_cell(d, human, back) if human else est_h),
             ("owner", owner_h),
             ("repo", escape(d.get("repo") or "—")),
             ("branch", "<span class='%s'>%s</span>" % (MONO, escape(d.get("branch") or "—"))),
             ("PR", pr_html(d.get("pr"))),
             ("review", escape(rev)),
             ("merge", "<span class='%s'>%s</span>" % (
                 MONO, escape(d["merge_sha"]) if d.get("merge_sha") else "—")),
             ("worktree", "<span class='%s [overflow-wrap:anywhere]'>%s</span>" % (
                 MONO, escape(d.get("worktree") or "—"))))
    evs, day = [], None
    for e in d.get("events") or []:
        ts = e["ts"] or ""
        if ts[:10] != day:
            day = ts[:10]
            evs.append("<li class='day'><span class='%s %s text-xs'>%s</span></li>" % (
                MONO, DIM, escape(day)))
        evs.append(
            "<li><span class='%s %s text-xs'>%s</span>"
            "<span class='max-w-[68ch]'><code class='rounded bg-base-200 px-1 font-mono "
            "text-xs'>%s</code> <span class='%s'>%s</span>%s</span></li>" % (
                MONO, DIM, escape(ts[11:19]), escape(e["type"]), MONO,
                escape(e["actor"] or ""),
                prose(e["note"], "md-note", number=False) if e.get("note") else ""))
    tl = ("<ul class='trail mt-1 list-none border-b border-base-300 p-0 text-sm'>%s</ul>"
          % "".join(evs) if evs else
          "<p class='%s text-sm'>Nothing has happened here yet.</p>" % DIM)
    oa = d.get("owner_agent")
    if oa:
        ab = ("<div class='border-t border-base-300 py-2.5'>"
              "<div class='flex flex-wrap items-baseline gap-x-2'>"
              "<b class='%s font-semibold'>%s</b><span class='%s text-xs'>%s</span>"
              "<span class='badge badge-sm %s'>%s</span></div>"
              "<div class='mt-1.5 grid gap-1'>%s%s</div>"
              "<p class='%s mt-1.5 text-xs %s'>last heartbeat %s</p></div>" % (
                  MONO, escape(d.get("owner") or ""), DIM, escape(oa.get("model") or ""),
                  "badge-error" if oa.get("status") == "dead" else "badge-ghost",
                  escape(oa.get("status") or ""),
                  meter("ctx", oa.get("ctx_pct"), 80),
                  # the red line is the project's EFFECTIVE ceiling for exactly that
                  # window (T-428 review 55) — a fixed 85 here was the hardcoded
                  # threshold T-164 removes everywhere else
                  "".join(meter(w, pct, (oa.get("effective_ceilings") or {}).get(win_name(w)))
                          for w, pct in sorted((oa.get("budget") or {}).items())),
                  MONO, DIM, escape(oa.get("last_seen") or "—")))
    else:
        ab = "<p class='%s text-sm'>Nobody holds this task.</p>" % DIM
    return page(d["id"], number_blocks("""%s
        <h2 class='mt-5 max-w-[68ch] text-lg font-semibold leading-snug sm:text-2xl'>%s</h2>
        %s
        <dl class='mt-4 grid grid-cols-[auto_minmax(0,1fr)] gap-x-4 gap-y-1 border-t
          border-base-300 pt-3 text-sm sm:grid-cols-[auto_minmax(0,1fr)_auto_minmax(0,1fr)]'>%s</dl>
        %s
        <p class='%s'>what it has cost</p>%s
        <p class='%s'>timeline</p>%s
        <p class='%s'>the owner's state</p>%s
        <form class='mt-6 max-w-[42rem]' method=post action='/t/%s/comment'>
          <label class='%s' for=comment>Add a comment</label>
          <input id=comment class='input w-full' type=text name=text
            placeholder='what you saw, or what the agent should do next'>
          <button class='btn btn-primary mt-3 min-h-12'>Add comment</button>
        </form>%s""" % (
        head(d["id"], "<span class='badge badge-sm %s'>%s</span>" % (
            BADGE.get(st, "badge-ghost"), escape(st)) + owner_pos(d, human), human=human),
        md(d.get("title"), inline=True),
        prose(d.get("spec"), "md-spec", number=False),
        "".join("<dt class='%s'>%s<dd class='m-0 [overflow-wrap:anywhere]'>%s" % (DIM, k, v)
                for k, v in facts),
        waiting_block(d) + task_controls(d, human, project) + plan_form(d, human),
        LBL, cost_block(d), LBL, tl, LBL, ab, escape(d["id"]), LBL, FOCUS)))


def html_question(qid, token="", human=False):
    q = db.execute("SELECT * FROM questions WHERE id=?", (qid,)).fetchone()
    if not q:
        raise Err(404, "unknown question")
    tid = task_ok(q["task"])                 # the validated id, never the raw field
    back = task_ref(q["task"]) if q["task"] else ""
    back_btn = ("<a class='btn btn-outline mt-4 min-h-12' href='/t/%s'>Task %s</a>"
                % (tid, tid)) if tid else ""
    if q["status"] not in ("open", "defaulted"):
        return page(qid, head(qid, back, human=human) + (
            "<div class='mt-5 max-w-[42rem] rounded-box border border-base-300 bg-base-200 p-4'>"
            "<p class='text-lg'>Answered: <b class='font-semibold'>%s</b></p>"
            "<p class='%s mt-1 text-sm'>%s</p></div>" % (
                escape(q["answer"] or ""), DIM, escape(q["status"]))))
    opts = "".join("<button class='btn btn-primary min-h-12 flex-1' name=answer value='%s'>%s"
                   "</button>" % (escape(o), escape(o)) for o in jl(q["options"]))
    # defaulted = the board answered itself when the deadline ran out — but a human can
    # still answer and override it, so the form must be shown here too (T-197).
    defaulted = q["status"] == "defaulted"
    # The deadline note is written in the future tense ("if you do not answer in time")
    # and is plainly wrong on a defaulted question: the deadline HAS passed, and the note
    # above already says what the board answered. The page must say one thing, not two.
    foot = "<p class='%s mt-3 text-sm'>%s</p>" % (
        "text-warning" if defaulted else DIM, escape(q_foot(q)))
    return page(qid, number_blocks("""%s
        <div class='mt-5 max-w-[42rem] rounded-box border border-base-300 border-l-4
          border-l-warning bg-base-200 p-4'>
          <div class='md md-lead'>%s</div>
          <div class='mt-4'>%s</div>
          <form class='mt-4' method=post action='/q/%s/answer'>
            <div class='flex flex-wrap gap-3'>%s</div>
            <label class='%s' for=freetext>Or answer in your own words</label>
            <input id=freetext class='input w-full' type=text name=answer
              placeholder='your answer'>
            <button class='btn btn-outline mt-3 min-h-12'>Send answer</button>
          </form>%s%s</div>%s%s""" % (
        # head() escapes on its own. This was the only call site that pre-escaped, and a
        # project name with & or < was then double-escaped and shown as "A&amp;amp;B" in
        # the browser. Project names are not validated, so it really can happen.
        head(q["project"], "<span class='%s text-xs'>%s</span>" % (DIM, back), human=human),
        md(q["text"], number=False), default_button(q, "/q/" + qid), qid, opts, LBL, foot,
        cmd_list([{"cmd": c, "why": qid, "by": q["asked_by"]}
                  for c in stored_cmds(jl(q["cmds"], []))], number=False),
        back_btn,
        FOCUS)))


def me_info(h):
    """Auth, identity, workspace, and visible project list for browser clients (/v2)."""
    projects = [r["name"] for r in db.execute("SELECT name FROM projects ORDER BY name")]
    return {
        "human": bool(getattr(h, "is_human", False)),
        "admin": bool(getattr(h, "is_admin", False)),
        "actor": HUMAN if getattr(h, "is_human", False) else (getattr(h, "agent_pattern", None) or "agent"),
        "workspace": getattr(h, "ws", "default"),
        "workspaces": ws_names() if getattr(h, "is_admin", False) else [getattr(h, "ws", "default")],
        "projects": projects,
    }


def focus_api(project, milestone=None):
    """JSON serialization of focus_data(project, milestone) plus canonical grant vocabulary."""
    d = focus_data(project, milestone)
    p = d["project"]
    known = sorted(set(GRANT_VOCAB) | {g for a in p["agents"] for g in (a.get("grants") or [])})
    return dict(d, known_grants=known)


def question_show(qid):
    """Single question detail (including answered/defaulted) for JSON API clients."""
    q = db.execute("SELECT * FROM questions WHERE id=?", (qid,)).fetchone()
    if not q:
        raise Err(404, "unknown question %s" % qid)
    d = dict(q)
    d["options_list"] = jl(q["options"], [])
    d["cmds_list"] = stored_cmds(jl(q["cmds"], []))
    tid = task_ok(q["task"])
    if tid:
        t = db.execute("SELECT id, project, title, status FROM tasks WHERE id=?", (tid,)).fetchone()
        d["task_info"] = dict(t) if t else None
    else:
        d["task_info"] = None
    return d


# ---------- routes --------------------------------------------------------

API = "/api/v1"
ROUTES = [
    ("GET",    r"/me$",                         lambda h, m, b, q: me_info(h)),
    ("GET",    r"/projects/([^/]+)/focus$",     lambda h, m, b, q: focus_api(
        urllib.parse.unquote(m[0]), q.get("m", [None])[0])),
    ("GET",    r"/questions/([^/]+)$",          lambda h, m, b, q: question_show(m[0])),
    ("POST",   r"/questions/([^/]+)/default$",  lambda h, m, b, q: question_default(m[0], b)),
    ("POST",   r"/tasks/([^/]+)/bump$",         lambda h, m, b, q: task_bump(m[0], b)),
    ("POST",   r"/agents$",                     lambda h, m, b, q: register(b)),
    ("POST",   r"/agents/([^/]+)/heartbeat$",   lambda h, m, b, q: heartbeat(m[0], b)),
    ("PUT",    r"/agents/([^/]+)/capabilities$",lambda h, m, b, q: set_caps(m[0], b)),
    ("PUT",    r"/agents/([^/]+)/preference$",  lambda h, m, b, q: set_pref(m[0], b)),
    ("GET",    r"/agents/([^/]+)/grants$",      lambda h, m, b, q: agent_grants_get(m[0], q)),
    ("POST",   r"/agents/([^/]+)/grants$",      lambda h, m, b, q: agent_grant_add(m[0], b)),
    ("POST",   r"/agents/([^/]+)/grants/revoke$", lambda h, m, b, q: agent_grant_del(m[0], (b or {}).get("grant"), b, q)),
    ("DELETE", r"/agents/([^/]+)/grants/([^/]+)$", lambda h, m, b, q: agent_grant_del(m[0], m[1], b, q)),
    ("POST",   r"/agents/cleanup$",             lambda h, m, b, q: agents_cleanup(
        (b or {}).get("project") or q.get("project", [None])[0],
        (b or {}).get("older_than") or q.get("older_than", ["24h"])[0], b)),
    ("POST",   r"/agents/([^/]+)/finished$",    lambda h, m, b, q: finished(m[0], b)),
    ("GET",    r"/agents/([^/]+)/inbox$",       lambda h, m, b, q: inbox(m[0], q)),
    ("POST",   r"/projects$",                   lambda h, m, b, q: dict(ensure_project(
        b["project"], b.get("phase"), b.get("goal"), b.get("manifest"), b.get("host"), b.get("path"),
        # A per-agent token is not the owner: log its agent, or its pattern before it has one (T-862).
        (b.get("agent") or h.agent_pattern) if getattr(h, "agent_pattern", None) else HUMAN,
        as_human(b)))),
    ("POST",   r"/tasks$",                      lambda h, m, b, q: task_create(b, actor_h(q, b))),
    ("GET",    r"/tasks/next$",                 lambda h, m, b, q: task_next(q["agent"][0], q)),
        ("GET",    r"/routines$",                   lambda h, m, b, q: routine_list(q)),
    ("GET",    r"/tasks$",                      lambda h, m, b, q: task_list(q)),
    ("GET",    r"/tasks/([^/]+)$",              lambda h, m, b, q: task_show(m[0])),
    ("PATCH",  r"/tasks/([^/]+)$",              lambda h, m, b, q: task_patch(m[0], actor_h(q, b), b)),
    ("POST",   r"/tasks/([^/]+)/claim$",        lambda h, m, b, q: task_claim(m[0], actor(q, b))),
    ("POST",   r"/tasks/([^/]+)/progress$",     lambda h, m, b, q: task_progress(m[0], actor(q, b), b)),
    ("POST",   r"/tasks/([^/]+)/blocked$",      lambda h, m, b, q: task_blocked(m[0], actor(q, b), b)),
    ("POST",   r"/tasks/([^/]+)/review$",       lambda h, m, b, q: task_review(m[0], actor(q, b), b)),
    ("GET",    r"/tasks/([^/]+)/gate/merge$",   lambda h, m, b, q: gate_merge(m[0], q.get("agent", [None])[0])),
    ("POST",   r"/tasks/([^/]+)/merge_requested$", lambda h, m, b, q: task_merge_requested(m[0], actor(q, b), b)),
    ("POST",   r"/tasks/([^/]+)/merge_verified$",  lambda h, m, b, q: task_merge_verified(m[0], actor(q, b), b)),
    ("POST",   r"/tasks/([^/]+)/comment$",     lambda h, m, b, q: task_comment(m[0], b)),
    ("POST",   r"/tasks/([^/]+)/deployed$",   lambda h, m, b, q: task_deployed(m[0], actor(q, b), b)),
    ("POST",   r"/tasks/([^/]+)/done$",         lambda h, m, b, q: task_done(m[0], actor_h(q, b), b)),
    ("POST",   r"/tasks/([^/]+)/archive$",      lambda h, m, b, q: task_archive(m[0], actor_h(q, b), b)),
    ("POST",   r"/tasks/cleanup$",              lambda h, m, b, q: tasks_cleanup(
        (b or {}).get("project") or q.get("project", [None])[0],
        (b or {}).get("older_than") or q.get("older_than", ["0"])[0], b)),
    ("POST",   r"/tasks/([^/]+)/release$",      lambda h, m, b, q: release(m[0], actor_h(q, b), b)),
    ("POST",   r"/questions$",                  lambda h, m, b, q: question_create(b, actor(q, b))),
    ("GET",    r"/questions$",                  lambda h, m, b, q: {"questions": [
        # 'defaulted' is still overridable by a human — it must not disappear from this
        # list. .status tells the two apart.
        dict(r) for r in db.execute("SELECT * FROM questions WHERE status IN ('open','defaulted')")]}),
    ("POST",   r"/questions/([^/]+)/answer$",   lambda h, m, b, q: question_answer(
        m[0], b.get("answer", ""), b.get("by", HUMAN), b.get("note", ""), b)),
    ("POST",   r"/messages$",                   lambda h, m, b, q: message_send(b, actor(q, b))),
    ("GET",    r"/roles/recommendation$",       lambda h, m, b, q: role_recommendation(
        q["project"][0], q.get("role", ["coordinator"])[0])),
    ("PUT",    r"/roles/([^/]+)$",              lambda h, m, b, q: role_pin(
        b["project"], m[0], b["agent"], HUMAN, b)),
    ("DELETE", r"/roles/([^/]+)$",              lambda h, m, b, q: role_unpin(
        q["project"][0], m[0], b)),
    ("POST",   r"/roles/([^/]+)/claim$",        lambda h, m, b, q: role_claim(
        b["project"], m[0], actor(q, b))),
    # Same job as the minute tick, just on demand — otherwise the reaper is untestable.
    ("POST",   r"/reap$",                       lambda h, m, b, q: reap()),
    ("POST",   r"/projects/([^/]+)/pause$",    lambda h, m, b, q: set_paused(m[0], b, True)),
    ("POST",   r"/projects/([^/]+)/resume$",   lambda h, m, b, q: set_paused(m[0], b, False)),
    ("POST",   r"/projects/([^/]+)/ceilings$", lambda h, m, b, q: set_ceilings(m[0], b)),
    ("POST",   r"/projects/([^/]+)/phase$",    lambda h, m, b, q: set_phase(m[0], b)),
    ("GET",    r"/accounts$",                   lambda h, m, b, q: accounts(q.get("project", [None])[0])),
    ("GET",    r"/status$",                     lambda h, m, b, q: status(q.get("project", [None])[0])),
    ("GET",    r"/events$",                     lambda h, m, b, q: events(q)),
    ("POST",   r"/tokens$",                     lambda h, m, b, q: token_issue(b)),
    ("POST",   r"/workspaces$",                 lambda h, m, b, q: workspace_create(b)),
    ("GET",    r"/workspaces$",                 lambda h, m, b, q: workspace_list(b)),
    ("GET",    r"/tokens$",                     lambda h, m, b, q: token_list(b)),
    ("POST",   r"/tokens/([^/]+)/revoke$",      lambda h, m, b, q: token_revoke(m[0], b)),
]
ROUTES = [(mth, re.compile("^" + API + pat), fn) for mth, pat, fn in ROUTES]


# A path on this board and nothing else: leading "/", not "//" (that is a URL with a
# host), no backslash (browsers read it as "/"), and no control character at all.
# http.server's send_header does NOT sanitize — VERIFIED: it wrote
# "Location: /status\r\nX-Injected: yes" out verbatim — so a CR or LF here is a header
# the caller got to write. SameSite=Lax and form-action 'self' make that hard to reach
# from outside, which is a reason it stayed unnoticed, not a reason to allow it.
BACK_OK = re.compile(r"^/(?!/)[^\\\x00-\x1f\x7f]*$")


def need(b, key):
    """A form field the handler cannot do without. `b[key]` raises KeyError, which the
    request handler turns into a 400 with no idea what was missing; this says which."""
    v = (b or {}).get(key)
    if not v:
        raise Err(400, "%s is required" % key)
    return v


def back_to(b, dflt):
    """Where a form on the board returns to.

    Every control exists on more than one page now — a priority can be changed from the
    queue and from the task itself — and coming back to the wrong one costs a scroll and
    a lost place in a list of forty tasks. The page says where it was; anything that is
    not a path on this board is dropped for the default rather than followed."""
    v = (b or {}).get("back") or ""
    return v if BACK_OK.match(v) else dflt


def proj_back(b, res):
    p = (b or {}).get("project") or (res or {}).get("project")
    return back_to(b, "/" if not p else "/status?project=" + urllib.parse.quote(p))


# The pages POST here. Same handlers as the API, but the reply is a redirect to the page
# the press came from, because the caller is a form in a browser and not a client that
# reads JSON. A table, because this was eight copies of the same six lines and every new
# control meant a ninth — which is how the grant form ended up being the only control on
# the board for a year.
UI_POST = [
    (r"/agents/cleanup$",
     lambda m, b, q: agents_cleanup(b.get("project"), b.get("older_than", "24h"), b), proj_back),
    (r"/tasks/cleanup$",
     lambda m, b, q: tasks_cleanup(b.get("project"), b.get("older_than", "0"), b), proj_back),
    (r"/agents/([^/]+)/grants$",
     lambda m, b, q: agent_grant_add(m.group(1), b), proj_back),
    (r"/agents/([^/]+)/grants/revoke$",
     lambda m, b, q: agent_grant_del(m.group(1), (b or {}).get("grant"), b, q), proj_back),
    (r"/projects/([^/]+)/pause$",
     lambda m, b, q: set_paused(m.group(1), b, True), proj_back),
    (r"/projects/([^/]+)/resume$",
     lambda m, b, q: set_paused(m.group(1), b, False), proj_back),
    (r"/projects/([^/]+)/ceilings$",
     lambda m, b, q: set_ceilings(m.group(1), b), proj_back),
    (r"/projects/([^/]+)/phase$",
     lambda m, b, q: set_phase(m.group(1), b), proj_back),
    # .get(), like every other entry here: a form that posts without them must answer
    # 400, not raise a KeyError into the 500 handler.
    (r"/roles/([^/]+)/pin$",
     lambda m, b, q: role_pin(need(b, "project"), m.group(1), need(b, "agent"), HUMAN, b),
     proj_back),
    (r"/roles/([^/]+)/unpin$",
     lambda m, b, q: role_unpin(need(b, "project"), m.group(1), b), proj_back),
    # Only the fields the form has: the page is a person, and a person does not write
    # `requires` or `needs_grants`. Everything else keeps its API default.
    (r"/tasks/new$",
     lambda m, b, q: (human_only(b, "creating a task from the board"),
                      task_create({k: v for k, v in b.items() if k in (
                          "project", "title", "spec", "kind", "priority", "milestone",
                          "after", "human", "_human")}, HUMAN))[1],
     lambda b, res: "/t/" + urllib.parse.quote(res.get("id", ""))),
    # A form drops its empty fields on the way in (parse_qs), so an unticked box and a
    # cleared milestone would arrive as "not mentioned" and change nothing. On this form
    # every plan field is always meant: missing is empty.
    (r"/t/([^/]+)/plan$",
     lambda m, b, q: (human_only(b, "planning a task"), task_patch(
         m.group(1), HUMAN, dict(b, **{k: b.get(k, "") for k in PLAN_FIELDS})))[1],
     lambda b, res: back_to(b, "/t/" + urllib.parse.quote(res.get("id", "")))),
    (r"/t/([^/]+)/done$", owner_done, proj_back),
    (r"/t/([^/]+)/bump$",
     lambda m, b, q: task_bump(m.group(1), b),
     lambda b, res: back_to(b, "/t/" + urllib.parse.quote(res.get("id", "")))),
    (r"/q/([^/]+)/default$",
     lambda m, b, q: question_default(m.group(1), b),
     lambda b, res: back_to(b, "/q/" + urllib.parse.quote(res.get("id", "")))),
    (r"/t/([^/]+)/checkoff$", owner_checkoff, after_checkoff),
    (r"/t/([^/]+)/patch$",
     lambda m, b, q: task_patch(m.group(1), actor_h(q, b), b),
     lambda b, res: back_to(b, "/t/" + urllib.parse.quote(res.get("id", "")))),
    (r"/t/([^/]+)/release$",
     lambda m, b, q: dict(release(m.group(1), actor_h(q, b), b), id=m.group(1)),
     lambda b, res: back_to(b, "/t/" + urllib.parse.quote(res.get("id", "")))),
    (r"/t/([^/]+)/archive$",
     lambda m, b, q: dict(task_archive(m.group(1), actor_h(q, b), b), id=m.group(1)),
     lambda b, res: back_to(b, "/t/" + urllib.parse.quote(res.get("id", "")))),
]
UI_POST = [(re.compile("^" + pat), fn, loc) for pat, fn, loc in UI_POST]


def actor(q, b):
    a = (b or {}).get("agent") or q.get("agent", [None])[0]
    if not a:
        raise Err(400, "agent is missing (set BOARD_AGENT_ID)")
    return a


def actor_h(q, b):
    """Like actor(), for the calls a person can make as themselves.

    The human token is an identity, not a permission bit: the owner pressing a button on
    the board has no BOARD_AGENT_ID and never will. Falling back to HUMAN here is what
    lets one handler serve both the agent's API call and the form on the phone, with the
    identity written into the event log either way."""
    a = (b or {}).get("agent") or q.get("agent", [None])[0]
    if a:
        return a
    if as_human(b or {}):
        return HUMAN
    raise Err(400, "agent is missing (set BOARD_AGENT_ID)")


def as_human(b):
    """Is this call proven to come from the human? Only if it carried the human token."""
    return bool(b.get("_human"))


def human_only(b, what):
    if not as_human(b):
        raise Err(403, "%s requires the human token (BOARD_HUMAN_TOKEN). An agent cannot "
                       "act as %s — that is the entire point of §3.7." % (what, HUMAN),
                  # `what` on its own, so the refusal PAGE can name the action in a
                  # sentence of its own instead of quoting a paragraph about tokens.
                  needs_human_token=True, action=what)


def set_paused(project, b, on):
    ensure_project(project)
    # HUMAN only with the human token; anyone else names an agent (T-862).
    who = b.get("by") or b.get("agent")
    if not who:
        human_only(b, "pausing or resuming without naming an agent")
        who = HUMAN
    val = ("%s: %s" % (who, b.get("note") or "paused")) if on else None
    db.execute("UPDATE projects SET paused=?, updated=? WHERE name=?", (val, now(), project))
    ev(project, "project", "project.paused" if on else "project.resumed", who, note=b.get("note"))
    if on:
        ntfy("⏸ %s paused" % project, b.get("note") or "the agents are draining",
             "%s/status" % BASE_URL)
    return {"project": project, "paused": val}


def set_ceilings(project, b):
    """Move a quota ceiling, or the review limit, from the board itself.

    Human-only, and that is the whole design: DESIGN.md §3.7 and CONTRIBUTING.md both say
    an agent must never be able to decide its own quota. The gauge is draggable for the
    owner and read-only for everyone else, enforced HERE — not in the markup, which an
    agent with a token could simply POST past.

    A window is cleared by sending it empty, which puts board-policy.json back in charge
    of that window. Clearing them all removes the override entirely."""
    human_only(b or {}, "setting a ceiling")
    ensure_project(project)
    b = b or {}
    cur = ceilings_override(project)
    changed = {}
    for k, v in b.items():
        if not k.startswith("ceiling."):
            continue
        w = win_name(k[len("ceiling."):])
        if not w:
            continue
        if v in (None, ""):
            cur.pop(w, None)
            changed[w] = None
            continue
        pct = num(v)
        if pct is None or pct < 0 or pct > 100:
            raise Err(400, "a ceiling is a percentage between 0 and 100, not %r" % v)
        cur[w] = round(float(pct), 1)
        changed[w] = cur[w]
    if "wip" in b:
        if b["wip"] in (None, ""):
            db.execute("UPDATE projects SET wip=NULL, updated=? WHERE name=?", (now(), project))
            changed["wip"] = None
        else:
            try:
                w = int(b["wip"])
            except (TypeError, ValueError):
                raise Err(400, "the review limit is a whole number of tasks")
            if w < 1:
                raise Err(400, "a review limit under 1 stops every task before review")
            db.execute("UPDATE projects SET wip=?, updated=? WHERE name=?", (w, now(), project))
            changed["wip"] = w
    if not changed:
        raise Err(400, "nothing to set (ceiling.<window>, wip)")
    if any(k != "wip" for k in changed):
        db.execute("UPDATE projects SET ceilings=?, updated=? WHERE name=?",
                   (json.dumps(cur) if cur else None, now(), project))
    ev(project, "project", "project.ceilings_set", HUMAN, **changed)
    return {"project": project, "ceilings": ceilings_override(project),
            "wip": wip_limit(project), "budget": budget(project)}


def set_phase(project, b):
    """The phase drives the merge gate and whether a prod deploy is allowed, so it is the
    owner's to move (DESIGN.md §10) — `board project init` may declare one for a NEW
    project, but changing it afterwards is a human action."""
    human_only(b or {}, "changing the phase")
    phase = (b or {}).get("phase")
    if phase not in PHASES:
        raise Err(400, "unknown phase %r (%s)" % (phase, "|".join(PHASES)))
    ensure_project(project)
    db.execute("UPDATE projects SET phase=?, updated=? WHERE name=?", (phase, now(), project))
    ev(project, "project", "project.phase_set", HUMAN, phase=phase)
    return {"project": project, "phase": phase}


def set_caps(aid, b):
    a = agent(aid)
    have = set(jl(a["capabilities"])) | set(b.get("add", []))
    have -= set(b.get("remove", []))
    if b.get("set") is not None:
        have = set(b["set"])
    db.execute("UPDATE agents SET capabilities=? WHERE id=?", (json.dumps(sorted(have)), aid))
    ev(a["current_project"], "agent/" + aid, "agent.capabilities_set", aid, capabilities=sorted(have))
    return {"capabilities": sorted(have)}


def set_pref(aid, b):
    agent(aid)
    db.execute("UPDATE agents SET preference=? WHERE id=?", (b.get("preference"), aid))
    return {"preference": b.get("preference")}


def events(q):
    since = q.get("since", ["0"])[0]
    if since.isdigit():
        where, args = "id > ?", [int(since)]
    elif since[-1:] in DUR and since[:-1].isdigit():   # 2h / 30m / 1d — what USAGE.md promises
        where, args = "ts >= ?", [plus(-int(since[:-1]) * DUR[since[-1]])]
    else:
        where, args = "ts >= ?", [since]
    if q.get("project"):
        where, args = where + " AND project=?", args + [q["project"][0]]
    if q.get("stream"):
        where, args = where + " AND stream=?", args + [q["stream"][0]]
    # The cap must be taken from the END. `ORDER BY id LIMIT 500` gave the 500 OLDEST
    # hits, so `board tail --since 2h` on a busy board showed a two-hour-old log and never
    # what just happened — worthless for the one thing the command exists for.
    rows = list(db.execute("SELECT * FROM (SELECT * FROM events WHERE %s ORDER BY id DESC "
                           "LIMIT 501) ORDER BY id" % where, args))
    out = {"truncated": len(rows) > 500, "events":
           [dict(r, body=jl(r["body"], {})) for r in rows[-500:]]}
    # If the answer is truncated, something is missing in the MIDDLE for whoever follows
    # the log from an id. Say so, and say where the rest has to be fetched from.
    if out["truncated"]:
        out["from_id"] = out["events"][0]["id"]
    return out


def prom_esc(s):
    if s is None:
        return ""
    return str(s).replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def prometheus_metrics():
    out = []

    def add_metric(name, mtype, samples):
        if samples:
            out.append("# TYPE %s %s" % (name, mtype))
            out.extend(samples)

    # 1. board_up 1
    add_metric("board_up", "gauge", ["board_up 1"])

    # 2. board_tasks_total{project="...",repo="...",status="..."} (gauge for nåværende tasks)
    tasks_rows = db.execute(
        "SELECT COALESCE(project, '') AS project, COALESCE(repo, '') AS repo, "
        "COALESCE(status, '') AS status, COUNT(*) AS cnt "
        "FROM tasks GROUP BY project, repo, status"
    ).fetchall()
    tasks_samples = [
        'board_tasks_total{project="%s",repo="%s",status="%s"} %d' % (
            prom_esc(r["project"]), prom_esc(r["repo"]), prom_esc(r["status"]), r["cnt"])
        for r in tasks_rows
    ]
    add_metric("board_tasks_total", "gauge", tasks_samples)
    rt_total = {}
    rt_overdue = []
    rt_last_run = []
    rt_deadline = []
    
    for r in db.execute("SELECT * FROM routines").fetchall():
        p = r["project"].replace('"', '\\"')
        st = r["status"].replace('"', '\\"')
        rt = r["name"].replace('"', '\\"')
        
        rt_total[(p, st)] = rt_total.get((p, st), 0) + 1
        
        open_task = db.execute("SELECT id FROM tasks WHERE project=? AND routine=? AND status NOT IN ('done','archived','orphaned')", (r["project"], r["name"])).fetchone()
        is_overdue = 0
        if r["next_due"] and mins_since(r["next_due"]) > 0 and not open_task:
            is_overdue = 1
        
        # deadline check
        if r["deadline"]:
            d_interval = parse_interval(r["deadline"])
            if d_interval and r["next_due"]:
                deadline_ts = (datetime.fromisoformat(r["next_due"].replace("Z", "+00:00")) + d_interval)
                deadline_ts_iso = deadline_ts.isoformat().replace("+00:00", "Z")
                if mins_since(deadline_ts_iso) > 0 and not open_task:
                    is_overdue = 1
                rt_deadline.append('board_routine_deadline_timestamp_seconds{project="%s",routine="%s"} %f' % (p, rt, deadline_ts.timestamp()))
            elif d_interval and r["last_run"]:
                # fallback if next_due is none? just use next_due logic
                pass
        
        rt_overdue.append('board_routine_overdue{project="%s",routine="%s"} %d' % (p, rt, is_overdue))
        
        if r["last_run"]:
            ts_sec = ts(r["last_run"]).timestamp()
            rt_last_run.append('board_routine_last_run_timestamp_seconds{project="%s",routine="%s"} %f' % (p, rt, ts_sec))
            
        if r["next_due"]:
            ts_sec = ts(r["next_due"]).timestamp()
            rt_deadline.append('board_routine_deadline_timestamp_seconds{project="%s",routine="%s"} %f' % (p, rt, ts_sec))
            
    add_metric("board_routines_total", "gauge", [
        'board_routines_total{project="%s",status="%s"} %d' % (p, st, cnt)
        for (p, st), cnt in rt_total.items()
    ])
    add_metric("board_routine_overdue", "gauge", rt_overdue)
    add_metric("board_routine_last_run_timestamp_seconds", "gauge", rt_last_run)
    add_metric("board_routine_deadline_timestamp_seconds", "gauge", rt_deadline)



    # Event counters for task lifecycle:
    # 3. board_tasks_created_total
    # 4. board_tasks_completed_total
    # 5. board_tasks_blocked_total
    # 6. board_task_review_rounds_total
    # 7. board_task_merges_total
    task_counters = [
        ("task.created", "board_tasks_created_total"),
        ("task.done", "board_tasks_completed_total"),
        ("task.blocked", "board_tasks_blocked_total"),
        ("task.review_result", "board_task_review_rounds_total"),
        ("task.merge_verified", "board_task_merges_total"),
    ]
    for ev_type, metric_name in task_counters:
        # `t.id = substr(e.stream, 6)` and not `e.stream = 'task/' || t.id`: the second
        # form builds the key on the TASKS side, so no index on tasks.id can be used and
        # every matching event re-scans the whole table. Measured on a 42k-event log, per
        # event type and with this endpoint holding the global lock: 243 ms → 10 ms. The
        # results are identical — a stream that is not a task ("agent/…", "project")
        # matches nothing either way and the LEFT JOIN yields NULL, which is what
        # COALESCE is already there for.
        rows = db.execute(
            "SELECT e.project, COALESCE(t.repo, json_extract(e.body, '$.repo'), '') AS repo_val, COUNT(*) AS cnt "
            "FROM events e LEFT JOIN tasks t ON t.id = substr(e.stream, 6) "
            "WHERE e.type = ? "
            "GROUP BY e.project, repo_val", (ev_type,)
        ).fetchall()
        samples = [
            '%s{project="%s",repo="%s"} %d' % (
                metric_name, prom_esc(r["project"]), prom_esc(r["repo_val"]), r["cnt"])
            for r in rows
        ]
        add_metric(metric_name, "counter", samples)

    # 8. board_task_dispatches_total{project="...",role="...",model="..."}
    # 9. board_task_dispatch_tokens_total{project="...",role="...",model="..."}
    #
    # ONE pass over the dispatch events, feeding both the per-role counters below and the
    # per-task fold that 9b needs. It used to be two full scans of the event log, and
    # this endpoint holds the GLOBAL LOCK while it runs — measured at 42k events (the
    # live board's own size) the second scan took the scrape from 545 ms to 1035 ms, and
    # every agent call waits behind it for as long as it lasts.
    #
    # The two readings are deliberately different and both are wanted: the counters below
    # count dispatch EVENTS (SKILL.md logs one before and one after, so a completed
    # dispatch is two), while cost_of folds those two back into one costed dispatch.
    # Changing the counters to the folded number would silently redefine a metric Grafana
    # already draws, so they stay as they are.
    dispatches = {}
    dispatch_tokens = {}
    per_task = {}
    for r in db.execute("SELECT project, stream, ts, actor, body FROM events "
                        "WHERE type='task.progress' "
                        "AND json_extract(body, '$.dispatch') IS NOT NULL ORDER BY id"):
        b = jl(r["body"], {})
        d = b.get("dispatch")
        if not d:
            continue
        per_task.setdefault(r["stream"].split("/", 1)[-1], []).append(r)
        if isinstance(d, dict):
            role = d.get("role") or ""
            model = d.get("model") or ""
            tokens = d.get("tokens")
        elif isinstance(d, str) and ":" in d:
            role, _, model = d.partition(":")
            tokens = None
        else:
            continue
        key = (r["project"] or "", str(role), str(model))
        dispatches[key] = dispatches.get(key, 0) + 1
        if tokens is not None:
            try:
                dispatch_tokens[key] = dispatch_tokens.get(key, 0) + int(tokens)
            except (ValueError, TypeError):
                pass
    costs = {tid: cost_of(dispatches_of(rows)) for tid, rows in per_task.items()}

    disp_samples = [
        'board_task_dispatches_total{project="%s",role="%s",model="%s"} %d' % (
            prom_esc(proj), prom_esc(role), prom_esc(model), cnt)
        for (proj, role, model), cnt in sorted(dispatches.items())
    ]
    add_metric("board_task_dispatches_total", "counter", disp_samples)

    token_samples = [
        'board_task_dispatch_tokens_total{project="%s",role="%s",model="%s"} %d' % (
            prom_esc(proj), prom_esc(role), prom_esc(model), tok_cnt)
        for (proj, role, model), tok_cnt in sorted(dispatch_tokens.items())
    ]
    add_metric("board_task_dispatch_tokens_total", "counter", token_samples)

    # 9b. Estimate against actual — the pair of series that answers "which model sizes
    # its own work well". Labelled by the model that GAVE the estimate, never by the one
    # that did the work: they are usually different agents, and conflating them makes
    # both numbers unreadable. Cardinality is bounded on purpose — six estimate values,
    # a handful of models — so this stays a label and never becomes a per-task series.
    #
    # Only tasks whose cost is COMPLETE contribute tokens (cost_of: every dispatch has
    # its number). A task still missing one would drag the average down for a model that
    # did nothing wrong but forget a --tokens flag.
    est_n, est_tok, est_costed, est_points = {}, {}, {}, {}
    for r in db.execute("SELECT id, project, status, estimate, estimate_model FROM tasks "
                        "WHERE estimate IS NOT NULL"):
        key = (r["project"] or "", r["estimate_model"] or "unknown", str(r["estimate"]))
        est_n[key] = est_n.get(key, 0) + 1
        est_points[(r["project"] or "", r["status"] or "")] = (
            est_points.get((r["project"] or "", r["status"] or ""), 0) + int(r["estimate"]))
        c = costs.get(r["id"])
        if c and c["complete"] and c["dispatches"]:
            est_tok[key] = est_tok.get(key, 0) + c["tokens"]
            est_costed[key] = est_costed.get(key, 0) + 1
    add_metric("board_tasks_estimated_total", "gauge", [
        'board_tasks_estimated_total{project="%s",estimate_model="%s",estimate="%s"} %d' % (
            prom_esc(p), prom_esc(m), prom_esc(e), n)
        for (p, m, e), n in sorted(est_n.items())])
    # gauge, not counter: these are recomputed absolutes carrying an `estimate` label.
    # Re-sizing a task moves its whole token sum from estimate="5" to estimate="8", and a
    # new dispatch logged without --tokens drops the task out of the series altogether
    # (conformance asserts exactly that). rate() over either would read those as counter
    # resets — the dashboard only divides raw values, so the TYPE line was a trap rather
    # than a visible fault.
    add_metric("board_task_estimate_tokens_total", "gauge", [
        'board_task_estimate_tokens_total{project="%s",estimate_model="%s",estimate="%s"} %d' % (
            prom_esc(p), prom_esc(m), prom_esc(e), n)
        for (p, m, e), n in sorted(est_tok.items())])
    add_metric("board_tasks_estimate_costed_total", "gauge", [
        'board_tasks_estimate_costed_total{project="%s",estimate_model="%s",estimate="%s"} %d' % (
            prom_esc(p), prom_esc(m), prom_esc(e), n)
        for (p, m, e), n in sorted(est_costed.items())])
    add_metric("board_task_estimate_points", "gauge", [
        'board_task_estimate_points{project="%s",status="%s"} %d' % (
            prom_esc(p), prom_esc(st), n)
        for (p, st), n in sorted(est_points.items())])

    # 9c. What a task actually cost, by the model that did the work and by the task's
    # own size. This is the other half of the question: not "did we guess right" but
    # "what does this model cost per unit of work".
    model_tok = {}
    if costs:
        marks = {r["id"]: r for r in db.execute(
            "SELECT id, project, estimate FROM tasks WHERE id IN (%s)"
            % ",".join("?" * len(costs)), list(costs))}
        for tid, c in costs.items():
            r = marks.get(tid)
            if not r:
                continue
            for model, tok in c["by_model"].items():
                k = (r["project"] or "", model, str(r["estimate"]) if r["estimate"] else "")
                model_tok[k] = model_tok.get(k, 0) + tok
    add_metric("board_task_tokens_total", "gauge", [
        'board_task_tokens_total{project="%s",model="%s",estimate="%s"} %d' % (
            prom_esc(p), prom_esc(m), prom_esc(e), n)
        for (p, m, e), n in sorted(model_tok.items())])

    # 10. board_agents_total{project="...",status="..."} (gauge for agenter)
    agent_rows = db.execute(
        "SELECT COALESCE(current_project, '') AS project, COALESCE(status, '') AS status, COUNT(*) AS cnt "
        "FROM agents GROUP BY current_project, status"
    ).fetchall()
    agent_samples = [
        'board_agents_total{project="%s",status="%s"} %d' % (
            prom_esc(r["project"]), prom_esc(r["status"]), r["cnt"])
        for r in agent_rows
    ]
    add_metric("board_agents_total", "gauge", agent_samples)

    # 11. board_agent_ctx_percent{agent="...",harness="...",model="..."} (gauge fra agents.ctx_pct der status='alive')
    ctx_rows = db.execute(
        "SELECT id, COALESCE(harness, '') AS harness, COALESCE(model, '') AS model, ctx_pct "
        "FROM agents WHERE status = 'alive' AND ctx_pct IS NOT NULL"
    ).fetchall()
    ctx_samples = [
        'board_agent_ctx_percent{agent="%s",harness="%s",model="%s"} %s' % (
            prom_esc(r["id"]), prom_esc(r["harness"]), prom_esc(r["model"]), r["ctx_pct"])
        for r in ctx_rows
    ]
    add_metric("board_agent_ctx_percent", "gauge", ctx_samples)

    # 12. board_agent_budget_used_percent{agent="...",harness="...",window="..."} (gauge fra agents.budget json der status='alive')
    budget_rows = db.execute(
        "SELECT id, COALESCE(harness, '') AS harness, budget "
        "FROM agents WHERE status = 'alive' AND budget IS NOT NULL"
    ).fetchall()
    budget_samples = []
    for r in budget_rows:
        for w in jl(r["budget"], []):
            if isinstance(w, dict) and w.get("window") and w.get("used_pct") is not None:
                budget_samples.append(
                    'board_agent_budget_used_percent{agent="%s",harness="%s",window="%s"} %s' % (
                        prom_esc(r["id"]), prom_esc(r["harness"]), prom_esc(w["window"]), w["used_pct"]))
    add_metric("board_agent_budget_used_percent", "gauge", budget_samples)

    # 13. board_questions_total{project="...",kind="...",status="..."} (gauge)
    q_rows = db.execute(
        "SELECT COALESCE(project, '') AS project, COALESCE(kind, '') AS kind, "
        "COALESCE(status, '') AS status, COUNT(*) AS cnt "
        "FROM questions GROUP BY project, kind, status"
    ).fetchall()
    q_samples = [
        'board_questions_total{project="%s",kind="%s",status="%s"} %d' % (
            prom_esc(r["project"]), prom_esc(r["kind"]), prom_esc(r["status"]), r["cnt"])
        for r in q_rows
    ]
    add_metric("board_questions_total", "gauge", q_samples)

    # 14. board_events_total{project="...",type="..."} (counter fra events grupperer per type)
    ev_rows = db.execute(
        "SELECT COALESCE(project, '') AS project, COALESCE(type, '') AS type, COUNT(*) AS cnt "
        "FROM events GROUP BY project, type"
    ).fetchall()
    ev_samples = [
        'board_events_total{project="%s",type="%s"} %d' % (
            prom_esc(r["project"]), prom_esc(r["type"]), r["cnt"])
        for r in ev_rows
    ]
    add_metric("board_events_total", "counter", ev_samples)

    # 15. board_task_review_findings_total{project="...",repo="...",status="open|fixed"}
    findings_rows = db.execute(
        "SELECT COALESCE(project, '') AS project, COALESCE(repo, '') AS repo, "
        "SUM(COALESCE(review_open, 0)) AS s_open, SUM(COALESCE(review_fixed, 0)) AS s_fixed "
        "FROM tasks GROUP BY project, repo"
    ).fetchall()
    findings_samples = []
    for r in findings_rows:
        findings_samples.append('board_task_review_findings_total{project="%s",repo="%s",status="open"} %d' % (
            prom_esc(r["project"]), prom_esc(r["repo"]), r["s_open"]))
        findings_samples.append('board_task_review_findings_total{project="%s",repo="%s",status="fixed"} %d' % (
            prom_esc(r["project"]), prom_esc(r["repo"]), r["s_fixed"]))
    add_metric("board_task_review_findings_total", "counter", findings_samples)

    # 16. board_roles_active{project="...",role="...",agent="..."} (gauge)
    role_rows = db.execute(
        "SELECT COALESCE(project, '') AS project, COALESCE(role, '') AS role, COALESCE(agent, '') AS agent "
        "FROM roles"
    ).fetchall()
    role_samples = [
        'board_roles_active{project="%s",role="%s",agent="%s"} 1' % (
            prom_esc(r["project"]), prom_esc(r["role"]), prom_esc(r["agent"]))
        for r in role_rows
    ]
    add_metric("board_roles_active", "gauge", role_samples)

    # 17. board_tasks_by_risk_total{project="...",risk="..."} (gauge)
    risk_rows = db.execute(
        "SELECT COALESCE(project, '') AS project, COALESCE(risk, 'normal') AS risk, COUNT(*) AS cnt "
        "FROM tasks GROUP BY project, risk"
    ).fetchall()
    risk_samples = [
        'board_tasks_by_risk_total{project="%s",risk="%s"} %d' % (
            prom_esc(r["project"]), prom_esc(r["risk"]), r["cnt"])
        for r in risk_rows
    ]
    add_metric("board_tasks_by_risk_total", "gauge", risk_samples)

    return "\n".join(out) + "\n"


# ── MCP (T-859): POST /mcp, JSON-RPC 2.0 over streamable HTTP ──────────────────────────
# The legacy (initialize) era of the spec, newest first. 2026-07-28 drops initialize for
# per-request _meta; a client that speaks only that gets a 400 it reads as "legacy server"
# and falls back to initialize. ponytail: add 2026-07-28 (server/discover, header/_meta
# validation) when a client needs it. 2025-03-26 is out: JSON-RPC batching was its feature,
# and this server answers single messages only (T-864). Claude Code 2.1.x initializes with
# 2025-11-25; a client asking for an older version is answered with ours and decides.
MCP_VERSIONS = ("2025-11-25", "2025-06-18")
MCP_ORIGIN = "{0.scheme}://{0.netloc}".format(urllib.parse.urlsplit(BASE_URL))
# OAuth for connectors (T-860): an external authorization server (Keycloak realm `board`)
# issues the tokens, the board checks them by introspection. Unset issuer = off, and /mcp
# takes per-agent tokens only. Keycloak 26.7 has no RFC 8707, so the audience comes from an
# Audience mapper in the realm and must equal OAUTH_RESOURCE.
OAUTH_ISSUER = os.environ.get("BOARD_OAUTH_ISSUER", "").rstrip("/")
OAUTH_INTROSPECT = os.environ.get("BOARD_OAUTH_INTROSPECT",
                                  OAUTH_ISSUER + "/protocol/openid-connect/token/introspect")
OAUTH_CLIENT = os.environ.get("BOARD_OAUTH_CLIENT_ID", "")
OAUTH_SECRET = os.environ.get("BOARD_OAUTH_CLIENT_SECRET", "")
OAUTH_RESOURCE = BASE_URL.rstrip("/") + "/mcp"
OAUTH_METADATA = BASE_URL.rstrip("/") + "/.well-known/oauth-protected-resource/mcp"
OAUTH_WS = os.environ.get("BOARD_OAUTH_WS", "default")
OAUTH_CACHE_S = float(os.environ.get("BOARD_OAUTH_CACHE", "60"))
OAUTH_CACHE = {}                       # sha256(token) → (valid until, client id)
OAUTH_LOCK = threading.Lock()


def oauth_introspect(tok):
    """The OAuth client id a live access token for this board belongs to, or None. A revoke in
    Keycloak shows here once the cache entry (≤ OAUTH_CACHE_S) runs out. Raises OSError or
    ValueError when the authorization server cannot be reached or answers garbage."""
    key, t = token_hash(tok), time.time()
    with OAUTH_LOCK:
        hit = OAUTH_CACHE.get(key)
        if hit and hit[0] > t:
            return hit[1]
    req = urllib.request.Request(OAUTH_INTROSPECT, urllib.parse.urlencode({"token": tok}).encode(), {
        "Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json",
        "Authorization": "Basic " + base64.b64encode(
            ("%s:%s" % (OAUTH_CLIENT, OAUTH_SECRET)).encode()).decode()})
    with urllib.request.urlopen(req, timeout=5) as resp:
        r = json.loads(resp.read())
    if not isinstance(r, dict):
        raise ValueError("introspection answered %r" % type(r))
    aud = r.get("aud")
    aud = aud if isinstance(aud, list) else [aud]
    cid = r.get("client_id") or r.get("azp")
    # typ: a refresh token introspects as active too, and must not open /mcp. The client id
    # becomes a glob pattern, so only plain id characters.
    if r.get("active") is not True or OAUTH_RESOURCE not in aud or r.get("typ", "Bearer") != "Bearer" \
            or r.get("iss", OAUTH_ISSUER) != OAUTH_ISSUER \
            or not (isinstance(cid, str) and re.fullmatch(r"[A-Za-z0-9._-]+", cid)):
        return None
    exp = r.get("exp")
    with OAUTH_LOCK:
        if len(OAUTH_CACHE) > 1000:
            for k in [k for k, v in OAUTH_CACHE.items() if v[0] <= t]:
                del OAUTH_CACHE[k]
        OAUTH_CACHE[key] = (min(t + OAUTH_CACHE_S, exp if isinstance(exp, (int, float)) else t + OAUTH_CACHE_S), cid)
    return cid


def oauth_resource_metadata():
    """RFC 9728: where a connector learns which authorization server to log in at."""
    return {"resource": OAUTH_RESOURCE, "authorization_servers": [OAUTH_ISSUER],
            "bearer_methods_supported": ["header"], "scopes_supported": ["offline_access"],
            "resource_name": "board"}


MCP_INSTRUCTIONS = ("The board: a work queue shared by coding agents. Call `register` once "
                    "(project, harness, host) and pass the returned id as `agent` to every "
                    "other tool. Then task_next → task_claim → task_progress, and `ask` when "
                    "a human must decide (it returns at once; carry on with the default).")


def _s(desc, typ="string"):
    return {"type": typ, "description": desc}


_AGENT = _s("your agent id, from register")
_TASK = _s("task id, e.g. T-42")
_PLAN = {"priority": _s("higher is picked first", "integer"),
         "estimate": _s("relative size: 1, 2, 3, 5, 8 or 13", "integer"),
         "after": {"type": "array", "items": {"type": "string"}, "description": "task ids that must be done first"},
         "human": _s("only the human can do this task", "boolean"),
         "kind": {"type": "string", "enum": list(KINDS)}, "milestone": _s("milestone name")}
# name → (description, inputSchema, HTTP method, API path). Each tool IS the REST call of
# the same name: same handler, same LOCK, same per-agent identity check. Deliberately
# absent: merge, grants, role pin, tokens, cleanup — and `task pr`, which pushes git and
# opens the PR from the agent's own checkout (bin/board), not from the server.
MCP_TOOLS = {
    "register": ("Register this agent session on a project; returns {id}. With a per-agent "
                 "token, harness@host must match the token's pattern.",
                 {"type": "object", "required": ["project", "harness", "host"], "properties": {
                     "project": _s("project name"), "harness": _s("e.g. claude-code, codex"),
                     "host": _s("machine name"), "model": _s("model name"),
                     "session": _s("stable session id; re-registering with it keeps the agent id"),
                     "capabilities": {"type": "array", "items": {"type": "string"}}}},
                 "POST", "/agents"),
    "task_next": ("The highest-priority open task this agent qualifies for.",
                  {"type": "object", "required": ["agent"], "properties": {
                      "agent": _AGENT, "repo": _s("limit to one repo")}},
                  "GET", "/tasks/next"),
    "task_claim": ("Claim a task (409 if someone else holds it). Starts the lease.",
                   {"type": "object", "required": ["agent", "task"], "properties": {
                       "agent": _AGENT, "task": _TASK}},
                   "POST", "/tasks/{task}/claim"),
    "task_progress": ("Progress note on a task you hold; renews the lease. Write what another "
                      "agent needs to take over.",
                      {"type": "object", "required": ["agent", "task"], "properties": {
                          "agent": _AGENT, "task": _TASK, "note": _s("free text"),
                          "worktree": _s("path"), "branch": _s("git branch"), "pr": _s("e.g. web#201"),
                          "dispatch": _s("role:model of a subagent run"),
                          "tokens": _s("tokens that dispatch used", "integer"),
                          "result": _s("what the dispatch produced")}},
                      "POST", "/tasks/{task}/progress"),
    "task_create": ("Create a task. Returns {id, status}.",
                    {"type": "object", "required": ["agent", "project", "title"], "properties": dict(
                        _PLAN, agent=_AGENT, project=_s("project name"), title=_s("one line"),
                        spec=_s("what done means (markdown)"), repo=_s("repo name"),
                        risk=_s("low | normal | high"))},
                    "POST", "/tasks"),
    "task_list": ("Tasks, newest first. Open and active ones unless status or all is given.",
                  {"type": "object", "properties": {
                      "project": _s("project name"), "status": _s("e.g. open, claimed, in_review, done"),
                      "repo": _s("repo name"), "owner": _s("agent id"), "q": _s("search text"),
                      "all": _s("include done and archived", "boolean")}},
                  "GET", "/tasks"),
    "task_update": ("Reprioritize or replan a task. Queue fields (priority, estimate, after, "
                    "human, kind, milestone) are open to any agent in the project; risk, repo "
                    "and touches only to the task's owner.",
                    {"type": "object", "required": ["agent", "task"], "properties": dict(
                        _PLAN, agent=_AGENT, task=_TASK, risk=_s("low | normal | high"),
                        repo=_s("repo name"), touches={"type": "array", "items": {"type": "string"}})},
                    "PATCH", "/tasks/{task}"),
    "task_comment": ("A note on any task's timeline (not shown in status or task_list).",
                     {"type": "object", "required": ["agent", "task", "text"], "properties": {
                         "agent": _AGENT, "task": _TASK, "text": _s("markdown, at most 4000 characters")}},
                     "POST", "/tasks/{task}/comment"),
    "task_archive": ("Drop a task from the queue (status archived). Refused while another "
                     "agent holds it.",
                     {"type": "object", "required": ["agent", "task"], "properties": {
                         "agent": _AGENT, "task": _TASK}},
                     "POST", "/tasks/{task}/archive"),
    "task_show": ("Everything about one task: spec, status, owner, timeline, questions.",
                  {"type": "object", "required": ["task"], "properties": {"task": _TASK}},
                  "GET", "/tasks/{task}"),
    "status": ("Board status: phase, agents, tasks, questions and roles per project.",
               {"type": "object", "properties": {"project": _s("one project only")}},
               "GET", "/status"),
    "ask": ("Ask the human a question. Returns at once with {id}; at the deadline the "
            "default becomes the answer.",
            {"type": "object", "required": ["agent", "project", "text"], "properties": {
                "agent": _AGENT, "project": _s("project name"), "task": _TASK,
                "text": _s("the question (markdown)"), "default": _s("answer used if nobody replies"),
                "options": {"type": "array", "items": {"type": "string"}},
                "deadline": _s("e.g. 8h")}},
            "POST", "/questions"),
}


def rpc_ok(mid, result):
    return {"jsonrpc": "2.0", "id": mid, "result": result}


def rpc_err(mid, code, message):
    return {"jsonrpc": "2.0", "id": mid, "error": {"code": code, "message": message}}


def tool_result(r, is_error=False):
    out = {"content": [{"type": "text", "text": json.dumps(r, ensure_ascii=False)}], "isError": is_error}
    if isinstance(r, dict):
        out["structuredContent"] = r
    return out


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "board/0"
    # A client that sends headers and stalls (or a big Content-Length and no body) would
    # hold a thread forever. Env-overridable so conformance can test it in seconds.
    # Default 120 s sits above Traefik's 90 s idle upstream keep-alive, so the proxy closes first (a 30 s close races a request sent in that instant: 502).
    timeout = float(os.environ.get("BOARD_SOCKET_TIMEOUT", "120"))

    def log_message(self, fmt, *a):
        # Simplification: the query string is stripped from the log — it can contain
        # ?t=<token>.
        print("%s %s" % (self.address_string(), (fmt % a).split("?")[0]), flush=True)

    def token_given(self, q):
        """Header, cookie and query only — never the body. The body is read only after
        auth."""
        if q.get("t"):
            return q["t"][0]
        auth = self.headers.get("Authorization", "")
        if auth.startswith("Bearer "):
            return auth[7:]
        cookie = re.search(r"board_token=([^;]+)", self.headers.get("Cookie", "") or "")
        if cookie:
            return urllib.parse.unquote(cookie.group(1))
        return ""

    def authed(self, q):
        given = self.token_given(q)
        # The human token is a SUPERSET: it authenticates like every other token, and in
        # addition sets the flag that lets the call act as the human.
        self.is_human = self.is_admin = bool(HUMAN_TOKEN) and hmac.compare_digest(given, HUMAN_TOKEN)
        self.agent_pattern = None
        self.ws = "default"                   # the workspace this token is bound to
        if self.is_human:
            return True
        # A per-agent token (T-858): looked up by hash, so the stored value is useless
        # to whoever reads the database. Revoked = 401, same as a wrong token. The
        # workspace whose database holds the hash is the only one the token reaches.
        if given.startswith("bat_"):
            row = None
            with LOCK:
                for name in ws_names():
                    row = ws_db(name).execute("SELECT pattern, revoked, kind FROM agent_tokens "
                                              "WHERE hash=?", (token_hash(given),)).fetchone()
                    if row:
                        self.ws = name
                        break
            if row and not row["revoked"]:
                if row["kind"] == "owner":
                    self.is_human = True
                else:
                    self.agent_pattern = row["pattern"]
                return True
            time.sleep(0.5)          # outside LOCK: a wrong guess must not stall the board
            return False
        if not TOKEN:
            return True
        ok = hmac.compare_digest(given, TOKEN)
        if not ok:
            time.sleep(0.5)          # slows guessing; the board has no other users to starve
        return ok

    def pick_ws(self, q, cookie=True):
        """The workspace this request acts in. The admin names one (or gets default); any
        other token is bound, and naming a different workspace is a 403 rather than a
        quiet fallback to its own — the caller believes it is somewhere it is not."""
        asked = (q.get("ws") or [None])[0] or self.headers.get("X-Board-Workspace")
        if not asked and cookie and self.is_admin:
            m = re.search(r"board_ws=([^;]+)", self.headers.get("Cookie", "") or "")
            asked = m and urllib.parse.unquote(m.group(1))
        if not self.is_admin:
            if asked and asked != self.ws:
                raise Err(403, "this token belongs to workspace %s, not %s" % (self.ws, asked))
            return
        with LOCK:
            ws_db(asked or "default")          # 404 on an unknown name
        self.ws = asked or "default"

    def send_response(self, code, message=None):
        """Every reply goes through here. A request whose body was never read (the 401 that
        refuses before reading, a 405, a 413) leaves that body on a keep-alive socket, where
        it is parsed as the NEXT request line — the client's next call then fails as "Bad
        request syntax" (T-859, seen with Claude Code's MCP probe). Close the connection
        instead of draining: draining would read a body an unauthenticated client sent."""
        super().send_response(code, message)
        h = getattr(self, "headers", None) or {}      # send_error can come before headers
        unread = (h.get("Content-Length") or "0") != "0" or h.get("Transfer-Encoding") \
            or (hasattr(h, "get_all") and len(h.get_all("Content-Length") or []) > 1)
        if unread and not getattr(self, "body_read", False):
            self.send_header("Connection", "close")
            self.close_connection = True

    def send(self, code, obj, ctype="application/json", extra=(), csp=None):
        if isinstance(obj, bytes):
            data = obj
        elif isinstance(obj, str):
            data = obj.encode()
        else:
            data = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        for k, v in extra:
            self.send_header(k, v)
        if "charset=" not in ctype and (
            ctype.startswith("text/")
            or ctype in ("application/json", "application/javascript")
        ):
            ctype = ctype + "; charset=utf-8"
        self.send_header("Content-Type", ctype)
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Robots-Tag", "noindex, nofollow")
        self.send_header("X-Content-Type-Options", "nosniff")
        # style-src: 'self' for board.css. 'unsafe-inline' has to stay — the meter's
        # width and the ceiling line's position are DATA, and do not exist as a class you
        # can build ahead of time. No font-src, img-src or connect-src: default-src 'none'
        # covers them, and ui/build.sh fails if the stylesheet ever fetches anything over
        # the network.
        self.send_header("Content-Security-Policy", csp if csp is not None else (
                         "default-src 'none'; style-src 'self' 'unsafe-inline'; "
                         "script-src %s %s %s 'self'; form-action 'self'"
                         % (THEME_SHA, FOCUS_SHA, MERMAID_SHA)))
        self.send_header("Strict-Transport-Security", "max-age=31536000")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def serve_v2(self, path):
        rest = urllib.parse.unquote(path[4:])
        if "\x00" in rest or "\\" in rest or rest.startswith("/"):
            raise Err(400, "invalid path")
        parts = [p for p in rest.split("/") if p]
        if any(p in (".", "..") for p in parts):
            raise Err(400, "invalid path")
        root = os.path.realpath(UI_DIR)
        index_path = os.path.join(root, "index.html")
        if not os.path.isfile(index_path):
            raise Err(404, "v2 UI is not installed on this board")
        csp = v2_csp(index_path)
        target = os.path.realpath(os.path.join(root, *parts)) if parts else index_path
        if target != root and not target.startswith(root + os.sep):
            raise Err(403, "forbidden")
        if parts and os.path.isfile(target):
            rel = "/".join(parts)
            if rel.startswith("_app/immutable/"):
                cc = "public, max-age=31536000, immutable"
            elif rel.endswith(".html"):
                cc = "no-cache"
            else:
                cc = "public, max-age=300"
            with open(target, "rb") as f:
                data = f.read()
            return self.send(200, data, v2_content_type(target),
                             extra=[("Cache-Control", cc)], csp=csp)
        if parts and parts[0] == "_app":
            raise Err(404, "asset not found")
        with open(index_path, "rb") as f:
            data = f.read()
        return self.send(200, data, "text/html; charset=utf-8",
                         extra=[("Cache-Control", "no-cache")], csp=csp)

    MAX_BODY = 1 << 20                     # 1 MiB. Without a limit a 500 MB Content-Length is an OOM.

    def body(self):
        tes = self.headers.get_all("Transfer-Encoding") or []
        if tes:                            # HTTP/2 ingresses forward a body without length as chunked
            if len(tes) > 1:
                raise Err(400, "multiple Transfer-Encoding headers")
            if tes[0].strip().lower() != "chunked":
                raise Err(501, "unsupported Transfer-Encoding")
            if self.headers.get("Content-Length") is not None:
                raise Err(400, "Transfer-Encoding with Content-Length")   # smuggling shape
            return self.finish_body(self.read_chunked())
        cls = self.headers.get_all("Content-Length") or []
        if len(cls) > 1:
            raise Err(400, "multiple Content-Length headers")
        cl = cls[0] if cls else "0"
        # int() accepts '+41', ' 41 ' and '4_0'; ASCII digits only (isdigit() takes unicode).
        n = int(cl) if cl.isascii() and cl.isdigit() else -1
        if n < 0:                          # rfile.read(-1) would block until the client hangs up
            raise Err(400, "invalid Content-Length")
        if n > self.MAX_BODY:
            raise Err(413, "body over %d bytes" % self.MAX_BODY)
        return self.finish_body(self.rfile.read(n) if n else b"")

    def read_chunked(self):
        """Chunked request body, stdlib only, strict framing: every line ends in CRLF (a bare
        LF is how proxies and servers disagree about where a request ends). Any error is an
        Err; the unread Transfer-Encoding makes send_response close the connection."""
        out, total = [], 0
        while True:
            line = self.rfile.readline(1025)
            m = re.fullmatch(rb"([0-9A-Fa-f]{1,8})(;[^\r\n]*)?\r\n", line)
            if not m:
                raise Err(400, "malformed chunk")
            size = int(m[1], 16)
            total += size
            if total > self.MAX_BODY:
                raise Err(413, "body over %d bytes" % self.MAX_BODY)
            if size == 0:
                for _ in range(17):        # trailers, up to the empty line; at most 16
                    t = self.rfile.readline(1025)
                    total += len(t)
                    if not t.endswith(b"\r\n") or total > self.MAX_BODY:
                        raise Err(400, "malformed chunk")
                    if t == b"\r\n":
                        return b"".join(out)
                raise Err(400, "too many trailers")
            data = self.rfile.read(size)
            if len(data) != size or self.rfile.read(2) != b"\r\n":
                raise Err(400, "malformed chunk")
            out.append(data)

    def finish_body(self, raw):
        self.body_read = True
        if self.headers.get("Content-Type", "").startswith("application/x-www-form-urlencoded"):
            return {k: v[0] for k, v in urllib.parse.parse_qs(raw.decode()).items()}
        return json.loads(raw) if raw else {}

    def handle_one(self, method):
        self.body_read = False                # per request: keep-alive reuses this handler
        url = urllib.parse.urlparse(self.path)
        q = urllib.parse.parse_qs(url.query)
        # Open only to callers inside the cluster (kubelet, Prometheus scrape the pod IP).
        # Through the ingress Traefik always sets X-Forwarded-For, and there these need a
        # token like everything else: /metrics names every project.
        inside = "X-Forwarded-For" not in self.headers
        if url.path == "/healthz" and inside:  # kubelet probe: no token, no data
            return self.send(200, {"ok": True})
        if url.path == "/metrics" and method == "GET" and inside:
            # ponytail: default workspace only — /metrics has no token, and a customer's
            # project names do not belong on an open endpoint. Per-workspace scrape if needed.
            with LOCK:
                use_ws("default")
                text = prometheus_metrics()
            return self.send(200, text, "text/plain; version=0.0.4; charset=utf-8")
        if url.path == "/mcp":
            return self.handle_mcp(method)
        # RFC 9728: the path form for the resource /mcp, and the bare one some clients try.
        if OAUTH_ISSUER and method == "GET" and url.path in (
                "/.well-known/oauth-protected-resource", "/.well-known/oauth-protected-resource/mcp"):
            return self.send(200, oauth_resource_metadata())
        if not self.authed(q):                # BEFORE the body is read — an
            return self.send(401, {"error": "invalid token"})   # unauthenticated client
        try:                                                    # must not make us allocate
            self.pick_ws(q)
            body = self.body()
            if isinstance(body, dict):
                body["_human"] = getattr(self, "is_human", False)
                body["_admin"] = self.is_admin
        except Err as e:
            return self.send(e.code, e.body)
        except ValueError:
            return self.send(400, {"error": "invalid JSON"})
        # ?t=<token> in a link from ntfy: move it into an HttpOnly cookie and redirect to
        # a clean URL, so the token is not left in history or logs.
        if (q.get("t") or (q.get("ws") and self.is_admin)) and method == "GET" \
                and not url.path.startswith(API):
            clean = urllib.parse.urlencode({k: v[0] for k, v in q.items() if k not in ("t", "ws")})
            # The admin's choice of workspace sticks to the browser, so the board's own
            # links (/t/T-5) stay in it.
            wsc = [("Set-Cookie", "board_ws=%s; HttpOnly; SameSite=Lax; Secure; Path=/; Max-Age=7776000"
                    % urllib.parse.quote(self.ws, safe=""))] if self.is_admin and q.get("ws") else []
            if not q.get("t"):
                return self.send(302, "", "text/html", extra=[
                    ("Location", url.path + ("?" + clean if clean else ""))] + wsc)
            return self.send(302, "", "text/html", extra=wsc + [
                ("Location", url.path + ("?" + clean if clean else "")),
                # Lax, not Strict: a link opened from a QR scanner, ntfy or a messenger
                # has no initiator page, so Strict holds the cookie back on the redirect
                # and the phone gets a 401. Lax is sent on top-level GET navigation, but
                # still NEVER on cross-site POST — so the CSRF protection on the answer
                # form stands.
                ("Set-Cookie", "board_token=%s; HttpOnly; SameSite=Lax; Secure; Path=/; Max-Age=7776000"
                 % urllib.parse.quote(q["t"][0], safe=""))])
        try:
            r = self.dispatch(method, url.path, body, q)
        except Err as e:
            return self.send(e.code, e.body)
        except (KeyError, IndexError) as e:
            return self.send(400, {"error": "missing parameter %s" % e})
        except Exception as e:
            self.log_message("500 %r", e)
            return self.send(500, {"error": "internal error"})
        if r is None:
            return
        if isinstance(r, str):
            return self.send(200, r, "text/html")
        return self.send(200, r)

    def dispatch(self, method, path, body, q):
        """One call: under LOCK, through the per-agent identity check, then route(). The
        REST handler and every MCP tool call both come through here, so MCP is not a way
        around token_identity_check (T-859).

        The rollback MUST happen under the same lock as the write. Outside it, it rolls
        back another thread's in-flight transaction on the shared connection — and the
        agent believes it owns a task the board considers free."""
        with LOCK:
            try:
                use_ws(self.ws, self.is_admin)
                if self.agent_pattern:
                    token_identity_check(self.agent_pattern, method, path, body, q)
                r = self.route(method, path, body, q, "")
                db.commit()
                return r
            except BaseException:
                db.rollback()
                raise

    def handle_mcp(self, method):
        """POST /mcp — MCP streamable HTTP (T-859), answered with plain application/json.
        Stateless: no Mcp-Session-Id, no SSE, no GET stream."""
        if method != "POST":
            return self.send(405, {"error": "POST only"}, extra=[("Allow", "POST")])
        # DNS rebinding (the spec's MUST): a browser on another origin is refused outright.
        origin = self.headers.get("Origin")
        if origin and origin != MCP_ORIGIN:
            return self.send(403, rpc_err(None, -32600, "origin %s not allowed" % origin))
        # The header and nothing else: no ?t= and no cookie, so a page in the owner's
        # browser cannot ride the board_token cookie into a tool call.
        challenge = [("WWW-Authenticate", 'Bearer realm="board"' + (
            ', resource_metadata="%s"' % OAUTH_METADATA if OAUTH_ISSUER else ""))]
        auth = self.headers.get("Authorization", "")
        given = auth[7:] if auth.startswith("Bearer ") else ""
        self.oauth_client = None
        # Not one of the board's own tokens → an OAuth access token from the connector (T-860).
        if OAUTH_ISSUER and given and not given.startswith("bat_") \
                and not any(t and hmac.compare_digest(given, t) for t in (TOKEN, HUMAN_TOKEN)):
            try:
                self.oauth_client = oauth_introspect(given)
            except (OSError, ValueError) as e:
                self.log_message("oauth introspection failed: %r", e)
                return self.send(503, rpc_err(None, -32603, "the authorization server is unreachable"))
            if not self.oauth_client:
                time.sleep(0.5)
                return self.send(401, {"error": "invalid token"}, extra=challenge)
            # An agent bound to the connector's client id, in one workspace. Never the human,
            # even when the owner is the one who logged in to the connector.
            self.is_human = self.is_admin = False
            self.agent_pattern = "*@" + self.oauth_client
            self.ws = OAUTH_WS
        elif not given or not self.authed({}):
            return self.send(401, {"error": "invalid token"}, extra=challenge)
        try:
            self.pick_ws({}, cookie=False)
        except Err as e:
            return self.send(e.code, e.body)
        # An MCP client is an external model: the owner's token must never end up in one.
        if self.is_human:
            return self.send(403, rpc_err(None, -32600, "the human token is not accepted on /mcp — "
                                          "issue a per-agent token with `board token issue`"))
        # The shared BOARD_TOKEN is not either (T-864): it can act as any agent, and an
        # external model holding it is every agent at once. Per-agent tokens only.
        if not self.agent_pattern:
            return self.send(403, rpc_err(None, -32600, "the shared board token is not accepted "
                                          "on /mcp — issue a per-agent token with `board token issue`"))
        version = self.headers.get("MCP-Protocol-Version")
        if version and version not in MCP_VERSIONS:
            return self.send(400, rpc_err(None, -32600, "unsupported MCP-Protocol-Version %s; "
                                          "this server speaks %s (initialize)" % (version, ", ".join(MCP_VERSIONS))))
        try:
            msg = self.body()
        except Err as e:
            return self.send(e.code, e.body)
        except ValueError:
            return self.send(400, rpc_err(None, -32700, "parse error"))
        try:
            code, reply = self.mcp(msg)
        except Exception as e:
            # The details go to the server log only: a repr can carry SQL, paths or row data.
            self.log_message("500 %r", e)
            mid = msg.get("id") if isinstance(msg, dict) else None
            code, reply = 200, rpc_err(mid, -32603, "internal error")
        if reply is None:
            self.send_response(code)
            self.send_header("Content-Length", "0")
            return self.end_headers()
        return self.send(code, reply)

    def mcp(self, msg):
        """One JSON-RPC message → (http status, reply or None for a notification)."""
        # A response from the client (to a request this server never sends): accepted, like
        # a notification — the spec's 202 for "responses and notifications".
        if isinstance(msg, dict) and msg.get("jsonrpc") == "2.0" and "method" not in msg \
                and "id" in msg and ("result" in msg or "error" in msg):
            return 202, None
        if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0" or not isinstance(msg.get("method"), str):
            return 400, rpc_err(None, -32600, "a single JSON-RPC 2.0 message (no batches)")
        if "id" not in msg:                          # a notification: accepted, nothing to say
            return 202, None
        mid, method, params = msg["id"], msg["method"], msg.get("params")
        params = {} if params is None else params
        if not isinstance(params, dict):
            return 200, rpc_err(mid, -32602, "params must be an object")
        if method == "initialize":
            asked = params.get("protocolVersion")
            return 200, rpc_ok(mid, {
                "protocolVersion": asked if asked in MCP_VERSIONS else MCP_VERSIONS[0],
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": "board", "version": "0"},
                "instructions": MCP_INSTRUCTIONS + (
                    " This connector's login is bound to host %s: register with that host."
                    % self.oauth_client if getattr(self, "oauth_client", None) else "")})
        if method == "ping":
            return 200, rpc_ok(mid, {})
        if method == "tools/list":
            return 200, rpc_ok(mid, {"tools": [{"name": n, "description": t[0], "inputSchema": t[1]}
                                               for n, t in MCP_TOOLS.items()]})
        if method != "tools/call":
            return 200, rpc_err(mid, -32601, "method not found: %s" % method)
        name, args = params.get("name"), params.get("arguments") or {}
        if name not in MCP_TOOLS or not isinstance(args, dict):
            return 200, rpc_err(mid, -32602, "unknown tool: %s" % name)
        _, schema, verb, path = MCP_TOOLS[name]
        missing = [k for k in schema.get("required", []) if args.get(k) in (None, "")]
        if missing:
            return 200, rpc_err(mid, -32602, "%s: missing %s" % (name, ", ".join(missing)))
        # The declared arguments only: `_human` in the arguments must never reach a
        # handler — whether the caller is the human is the TOKEN's to say, not the body's.
        args = {k: v for k, v in args.items() if k in schema["properties"]}
        if "{task}" in path:
            tid = str(args.pop("task"))
            if not re.fullmatch(r"[A-Za-z0-9_.-]+", tid):
                return 200, rpc_err(mid, -32602, "task must be a task id like T-42")
            path = path.replace("{task}", tid)
        if verb == "GET":
            body, q = {}, {k: [json.dumps(v) if isinstance(v, bool) else str(v)] for k, v in args.items()}
        else:
            body, q = args, {}
        body["_human"] = self.is_human
        body["_admin"] = False                 # the admin is refused on /mcp above
        try:
            return 200, rpc_ok(mid, tool_result(self.dispatch(verb, API + path, body, q)))
        except Err as e:
            return 200, rpc_ok(mid, tool_result(dict(e.body, status=e.code), True))
        except (KeyError, IndexError) as e:
            return 200, rpc_ok(mid, tool_result({"error": "missing parameter %s" % e, "status": 400}, True))

    def route(self, method, path, body, q, token):
        if path == "/healthz":
            return {"ok": True}
        if path == "/metrics" and method == "GET":
            return self.send(200, prometheus_metrics(), "text/plain; version=0.0.4; charset=utf-8")
        if path == "/static/mermaid.min.js" and method == "GET":
            try:
                with open(MERMAID_PATH, "rb") as f:
                    js = f.read()
            except OSError:
                raise Err(404, "mermaid is not installed on this board")
            return self.send(200, js.decode("utf-8"), "application/javascript",
                             extra=[("Cache-Control", "public, max-age=31536000, immutable")])
        if path == CSS_URL and method == "GET":
            # The content hash is in the filename, so the response can be cached
            # forever: a deploy yields a new URL. That saves the phone 25 kB per page
            # view.
            return self.send(200, CSS_BYTES.decode("utf-8"), "text/css",
                             extra=[("Cache-Control", "public, max-age=31536000, immutable")])
        if path == "/v2" and method == "GET":
            return self.send(302, "", "text/html", extra=[("Location", "/v2/")])
        if path.startswith("/v2/") and method == "GET":
            return self.serve_v2(path)
        # Whether the cookie in this browser is the human's. Every HTML page says so, on
        # the surface where it matters — an agent-token session renders identically and
        # then refuses every answer (T-390).
        human = getattr(self, "is_human", False)
        if path in ("/", "/status"):
            return html_status(q.get("project", [None])[0], token, human, q.get("alldone") == ["1"])
        m = re.match(r"^/q/([^/]+)$", path)
        if m and method == "GET":
            return html_question(m.group(1), token, human)
        m = re.match(r"^/p/([^/]+)$", path)
        if m and method == "GET":
            return html_focus(urllib.parse.unquote(m.group(1)), token, human,
                              q.get("m", [None])[0])
        m = re.match(r"^/t/([^/]+)$", path)
        if m and method == "GET":
            return html_task(m.group(1), token, human, q.get("project", [""])[0])
        m = re.match(r"^/t/([^/]+)/comment$", path)
        if m and method == "POST":
            if not human:
                return self.send(403, not_human_page("commenting on %s" % m.group(1)),
                                 "text/html")
            task_comment(m.group(1), body)
            return self.send(302, "", "text/html", extra=[("Location", "/t/" + m.group(1))])
        for pat, fn, loc in UI_POST:
            mm = pat.match(path)
            if not (mm and method == "POST"):
                continue
            # A refused human action is a PAGE here, not a JSON blob. These are buttons a
            # person presses on a phone, and `{"needs_human_token": true}` on a white
            # screen tells them nothing they can act on (T-390).
            try:
                res = fn(mm, body or {}, q)
            except Err as e:
                if e.body.get("needs_human_token") and self.headers.get("accept") != "application/json":
                    return self.send(403, not_human_page(e.body.get("action", "that")),
                                     "text/html")
                raise
            if self.headers.get("accept") == "application/json":
                return self.send(200, res)
            return self.send(302, "", "text/html",
                             extra=[("Location", loc(body or {}, res if isinstance(res, dict) else {}))])
        m = re.match(r"^/q/([^/]+)/answer$", path)
        if m and method == "POST":
            ans = body.get("answer", "")
            if ans == "fail" and body.get("note"):
                ans = "fail: " + body["note"]
            # A form pressed by a person, so a refusal is a page, not a JSON blob on a
            # phone. Only this one shape — anything else is a real error and belongs in
            # the ordinary handler.
            if not human:
                return self.send(403, not_human_page("answering %s" % m.group(1)),
                                 "text/html")
            question_answer(m.group(1), ans, HUMAN, body.get("note", ""), body)
            return answer_saved_page(m.group(1), human)
        m = re.match(r"^/ws(?:/([^/]+)/(owner|agent|revoke))?$", path)
        if m and not self.headers.get("accept") == "application/json":
            if not self.is_admin:
                return self.send(403, not_human_page("managing workspaces"), "text/html")
            if method == "GET" and not m.group(1):
                return html_workspaces()
            if method == "POST" and not m.group(1):
                workspace_create(body)
                return self.send(302, "", "text/html", extra=[("Location", "/ws")])
            if method == "POST":
                n, act = m.group(1), m.group(2)
                if act == "revoke":
                    in_ws(n, lambda: token_revoke(body.get("id", ""), body))
                    return self.send(302, "", "text/html", extra=[("Location", "/ws")])
                b = dict(body, kind=act, note=body.get("note") or "issued on /ws")
                return html_workspaces(in_ws(n, lambda: token_issue(b)))
        for mth, pat, fn in ROUTES:
            mm = pat.match(path)
            if mm and mth == method:
                return fn(self, mm.groups(), body, q)
        raise Err(404, "unknown route %s %s" % (method, path))

    def do_GET(self):
        self.handle_one("GET")

    def do_POST(self):
        self.handle_one("POST")

    def do_PUT(self):
        self.handle_one("PUT")

    def do_PATCH(self):
        self.handle_one("PATCH")

    def do_DELETE(self):
        self.handle_one("DELETE")


if __name__ == "__main__":
    threading.Thread(target=reaper_loop, daemon=True).start()
    print("board on :%d (db=%s, policy=%s)" % (PORT, DB_PATH, POLICY), flush=True)
    ThreadingHTTPServer(("", PORT), Handler).serve_forever()
