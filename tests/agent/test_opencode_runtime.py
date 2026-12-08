"""opencode_acp runtime helpers: session state + MCP bridge config."""

from __future__ import annotations

import json
import os
import subprocess
import threading
import time
from types import SimpleNamespace

import pytest

from agent import opencode_runtime as rt


def test_runtime_state_roundtrip(tmp_path, monkeypatch):
    monkeypatch.setattr(rt, "_data_home", lambda agent, tid: str(tmp_path))
    agent = SimpleNamespace(provider="opencode-acp", model="opencode", session_id="s1")
    rt._save_state(agent, "t_x", session_id="ses_1", prompt="hello", stop_reason="end_turn")
    state = rt._load_state(agent, "t_x")
    assert state["session_id"] == "ses_1"
    assert state["system_prompt_sha256"] == rt._prompt_hash("hello")
    assert state["stop_reason"] == "end_turn"


def test_mcp_config_carries_worker_identity_and_instructions(monkeypatch):
    monkeypatch.setenv("HERMES_KANBAN_TASK", "t_abc")
    monkeypatch.setenv("HERMES_KANBAN_RUN_ID", "7")
    monkeypatch.setenv("HERMES_KANBAN_DB", "/tmp/kanban.db")
    cfg = json.loads(rt._mcp_config("/tmp/instructions.md"))
    server = cfg["mcp"]["hermes-tools"]
    assert server["command"][-2:] == ["-m", "agent.transports.hermes_tools_mcp_server"]
    env = server["environment"]
    assert env["HERMES_KANBAN_TASK"] == "t_abc"
    assert env["HERMES_KANBAN_RUN_ID"] == "7"
    assert env["HERMES_KANBAN_DB"] == "/tmp/kanban.db"
    assert env["HERMES_DELEGATED_CHILD_CONTEXT"] == ""
    assert cfg["instructions"] == ["/tmp/instructions.md"]


def test_task_id_prefers_kanban_env(monkeypatch):
    monkeypatch.setenv("HERMES_KANBAN_TASK", "t_env")
    agent = SimpleNamespace(session_id="s1")
    assert rt._task_id(agent, "turn-id") == "t_env"


class _FakeClient:
    def __init__(self):
        self.session_id = ""
        self.resumed = []
        self.new_calls = 0
        self._stop = type("Stop", (), {"is_set": staticmethod(lambda: False)})()

    def resume_session(self, sid):
        self.resumed.append(sid)
        self.session_id = sid
        return sid

    def new_session(self):
        self.new_calls += 1
        self.session_id = "ses_new"
        return self.session_id

    def set_model(self, model):
        pass


def _agent(prompt="system prompt"):
    return SimpleNamespace(
        _cached_system_prompt=prompt, ephemeral_system_prompt=None,
        session_id="s1", provider="opencode-acp", model="opencode",
    )


def _install_client(monkeypatch, client):
    monkeypatch.setattr(rt, "_make_client", lambda agent, tid, cb: client)
    monkeypatch.setattr(rt, "_save_state", lambda *a, **k: None)


def test_resume_unchanged_injects_resume_check(monkeypatch):
    monkeypatch.setenv("HERMES_KANBAN_TASK", "t_x")
    client = _FakeClient()
    _install_client(monkeypatch, client)
    agent = _agent()
    prompt = agent._cached_system_prompt
    monkeypatch.setattr(rt, "_resume_enabled", lambda: True)
    monkeypatch.setattr(rt, "_prompt_hash", lambda p: "prompt-hash")
    monkeypatch.setattr(rt, "_card_fingerprint", lambda a, tid: "card-hash")
    monkeypatch.setattr(rt, "_load_state", lambda a, tid: {
        "session_id": "ses_old", "system_prompt_sha256": "prompt-hash",
        "card_fingerprint": "card-hash", "resume_disabled": False,
    })
    monkeypatch.setattr(rt, "_resume_guard_prompt", lambda a, tid, changed: "RESUME CHECK")
    rt._ensure_client(agent, "t_x", lambda *_: None)
    assert client.resumed == ["ses_old"]
    assert client.new_calls == 0
    assert agent._opencode_resume_preamble == "RESUME CHECK"


