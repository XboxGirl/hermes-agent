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
- Every accepted write appends exactly one task_events row: the kernel's
  canonical kind for the transition (``blocked`` / ``unblocked`` /
  ``completed`` / ``review_requested``), or ``status`` for a plain move
  (ready/todo/scheduled/triage). Payload carries actor='mcp' and before/after
  status, so the audit trail, the sticky-block guard, and the event-based
  notifier all observe it exactly as they would a kernel write.
- ``ready``/``done``/``review`` require every direct parent to be done/archived
  (kernel dependency gate); ``done`` clears block/failure counters.
- Leaving ``running`` SIGTERMs the host-local worker after commit (the worker's
  own handler group-kills its ``opencode acp`` child); archive reaps a managed
  scratch workspace and terminal transitions promote freed children.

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
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Annotated, Any, Optional

from mcp.server.mcpserver import MCPServer  # mcp 2.x: FastMCP -> MCPServer
from mcp_types import ToolAnnotations
from pydantic import Field

DEFAULT_FAILURE_LIMIT = 2
MAX_SUMMARY_CHARS = 4000
MAX_RESULT_CHARS = 20000

# Tool hints shown to the agent so it can pick readers vs writers safely.
_READ = ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True)
_WRITE = ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False)
_DESTRUCTIVE = ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=False)

# Reusable parameter descriptions (kept short: they appear in the input schema).
P_TASK = Annotated[str, Field(description="Task id, e.g. t_1a2b3c4d")]
P_REASON = Annotated[str, Field(description="Human-readable reason recorded on the event log")]


def _hermes_home() -> str:
    """Resolve the home at call time (never capture HERMES_HOME at import)."""
    return os.environ.get("HERMES_HOME") or "/home/hermes/.hermes"


def _kanban_db() -> str:
    return os.path.join(_hermes_home(), "kanban.db")


def _opencode_dir() -> str:
    return os.path.join(_hermes_home(), "opencode-data")


def _cron_jobs() -> str:
    return os.path.join(_hermes_home(), "cron", "jobs.json")


def _scratch_root() -> str:
    return os.path.join(_hermes_home(), "kanban", "workspaces")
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


def _require_operator(tool: str) -> Optional[str]:
    """Refuse writes from inside a kanban card.

    This server is the default-profile operator surface, not a worker tool. If a
    card ever gets it (HERMES_KANBAN_TASK set), writes must go through the
    card's own kernel kanban tools instead. Reads stay allowed.
    """
    if os.environ.get("HERMES_KANBAN_TASK"):
        return _refuse(tool, {
            "refused": ("this kanban MCP is the default-profile operator surface; "
                        "refusing a write from inside a kanban card "
                        "(HERMES_KANBAN_TASK is set) -- use the card's kanban_* tools"),
            "tool": tool})
    return None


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
    """True if an `opencode ...` process is serving this task.

    The ACP child's argv is only ``opencode acp`` — the task id rides its cwd
    (``<opencode-data>/<task_id>/wt``) and env (``HERMES_KANBAN_TASK``), so
    matching argv text alone was a false negative for every real worker. Match
    the task dir cwd, exact argv token, or env too.
    """
    my_pid = str(os.getpid())
    task_root = os.path.join(_opencode_dir(), task_id)
    marker = task_id.encode()
    for pid_dir in os.listdir("/proc"):
        if not pid_dir.isdigit() or pid_dir == my_pid:
            continue
        try:
            with open(f"/proc/{pid_dir}/cmdline", "rb") as fh:
                args = [a for a in fh.read().split(b"\0") if a]
        except OSError:
            continue
        argv = [a.decode("utf-8", "replace") for a in args]
        exe = os.path.basename(argv[0]) if argv else ""
        if not exe.startswith("opencode"):
            continue
        try:
            cwd = os.readlink(f"/proc/{pid_dir}/cwd")
        except OSError:
            cwd = ""
        if cwd == task_root or cwd.startswith(task_root + os.sep):
            return True
        if marker in args:
            return True
        try:
            with open(f"/proc/{pid_dir}/environ", "rb") as fh:
                env = fh.read()
        except OSError:
            continue
        if b"HERMES_KANBAN_TASK=" + marker in env:
            return True
    return False


@mcp.tool(annotations=_READ)
def kanban_board_summary() -> str:
    """Read-only board overview: per-status counts, current open cards (running
    first), and active task runs with age in minutes.

    Use for a quick \"what is on the board / what is still running\" check before
    deciding what to inspect or unblock.
    Returns JSON: {"status_counts": {status: n}, "open_cards": [...], "active_runs": [...]}.
    """
    try:
        con = _ro_connect(_kanban_db())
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


@mcp.tool(annotations=_READ)
def kanban_comments(
    task_id: Annotated[str, Field(description="Task id, e.g. t_1a2b3c4d")],
    limit: Annotated[int, Field(description="Newest N comments to return (1-50, default 5)")] = 5,
    comment_id: Annotated[Optional[int], Field(
        description="Return exactly this comment id (task-scoped) instead of the newest N")] = None,
) -> str:
    """Read a card's comment thread — newest `limit` comments, or one exact
    `comment_id` (must belong to `task_id`).

    Comments are how operators/orchestrators record decisions and handoffs, so
    check them before acting on a card.
    Returns JSON list of {"id", "author", "body", "created_at"}.
    """
    try:
        con = _ro_connect(_kanban_db())
        try:
            if comment_id is not None:
                rows = con.execute(
                    "select id, task_id, author, body, created_at from task_comments "
                    "where id = ? and task_id = ?", (comment_id, task_id)).fetchall()
            else:
                cap = _clamped_int(limit, 1, 50, 5)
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


@mcp.tool(annotations=_READ)
def kanban_runs(task_id: P_TASK) -> str:
    """Read every run (attempt) for a card, newest first, with age and whether a
    live `opencode` process is currently serving it.

    Use to see retries/failures and whether a worker is actually alive.
    Returns JSON: {"task_id", "runs": [...], "live_opencode_process": bool}.
    """
    try:
        con = _ro_connect(_kanban_db())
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


@mcp.tool(annotations=_READ)
def kanban_session_progress(task_id: P_TASK) -> str:
    """Read the newest opencode session for a card: message count, latest todo
    snapshot, session token totals + cost, and a short transcript tail (recent
    assistant text and the last tool calls/commands).

    Use when a worker looks stuck or wrong — it answers \"what is it doing / why
    is it blocked\" without opening the session DB by hand.
    Returns JSON with session_tokens, session_cost, recent_text, recent_tools, etc.
    """
    if not re.fullmatch(r"t_[0-9a-f]+", task_id):
        return _json({"error": "malformed task_id (expected t_xxxxxxxx)"})

    db = os.path.join(_opencode_dir(), task_id, "opencode.db")
    if not os.path.exists(db):
        return _json({"task_id": task_id, "error": f"no opencode session for {task_id}"})
    try:
        con = _ro_connect(db)
        try:
            session = con.execute(
                "select id, title, time_created, tokens_input, tokens_output, "
                "tokens_reasoning, tokens_cache_read, tokens_cache_write, cost "
                "from session order by time_created desc limit 1").fetchone()
            if session is None:
                return _json({"task_id": task_id,
                              "error": f"no opencode session for {task_id}"})
            sid = session["id"]
            messages = con.execute(
                "select count(*) as n from message where session_id = ?", (sid,)).fetchone()["n"]
            todo_rows = con.execute(
                "select data from part where session_id = ? "
                "and json_extract(data,'$.type') = 'tool' "
                "and lower(json_extract(data,'$.tool')) like '%todo%' order by id desc",
                (sid,)).fetchall()
            todo = None
            if todo_rows:
                d = json.loads(todo_rows[0]["data"])
                todo = {"tool": d.get("tool"), "count": len(todo_rows),
                        "latest_state_input": d.get("state", {}).get("input")}
            step = con.execute(
                "select data from part where session_id = ? "
                "and json_extract(data,'$.type') = 'step-finish' order by id desc limit 1",
                (sid,)).fetchone()
            tokens = json.loads(step["data"]).get("tokens") if step else None
            recent_text = []
            for r in con.execute(
                    "select p.data as pd, m.data as md from part p "
                    "join message m on m.id = p.message_id "
                    "where p.session_id = ? and json_extract(p.data,'$.type') = 'text' "
                    "order by p.time_created desc limit 6", (sid,)).fetchall():
                try:
                    pd, md = json.loads(r["pd"]), json.loads(r["md"])
                except (TypeError, ValueError):
                    continue
                text = (pd.get("text") or "").strip()
                if text:
                    recent_text.append({"role": md.get("role"), "text": text[:2000]})
            recent_tools = []
            for r in con.execute(
                    "select data from part where session_id = ? "
                    "and json_extract(data,'$.type') = 'tool' "
                    "order by time_created desc limit 10", (sid,)).fetchall():
                try:
                    d = json.loads(r["data"])
                except (TypeError, ValueError):
                    continue
                state = d.get("state") or {}
                args = state.get("input") or {}
                recent_tools.append({
                    "tool": d.get("tool"), "status": state.get("status"),
                    "command": (args.get("command") or args.get("filePath")
                                or args.get("path") or args.get("query") or "")[:240]})
        finally:
            con.close()
        return _json({"task_id": task_id, "session_id": sid,
                      "session_title": session["title"],
                      "session_created": _ts(session["time_created"]),
                      "message_count": messages, "todo_tool": todo,
                      "session_tokens": {
                          "input": session["tokens_input"],
                          "output": session["tokens_output"],
                          "reasoning": session["tokens_reasoning"],
                          "cache_read": session["tokens_cache_read"],
                          "cache_write": session["tokens_cache_write"]},
                      "session_cost": session["cost"],
                      "tokens_latest_step_finish": tokens,
                      "recent_text": recent_text, "recent_tools": recent_tools})
    except (sqlite3.Error, ValueError, json.JSONDecodeError) as exc:
        return _fail("kanban_session_progress", exc)


