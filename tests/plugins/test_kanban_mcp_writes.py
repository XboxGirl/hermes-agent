# -*- coding: utf-8 -*-
"""Guard tests for the kanban MCP write surface (plugins/kanban/mcp_server.py).

Runs the server module against a throwaway sqlite DB with the real schema
shape and exercises every guard added after the 2026-11-30 bulk-UPDATE
incident:

- affected-row preflight refuses when the WHERE would be broad (count + ids)
- transition matrix refusals (unknown target, disallowed move, archived terminal)
- empty-result refusal on done + the reason-flagged override
- completed_at is a unix INT (never TEXT) and is nulled when leaving done
- audit task_events row (kind='status', actor='mcp', before/after)
- dry_run writes nothing
- kanban_query allowlist (unknown shape refused, fixed templates only)

Requires the `mcp` package; on this box that lives in the kanban MCP venv
(/home/hermes/.hermes/mcp-kanban/venv). Skipped elsewhere.
"""

from __future__ import annotations

import importlib.util
import json
import os
import socket
import sqlite3
import sys
import time
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SERVER_PATH = REPO_ROOT / "plugins" / "kanban" / "mcp_server.py"
MCP_SITE_DEFAULT = "/home/hermes/.hermes/mcp-kanban/venv/lib/python3.12/site-packages"


def _import_server_module(tmp_path: Path):
    site = os.environ.get("KANBAN_MCP_VENV_SITE", MCP_SITE_DEFAULT)
    if site not in sys.path:
        sys.path.insert(0, site)
    pytest.importorskip("mcp")
    spec = importlib.util.spec_from_file_location(
        f"kanban_mcp_server_test_{int(time.time()*1e6) % 10**9}", SERVER_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


SCHEMA = """
CREATE TABLE tasks (
    id TEXT PRIMARY KEY, title TEXT, body TEXT, assignee TEXT, status TEXT,
    priority INTEGER DEFAULT 3, created_by TEXT, created_at INTEGER,
    started_at INTEGER, completed_at INTEGER, result TEXT,
    current_run_id INTEGER, claim_lock TEXT, claim_expires INTEGER,
    worker_pid INTEGER, worker_started_at INTEGER,
    workspace_kind TEXT, workspace_path TEXT, branch_name TEXT, tenant TEXT,
    consecutive_failures INTEGER DEFAULT 0, last_failure_error TEXT,
    block_kind TEXT, block_recurrences INTEGER DEFAULT 0, max_retries INTEGER,
    last_heartbeat_at INTEGER, model_override TEXT, provider_override TEXT,
    reasoning_effort TEXT
);
CREATE TABLE task_links (
    parent_id TEXT NOT NULL, child_id TEXT NOT NULL,
    PRIMARY KEY (parent_id, child_id)
);
CREATE TABLE task_attachments (
    id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT, filename TEXT,
    stored_path TEXT, content_type TEXT, size INTEGER, uploaded_by TEXT,
    created_at INTEGER
);
CREATE TABLE task_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT NOT NULL,
    run_id INTEGER, kind TEXT NOT NULL, payload TEXT, created_at INTEGER NOT NULL
);
CREATE TABLE task_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT, profile TEXT,
    step_key TEXT, status TEXT, started_at INTEGER, ended_at INTEGER,
    outcome TEXT, error TEXT, summary TEXT, metadata TEXT
);
"""


@pytest.fixture()
def board(tmp_path):
    db = tmp_path / "kanban.db"
    con = sqlite3.connect(db)
    con.executescript(SCHEMA)
    now = int(time.time())
    rows = [
        ("t_00000001", "throwaway alpha", "body", "opencode", "running", 5, now, None, "partial result"),
        ("t_00000002", "throwaway beta", "body", "opencode", "ready", 5, now, None, None),
        ("t_00000003", "unrelated gamma", "body", "implementer", "ready", 4, now, None, None),
    ]
    con.executemany(
        "insert into tasks (id, title, body, assignee, status, priority, created_at, "
        "completed_at, result) values (?,?,?,?,?,?,?,?,?)", rows)
    con.commit()
    con.close()
    return db


@pytest.fixture()
def srv(board, monkeypatch):
    mod = _import_server_module(board.parent)
    # Paths are resolved at call time (HX005); override the resolver.
    monkeypatch.setattr(mod, "_kanban_db", lambda: str(board))
    return mod


def _rows(board, sql, params=()):
    con = sqlite3.connect(board)
    con.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in con.execute(sql, params).fetchall()]
    finally:
        con.close()


