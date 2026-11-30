# -*- coding: utf-8 -*-
"""Kanban MCP server (stdio): read-only forensic reads + guarded single-card writes.

Read tools: kanban_board_summary, kanban_comments, kanban_runs,
kanban_session_progress, kanban_cron_list, kanban_query.
Write tool: kanban_update_status (the ONLY write path; every other tool opens
mode=ro handles).

Guard model (motivated by the 2026-11-30 bulk-UPDATE incident, where one raw
sqlite UPDATE without a WHERE clause hit all 2,053 tasks):

- kanban_query never accepts a SQL string: the tool builds SQL internally from
  typed parameters against a fixed allowlist of query shapes.
- kanban_update_status always emits ``UPDATE tasks SET ... WHERE id = :id`` --
  there is no code path that can produce a bulk update. Before executing, an
  affected-row preflight runs the equivalent SELECT and refuses unless exactly
  one row matches (refusal reports the count and the ids). After executing,
  ``rowcount != 1`` rolls the transaction back.
- Transitions are validated against the board's manual move matrix (mirror of
  ``hermes_cli.kanban_workflow.DEFAULT_WORKFLOW.manual``; this server runs
  stdlib-only in its own venv, so the matrix is copied, not imported).
- completed_at discipline: a write that touches completed_at stores a unix INT
  (``int(time.time())``) -- never TEXT (the 2026-11-24 web-board-500 class) --
  and the written value is type-checked by re-reading the row inside the
  transaction before commit.
- done transitions refuse an empty result string unless the caller passes an
  explicit override flag plus a reason.
- Every accepted write appends a task_events row (kind='status',
  actor='mcp', before/after status) so damage is reconstructable.

Rules carried over from the read-only era: sqlite handles use mode=ro URIs for
reads (the write tool opens a separate short-lived handle inside its own
transaction); every tool returns a readable JSON error string instead of a
traceback; logging goes to stderr only (stdout is the MCP protocol channel);
all SQL is static with parameterized ? bindings (no string-formatted SQL).
"""

from __future__ import annotations

import json
import re
import os
import sqlite3
import sys
import time
from datetime import datetime, timezone
from typing import Any, Optional

from mcp.server.mcpserver import MCPServer  # mcp 2.x: FastMCP -> MCPServer

KANBAN_DB = "/home/hermes/.hermes/kanban.db"
OPENCODE_DIR = "/home/hermes/.hermes/opencode-data"
CRON_JOBS = "/home/hermes/.hermes/cron/jobs.json"
OPEN_STATUSES = ("running", "ready", "todo", "blocked", "triage", "review")

# Manual move matrix -- byte-mirror of hermes_cli.kanban_workflow's
# DEFAULT_WORKFLOW.manual at the time this server shipped. ``archived`` is
# terminal except the explicit restore moves listed here. If the kernel's
# matrix changes, update both places (the repo test suite pins this copy
# against the kernel table).
STATUS_TRANSITIONS: dict[str, frozenset[str]] = {
    "triage": frozenset({"todo", "ready"}),
    "todo": frozenset({"triage", "scheduled", "ready"}),
    "scheduled": frozenset({"triage", "todo", "ready"}),
    "ready": frozenset({"triage", "todo", "scheduled", "blocked", "review", "done"}),
    "running": frozenset({"triage", "todo", "scheduled", "ready", "blocked", "review", "done"}),
    "blocked": frozenset({"triage", "todo", "scheduled", "ready", "done"}),
    "review": frozenset({"triage", "todo", "ready", "done"}),
    "done": frozenset({"triage", "todo", "ready"}),
    "archived": frozenset({"triage", "todo", "ready"}),  # explicit unarchive only
}
VALID_STATUSES = frozenset(STATUS_TRANSITIONS)

