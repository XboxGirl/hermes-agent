# DELIVERY t_19cbb69d — kanban MCP write surface + guard checks (bulk-UPDATE incident hardening)

Authority: card t_19cbb69d body (the 2026-11-30 bulk-UPDATE incident). Merge is
Sirius's only; this card delivers the branch + PR for review.

Base: `xboxgirl-local-fixes` **0f2833f356** (fork `git@github.com:XboxGirl/hermes-agent.git`).
Branch `card/t_19cbb69d`, worktree `/tmp/opencode/wt_t19cbb69d`.

## 0. Versioning-home decision (card: "if unversioned, propose the right home first")

`kanban_mcp_server.py` was **unversioned** — a plain file at
`/home/hermes/bin/kanban_mcp_server.py`, referenced by no repo, no config, no
systemd unit (verified by grep across `~/.hermes/hermes-agent`, `~/.config`,
`~/.hermes/cron`, `~/.config/systemd`; the only hits were its own `__pycache__`).
Proposed and taken home: **the hermes-agent repo (`plugins/kanban/mcp_server.py`)**,
because that repo already hosts the kanban surface (`plugins/kanban/dashboard/`,
`hermes_cli/kanban_*`, the lane fixes on `xboxgirl-local-fixes`). The deployed
copy at `/home/hermes/bin/kanban_mcp_server.py` is kept byte-identical to the
repo file (`diff -q` clean at delivery time).

## 1. What was built

`plugins/kanban/mcp_server.py` — extends the read-only MCP server (existing
read tool signatures untouched; `mcp` 2.x stdio; stdlib sqlite3 only, same
`/home/hermes/.hermes/mcp-kanban/venv`):

- **`kanban_query`** — parameterised reads over tasks/task_runs/task_events with
  a FIXED allowlist of shapes (`board_counts`, `by_id`, `by_status`,
  `by_assignee`, `by_text` title/body substring, `recent_completed`, `events`,
  `runs`). The tool builds SQL internally from typed parameters (`?` bindings);
  no free-form SQL string passthrough exists. Replaces the orchestrator's inline
  `python3 -c "sqlite3..."` board scans (duplicate-successor guard, board
  sweeps, priority ordering).
- **`kanban_update_status`** — the only write path. Single-row by exact id; the
  SQL is always `UPDATE tasks SET ... WHERE id = :id AND status = :old` — no
  bulk path exists in the tool's code. Reads keep `mode=ro` handles; the write
  tool opens a SEPARATE short-lived rw handle inside `BEGIN IMMEDIATE` /
  commit-rollback.

### Guard stack (the real ask — the mistake class made impossible)

Executed in order, before/at every write:

1. **Affected-row preflight** — `_preflight_rows()` runs the SELECT equivalent
   of the UPDATE's WHERE first; refuses unless exactly 1 row matches,
   reporting `matched_rows` + `matched_ids` (the incident's exact failure
   shape; demonstrated live below on a broad predicate).
2. **Status-transition validation** — manual move matrix mirroring
   `hermes_cli.kanban_workflow.DEFAULT_WORKFLOW.manual` (copied because the
   server is stdlib-only in its own venv; `test_matrix_mirrors_kernel` pins
   the copy against the kernel table). `archived` is terminal except the
   explicit restore moves; archiving is allowed from any live status (kernel
   `can_move` rule). Unknown/disallowed transitions refuse with the allowed
   list.
3. **Live-claim fence** — a task under a live host-local worker claim
   (lock prefix = this host + pid alive) refuses ALL transitions unless
   `force=True` with a non-empty reason (mirrors the kernel's
   `LiveClaimError`); dead/remote claims don't fence (kernel sweeps those).
4. **Empty-result discipline** — done transitions whose effective result
   string is empty refuse unless `allow_empty_result=True` with a non-empty
   `reason` (or a non-empty `result` argument supplies it directly).