# -- the incident's exact failure shape: a broad WHERE would touch >1 row ----

def test_preflight_refuses_broad_where(srv):
    """The preflight helper, fed the SAME broad predicate a raw bulk UPDATE
    would have carried (the incident had none at all), surfaces every row it
    would touch so the tool can refuse with count + ids."""
    con = sqlite3.connect(srv.KANBAN_DB)
    con.row_factory = sqlite3.Row
    try:
        hit = srv._preflight_rows(con, "status = ?", ("ready",))
    finally:
        con.close()
    assert len(hit) == 2  # both ready rows would be touched
    assert sorted(r["id"] for r in hit) == ["t_00000002", "t_00000003"]
    verdict = json.loads(srv._refuse("kanban_update_status", {
        "refused": "affected-row preflight: more than one row",
        "matched_rows": len(hit), "matched_ids": [r["id"] for r in hit]}))
    assert verdict["refused"].startswith("affected-row preflight")
    assert verdict["matched_rows"] == 2


def test_tool_predicate_is_always_single_id(srv):
    con = sqlite3.connect(srv.KANBAN_DB)
    con.row_factory = sqlite3.Row
    try:
        hit = srv._preflight_rows(con, "id = ?", ("t_00000001",))
        assert len(hit) == 1
    finally:
        con.close()


def test_update_unknown_id_refused(srv):
    out = json.loads(srv.kanban_update_status("t_ffffffff", "ready"))
    assert out["refused"] == "no task matches the predicate"
    assert out["matched_rows"] == 0


# -- transition matrix --------------------------------------------------------

def test_matrix_mirrors_kernel():
    import importlib
    try:
        wf = importlib.import_module("hermes_cli.kanban_workflow")
    except ImportError:
        pytest.skip("hermes_cli not importable in this environment")
    kernel = {src: frozenset(dsts) for src, dsts in wf.DEFAULT_WORKFLOW.manual.items()}
    copied = {src: frozenset(dsts) for src, dsts in srv_module_status_transitions().items()}
    assert copied == kernel


def srv_module_status_transitions():
    spec = importlib.util.spec_from_file_location("kmcp_matrix", SERVER_PATH)
    mod = importlib.util.module_from_spec(spec)
    site = os.environ.get("KANBAN_MCP_VENV_SITE", MCP_SITE_DEFAULT)
    if site not in sys.path:
        sys.path.insert(0, site)
    pytest.importorskip("mcp")
    spec.loader.exec_module(mod)
    return mod.STATUS_TRANSITIONS


def test_unknown_target_status_refused(srv):
    out = json.loads(srv.kanban_update_status("t_00000001", "frobnicate"))
    assert out["refused"] == "unknown target status"
    assert "running" in out["allowed_statuses"]


def test_disallowed_transition_refused_lists_allowed(srv, board):
    con = sqlite3.connect(board)
    con.execute("update tasks set status='triage' where id='t_00000001'")
    con.commit()
    con.close()
    out = json.loads(srv.kanban_update_status("t_00000001", "done"))
    assert out["refused"].startswith("transition not allowed")
    assert out["current_status"] == "triage"
    assert out["allowed_from_current"] == ["ready", "todo"]
    row = _rows(board, "select status from tasks where id='t_00000001'")[0]
    assert row["status"] == "triage"


def test_no_same_status_noop(srv):
    out = json.loads(srv.kanban_update_status("t_00000001", "running"))
    assert "not allowed by the board's move matrix" in out["refused"]
    assert "done" in out["allowed_from_current"]


def test_archived_is_terminal_except_restore(srv, board):
    con = sqlite3.connect(board)
    con.execute("update tasks set status='archived' where id='t_00000001'")
    con.commit()
    con.close()
    out = json.loads(srv.kanban_update_status("t_00000001", "running"))
    assert out["refused"].startswith("transition not allowed")
    out2 = json.loads(srv.kanban_update_status("t_00000001", "todo"))  # explicit restore
    assert out2.get("written") is True


def test_archiving_allowed_from_any_live_status(srv):
    out = json.loads(srv.kanban_update_status("t_00000001", "archived",
                                              reason="throwaway card retired"))
    assert out.get("written") is True and out["to_status"] == "archived"


