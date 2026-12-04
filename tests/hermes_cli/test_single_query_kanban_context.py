"""First-prompt kanban context preload (so pre-existing comments are not skippable)."""

from __future__ import annotations

from pathlib import Path

import pytest

from hermes_cli import cli_single_query as csq
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc


@pytest.fixture
def kanban_home(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    return home


def test_augment_worker_query_preloads_comments(kanban_home, monkeypatch):
    with kbc.connect_closing() as conn:
        tid = kb.create_task(conn, title="preloaded", body="do the thing")
        kb.add_comment(conn, tid, "orchestrator", "please include the note")
    monkeypatch.setenv("HERMES_KANBAN_TASK", tid)
    out = csq._augment_kanban_worker_query(f"work kanban task {tid}")
    assert out.startswith(f"work kanban task {tid}")
    assert "## Preloaded kanban context" in out
    assert "Comment thread" in out
    assert "please include the note" in out


def _complete_role_run(conn, summary: str, assignee: str = "reviewer") -> str:
    tid = kb.create_task(conn, title="prior review", body="prior task", assignee=assignee)
    assert kb.claim_task(conn, tid, claimer="test")
    assert kb.complete_task(conn, tid, summary=summary)
    return tid


def test_worker_context_omits_role_history_by_default(kanban_home):
    with kbc.connect_closing() as conn:
        _complete_role_run(conn, "a prior-topic conclusion")
        tid = kb.create_task(conn, title="current review", body="current task", assignee="reviewer")
        ctx = kb.build_worker_context(conn, tid)
    assert "## Recent work by @reviewer" not in ctx
    assert "prior-topic conclusion" not in ctx


def test_worker_context_role_history_can_be_enabled(kanban_home):
    with kbc.connect_closing() as conn:
        _complete_role_run(conn, "a prior-topic conclusion")
        tid = kb.create_task(conn, title="current review", body="current task", assignee="reviewer")
        ctx = kb.build_worker_context(conn, tid, include_role_history=True)
    assert "## Recent work by @reviewer" in ctx
    assert "a prior-topic conclusion" in ctx


def test_worker_preload_honors_role_history_config(kanban_home, monkeypatch):
    with kbc.connect_closing() as conn:
        _complete_role_run(conn, "a configured role summary")
        tid = kb.create_task(conn, title="current review", body="current task", assignee="reviewer")
    monkeypatch.setenv("HERMES_KANBAN_TASK", tid)
    monkeypatch.setattr(
        "hermes_cli.config.load_config",
        lambda: {"kanban": {"worker_context_role_history": True}},
    )
    out = csq._augment_kanban_worker_query(f"work kanban task {tid}")
    assert "## Recent work by @reviewer" in out
    assert "a configured role summary" in out


def test_augment_leaves_non_worker_query_alone(monkeypatch):
    monkeypatch.delenv("HERMES_KANBAN_TASK", raising=False)
    assert csq._augment_kanban_worker_query("hello") == "hello"