# kanban_query allowlist: fixed SELECT templates; the tool never interpolates
# caller text into SQL (values only, via ? bindings).
_QUERY_SHAPES: dict[str, dict[str, Any]] = {
    "board_counts": {"sql": "select status, count(*) as n from tasks group by status"},
    "by_id": {"sql": "select * from tasks where id = ?", "requires": ("task_id",)},
    "by_status": {
        "sql": ("select id, title, status, assignee, priority, created_at, completed_at, "
                "current_run_id, result from tasks where status = ? "
                "order by priority desc, created_at desc limit ?"),
        "requires": ("status",)},
    "by_assignee": {
        "sql": ("select id, title, status, assignee, priority, created_at, completed_at, "
                "current_run_id from tasks where assignee = ? and status != 'archived' "
                "order by priority desc, created_at desc limit ?"),
        "requires": ("assignee",)},
    "by_text": {
        "sql": ("select id, title, status, assignee, priority, created_at "
                "from tasks where (title like ? escape '\\' or body like ? escape '\\') "
                "and status != 'archived' order by priority desc, created_at desc limit ?"),
        "requires": ("text",)},
    "recent_completed": {
        "sql": ("select id, title, status, assignee, completed_at, result from tasks "
                "where completed_at is not null order by completed_at desc limit ?")},
    "events": {"sql": ("select id, kind, payload, created_at from task_events "
                       "where task_id = ? order by id desc limit ?"),
               "requires": ("task_id",)},
    "runs": {"sql": ("select id, profile, step_key, status, started_at, ended_at, "
                     "outcome, error from task_runs where task_id = ? "
                     "order by started_at desc limit ?"),
             "requires": ("task_id",)},
}

mcp = MCPServer(name="kanban",
                instructions="Kanban/opencode forensic reads + guarded single-card status writes.")


def _log(msg: str) -> None:
    print(f"[kanban-mcp] {msg}", file=sys.stderr)


def _ro_connect(path: str) -> sqlite3.Connection:
    """Open a strict read-only sqlite handle (never creates, never writes)."""
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    return con


def _rw_connect(path: str) -> sqlite3.Connection:
    """Short-lived read-write handle for the write tool only.

    Busy timeout because the dispatcher and lanes hold write txns on this DB.
    """
    con = sqlite3.connect(path, timeout=10.0)
    con.row_factory = sqlite3.Row
    con.execute("pragma busy_timeout = 10000")
    return con


def _json(obj: Any) -> str:
    return json.dumps(obj, indent=2, ensure_ascii=False, default=str)


def _fail(tool: str, exc: Exception) -> str:
    _log(f"{tool}: {exc}")
    return _json({"error": f"{tool}: {exc}"})


def _refuse(tool: str, detail: dict) -> str:
    _log(f"{tool}: refused: {detail.get('refused')}")
    return _json(detail)


def _ts(value: Any) -> str:
    """Best-effort human timestamp for epoch (s or ms)/ISO values in the DBs."""
    if value is None:
        return "n/a"
    if isinstance(value, (int, float)):
        if value > 1e11:  # epoch milliseconds (opencode stores ms)
            value = value / 1000.0
        return datetime.fromtimestamp(value, tz=timezone.utc).isoformat()
    return str(value)


def _age_minutes(value: Any) -> float | None:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        if value > 1e11:
            value = value / 1000.0
        return round((time.time() - value) / 60.0, 1)
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return round((datetime.now(timezone.utc) - dt).total_seconds() / 60.0, 1)
    except ValueError:
        return None


def _live_opencode_process(task_id: str) -> bool:
    """True if an `opencode ...` process mentions this task. Pure /proc scan
    (pgrep -f would match the shell that spawned this server: false positive)."""
    my_pid = str(os.getpid())
    for pid_dir in os.listdir("/proc"):
        if not pid_dir.isdigit() or pid_dir == my_pid:
            continue
        try:
            with open(f"/proc/{pid_dir}/cmdline", "rb") as fh:
                args = fh.read().split(b"\0")
        except OSError:
            continue
        argv = [a.decode("utf-8", "replace") for a in args if a]
        exe = os.path.basename(argv[0]) if argv else ""
        if exe.startswith("opencode") and task_id in " ".join(argv):
            return True
    return False