def test_resume_changed_card_resumes_with_change_notice(monkeypatch):
    monkeypatch.setenv("HERMES_KANBAN_TASK", "t_x")
    client = _FakeClient()
    _install_client(monkeypatch, client)
    agent = _agent()
    monkeypatch.setattr(rt, "_resume_enabled", lambda: True)
    monkeypatch.setattr(rt, "_fresh_on_instruction_change", lambda: False)
    monkeypatch.setattr(rt, "_prompt_hash", lambda p: "prompt-hash")
    monkeypatch.setattr(rt, "_card_fingerprint", lambda a, tid: "card-new")
    monkeypatch.setattr(rt, "_load_state", lambda a, tid: {
        "session_id": "ses_old", "system_prompt_sha256": "prompt-hash",
        "card_fingerprint": "card-old", "resume_disabled": False,
    })
    monkeypatch.setattr(rt, "_resume_guard_prompt", lambda a, tid, changed: "CHANGED" if changed else "RESUME")
    rt._ensure_client(agent, "t_x", lambda *_: None)
    assert client.resumed == ["ses_old"]
    assert client.new_calls == 0
    assert agent._opencode_resume_preamble == "CHANGED"


def test_resume_changed_card_can_start_fresh(monkeypatch):
    monkeypatch.setenv("HERMES_KANBAN_TASK", "t_x")
    client = _FakeClient()
    _install_client(monkeypatch, client)
    agent = _agent()
    monkeypatch.setattr(rt, "_resume_enabled", lambda: True)
    monkeypatch.setattr(rt, "_fresh_on_instruction_change", lambda: True)
    monkeypatch.setattr(rt, "_prompt_hash", lambda p: "prompt-hash")
    monkeypatch.setattr(rt, "_card_fingerprint", lambda a, tid: "card-new")
    monkeypatch.setattr(rt, "_load_state", lambda a, tid: {
        "session_id": "ses_old", "system_prompt_sha256": "prompt-hash",
        "card_fingerprint": "card-old", "resume_disabled": False,
    })
    monkeypatch.setattr(rt, "_resume_guard_prompt", lambda a, tid, changed: "CHANGED" if changed else "RESUME")
    rt._ensure_client(agent, "t_x", lambda *_: None)
    assert client.resumed == []
    assert client.new_calls == 1
    assert agent._opencode_resume_preamble == "CHANGED"


def test_resume_disabled_bypasses_saved_session(monkeypatch):
    client = _FakeClient()
    _install_client(monkeypatch, client)
    agent = _agent()
    monkeypatch.setattr(rt, "_resume_enabled", lambda: False)
    monkeypatch.setattr(rt, "_prompt_hash", lambda p: "prompt-hash")
    monkeypatch.setattr(rt, "_card_fingerprint", lambda a, tid: "card-hash")
    monkeypatch.setattr(rt, "_load_state", lambda a, tid: {
        "session_id": "ses_old", "system_prompt_sha256": "prompt-hash",
        "card_fingerprint": "card-hash", "resume_disabled": False,
    })
    rt._ensure_client(agent, "t_x", lambda *_: None)
    assert client.resumed == []
    assert client.new_calls == 1


def test_resume_enabled_by_default(monkeypatch):
    monkeypatch.delenv("HERMES_OPENCODE_RESUME_SESSIONS", raising=False)
    monkeypatch.setattr(rt, "_model_cfg", lambda: {})
    assert rt._resume_enabled() is True