@mcp.tool(annotations=_READ)
def kanban_cron_list() -> str:
    """Read-only mirror of the Hermes cron jobs: display schedule, enabled/paused,
    next run time, and last status.

    Returns JSON: list of {"id","name","schedule_display","enabled","paused",
    "next_run_at","last_status"} (or {"error": ...} when no jobs file).
    """
    if not os.path.exists(_cron_jobs()):
        return _json({"error": f"no cron jobs file at {_cron_jobs()}"})
    try:
        with open(_cron_jobs(), encoding="utf-8") as fh:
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


@mcp.tool(annotations=_READ)
def kanban_query(
    shape: Annotated[str, Field(description=(
        "Fixed query template: board_counts, by_id, by_status, by_assignee, "
        "by_text, recent_completed, events, or runs"))],
    task_id: Annotated[str, Field(description="Task id (required for by_id/events/runs)")] = "",
    status: Annotated[str, Field(description="Status filter for by_status (e.g. running, blocked)")] = "",
    assignee: Annotated[str, Field(description="Profile/assignee filter for by_assignee")] = "",
    text: Annotated[str, Field(description="Substring for by_text (title/body LIKE, escaped)")] = "",
    limit: Annotated[int, Field(description="Max rows to return (1-500, default 50)")] = 50,
) -> str:
    """Parameterised read over tasks / task_runs / task_events (and board counts).

    `shape` selects one fixed template; values are bound with ? (no free-form SQL).
    Required per shape: task_id for by_id/events/runs; status for by_status;
    assignee for by_assignee; text for by_text. limit applies to row shapes.
    Use this instead of ad-hoc shell sqlite scans (sweeps, duplicate guards).
    Returns JSON: {"shape", "count", "rows"} or {"shape","counts"} for board_counts.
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
    cap = _clamped_int(limit, 1, 500, 50)
    try:
        con = _ro_connect(_kanban_db())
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


@mcp.tool(annotations=_READ)
def kanban_events_since(
    task_id: P_TASK,
    after_event_id: Annotated[int, Field(
        description="Return events with id strictly greater than this; use the previous next_after")] = 0,
    limit: Annotated[int, Field(description="Max events (1-500, default 50)")] = 50,
) -> str:
    """Read a card's event stream incrementally (ascending id) for watch loops.

    `kanban_show` only returns the last 50 events; call this with the previous
    `next_after` to follow a card without re-reading. Use to detect claimed/
    blocked/completed/status transitions since you last looked.
    Returns JSON: {"task_id","after_event_id","count","next_after","events":[...]}.
    """
    if not re.fullmatch(r"t_[0-9a-f]+", task_id):
        return _refuse("kanban_events_since", {
            "refused": "malformed task_id (expected t_xxxxxxxx)", "task_id": task_id})
    try:
        start = max(0, int(after_event_id))
    except (TypeError, ValueError):
        return _refuse("kanban_events_since", {
            "refused": "after_event_id must be an integer", "task_id": task_id})
    cap = _clamped_int(limit, 1, 500, 50)
    try:
        con = _ro_connect(_kanban_db())
        try:
            rows = con.execute(
                "select id, run_id, kind, payload, created_at from task_events "
                "where task_id = ? and id > ? order by id asc limit ?",
                (task_id, start, cap)).fetchall()
        finally:
            con.close()
    except sqlite3.Error as exc:
        return _fail("kanban_events_since", exc)
    events = []
    for r in rows:
        try:
            payload = json.loads(r["payload"] or "null")
        except (TypeError, ValueError):
            payload = r["payload"]
        events.append({"event_id": r["id"], "run_id": r["run_id"], "kind": r["kind"],
                       "payload": payload, "created_at": _ts(r["created_at"])})
    return _json({"task_id": task_id, "after_event_id": start, "count": len(events),
                  "next_after": events[-1]["event_id"] if events else start,
                  "events": events})


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(int(pid), 0)
        return True
    except (ProcessLookupError, PermissionError, ValueError, OverflowError, OSError):
        return False


def _diag_stale_claims(con, now: int) -> list:
    rows = con.execute(
        "select id, assignee, claim_lock, claim_expires, worker_pid from tasks "
        "where status = 'running' and claim_expires is not null and claim_expires < ? "
        "order by claim_expires", (now,)).fetchall()
    return [{"task_id": r["id"], "assignee": r["assignee"],
             "claim_lock": r["claim_lock"], "worker_pid": r["worker_pid"],
             "worker_alive": bool(r["worker_pid"]) and _pid_alive(r["worker_pid"]),
             "expired_minutes": round((now - int(r["claim_expires"])) / 60.0, 1)}
            for r in rows]


def _diag_dead_running(con, now: int) -> list:
    out = []
    for r in con.execute(
            "select id, assignee, worker_pid, claim_lock, last_heartbeat_at "
            "from tasks where status = 'running'").fetchall():
        if r["worker_pid"] and _pid_alive(r["worker_pid"]):
            continue
        hb = r["last_heartbeat_at"]
        out.append({"task_id": r["id"], "assignee": r["assignee"],
                    "worker_pid": r["worker_pid"], "claim_lock": r["claim_lock"],
                    "heartbeat_age_minutes": (round((now - int(hb)) / 60.0, 1)
                                              if hb is not None else None)})
    return out


def _diag_blocked(con) -> list:
    rows = con.execute(
        "select id, title, status, block_kind, block_recurrences, consecutive_failures, "
        "last_failure_error from tasks "
        "where status = 'triage' or (status = 'blocked' and coalesce(block_recurrences, 0) >= 2) "
        "order by id").fetchall()
    return [{"task_id": r["id"], "title": (r["title"] or "")[:80], "status": r["status"],
             "block_kind": r["block_kind"], "recurrences": r["block_recurrences"],
             "consecutive_failures": r["consecutive_failures"],
             "last_failure_error": (r["last_failure_error"] or "")[:160]}
            for r in rows]


def _diag_leftover_scopes(con) -> list:
    """Ended runs whose ``hermes-worker-*.scope`` still has live members.

    Those members are the detached ``setsid``/``nohup`` batteries that outlived
    the worker (defect 2) — the scope (and compute) should have been stopped.
    POSIX/systemd only; empty elsewhere.
    """
    if os.name != "posix":
        return []
    root = Path("/sys/fs/cgroup/user.slice")
    if not root.is_dir():
        return []
    pattern = re.compile(r"hermes-worker-kanban-(t_[0-9a-f]+)-run-(\d+)\.scope$")
    out = []
    for scope in root.rglob("hermes-worker-*.scope"):
        match = pattern.match(scope.name)
        if match is None:
            continue
        task_id, run_id = match.group(1), int(match.group(2))
        run = con.execute("select ended_at from task_runs where id = ?", (run_id,)).fetchone()
        if run is not None and run["ended_at"] is None:
            continue  # run still open: an active worker scope, not a leftover
        try:
            procs = [int(x) for x in (scope / "cgroup.procs").read_text().split()]
        except (OSError, ValueError):
            procs = []
        if procs:
            out.append({"unit": scope.name, "task_id": task_id, "run_id": run_id,
                        "pids": procs})
    return out


@mcp.tool(annotations=_READ)
def kanban_diagnostics() -> str:
    """Read-only board-safety sweep. Reports four categories:
    - stale_claims: running cards whose claim TTL expired (with worker_alive);
    - dead_running: running cards whose worker PID is gone;
    - blocked_loops: status triage, or blocked with recurrences >= 2;
    - leftover_scopes: ended runs whose hermes-worker-* cgroup still has live PIDs
      (detached compute that outlived its worker).

    Use this first when the board looks stuck; it also surfaces the host-side
    leftovers the CLI diagnostics cannot see.
    Returns JSON: {"stale_claims", "dead_running", "blocked_loops",
    "leftover_scopes", "counts"}.
    """
    now = int(time.time())
    try:
        con = _ro_connect(_kanban_db())
        try:
            stale = _diag_stale_claims(con, now)
            dead = _diag_dead_running(con, now)
            blocked = _diag_blocked(con)
            scopes = _diag_leftover_scopes(con)
        finally:
            con.close()
    except sqlite3.Error as exc:
        return _fail("kanban_diagnostics", exc)
    return _json({
        "stale_claims": stale, "dead_running": dead, "blocked_loops": blocked,
        "leftover_scopes": scopes,
        "counts": {"stale_claims": len(stale), "dead_running": len(dead),
                   "blocked_loops": len(blocked), "leftover_scopes": len(scopes)}})


def _clamped_int(value: Any, lo: int, hi: int, default: int) -> int:
    """``int(value)`` clamped to ``[lo, hi]``; ``default`` on a bad type."""
    try:
        n = int(value)
    except (TypeError, ValueError):
        return default
    return max(lo, min(n, hi))


def _hostname() -> str:
    try:
        return socket.gethostname() or "unknown"
    except OSError:
        return "unknown"


def _pid_start_ticks(pid: int) -> Optional[int]:
    """Field 22 of /proc/<pid>/stat (start time, clock ticks since boot)."""
    try:
        with open(f"/proc/{int(pid)}/stat", "rb") as fh:
            data = fh.read().decode("utf-8", "replace")
    except (OSError, ValueError):
        return None
    fields = data.rsplit(")", 1)[-1].split()
    if len(fields) < 20:
        return None
    try:
        return int(fields[19])
    except (TypeError, ValueError):
        return None


def _fingerprint_start_ticks(value: Any) -> Optional[int]:
    """Start-ticks half of the kernel spawn fingerprint ``<boot>|<ticks>``."""
    if value is None:
        return None
    text = str(value)
    if text == "unverified":
        return None
    try:
        return int(text.rsplit("|", 1)[-1])
    except (TypeError, ValueError):
        return None


def _open_parents(con: sqlite3.Connection, task_id: str) -> list:
    """Direct parents not done/archived (kernel's dependency gate)."""
    return con.execute(
        "select p.id, p.status from task_links l join tasks p on p.id = l.parent_id "
        "where l.child_id = ? and p.status not in ('done', 'archived') order by p.id",
        (task_id,)).fetchall()


def _retry_status_for_run(con: sqlite3.Connection, task_id: str, run_id) -> str:
    """``review`` when the run's ``claimed`` event carried ``source_status=review``."""
    if run_id is None:
        return "ready"
    row = con.execute(
        "select payload from task_events where task_id = ? and kind = 'claimed' "
        "and run_id = ? order by id desc limit 1", (task_id, int(run_id))).fetchone()
    if not row:
        return "ready"
    try:
        payload = json.loads(row["payload"] or "{}")
    except (TypeError, ValueError):
        payload = {}
    return "review" if isinstance(payload, dict) and payload.get("source_status") == "review" else "ready"


def _sticky_block(con: sqlite3.Connection, task_id: str) -> bool:
    """Newest block-ish event parks the card (mirror of kernel _has_sticky_block)."""
    row = con.execute(
        "select kind, payload from task_events where task_id = ? "
        "and kind in ('blocked', 'unblocked', 'status') order by id desc limit 1",
        (task_id,)).fetchone()
    if row is None:
        return False
    if row["kind"] == "blocked":
        return True
    if row["kind"] == "status":
        try:
            payload = json.loads(row["payload"] or "{}")
        except (TypeError, ValueError):
            payload = {}
        return (isinstance(payload, dict) and payload.get("status") == "blocked"
                and payload.get("actor") != "worker")
    return False


def _promote_ready_children(con: sqlite3.Connection, task_id: str, now: int) -> list[str]:
    """Promote direct children a terminal parent just released (recompute subset)."""
    promoted: list[str] = []
    for link in con.execute("select child_id from task_links where parent_id = ?",
                            (task_id,)).fetchall():
        cid = link["child_id"]
        child = con.execute(
            "select status, consecutive_failures, max_retries from tasks where id = ?",
            (cid,)).fetchone()
        if child is None or child["status"] not in ("todo", "blocked"):
            continue
        if child["status"] == "blocked" and _sticky_block(con, cid):
            continue
        limit = child["max_retries"]
        if limit is None:
            limit = DEFAULT_FAILURE_LIMIT
        if int(child["consecutive_failures"] or 0) >= int(limit):
            continue
        if _open_parents(con, cid):
            continue
        con.execute("update tasks set status = 'ready' where id = ? and status = ?",
                    (cid, child["status"]))
        con.execute(
            "insert into task_events (task_id, run_id, kind, payload, created_at) "
            "values (?, null, 'promoted', ?, ?)",
            (cid, json.dumps({"status": "ready", "reason": "parent_terminated"},
                             ensure_ascii=False), now))
        promoted.append(cid)
    return promoted


def _reap_scratch_workspace(con: sqlite3.Connection, task_id: str, row) -> bool:
    """Best-effort removal of a managed scratch workspace on archive.

    Safe subset of the kernel cleanup: only ``workspace_kind='scratch'`` under the
    kanban-managed root, never an opencode task dir (preserved for forensics),
    and never while a child still needs the dir. ``worktree`` cleanup stays with
    the kernel's archive/gc path.
    """
    if _row_get(row, "workspace_kind") != "scratch":
        return False
    path = _row_get(row, "workspace_path")
    if not path:
        return False
    try:
        wp = Path(path).resolve(strict=False)
        scratch_root = Path(_scratch_root()).resolve(strict=False)
        opencode_root = Path(_opencode_dir()).resolve(strict=False)
    except (OSError, ValueError):
        return False
    if wp == opencode_root or wp.is_relative_to(opencode_root):
        return False
    if wp != scratch_root and not wp.is_relative_to(scratch_root):
        return False
    if con.execute(
        "select 1 from task_links l join tasks t on t.id = l.child_id "
        "where l.parent_id = ? and t.status not in ('done', 'archived') limit 1",
        (task_id,)).fetchone():
        return False
    if wp.is_dir():
        shutil.rmtree(wp, ignore_errors=True)
        return True
    return False


def _signal_worker(pid: int, claim_lock: str, started_at=None) -> bool:
    """SIGTERM, then SIGKILL after a short grace, a host-local worker we stopped.

    The worker's own SIGTERM handler group-kills its ``opencode acp`` child, so
    signalling the wrapper is enough. Refuses when the pid's start ticks no
    longer match the spawn fingerprint (PID recycled) or the lock is another host.
    """
    if not claim_lock or not claim_lock.startswith(f"{_hostname()}:"):
        return False
    expected = _fingerprint_start_ticks(started_at)
    if expected is not None:
        actual = _pid_start_ticks(int(pid))
        if actual is not None and actual != expected:
            return False
    try:
        os.kill(int(pid), signal.SIGTERM)
    except (ProcessLookupError, PermissionError, OSError):
        return False
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline:
        try:
            os.kill(int(pid), 0)
        except ProcessLookupError:
            return True
        except PermissionError:
            return True
        time.sleep(0.1)
    try:
        os.kill(int(pid), signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        return False
    return True


def _stop_scope(task_id: str, run_id) -> bool:
    """Stop the run's transient systemd scope, reaping its whole cgroup.

    The dispatcher gives each worker ``hermes-worker-kanban-<task>-run-<run>``;
    a ``--scope`` unit outlives a plain PID (and a ``setsid``/``nohup`` battery
    keeps it non-empty), so operator stops must stop the scope. Idempotent: an
    already-unloaded unit counts as success.
    """
    if run_id is None:
        return False
    try:
        unit = f"hermes-worker-kanban-{task_id}-run-{int(run_id)}.scope"
    except (TypeError, ValueError):
        return False
    systemctl = shutil.which("systemctl")
    if not systemctl:
        return False
    uid_runtime = f"/run/user/{os.getuid()}"
    runtime = uid_runtime if os.path.isdir(uid_runtime) else (
        os.environ.get("XDG_RUNTIME_DIR") or uid_runtime)
    # Minimal, non-secret env: systemctl only needs a PATH and the user bus.
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": os.environ.get("HOME", "/home/hermes"),
        "XDG_RUNTIME_DIR": runtime,
    }
    bus = os.path.join(runtime, "bus")
    if os.path.exists(bus):
        env["DBUS_SESSION_BUS_ADDRESS"] = f"unix:path={bus}"
    try:
        result = subprocess.run(
            [systemctl, "--user", "stop", unit],
            capture_output=True, timeout=15, stdin=subprocess.DEVNULL, env=env)
    except (OSError, subprocess.SubprocessError):
        return False
    if result.returncode != 0:
        err = (result.stderr or b"").decode("utf-8", "replace").lower()
        return any(marker in err for marker in ("not loaded", "not found", "does not exist"))
    return True


def _insert_event(con: sqlite3.Connection, task_id: str, kind: str, payload,
                  now: int, run_id=None) -> None:
    con.execute(
        "insert into task_events (task_id, run_id, kind, payload, created_at) "
        "values (?, ?, ?, ?, ?)",
        (task_id, run_id, kind,
         json.dumps(payload, ensure_ascii=False) if payload is not None else None, now))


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
    """Kernel-style live-claim fence: host-local lock + live pid, identity-checked.

    A remote lock or a dead pid is not a fence (the kernel sweeps those). The
    host must match ``socket.gethostname()`` (what the kernel stamps into
    ``claim_lock``), and a spawning worker's start ticks are compared so a
    recycled pid of an unrelated process never fakes a live claim.
    """
    lock = _row_get(row, "claim_lock")
    pid = _row_get(row, "worker_pid")
    if not lock or not pid:
        return False
    if not lock.startswith(f"{_hostname()}:"):
        return False
    try:
        os.kill(int(pid), 0)
    except (ProcessLookupError, PermissionError, ValueError, OverflowError):
        return False
    expected = _fingerprint_start_ticks(_row_get(row, "worker_started_at"))
    if expected is not None:
        actual = _pid_start_ticks(int(pid))
        if actual is not None and actual != expected:
            return False  # pid recycled: the worker we claimed is gone
    return True


def _prepare_transition(con, task_id, row, new_status, result, reason,
                        allow_empty_result, force, now):
    """Resolve the effective target and run the pre-write guards.

    Returns ``(refusal_detail, state)``. ``refusal_detail`` is handed to
    ``_refuse`` and ``state`` is ``None``; refusals leave the row untouched (the
    caller's opened txn is rolled back when the connection closes).
    """
    old_status = row["status"]
    effective_status = new_status
    # A reviewer run leaving running back to the pool resumes review, not ready
    # (kernel _retry_status_for_run), so a crash can't turn it into impl work.
    if new_status == "ready" and old_status == "running" and row["current_run_id"] is not None:
        if _retry_status_for_run(con, task_id, row["current_run_id"]) == "review":
            effective_status = "review"
    open_parents = (
        _open_parents(con, task_id)
        if effective_status in ("ready", "done", "review") else [])
    if open_parents:
        return {
            "refused": (f"cannot move to {effective_status!r}: unsatisfied parent "
                        "dependencies -- complete the parents first"),
            "task_id": task_id, "target_status": effective_status,
            "open_parents": [{"id": p["id"], "status": p["status"]} for p in open_parents],
        }, None
    effective_result = (result or "").strip() or (row["result"] or "").strip()
    if effective_status == "done" and not effective_result:
        if not allow_empty_result:
            return {
                "refused": ("done transition with an empty result string -- pass a "
                            "non-empty result, or allow_empty_result=True with a "
                            "non-empty reason to override"),
                "task_id": task_id, "current_status": old_status}, None
        if not reason.strip():
            return {"refused": "empty-result override requires a non-empty reason",
                    "task_id": task_id, "current_status": old_status}, None
    leaves_running = old_status == "running"
    was_live = _claim_is_live(row) if leaves_running else False
    if was_live:
        if not force:
            return {
                "refused": ("task is under a LIVE worker claim -- use the kernel "
                            "verbs (reclaim/complete) or pass force=True with a "
                            "non-empty reason"),
                "task_id": task_id, "current_status": old_status,
                "claim_lock": row["claim_lock"], "worker_pid": row["worker_pid"]}, None
        if not reason.strip():
            return {"refused": ("force override of a live claim requires a non-empty "
                                "reason"),
                    "task_id": task_id, "current_status": old_status}, None
    clears_claim = leaves_running or new_status == "archived"
    would_set_completed_at = _completed_at_for(effective_status, now)
    plan = {
        "task_id": task_id, "from_status": old_status,
        "to_status": new_status, "effective_status": effective_status,
        "completed_at_would_be": (would_set_completed_at
                                  if effective_status == "done"
                                  else (None if old_status == "done" else "unchanged")),
        "result_would_be_set": bool(effective_status == "done" and (result or "").strip()),
        "claim_would_be_cleared": clears_claim,
        "worker_would_be_signalled": was_live,
        "audit_event": "status",
        "dry_run": False,
    }
    return None, {
        "effective_status": effective_status,
        "effective_result": effective_result,
        "leaves_running": leaves_running,
        "was_live": was_live,
        "clears_claim": clears_claim,
        "plan": plan,
    }


def _write_transition(con, task_id, old_status, new_status, effective_status,
                      result, reason, effective_result, clears_claim, now):
    """Apply one guarded UPDATE and its events inside the caller's open txn.

    Returns ``{"refused": ...}`` (already rolled back) or
    ``{"run_closed": ..., "completed_at": ...}`` once committed.
    """
    set_clauses = [
        "status = ?",
        "completed_at = case when ? = 'done' then ? "
        "when ? = 'done' then null else completed_at end",
    ]
    params: list[Any] = [effective_status, effective_status,
                         _completed_at_for(effective_status, now), old_status]
    if effective_status == "done" and (result or "").strip():
        set_clauses.append("result = ?")
        params.append(result[:MAX_RESULT_CHARS])
    if clears_claim:
        set_clauses.extend([
            "claim_lock = NULL", "claim_expires = NULL", "worker_pid = NULL",
            "worker_started_at = NULL", "current_run_id = NULL"])
    if effective_status == "done":
        set_clauses.extend([
            "block_kind = NULL", "block_recurrences = 0",
            "consecutive_failures = 0", "last_failure_error = NULL"])
    elif effective_status == "ready":
        set_clauses.extend(["consecutive_failures = 0", "last_failure_error = NULL"])
    params.extend([task_id, old_status])
    cur = con.execute(
        f"update tasks set {', '.join(set_clauses)} where id = ? and status = ?", params)
    if cur.rowcount != 1:
        con.rollback()
        return {"refused": ("UPDATE rowcount != 1 -- transaction rolled back, nothing "
                            "written"),
                "rowcount": cur.rowcount, "task_id": task_id}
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
                (f"task left running via mcp {old_status}->{effective_status}", now,
                 run_closed))
    # Emit exactly ONE event for the transition: the kernel's canonical kind so
    # the sticky-block guard and the notifier's per-event wake/ping behave as
    # they do for a kernel write (emitting both status and blocked would
    # double-ping the subscriber). Plain moves (ready/todo/scheduled/triage)
    # have no canonical kind and keep the generic ``status`` audit row.
    audit = {"from": old_status, "status": effective_status,
             "requested_status": new_status, "actor": "mcp",
             "reason": reason or None, "tool": "kanban_update_status"}
    if effective_status == "blocked":
        audit.update({"source_status": old_status})
        event_kind = "blocked"
    elif old_status == "blocked" and effective_status in ("ready", "todo"):
        event_kind = "unblocked"
    elif effective_status == "done":
        audit["summary"] = effective_result[:MAX_SUMMARY_CHARS] or None
        event_kind = "completed"
    elif effective_status == "review":
        audit["summary"] = ((result or reason)[:MAX_SUMMARY_CHARS] or None)
        event_kind = "review_requested"
    else:
        event_kind = "status"
    _insert_event(con, task_id, event_kind, audit, now, run_id=run_closed)
    after = con.execute(
        "select status, completed_at, typeof(completed_at) as ct_type "
        "from tasks where id = ?", (task_id,)).fetchone()
    if (after["completed_at"] is not None
            and (after["ct_type"] != "integer" or not isinstance(after["completed_at"], int))):
        con.rollback()
        return {"refused": ("post-write type check failed: completed_at is not a unix "
                            "INT (2026-11-24 web-board-500 class) -- rolled back"),
                "completed_at_sqlite_typeof": after["ct_type"],
                "completed_at_python_type": type(after["completed_at"]).__name__}
    con.commit()
    return {"run_closed": run_closed, "completed_at": after["completed_at"]}


