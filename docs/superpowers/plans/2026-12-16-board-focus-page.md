# Board focus page Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A focus page `/p/<project>` where the owner clears what blocks the agents, grants merge/deploy, answers with the default in one press, reads decisions with mermaid, sees milestones and bumps priorities — in two switchable layouts (A one column, B three fields).

**Architecture:** One server-rendered page (`html_focus`) built from a pure classifier (`focus_data`) over the existing `status(project)` payload. A and B are the same HTML; a hashed inline script sets `lay-a`/`lay-b` on `<body>` from `localStorage`, and CSS arranges it. Two new owner POST routes (default answer, priority bump) go in the existing `UI_POST` table. Mermaid is served from the board itself (`/static/mermaid.min.js`), fetched at pod start by an initContainer with a pinned sha256, because the ConfigMap that holds `board.py` is capped at 1 MiB.

**Tech Stack:** Python 3.12 stdlib (`board.py`), Tailwind + daisyUI (`ui/input.css` → `board.css` via `ui/build.sh`), `unittest` tests in `test/`, `conformance.sh`, `ui/verify.sh`, k3s (`k8s/board.yaml`).

**Spec:** `docs/superpowers/specs/2026-12-16-board-ux-lift-design.md` (part 1 only; the visual direction is a separate later plan).

## Global Constraints

- `board.py` stays stdlib-only. No CDN: every script is either hashed inline or served from `'self'`.
- CSP becomes: `default-src 'none'; style-src 'self' 'unsafe-inline'; script-src 'self' <THEME_SHA> <FOCUS_SHA> <LAYOUT_SHA> <MERMAID_INIT_SHA>; form-action 'self'`.
- Every owner action (default answer, priority bump, grant) refuses the agent token with the existing `not_human_page` 403 for forms.
- Priority step is 5, clamped to 0–100.
- Default answer counts as the human's explicit answer (`answered_by` = `HUMAN`), never `status='defaulted'`.
- The server takes the answer text from `questions.default_answer`; any `answer` field in the form is ignored.
- Layout key in `localStorage`: `board-layout`, values `a` / `b`, default `a`. B falls back to one column below `lg` (1024px).
- Top 10 tasks visible in "Dine beslutninger og oppgaver"; the rest in `<details>` titled `senere (N)`.
- UI copy in Norwegian as in the spec: "Blokkerer agenter", "Agenter som jobber", "Dine beslutninger og oppgaver", "Milepæler", "Bruk standardsvar: «…»", "låser opp N", "senere (N)", "Alle", "uten milepæl".
- Mermaid pinned to 11.4.1; `securityLevel: 'strict'`.

## Review Focus

