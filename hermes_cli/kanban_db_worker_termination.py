"""Worker-process teardown for kanban status transitions.

Split out of the ``hermes_cli.kanban_db`` facade to keep the transition layer
under its code-health cap. Both functions run AFTER the status transaction
commits: ``_terminate_reclaimed_worker`` polls up to ~5 s for SIGTERM->SIGKILL
and must never hold the write lock.

They late-import ``kanban_db`` (the facade imports this sibling at its tail), so
monkeypatching ``kb._terminate_reclaimed_worker`` / ``kb._pid_alive`` still
reaches the call site.
"""

from __future__ import annotations

import json
import os
import sqlite3
from typing import Optional

from hermes_cli.kanban_scope import stop_run_scope


def _has_sticky_block(conn: sqlite3.Connection, task_id: str) -> bool:
    """True when the newest block-ish event says the block waits for an operator.

    An explicit ``kanban_block`` (#28712) appends ``kind='blocked'``; a breaker
    trip ``_record_task_failure`` stamps ``gave_up`` with ``sticky``. Those trip
    on a policy independent of ``consecutive_failures``, so ``recompute_ready``'s
    counter check cannot see them — without this the trip is promoted back to
    ``ready`` in the same tick and the card respawns forever. A plain
    (unified-budget) ``gave_up`` carries no marker and is judged by the counter,
    so raising ``failure_limit`` or ``assign_task`` to a fresh profile still
    releases it; a task with no such event at all (direct DB edit) auto-recovers.

    Operator surfaces that write a generic ``kind='status'`` row instead of the
    kernel's ``blocked`` event (MCP ``kanban_update_status`` in particular) are
    honoured here too: a newest ``status`` row whose payload says ``blocked``
    and is not worker-authored parks the card. Without this the dispatcher's
    ``recompute_ready`` promotes the block straight back to ``ready`` and it
    respawns in the same tick. Worker transitions never emit ``status`` (they
    use ``block_task``), so this cannot make a worker-owned block unretryable.
    """
    row = conn.execute(
        "SELECT kind, payload FROM task_events "
        "WHERE task_id = ? AND kind IN ('blocked', 'unblocked', 'status') "
        "ORDER BY id DESC LIMIT 1", (task_id,),
    ).fetchone()
    if row is not None:
        if row["kind"] == "blocked":
            return True
        if row["kind"] == "status":
            try:
                payload = json.loads(row["payload"] or "{}")
            except (TypeError, ValueError):
                payload = {}
            if (isinstance(payload, dict)
                    and payload.get("status") == "blocked"
                    and payload.get("actor") != "worker"):
                return True
    trip = conn.execute(
        "SELECT payload FROM task_events "
        "WHERE task_id = ? AND kind = 'gave_up' AND id > COALESCE("
        "  (SELECT MAX(id) FROM task_events WHERE task_id = ? AND kind = 'unblocked'), 0) "
        "ORDER BY id DESC LIMIT 1", (task_id, task_id),
    ).fetchone()
    if not trip:
        return False
    try:
        return bool(json.loads(trip["payload"] or "{}").get("sticky"))
    except (TypeError, ValueError):
        return False


def _terminate_operator_taken_worker(
    conn: sqlite3.Connection, task_id: str, run_id: Optional[int], *,
    event_kind: str, signal_fn=None,
) -> None:
    """End the OS worker that an operator just took the card away from.

    ``archive_task`` established this contract (#76196): clearing ``worker_pid``
    in the DB alone leaves the worker — and, under an ACP transport, its agent
    child — running against a card nothing tracks anymore. Only operator
    transitions (``expected_run_id is None``) call this; a worker ending its own
    run must not signal itself, and ``pid == os.getpid()`` refuses the env-less
    caller that happens to be the worker. ``_end_run`` retains pid/claim/fingerprint
    on the closed run row, so the capture is read back here rather than threaded
    through every caller.
    """
    from hermes_cli import kanban_db as kb

    if run_id is None:
        return
    row = conn.execute(
        "SELECT worker_pid, claim_lock, worker_started_at FROM task_runs WHERE id = ?",
        (run_id,),
    ).fetchone()
    pid = row["worker_pid"] if row is not None else None
    if row is not None and pid and int(pid) != os.getpid():
        termination = kb._terminate_reclaimed_worker(
            pid, row["claim_lock"], signal_fn=signal_fn,
            started_at=row["worker_started_at"])
    else:
        termination = {"prev_pid": int(pid) if pid else None, "host_local": False,
                       "termination_attempted": False, "terminated": False,
                       "sigkill": False, "self_or_no_pid": True}
    # The worker's transient cgroup survives a detached setsid/nohup battery even
    # after the PID dies; stop the whole scope so compute dies with the run.
    termination["scope_stopped"] = stop_run_scope(task_id, run_id)
    with kb.write_txn(conn):
        kb._append_event(conn, task_id, event_kind, termination, run_id=run_id)


def archive_task(conn: sqlite3.Connection, task_id: str, *, signal_fn=None) -> bool:
    """Archive a task; a *running* task's host-local worker is terminated.

    Clearing ``worker_pid`` in the DB alone left the OS process running past its
    own archive — it kept executing (and pushing work) against a task nothing
    tracked anymore (#76196). Snapshot pid+claim inside the archive txn so the
    kill is contingent on THIS caller winning the archive transition (a losing
    concurrent archiver must never signal the pid); the kill itself runs after
    commit — ``_poll_worker_exit`` can wait ~5 s and must not hold the write
    lock. Post-release kill is safe here because ``archived`` is terminal: no
    dispatcher can spawn a duplicate worker off the released claim. The
    termination outcome lands as its own ``archive_worker_termination`` event so
    the ``archived`` event stays atomic with the status flip.
    """
    from hermes_cli import kanban_db as kb

    with kb.write_txn(conn):
        row = conn.execute(
            "SELECT status, claim_lock, worker_pid, worker_started_at FROM tasks WHERE id = ?",
            (task_id,),
        ).fetchone()
        if not row:
            return False
        was_running = row["status"] == "running"
        prev_pid, prev_lock, prev_started = row["worker_pid"], row["claim_lock"], row["worker_started_at"]
        cur = conn.execute(
            "UPDATE tasks SET status = 'archived', "
            "    claim_lock = NULL, claim_expires = NULL, worker_pid = NULL, worker_started_at = NULL "
            "WHERE id = ? AND status != 'archived'", (task_id,),
        )
        if cur.rowcount != 1:
            return False
        # Archived mid-run (dashboard): close the run so history isn't orphaned.
        run_id = kb._end_run(
            conn, task_id, outcome="reclaimed", status="reclaimed",
            summary="task archived with run still active",
        )
        kb._append_event(conn, task_id, "archived", None, run_id=run_id)
    if was_running:
        termination = kb._terminate_reclaimed_worker(
            prev_pid, prev_lock, signal_fn=signal_fn, started_at=prev_started)
        termination["scope_stopped"] = stop_run_scope(task_id, run_id)
        with kb.write_txn(conn):
            kb._append_event(conn, task_id, "archive_worker_termination", termination, run_id=run_id)
    # ``archived`` parents no longer block children; promote them now.
    kb.recompute_ready(conn)
    # Reap the workspace on archive too (never-completed tasks kept it forever).
    kb._cleanup_workspace(conn, task_id)
    return True