def _reclaim_in_txn(con, task_id: str, reason: str, now: int):
    """Release a running/leaked claim inside the caller's txn (kernel reclaim_task).

    Returns ``(refusal_detail, state)``; ``state`` carries the pre-reclaim worker
    identity and the closed run id so the caller can signal the worker + stop the
    scope after commit.
    """
    row = con.execute(
        "select status, claim_lock, worker_pid, worker_started_at, current_run_id "
        "from tasks where id = ?", (task_id,)).fetchone()
    if row is None:
        return {"refused": "no task matches the predicate", "task_id": task_id}, None
    if row["status"] != "running" and row["claim_lock"] is None:
        return {"refused": "task is not running and holds no claim -- nothing to reclaim",
                "task_id": task_id, "current_status": row["status"]}, None
    prev_lock = row["claim_lock"]
    retry_status = _retry_status_for_run(con, task_id, row["current_run_id"])
    open_run = con.execute(
        "select id from task_runs where task_id = ? and ended_at is null "
        "order by id desc limit 1", (task_id,)).fetchone()
    run_closed = open_run["id"] if open_run is not None else None
    cur = con.execute(
        "update tasks set status = ?, claim_lock = NULL, claim_expires = NULL, "
        "worker_pid = NULL, worker_started_at = NULL, current_run_id = NULL, "
        "consecutive_failures = 0, last_failure_error = NULL "
        "where id = ? and status in ('running', 'ready', 'blocked') and claim_lock is ?",
        (retry_status, task_id, prev_lock))
    if cur.rowcount != 1:
        return {"refused": "reclaim raced another writer (claim/status changed)",
                "task_id": task_id}, None
    if run_closed is not None:
        con.execute(
            "update task_runs set status = 'reclaimed', outcome = 'reclaimed', "
            "summary = ?, ended_at = ? where id = ? and ended_at is null",
            (f"task reclaimed via mcp: {reason or 'operator reclaim'}", now, run_closed))
    _insert_event(con, task_id, "reclaimed",
                  {"reason": reason or None, "prev_lock": prev_lock,
                   "retry_status": retry_status, "actor": "mcp"}, now, run_id=run_closed)
    return None, {
        "prev_pid": row["worker_pid"], "prev_lock": prev_lock,
        "prev_started": row["worker_started_at"],
        "run_closed": run_closed, "retry_status": retry_status,
    }


