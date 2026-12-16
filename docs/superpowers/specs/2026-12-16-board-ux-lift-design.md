# Board UX lift: a focus page for one project

Date: 2026-12-16 · Status: approach and scope approved by Knut in conversation; calls marked *(Claude's call)* await his check

## Why

Knut finds `/status` heavy and hard to get an overview of, to the point of nearly
giving up on it. The artifact "Nextivo: dine beslutninger og oppgaver" works much
better, because each item has been thought through for him: what it is, the options,
a recommendation and a ready answer. Its weakness is that he has to copy every answer
and paste it into the board himself.

The goal is a board where Knut, in a few minutes:

1. **clears the blockers** so the agents can keep working (most important),
2. sees **which agents are working on what**, and gives them merge/deploy quickly,
3. presses **"Bruk standardsvar"** on his own decisions,
4. **reads the decisions** as markdown with mermaid diagrams, and decides,
5. sees **which decisions and tasks belong to which milestone**, and which tasks to take
   based on priority,
6. **turns priorities up and down**,

all for **one project in one workspace at a time**.

## Goals

- A new focus page per project, in the order above.
- Two arrangements of the same page, A (one column) and B (three fields), with a toggle.
  Knut tests them over time and picks one later.
- One "Bruk standardsvar" button wherever an open question with a default answer appears.
- Mermaid rendered on question and task pages.
- A visual direction that looks *astonishing*, not only tidy, chosen by Knut from 2–3
  directions made with /impeccable. This is **a separate, second piece of work** (see
  Visual direction) and does not hold the focus page back *(Claude's call)*.

## Non-goals

- No "Godta anbefalingen" button and no new `recommended` field. **Decided:** agents
  always set `default_answer` to what they recommend, so one button is enough. The
  `/next` skill and the question-writing guidance must say so.
- No new data model for milestones. The `tasks.milestone` text column and `milestones()`
  are enough. Questions belong to a milestone through their task.
- No changes to the agent API or to the gate/merge rules.
- `/status` keeps its layout in this work. Only the header link changes (see below). It
  gets the new look in the second piece of work, with every other page.

## Anti-goals (a failure even if it works)

- A page where Knut still has to scroll past agents and history to find what blocks them.
- An answer button that answers something other than what the card shows.
- Mermaid or any script loaded from a CDN, or the CSP loosened beyond `script-src 'self'`
  plus the existing hashes.
- Two separate HTML renderings for A and B that drift apart.

## Constraints

- `board.py` is stdlib-only Python. CSS is built by `ui/build.sh` (Tailwind + daisyUI) and
  checked in as `board.css`.
- CSP today: `default-src 'none'; style-src 'self' 'unsafe-inline'; script-src <THEME_SHA>
  <FOCUS_SHA>; form-action 'self'`. Inline scripts go in with a hash, as `THEME_JS`/`FOCUS_JS` do.
- Only the human token may answer, give grants or change priority. Agent token pages
  show the same page read-only (`whoami()` already flags this).
- Works on a phone. B collapses to A below the breakpoint.
- `ui/verify.sh` (fails on horizontal scroll and console errors) and `conformance.sh` must pass.

## Approaches considered

1. **One page, two CSS arrangements (chosen).** The server renders the same sections in
   the same order; a class on `<body>` (`lay-a` / `lay-b`) set by a hashed inline script from
   `localStorage`, like the theme toggle, decides between a single column and a three-column
   grid (milestones left, work middle, agents right). Cheapest, and A and B can never drift
   apart in content.
2. Two server-rendered pages (`/focus` and `/focus?lay=b`). Each could be tuned freely, but
   it means two renderings to keep in step, which is the anti-goal above.
3. Restyle `/status` in place. Less new code, but `/status` shows all projects at once, and
   that is the source of the overview problem. Rejected.

## Design

### Route and header

- New page **`/p/<project>`** (query: `ws`, `m` = milestone filter). It is the entry for a
  project. The project names on `/status` lead here.
- The `board` link in `head()` keeps its href `/status`; a tiny addition to the hashed
  inline script rewrites it to `/p/<last project>` from `localStorage` (set on each `/p`
  visit). With only one project in the workspace the server links straight to `/p/<it>`.
  No `head()` signature change *(Claude's call)*.
- The header shows a workspace picker (from `ws_nav()`), a project picker (projects in
  this workspace), a milestone picker, the layout toggle A/B, the theme toggle and `whoami`.
- A count in the header: "N agenter blokkert".

### Sections, in this order (A: top to bottom; B: middle field except where noted)

1. **Blokkerer agenter.** Everything an agent is waiting on Knut for, each with its action inline:
   - open questions (`status='open'`) whose task an agent holds or is blocked on: a
     **Bruk standardsvar: «…»** button when `default_answer` is set, plus "Åpne";
   - grant requests (the questions/notes that ask for merge/deploy, as Q-350 does): **Gi
     <grant>** / **Nei**, which use the existing grant route;
   - human tasks that others are `after` on: "låser opp N" and a **Gjort** button (the
     existing `/t/<id>/done`);
   - tasks blocked with a note matching `NEEDS_HUMAN`.
   Sorted by how many tasks they unblock, then priority.
2. **Agenter som jobber** (B: right field). Live agents in this project: id, task id and
   title, the task's status and whether the agent is alive or stale (phase is per project,
   not per agent) *(Claude's call)*, "venter på Q-…" when blocked, and the grant chips
   (`grant_chips` code around `board.py:4095`), one press to give or take back.
3. **Dine beslutninger og oppgaver.** Every other open or `defaulted` question in the
   project (no task, or a task no agent holds) first, each with **Bruk standardsvar** and
   "Åpne"; then `yours(p)`. *(Claude's call: the focus page must hold all of Knut's
   decisions, not only those blocking an agent right now.)* Tasks sorted by priority, with **▲ / ▼** buttons that POST
   priority ±5 (clamped 0–100) and return to the same place on the page. The milestone
   chip on each row. The top 10 shown; the rest in a `<details>` titled "senere (N)".
4. **Milepæler** (B: left field). `milestones()` per milestone: progress bar, tasks
   closed/total, and the number of open decisions (questions whose task is in it); that
   number, clicked, filters to them.
   Clicking one sets `?m=`, which filters sections 1 and 3 to that milestone. "Alle" and
   "uten milepæl" as entries too.

The layout toggle stores `lay` in `localStorage` (key analogous to the theme key) and
sets the body class before first paint (hashed inline script, like `THEME_JS`).

### "Bruk standardsvar"

A form on the question card, the `/q/<id>` page and the focus page that POSTs the default
answer to the existing answer route (`/q/<id>/answer`). The server takes the answer from
`questions.default_answer` itself and ignores any text field. The button shows what will be
answered, so the "answers something other than what it shows" anti-goal cannot happen. It
counts as Knut's explicit answer (`answered_by` = the human), not as `defaulted`.

### Markdown and mermaid

- Question and task text already goes through `md()`. Fenced ```` ```mermaid ```` blocks
  render as `<pre class="mermaid">` with the source escaped.
- `mermaid.min.js` is vendored (pinned version, sha256 noted in the repo), served by the
  board from `/static/mermaid.min.js` with a long cache header. The CSP gets `'self'` in
  `script-src` on pages that contain a mermaid block (or always: the builder's call). It is
  initialized by a small hashed inline script with `securityLevel: 'strict'` and the theme
  following the board's light/dark.
- The page reads fine without it: the source stays visible as a code block if the script fails.

### Visual direction

A second piece of work, after the focus page is in use: /impeccable produces 2–3 visual directions for the focus page
with real board data (colors, type, density). Knut picks one, possibly after living with
it. The pick goes into `ui/input.css` as the board's tokens, so `/t`, `/q` and `/status`
get it too, and `ui/verify.sh`/`ui/shots.sh` across every page are in scope there. The
focus page is built and merged on the current daisyUI theme first.

### Agent side

- The `/next` skill (`skill/`) and `board ask` guidance: "set `default` to what you
  recommend; write the question body as markdown with *Hva er dette*, *Alternativer*,
  *Anbefaling*; use a mermaid block when a flow explains it."

## Left to the builder

- The exact query for "blocks an agent" and how to recognize a grant request (an existing
  marker in the question, or a new `kind`); choose the smallest that works on today's data.
- Whether `/p/<project>` also replaces `/status?project=`.
- Whether `'self'` is always in `script-src` or only on pages with mermaid.
- Mermaid version, and where the vendored file lives.
- Tests: `conformance.sh` cases for the default-answer button (answers exactly
  `default_answer`, refused for the agent token) and priority ± (clamped, human only);
  `ui/verify.sh` and `ui/shots.sh` cover `/p/<project>` in A and B, light and dark, wide and phone.