@mcp.tool()
def kanban_board_summary() -> str:
    """Status counts, open cards, and active task runs (ages in minutes)."""
    try:
        con = _ro_connect(KANBAN_DB)
        try:
            counts = {row["status"]: row["n"] for row in con.execute(
                "select status, count(*) as n from tasks group by status")}
            open_cards = [
                {"id": r["id"], "status": r["status"], "assignee": r["assignee"],
                 "current_run_id": r["current_run_id"], "title": (r["title"] or "")[:60]}
                for r in con.execute(
                    "select id, status, assignee, current_run_id, title from tasks "
                    "where status in (?,?,?,?,?,?) "
                    "order by case status when 'running' then 0 else 1 end, "
                    "priority desc, created_at desc", OPEN_STATUSES)]
            active_runs = [
                {"run_id": r["id"], "task_id": r["task_id"], "profile": r["profile"],
                 "status": r["status"], "started_at": _ts(r["started_at"]),
                 "age_minutes": _age_minutes(r["started_at"])}
                for r in con.execute(
                    "select id, task_id, profile, status, started_at from task_runs "
                    "where ended_at is null order by started_at desc")]
        finally:
            con.close()
        return _json({"status_counts": counts, "open_cards": open_cards,
                      "active_runs": active_runs})
    except sqlite3.Error as exc:
        return _fail("kanban_board_summary", exc)


@mcp.tool()
def kanban_comments(task_id: str, limit: int = 5,
                    comment_id: Optional[int] = None) -> str:
    """Newest `limit` comments for a task, or one exact comment via comment_id."""
    try:
        con = _ro_connect(KANBAN_DB)
        try:
            if comment_id is not None:
                rows = con.execute(
                    "select id, task_id, author, body, created_at from task_comments "
                    "where id = ? and task_id = ?", (comment_id, task_id)).fetchall()
            else:
                cap = max(1, min(int(limit), 50))
                rows = con.execute(
                    "select id, task_id, author, body, created_at from task_comments "
                    "where task_id = ? order by created_at desc, id desc limit ?",
                    (task_id, cap)).fetchall()
        finally:
            con.close()
        out = [{"id": r["id"], "created_at": _ts(r["created_at"]),
                "author": r["author"], "body": (r["body"] or "")[:2000]}
               for r in rows]
        return _json(out)
    except sqlite3.Error as exc:
        return _fail("kanban_comments", exc)


@mcp.tool()
def kanban_runs(task_id: str) -> str:
    """All task_runs for a card, with run age and live opencode process check."""
    try:
        con = _ro_connect(KANBAN_DB)
        try:
            rows = con.execute(
                "select id, profile, step_key, status, started_at, ended_at, outcome, "
                "error from task_runs where task_id = ? order by started_at desc",
                (task_id,)).fetchall()
        finally:
            con.close()
    except sqlite3.Error as exc:
        return _fail("kanban_runs", exc)
    runs = [{"run_id": r["id"], "profile": r["profile"], "step_key": r["step_key"],
             "status": r["status"], "started_at": _ts(r["started_at"]),
             "ended_at": _ts(r["ended_at"]),
             "age_minutes": _age_minutes(r["started_at"]) if r["ended_at"] is None else None,
             "outcome": r["outcome"], "error": r["error"]}
            for r in rows]
    return _json({"task_id": task_id, "runs": runs,
                  "live_opencode_process": _live_opencode_process(task_id)})


@mcp.tool()
def kanban_session_progress(task_id: str) -> str:
    """Newest opencode session for a card: messages, todo snapshot, cumulative tokens."""
    if not re.fullmatch(r"t_[0-9a-f]+", task_id):
        return _json({"error": "malformed task_id (expected t_xxxxxxxx)"})

    db = os.path.join(OPENCODE_DIR, task_id, "opencode.db")
    if not os.path.exists(db):
        return _json({"task_id": task_id, "error": f"no opencode session for {task_id}"})
    try:
        con = _ro_connect(db)
        try:
            session = con.execute(
                "select id, title, time_created from session "
                "order by time_created desc limit 1").fetchone()
            if session is None:
                return _json({"task_id": task_id,
                              "error": f"no opencode session for {task_id}"})
            messages = con.execute(
                "select count(*) as n from message where session_id = ?",
                (session["id"],)).fetchone()["n"]
            todo_rows = con.execute(
                "select data from part where session_id = ? "
                "and json_extract(data,'$.type') = 'tool' "
                "and lower(json_extract(data,'$.tool')) like '%todo%' "
                "order by id desc", (session["id"],)).fetchall()
            todo = None
            if todo_rows:
                d = json.loads(todo_rows[0]["data"])
                todo = {"tool": d.get("tool"), "count": len(todo_rows),
                        "latest_state_input": d.get("state", {}).get("input")}
            step = con.execute(
                "select data from part where session_id = ? "
                "and json_extract(data,'$.type') = 'step-finish' "
                "order by id desc limit 1", (session["id"],)).fetchone()
            tokens = json.loads(step["data"]).get("tokens") if step else None
        finally:
            con.close()
        return _json({"task_id": task_id, "session_id": session["id"],
                      "session_title": session["title"],
                      "session_created": _ts(session["time_created"]),
                      "message_count": messages, "todo_tool": todo,
                      "tokens_latest_step_finish": tokens})
    except (sqlite3.Error, ValueError, json.JSONDecodeError) as exc:
        return _fail("kanban_session_progress", exc)