def test_non_kanban_resume_skips_card_guard(monkeypatch):
    client = _FakeClient()
    _install_client(monkeypatch, client)
    agent = _agent()
    monkeypatch.delenv("HERMES_KANBAN_TASK", raising=False)
    monkeypatch.setattr(rt, "_resume_enabled", lambda: True)
    monkeypatch.setattr(rt, "_prompt_hash", lambda p: "prompt-hash")
    monkeypatch.setattr(rt, "_load_state", lambda a, tid: {
        "session_id": "ses_old", "system_prompt_sha256": "prompt-hash",
        "card_fingerprint": "", "resume_disabled": False,
    })
    monkeypatch.setattr(rt, "_resume_guard_prompt", lambda *a, **k: (_ for _ in ()).throw(AssertionError("guard called")))
    rt._ensure_client(agent, "t_x", lambda *_: None)
    assert client.resumed == ["ses_old"]
    assert client.new_calls == 0
    assert getattr(agent, "_opencode_resume_preamble", None) is None


def test_opencode_tool_mapping_uses_name_kind_not_title():
    assert rt._opencode_tool_name({"name": "bash", "title": "git -C /h"}) == "terminal"
    assert rt._opencode_tool_name({"kind": "execute", "title": "git -C /h"}) == "terminal"
    assert rt._opencode_tool_name({"name": "read", "title": "/home/hermes/x"}) == "read_file"
    assert rt._opencode_tool_name({"name": "edit", "title": "file.c"}) == "patch"


def test_opencode_tool_preview_uses_full_command_and_path():
    args = rt._opencode_tool_args("terminal", {"command": "git -C /home/hermes/projects status"}, "git -C /h")
    assert rt._opencode_tool_preview("terminal", args, "git -C /h") == "git -C /home/hermes/projects status"
    args = rt._opencode_tool_args("read_file", {"filePath": "/home/hermes/x.c"}, "")
    assert rt._opencode_tool_preview("read_file", args, "") == "/home/hermes/x.c"
    args = rt._opencode_tool_args("search_files", {"pattern": "foo", "path": "/home/hermes"}, "")
    assert rt._opencode_tool_preview("search_files", args, "") == "foo"


def test_opencode_terminal_args_include_raw_display_command():
    args = rt._opencode_tool_args("terminal", {"command": "sleep 3 && git status"}, "")
    assert args["_display_command"] == "sleep 3 && git status"


def test_event_bridge_emits_full_command_as_terminal():
    calls = []

    class _FakeAgent:
        def _touch_activity(self, *a, **k):
            pass

        def tool_progress_callback(self, *a, **k):
            calls.append(("progress", a, k))

        def tool_start_callback(self, *a, **k):
            calls.append(("start", a, k))

        def tool_complete_callback(self, *a, **k):
            calls.append(("complete", a, k))

    bridge = rt._event_bridge(_FakeAgent())
    update = {
        "toolCallId": "c1", "name": "bash", "kind": "execute",
        "title": "git -C /h",
        "rawInput": {"command": "git -C /home/hermes/projects/darkreign/DRDecomp status --short"},
    }
    bridge("tool_call", {**update, "status": "pending"})
    bridge("tool_call_update", {**update, "status": "completed", "rawOutput": {"output": "ok"}})

    started = calls[0][1]
    assert started[:4] == (
        "tool.started", "terminal",
        "git -C /home/hermes/projects/darkreign/DRDecomp status --short",
        {
            "command": "git -C /home/hermes/projects/darkreign/DRDecomp status --short",
            "_display_command": "git -C /home/hermes/projects/darkreign/DRDecomp status --short",
        },
    )
    completed = calls[2]
    assert completed[0] == "progress"
    assert completed[1][:3] == ("tool.completed", "terminal", None)
    assert completed[2]["result"] == {"output": "ok"}


