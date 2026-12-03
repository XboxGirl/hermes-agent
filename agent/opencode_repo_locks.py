"""Repo-level serialization for the opencode runtime (Path A).

The old opencode lane held an exclusive ``flock`` per delivery repo for the
whole run, because scratch-workspace cards often edited a shared checkout
under ``~/projects``.  Path A workers are dispatcher-spawned, so this module
recreates the guard at the worker/runtime boundary.

Modes (``model.opencode_repo_lock_mode`` or
``HERMES_OPENCODE_REPO_LOCK_MODE``):

  auto    (default) lock the workspace itself when it is a git checkout (a
          per-card worktree/clone); a non-git scratch workspace is treated as
          isolated and is not scanned.
  repo    old lane behaviour: for a non-git scratch workspace, scan the card
          body for ``~/projects`` repos and lock them too.
  off     no repo locks.

Locks live in ``~/.hermes/kanban/locks`` so they are shared with the old lane
script if it is ever re-enabled.  flock locks disappear when the worker
process exits, so a crashed worker cannot wedge a repo.
"""

from __future__ import annotations

import atexit
import hashlib
import os
import re
import subprocess
import time
from typing import Callable, Iterable

try:  # POSIX only; the lane/runtime are Linux-hosted.
    import fcntl
except ImportError:  # pragma: no cover - Windows fallback
    fcntl = None  # type: ignore[assignment]

PROJECTS_ROOT = os.path.expanduser("~/projects")
OPENCODE_DATA_ROOT = os.path.expanduser("~/.hermes/opencode-data")
LOCK_DIR = os.path.expanduser("~/.hermes/kanban/locks")
DEFAULT_WAIT_SECONDS = 600.0
_AUTO = "auto"
_REPO = "repo"
_OFF = "off"
MODES = {_AUTO, _REPO, _OFF}

_PATH_RE = re.compile(r"(?:/home/[^/\s:]+/projects|~/projects)/[^\s'\"`,;)\]]+")
# A card that explicitly creates/uses its own git worktree is already isolated;
# auto mode trusts that signal and does not serialize it against the main repo.
_WORKTREE_HINT_RE = re.compile(
    r"\b(?:git\s+worktree\s+add|own\s+worktree|your\s+worktree|\.worktrees/)\b",
    re.IGNORECASE,
)


class RepoLockTimeout(RuntimeError):
    def __init__(self, blocked: list[str]):
        self.blocked = list(blocked)
        super().__init__(
            "repo lock still held by another worker after "
            f"{DEFAULT_WAIT_SECONDS:.0f}s: {', '.join(os.path.basename(p) for p in blocked)}"
        )


def mode() -> str:
    raw = (
        os.environ.get("HERMES_OPENCODE_REPO_LOCK_MODE")
        or ""
    ).strip().lower()
    if not raw:
        try:
            from hermes_cli.config import load_config

            model = (load_config() or {}).get("model") or {}
            raw = str(model.get("opencode_repo_lock_mode") or "").strip().lower()
        except Exception:
            raw = ""
    return raw if raw in MODES else _AUTO


def _git_root(path: str) -> str | None:
    try:
        r = subprocess.run(
            ["git", "-C", path, "rev-parse", "--show-toplevel"],
            capture_output=True, text=True, timeout=20,
            stdin=subprocess.DEVNULL,
        )
    except Exception:
        return None
    root = (r.stdout or "").strip()
    return os.path.realpath(root) if r.returncode == 0 and root else None


def _path_repos(body: str) -> set[str]:
    repos: set[str] = set()
    for match in _PATH_RE.finditer(body or ""):
        raw = match.group(0).rstrip(".,;:)]}'\"")
        candidate = os.path.expanduser(raw)
        # Walk up to the first existing directory (the body may name a file or
        # a not-yet-created worktree).
        while candidate and candidate not in ("/", os.path.expanduser("~")):
            if os.path.isdir(candidate):
                root = _git_root(candidate)
                if root:
                    repos.add(root)
                break
            candidate = os.path.dirname(candidate)
    return repos


def _named_repos(body: str) -> set[str]:
    text = (body or "").lower()
    repos: set[str] = set()
    try:
        names = sorted(os.listdir(PROJECTS_ROOT))
    except OSError:
        return repos
    for name in names:
        if len(name) < 4 or name.lower() not in text:
            continue
        path = os.path.join(PROJECTS_ROOT, name)
        if not os.path.isdir(path):
            continue
        root = _git_root(path)
        if root:
            repos.add(root)
    return repos


_WRITE_LINE_RE = re.compile(
    r"(?i)(?:"
    r"\b(?:edit|write|patch|apply_patch|modify|delete|remove|rename|move|copy|"
    r"mkdir|rmdir|touch|truncate)\b"
    r"|\bsed\s+-i\b|\bperl\s+-i\b|\btee\b|\bcat\s*>|\b(?:>|>>)"
    r"|\bgit\s+(?:-C\s+\S+\s+)?(?:add|commit|push|merge|rebase|cherry-pick|"
    r"reset|checkout|switch|clean|apply|am|worktree\s+(?:add|remove)|"
    r"branch\s+-[dD]|tag)\b"
    r")"
)
_READ_ONLY_LINE_RE = re.compile(
    r"(?i)(?:read[- ]only|do\s+not\s+(?:edit|write|modify|change)|"
    r"never\s+(?:edit|write|modify|change)|don['’]t\s+(?:edit|write|modify|change))"
)