@mcp.tool(annotations=_WRITE)
def kanban_update_status(
    task_id: P_TASK,
    new_status: Annotated[str, Field(description=(
        "Target status: triage, todo, scheduled, ready, blocked, review, done, or archived"))],
    result: Annotated[str, Field(
        description="Completion evidence, written when moving to done (required unless allowed empty)")] = "",
    reason: Annotated[str, Field(
        description="Reason recorded on the audit event; required to force a live claim")] = "",
    dry_run: Annotated[bool, Field(description="Validate and return the plan without writing")] = False,
    allow_empty_result: Annotated[bool, Field(
        description="Permit done with no result when reason is non-empty")] = False,
    force: Annotated[bool, Field(
        description="Operator override of a live worker claim (needs reason)")] = False,
) -> str:
    """Transition ONE task by exact id to an allowed status (single-row write).

    Guards, in order: task must exist; affected-row preflight and every further
    read happen INSIDE a ``BEGIN IMMEDIATE`` transaction (no read-then-write
    race on the claim row); the transition must match the board's manual move
    matrix; a ``ready``/``done``/``review`` target requires every direct parent
    to be ``done``/``archived`` (kernel dependency gate); a task under a LIVE
    worker claim refuses unless force=True with a non-empty reason (kernel
    LiveClaimError fence); done transitions with an empty effective result are
    refused unless allow_empty_result=True with a reason.

    On accept: status change with the kernel's bookkeeping (leaving ``running``
    clears the claim and closes the run as reclaimed; ``done`` clears
    block/failure counters; ``running->ready`` resumes ``review`` when the claim
    was a reviewer's; ``ready`` resets the failure budget). It writes the
    ``status`` audit row AND the canonical event the kernel would (``blocked`` /
    ``unblocked`` / ``completed`` / ``review_requested``) so the "sticky block"
    guard and event-based notifiers see it. Post-commit it SIGTERMs a host-local
    worker it stopped, promotes freed children, and reaps a managed scratch
    workspace on archive. completed_at is type-checked to be a unix INT before
    commit. dry_run=True reports the plan without writing.

    Returns JSON: {"task_id","from_status","to_status","effective_status",
    "completed_at","run_closed","claim_cleared","worker_signalled",
    "scope_stopped","children_promoted","workspace_reaped","written"} or
    {"refused": "..."} with the reason/or the failing guard.
    """
    guard = _require_operator("kanban_update_status")
    if guard is not None:
        return guard
    if not re.fullmatch(r"t_[0-9a-f]+", task_id):
        return _refuse("kanban_update_status", {
            "refused": "malformed task_id (expected t_xxxxxxxx)", "task_id": task_id})
    if new_status not in VALID_STATUSES:
        return _refuse("kanban_update_status", {
            "refused": "unknown target status",
            "target_status": new_status, "allowed_statuses": sorted(VALID_STATUSES)})
    now = int(time.time())
    con = _rw_connect(_kanban_db())
    try:
        con.execute("begin immediate")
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
        refusal, state = _prepare_transition(
            con, task_id, row, new_status, result, reason, allow_empty_result, force, now)
        if refusal is not None:
            return _refuse("kanban_update_status", refusal)
        if dry_run:
            con.rollback()
            state["plan"]["dry_run"] = True
            return _json(state["plan"])
        written = _write_transition(
            con, task_id, old_status, new_status, state["effective_status"],
            result, reason, state["effective_result"], state["clears_claim"], now)
        if "refused" in written:
            return _refuse("kanban_update_status", written)
        run_closed = written["run_closed"]
        completed_at = written["completed_at"]
    except sqlite3.Error as exc:
        try:
            con.rollback()
        except sqlite3.Error:
            pass
        return _fail("kanban_update_status", exc)
    finally:
        con.close()

    # Post-commit side effects: none of these may hold the write lock.
    signalled = False
    if state["was_live"]:
        signalled = _signal_worker(int(row["worker_pid"]), row["claim_lock"] or "",
                                   row["worker_started_at"])
    scope_stopped = False
    if state["leaves_running"] or new_status == "archived":
        # Stop the run's transient scope even if the worker PID is already gone:
        # a detached setsid/nohup battery keeps the scope (and itself) alive.
        scope_stopped = _stop_scope(
            task_id, run_closed if run_closed is not None else row["current_run_id"])
    children_promoted: list[str] = []
    workspace_reaped = False
    if state["effective_status"] in ("done", "archived"):
        try:
            con2 = _rw_connect(_kanban_db())
            try:
                con2.execute("begin immediate")
                children_promoted = _promote_ready_children(con2, task_id, int(time.time()))
                con2.commit()
                if state["effective_status"] == "archived":
                    workspace_reaped = _reap_scratch_workspace(con2, task_id, row)
            except sqlite3.Error as exc:
                con2.rollback()
                _log(f"kanban_update_status: post-commit side effect skipped: {exc}")
            finally:
                con2.close()
        except sqlite3.Error as exc:
            _log(f"kanban_update_status: post-commit connect skipped: {exc}")
    return _json({**state["plan"], "rows_affected": 1, "written": True,
                  "completed_at": _ts(completed_at),
                  "run_closed": run_closed, "claim_cleared": state["clears_claim"],
                  "worker_signalled": signalled,
                  "scope_stopped": scope_stopped,
                  "children_promoted": children_promoted,
                  "workspace_reaped": workspace_reaped})