# -- empty-result discipline ---------------------------------------------------

def test_done_with_empty_result_refused(srv, board):
    con = sqlite3.connect(board)
    con.execute("update tasks set status='running' where id='t_00000002'")
    con.commit()
    con.close()
    out = json.loads(srv.kanban_update_status("t_00000002", "done"))
    assert "empty result string" in out["refused"]
    row = _rows(board, "select status from tasks where id='t_00000002'")[0]
    assert row["status"] == "running"  # nothing written


def test_done_empty_result_override_needs_reason(srv, board):
    out = json.loads(srv.kanban_update_status(
        "t_00000002", "done", allow_empty_result=True, reason=""))
    assert "override requires a non-empty reason" in out["refused"]
    out2 = json.loads(srv.kanban_update_status(
        "t_00000002", "done", allow_empty_result=True,
        reason="orchestrator archive sweep: card superseded by t_00000003"))
    assert out2.get("written") is True


def test_done_with_result_passes(srv):
    out = json.loads(srv.kanban_update_status("t_00000001", "done"))
    assert out.get("written") is True and out["rows_affected"] == 1


# -- completed_at type discipline ----------------------------------------------

def test_completed_at_is_unix_int(srv, board):
    before = int(time.time())
    out = json.loads(srv.kanban_update_status("t_00000001", "done"))
    assert out.get("written") is True
    row = _rows(board, "select completed_at, typeof(completed_at) t from tasks "
                       "where id='t_00000001'")[0]
    assert row["t"] == "integer"
    assert isinstance(row["completed_at"], int) and abs(row["completed_at"] - before) < 60


def test_leaving_done_nulls_completed_at(srv, board):
    srv.kanban_update_status("t_00000001", "done")
    out = json.loads(srv.kanban_update_status("t_00000001", "todo"))
    assert out.get("written") is True
    row = _rows(board, "select completed_at from tasks where id='t_00000001'")[0]
    assert row["completed_at"] is None


def test_text_completed_at_rejected_by_postwrite_check(srv, board, monkeypatch):
    """Force an ISO-text stamp into the write path (the 2026-11-24 web-board-500
    shape) and prove the post-write type check rolls the transaction back.
    Note: numeric-looking text would be silently coerced to INTEGER by the
    column's affinity, so the regression simulated here is a datetime TEXT
    stamp, which stays TEXT and must trip the check."""
    monkeypatch.setattr(srv, "_completed_at_for",
                        lambda s, now: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)))
    out = json.loads(srv.kanban_update_status("t_00000001", "done"))
    assert out["refused"].startswith("post-write type check failed")
    assert out["completed_at_sqlite_typeof"] == "text"
    row = _rows(board, "select status, completed_at from tasks where id='t_00000001'")[0]
    assert row["status"] == "running"  # rolled back, nothing written


# -- live-claim fence + run bookkeeping -----------------------------------------

def _seed_live_claim(board, task_id="t_00000001", pid=999999):
    con = sqlite3.connect(board)
    con.execute("update tasks set status='running', claim_lock=?, worker_pid=?, "
                "current_run_id=42 where id=?", (f"{socket.gethostname()}:1234", pid, task_id))
    con.execute("insert into task_runs (id, task_id, profile, status, started_at) "
                "values (42, ?, 'opencode', 'running', ?)", (task_id, int(time.time())))
    con.commit()
    con.close()


def test_live_claim_blocks_transition(srv, board, monkeypatch):
    _seed_live_claim(board)
    monkeypatch.setattr(srv.os, "kill", lambda p, s: None)  # simulate a live pid
    out = json.loads(srv.kanban_update_status("t_00000001", "blocked"))
    assert out["refused"].startswith("task is under a LIVE worker claim")
    row = _rows(board, "select status from tasks where id='t_00000001'")[0]
    assert row["status"] == "running"


def test_live_claim_force_needs_reason(srv, board, monkeypatch):
    _seed_live_claim(board)
    monkeypatch.setattr(srv.os, "kill", lambda p, s: None)
    out = json.loads(srv.kanban_update_status("t_00000001", "blocked", force=True))
    assert "force override of a live claim requires a non-empty reason" in out["refused"]
    out2 = json.loads(srv.kanban_update_status(
        "t_00000001", "blocked", force=True,
        reason="operator override: worker wedged, reclaiming via mcp"))
    assert out2.get("written") is True


