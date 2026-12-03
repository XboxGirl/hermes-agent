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
    monkeypatch.setattr(locks, "OPENCODE_DATA_ROOT", str(tmp_path / "opencode-data"))
    assert locks.repos_for_task("", str(repo), "auto") == [str(repo.resolve())]


def test_auto_trusts_explicit_worktree_cards(tmp_path, monkeypatch):
    repo = _git_repo(tmp_path / "projects" / "repo")
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setattr(locks, "PROJECTS_ROOT", str(tmp_path / "projects"))
    monkeypatch.setattr(locks, "OPENCODE_DATA_ROOT", str(tmp_path / "opencode-data"))
    body = f"edit {repo}/src/f.c; create your own worktree first"
    assert locks.repos_for_task(body, str(scratch), "auto") == []


def test_auto_locks_legacy_shared_checkout(tmp_path, monkeypatch):
    repo = _git_repo(tmp_path / "projects" / "repo")
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setattr(locks, "PROJECTS_ROOT", str(tmp_path / "projects"))
    monkeypatch.setattr(locks, "OPENCODE_DATA_ROOT", str(tmp_path / "opencode-data"))
    body = f"edit {repo}/src/f.c in place"
    assert locks.repos_for_task(body, str(scratch), "auto") == [str(repo.resolve())]


def test_repo_mode_scans_even_worktree_cards(tmp_path, monkeypatch):
    repo = _git_repo(tmp_path / "projects" / "repo")
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setattr(locks, "PROJECTS_ROOT", str(tmp_path / "projects"))
    monkeypatch.setattr(locks, "OPENCODE_DATA_ROOT", str(tmp_path / "opencode-data"))
    body = f"edit {repo}/src/f.c; create your own worktree first"
    assert locks.repos_for_task(body, str(scratch), "repo") == [str(repo.resolve())]


def test_auto_does_not_lock_read_only_legacy_repo(tmp_path, monkeypatch):
    repo = _git_repo(tmp_path / "projects" / "assets")
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setattr(locks, "PROJECTS_ROOT", str(tmp_path / "projects"))
    monkeypatch.setattr(locks, "OPENCODE_DATA_ROOT", str(tmp_path / "opencode-data"))
    body = f"Read asset files from {repo}/data; never edit the checkout."
    assert locks.repos_for_task(body, str(scratch), "auto") == []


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


def test_auto_treats_task_dir_worktree_as_per_card(tmp_path, monkeypatch):
    repo = _git_repo(tmp_path / "projects" / "repo")
    task_dir = tmp_path / "opencode-data" / "t_x"
    (task_dir / "wt").mkdir(parents=True)
    subprocess.run(
        ["git", "-C", str(repo), "worktree", "add", str(task_dir / "wt"), "-b", "wt-test", "HEAD"],
        check=True,
    )
    monkeypatch.setattr(locks, "PROJECTS_ROOT", str(tmp_path / "projects"))
    monkeypatch.setattr(locks, "OPENCODE_DATA_ROOT", str(tmp_path / "opencode-data"))
    body = f"edit {repo}/src/f.c and use $HERMES_TASK_DIR/wt"
    assert locks.repos_for_task(body, str(task_dir), "auto") == []


def test_task_dir_card_reads_external_repo_without_lock(tmp_path, monkeypatch):
    source = _git_repo(tmp_path / "projects" / "source")
    external = _git_repo(tmp_path / "projects" / "assets")
    task_dir = tmp_path / "opencode-data" / "t_x"
    (task_dir / "wt").mkdir(parents=True)
    subprocess.run(
        ["git", "-C", str(source), "worktree", "add", str(task_dir / "wt"), "-b", "wt-test", "HEAD"],
        check=True,
    )
    monkeypatch.setattr(locks, "PROJECTS_ROOT", str(tmp_path / "projects"))
    monkeypatch.setattr(locks, "OPENCODE_DATA_ROOT", str(tmp_path / "opencode-data"))
    body = f"The asset folder is {external}; read its data files from there."
    assert locks.repos_for_task(body, str(task_dir), "auto") == []


def test_task_dir_card_still_locks_external_repo(tmp_path, monkeypatch):
    source = _git_repo(tmp_path / "projects" / "source")
    external = _git_repo(tmp_path / "projects" / "external")
    task_dir = tmp_path / "opencode-data" / "t_x"
    (task_dir / "wt").mkdir(parents=True)
    subprocess.run(
        ["git", "-C", str(source), "worktree", "add", str(task_dir / "wt"), "-b", "wt-test", "HEAD"],
        check=True,
    )
    monkeypatch.setattr(locks, "PROJECTS_ROOT", str(tmp_path / "projects"))
    monkeypatch.setattr(locks, "OPENCODE_DATA_ROOT", str(tmp_path / "opencode-data"))
    body = f"edit {external}/src/f.c too"
    assert locks.repos_for_task(body, str(task_dir), "auto") == [str(external.resolve())]