@mcp.tool(annotations=_WRITE)
def kanban_reclaim(
    task_id: P_TASK,
    reason: Annotated[str, Field(description="Why the run is being reclaimed (audit event)")] = "",
    dry_run: Annotated[bool, Field(description="Return the retry status without stopping anything")] = False,
) -> str:
    """Release a running/leaked claim so the dispatcher can re-spawn cleanly.

    Stops the host-local worker and the run's transient systemd scope, closes the
    active run as ``reclaimed``, restores ``ready`` (or ``review`` for a reviewer
    run), and resets the failure budget. Use to recover a wedged worker; refuse
    nothing here except a non-running, claim-less card.
    Returns JSON: {"task_id","written","retry_status","run_closed",
    "worker_signalled","scope_stopped"} or {"refused": "..."}.
    """
    guard = _require_operator("kanban_reclaim")
    if guard is not None:
        return guard
    if not re.fullmatch(r"t_[0-9a-f]+", task_id):
        return _refuse("kanban_reclaim", {
            "refused": "malformed task_id (expected t_xxxxxxxx)", "task_id": task_id})
    now = int(time.time())
    con = _rw_connect(_kanban_db())
    state = None
    try:
        con.execute("begin immediate")
        pre = _preflight_rows(con, "id = ?", (task_id,))
        if not pre:
            return _refuse("kanban_reclaim", {
                "refused": "no task matches the predicate", "matched_rows": 0})
        if len(pre) != 1:
            return _refuse("kanban_reclaim", {
                "refused": "affected-row preflight matched more than one row",
                "matched_rows": len(pre), "matched_ids": [r["id"] for r in pre]})
        row = con.execute(
            "select status, claim_lock, worker_pid, current_run_id from tasks where id = ?",
            (task_id,)).fetchone()
        if dry_run:
            con.rollback()
            return _json({"task_id": task_id, "current_status": row["status"],
                          "claim_lock": row["claim_lock"],
                          "retry_status": _retry_status_for_run(con, task_id, row["current_run_id"]),
                          "dry_run": True})
        refusal, state = _reclaim_in_txn(con, task_id, reason, now)
        if refusal is not None:
            return _refuse("kanban_reclaim", refusal)
        con.commit()
    except sqlite3.Error as exc:
        try:
            con.rollback()
        except sqlite3.Error:
            pass
        return _fail("kanban_reclaim", exc)
    finally:
        con.close()

    if state is None:  # unreachable: a refusal returns inside the txn
        return _json({"task_id": task_id, "written": False,
                      "refused": "reclaim produced no state"})
    signalled = _signal_worker(int(state["prev_pid"]), state["prev_lock"] or "",
                               state["prev_started"]) if state["prev_pid"] else False
    scope_stopped = _stop_scope(task_id, state["run_closed"])
    return _json({"task_id": task_id, "written": True,
                  "retry_status": state["retry_status"],
                  "run_closed": state["run_closed"],
                  "worker_signalled": signalled, "scope_stopped": scope_stopped})


