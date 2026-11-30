# Kanban orchestration conventions (board reads/writes routing)

Status: **in force since 2026-11-30**. Supersedes every earlier note that
suggested reading `~/.hermes/kanban.db` directly with the sqlite3 module.

## The 2026-11-30 bulk-UPDATE incident

An orchestrator session ran a raw Python sqlite `UPDATE` against
`~/.hermes/kanban.db` **without a WHERE clause** while marking one placeholder
card done. It hit **all 2,053 tasks**: every archived card flipped to `done`,
every result string was clobbered. Repair took several passes and ~71 result
strings were unrecoverable (the surviving evidence lives in PR comments and
gate logs only).

## The ban

**Raw python sqlite against `~/.hermes/kanban.db` is BANNED for orchestrator
sessions — reads AND writes — effective 2026-11-30.** The old "pragma +
one deliberate statement" escape hatch is retired. If the MCP write tool
refuses a transition, the refusal IS the board's state machine speaking:
route through the CLI verbs or a human instead.

## Routing

- **All board reads** go through the kanban MCP read tools:
  - `kanban_board_summary` — status counts, open cards, active runs (one call)
  - `kanban_query` — parameterised, allowlisted shapes over
    tasks/task_runs/task_events: `board_counts`, `by_id`, `by_status`,
    `by_assignee`, `by_text` (title/body substring — duplicate-successor
    guard), `recent_completed`, `events`, `runs`. The tool builds the SQL
    internally from typed parameters; no free-form SQL exists to mistype.
  - `kanban_runs` / `kanban_comments` / `kanban_session_progress` /
    `kanban_cron_list` for their specific surfaces.
- **All board writes** go through `kanban_update_status` (single-card, by
  exact id). Its guard stack, in order:
  1. affected-row preflight — the SELECT equivalent of the UPDATE's
     `WHERE id = :id` must match exactly one row; a broad predicate is
     refused with the count and ids (the incident's exact failure shape);
  2. transition validation against the board's manual move matrix (mirror of
     `hermes_cli.kanban_workflow.DEFAULT_WORKFLOW.manual`; archived is
     terminal except the explicit restore moves);
  3. live-claim fence — a task under a live host-local worker claim refuses
     all transitions unless `force=True` with a non-empty reason (the
     kernel's `LiveClaimError` fence);
  4. empty-result discipline — done transitions whose effective result is
     empty are refused unless overridden (`allow_empty_result=True` +
     non-empty reason);
  5. `completed_at` type discipline — written as a unix INT
     (`int(time.time())`), never TEXT (the 2026-11-24 web-board-500 class),
     re-read and type-checked inside the transaction before commit;
  6. rowcount fence — the UPDATE must affect exactly 1 row or the whole
     transaction rolls back;
  7. audit — every accepted write appends a `task_events` row
     (`kind='status'`, `actor='mcp'`, before/after status), so any damage is
     reconstructable from the event log.

Leaving `running` or archiving clears claim bookkeeping and closes any open
`task_run` as `reclaimed`, mirroring the kernel's archive/reclaim paths.

## Server home

The MCP server is versioned at `plugins/kanban/mcp_server.py` (moved here
2026-11-30 from the unversioned `/home/hermes/bin/kanban_mcp_server.py`,
which remains the deployed copy). Runtime venv: `/home/hermes/.hermes/mcp-kanban/venv`
(stdlib `sqlite3` only — keep the dependency set unchanged). The guard tests
live at `tests/plugins/test_kanban_mcp_writes.py` and pin the copied move
matrix against the kernel's table.
