"""Repo-lock policy for the opencode ACP runtime (Path A)."""

from __future__ import annotations

import subprocess

from agent import opencode_repo_locks as locks


def _git_repo(path):
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", str(path)], check=True)
    subprocess.run(["git", "-C", str(path), "config", "user.email", "t@example.com"], check=True)
    subprocess.run(["git", "-C", str(path), "config", "user.name", "t"], check=True)
    (path / "f").write_text("x", encoding="utf-8")
    subprocess.run(["git", "-C", str(path), "add", "f"], check=True)
    subprocess.run(["git", "-C", str(path), "commit", "-qm", "init"], check=True)
    return path


def test_git_workspace_locks_itself(tmp_path, monkeypatch):
    repo = _git_repo(tmp_path / "repo")
    monkeypatch.setattr(locks, "PROJECTS_ROOT", str(tmp_path))
    assert locks.repos_for_task("", str(repo), "auto") == [str(repo.resolve())]


def test_auto_trusts_explicit_worktree_cards(tmp_path, monkeypatch):
    repo = _git_repo(tmp_path / "projects" / "repo")
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setattr(locks, "PROJECTS_ROOT", str(tmp_path / "projects"))
    body = f"edit {repo}/src/f.c; create your own worktree first"
    assert locks.repos_for_task(body, str(scratch), "auto") == []


def test_auto_locks_legacy_shared_checkout(tmp_path, monkeypatch):
    repo = _git_repo(tmp_path / "projects" / "repo")
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setattr(locks, "PROJECTS_ROOT", str(tmp_path / "projects"))
    body = f"edit {repo}/src/f.c in place"
    assert locks.repos_for_task(body, str(scratch), "auto") == [str(repo.resolve())]


def test_repo_mode_scans_even_worktree_cards(tmp_path, monkeypatch):
    repo = _git_repo(tmp_path / "projects" / "repo")
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setattr(locks, "PROJECTS_ROOT", str(tmp_path / "projects"))
    body = f"edit {repo}/src/f.c; create your own worktree first"
    assert locks.repos_for_task(body, str(scratch), "repo") == [str(repo.resolve())]


def test_acquire_and_release(tmp_path, monkeypatch):
    repo = _git_repo(tmp_path / "repo")
    monkeypatch.setattr(locks, "LOCK_DIR", str(tmp_path / "locks"))
    held = locks.acquire_repo_locks([str(repo.resolve())])
    assert len(held) == 1
    locks.release_repo_locks(held)
    # Reacquiring after release must succeed.
    held2 = locks.acquire_repo_locks([str(repo.resolve())])
    assert len(held2) == 1
    locks.release_repo_locks(held2)