@mcp.tool(annotations=_WRITE)
def kanban_assign(
    task_id: P_TASK,
    assignee: Annotated[str, Field(
        description="Profile name to route the card to; empty string unassigns")] = "",
    reclaim: Annotated[bool, Field(
        description="Stop the current worker/scope first (required for a live-claimed running card)")] = False,
) -> str:
    """Assign or clear a card's assignee (route it to a Hermes profile).

    A live-claimed ``running`` card refuses unless ``reclaim=True`` (which stops
    the old worker + run scope first). Empty ``assignee`` unassigns.
    Returns JSON: {"task_id","assignee","written","reclaimed",
    "worker_signalled","scope_stopped"} or {"refused": "..."}.
    """
    guard = _require_operator("kanban_assign")
    if guard is not None:
        return guard
    if not re.fullmatch(r"t_[0-9a-f]+", task_id):
        return _refuse("kanban_assign", {
            "refused": "malformed task_id (expected t_xxxxxxxx)", "task_id": task_id})
    new_assignee = (assignee or "").strip() or None
    if new_assignee and len(new_assignee) > 120:
        return _refuse("kanban_assign", {"refused": "assignee is too long"})
    now = int(time.time())
    con = _rw_connect(_kanban_db())
    state = None
    try:
        con.execute("begin immediate")
        pre = _preflight_rows(con, "id = ?", (task_id,))
        if len(pre) != 1:
            return _refuse("kanban_assign", {
                "refused": "no task matches the predicate", "matched_rows": len(pre)})
        row = con.execute(
            "select status, claim_lock, worker_pid from tasks where id = ?",
            (task_id,)).fetchone()
        if reclaim:
            refusal, state = _reclaim_in_txn(con, task_id, "assign via mcp", now)
            if refusal is not None:
                return _refuse("kanban_assign", refusal)
        elif row["status"] == "running" and _claim_is_live(row):
            return _refuse("kanban_assign", {
                "refused": ("task is under a LIVE worker claim -- pass reclaim=True to "
                            "stop it first, or wait for it"),
                "task_id": task_id, "claim_lock": row["claim_lock"],
                "worker_pid": row["worker_pid"]})
        cur = con.execute("update tasks set assignee = ? where id = ?",
                          (new_assignee, task_id))
        if cur.rowcount != 1:
            con.rollback()
            return _refuse("kanban_assign", {"refused": "UPDATE rowcount != 1"})
        _insert_event(con, task_id, "assigned",
                      {"assignee": new_assignee, "actor": "mcp", "reclaimed": bool(reclaim)}, now)
        con.commit()
    except sqlite3.Error as exc:
        try:
            con.rollback()
        except sqlite3.Error:
            pass
        return _fail("kanban_assign", exc)
    finally:
        con.close()

    signalled = scope_stopped = False
    if state is not None:
        if state["prev_pid"]:
            signalled = _signal_worker(int(state["prev_pid"]), state["prev_lock"] or "",
                                       state["prev_started"])
        scope_stopped = _stop_scope(task_id, state["run_closed"])
    return _json({"task_id": task_id, "assignee": new_assignee, "written": True,
                  "reclaimed": bool(reclaim), "worker_signalled": signalled,
                  "scope_stopped": scope_stopped})


@mcp.tool(annotations=_WRITE)
def kanban_edit(
    task_id: P_TASK,
    title: Annotated[Optional[str], Field(description="New title (non-empty); omit to leave")] = None,
    body: Annotated[Optional[str], Field(description="New full card body; omit to leave")] = None,
    priority: Annotated[Optional[int], Field(description="New integer priority; omit to leave")] = None,
) -> str:
    """Edit a card's title, body, or priority (metadata only; no status change).

    Status/triage moves go through ``kanban_update_status``. Returns JSON:
    {"task_id","written","updated_fields":[...]} or {"refused": "..."}.
    """
    guard = _require_operator("kanban_edit")
    if guard is not None:
        return guard
    if not re.fullmatch(r"t_[0-9a-f]+", task_id):
        return _refuse("kanban_edit", {
            "refused": "malformed task_id (expected t_xxxxxxxx)", "task_id": task_id})
    if title is None and body is None and priority is None:
        return _refuse("kanban_edit", {
            "refused": "nothing to edit: pass title, body, and/or priority", "task_id": task_id})
    sets, vals, fields = [], [], []
    if title is not None:
        title = title.strip()
        if not title:
            return _refuse("kanban_edit", {"refused": "title cannot be empty", "task_id": task_id})
        sets.append("title = ?"); vals.append(title); fields.append("title")
    if body is not None:
        sets.append("body = ?"); vals.append(body); fields.append("body")
    if priority is not None:
        try:
            prio = int(priority)
        except (TypeError, ValueError):
            return _refuse("kanban_edit", {"refused": "priority must be an integer", "task_id": task_id})
        sets.append("priority = ?"); vals.append(prio); fields.append("priority")
    now = int(time.time())
    con = _rw_connect(_kanban_db())
    try:
        con.execute("begin immediate")
        pre = _preflight_rows(con, "id = ?", (task_id,))
        if len(pre) != 1:
            return _refuse("kanban_edit", {
                "refused": "no task matches the predicate", "matched_rows": len(pre)})
        cur = con.execute(
            f"update tasks set {', '.join(sets)} where id = ?", (*vals, task_id))
        if cur.rowcount != 1:
            con.rollback()
            return _refuse("kanban_edit", {"refused": "UPDATE rowcount != 1", "task_id": task_id})
        _insert_event(con, task_id, "edited", {"fields": fields, "actor": "mcp"}, now)
        con.commit()
    except sqlite3.Error as exc:
        try:
            con.rollback()
        except sqlite3.Error:
            pass
        return _fail("kanban_edit", exc)
    finally:
        con.close()
    return _json({"task_id": task_id, "written": True, "updated_fields": fields})