def test_dead_claim_does_not_fence(srv, board):
    _seed_live_claim(board)  # pid 999999 is not alive
    out = json.loads(srv.kanban_update_status("t_00000001", "blocked",
                                              reason="dead claim swept"))
    assert out.get("written") is True
    assert out["claim_cleared"] is True


def test_archiving_closes_open_run_and_claim(srv, board):
    _seed_live_claim(board, task_id="t_00000002")
    out = json.loads(srv.kanban_update_status("t_00000002", "archived",
                                              reason="retiring wedged card"))
    assert out.get("written") is True and out["run_closed"] == 42
    run = _rows(board, "select status, outcome, ended_at from task_runs where id=42")[0]
    assert run["status"] == "reclaimed" and run["ended_at"] is not None
    task = _rows(board, "select status, claim_lock, current_run_id from tasks "
                        "where id='t_00000002'")[0]
    assert task["status"] == "archived" and task["claim_lock"] is None
    assert task["current_run_id"] is None


def test_non_running_transition_keeps_run_bookkeeping(srv, board):
    out = json.loads(srv.kanban_update_status("t_00000002", "todo",
                                              reason="requeue"))
    assert out.get("written") is True and out["claim_cleared"] is False
    assert out["run_closed"] is None


# -- audit event ---------------------------------------------------------------

def test_audit_event_row_written(srv, board):
    """A completion writes the kernel's canonical 'completed' event (with the
    mcp audit fields), not the generic status row, so the notifier wakes once."""
    out = json.loads(srv.kanban_update_status("t_00000001", "done", reason="unit test"))
    assert out.get("written") is True
    events = _rows(board, "select kind, payload, created_at from task_events "
                          "where task_id='t_00000001' and kind='completed'")
    assert len(events) == 1
    payload = json.loads(events[0]["payload"])
    assert payload["from"] == "running" and payload["status"] == "done"
    assert payload["actor"] == "mcp" and payload["reason"] == "unit test"
    assert isinstance(events[0]["created_at"], int)
    assert _rows(board, "select id from task_events "
                        "where task_id='t_00000001' and kind='status'") == []


def test_refused_transition_writes_no_event(srv, board):
    srv.kanban_update_status("t_00000001", "frobnicate")
    events = _rows(board, "select id from task_events where task_id='t_00000001'")
    assert events == []


# -- dry run --------------------------------------------------------------------

def test_dry_run_writes_nothing(srv, board):
    out = json.loads(srv.kanban_update_status("t_00000001", "done", dry_run=True))
    assert out["dry_run"] is True and out["from_status"] == "running"
    assert out["to_status"] == "done" and out["completed_at_would_be"]
    row = _rows(board, "select status, completed_at from tasks where id='t_00000001'")[0]
    assert row["status"] == "running" and row["completed_at"] is None
    assert _rows(board, "select id from task_events") == []


# -- query allowlist --------------------------------------------------------------

def test_query_unknown_shape_refused(srv):
    out = json.loads(srv.kanban_query("select * from tasks"))
    assert out["refused"].startswith("unknown shape")
    assert "by_id" in out["allowed_shapes"]


def test_query_shapes(srv):
    counts = json.loads(srv.kanban_query("board_counts"))
    assert counts["counts"] == {"running": 1, "ready": 2}
    one = json.loads(srv.kanban_query("by_id", task_id="t_00000001"))
    assert one["count"] == 1 and one["rows"][0]["id"] == "t_00000001"
    ready = json.loads(srv.kanban_query("by_status", status="ready"))
    assert ready["count"] == 2
    byp = json.loads(srv.kanban_query("by_status", status="ready", limit=1))
    assert byp["rows"][0]["priority"] == 5  # priority desc ordering
    txt = json.loads(srv.kanban_query("by_text", text="throwaway"))
    assert txt["count"] == 2
    ev = json.loads(srv.kanban_query("events", task_id="t_00000001"))
    assert ev["count"] == 0
    recent = json.loads(srv.kanban_query("recent_completed"))
    assert recent["count"] == 0


def test_query_missing_required_param_refused(srv):
    out = json.loads(srv.kanban_query("by_id"))
    assert "requires parameter" in out["refused"]


