"""Per-run systemd scope teardown for kanban workers.

The dispatcher spawns every worker inside its own transient user scope
(``systemd-run --user --scope --unit hermes-worker-kanban-<task>-run-<run>``).
cgroup membership is inherited, so ``setsid``/``nohup`` "long work" the lane
guidance steers the model to background does **not** leave the worker's cgroup.
A ``--scope`` unit is only torn down once it is empty, so a detached battery
keeps the scope (and itself) alive after the worker exits — an orphan with no
owner that nothing polls.

Two teardown paths:

* :func:`kill_own_worker_scope` — called by the worker itself from its SIGTERM /
  hard-exit handler. Writes ``1`` to its scope's ``cgroup.kill``, which
  SIGKILLs every member (worker, the ``opencode acp`` child, tool subprocesses,
  and detached batteries) atomically. Refuses unless ``/proc/self/cgroup``
  names a ``hermes-worker-*.scope`` (an unscoped worker shares the gateway
  cgroup — never kill that).
* :func:`stop_run_scope` — dispatcher/MCP side backstop for a worker that is
  wedged and never runs its handler; stops the deterministic unit by name via
  :func:`tools.process_registry._stop_systemd_unit`.

Both are best-effort and idempotent; an already-gone unit/scope is a success.
"""

from __future__ import annotations

import os
from typing import Optional

_CGROUP_ROOT = "/sys/fs/cgroup"


def _self_cgroup_lines() -> list[str]:
    try:
        with open("/proc/self/cgroup", encoding="utf-8") as fh:
            return fh.read().splitlines()
    except OSError:
        return []


def worker_scope_path() -> Optional[str]:
    """Filesystem path of this process's ``hermes-worker-*.scope`` cgroup, if any."""
    if os.name == "nt":
        return None
    for line in _self_cgroup_lines():
        # cgroup v2 unified lines look like ``0::/user.slice/.../hermes-worker-....scope``.
        _, sep, rel = line.partition("::")
        if not sep:
            continue
        rel = rel.strip().rstrip("/")
        base = os.path.basename(rel)
        if base.startswith("hermes-worker-") and base.endswith(".scope"):
            return os.path.join(_CGROUP_ROOT, rel.lstrip("/"))
    return None


def kill_own_worker_scope(scope_path: Optional[str] = None) -> bool:
    """Kill this worker's whole scope via ``cgroup.kill`` (SIGKILL all members).

    Returns False when this process is not in a ``hermes-worker-*.scope`` (e.g.
    an unscoped worker sharing the gateway cgroup) or the write fails. ``scope_path``
    is a test seam only.
    """
    if os.name == "nt":
        return False
    scope = scope_path if scope_path is not None else worker_scope_path()
    if not scope:
        return False
    try:
        with open(os.path.join(scope, "cgroup.kill"), "w", encoding="ascii") as fh:
            fh.write("1")
    except OSError:
        return False
    return True


def scope_unit_name(task_id: str, run_id) -> Optional[str]:
    """Deterministic systemd unit name the dispatcher gave this run's scope."""
    if run_id is None:
        return None
    try:
        run = int(run_id)
    except (TypeError, ValueError):
        return None
    return f"hermes-worker-kanban-{task_id}-run-{run}.scope"


def stop_run_scope(task_id: str, run_id, *, stop_fn=None) -> bool:
    """Stop the run's transient scope (reaps the entire cgroup, detached included).

    Best-effort: returns False when the unit name is unknown, ``systemctl`` is
    unavailable, or the stop fails; an already-gone unit counts as success.
    ``stop_fn`` is a test seam (defaults to
    :func:`tools.process_registry._stop_systemd_unit`).
    """
    unit = scope_unit_name(task_id, run_id)
    if unit is None:
        return False
    if stop_fn is None:
        if os.environ.get("PYTEST_CURRENT_TEST"):
            return False  # never shell out to the host systemd from tests
        try:
            from tools.process_registry import _stop_systemd_unit as stop_fn
        except ImportError:
            return False
    try:
        return bool(stop_fn(unit))
    except (OSError, RuntimeError, ValueError):
        return False