1. A question whose `default_answer` is NULL: no "Bruk standardsvar" button anywhere, and a POST to the route answers 400, not an empty answer. → test in Task 1.
2. Pressing "Bruk standardsvar" twice (double tap on a phone): the second press must not overwrite with a different value or 500; it gets the existing "already answered" refusal as a page. → test in Task 1.
3. Priority bump at the edges (0 down, 100 up) and on a task with NULL priority (treat as 50). → tests in Task 2.
4. `?m=` with a milestone that has no open tasks, or with HTML in it: page renders, filter shows empty sections, name is escaped. → test in Task 4.
5. A ```` ```mermaid ```` block with `<script>` in the source: rendered escaped inside `<pre class="mermaid">`, never as markup; page without the static file still shows the source. → test in Task 5.

---

### Task 1: "Bruk standardsvar" — route and button

**Files:**
- Modify: `board.py` (`UI_POST` table near line 4993; `q_card` ~3982; `html_question` ~4830; new helper next to `q_foot` ~3921)
- Test: `test/test_focus.py` (new; copy the server setup and `request` helper style from `test/test_grants.py`, add an HTML helper that sends `Cookie: board_token=<token>` and no JSON accept header)

**Interfaces:**
- Produces: `default_button(q: dict, back: str) -> str` — `""` when `q["default_answer"]` is falsy or status not in `('open','defaulted')`; otherwise a `<form method=POST action='/q/<id>/default'>` with hidden `back` and a button labelled `Bruk standardsvar: «<default>»` (escaped, truncated to 60 chars with `…`).
- Produces: route `POST /q/<id>/default` → `question_answer(id, q.default_answer, HUMAN, "", b)` after `human_only(b, "answering with the default")`; 400 `Err` when `default_answer` is NULL; redirects with `back_to(b, "/q/<id>")`.

- [ ] **Step 1: Write the failing tests** in `test/test_focus.py`:
  - `test_default_answers_exactly_the_default`: create question via API with `default="ja"`; POST form `/q/<id>/default` with `answer=nei` and human cookie → 302; GET `/api/v1/questions/<id>` shows `answer == "ja"`, `status == "answered"`, `answered_by == "human"`.
  - `test_default_refused_for_agent_token`: same POST with agent cookie → 403, question still `open`.
  - `test_default_without_default_is_400`: question without default → 400; and `default_button(q, "/")` returns `""`.
  - `test_default_twice_is_refused_not_overwritten`: second POST → not 2xx/302, answer still `"ja"`.
- [ ] **Step 2:** `python3 -m unittest test.test_focus -v` → the four FAIL (404 on route / NameError).
- [ ] **Step 3:** Implement the route in `UI_POST` and `default_button`; render it in `q_card` and on `html_question` next to the existing answer form.
- [ ] **Step 4:** `python3 -m unittest test.test_focus -v` → PASS; `./conformance.sh` → all green.
- [ ] **Step 5:** Commit `feat(board): one-press "Bruk standardsvar" on questions`.

### Task 2: Priority ▲/▼

**Files:**
- Modify: `board.py` (`UI_POST`; new helper next to `plan_chips` ~4273)
- Test: `test/test_focus.py`

**Interfaces:**
- Produces: route `POST /t/<id>/bump` with form field `dir` in `{"up","down"}` → `human_only`, then `task_patch(id, HUMAN, {"priority": clamp((priority or 50) ± 5, 0, 100)})`; any other `dir` → 400. Redirect `back_to(b, "/t/<id>")`.
- Produces: `prio_buttons(t: dict, back: str, human: bool) -> str` — for the human: two forms (▲ `dir=up`, ▼ `dir=down`) around the number, buttons with `aria-label` "Øk prioritet for <id>" / "Senk prioritet for <id>", min 44px tap target; for an agent: the number only.

- [ ] **Step 1: Failing tests:** `test_bump_up_by_five` (50→55), `test_bump_clamps_at_100` (98→100) and `test_bump_clamps_at_0` (3→0), `test_bump_null_priority_starts_at_50` (→55), `test_bump_refused_for_agent` (403, unchanged), `test_bump_bad_dir_is_400`.
- [ ] **Step 2:** Run → FAIL.
- [ ] **Step 3:** Implement route and `prio_buttons`.
- [ ] **Step 4:** Run tests and `./conformance.sh` → PASS.
- [ ] **Step 5:** Commit `feat(board): priority up/down buttons`.

### Task 3: `focus_data` — what goes in which section

**Files:**
- Modify: `board.py` (new function after `yours` ~3448)
- Test: `test/test_focus.py` (calls `board.focus_data` directly on a seeded db, like `test/test_workspaces.py` does under `board.LOCK`)

**Interfaces:**
- Consumes: `status(project)` payload (`projects[0]` with `tasks`, `agents`, `questions`, `questions_defaulted`, `milestones`), `yours(p)`, `blocked_notes`, `NEEDS_HUMAN`, `waiting_on`, `agent_grants(aid, project)`.
- Produces: `focus_data(project: str, milestone: str | None = None) -> dict` with keys:
  - `blockers`: list of dicts `{"kind": "question"|"grant"|"human_task"|"needs_human", "id", "title", "unblocks": int, "priority": int, ...}` where
    - `question`: open question whose `task` has status in `('claimed','in_review','merging','blocked')`;
    - `grant`: an agent whose current task's `needs_grants` is not a subset of `agent_grants(agent, project)`; dict carries `agent`, `grant` (first missing);
    - `human_task`: an item of `yours(p)` that ≥1 open task lists in `after`; `unblocks` = that count;
    - `needs_human`: a `blocked` task whose note matches `NEEDS_HUMAN`.
    Sorted by `(-unblocks, -priority)`.
  - `agents`: live agents (`status` not `dead`/`finished`) as `{"id", "task", "task_title", "task_status", "alive": bool, "waiting_on": qid|None, "grants": [...]}`.
  - `decisions`: open + defaulted questions not in `blockers`.
  - `tasks`: `yours(p)` not in `blockers`, sorted by `-priority`.
  - `milestones`: `milestones(project)` entries plus `"open_decisions": int` (questions whose task is in the milestone).
  - With `milestone` set: `blockers`, `decisions`, `tasks` keep only items whose task's `milestone` equals it; the sentinel `"-"` means "uten milepæl" (milestone NULL).
- [ ] **Step 1: Failing tests:** one per blocker kind (seed the row, assert it lands in `blockers` with the right `kind` and `unblocks`); `test_question_without_task_is_a_decision`; `test_human_task_nobody_waits_on_is_a_task`; `test_milestone_filter_and_none_sentinel`; `test_unknown_milestone_gives_empty_sections`; `test_open_decisions_count_per_milestone`.
- [ ] **Step 2:** Run → FAIL.
- [ ] **Step 3:** Implement `focus_data`.
- [ ] **Step 4:** Run → PASS.
- [ ] **Step 5:** Commit `feat(board): focus_data classifies blockers, decisions and tasks`.

### Task 4: `/p/<project>` page, layout toggle, links

**Files:**
- Modify: `board.py` (`html_focus` after `html_status` ~4530; route in `Handler.route` beside `/status` ~6129; `LAYOUT_JS`/`LAYOUT_SHA` beside `THEME_JS` ~3091 and added to the CSP ~5829; `head()` ~3253; project names in `html_status`)
- Modify: `ui/input.css` (classes `.lay-b .focus-grid` etc.), then run `ui/build.sh` to regenerate `board.css`
- Modify: `ui/verify.sh`, `ui/shots.sh` (add `/p/<project>` in both layouts)
- Test: `test/test_focus.py`

**Interfaces:**
- Consumes: `focus_data`, `default_button`, `prio_buttons`, `grant_chips(a, project, known, human)`, `milestone_row` style, `md()`, `page()`, `head()`.
- Produces: `html_focus(project: str, token: str, human: bool, milestone: str | None) -> str`; route `GET /p/<project>` (query `m`, `ws` handled by the existing `pick_ws`); unknown project → 404 page.
- Markup contract for CSS: `<main class='focus'>` containing `<section id='blockers'>`, `<section id='agents'>`, `<section id='work'>`, `<nav id='milestones'>`. In `lay-b` at ≥1024px: grid areas `milestones | blockers+work | agents`; otherwise the DOM order above (A).
- Header: workspace (`ws_nav()`), project `<select>`-less links of projects in this workspace, milestone links (`?m=`), the A/B toggle (two buttons, `aria-pressed`), theme toggle, `whoami`, and the count "N agenter blokkert" (`len([b for b in blockers if b["kind"] in ("question","grant","needs_human")])`).
- `LAYOUT_JS`: before first paint sets `document.body.classList` to `lay-<localStorage['board-layout']||'a'>`; buttons with `data-lay` set and store it; on `/p/` pages also writes `localStorage['board-last-project']`; on every page rewrites `a[data-board-home]` to `/p/<last>` when set. `head()` marks its board link `data-board-home` (href stays `/status`; with one project in the workspace the server renders `/p/<it>` directly).

- [ ] **Step 1: Failing tests:** `test_focus_page_sections_in_order` (GET `/p/demo` with human cookie: ids `blockers`, `agents`, `work`, `milestones` appear in that order); `test_focus_page_agent_token_has_no_forms` (no `action='/q/` and no `/bump` in the HTML); `test_focus_unknown_project_404`; `test_focus_milestone_param_escaped` (`?m=<b>x</b>` → `&lt;b&gt;` present, `<b>x</b>` absent); `test_csp_lists_layout_hash` (response header contains `LAYOUT_SHA`).
- [ ] **Step 2:** Run → FAIL.
- [ ] **Step 3:** Implement `html_focus`, route, `LAYOUT_JS`, header changes, CSS; run `cd ui && ./build.sh`.
- [ ] **Step 4:** `python3 -m unittest test.test_focus -v`, `./conformance.sh`, `ui/verify.sh` → PASS (no horizontal scroll, no console/CSP errors, in A and B, light and dark, wide and phone). Look at `ui/shots.sh` output.
- [ ] **Step 5:** Commit `feat(board): /p/<project> focus page with layouts A and B`.

