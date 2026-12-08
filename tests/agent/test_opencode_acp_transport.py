"""OpencodeACPClient process lifecycle: own session + group kill.

Regression for the blocked-card orphan: the ACP child must lead its own
session/process group (so the build/test tools opencode spawns share it) and
shutdown must signal the GROUP, else a SIGTERM'd kanban worker leaves
``opencode acp`` running its in-flight turn (#76196 class).
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from agent.transports import opencode_acp as acp


def _client() -> acp.OpencodeACPClient:
    return acp.OpencodeACPClient(
        cwd=".", env={}, on_update=lambda *_args: None, rpc_timeout_secs=0.0)


def test_start_spawns_child_in_its_own_session(monkeypatch):
    captured: dict = {}

    class _FakePopen:
        def __init__(self, argv, **kwargs):
            captured["argv"] = argv
            captured["kwargs"] = kwargs
            self.pid = 1234
            self.stdin = SimpleNamespace(write=lambda _s: None, flush=lambda: None)
            self.stdout = []
            self.stderr = []

        def poll(self):
            return None

    monkeypatch.setattr(acp.subprocess, "Popen", _FakePopen)
    monkeypatch.setattr(
        acp.threading, "Thread",
        lambda *_a, **_k: SimpleNamespace(start=lambda: None, join=lambda timeout=None: None))

    client = _client()
    monkeypatch.setattr(
        client, "_rpc",
        lambda *_a, **_k: {"protocolVersion": 1, "agentCapabilities": {}})
    client.start()

    assert captured["kwargs"].get("start_new_session") is True


@pytest.mark.platforms("posix")
def test_kill_signals_the_whole_process_group(monkeypatch):
    """``kill()`` must group-address, so tool children die with the child."""
    client = _client()
    calls: list[tuple] = []
    monkeypatch.setattr(client, "_proc", SimpleNamespace(
        pid=4321,
        poll=lambda: None,
        wait=lambda timeout=None: None,
        send_signal=lambda sig: calls.append(("send", sig)),
    ))
    monkeypatch.setattr(acp.os, "getpgid", lambda pid: 999)
    monkeypatch.setattr(
        acp.os, "killpg", lambda pgid, sig: calls.append(("group", pgid, sig)))

    client.kill(grace_secs=0.1)

    assert ("group", 999, acp.signal.SIGTERM) in calls
    assert ("group", 999, acp.signal.SIGKILL) in calls


@pytest.mark.platforms("posix")
def test_close_signals_the_whole_process_group(monkeypatch):
    client = _client()
    calls: list[tuple] = []
    monkeypatch.setattr(client, "_proc", SimpleNamespace(
        pid=4321,
        poll=lambda: None,
        wait=lambda timeout=None: None,
        send_signal=lambda sig: calls.append(("send", sig)),
    ))
    monkeypatch.setattr(acp.os, "getpgid", lambda pid: 999)
    monkeypatch.setattr(
        acp.os, "killpg", lambda pgid, sig: calls.append(("group", pgid, sig)))

    client.close(graceful_secs=0.1)

    assert ("group", 999, acp.signal.SIGTERM) in calls
