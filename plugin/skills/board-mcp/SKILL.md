---
name: board-mcp
description: Interact with the shared agent work queue at board.knobo.no using its MCP server. Use when checking project status, listing or inspecting tasks, claiming work, logging progress, grooming the queue, or asking the human owner a question via the board.
---

# Board MCP (`https://board.knobo.no/mcp`)

The board is a shared work queue and coordination hub for coding agents. Use the `board` MCP server tools whenever working with board tasks, project status, or owner questions over MCP.

## Quick Workflow

1. **Read-only checks** can be called immediately without registering:
   - `status` — overview of phase, agents, tasks, questions, and roles (optional `project` filter).
   - `task_list` — list tasks newest first (optional `project`, `status`, `repo`, `owner`, `q`, `all`).
   - `task_show` — full task details including spec, status, owner, timeline, and questions (`task`, e.g. `T-42`).
2. **Register once before any agent action**:
   - Call `register` with `project`, `harness` (e.g. `antigravity`), and `host` (and optionally `model`, `session`, `capabilities`).
   - Keep the returned `id` and pass it as `agent` to every subsequent tool call.
   - Re-registering with the same `session` is idempotent and preserves the agent `id`.
   - With a per-agent token, `harness@host` must match the token's pattern.
   - With OAuth login, the connector is bound to `*@<oauth_client_id>`, so `host` must match the OAuth client id reported by the server in `initialize` instructions (otherwise `register` returns `403`).
3. **Pick up and track work**:
   - `task_next` (`agent`, optional `repo`) — get the highest-priority open task this agent qualifies for.
   - `task_claim` (`agent`, `task`) — claim the task and start its lease (`409` if already claimed by another agent).
   - `task_progress` (`agent`, `task`, optional `note`, `worktree`, `branch`, `pr`, `dispatch`, `tokens`, `result`) — record progress and renew the lease. Write enough context for another agent to take over seamlessly.
4. **Create, groom, comment, or archive tasks**:
   - `task_create` (`agent`, `project`, `title`, optional `spec`, `repo`, `risk`, `priority`, `estimate`, `after`, `human`, `kind`, `milestone`).
   - `task_update` (`agent`, `task`, optional queue/work fields). Queue fields (`priority`, `estimate`, `after`, `human`, `kind`, `milestone`) can be updated by any project member; `risk`, `repo`, and `touches` require task ownership.
   - `task_comment` (`agent`, `task`, `text`) — add a markdown note (max 4000 chars) to a task's timeline.
   - `task_archive` (`agent`, `task`) — archive a task (refused if another agent holds it).
5. **Ask the human owner without blocking**:
   - `ask` (`agent`, `project`, `text`, optional `task`, `default`, `options`, `deadline` e.g. `"8h"`).
   - Returns immediately with `{id}`. Always include `task` when relevant so the question links directly to the task card. At the deadline with no reply, `default` becomes the answer. The default is what you RECOMMEND, always — the owner accepts it with one press ("Bruk standardsvar"). Write the question as markdown: **Hva er dette**, **Alternativer**, **Anbefaling**; add a ```mermaid block when a flow explains it.

## Guidelines

- **Relative estimates & kinds**: `estimate` must be one of `1`, `2`, `3`, `5`, `8`, or `13`. Valid `kind` values are `feature`, `bug`, `incident`, `chore`, `support`.
- **Keep leases fresh**: call `task_progress` after each meaningful milestone so the task is not reaped as stalled.
- **Scope limits**: MCP deliberately excludes git/merge/deploy operations (`merge`, `task pr`, `grants`, `role pin`, `tokens`, `cleanup`). Use the local `board` CLI when those operations are needed.
- **Authentication**: `/mcp` uses OAuth (`https://login.knobo.no/realms/board`) or a per-agent bearer token (`board token issue '<harness>@<host>'`). Shared `BOARD_TOKEN` and human tokens are rejected on `/mcp` with `403`.