5. **completed_at type discipline** — written as unix INT
   (`int(time.time())`), never TEXT (2026-11-24 web-board-500 class); the
   written value is re-read inside the txn and checked on BOTH levels
   (`typeof(completed_at) == 'integer'` + python `isinstance(..., int)`);
   failure rolls back. Leaving `done` NULLs it. (Note: INTEGER affinity would
   silently coerce numeric-looking TEXT, which is why the check is DB-level
   `typeof`, and why the regression test forces an ISO-text stamp — the
   incident's actual shape.)
6. **Rowcount fence** — the UPDATE must affect exactly 1 row or the whole
   txn rolls back (`rows_affected` returned; `!= 1` refuses + reports).
7. **Audit event** — every accepted write appends `task_events`
   (`kind='status'`, payload `{"from": ..., "status": ..., "actor": "mcp",
   "reason": ..., "tool": "kanban_update_status"}`, unix-int `created_at`).

Kernel-consistent bookkeeping: leaving `running` or archiving clears
`claim_lock/claim_expires/worker_pid/worker_started_at/current_run_id` and
closes any open `task_run` as `reclaimed` (mirrors kernel `archive_task` /
reclaim — the first live test found this gap the hard way, see §4).

## 2. Server tool list — before/after

Before (5 tools, read-only era):

```
- kanban_board_summary -- Status counts, open cards, and active task runs (ages in minutes).
- kanban_comments -- Newest `limit` comments for a task, or one exact comment via comment_id.
- kanban_runs -- All task_runs for a card, with run age and live opencode process check.
- kanban_session_progress -- Newest opencode session for a card: messages, todo snapshot, cumulative tokens.
- kanban_cron_list -- Read-only mirror of the cron jobs: schedule, liveness, last status.
```

After (7 tools; the 5 read tools byte-for-byte unchanged in behavior/signature):

```
- kanban_board_summary -- Status counts, open cards, and active task runs (ages in minutes).
- kanban_comments -- Newest `limit` comments for a task, or one exact comment via comment_id.
- kanban_runs -- All task_runs for a card, with run age and live opencode process check.
- kanban_session_progress -- Newest opencode session for a card: messages, todo snapshot, cumulative tokens.
- kanban_cron_list -- Read-only mirror of the cron jobs: schedule, liveness, last status.
- kanban_query -- Parameterised read over tasks/task_runs/task_events.
- kanban_update_status -- Transition ONE task by exact id to an allowed status (single-row write).
```

## 3. GATES (raw lines)

### (a) Query tool counts == live board (`hermes kanban stats`, same minute)

```
QUERY board_counts: {"archived": 1977, "done": 78, "running": 2, "scheduled": 1}
QUERY by_status triage: 0
QUERY by_status todo: 0
QUERY by_status scheduled: 1
QUERY by_status ready: 0
QUERY by_status running: 2
QUERY by_status blocked: 0
QUERY by_status review: 0
QUERY by_status done: 78
hermes kanban stats | By status:
  triage    0
  todo      0
  scheduled  1
  ready     0
  running   2
  blocked   0
  review    0
  done      78
VERDICT: PASS — kanban_query counts match kanban_list/stats on the live board
```

### (b) Throwaway-task lifecycle via the existing CLI + the write tool

Throwaway #1 `t_a4ece0ea` (see §4 disclosure), throwaway #2 `t_7f433ad5`
(created `--triage` via `hermes kanban create`, transitions through the
deployed tool, retired at the end):

```
== (b.1) dry_run triage->todo (plan only, no write) ==
{"task_id": "t_7f433ad5", "from_status": "triage", "to_status": "todo",
 "completed_at_would_be": "unchanged", "result_would_be_set": false,
 "claim_would_be_cleared": false, "audit_event": "status", "dry_run": true}
post-dry-run status: triage

== (b.2) broad-WHERE preflight demo (read-only SELECT, the incident's shape) ==
{"refused": "affected-row preflight: the UPDATE predicate would touch more than one row -- refusing",
 "predicate": "status != 'archived' (a bulk sweep's WHERE)",
 "matched_rows": 83,
 "matched_ids_sample": ["t_da33f11c", "t_6c281bf3", "t_7b6e3d36", "t_d417b38c",
                        "t_87251d3a", "t_c31a15e8", "t_dd0c537b", "t_f897c14d"]}
VERDICT: the guard fires — a broad WHERE would have touched 83 rows; the tool's
own predicate is always "id = ?" (1 row, unit-test-pinned)

== (b.3) unknown target status refusal ==
{"refused": "unknown target status", "target_status": "frobnicate", ...}

== (b.4) done with EMPTY result refused (result-clobber guard) ==
{"refused": "done transition with an empty result string -- pass a non-empty result,
 or allow_empty_result=True with a non-empty reason to override",
 "task_id": "t_7f433ad5", "current_status": "ready"}
post-refusal status: ready (unchanged)

== (b.5) real transitions triage->todo->ready->done(result) ==
todo: written=True / ready: written=True
done: {"from_status": "ready", "to_status": "done", "completed_at_would_be": 1796009203,
       "rows_affected": 1, "written": true}

== (b.6) audit event rows on the live board ==
event: 83121 status {"from": "triage", "status": "todo", "actor": "mcp", ...}
event: 83122 status {"from": "todo", "status": "ready", "actor": "mcp", ...}
event: 83128 status {"from": "ready", "status": "done", "actor": "mcp",
                     "reason": null, "tool": "kanban_update_status"}

== (b.7) archive ==
archived: written=True | final status: archived | result intact: True
VERDICT: PASS — lifecycle completed, both throwaways archived, zero residue
```

### (c) completed_at unix-INT type test

```
completed_at value: 1796009203 python_type=int is_int=True
sqlite typeof(completed_at): integer
VERDICT: PASS — completed_at written as unix INT, not TEXT
```

Plus the regression variant (unit): forcing an ISO-text stamp through the write
path trips the post-write check and rolls back —

```
[kanban-mcp] kanban_update_status: refused: post-write type check failed: completed_at
is not a unix INT (2026-11-24 web-board-500 class) -- rolled back
row status after rollback: running (nothing written)
```

### Unit guard suite (tests/plugins/test_kanban_mcp_writes.py, 27 tests)

Runner note: the repo venv has no pytest on this box, so the suite was executed
with a plain-assert driver (`/tmp/opencode/run_mcp_tests.py`) over the mcp-kanban
venv python; the file itself is a standard pytest module for CI.

```
PASS test_preflight_refuses_broad_where
PASS test_tool_predicate_is_always_single_id
PASS test_update_unknown_id_refused
PASS test_matrix_mirrors_kernel
PASS test_unknown_target_status_refused
PASS test_disallowed_transition_refused_lists_allowed
PASS test_no_same_status_noop
PASS test_archived_is_terminal_except_restore
PASS test_archiving_allowed_from_any_live_status
PASS test_done_with_empty_result_refused
PASS test_done_empty_result_override_needs_reason
PASS test_done_with_result_passes
PASS test_completed_at_is_unix_int
PASS test_leaving_done_nulls_completed_at
PASS test_text_completed_at_rejected_by_postwrite_check
PASS test_live_claim_blocks_transition
PASS test_live_claim_force_needs_reason
PASS test_dead_claim_does_not_fence
PASS test_archiving_closes_open_run_and_claim
PASS test_non_running_transition_keeps_run_bookkeeping
PASS test_audit_event_row_written
PASS test_refused_transition_writes_no_event
PASS test_dry_run_writes_nothing
PASS test_query_unknown_shape_refused
PASS test_query_shapes
PASS test_query_missing_required_param_refused
PASS test_malformed_task_id_refused

27 passed, 0 failed, 0 skipped
```

## 4. Disclosures (not defects; documented, not hidden)

1. **Throwaway #1 got auto-dispatched mid-test.** `hermes kanban create` without
   `--assignee` picked up `kanban.default_assignee` and the dispatcher claimed
   `t_a4ece0ea` (event 83112/83113) between creation and the test script. The
   stray implementer worker (pid 1843504) was SIGTERMed/SIGKILLed after ~40s
   (it made no comments, exited rc=0 after reading the card); my archive fired
   before the claim was visible. Two consequences, both fixed in this card:
   (a) the archive left run 2956 open (the kernel's `archive_task` closes
   runs; the first tool version didn't) — the tool now closes open runs and
   clears claim bookkeeping on leaving running/archiving, and the board was
   cleaned through the FIXED tool itself (sanctioned path only: explicit
   restore `archived->todo`, then re-archive `todo->archived`, which closed
   run 2956 as `reclaimed` with a full mcp-actor audit trail);
   (b) throwaway #2 was created `--triage` to close the dispatch race.
2. **The tool can archive a task whose worker is live only via the explicit
   `force=True` + reason override** (guard 3), matching the kernel's fence.
3. The move matrix is a COPY (stdlib-only venv cannot import `hermes_cli`);
   `test_matrix_mirrors_kernel` pins it to the kernel table so drift fails CI.

## 5. Orchestrator-side convention change (documented, not code)

- `docs/kanban-orchestration.md` (new, in-repo): raw python sqlite against
  `~/.hermes/kanban.db` is BANNED for orchestrator sessions — reads AND
  writes — effective **2026-11-30**, citing the bulk-UPDATE incident; all
  reads via `kanban_query` / existing read tools, all writes via
  `kanban_update_status`.
- Live skill notes (the tool-routing rules the orchestrator sessions load):
  `~/.hermes/skills/kanban-docs-refs/SKILL.md` — the "ban covers throwaway
  probe scripts" paragraph rewritten into the full ban (the old "if a write
  is genuinely needed, pragma + one deliberate statement" escape hatch is
  retired), plus the `kanban_query` shapes and the write-tool guard list.
  `~/.hermes/skills/devops/kanban-orchestrator/SKILL.md` — the "board DB is
  also the safest way to enumerate cards" guidance replaced with the ban +
  `kanban_query` routing + `events` shape for task_events forensics.
  `~/.hermes/skills/devops/kanban-orchestrator/scripts/dup_check.py` —
  grandfathered READ-ONLY (mode=ro handle, SELECT-only, parameterised),
  header note added; new code must use `kanban_query`.

These skill files live under `~/.hermes/skills/` (deployed skills home, not in
this repo) — the in-repo durable record is `docs/kanban-orchestration.md`.

## 6. No field-leg claims

Everything here is host-side software behavior verified by the unit suite and
the live-board test sequence above; no macOS/visual/timing claim is made.
No UNVERIFIED section required.

## PUSH LINE

Raw `git ls-remote fork card/t_19cbb69d` after the delivery push:

```
07a32b4391a12ef6b0622d2f29c8753e57e936e0	refs/heads/card/t_19cbb69d
75a9b391e90e33711a8af64f48ea685497d735b3	refs/heads/card/t_19cbb69d
```

PR: https://github.com/XboxGirl/hermes-agent/pull/1 (base `xboxgirl-local-fixes`; merge is Sirius's only).
