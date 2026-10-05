---
name: next-simplify
description: Analyse the board queue for duplicate or overlapping tasks and merge them into one. Use on `/next-simplify`, and when asked to "slå sammen like oppgaver", "rydd i køen", "finn duplikater" or "consolidate the queue". Runs the board's rule-based `board simplify` as a dry run, then finds semantic duplicates (different wording, same work), shows the proposed clusters, and merges only after the person says yes (or `apply` was given as the argument).
---

# /next-simplify

Find tasks that describe the same work and fold them into one, without losing a spec. The board already merges by fixed
rules (`board simplify`); this adds the judgement a rule cannot make: two tasks worded differently that need the same change.
Argument: empty or `apply`. Without `apply` you only propose.

You are the coordinator: **do not read every task spec into your own context.** A subagent reads and clusters; you
keep the result. Everything you did goes on the board, never only in the chat.

## 1. Rule-based pass (dry run)

```sh
eval "$(board project detect)"          # PROJECT ROOT ...
board simplify --json                   # dry run: groups the rules would merge
```

Keep `groups` for the report. Do not pass `--apply` yet.

## 2. Collect the candidates

```sh
SP="${TMPDIR:-/tmp}/next-simplify.$$"; mkdir -p "$SP"
board task list --status open --json > "$SP/open.json"
jq -r '.tasks | length' "$SP/open.json"       # how many
```

Candidates are open tasks only. Leave out, and never merge: tasks that are claimed or in progress by an agent,
tasks with the `human` flag (list them separately as "needs the owner"), and anything with a PR.
Fewer than 2 candidates: say so and stop.

## 3. Cluster (one read-only subagent)

Dispatch ONE subagent, `model: sonnet`, read-only (it must not run any `board` write command):

> Read `$SP/open.json`. For each task you need a closer look at, run `board task show <id> --json` (read only).
> Find clusters of tasks that are the same work: same repo, same intended change, one would be done by finishing the
> other. Do NOT cluster tasks that merely touch the same area, differ in repo, or have different risk. For each
> cluster return: `survivor` (the task with the better spec, else the lowest id), `absorbed` (the others), `reason`
> (one sentence quoting the overlap), `confidence` (high / medium / low), and `conflicts` (different `risk`,
> `--after` dependencies, milestones, or specs that each add something the other lacks). Return JSON only.

## 4. Present, then decide

Show a table: cluster, survivor, absorbed, reason, confidence, conflicts. Add the rule-based groups from step 1 and the
"needs the owner" list. Apply a cluster only when all hold: confidence `high`, no conflicts, same repo. Everything else
stays a proposal the person decides.

Without `apply`: stop here and ask which clusters to merge (`board ask --default "none"` if the loop is unattended).

## 5. Apply (only on yes or `apply`)

Per cluster, in this order, so nothing is lost if you stop halfway:

```sh
# 1. put what the absorbed task knew onto the survivor
board task progress <survivor> "ABSORBS <absorbed>: <what its spec added that the survivor lacked>"
# 2. repoint tasks that waited on an absorbed task
board task patch <dependent> --after <survivor>[,<its other deps>]
# 3. close the absorbed task, pointing at the survivor
board task progress <absorbed> "MERGED INTO <survivor>"
board task archive <absorbed> "duplicate of <survivor>"
```

If the survivor's `risk` is lower than an absorbed one's, raise it: `board task patch <survivor> --risk <higher>`.
Never lower risk. Then `board simplify --apply` for the rule-based groups, but only if the person approved those too.

## 6. Report

One block: clusters merged (ids), proposals left open, the owner list, queue size before and after
(`board task list --status open --json | jq '.tasks|length'`). Remove `$SP`.
Tell the person it is safe to `/clear`: everything is on the board.

## Rules

- Never merge across repos, never merge a task someone is working on, never touch `human` flags.
- Never archive before the survivor note is written.
- When unsure, propose; do not merge.