### Task 5: Mermaid

**Files:**
- Modify: `board.py` (`md()` fence handling ~2962 / `cb_block`; static route in `Handler.route` beside `CSS_URL` ~6119; `MERMAID_INIT_JS`/`MERMAID_INIT_SHA`; CSP gets `'self'`)
- Modify: `ui/package.json` (devDependency `mermaid@11.4.1`, for local dev)
- Modify: `k8s/board.yaml` (initContainer + `emptyDir` volume `static`, env `BOARD_MERMAID=/static/mermaid.min.js`)
- Test: `test/test_focus.py`

**Interfaces:**
- Produces: `MERMAID_PATH = os.environ.get("BOARD_MERMAID", "<repo>/ui/node_modules/mermaid/dist/mermaid.min.js")`; `GET /static/mermaid.min.js` serves it with `Cache-Control: public, max-age=31536000, immutable` and `application/javascript`, 404 when missing.
- Produces: in `md()`, a fence with language `mermaid` renders `<pre class='mermaid'>` + escaped source + `</pre>`; pages containing one append `<script src='/static/mermaid.min.js' defer></script>` and the hashed `MERMAID_INIT_JS` (initialize `startOnLoad:false, securityLevel:'strict'`, theme from the board's light/dark, then `mermaid.run`; wrapped in `if(window.mermaid)` so a missing file leaves the source visible).
- initContainer: `python:3.12-alpine`, downloads `https://cdn.jsdelivr.net/npm/mermaid@11.4.1/dist/mermaid.min.js`, verifies against a sha256 constant written into the manifest (compute it once when implementing and pin it), writes `/static/mermaid.min.js`, exits non-zero on mismatch. The pod still starts if this fails? **No** — a mismatched file is a supply-chain alarm; fail the init.

- [ ] **Step 1: Failing tests:** `test_mermaid_fence_renders_pre` (`md("```mermaid\nflowchart LR\nA-->B\n```")` contains `<pre class='mermaid'>` and `A--&gt;B`); `test_mermaid_source_is_escaped` (`<script>` in source → `&lt;script&gt;`); `test_static_mermaid_404_when_missing` (set `board.MERMAID_PATH` to a missing path → 404); `test_csp_has_self_script`.
- [ ] **Step 2:** Run → FAIL.
- [ ] **Step 3:** Implement; `cd ui && npm install` for the local file.
- [ ] **Step 4:** Tests + `./conformance.sh` + `ui/verify.sh` (a seeded question with a mermaid block renders an `<svg>` and logs no CSP violation) → PASS. `kubectl apply --dry-run=client -f k8s/board.yaml` → valid.
- [ ] **Step 5:** Commit `feat(board): mermaid diagrams served from the board`.

### Task 6: Agents write questions for the page

**Files:**
- Modify: `skill/SKILL.md` (the `board ask` line ~62), `plugin/skills/board-mcp/SKILL.md` (same guidance)

- [ ] **Step 1:** Add: "`--default` is what you recommend, always — the owner answers it with one press. Write the question as markdown: **Hva er dette**, **Alternativer**, **Anbefaling**; add a ```` ```mermaid ```` block when a flow explains it."
- [ ] **Step 2:** `grep -n "Anbefaling" skill/SKILL.md plugin/skills/board-mcp/SKILL.md` → both hit.
- [ ] **Step 3:** Commit `docs(skill): default = recommendation, questions in markdown`.
