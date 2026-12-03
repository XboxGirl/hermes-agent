"""opencode_acp runtime helpers: session state + MCP bridge config."""

from __future__ import annotations

import json
from types import SimpleNamespace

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