def test_event_bridge_merges_late_raw_input():
    calls = []

    class _FakeAgent:
        def _touch_activity(self, *a, **k):
            pass

        def tool_progress_callback(self, *a, **k):
            calls.append(("progress", a, k))

        def tool_start_callback(self, *a, **k):
            calls.append(("start", a, k))

        def tool_complete_callback(self, *a, **k):
            calls.append(("complete", a, k))

    bridge = rt._event_bridge(_FakeAgent())
    bridge("tool_call", {
        "toolCallId": "c2", "name": "bash", "kind": "execute",
        "title": "bash", "status": "pending",
    })
    bridge("tool_call_update", {
        "toolCallId": "c2", "name": "bash", "kind": "execute",
        "status": "completed",
        "rawInput": {"command": "git -C /home/hermes/projects status"},
        "rawOutput": {},
    })
    assert calls[2][1][:3] == ("tool.completed", "terminal", None)
    assert calls[3][1][2]["command"] == "git -C /home/hermes/projects status"


def _git(path, *args):
    return subprocess.run(
        ["git", "-C", str(path), *args], check=True, capture_output=True, text=True,
    )


def _repo_with_remote(base):
    remote = base / "remote.git"
    subprocess.run(["git", "init", "--bare", str(remote)], check=True, capture_output=True)
    repo = base / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", str(repo)], check=True, capture_output=True)
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "t")
    _git(repo, "commit", "--allow-empty", "-m", "init")
    _git(repo, "branch", "-M", "main")
    _git(repo, "remote", "add", "origin", str(remote))
    _git(repo, "push", "-u", "origin", "main")
    return repo


def test_apply_task_dir_env_sets_paths(tmp_path):
    env = {}
    rt._apply_task_dir_env(env, str(tmp_path / "task"))
    task_dir = str((tmp_path / "task").resolve())
    assert env["HERMES_TASK_DIR"] == task_dir
    assert env["WT"] == task_dir + "/wt"
    assert env["SCRATCH"] == task_dir + "/scratch"
    assert env["TMPDIR"] == env["TMP"] == env["TEMP"] == task_dir + "/tmp"
    assert env["BASH_ENV"] == task_dir + "/bash_env.sh"
    assert env["UV_CACHE_DIR"].endswith("/.cache/uv")
    assert env["PIP_CACHE_DIR"].endswith("/.cache/pip")
    assert env["npm_config_cache"].endswith("/.npm")
    assert env["NUGET_PACKAGES"].endswith("/.nuget/packages")
    assert env["NUGET_HTTP_CACHE_PATH"].endswith("/.local/share/NuGet/http-cache")
    assert env["DOTNET_CLI_HOME"].endswith("/.dotnet")


def test_mcp_config_scopes_edit_permissions(tmp_path):
    task_dir = str((tmp_path / "task").resolve())
    cfg = json.loads(rt._mcp_config("/tmp/i.md", task_dir))
    env = cfg["mcp"]["hermes-tools"]["environment"]
    assert env["HERMES_TASK_DIR"] == task_dir
    assert env["WT"] == task_dir + "/wt"
    assert env["TMPDIR"] == task_dir + "/tmp"
    assert env["BASH_ENV"] == task_dir + "/bash_env.sh"
    assert cfg["shell"] == "/bin/bash"
    assert cfg["agent"]["build"]["steps"] == rt._OPENCODE_AGENT_STEPS
    assert cfg["permission"]["edit"] == "allow"
    assert cfg["permission"]["read"]["*"] == "allow"
    assert cfg["permission"]["read"]["*.env"] == "allow"
    external = cfg["permission"]["external_directory"]
    assert external[task_dir + "/*"] == "allow"
    assert external[task_dir + "/**"] == "allow"
    assert external[task_dir.lstrip("/") + "/**"] == "allow"


def test_opencode_terminal_detection():
    class Client:
        updates = [
            {"update": {"name": "read"}},
            {"update": {"name": "hermes-tools_kanban_show"}},
            {"update": {"name": "hermes-tools_kanban_complete"}},
        ]

    assert rt._opencode_terminal_called(Client())