def test_malformed_task_id_refused(srv):
    out = json.loads(srv.kanban_update_status("not-an-id; drop table tasks", "done"))
    assert out["refused"] == "malformed task_id (expected t_xxxxxxxx)"


# -- kernel-semantics parity (2026-12-08 lane/runtime defect sweep) -----------

def _kernel_sticky(board, task_id):
    from hermes_cli import kanban_db as kb
    con = sqlite3.connect(board)
    con.row_factory = sqlite3.Row
    try:
        return kb._has_sticky_block(con, task_id)
    finally:
        con.close()


def test_block_emits_canonical_event_and_is_sticky(srv, board):
    """MCP block must (a) emit the kernel's 'blocked' event and (b) make
    ``_has_sticky_block`` see it — otherwise recompute_ready promotes it back."""
    out = json.loads(srv.kanban_update_status("t_00000002", "blocked", reason="operator stop"))
    assert out.get("written") is True
    kinds = [r["kind"] for r in _rows(
        board, "select kind from task_events where task_id='t_00000002' order by id")]
    assert "blocked" in kinds and "status" not in kinds
    assert _kernel_sticky(board, "t_00000002") is True


def test_block_then_ready_is_not_sticky(srv, board):
    srv.kanban_update_status("t_00000002", "blocked", reason="park")
    out = json.loads(srv.kanban_update_status("t_00000002", "ready", reason="resume"))
    assert out.get("written") is True
    assert _kernel_sticky(board, "t_00000002") is False


def test_ready_refuses_while_parent_is_open(srv, board):
    con = sqlite3.connect(board)
    con.execute("update tasks set status='todo' where id='t_00000002'")
    con.execute("insert into task_links (parent_id, child_id) values ('t_00000003', 't_00000002')")
    con.commit()
    con.close()
    out = json.loads(srv.kanban_update_status("t_00000002", "ready"))
    assert out["refused"].startswith("cannot move to 'ready'")
    assert out["open_parents"][0]["id"] == "t_00000003"
    assert _rows(board, "select status from tasks where id='t_00000002'")[0]["status"] == "todo"


def test_done_refuses_while_parent_is_open(srv, board):
    con = sqlite3.connect(board)
    con.execute("insert into task_links (parent_id, child_id) values ('t_00000003', 't_00000002')")
    con.commit()
    con.close()
    out = json.loads(srv.kanban_update_status("t_00000002", "done", result="premature"))
    assert out["refused"].startswith("cannot move to 'done'")
    assert _rows(board, "select status from tasks where id='t_00000002'")[0]["status"] == "ready"


def test_done_clears_block_and_failure_bookkeeping(srv, board):
    con = sqlite3.connect(board)
    con.execute(
        "update tasks set status='blocked', block_kind='needs_input', block_recurrences=2, "
        "consecutive_failures=5, last_failure_error='boom' where id='t_00000002'")
    con.commit()
    con.close()
    out = json.loads(srv.kanban_update_status("t_00000002", "done", result="landed"))
    assert out.get("written") is True
    row = _rows(board, "select status, block_kind, block_recurrences, consecutive_failures, "
                       "last_failure_error from tasks where id='t_00000002'")[0]
    assert row["status"] == "done"
    assert row["block_kind"] is None and row["block_recurrences"] == 0
    assert row["consecutive_failures"] == 0 and row["last_failure_error"] is None


def test_running_to_ready_resumes_reviewer_run(srv, board):
    con = sqlite3.connect(board)
    con.execute("update tasks set status='running', current_run_id=42 where id='t_00000001'")
    con.execute(
        "insert into task_events (task_id, run_id, kind, payload, created_at) "
        "values ('t_00000001', 42, 'claimed', ?, ?)",
        (json.dumps({"source_status": "review"}), int(time.time())))
    con.commit()
    con.close()
    out = json.loads(srv.kanban_update_status("t_00000001", "ready"))
    assert out.get("written") is True and out["effective_status"] == "review"
    assert _rows(board, "select status from tasks where id='t_00000001'")[0]["status"] == "review"


def test_force_stop_signals_host_local_worker(srv, board, monkeypatch):
    _seed_live_claim(board)
    monkeypatch.setattr(srv.os, "kill", lambda p, s: None)
    calls = []
    monkeypatch.setattr(
        srv, "_signal_worker",
        lambda pid, lock, started_at=None: calls.append((int(pid), lock)) or True)
    out = json.loads(srv.kanban_update_status(
        "t_00000001", "blocked", force=True, reason="worker wedged"))
    assert out.get("written") is True and out["worker_signalled"] is True
    assert calls and calls[0][0] == 999999