def _body_writes_repo(body: str, repo: str) -> bool:
    """Whether the card body explicitly writes to ``repo``.

    In the per-card task-dir layout, most ``~/projects`` paths in a card body
    are read-only inputs (assets, disassembly, docs). Locking those serializes
    independent readers for no safety gain. A repo is treated as writable only
    when a line naming it also carries an edit/write/git-mutation command and
    is not explicitly marked read-only.
    """
    names = {
        repo,
        os.path.basename(repo),
        repo.replace(os.path.expanduser("~"), "~"),
    }
    for line in (body or "").splitlines():
        if not any(name and name in line for name in names):
            continue
        if _READ_ONLY_LINE_RE.search(line):
            continue
        if _WRITE_LINE_RE.search(line):
            return True
    return False


def _worktree_main_root(wt: str) -> str | None:
    """Root of the repository that owns the linked ``wt`` worktree."""
    try:
        r = subprocess.run(
            ["git", "-C", wt, "worktree", "list", "--porcelain"],
            capture_output=True, text=True, timeout=20,
            stdin=subprocess.DEVNULL,
        )
    except Exception:
        return None
    if r.returncode != 0:
        return None
    for line in (r.stdout or "").splitlines():
        if line.startswith("worktree "):
            return os.path.realpath(line[len("worktree "):].strip())
    return None


def _under_opencode_task_dir(workspace: str | None) -> bool:
    try:
        root = os.path.realpath(OPENCODE_DATA_ROOT)
        path = os.path.realpath(workspace or "")
        return bool(path) and path != root and path.startswith(root + os.sep)
    except OSError:
        return False


def repos_for_task(body: str, workspace: str | None, lock_mode: str | None = None) -> list[str]:
    lock_mode = lock_mode or mode()
    if lock_mode == _OFF or fcntl is None:
        return []
    workspace_root = _git_root(workspace) if workspace else None
    if workspace_root:
        # A real checkout (worktree or clone): edits stay inside it.
        return [workspace_root]
    if lock_mode == _AUTO and workspace and _under_opencode_task_dir(workspace):
        # New one-dir-per-card layout: a task-dir worktree is per-card and
        # parallel-safe. Its source repo is the card's own edit target; any
        # other repo named by the card still needs serialization.
        wt = os.path.join(workspace, "wt")
        wt_root = _git_root(wt) if os.path.isdir(wt) else None
        if wt_root:
            repos = _path_repos(body) | _named_repos(body)
            main = _worktree_main_root(wt)
            if main:
                repos.discard(main)
            return sorted(repo for repo in repos if _body_writes_repo(body, repo))
    if lock_mode == _AUTO and _WORKTREE_HINT_RE.search(body or ""):
        # The card tells the worker to create/use its own worktree: that is the
        # isolation the old lane's repo lock was compensating for.
        return []
    if lock_mode not in (_AUTO, _REPO):
        return []
    repos = _path_repos(body) | _named_repos(body)
    if lock_mode == _AUTO:
        repos = {repo for repo in repos if _body_writes_repo(body, repo)}
    return sorted(repos)


def _lock_path(repo_root: str) -> str:
    tag = hashlib.sha1(repo_root.encode("utf-8")).hexdigest()[:8]
    return os.path.join(LOCK_DIR, f"{os.path.basename(repo_root)}.{tag}.lock")


def acquire_repo_locks(
    repos: Iterable[str],
    *,
    wait_seconds: float = DEFAULT_WAIT_SECONDS,
    poll_seconds: float = 1.0,
    on_wait: Callable[[], None] | None = None,
) -> list[tuple[str, object]]:
    """Acquire every repo lock all-or-nothing; returns held ``(repo, fh)`` pairs."""
    if fcntl is None:
        return []
    pending = list(dict.fromkeys(repos))
    if not pending:
        return []
    os.makedirs(LOCK_DIR, exist_ok=True)
    deadline = time.monotonic() + max(0.0, wait_seconds)
    while True:
        held: list[tuple[str, object]] = []
        blocked: list[str] = []
        for repo in pending:
            fh = open(_lock_path(repo), "a")
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                fh.close()
                blocked.append(repo)
            else:
                held.append((repo, fh))
        if not blocked:
            return held
        release_repo_locks(held)
        if time.monotonic() >= deadline:
            raise RepoLockTimeout(blocked)
        if on_wait:
            try:
                on_wait()
            except Exception:
                pass
        time.sleep(poll_seconds)


def release_repo_locks(held: Iterable[tuple[str, object]]) -> None:
    for _repo, fh in held:
        if fcntl is not None:
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
        try:
            fh.close()
        except OSError:
            pass


_HELD_BY_PID: dict[int, list[tuple[str, object]]] = {}


def hold_for_process(repos: Iterable[str]) -> list[tuple[str, object]]:
    held = acquire_repo_locks(repos)
    _HELD_BY_PID[os.getpid()] = held
    return held


@atexit.register
def _release_at_exit() -> None:
    held = _HELD_BY_PID.pop(os.getpid(), [])
    release_repo_locks(held)