def test_relay_pending_steers_sends_to_client():
    queued = ["operator note"]

    class FakeAgent:
        def _drain_pending_steer(self):
            return queued.pop(0) if queued else None

    class FakeClient:
        def __init__(self):
            self.prompts = []

        def prompt(self, text):
            self.prompts.append(text)
            return "end_turn"

    agent = FakeAgent()
    client = FakeClient()
    stop = threading.Event()
    thread = threading.Thread(target=rt._relay_pending_steers, args=(agent, client, stop))
    thread.start()
    deadline = time.time() + 2
    while not client.prompts and time.time() < deadline:
        time.sleep(0.01)
    stop.set()
    thread.join(2)
    assert client.prompts == ["operator note"]


def test_make_client_starts_in_worktree(tmp_path, monkeypatch):
    task_dir = tmp_path / "opencode-data" / "t_x"
    monkeypatch.setattr(rt, "_data_home", lambda agent, tid: str(task_dir))
    monkeypatch.setattr(rt, "_model_cfg", lambda: {})
    monkeypatch.setattr(rt, "_instructions_path", lambda agent, tid: None)
    seen = {}

    class FakeClient:
        def __init__(self, **kwargs):
            seen.update(kwargs)

        def start(self):
            pass

    monkeypatch.setattr(rt, "OpencodeACPClient", FakeClient)
    rt._make_client(SimpleNamespace(session_id="s1"), "t_x", lambda *a: None)
    assert seen["cwd"] == str(task_dir / "wt")
    assert seen["env"]["BASH_ENV"] == str(task_dir / "bash_env.sh")


def test_ensure_task_dir_creates_layout_and_task_env(tmp_path, monkeypatch):
    task_dir = tmp_path / "opencode-data" / "t_x"
    monkeypatch.setattr(rt, "_data_home", lambda agent, tid: str(task_dir))
    monkeypatch.setattr(rt, "_resume_enabled", lambda: False)
    monkeypatch.delenv("HERMES_KANBAN_TASK", raising=False)
    agent = SimpleNamespace(session_id="s1")
    rt.ensure_task_dir(agent, "t_x")
    assert (task_dir / "wt").is_dir()
    assert (task_dir / "scratch").is_dir()
    assert (task_dir / "tmp").is_dir()
    task_env = (task_dir / "task.env").read_text()
    assert f"HERMES_TASK_DIR={task_dir}" in task_env
    assert f"WT={task_dir}/wt" in task_env
    assert f"SCRATCH={task_dir}/scratch" in task_env
    assert f"TMPDIR={task_dir}/tmp" in task_env
    assert '"$HERMES_TASK_DIR/card.env"' in task_env
    assert "cov.env" not in task_env
    bash_env = (task_dir / "bash_env.sh").read_text()
    assert 'cd "$WT"' in bash_env
    assert 'task.env' in bash_env


def test_repo_lock_timeout_returns_deferred(monkeypatch):
    monkeypatch.setenv("HERMES_KANBAN_TASK", "t_x")
    monkeypatch.setattr(rt, "_task_body", lambda *a, **k: "edit /tmp/repo/src")
    monkeypatch.setattr(rt.repo_locks, "mode", lambda: "auto")
    monkeypatch.setattr(rt.repo_locks, "repos_for_task", lambda *a, **k: ["/tmp/repo"])
    def _timeout(*a, **k):
        raise rt.repo_locks.RepoLockTimeout(["/tmp/repo"])
    monkeypatch.setattr(rt.repo_locks, "acquire_repo_locks", _timeout)
    blocked = []
    monkeypatch.setattr(rt, "_block_card", lambda tid, reason: blocked.append((tid, reason)))
    agent = SimpleNamespace(_opencode_repo_locks=None)
    reason = rt._ensure_repo_locks(agent, "t_x")
    assert "deferred:" in reason
    assert blocked and blocked[0][0] == "t_x"