@mcp.tool()
def kanban_cron_list() -> str:
    """Read-only mirror of the cron jobs: schedule, liveness, last status."""
    if not os.path.exists(CRON_JOBS):
        return _json({"error": f"no cron jobs file at {CRON_JOBS}"})
    try:
        with open(CRON_JOBS, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, json.JSONDecodeError) as exc:
        return _fail("kanban_cron_list", exc)
    jobs = data.get("jobs", data if isinstance(data, list) else [])
    out = [{"id": j.get("id"), "name": j.get("name"),
            "schedule_display": j.get("schedule_display")
            or (j.get("schedule") or {}).get("display"),
            "enabled": j.get("enabled"), "paused": bool(j.get("paused_at")),
            "next_run_at": j.get("next_run_at"), "last_status": j.get("last_status")}
           for j in jobs]
    return _json(out)


@mcp.tool()
def kanban_query(shape: str, task_id: str = "", status: str = "",
                 assignee: str = "", text: str = "", limit: int = 50) -> str:
    """Parameterised read over tasks/task_runs/task_events.

    `shape` selects one fixed query template; caller values are bound with ?,
    never interpolated into SQL. Shapes: board_counts, by_id, by_status,
    by_assignee, by_text (title/body substring), recent_completed, events, runs.
    Replaces every inline `python3 -c "sqlite3..."` board scan (board sweeps,
    duplicate-successor guards, priority ordering).
    """
    spec = _QUERY_SHAPES.get(shape)
    if spec is None:
        return _refuse("kanban_query", {
            "refused": "unknown shape (fixed allowlist, no free-form SQL)",
            "allowed_shapes": sorted(_QUERY_SHAPES)})
    missing = [k for k in spec.get("requires", ()) if not locals().get(k)]
    if missing:
        return _refuse("kanban_query", {
            "refused": f"shape {shape} requires parameter(s): {', '.join(missing)}",
            "allowed_shapes": sorted(_QUERY_SHAPES)})
    cap = max(1, min(int(limit), 500))
    try:
        con = _ro_connect(KANBAN_DB)
        try:
            if shape == "board_counts":
                rows = con.execute(spec["sql"]).fetchall()
                return _json({"shape": shape, "counts": {r["status"]: r["n"] for r in rows}})
            if shape in ("by_id",):
                params: tuple = (task_id,)
            elif shape in ("events", "runs"):
                params = (task_id, cap)
            elif shape == "by_status":
                params = (status, cap)
            elif shape == "by_assignee":
                params = (assignee, cap)
            elif shape == "by_text":
                needle = "%" + text.replace("\\", "\\\\").replace("%", r"\%").replace("_", r"\_") + "%"
                params = (needle, needle, cap)
            else:  # recent_completed
                params = (cap,)
            rows = con.execute(spec["sql"], params).fetchall()
        finally:
            con.close()
    except sqlite3.Error as exc:
        return _fail("kanban_query", exc)
    out = [{k: r[k] for k in r.keys()} for r in rows]
    return _json({"shape": shape, "count": len(out), "rows": out})


def _transition_allowed(current: str, target: str) -> bool:
    """Manual move matrix check. Archiving (target 'archived') is allowed from
    any live status (kernel rule: ``dst == ARCHIVED`` always permits); leaving
    'archived' is the explicit-restore subset listed in the matrix."""
    if current == target:
        return False
    if target == "archived":
        return current != "archived"
    return target in STATUS_TRANSITIONS.get(current, frozenset())


def _preflight_rows(con: sqlite3.Connection, predicate_sql: str, params: tuple) -> list:
    """Affected-row preflight: the SAME predicate the UPDATE will carry, run as
    a SELECT first. Callers refuse unless this returns exactly one row (the
    2026-11-30 bulk-UPDATE incident had no such gate: a missing WHERE clause
    hit 2,053 rows silently)."""
    return con.execute(f"select id, status from tasks where {predicate_sql}",
                       params).fetchall()


