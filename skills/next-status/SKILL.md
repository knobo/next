---
name: next-status
description: Short, read-only overview of the board for the person who runs it. Use on `/next-status`, and when asked "hvordan går det", "hva venter på meg", "status på køen". Shows queue by status, what waits on the owner (human tasks, open questions, blocked tasks with the command that unblocks them), what finished recently, and whether a stop rule is active. Changes nothing.
---

# /next-status

One screen, in the person's language, no changes. Do not claim, register or write anything.

## Collect (all read-only)

```sh
eval "$(board project detect)"
board status --md                       # agents and the board's own summary
board task list --status open --json
board task list --status blocked --json
board task list --status in_review --json
board task list --status done --json    # take the last 5 by id
board inbox
```

For each blocked task and each task with the `human` flag that is open, read `board task show <id> --json` and
pull out the note and any `--cmd` commands (they are ready to paste).

## Show

1. **Queue**: counts per status, and the next task `board task next` would give (do not claim it; read the open list).
2. **Waits on you**, most useful first: open questions from `board inbox` (with the default answer and deadline),
   human tasks (one line each, what only you can do), blocked tasks with the unblock command in a ```sh block.
3. **Running now**: tasks with an owner, how long ago the last progress was, and any agent shown as stale or dead.
4. **Done recently**: the last five, one line each.
5. **Stop rule**: `board status --me 2>/dev/null | jq -r .stop 2>/dev/null`; when that fails you are not registered, which is fine for a read-only look.

Keep the whole answer under about 30 lines. Commands the person should run go in fenced ```sh blocks, one step per block.
End with one sentence naming the single most valuable next thing the person can do.