def test_done_emits_completed_event(srv, board):
    srv.kanban_update_status("t_00000001", "done", result="ok")
    kinds = [r["kind"] for r in _rows(
        board, "select kind from task_events where task_id='t_00000001' order by id")]
    assert "completed" in kinds


def test_archive_reaps_managed_scratch_workspace(srv, board):
    ws = Path(srv._scratch_root()) / "ws_t_00000002"
    ws.mkdir(parents=True)
    con = sqlite3.connect(board)
    con.execute("update tasks set workspace_kind='scratch', workspace_path=? where id='t_00000002'",
                (str(ws),))
    con.commit()
    con.close()
    out = json.loads(srv.kanban_update_status("t_00000002", "archived", reason="retire"))
    assert out.get("written") is True and out["workspace_reaped"] is True
    assert not ws.exists()


def test_archive_preserves_opencode_task_dir(srv, board):
    ws = Path(srv._opencode_dir()) / "t_00000002" / "wt"
    ws.mkdir(parents=True)
    con = sqlite3.connect(board)
    con.execute("update tasks set workspace_kind='scratch', workspace_path=? where id='t_00000002'",
                (str(ws),))
    con.commit()
    con.close()
    out = json.loads(srv.kanban_update_status("t_00000002", "archived", reason="retire"))
    assert out.get("written") is True and out["workspace_reaped"] is False
    assert ws.exists()


def test_bad_limit_is_clamped_not_raised(srv):
    out = json.loads(srv.kanban_comments("t_00000001", limit="not-an-int"))
    assert isinstance(out, list)


# -- operator-surface gaps (default-profile MCP only) -------------------------

def test_events_since_cursor(srv):
    srv.kanban_update_status("t_00000001", "blocked", reason="park")
    first = json.loads(srv.kanban_events_since("t_00000001", 0, 50))
    assert first["count"] >= 1 and any(e["kind"] == "blocked" for e in first["events"])
    second = json.loads(srv.kanban_events_since("t_00000001", first["next_after"], 50))
    assert second["count"] == 0


def test_diagnostics_shape(srv):
    out = json.loads(srv.kanban_diagnostics())
    assert set(out["counts"]) == {
        "stale_claims", "dead_running", "blocked_loops", "leftover_scopes"}


def test_reclaim_running_restores_ready_and_stops_worker(srv, board, monkeypatch):
    _seed_live_claim(board, task_id="t_00000001")
    monkeypatch.setattr(srv, "_signal_worker", lambda *a, **k: True)
    monkeypatch.setattr(srv, "_stop_scope", lambda *a, **k: True)
    out = json.loads(srv.kanban_reclaim("t_00000001", reason="operator reclaim"))
    assert out["written"] is True and out["retry_status"] == "ready"
    assert out["run_closed"] == 42 and out["worker_signalled"] and out["scope_stopped"]
    row = _rows(board, "select status, claim_lock, worker_pid from tasks "
                       "where id='t_00000001'")[0]
    assert row["status"] == "ready" and row["claim_lock"] is None and row["worker_pid"] is None


def test_assign_and_edit(srv, board):
    assert json.loads(srv.kanban_assign("t_00000002", assignee="implementer"))["written"] is True
    assert _rows(board, "select assignee from tasks where id='t_00000002'")[0]["assignee"] == "implementer"
    assert json.loads(srv.kanban_edit(
        "t_00000002", title="edited", priority=1))["updated_fields"] == ["title", "priority"]
    row = _rows(board, "select title, priority from tasks where id='t_00000002'")[0]
    assert row["title"] == "edited" and row["priority"] == 1


def test_writes_refused_inside_a_kanban_card(srv, monkeypatch):
    """This MCP is the default-profile operator surface; a write from a worker
    (HERMES_KANBAN_TASK set) must be refused, not silently mutate the board."""
    monkeypatch.setenv("HERMES_KANBAN_TASK", "t_worker")
    out = json.loads(srv.kanban_edit("t_00000002", title="nope"))
    assert "default-profile operator surface" in out["refused"]
    assert json.loads(srv.kanban_reclaim("t_00000002"))["refused"].endswith("kanban_* tools")