def test_run_turn_repo_lock_defer_is_completed(monkeypatch):
    monkeypatch.setattr(rt, "ensure_task_dir", lambda *a, **k: None)
    monkeypatch.setattr(rt, "_ensure_repo_locks", lambda *a, **k: "deferred: repo lock busy")
    result = rt.run_opencode_acp_turn(
        SimpleNamespace(),
        user_message="work",
        original_user_message="work",
        messages=[],
        effective_task_id="t_x",
    )
    assert result["completed"] is True
    assert result["error"] is None
    assert "deferred" in result["final_response"]


def test_bash_env_enters_current_worktree(tmp_path, monkeypatch):
    task_dir = tmp_path / "opencode-data" / "t_x"
    monkeypatch.setattr(rt, "_data_home", lambda agent, tid: str(task_dir))
    monkeypatch.setattr(rt, "_resume_enabled", lambda: False)
    agent = SimpleNamespace(session_id="s1")
    rt.ensure_task_dir(agent, "t_x")
    env = dict(os.environ)
    env["BASH_ENV"] = str(task_dir / "bash_env.sh")
    result = subprocess.run(
        ["bash", "-c", "pwd"], cwd="/tmp", env=env,
        capture_output=True, text=True, check=True,
    )
    assert result.stdout.strip() == str(task_dir / "wt")


def test_ensure_task_dir_preserves_dirty_worktree(tmp_path, monkeypatch):
    task_dir = tmp_path / "opencode-data" / "t_x"
    wt = task_dir / "wt"
    wt.mkdir(parents=True)
    subprocess.run(["git", "init", str(wt)], check=True, capture_output=True)
    _git(wt, "config", "user.email", "t@example.com")
    _git(wt, "config", "user.name", "t")
    _git(wt, "commit", "--allow-empty", "-m", "init")
    (wt / "dirty.txt").write_text("x", encoding="utf-8")
    monkeypatch.setattr(rt, "_data_home", lambda agent, tid: str(task_dir))
    monkeypatch.setattr(rt, "_resume_enabled", lambda: False)
    agent = SimpleNamespace(session_id="s1")
    rt.ensure_task_dir(agent, "t_x")
    assert (wt / "dirty.txt").exists()
    assert "PRESERVED" in agent._opencode_task_dir_notice


@pytest.mark.live_system_guard_bypass
def test_ensure_task_dir_wipes_clean_pushed_worktree(tmp_path, monkeypatch):
    repo = _repo_with_remote(tmp_path)
    task_dir = tmp_path / "opencode-data" / "t_x"
    wt = task_dir / "wt"
    wt.parent.mkdir(parents=True)
    _git(repo, "worktree", "add", str(wt), "-b", "card", "origin/main")
    _git(wt, "branch", "--set-upstream-to=origin/main", "card")
    monkeypatch.setattr(rt, "_data_home", lambda agent, tid: str(task_dir))
    monkeypatch.setattr(rt, "_resume_enabled", lambda: False)
    agent = SimpleNamespace(session_id="s1")
    rt.ensure_task_dir(agent, "t_x")
    assert wt.is_dir()
    assert not (wt / ".git").exists()
    assert list(wt.iterdir()) == []


def test_close_opencode_runtime_graceful_closes_client():
    calls = []

    class _Client:
        def close(self):
            calls.append("close")

        def kill(self):
            calls.append("kill")

    agent = SimpleNamespace(_opencode_client=_Client())
    rt.close_opencode_runtime(agent)
    assert calls == ["close"]
    assert agent._opencode_client is None


def test_close_opencode_runtime_hard_kill_for_signal_path():
    """The kanban hard-exit handler passes graceful=False: group-kill, no RPCs."""
    calls = []

    class _Client:
        def close(self):
            calls.append("close")

        def kill(self):
            calls.append("kill")

    agent = SimpleNamespace(_opencode_client=_Client())
    rt.close_opencode_runtime(agent, graceful=False)
    assert calls == ["kill"]
    assert agent._opencode_client is None


def test_close_opencode_runtime_is_noop_without_client():
    rt.close_opencode_runtime(SimpleNamespace(_opencode_client=None))
    rt.close_opencode_runtime(None)
