"""Operator transitions out of ``running`` must end the worker process.

Regression for #76196 class: ``block`` / ``schedule`` / forced ``complete`` /
forced ``request_review`` used to clear ``worker_pid`` in the DB while leaving
the OS worker (and, under an ACP transport, its ``opencode acp`` child) running
against a card that no longer tracks it. ``archive_task`` carried this fix
already; these transitions did not.
"""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_dispatch as kbd


@pytest.fixture
def kanban_home(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    return home


def _running_with_worker(conn, monkeypatch, *, pid: int = 54321, title: str = "x") -> str:
    """A running task with a verified host-local worker pid (archive test shape)."""
    t = kb.create_task(conn, title=title, assignee="a")
    host = kb._claimer_id().split(":", 1)[0]
    kb.claim_task(conn, t, claimer=f"{host}:worker")
    monkeypatch.setattr(kbd, "_process_fingerprint", lambda _pid: "boot:1|777")
    kbd._set_worker_pid(conn, t, pid)
    monkeypatch.setattr(kb, "_pid_alive", lambda _pid: False)
    return t


def _termination_event(conn, task_id: str, kind: str):
    row = conn.execute(
        "SELECT payload FROM task_events WHERE task_id = ? AND kind = ? ORDER BY id DESC LIMIT 1",
        (task_id, kind),
    ).fetchone()
    return json.loads(row["payload"]) if row else None


def test_block_running_task_terminates_operator_taken_worker(kanban_home, monkeypatch):
    """Operator block of a *running* card must signal its worker, not only null
    worker_pid (the worker kept executing against a blocked card)."""
    with kbc.connect() as conn:
        t = _running_with_worker(conn, monkeypatch)
        signalled = []
        assert kb.block_task(
            conn, t, reason="parked", signal_fn=lambda pid, sig: signalled.append((pid, sig)),
        ) is True

        assert signalled and signalled[0][0] == 54321
        payload = _termination_event(conn, t, "block_worker_termination")
        assert payload["prev_pid"] == 54321
        assert payload["terminated"] is True
        assert kb.get_task(conn, t).status == "blocked"


def test_block_running_task_worker_owned_does_not_signal(kanban_home, monkeypatch):
    """A worker blocking its OWN run passes expected_run_id: it must not kill itself."""
    with kbc.connect() as conn:
        t = _running_with_worker(conn, monkeypatch)
        run_id = kb.get_task(conn, t).current_run_id
        signalled = []
        assert kb.block_task(
            conn, t, reason="needs input", kind="needs_input", expected_run_id=run_id,
            signal_fn=lambda pid, sig: signalled.append((pid, sig)),
        ) is True
        assert signalled == []
        assert _termination_event(conn, t, "block_worker_termination") is None


def test_block_non_running_task_does_not_signal(kanban_home):
    """A ready/never-claimed card has no worker: no signal, no termination event."""
    with kbc.connect() as conn:
        t = kb.create_task(conn, title="x")
        signalled = []
        assert kb.block_task(
            conn, t, reason="parked", signal_fn=lambda pid, sig: signalled.append((pid, sig)),
        ) is True
        assert signalled == []
        assert _termination_event(conn, t, "block_worker_termination") is None


def test_schedule_running_task_terminates_operator_taken_worker(kanban_home, monkeypatch):
    with kbc.connect() as conn:
        t = _running_with_worker(conn, monkeypatch)
        signalled = []
        assert kb.schedule_task(
            conn, t, reason="later", signal_fn=lambda pid, sig: signalled.append((pid, sig)),
        ) is True
        assert signalled and signalled[0][0] == 54321
        assert _termination_event(conn, t, "schedule_worker_termination")["prev_pid"] == 54321
        assert kb.get_task(conn, t).status == "scheduled"


def test_complete_running_task_force_terminates_operator_taken_worker(kanban_home, monkeypatch):
    with kbc.connect() as conn:
        t = _running_with_worker(conn, monkeypatch)
        signalled = []
        assert kb.complete_task(
            conn, t, result="closed by operator", force=True,
            signal_fn=lambda pid, sig: signalled.append((pid, sig)),
        ) is True
        assert signalled and signalled[0][0] == 54321
        assert _termination_event(conn, t, "complete_worker_termination")["prev_pid"] == 54321
        assert kb.get_task(conn, t).status == "done"


def test_request_review_running_task_force_terminates_operator_taken_worker(kanban_home, monkeypatch):
    with kbc.connect() as conn:
        t = _running_with_worker(conn, monkeypatch)
        signalled = []
        assert kb.request_review(
            conn, t, summary="handoff", reviewer="r", force=True,
            signal_fn=lambda pid, sig: signalled.append((pid, sig)),
        ) is True
        assert signalled and signalled[0][0] == 54321
        assert _termination_event(conn, t, "review_worker_termination")["prev_pid"] == 54321
        assert kb.get_task(conn, t).status == "review"


def _operator_status_event(conn, task_id, status):
    with kb.write_txn(conn):
        conn.execute(
            "INSERT INTO task_events (task_id, run_id, kind, payload, created_at) "
            "VALUES (?, NULL, 'status', ?, ?)",
            (task_id, json.dumps({"from": "running", "status": status, "actor": "mcp"}),
             int(time.time())))


def test_operator_status_block_is_sticky(kanban_home):
    """An MCP/dashboard ``status``->blocked row must park the card, not let
    recompute_ready promote it back to ready in the same tick (2026-12-08)."""
    with kbc.connect() as conn:
        t = kb.create_task(conn, title="x")
        with kb.write_txn(conn):
            conn.execute("UPDATE tasks SET status = 'blocked' WHERE id = ?", (t,))
        _operator_status_event(conn, t, "blocked")
        assert kb._has_sticky_block(conn, t) is True
        assert kb.recompute_ready(conn) == 0
        assert kb.get_task(conn, t).status == "blocked"


def test_operator_status_ready_clears_stickiness(kanban_home):
    with kbc.connect() as conn:
        t = kb.create_task(conn, title="x")
        with kb.write_txn(conn):
            conn.execute("UPDATE tasks SET status = 'blocked' WHERE id = ?", (t,))
        _operator_status_event(conn, t, "blocked")
        _operator_status_event(conn, t, "ready")
        with kb.write_txn(conn):
            conn.execute("UPDATE tasks SET status = 'ready' WHERE id = ?", (t,))
        assert kb._has_sticky_block(conn, t) is False


def _record_scope_stops(monkeypatch):
    import hermes_cli.kanban_db_worker_termination as wt
    calls = []
    monkeypatch.setattr(
        wt, "stop_run_scope",
        lambda tid, rid, **kw: calls.append((tid, rid)) or True)
    return calls


def test_operator_block_stops_run_scope(kanban_home, monkeypatch):
    """A detached setsid battery lives in the run's transient scope; operator
    block must stop that scope, not just the worker PID (defect 2)."""
    calls = _record_scope_stops(monkeypatch)
    with kbc.connect() as conn:
        t = _running_with_worker(conn, monkeypatch)
        run_id = kb.get_task(conn, t).current_run_id
        assert kb.block_task(
            conn, t, reason="parked", signal_fn=lambda pid, sig: None) is True
        assert calls == [(t, run_id)]
        payload = _termination_event(conn, t, "block_worker_termination")
        assert payload["scope_stopped"] is True


def test_archive_stops_run_scope(kanban_home, monkeypatch):
    calls = _record_scope_stops(monkeypatch)
    with kbc.connect() as conn:
        t = _running_with_worker(conn, monkeypatch)
        run_id = kb.get_task(conn, t).current_run_id
        assert kb.archive_task(conn, t, signal_fn=lambda pid, sig: None) is True
        assert calls == [(t, run_id)]
        payload = _termination_event(conn, t, "archive_worker_termination")
        assert payload["scope_stopped"] is True