def test_set_model_and_reasoning_effort(srv, board):
    out = json.loads(srv.kanban_set_model("t_00000002", model="deepseek-chat", provider="deepseek"))
    row = _rows(board, "select model_override, provider_override from tasks where id='t_00000002'")[0]
    assert out["written"] is True and row["model_override"] == "deepseek-chat"
    assert row["provider_override"] == "deepseek"
    refused = json.loads(srv.kanban_set_model("t_00000002", provider="x"))
    assert "requires a model_override" in refused["refused"]
    srv.kanban_set_model("t_00000002", model="")
    row = _rows(board, "select model_override, provider_override from tasks where id='t_00000002'")[0]
    assert row["model_override"] is None and row["provider_override"] is None
    srv.kanban_set_reasoning_effort("t_00000002", effort="high")
    assert _rows(board, "select reasoning_effort from tasks where id='t_00000002'")[0]["reasoning_effort"] == "high"
    bad = json.loads(srv.kanban_set_reasoning_effort("t_00000002", effort="bogus"))
    assert "reasoning_effort must be" in bad["refused"]


def test_unlink_promotes_only_when_no_open_parent_remains(srv, board):
    con = sqlite3.connect(board)
    con.execute("update tasks set status='todo' where id='t_00000002'")
    con.executemany(
        "insert into task_links (parent_id, child_id) values (?, 't_00000002')",
        [("t_00000003",), ("t_00000001",)])
    con.commit()
    con.close()
    out = json.loads(srv.kanban_unlink("t_00000003", "t_00000002"))
    assert out["removed"] is True and out["child_promoted"] is False  # t_00000001 still open
    assert _rows(board, "select status from tasks where id='t_00000002'")[0]["status"] == "todo"
    out = json.loads(srv.kanban_unlink("t_00000001", "t_00000002"))
    assert out["removed"] is True and out["child_promoted"] is True
    assert _rows(board, "select status from tasks where id='t_00000002'")[0]["status"] == "ready"


def test_promote_refuses_open_parent(srv, board):
    con = sqlite3.connect(board)
    con.execute("update tasks set status='todo' where id='t_00000002'")
    con.execute("insert into task_links (parent_id, child_id) values ('t_00000003', 't_00000002')")
    con.commit()
    con.close()
    out = json.loads(srv.kanban_promote("t_00000002"))
    assert out["refused"].startswith("unsatisfied parent dependencies")
    assert out["open_parents"][0]["id"] == "t_00000003"


def test_promote_clear_card_goes_ready(srv, board):
    con = sqlite3.connect(board)
    con.execute("update tasks set status='todo' where id='t_00000002'")
    con.commit()
    con.close()
    out = json.loads(srv.kanban_promote("t_00000002", reason="operator unblock"))
    assert out["written"] is True and out["status"] == "ready"
    assert _rows(board, "select status from tasks where id='t_00000002'")[0]["status"] == "ready"


def test_reopen_review_restores_implementer(srv, board):
    con = sqlite3.connect(board)
    con.execute("update tasks set status='review', assignee='reviewer' where id='t_00000002'")
    con.execute(
        "insert into task_events (task_id, kind, payload, created_at) values "
        "('t_00000002', 'review_requested', ?, ?)",
        (json.dumps({"implementer": "opencode"}), int(time.time())))
    con.commit()
    con.close()
    out = json.loads(srv.kanban_reopen_review("t_00000002"))
    assert out["written"] is True and out["status"] == "ready"
    row = _rows(board, "select status, assignee from tasks where id='t_00000002'")[0]
    assert row["status"] == "ready" and row["assignee"] == "opencode"


def test_attach_rm_deletes_row_and_blob(srv, board, tmp_path):
    blob = tmp_path / "evidence.bin"
    blob.write_text("payload", encoding="utf-8")
    con = sqlite3.connect(board)
    cur = con.execute(
        "insert into task_attachments (task_id, filename, stored_path, created_at) "
        "values ('t_00000002', 'evidence.bin', ?, ?)", (str(blob), int(time.time())))
    att_id = cur.lastrowid
    con.commit()
    con.close()
    out = json.loads(srv.kanban_attach_rm(att_id))
    assert out["removed"] is True and out["task_id"] == "t_00000002"
    assert _rows(board, "select id from task_attachments where id=?", (att_id,)) == []
    assert not blob.exists()
