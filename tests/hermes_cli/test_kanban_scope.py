"""Per-run systemd scope teardown for kanban workers (defect 2).

The dispatcher spawns each worker in ``hermes-worker-kanban-<task>-run-<run>``.
A ``setsid``/``nohup`` battery stays in that cgroup (cgroups are inherited) and
keeps the ``--scope`` unit alive after the worker exits, so an operator stop must
tear down the whole scope, not just the PID.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from hermes_cli import kanban_scope as ks


def test_scope_unit_name_matches_dispatcher_spawn():
    assert ks.scope_unit_name("t_abcd1234", 42) == "hermes-worker-kanban-t_abcd1234-run-42.scope"
    assert ks.scope_unit_name("t_abcd1234", None) is None


def test_worker_scope_path_parses_own_cgroup(monkeypatch):
    monkeypatch.setattr(
        ks, "_self_cgroup_lines",
        lambda: ["0::/user.slice/user-1001.slice/user@1001.service/app.slice/"
                 "hermes-worker-kanban-t_abcd1234-run-42.scope"])
    path = ks.worker_scope_path()
    assert path == ("/sys/fs/cgroup/user.slice/user-1001.slice/user@1001.service/"
                    "app.slice/hermes-worker-kanban-t_abcd1234-run-42.scope")


def test_worker_scope_path_refuses_non_worker_cgroup(monkeypatch):
    monkeypatch.setattr(
        ks, "_self_cgroup_lines",
        lambda: ["0::/user.slice/user-1001.slice/user@1001.service/"
                 "app.slice/hermes-gateway.service"])
    assert ks.worker_scope_path() is None


def test_kill_own_worker_scope_writes_cgroup_kill(tmp_path):
    # A real cgroup.kill write needs cgroup v2; here we exercise the write seam
    # against a temp dir shaped like a scope.
    (tmp_path / "cgroup.kill").write_text("", encoding="ascii")
    assert ks.kill_own_worker_scope(str(tmp_path)) is True
    assert (tmp_path / "cgroup.kill").read_text(encoding="ascii") == "1"


def test_kill_own_worker_scope_noop_without_scope(tmp_path):
    assert ks.kill_own_worker_scope(str(tmp_path / "missing")) is False


def test_stop_run_scope_uses_injected_stop_fn():
    calls = []
    assert ks.stop_run_scope(
        "t_abcd1234", 42, stop_fn=lambda unit: calls.append(unit) or True)
    assert calls == ["hermes-worker-kanban-t_abcd1234-run-42.scope"]


def test_stop_run_scope_unknown_run_is_noop():
    assert ks.stop_run_scope("t_abcd1234", None, stop_fn=lambda unit: True) is False
