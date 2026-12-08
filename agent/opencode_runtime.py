"""OpenCode ACP runtime — the ``opencode_acp`` api_mode (Path A).

A normal Hermes worker runs this turn loop instead of the OpenAI/Anthropic
transport: the Hermes dispatcher still owns the card, system prompt, env,
goal loop and stop gates, while ``opencode acp`` runs the agentic loop.  The
kanban tool surface is bridged back into opencode through the existing
``hermes-tools`` MCP server, exactly like the Codex app-server runtime.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import os
import re
import shlex
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
from types import SimpleNamespace
from typing import Any, Callable, Dict, List, Optional

from agent import opencode_repo_locks as repo_locks
from agent.transports.opencode_acp import (
    OpencodeACPClient,
    OpencodeACPError,
    OpencodeTurnResult,
    build_opencode_env,
    project_turn,
)

logger = logging.getLogger(__name__)

_OPENCODE_DATA_ROOT = os.path.expanduser("~/.hermes/opencode-data")
_OPENCODE_CACHE_ROOT = os.path.expanduser("~/.hermes/cache/opencode-runtime")
# Shared package/tool caches that cards may write. Keep these narrow: they are
# the expensive, reusable caches; per-card build outputs stay under the task dir.
_OPENCODE_SHARED_WRITE_CACHES = (
    "~/.cache/ccache-dr360",
    "~/.cache/uv",
    "~/.cache/pip",
    "~/.npm",
    "~/.cache/node-gyp",
    "~/.nuget",
    "~/.local/share/NuGet",
    "~/.dotnet",
    "~/.templateengine",
)
# OpenCode's `steps` is an agentic-iteration cap; if an agent config sets it,
# cards can be forced to summarize before the work is done. Keep the dispatcher
# workers effectively unbounded while still using a finite JSON number.
_OPENCODE_AGENT_STEPS = 1_000_000
_HERMES_TOOLS_SERVER = "hermes-tools"


def _config() -> dict:
    try:
        from hermes_cli.config import load_config
        return load_config() or {}
    except Exception:
        return {}


def _model_cfg() -> dict:
    model = _config().get("model")
    return model if isinstance(model, dict) else {}


def _task_id(agent, effective_task_id: str = "") -> str:
    """The kanban card id for per-task state, independent of Hermes turn ids."""
    return (
        str(os.environ.get("HERMES_KANBAN_TASK") or "").strip()
        or str(effective_task_id or "").strip()
        or str(getattr(agent, "session_id", "") or "").strip()
        or "session"
    )


def _workspace(agent) -> str:
    for candidate in (
        os.environ.get("HERMES_KANBAN_WORKSPACE"),
        os.environ.get("TERMINAL_CWD"),
        getattr(agent, "terminal_cwd", None),
        os.getcwd(),
    ):
        if candidate and os.path.isdir(candidate):
            return os.path.abspath(candidate)
    return os.getcwd()


def _task_body(agent, effective_task_id: str) -> str:
    db_path = os.environ.get("HERMES_KANBAN_DB") or os.path.expanduser("~/.hermes/kanban.db")
    task_id = _task_id(agent, effective_task_id)
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5)
        try:
            row = conn.execute("SELECT body FROM tasks WHERE id = ?", (task_id,)).fetchone()
            return str(row[0] or "") if row else ""
        finally:
            conn.close()
    except Exception:
        return ""


_SYSTEM_COMMENT_PREFIXES = ("BLOCKED:", "SCHEDULED:", "HOLD:", "UNBLOCKED:")


def _task_instructions(agent, effective_task_id: str) -> str:
    """Current card title/body/comments, in the same spirit as the old lane prompt."""
    db_path = os.environ.get("HERMES_KANBAN_DB") or os.path.expanduser("~/.hermes/kanban.db")
    task_id = _task_id(agent, effective_task_id)
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5)
        try:
            row = conn.execute(
                "SELECT title, body, skills FROM tasks WHERE id = ?", (task_id,)
            ).fetchone()
            if row is None:
                return ""
            title, body, skills = row
            comments = conn.execute(
                "SELECT author, body FROM task_comments WHERE task_id = ? "
                "ORDER BY created_at ASC, id ASC", (task_id,)
            ).fetchall()
        finally:
            conn.close()
    except Exception:
        return ""
    parts = [f"Title: {title or ''}"]
    if body:
        parts.append(f"Body:\n{body}")
    if skills:
        parts.append(f"Skills: {skills}")
    for author, comment in comments:
        text = str(comment or "").strip()
        if text and not text.startswith(_SYSTEM_COMMENT_PREFIXES):
            parts.append(f"Comment by {author or 'unknown'}:\n{text}")
    return "\n\n".join(parts).strip()


def _card_fingerprint(agent, effective_task_id: str) -> str:
    instructions = _task_instructions(agent, effective_task_id)
    return hashlib.sha256(instructions.encode("utf-8")).hexdigest() if instructions else ""


def _resume_guard_prompt(agent, effective_task_id: str, *, changed: bool) -> str:
    if changed:
        instructions = _task_instructions(agent, effective_task_id)
        if len(instructions) > 12000:
            instructions = instructions[:8000] + "\n[...middle elided...]\n" + instructions[-3500:]
        return (
            "CARD INSTRUCTIONS CHANGED SINCE YOUR PREVIOUS SESSION.\n"
            "Your earlier session context is stale where it conflicts with the current card. "
            "The current card below is authoritative; reconcile any work already done to it.\n\n"
            "--- CURRENT CARD ---\n"
            f"{instructions}\n"
            "--- END CURRENT CARD ---\n\n"
            "Continue the task from this current card. Call kanban_show() if you need the "
            "machine-readable task state, comments, or run history."
        )
    return (
        "RESUME CHECK: This is a resumed session for the same card. Before doing any work, "
        "call kanban_show() with no arguments and confirm the title, body, and comments still "
        "match what you already know. If anything changed, follow the current card. Then continue."
    )


def _block_card(task_id: str, reason: str) -> None:
    if not task_id:
        return
    hermes_bin = os.environ.get("HERMES_BIN") or "hermes"
    with contextlib.suppress(Exception):
        subprocess.run(
            [hermes_bin, "kanban", "block", task_id, "--reason", reason],
            capture_output=True, text=True, timeout=60,
            stdin=subprocess.DEVNULL,
        )


def _ensure_repo_locks(agent, effective_task_id: str) -> Optional[str]:
    """Acquire write-target repo locks.

    Returns ``None`` on success, or the deferred-block reason when the wait
    timed out. A timeout is a clean card defer, not a failed run: the caller
    must return a completed turn after the card has been blocked.
    """
    if getattr(agent, "_opencode_repo_locks", None) is not None:
        return None
    # Interactive opencode sessions have no card and may live for days in the
    # gateway; repo locks are only for dispatcher-owned kanban workers.
    if not os.environ.get("HERMES_KANBAN_TASK"):
        agent._opencode_repo_locks = []
        return None
    lock_mode = repo_locks.mode()
    body = _task_body(agent, effective_task_id) if lock_mode in (repo_locks._REPO, repo_locks._AUTO) else ""
    repos = repo_locks.repos_for_task(body, _data_home(agent, effective_task_id), lock_mode)
    if not repos:
        agent._opencode_repo_locks = []
        return None

    def _wait() -> None:
        fn = getattr(agent, "_touch_activity", None)
        if callable(fn):
            with contextlib.suppress(Exception):
                fn("opencode runtime: waiting for repo lock")

    try:
        held = repo_locks.acquire_repo_locks(repos, on_wait=_wait)
    except repo_locks.RepoLockTimeout as exc:
        reason = (
            f"deferred: {exc}. Another worker is editing "
            f"{', '.join(os.path.basename(r) for r in exc.blocked)}; "
            "unblock to retry once it finishes."
        )
        _block_card(effective_task_id, reason)
        agent._opencode_repo_locks = []
        return reason
    agent._opencode_repo_locks = held
    return None


def _system_prompt(agent) -> str:
    prompt = getattr(agent, "_cached_system_prompt", None) or ""
    if getattr(agent, "ephemeral_system_prompt", None):
        prompt = (prompt + "\n\n" + agent.ephemeral_system_prompt).strip()
    return prompt


_OPENCODE_LANE_GUIDANCE = (
    "\n\n## OpenCode lane execution guidance\n"
    "Your card home is `$HERMES_TASK_DIR`, and the runtime starts your shell in "
    "`$WT` with `HERMES_TASK_DIR`, `WT`, `SCRATCH`, `TMPDIR`/`TMP`/`TEMP` already "
    "exported. Do not `cd` into `$WT` and do not source `task.env` just to obtain "
    "those variables; use relative paths from the current directory. Write files "
    "only under `$HERMES_TASK_DIR` (including `$WT`, `$SCRATCH`, and `$TMPDIR`); "
    "writes anywhere else are denied and cost a turn. `task.env` is available for "
    "scripts that need a clean shell, and it auto-loads an optional "
    "`$HERMES_TASK_DIR/card.env`. "
    "Long-running work (builds, full test batteries, code generation, encoders, "
    "large searches) must run in the BACKGROUND, not as one blocking foreground "
    "command. Start it detached with its log under `$TMPDIR` or `$SCRATCH` "
    "(e.g. `nohup ... > \"$TMPDIR/<name>.log\" 2>&1 &` or `setsid ...`), keep the "
    "turn responsive, poll the log with short commands, and call "
    "`kanban_heartbeat(note=...)` between polls. This keeps your kanban claim "
    "alive and lets you report progress. Do not run a single foreground command for "
    "hours; if it truly cannot be backgrounded, heartbeat before starting it and "
    "keep the foreground window short."
)


def _instructions_text(agent) -> str:
    base = _system_prompt(agent)
    return (base + _OPENCODE_LANE_GUIDANCE).strip() if base else _OPENCODE_LANE_GUIDANCE.strip()


def _instructions_path(agent, effective_task_id: str) -> Optional[str]:
    prompt = _instructions_text(agent)
    if not prompt.strip():
        return None
    key = re.sub(r"[^A-Za-z0-9_.-]", "_", _task_id(agent, effective_task_id))
    os.makedirs(_OPENCODE_CACHE_ROOT, exist_ok=True)
    path = os.path.join(_OPENCODE_CACHE_ROOT, f"{key}.instructions.md")
    tmp = f"{path}.tmp.{os.getpid()}.{threading.get_ident()}"
    try:
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(prompt)
        os.replace(tmp, path)
    except Exception:
        with contextlib.suppress(Exception):
            os.remove(tmp)
        return None
    return path


def _mcp_config(instructions_path: Optional[str], task_dir: str = "") -> str:
    env: dict[str, str] = {
        "HERMES_QUIET": "1",
        "HERMES_REDACT_SECRETS": "true",
        # The MCP server must see the dispatcher-owned worker identity, not
        # a delegate child marker inherited from some parent process.
        "HERMES_DELEGATED_CHILD_CONTEXT": "",
    }
    for key in (
        "HERMES_HOME", "PYTHONPATH", "HERMES_PROFILE",
        "HERMES_KANBAN_TASK", "HERMES_KANBAN_RUN_ID", "HERMES_KANBAN_CLAIM_LOCK",
        "HERMES_KANBAN_DB", "HERMES_KANBAN_BOARD", "HERMES_KANBAN_WORKSPACES_ROOT",
        "HERMES_KANBAN_ROOT", "HERMES_SESSION_SOURCE",
    ):
        value = os.environ.get(key)
        if value:
            env[key] = value
    if not env.get("PYTHONPATH"):
        # The launcher's bootstrap normally exports this; reconstruct it for
        # embedded hosts so `python -m agent.transports...` can still import.
        parts = [p for p in sys.path if p and (
            p.endswith("hermes-agent") or "site-packages" in p)]
        if parts:
            env["PYTHONPATH"] = os.pathsep.join(parts)
    if task_dir:
        task_dir = os.path.abspath(task_dir)
        env["HERMES_TASK_DIR"] = task_dir
        env["WT"] = os.path.join(task_dir, "wt")
        env["SCRATCH"] = os.path.join(task_dir, "scratch")
        env["TMPDIR"] = env["TMP"] = env["TEMP"] = os.path.join(task_dir, "tmp")
        env["BASH_ENV"] = os.path.join(task_dir, "bash_env.sh")
    # `sys.executable -m` works like the codex runtime: PYTHONPATH carries the
    # Hermes root, and the server's __main__ bootstrap resolves the managed
    # venv/mcp site-packages.
    cfg: dict[str, Any] = {
        "mcp": {
            _HERMES_TOOLS_SERVER: {
                "type": "local",
                "command": [sys.executable, "-m", "agent.transports.hermes_tools_mcp_server"],
                "environment": env,
                "enabled": True,
            }
        }
    }
    if task_dir:
        cfg["agent"] = {
            name: {"steps": _OPENCODE_AGENT_STEPS}
            for name in ("build", "general")
        }
    if instructions_path:
        cfg["instructions"] = [instructions_path]
    if task_dir:
        # BASH_ENV is only honored by bash; pin the shell so task.env/card.env
        # load for every non-interactive command without per-command `source`.
        cfg["shell"] = "/bin/bash"

        def _path_variants(path: str) -> tuple[str, ...]:
            # OpenCode matches some edit resources with the leading slash
            # stripped (e.g. ``home/hermes/...``); allow both spellings.
            return (path, path.lstrip("/")) if path.startswith("/") else (path,)

        # OpenCode V1 presents edit resources in several forms (absolute,
        # leading-slash-stripped, cwd-relative), which makes a permission
        # allowlist unreliable. Allow the tool through the permission layer;
        # the tool-policy plugin enforces the task-dir/cache write boundary on
        # the actual tool input before execution.
        read_rules = {
            "*": "allow",
            "*.env": "allow",
            "*.env.*": "allow",
        }
        cfg["permission"] = {
            "edit": "allow",
            "read": read_rules,
            "external_directory": {
                prefix + suffix: "allow"
                for prefix in _path_variants(task_dir)
                for suffix in ("/*", "/**")
            },
        }
    return json.dumps(cfg)


def _data_home(agent, effective_task_id: str) -> str:
    cfg = _model_cfg()
    explicit = str(cfg.get("opencode_data_home") or "").strip()
    if explicit:
        return os.path.expanduser(explicit)
    key = re.sub(r"[^A-Za-z0-9_.-]", "_", _task_id(agent, effective_task_id))
    return os.path.join(_OPENCODE_DATA_ROOT, key)


def _state_path(agent, effective_task_id: str) -> str:
    return os.path.join(_data_home(agent, effective_task_id), "runtime_state.json")


def _prompt_hash(prompt: str) -> str:
    return hashlib.sha256((prompt or "").encode("utf-8")).hexdigest()


def _clear_state(agent, effective_task_id: str) -> None:
    with contextlib.suppress(Exception):
        os.remove(_state_path(agent, effective_task_id))


def _load_state(agent, effective_task_id: str) -> dict:
    try:
        with open(_state_path(agent, effective_task_id), encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_state(agent, effective_task_id: str, *, session_id: str, prompt: str,
                stop_reason: str = "", error: Optional[str] = None,
                card_fingerprint: str = "", resume_disabled: Optional[bool] = None) -> None:
    try:
        path = _state_path(agent, effective_task_id)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        payload = {
            "session_id": session_id,
            "system_prompt_sha256": _prompt_hash(prompt),
            "card_fingerprint": card_fingerprint,
            "resume_disabled": bool(resume_disabled) if resume_disabled is not None else False,
            "stop_reason": stop_reason,
            "error": error,
            "saved_at": int(time.time()),
            "provider": getattr(agent, "provider", "") or "",
            "model": getattr(agent, "model", "") or "",
        }
        tmp = f"{path}.tmp.{os.getpid()}.{threading.get_ident()}"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(payload, fh)
        os.replace(tmp, path)
    except Exception:
        logger.debug("opencode runtime state save skipped", exc_info=True)


def _as_bool(value: Any, default: bool) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


def _fresh_on_instruction_change() -> bool:
    """When the card changed and resume is enabled, start a new session instead
    of resuming the old one with a change notice. Default: resume + notice."""
    raw = os.environ.get("HERMES_OPENCODE_FRESH_ON_CHANGE")
    if raw is not None:
        return _as_bool(raw, False)
    return _as_bool(_model_cfg().get("opencode_fresh_on_instruction_change"), False)


def _resume_enabled() -> bool:
    # Resume is ON by default now that the card-fingerprint guard exists.
    raw = os.environ.get("HERMES_OPENCODE_RESUME_SESSIONS")
    if raw is not None:
        return _as_bool(raw, True)
    return _as_bool(_model_cfg().get("opencode_resume_sessions"), True)


def _task_wt_dir(agent, effective_task_id: str) -> str:
    return os.path.join(_data_home(agent, effective_task_id), "wt")


def _task_scratch_dir(agent, effective_task_id: str) -> str:
    return os.path.join(_data_home(agent, effective_task_id), "scratch")


def _task_tmp_dir(agent, effective_task_id: str) -> str:
    return os.path.join(_data_home(agent, effective_task_id), "tmp")


def _task_env_path(agent, effective_task_id: str) -> str:
    return os.path.join(_data_home(agent, effective_task_id), "task.env")


def _task_bash_env_path(agent, effective_task_id: str) -> str:
    return os.path.join(_data_home(agent, effective_task_id), "bash_env.sh")


def _write_task_env(agent, effective_task_id: str) -> None:
    task_dir = _data_home(agent, effective_task_id)
    values = {
        "HERMES_TASK_DIR": task_dir,
        "WT": _task_wt_dir(agent, effective_task_id),
        "SCRATCH": _task_scratch_dir(agent, effective_task_id),
        "TMPDIR": _task_tmp_dir(agent, effective_task_id),
        "TMP": _task_tmp_dir(agent, effective_task_id),
        "TEMP": _task_tmp_dir(agent, effective_task_id),
        "TASK": _task_id(agent, effective_task_id),
        "HERMES_KANBAN_TASK": os.environ.get("HERMES_KANBAN_TASK", ""),
        "HERMES_KANBAN_WORKSPACE": os.environ.get("HERMES_KANBAN_WORKSPACE", ""),
        "HERMES_KANBAN_BRANCH": os.environ.get("HERMES_KANBAN_BRANCH", ""),
    }
    body = "\n".join(
        f"export {key}={shlex.quote(str(value))}"
        for key, value in values.items() if value
    ) + "\n"
    body += (
        "# Optional card-specific env (written by the repo workflow).\n"
        "if [ -f \"$HERMES_TASK_DIR/card.env\" ]; then\n"
        "    . \"$HERMES_TASK_DIR/card.env\"\n"
        "fi\n"
    )
    path = _task_env_path(agent, effective_task_id)
    tmp = f"{path}.tmp.{os.getpid()}.{threading.get_ident()}"
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(body)
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except Exception:
        logger.debug("opencode task.env write skipped", exc_info=True)
        with contextlib.suppress(Exception):
            os.remove(tmp)


def _write_bash_env(agent, effective_task_id: str) -> None:
    """BASH_ENV wrapper: load task env, then enter the current worktree.

    OpenCode's child cwd is the worktree, but a worker that removes and
    recreates ``$WT`` leaves the process cwd pointing at a deleted inode.  Every
    non-interactive bash command starts there; this wrapper makes each command
    re-enter the current path before running, so callers do not need a manual
    ``cd "$WT"`` prefix.
    """
    path = _task_bash_env_path(agent, effective_task_id)
    body = (
        '_hermes_task_dir=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)\n'
        'if [ -f "$_hermes_task_dir/task.env" ]; then\n'
        '    . "$_hermes_task_dir/task.env"\n'
        'fi\n'
        'if [ -n "${WT:-}" ] && [ -d "$WT" ]; then\n'
        '    cd "$WT" || true\n'
        'fi\n'
        'unset _hermes_task_dir\n'
    )
    tmp = f"{path}.tmp.{os.getpid()}.{threading.get_ident()}"
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(body)
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except Exception:
        logger.debug("opencode bash_env.sh write skipped", exc_info=True)
        with contextlib.suppress(Exception):
            os.remove(tmp)


def _apply_task_dir_env(env: dict, task_dir: str) -> dict:
    task_dir = os.path.abspath(task_dir)
    env["HERMES_TASK_DIR"] = task_dir
    env["WT"] = os.path.join(task_dir, "wt")
    env["SCRATCH"] = os.path.join(task_dir, "scratch")
    env["TMPDIR"] = env["TMP"] = env["TEMP"] = os.path.join(task_dir, "tmp")
    env["BASH_ENV"] = os.path.join(task_dir, "bash_env.sh")
    env.setdefault("UV_CACHE_DIR", os.path.expanduser("~/.cache/uv"))
    env.setdefault("PIP_CACHE_DIR", os.path.expanduser("~/.cache/pip"))
    env.setdefault("npm_config_cache", os.path.expanduser("~/.npm"))
    env.setdefault("NUGET_PACKAGES", os.path.expanduser("~/.nuget/packages"))
    env.setdefault(
        "NUGET_HTTP_CACHE_PATH",
        os.path.expanduser("~/.local/share/NuGet/http-cache"),
    )
    env.setdefault("DOTNET_CLI_HOME", os.path.expanduser("~/.dotnet"))
    return env


def _git_cmd(wt: str, *args: str, timeout: int = 20):
    try:
        return subprocess.run(
            ["git", "-C", wt, *args], capture_output=True, text=True,
            timeout=timeout, stdin=subprocess.DEVNULL,
        )
    except Exception:
        return None


def _worktree_state(wt: str) -> dict:
    inside = _git_cmd(wt, "rev-parse", "--is-inside-work-tree")
    if not inside or inside.returncode != 0 or inside.stdout.strip() != "true":
        return {"git": False, "dirty": False, "unpushed": False, "verifiable": True}
    status = _git_cmd(wt, "status", "--porcelain")
    dirty = bool(status and status.returncode == 0 and status.stdout.strip())
    base = None
    upstream = _git_cmd(wt, "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}")
    if upstream and upstream.returncode == 0 and upstream.stdout.strip():
        base = upstream.stdout.strip()
    else:
        for candidate in ("origin/main", "origin/master"):
            exists = _git_cmd(wt, "rev-parse", "--verify", "--quiet", candidate)
            if exists and exists.returncode == 0:
                base = candidate
                break
    verifiable = base is not None
    unpushed = False
    if base:
        count = _git_cmd(wt, "rev-list", "--count", f"{base}..HEAD")
        try:
            unpushed = int((count.stdout if count else "0").strip() or "0") > 0
        except ValueError:
            unpushed = True
    return {"git": True, "dirty": dirty, "unpushed": unpushed,
            "verifiable": verifiable, "base": base}


def _remove_worktree(wt: str) -> None:
    common = _git_cmd(wt, "rev-parse", "--git-common-dir")
    common_dir = (common.stdout.strip() if common and common.returncode == 0 else "")
    subprocess.run(
        ["git", "-C", wt, "worktree", "remove", "--force", wt],
        capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL,
    )
    if os.path.isdir(wt):
        shutil.rmtree(wt, ignore_errors=True)
    if common_dir:
        if not os.path.isabs(common_dir):
            common_dir = os.path.join(wt, common_dir)
        subprocess.run(
            ["git", "--git-dir", common_dir, "worktree", "prune"],
            capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL,
        )
    os.makedirs(wt, exist_ok=True)


def _resume_context_matches(agent, effective_task_id: str) -> bool:
    if not _resume_enabled():
        return False
    state = _load_state(agent, effective_task_id)
    if not state.get("session_id") or state.get("resume_disabled"):
        return False
    if state.get("system_prompt_sha256") != _prompt_hash(_instructions_text(agent)):
        return False
    return state.get("card_fingerprint") == _card_fingerprint(agent, effective_task_id)


def ensure_task_dir(agent, effective_task_id: str) -> None:
    """Create the card home, write task.env, and apply worktree freshness rules."""
    task_dir = _data_home(agent, effective_task_id)
    wt = _task_wt_dir(agent, effective_task_id)
    for path in (task_dir, _task_scratch_dir(agent, effective_task_id),
                 _task_tmp_dir(agent, effective_task_id)):
        os.makedirs(path, exist_ok=True)
    _write_task_env(agent, effective_task_id)
    _write_bash_env(agent, effective_task_id)
    if not os.path.isdir(wt):
        os.makedirs(wt, exist_ok=True)
        return
    if _resume_context_matches(agent, effective_task_id):
        return
    state = _worktree_state(wt)
    if not state.get("git"):
        return
    if state.get("dirty") or state.get("unpushed") or not state.get("verifiable"):
        details = []
        if state.get("dirty"):
            details.append("uncommitted changes")
        if state.get("unpushed"):
            details.append("unpushed commits")
        if not state.get("verifiable"):
            details.append("cannot verify upstream/base")
        agent._opencode_task_dir_notice = (
            f"PREVIOUS WORKTREE PRESERVED at {wt}: {', '.join(details)}. "
            "Inspect it and decide whether to continue from it or start over; "
            "do not assume it is clean or based on current main."
        )
        return
    # The ACP child's cwd is this worktree; close it before replacing the dir.
    with contextlib.suppress(Exception):
        _close_client(agent)
    _remove_worktree(wt)


def _make_client(agent, effective_task_id: str, on_update: Callable[[str, dict], None]) -> OpencodeACPClient:
    cfg = _model_cfg()
    config_home = str(cfg.get("opencode_config_home") or "").strip() or None
    data_home = _data_home(agent, effective_task_id)
    wt = _task_wt_dir(agent, effective_task_id)
    scratch = _task_scratch_dir(agent, effective_task_id)
    tmp = _task_tmp_dir(agent, effective_task_id)
    for path in (wt, scratch, tmp):
        os.makedirs(path, exist_ok=True)
    instructions = _instructions_path(agent, effective_task_id)
    env = build_opencode_env(
        config_home=config_home,
        data_home=data_home,
        config_content=_mcp_config(instructions, data_home),
    )
    _apply_task_dir_env(env, data_home)
    client = OpencodeACPClient(
        cwd=wt,
        env=env,
        opencode_bin=(getattr(agent, "acp_command", None)
                      or str(cfg.get("opencode_bin") or "").strip() or None),
        opencode_args=(getattr(agent, "acp_args", None) or None),
        on_update=on_update,
        rpc_timeout_secs=0.0,
    )
    client.start()
    return client


def _close_client(agent) -> None:
    client = getattr(agent, "_opencode_client", None)
    if client is not None:
        with contextlib.suppress(Exception):
            client.close()
    agent._opencode_client = None


def close_opencode_runtime(agent, *, graceful: bool = True) -> None:
    """Close the persistent ACP child for an agent that is shutting down.

    Unlike the mid-run ``_close_client`` path, this is reached from process
    shutdown (the kanban hard-exit signal handler and ``_run_cleanup``). Without
    it the ``opencode acp`` child outlives a SIGTERM'd worker and keeps running
    its in-flight turn against a card that no longer owns it (#76196 class).
    ``graceful=False`` (signal handler) group-kills without the session RPCs.
    """
    client = getattr(agent, "_opencode_client", None)
    if client is None:
        return
    try:
        if graceful:
            client.close()
        else:
            client.kill()
    finally:
        agent._opencode_client = None


_OPENCODE_TOOL_NAMES = {
    "bash": "terminal", "shell": "terminal", "terminal": "terminal",
    "exec": "terminal", "execute": "terminal", "run": "terminal",
    "read": "read_file", "read_file": "read_file",
    "write": "write_file", "write_file": "write_file", "create": "write_file",
    "edit": "patch", "patch": "patch", "apply_patch": "patch", "modify": "patch",
    "glob": "search_files", "grep": "search_files", "search": "search_files",
    "list": "search_files",
    "webfetch": "web_extract", "fetch": "web_extract",
    "websearch": "web_search",
}
_OPENCODE_TOOL_KINDS = {
    "execute": "terminal", "bash": "terminal", "shell": "terminal",
    "read": "read_file", "write": "write_file", "edit": "patch",
    "search": "search_files", "fetch": "web_extract",
}
_OPENCODE_DB_TOOL_NAMES = {
    "terminal": {"bash", "shell", "terminal", "exec", "run"},
    "read_file": {"read"},
    "write_file": {"write", "create"},
    "patch": {"edit", "patch", "apply_patch", "modify"},
    "search_files": {"grep", "glob", "search", "list"},
    "web_extract": {"webfetch", "fetch"},
    "web_search": {"websearch"},
}


def _opencode_tool_name(update: dict) -> str:
    raw = str(update.get("name") or "").strip().lower()
    kind = str(update.get("kind") or "").strip().lower()
    return _OPENCODE_TOOL_NAMES.get(raw) or _OPENCODE_TOOL_KINDS.get(kind) or raw or kind or "tool"


def _opencode_tool_args(tool: str, raw_in: dict, title: str) -> dict:
    args = dict(raw_in or {})
    if tool == "terminal":
        command = raw_in.get("command") or raw_in.get("cmd")
        if command:
            args["command"] = command
            # Hermes' terminal display normally summarises compound commands
            # (`sleep 3 + 1 command`); the worker log wants the real command.
            args["_display_command"] = command
    elif tool in ("read_file", "write_file", "patch"):
        file_path = raw_in.get("filePath") or raw_in.get("path")
        if file_path:
            args["path"] = file_path
    elif tool == "search_files":
        pattern = raw_in.get("pattern") or raw_in.get("query")
        if pattern:
            args["pattern"] = pattern
        args.setdefault("target", "files" if raw_in.get("paths") is not None else "content")
    return args


def _opencode_tool_preview(tool: str, args: dict, title: str) -> str:
    if tool == "terminal":
        return str(args.get("command") or title or "")
    if tool in ("read_file", "write_file", "patch"):
        return str(args.get("path") or title or "")
    if tool == "search_files":
        return str(args.get("pattern") or title or "")
    return str(title or tool)


def _has_tool_input(tool: str, args: dict) -> bool:
    if tool == "terminal":
        return bool(args.get("command"))
    if tool in ("read_file", "write_file", "patch"):
        return bool(args.get("path"))
    if tool == "search_files":
        return bool(args.get("pattern"))
    return True


def _opencode_part_args(agent, effective_task_id: str, tcid: str, raw_name: str, tool: str = "") -> dict:
    """Recover a tool's full input from opencode's own session DB.

    ACP ``tool_call`` updates occasionally arrive without ``rawInput`` (the
    completion update is display-only). The DB is authoritative and already
    has the full command/path, so use it only as a completion-time fallback.
    """
    db_path = os.path.join(_data_home(agent, effective_task_id), "opencode.db")
    if not os.path.exists(db_path):
        return {}
    known_names = _OPENCODE_DB_TOOL_NAMES.get(tool)
    if not known_names:
        # Unknown ACP tool name: the most recent completed part with a non-empty
        # input is still the call that just finished (opencode is sequential).
        known_names = {raw_name} if raw_name else None
    # The ACP completion frame can beat opencode's own DB write by a few ms;
    # retry briefly so the displayed command is the full one.
    for attempt in range(3):
        try:
            conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5)
            try:
                # No session filter: the ACP session id and the DB session id can
                # diverge after a resume, and callID is unique across the DB.
                rows = conn.execute(
                    "SELECT data FROM part WHERE data LIKE ? "
                    "ORDER BY time_created DESC LIMIT 200",
                    ('%"type":"tool"%',),
                ).fetchall()
            finally:
                conn.close()
        except Exception:
            rows = []
        fallback: dict = {}
        for (data,) in rows:
            try:
                part = json.loads(data)
            except Exception:
                continue
            if part.get("type") != "tool":
                continue
            state = part.get("state") or {}
            payload = state.get("input") if isinstance(state.get("input"), dict) else {}
            if str(part.get("callID") or "") == tcid:
                return payload
            if (not fallback and payload and state.get("status") == "completed"
                    and (known_names is None or str(part.get("tool") or "") in known_names)):
                fallback = payload
        if fallback or attempt == 2:
            return fallback
        time.sleep(0.1)
    return {}


def _event_bridge(agent, effective_task_id: str = "") -> Callable[[str, dict], None]:
    """Forward opencode ACP updates to Hermes' live progress/stream callbacks."""
    started: dict[str, dict[str, Any]] = {}
    completed: set[str] = set()
    did_warn = {"value": False}

    def _call(attr: str, *args: Any, **kwargs: Any) -> None:
        fn = getattr(agent, attr, None)
        if not callable(fn):
            return
        with contextlib.suppress(Exception):
            fn(*args, **kwargs)

    def on_update(kind: str, update: dict) -> None:
        _call("_touch_activity", f"opencode acp: {kind}")
        if kind == "agent_message_chunk":
            content = update.get("content") or {}
            if isinstance(content, dict) and content.get("type") == "text":
                text = str(content.get("text") or "")
                if text:
                    _call("_fire_stream_delta", text)
            return
        if kind == "agent_thought_chunk":
            content = update.get("content") or {}
            if isinstance(content, dict) and content.get("type") == "text":
                text = str(content.get("text") or "")
                if text:
                    _call("_fire_reasoning_delta", text)
            return
        if kind not in ("tool_call", "tool_call_update"):
            return
        tcid = str(update.get("toolCallId") or "")
        title = str(update.get("title") or "")
        raw_name = str(update.get("name") or "").strip().lower()
        tool = _opencode_tool_name(update)
        status = str(update.get("status") or "")
        raw_in = update.get("rawInput") if isinstance(update.get("rawInput"), dict) else {}
        args = _opencode_tool_args(tool, raw_in, title)
        preview = _opencode_tool_preview(tool, args, title) or raw_name or tool
        if not tcid or tcid in completed:
            return
        entry = started.get(tcid)
        if entry is None:
            announce = _has_tool_input(tool, args)
            entry = {
                "tool": tool, "raw_name": raw_name, "args": dict(args),
                "start": time.monotonic(), "announced": announce,
            }
            started[tcid] = entry
            if announce:
                _call("tool_progress_callback", "tool.started", tool, preview, args)
                _call("tool_start_callback", f"opencode_{tcid}", tool, args)
        else:
            # rawInput often lands on a later tool_call_update. Fill the missing
            # fields so the completion line can show the full command/path.
            for key, value in args.items():
                if value and not entry["args"].get(key):
                    entry["args"][key] = value
            if entry["tool"] in ("tool", "other") and tool not in ("tool", "other"):
                entry["tool"] = tool
            if not entry["announced"] and _has_tool_input(entry["tool"], entry["args"]):
                entry["announced"] = True
                preview_now = _opencode_tool_preview(entry["tool"], entry["args"], title) or raw_name or entry["tool"]
                _call("tool_progress_callback", "tool.started", entry["tool"], preview_now, entry["args"])
                _call("tool_start_callback", f"opencode_{tcid}", entry["tool"], entry["args"])
        if status in ("completed", "failed", "error", "cancelled"):
            entry = started.pop(tcid, None)
            name = entry["tool"] if entry else tool
            call_args = dict(entry["args"]) if entry else dict(args)
            if not any(call_args.get(k) for k in ("command", "path", "pattern")):
                db_args = _opencode_tool_args(
                    name,
                    _opencode_part_args(
                        agent, effective_task_id, tcid,
                        (entry.get("raw_name") if entry else raw_name) or raw_name,
                        name,
                    ),
                    title,
                )
                for key, value in db_args.items():
                    if value and not call_args.get(key):
                        call_args[key] = value
            if name == "terminal" and not call_args.get("command"):
                # Last-resort label: a blank command line is worse than the tool
                # name when ACP omitted both rawInput and a usable title.
                call_args["command"] = title or raw_name or "terminal"
            if entry is None or not entry.get("announced"):
                preview_now = _opencode_tool_preview(name, call_args, title) or raw_name or name
                _call("tool_progress_callback", "tool.started", name, preview_now, call_args)
                _call("tool_start_callback", f"opencode_{tcid}", name, call_args)
            completed.add(tcid)
            result = update.get("rawOutput")
            is_error = status in ("failed", "error", "cancelled")
            duration = (time.monotonic() - entry["start"]) if entry else None
            _call("tool_progress_callback", "tool.completed", name, None, None,
                  duration=duration, is_error=is_error, result=result)
            _call("tool_complete_callback", f"opencode_{tcid}", name, call_args, result)

    return on_update


def _ensure_client(agent, effective_task_id: str, on_update: Callable[[str, dict], None]) -> OpencodeACPClient:
    prompt = _instructions_text(agent)
    client = getattr(agent, "_opencode_client", None)
    stored_prompt = getattr(agent, "_opencode_system_prompt", None)
    stored_sid = str(getattr(agent, "_opencode_session_id", "") or "")
    resume_enabled = _resume_enabled()
    if client is None and not stored_sid:
        state = _load_state(agent, effective_task_id)
        current_fp = _card_fingerprint(agent, effective_task_id)
        if resume_enabled and state.get("session_id") and not state.get("resume_disabled"):
            is_kanban = bool(os.environ.get("HERMES_KANBAN_TASK"))
            if state.get("system_prompt_sha256") != _prompt_hash(prompt):
                pass  # system prompt changed: old identity is stale
            elif not is_kanban:
                # Interactive session: resume normally; there is no card body
                # fingerprint or change notice to apply.
                stored_sid = str(state["session_id"])
                agent._opencode_session_id = stored_sid
            elif current_fp and state.get("card_fingerprint") == current_fp:
                stored_sid = str(state["session_id"])
                agent._opencode_session_id = stored_sid
                agent._opencode_resume_preamble = _resume_guard_prompt(
                    agent, effective_task_id, changed=False)
            else:
                # Same system prompt but the card changed (or predates
                # fingerprinting). Default: keep the session and inject the
                # current card as a change notice; fresh_on_change opts into
                # discarding the old context.
                agent._opencode_resume_preamble = _resume_guard_prompt(
                    agent, effective_task_id, changed=True)
                if not _fresh_on_instruction_change():
                    stored_sid = str(state["session_id"])
                    agent._opencode_session_id = stored_sid
    if client is not None and getattr(getattr(client, "_stop", None), "is_set", lambda: False)():
        # The ACP child died between turns; respawn and resume the stored
        # session instead of failing the next prompt on a dead transport.
        _close_client(agent)
        client = None
    if client is not None and stored_prompt is not None and stored_prompt != prompt:
        # Hermes' composed system prompt changed (memory/skills/model): start a
        # fresh opencode session instead of layering a stale identity.
        _close_client(agent)
        client = None
        agent._opencode_session_id = ""
        stored_sid = ""
    if client is None:
        if not stored_sid:
            # No resume: remove the prior run's pointer before starting fresh
            # (open logs/D bic stay for forensics; only the resume state is gone).
            _clear_state(agent, effective_task_id)
        client = _make_client(agent, effective_task_id, on_update)
        if stored_sid:
            with contextlib.suppress(Exception):
                client.resume_session(stored_sid)
        if not client.session_id:
            client.new_session()
        agent._opencode_client = client
        agent._opencode_session_id = client.session_id
        agent._opencode_system_prompt = prompt
        agent._opencode_card_fingerprint = _card_fingerprint(agent, effective_task_id)
        agent._opencode_state_resume_disabled = not resume_enabled
        _save_state(
            agent, effective_task_id, session_id=client.session_id, prompt=prompt,
            card_fingerprint=agent._opencode_card_fingerprint,
            resume_disabled=agent._opencode_state_resume_disabled,
        )
        model = str(_model_cfg().get("opencode_model") or "").strip()
        if model:
            with contextlib.suppress(Exception):
                client.set_model(model)
    return client


def _record_usage(agent, usage: dict, messages: List[Dict[str, Any]]) -> dict:
    """Best-effort Hermes token accounting from the ACP usage series."""
    try:
        agent.session_api_calls += 1
    except Exception:
        pass
    if not usage:
        return {}
    turn_usage = {
        "inputTokens": int(usage.get("input") or 0),
        "outputTokens": int(usage.get("output") or 0),
        "totalTokens": int(usage.get("total") or 0),
    }
    try:
        from agent.codex_runtime import _record_codex_app_server_usage
        return _record_codex_app_server_usage(
            agent, SimpleNamespace(token_usage_last=turn_usage, model_context_window=None),
            messages=messages)
    except Exception:
        logger.debug("opencode usage recording skipped", exc_info=True)
        return {}


def _turn_result(
    agent, turn: OpencodeTurnResult, messages: List[Dict[str, Any]],
    *, interrupted: bool, error: Optional[str], usage_result: dict,
) -> Dict[str, Any]:
    completed = not interrupted and error is None and turn.stop_reason in ("", "end_turn")
    if not interrupted and error is None and turn.stop_reason not in ("", "end_turn"):
        error = f"opencode stopReason={turn.stop_reason!r}"
        completed = False
    return {
        "final_response": turn.final_text,
        "messages": messages,
        "api_calls": 1,
        "completed": completed,
        "partial": not completed,
        "interrupted": interrupted,
        "error": error,
        "opencode_session_id": turn.session_id,
        **usage_result,
    }


_OPENCODE_TERMINAL_KANBAN_TOOLS = frozenset({
    "kanban_complete",
    "kanban_block",
    "kanban_schedule",
    "kanban_request_review",
    "kanban_request_changes",
})


def _opencode_terminal_called(client) -> bool:
    """True when this ACP session already invoked a terminal kanban tool."""
    for item in getattr(client, "updates", []) or []:
        update = item.get("update") if isinstance(item, dict) else None
        if not isinstance(update, dict):
            continue
        for key in ("name", "title"):
            name = str(update.get(key) or "").strip()
            if not name:
                continue
            if any(name == tool or name.endswith("_" + tool)
                   for tool in _OPENCODE_TERMINAL_KANBAN_TOOLS):
                return True
    return False


def _relay_pending_steers(agent, client, stop_event: threading.Event) -> None:
    """Forward queued operator steers to the live ACP session.

    OpenCode serializes ``session/prompt`` requests, so a comment sent while the
    main turn is running is admitted immediately and runs as a continuation
    turn before the client returns.  Without this relay ``agent.steer()`` only
    fills ``_pending_steer``, which the opencode loop never drains.
    """
    drain = getattr(agent, "_drain_pending_steer", None)
    if not callable(drain):
        return
    while not stop_event.is_set():
        if getattr(agent, "_interrupt_requested", False):
            return
        try:
            text = drain()
        except Exception:
            logger.debug("opencode steer drain failed", exc_info=True)
            return
        if not text:
            stop_event.wait(0.5)
            continue
        try:
            client.prompt(text)
        except Exception as exc:
            logger.warning("opencode steer prompt failed: %s", exc)
            return


def run_opencode_acp_turn(
    agent,
    *,
    user_message: str,
    original_user_message: Any,
    messages: List[Dict[str, Any]],
    effective_task_id: str,
    should_review_memory: bool = False,
) -> Dict[str, Any]:
    """Hand one turn to ``opencode acp`` and project its result into ``messages``.

    Returns the same result shape as the chat_completions loop.  The user
    message is already in ``messages``; never append it again.
    """
    on_update = _event_bridge(agent, effective_task_id)
    try:
        ensure_task_dir(agent, effective_task_id)
    except Exception as exc:
        logger.exception("opencode task dir setup failed")
        return _turn_result(
            agent, OpencodeTurnResult(error=str(exc)), messages,
            interrupted=False, error=str(exc), usage_result={})
    deferred_reason = _ensure_repo_locks(agent, effective_task_id)
    if deferred_reason:
        logger.warning("opencode turn deferred by repo lock: %s", deferred_reason)
        return _turn_result(
            agent,
            OpencodeTurnResult(final_text=deferred_reason, stop_reason="end_turn"),
            messages,
            interrupted=False,
            error=None,
            usage_result={},
        )
    try:
        client = _ensure_client(agent, effective_task_id, on_update)
    except Exception as exc:
        logger.exception("opencode acp session start failed")
        _close_client(agent)
        return _turn_result(
            agent, OpencodeTurnResult(error=str(exc)), messages,
            interrupted=False, error=str(exc), usage_result={})

    if getattr(agent, "_interrupt_requested", False):
        with contextlib.suppress(Exception):
            client.cancel()
        agent.clear_interrupt() if hasattr(agent, "clear_interrupt") else None
        return _turn_result(
            agent, OpencodeTurnResult(stop_reason="cancelled", session_id=client.session_id),
            messages, interrupted=True, error=None, usage_result={})

    stop_monitor = threading.Event()

    def _monitor() -> None:
        while not stop_monitor.wait(0.5):
            if getattr(agent, "_interrupt_requested", False):
                with contextlib.suppress(Exception):
                    client.cancel()
                return

    monitor = threading.Thread(target=_monitor, daemon=True, name="opencode-acp-interrupt")
    monitor.start()
    stop_steer = threading.Event()
    steer_relay = threading.Thread(
        target=_relay_pending_steers, args=(agent, client, stop_steer),
        daemon=True, name="opencode-acp-steer",
    )
    steer_relay.start()
    error: Optional[str] = None
    prefixes: list[str] = []
    notice = getattr(agent, "_opencode_task_dir_notice", None)
    if notice:
        agent._opencode_task_dir_notice = None
        prefixes.append(notice)
    preamble = getattr(agent, "_opencode_resume_preamble", None)
    if preamble:
        agent._opencode_resume_preamble = None
        prefixes.append(preamble)
    prompt_text = "\n\n".join([*prefixes, user_message or ""]) if prefixes else (user_message or "")
    try:
        client.prompt(prompt_text)
    except Exception as exc:
        error = str(exc)
        logger.warning("opencode acp turn failed: %s", exc)
    finally:
        stop_monitor.set()
        stop_steer.set()
        steer_relay.join()

    # OpenCode returns ``end_turn`` when the model pauses; a kanban worker that
    # never called a terminal board tool would then exit cleanly with the card
    # still running. Re-prompt the SAME ACP session with the standard stop
    # nudge before projecting/returning. Two nudges are allowed; only after the
    # second silent pause is the turn booked as unfinished for the dispatcher.
    terminal_before = _opencode_terminal_called(client)
    logger.info(
        "opencode terminal gate task=%s stop=%r terminal=%s interrupted=%s error=%r nudges=%s",
        os.environ.get("HERMES_KANBAN_TASK") or "-",
        client.stop_reason,
        terminal_before,
        bool(getattr(agent, "_interrupt_requested", False)),
        error,
        getattr(agent, "_opencode_terminal_nudges", 0),
    )
    if (
        error is None
        and not getattr(agent, "_interrupt_requested", False)
        and client.stop_reason in ("", "end_turn")
        and not terminal_before
        and os.environ.get("HERMES_KANBAN_TASK")
    ):
        try:
            from agent.kanban_stop import build_kanban_stop_nudge, kanban_stop_nudge_enabled

            nudges = int(getattr(agent, "_opencode_terminal_nudges", 0) or 0)
            enabled = kanban_stop_nudge_enabled()
            logger.info("opencode terminal nudge gate enabled=%s attempts=%s", enabled, nudges)
            while (
                enabled
                and nudges < 2
                and not _opencode_terminal_called(client)
            ):
                nudge = build_kanban_stop_nudge(messages=[], attempts=nudges)
                if not nudge:
                    logger.info("opencode terminal nudge %s skipped: builder returned None", nudges + 1)
                    break
                nudges += 1
                agent._opencode_terminal_nudges = nudges
                logger.warning("opencode terminal nudge %s/%s task=%s fired", nudges, 2,
                               os.environ.get("HERMES_KANBAN_TASK") or "-")
                client.prompt(nudge)
                logger.info("opencode terminal nudge %s returned stop=%r terminal=%s", nudges,
                            client.stop_reason, _opencode_terminal_called(client))
            if (
                enabled
                and nudges >= 2
                and not _opencode_terminal_called(client)
            ):
                error = (
                    "opencode turn ended without a terminal kanban call after "
                    f"{nudges} continuation nudge(s)"
                )
                logger.warning("opencode terminal nudge exhausted task=%s", os.environ.get("HERMES_KANBAN_TASK") or "-")
        except Exception as exc:
            error = str(exc)
            logger.warning("opencode terminal continuation failed: %s", exc)

    turn = project_turn(client)
    if error and not turn.final_text:
        turn.error = error
    interrupted = bool(getattr(agent, "_interrupt_requested", False)) or turn.stop_reason == "cancelled"
    if interrupted and hasattr(agent, "clear_interrupt"):
        with contextlib.suppress(Exception):
            agent.clear_interrupt()

    projected = messages
    if turn.final_text or turn.updates:
        assistant: dict[str, Any] = {"role": "assistant", "content": turn.final_text or ""}
        projected.append(assistant)

    usage_result = _record_usage(agent, turn.usage, projected)
    _save_state(
        agent, effective_task_id,
        session_id=getattr(agent, "_opencode_session_id", "") or turn.session_id,
        prompt=_instructions_text(agent), stop_reason=turn.stop_reason, error=error,
        card_fingerprint=getattr(agent, "_opencode_card_fingerprint", ""),
        resume_disabled=getattr(agent, "_opencode_state_resume_disabled", None),
    )
    if error:
        _close_client(agent)
    return _turn_result(
        agent, turn, projected, interrupted=interrupted, error=error,
        usage_result=usage_result)