# --- CLI-parity gaps: per-task overrides, links, promote, reopen, attachments

# Mirror of hermes_constants.VALID_REASONING_EFFORTS (the venv cannot import it).
_REASONING_EFFORTS = ("minimal", "low", "medium", "high", "xhigh", "max", "ultra")


def _latest_event_payload(con, task_id: str, kind: str) -> dict:
    row = con.execute(
        "select payload from task_events where task_id = ? and kind = ? "
        "order by id desc limit 1", (task_id, kind)).fetchone()
    if row is None:
        return {}
    try:
        payload = json.loads(row["payload"] or "{}")
    except (TypeError, ValueError):
        return {}
    return payload if isinstance(payload, dict) else {}


def _promote_if_ready(con, task_id: str, now: int) -> bool:
    """Promote a todo/blocked task once its parents are all terminal (subset of
    recompute_ready), unless sticky/failure-capped."""
    row = con.execute(
        "select status, consecutive_failures, max_retries from tasks where id = ?",
        (task_id,)).fetchone()
    if row is None or row["status"] not in ("todo", "blocked"):
        return False
    if row["status"] == "blocked" and _sticky_block(con, task_id):
        return False
    limit = row["max_retries"]
    if limit is None:
        limit = DEFAULT_FAILURE_LIMIT
    if int(row["consecutive_failures"] or 0) >= int(limit):
        return False
    if _open_parents(con, task_id):
        return False
    con.execute("update tasks set status = 'ready' where id = ? and status = ?",
                (task_id, row["status"]))
    _insert_event(con, task_id, "promoted",
                  {"status": "ready", "reason": "dependency_removed", "actor": "mcp"}, now)
    return True


def _close_open_run(con, task_id: str, now: int, note: str):
    row = con.execute(
        "select id from task_runs where task_id = ? and ended_at is null "
        "order by id desc limit 1", (task_id,)).fetchone()
    if row is None:
        return None
    con.execute(
        "update task_runs set status = 'reclaimed', outcome = 'reclaimed', "
        "summary = ?, ended_at = ? where id = ? and ended_at is null",
        (note, now, row["id"]))
    return row["id"]


@mcp.tool(annotations=_WRITE)
def kanban_set_model(
    task_id: P_TASK,
    model: Annotated[str, Field(
        description="Model id override; empty string clears model AND provider")] = "",
    provider: Annotated[str, Field(
        description="Provider override; requires a non-empty model")] = "",
) -> str:
    """Set or clear a card's per-task model/provider override.

    Empty ``model`` clears both; a provider needs a model. Applies on the NEXT
    dispatch, so it is allowed while running (rate-limit recovery: set, reclaim).
    Refused on archived cards. Returns JSON: {"task_id","written",
    "model_override","provider_override"} or {"refused": "..."}.
    """
    guard = _require_operator("kanban_set_model")
    if guard is not None:
        return guard
    if not re.fullmatch(r"t_[0-9a-f]+", task_id):
        return _refuse("kanban_set_model", {
            "refused": "malformed task_id (expected t_xxxxxxxx)", "task_id": task_id})
    model_val = (model or "").strip() or None
    provider_val = (provider or "").strip() or None
    if provider_val and not model_val:
        return _refuse("kanban_set_model", {
            "refused": "provider_override requires a model_override", "task_id": task_id})
    now = int(time.time())
    con = _rw_connect(_kanban_db())
    try:
        con.execute("begin immediate")
        pre = _preflight_rows(con, "id = ?", (task_id,))
        if len(pre) != 1:
            return _refuse("kanban_set_model", {
                "refused": "no task matches the predicate", "matched_rows": len(pre)})
        row = con.execute("select status from tasks where id = ?", (task_id,)).fetchone()
        if row["status"] == "archived":
            return _refuse("kanban_set_model", {
                "refused": "cannot set model override on an archived task", "task_id": task_id})
        con.execute("update tasks set model_override = ?, provider_override = ? where id = ?",
                    (model_val, provider_val, task_id))
        _insert_event(con, task_id, "model_override_set",
                      {"model": model_val, "provider": provider_val, "actor": "mcp"}, now)
        con.commit()
    except sqlite3.Error as exc:
        try:
            con.rollback()
        except sqlite3.Error:
            pass
        return _fail("kanban_set_model", exc)
    finally:
        con.close()
    return _json({"task_id": task_id, "written": True, "model_override": model_val,
                  "provider_override": provider_val})


@mcp.tool(annotations=_WRITE)
def kanban_set_reasoning_effort(
    task_id: P_TASK,
    effort: Annotated[str, Field(description=(
        "Reasoning effort: empty=inherit profile, none=thinking off, or "
        "minimal/low/medium/high/xhigh/max/ultra"))] = "",
) -> str:
    """Set or clear a card's per-task reasoning effort.

    Empty = inherit the profile; ``none`` pins thinking off; otherwise one of
    minimal/low/medium/high/xhigh/max/ultra. Refused on archived cards.
    Returns JSON: {"task_id","written","reasoning_effort"} or {"refused": "..."}.
    """
    guard = _require_operator("kanban_set_reasoning_effort")
    if guard is not None:
        return guard
    if not re.fullmatch(r"t_[0-9a-f]+", task_id):
        return _refuse("kanban_set_reasoning_effort", {
            "refused": "malformed task_id (expected t_xxxxxxxx)", "task_id": task_id})
    value = (effort or "").strip().lower()
    if value and value != "none" and value not in _REASONING_EFFORTS:
        return _refuse("kanban_set_reasoning_effort", {
            "refused": f"reasoning_effort must be none or one of {list(_REASONING_EFFORTS)}",
            "task_id": task_id})
    stored = value or None
    now = int(time.time())
    con = _rw_connect(_kanban_db())
    try:
        con.execute("begin immediate")
        pre = _preflight_rows(con, "id = ?", (task_id,))
        if len(pre) != 1:
            return _refuse("kanban_set_reasoning_effort", {
                "refused": "no task matches the predicate", "matched_rows": len(pre)})
        row = con.execute("select status from tasks where id = ?", (task_id,)).fetchone()
        if row["status"] == "archived":
            return _refuse("kanban_set_reasoning_effort", {
                "refused": "cannot set reasoning effort on an archived task", "task_id": task_id})
        con.execute("update tasks set reasoning_effort = ? where id = ?", (stored, task_id))
        _insert_event(con, task_id, "reasoning_effort_set",
                      {"reasoning_effort": stored, "actor": "mcp"}, now)
        con.commit()
    except sqlite3.Error as exc:
        try:
            con.rollback()
        except sqlite3.Error:
            pass
        return _fail("kanban_set_reasoning_effort", exc)
    finally:
        con.close()
    return _json({"task_id": task_id, "written": True, "reasoning_effort": stored})


@mcp.tool(annotations=_WRITE)
def kanban_unlink(
    parent_id: Annotated[str, Field(description="Parent task id the edge comes from")],
    child_id: Annotated[str, Field(description="Child task id the edge pointed at")],
) -> str:
    """Remove a parent->child dependency edge.

    After removal the child is promoted to ready if its REMAINING parents are all
    terminal (otherwise it stays todo/blocked). Use to unblock a child gated on
    a parent you no longer require.
    Returns JSON: {"parent_id","child_id","removed","child_promoted"} or
    {"refused": "..."}.
    """
    guard = _require_operator("kanban_unlink")
    if guard is not None:
        return guard
    for name, value in (("parent_id", parent_id), ("child_id", child_id)):
        if not re.fullmatch(r"t_[0-9a-f]+", value or ""):
            return _refuse("kanban_unlink", {
                "refused": f"malformed {name} (expected t_xxxxxxxx)", name: value})
    now = int(time.time())
    con = _rw_connect(_kanban_db())
    promoted = False
    try:
        con.execute("begin immediate")
        pre = _preflight_rows(con, "id IN (?, ?)", (parent_id, child_id))
        if len(pre) != 2:
            return _refuse("kanban_unlink", {
                "refused": "both ids must exist", "matched_rows": len(pre),
                "matched_ids": [r["id"] for r in pre]})
        cur = con.execute(
            "delete from task_links where parent_id = ? and child_id = ?",
            (parent_id, child_id))
        if cur.rowcount < 1:
            return _refuse("kanban_unlink", {
                "refused": "link not found", "parent_id": parent_id, "child_id": child_id})
        _insert_event(con, child_id, "unlinked",
                      {"parent": parent_id, "child": child_id, "actor": "mcp"}, now)
        promoted = _promote_if_ready(con, child_id, now)
        con.commit()
    except sqlite3.Error as exc:
        try:
            con.rollback()
        except sqlite3.Error:
            pass
        return _fail("kanban_unlink", exc)
    finally:
        con.close()
    return _json({"parent_id": parent_id, "child_id": child_id, "removed": True,
                  "child_promoted": promoted})


