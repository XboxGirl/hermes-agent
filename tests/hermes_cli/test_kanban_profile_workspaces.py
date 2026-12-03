"""Per-profile scratch workspace roots (opencode task-dir centralization)."""

from __future__ import annotations

from types import SimpleNamespace

from hermes_cli import kanban_db_workspace as kbw


def test_profile_workspaces_root_uses_assignee_mapping(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "hermes_cli.config.load_config",
        lambda: {"kanban": {"profile_workspaces_root": {"opencode": str(tmp_path)}}},
    )
    assert kbw.profile_workspaces_root("opencode") == tmp_path


def test_resolve_workspace_uses_profile_root(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "hermes_cli.config.load_config",
        lambda: {"kanban": {"profile_workspaces_root": {"opencode": str(tmp_path)}}},
    )
    task = SimpleNamespace(
        id="t_taskdir", assignee="opencode", workspace_kind="scratch",
        workspace_path=None,
    )
    workspace = kbw.resolve_workspace(task)
    assert workspace == tmp_path / "t_taskdir"
    assert workspace.is_dir()