def _completed_at_for(new_status: str, now: int) -> Optional[int]:
    """Type discipline for completed_at: unix INT on done, NULL when leaving
    done, untouched otherwise. Never a TEXT stamp (2026-11-24 web-board-500)."""
    if new_status == "done":
        return now
    return None


def _row_get(row: sqlite3.Row, key: str, default: Any = None) -> Any:
    return row[key] if key in row.keys() else default


def _claim_is_live(row: sqlite3.Row) -> bool:
    """Kernel-style live-claim fence: host-local lock + pid that is still alive.
    A remote lock or a dead pid is not a fence (the kernel sweeps those)."""
    lock = _row_get(row, "claim_lock")
    pid = _row_get(row, "worker_pid")
    if not lock or not pid:
        return False
    if not lock.startswith(f"{os.uname().nodename}:"):
        return False
    try:
        os.kill(int(pid), 0)
        return True
    except (ProcessLookupError, PermissionError, ValueError, OverflowError):
        return False


@mcp.tool()
def kanban_update_status(task_id: str, new_status: str, result: str = "",
                         reason: str = "", dry_run: bool = False,
                         allow_empty_result: bool = False,
                         force: bool = False) -> str:
    """Transition ONE task by exact id to an allowed status (single-row write).

    Guards, in order: task must exist; affected-row preflight (the SELECT
    equivalent of the UPDATE's WHERE id = :id must match exactly 1 row -- a
    broad WHERE is refused with the row count and ids); the transition must
    match the board's manual move matrix; a task under a LIVE worker claim
    refuses all transitions unless force=True with a non-empty reason (the
    kernel's LiveClaimError fence); done transitions whose effective result
    string is empty are refused unless allow_empty_result=True with a
    non-empty reason (a non-empty ``result`` argument supplies it directly).
    On accept: one UPDATE (rowcount must be 1, else rollback; ``result`` is
    written only on done transitions), claim bookkeeping cleanup when the
    task leaves ``running`` or is archived (claim fields cleared, any open
    task_run closed as 'reclaimed' -- mirroring the kernel's archive/reclaim),
    an audit task_events row (kind='status', actor='mcp', before/after), and
    a post-write type check that completed_at is a unix INT. dry_run=True
    reports what would change without writing.
    """
    if not re.fullmatch(r"t_[0-9a-f]+", task_id):
        return _refuse("kanban_update_status", {
            "refused": "malformed task_id (expected t_xxxxxxxx)", "task_id": task_id})
    if new_status not in VALID_STATUSES:
        return _refuse("kanban_update_status", {
            "refused": "unknown target status",
            "target_status": new_status, "allowed_statuses": sorted(VALID_STATUSES)})
    now = int(time.time())
    con = _rw_connect(KANBAN_DB)
    try:
        pre = _preflight_rows(con, "id = ?", (task_id,))
        if not pre:
            return _refuse("kanban_update_status", {
                "refused": "no task matches the predicate",
                "predicate": "id = ?", "matched_rows": 0})
        if len(pre) != 1:
            return _refuse("kanban_update_status", {
                "refused": ("affected-row preflight: the UPDATE predicate would touch "
                            "more than one row -- refusing"),
                "predicate": "id = ?", "matched_rows": len(pre),
                "matched_ids": [r["id"] for r in pre]})
        row = con.execute("select * from tasks where id = ?", (task_id,)).fetchone()
        old_status = row["status"]
        if not _transition_allowed(old_status, new_status):
            return _refuse("kanban_update_status", {
                "refused": ("transition not allowed by the board's move matrix "
                            "(archived is terminal except explicit restore)"),
                "task_id": task_id, "current_status": old_status,
                "target_status": new_status,
                "allowed_from_current": sorted(
                    STATUS_TRANSITIONS.get(old_status, frozenset()))})
        result_now = (row["result"] or "").strip()
        effective_result = (result or "").strip() or result_now
        would_set_completed_at = _completed_at_for(new_status, now)
        plan = {
            "task_id": task_id, "from_status": old_status, "to_status": new_status,
            "completed_at_would_be": (would_set_completed_at
                                      if new_status == "done"
                                      else (None if old_status == "done" else "unchanged")),
            "result_would_be_set": bool(new_status == "done" and (result or "").strip()),
            "claim_would_be_cleared": bool(old_status == "running" or new_status == "archived"),
            "audit_event": "status",
            "dry_run": bool(dry_run),
        }
        if new_status == "done" and not effective_result:
            if not allow_empty_result:
                return _refuse("kanban_update_status", {
                    "refused": ("done transition with an empty result string -- pass a "
                                "non-empty result, or allow_empty_result=True with a "
                                "non-empty reason to override"),
                    "task_id": task_id, "current_status": old_status})
            if not reason.strip():
                return _refuse("kanban_update_status", {
                    "refused": ("empty-result override requires a non-empty reason"),
                    "task_id": task_id, "current_status": old_status})
        leaves_running = old_status == "running"
        clears_claim = leaves_running or new_status == "archived"
        if leaves_running and _claim_is_live(row):
            if not force:
                return _refuse("kanban_update_status", {
                    "refused": ("task is under a LIVE worker claim -- use the kernel "
                                "verbs (reclaim/complete) or pass force=True with a "
                                "non-empty reason"),
                    "task_id": task_id, "current_status": old_status,
                    "claim_lock": row["claim_lock"], "worker_pid": row["worker_pid"]})
            if not reason.strip():
                return _refuse("kanban_update_status", {
                    "refused": ("force override of a live claim requires a non-empty "
                                "reason"),
                    "task_id": task_id, "current_status": old_status})
        if dry_run:
            return _json(plan)
        con.execute("begin immediate")
        set_result_sql = ", result = ?" if (new_status == "done" and (result or "").strip()) else ""
        clear_claim_sql = (", claim_lock = NULL, claim_expires = NULL, worker_pid = NULL, "
                           "worker_started_at = NULL, current_run_id = NULL") if clears_claim else ""
        cur = con.execute(
            f"update tasks set status = ?, completed_at = case when ? = 'done' then ? "
            f"when ? = 'done' then null else completed_at end{set_result_sql}"
            f"{clear_claim_sql} "
            "where id = ? and status = ?",
            (new_status, new_status, would_set_completed_at, old_status,
             *([result] if set_result_sql else []), task_id, old_status))
        if cur.rowcount != 1:
            con.rollback()
            return _refuse("kanban_update_status", {
                "refused": ("UPDATE rowcount != 1 -- transaction rolled back, nothing "
                            "written"),
                "rowcount": cur.rowcount, "task_id": task_id})
        run_closed = None
        if clears_claim:
            open_run = con.execute(
                "select id from task_runs where task_id = ? and ended_at is null "
                "order by id desc limit 1", (task_id,)).fetchone()
            if open_run is not None:
                run_closed = open_run["id"]
                con.execute(
                    "update task_runs set status = 'reclaimed', outcome = 'reclaimed', "
                    "summary = ?, ended_at = ? where id = ? and ended_at is null",
                    (f"task left running via mcp {old_status}->{new_status}", now,
                     run_closed))
        con.execute(
            "insert into task_events (task_id, run_id, kind, payload, created_at) "
            "values (?, null, ?, ?, ?)",
            (task_id, "status",
             json.dumps({"from": old_status, "status": new_status, "actor": "mcp",
                         "reason": reason or None,
                         "tool": "kanban_update_status"}, ensure_ascii=False),
             now))
        after = con.execute(
            "select status, completed_at, typeof(completed_at) as ct_type "
            "from tasks where id = ?", (task_id,)).fetchone()
        if (after["completed_at"] is not None
                and (after["ct_type"] != "integer" or not isinstance(after["completed_at"], int))):
            con.rollback()
            return _refuse("kanban_update_status", {
                "refused": ("post-write type check failed: completed_at is not a unix "
                            "INT (2026-11-24 web-board-500 class) -- rolled back"),
                "completed_at_sqlite_typeof": after["ct_type"],
                "completed_at_python_type": type(after["completed_at"]).__name__})
        con.commit()
    except sqlite3.Error as exc:
        try:
            con.rollback()
        except sqlite3.Error:
            pass
        return _fail("kanban_update_status", exc)
    finally:
        con.close()
    return _json({**plan, "rows_affected": 1, "written": True,
                  "completed_at": _ts(after["completed_at"]),
                  "run_closed": run_closed, "claim_cleared": clears_claim})


if __name__ == "__main__":
    _log("serving kanban tools (reads + guarded writes) on stdio")
    mcp.run(transport="stdio")