@mcp.tool(annotations=_WRITE)
def kanban_promote(
    task_id: P_TASK,
    reason: Annotated[str, Field(description="Reason recorded on the promoted_manual event")] = "",
    dry_run: Annotated[bool, Field(description="Validate only; return whether it would promote")] = False,
) -> str:
    """Manually promote a todo/blocked card to ready (operator recovery path).

    Refused while any parent is unfinished (the ready->running claim re-checks
    parents, so promotion cannot bypass them) or if the card is not todo/blocked.
    dry_run validates only. Returns JSON: {"task_id","written","status":"ready"}
    or {"refused": "..."} (with open_parents when gated).
    """
    guard = _require_operator("kanban_promote")
    if guard is not None:
        return guard
    if not re.fullmatch(r"t_[0-9a-f]+", task_id):
        return _refuse("kanban_promote", {
            "refused": "malformed task_id (expected t_xxxxxxxx)", "task_id": task_id})
    now = int(time.time())
    con = _rw_connect(_kanban_db())
    try:
        con.execute("begin immediate")
        pre = _preflight_rows(con, "id = ?", (task_id,))
        if len(pre) != 1:
            return _refuse("kanban_promote", {
                "refused": "no task matches the predicate", "matched_rows": len(pre)})
        row = con.execute("select status from tasks where id = ?", (task_id,)).fetchone()
        cur_status = row["status"]
        if cur_status not in ("todo", "blocked"):
            return _refuse("kanban_promote", {
                "refused": f"task is {cur_status!r}; promote only applies to todo/blocked",
                "task_id": task_id})
        opens = _open_parents(con, task_id)
        if opens:
            return _refuse("kanban_promote", {
                "refused": "unsatisfied parent dependencies (complete the parents or unlink)",
                "task_id": task_id,
                "open_parents": [{"id": p["id"], "status": p["status"]} for p in opens]})
        if dry_run:
            con.rollback()
            return _json({"task_id": task_id, "would_promote_to": "ready", "dry_run": True})
        cur = con.execute(
            "update tasks set status = 'ready' where id = ? and status in ('todo', 'blocked')",
            (task_id,))
        if cur.rowcount != 1:
            con.rollback()
            return _refuse("kanban_promote", {"refused": "status changed during promotion"})
        _insert_event(con, task_id, "promoted_manual",
                      {"actor": "mcp", "reason": reason or None}, now)
        con.commit()
    except sqlite3.Error as exc:
        try:
            con.rollback()
        except sqlite3.Error:
            pass
        return _fail("kanban_promote", exc)
    finally:
        con.close()
    return _json({"task_id": task_id, "written": True, "status": "ready"})


@mcp.tool(annotations=_WRITE)
def kanban_reopen_review(task_id: P_TASK) -> str:
    """Send a card in ``review`` back to its implementer to re-run.

    ``review`` -> ready (or todo when parents are unfinished); restores the
    implementer from the ``review_requested`` event, closes any leaked reviewer
    run and stops its scope. Refused unless the card is in ``review``.
    Returns JSON: {"task_id","written","status","worker_signalled",
    "scope_stopped"} or {"refused": "..."}.
    """
    guard = _require_operator("kanban_reopen_review")
    if guard is not None:
        return guard
    if not re.fullmatch(r"t_[0-9a-f]+", task_id):
        return _refuse("kanban_reopen_review", {
            "refused": "malformed task_id (expected t_xxxxxxxx)", "task_id": task_id})
    now = int(time.time())
    con = _rw_connect(_kanban_db())
    run_closed = None
    prev_pid = prev_lock = prev_started = None
    landing = None
    try:
        con.execute("begin immediate")
        pre = _preflight_rows(con, "id = ?", (task_id,))
        if len(pre) != 1:
            return _refuse("kanban_reopen_review", {
                "refused": "no task matches the predicate", "matched_rows": len(pre)})
        row = con.execute(
            "select status, worker_pid, claim_lock, worker_started_at from tasks where id = ?",
            (task_id,)).fetchone()
        if row["status"] != "review":
            return _refuse("kanban_reopen_review", {
                "refused": f"task is {row['status']!r}; reopen-review only applies to 'review'",
                "task_id": task_id})
        prev_pid, prev_lock, prev_started = (
            row["worker_pid"], row["claim_lock"], row["worker_started_at"])
        run_closed = _close_open_run(con, task_id, now, "invariant recovery on review reopen via mcp")
        landing = "todo" if _open_parents(con, task_id) else "ready"
        handoff = _latest_event_payload(con, task_id, "review_requested")
        implementer = handoff.get("implementer")
        implementer = (implementer.strip() if isinstance(implementer, str)
                       and implementer.strip() else None)
        set_sql = ("update tasks set status = ?, current_run_id = NULL, claim_lock = NULL, "
                   "claim_expires = NULL, worker_pid = NULL, worker_started_at = NULL")
        params: list[Any] = [landing]
        if implementer:
            set_sql += ", assignee = ?"
            params.append(implementer)
        params.append(task_id)
        cur = con.execute(set_sql + " where id = ? and status = 'review'", params)
        if cur.rowcount != 1:
            con.rollback()
            return _refuse("kanban_reopen_review", {"refused": "review reopen raced another writer"})
        _insert_event(con, task_id, "review_reopened",
                      {"status": landing, "implementer": implementer, "actor": "mcp"}, now)
        con.commit()
    except sqlite3.Error as exc:
        try:
            con.rollback()
        except sqlite3.Error:
            pass
        return _fail("kanban_reopen_review", exc)
    finally:
        con.close()

    signalled = False
    if prev_pid:
        signalled = _signal_worker(int(prev_pid), prev_lock or "", prev_started)
    scope_stopped = _stop_scope(task_id, run_closed)
    return _json({"task_id": task_id, "written": True, "status": landing,
                  "worker_signalled": signalled, "scope_stopped": scope_stopped})


@mcp.tool(annotations=_DESTRUCTIVE)
def kanban_attach_rm(
    attachment_id: Annotated[int, Field(description="Numeric attachment id (from the attachments list)")],
) -> str:
    """Delete a task attachment by id; removes the stored blob when no other
    attachment references it.

    Returns JSON: {"attachment_id","task_id","filename","removed",
    "blob_removed"} or {"refused": "..."}.
    """
    guard = _require_operator("kanban_attach_rm")
    if guard is not None:
        return guard
    try:
        att_id = int(attachment_id)
    except (TypeError, ValueError):
        return _refuse("kanban_attach_rm", {"refused": "attachment_id must be an integer"})
    now = int(time.time())
    con = _rw_connect(_kanban_db())
    att = None
    shared_blob = True
    try:
        con.execute("begin immediate")
        att = con.execute(
            "select id, task_id, filename, stored_path from task_attachments where id = ?",
            (att_id,)).fetchone()
        if att is None:
            return _refuse("kanban_attach_rm", {"refused": "no attachment with that id",
                                                "attachment_id": att_id})
        con.execute("delete from task_attachments where id = ?", (att_id,))
        shared_blob = con.execute(
            "select 1 from task_attachments where stored_path = ? limit 1",
            (att["stored_path"],)).fetchone() is not None
        _insert_event(con, att["task_id"], "attachment_removed",
                      {"filename": att["filename"], "actor": "mcp"}, now)
        con.commit()
    except sqlite3.Error as exc:
        try:
            con.rollback()
        except sqlite3.Error:
            pass
        return _fail("kanban_attach_rm", exc)
    finally:
        con.close()
    if not shared_blob and att["stored_path"]:
        try:
            Path(att["stored_path"]).unlink()
        except OSError:
            pass
    return _json({"attachment_id": att_id, "task_id": att["task_id"],
                  "filename": att["filename"], "removed": True,
                  "blob_removed": not shared_blob})


if __name__ == "__main__":
    _log("serving kanban tools (reads + guarded writes) on stdio")
    mcp.run(transport="stdio")
