"""ACP (Agent Client Protocol) v1 stdio client for ``opencode acp``.

This is the in-process runtime transport used by the Hermes
``opencode_acp`` api_mode (Path A).  It is deliberately small: spawn the
opencode CLI over stdio, initialize, open/resume one session, send a prompt,
collect ``session/update`` notifications, and return when the turn ends.

The legacy lane-era client was retired with the self-pull lane (cards now run
as dispatcher-spawned workers); this module is the runtime transport and keeps
the same JSON-RPC framing without the lane-only elicitation/transcript
machinery.  Elicitation
requests are declined (a headless kanban worker has no human to ask) and
permission requests auto-select an allow-style option, matching the lane's
default policy.
"""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import signal
import subprocess
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

from tools.environments.local import hermes_subprocess_env


class OpencodeACPError(RuntimeError):
    """Protocol-level failure (JSON-RPC error, bad frame, dead transport)."""


@dataclass
class OpencodeTurnResult:
    """One turn's outcome, projected into the shapes Hermes' loop expects."""

    final_text: str = ""
    stop_reason: str = ""
    updates: list[dict] = field(default_factory=list)
    usage: dict[str, Any] = field(default_factory=dict)
    cost: float = 0.0
    interrupted: bool = False
    error: Optional[str] = None
    session_id: str = ""
    tool_iterations: int = 0


def build_opencode_env(
    *, config_home: str | None = None, data_home: str | None = None,
    config_content: str | None = None, base_env: dict[str, str] | None = None,
) -> dict[str, str]:
    """Environment for the ``opencode acp`` child.

    ``base_env`` should already be the Hermes worker environment; credentials
    are inherited because opencode runs its own model/tool calls.
    """
    env = dict(base_env) if base_env is not None else hermes_subprocess_env(inherit_credentials=True)
    env.pop("TERMINAL_CWD", None)
    if config_home:
        env["XDG_CONFIG_HOME"] = os.path.abspath(os.path.expanduser(config_home))
    if data_home:
        os.makedirs(data_home, exist_ok=True)
        env["XDG_DATA_HOME"] = data_home
        env["OPENCODE_DB"] = os.path.join(data_home, "opencode.db")
    if config_content:
        env["OPENCODE_CONFIG_CONTENT"] = config_content
    env.setdefault("OPENCODE_DISABLE_EMBEDDED_WEB_UI", "1")
    env.setdefault("OPENCODE_DISABLE_SHARE", "1")
    env.setdefault("OPENCODE_DISABLE_AUTOUPDATE", "1")
    env.setdefault("CCACHE_DIR", os.path.expanduser("~/.cache/ccache-dr360"))
    return env


def _default_permission_choice(options: list[dict]) -> Optional[str]:
    def opt_id(o: dict) -> str:
        return str(o.get("optionId") or o.get("id") or "")

    for want in ("allow_once", "allow_once_and", "accept_once", "allow_always",
                 "accept_always", "allow"):
        for o in options:
            if opt_id(o) == want:
                return want
    for o in options:
        oid = opt_id(o).lower()
        if oid.startswith(("allow", "accept", "proceed", "yes")):
            return opt_id(o)
    for o in options:
        oid = opt_id(o).lower()
        if not oid.startswith(("reject", "decline", "cancel", "deny", "no")):
            return opt_id(o)
    return None


class OpencodeACPClient:
    """One ``opencode acp`` child + one session."""

    def __init__(
        self,
        *,
        cwd: str,
        env: dict[str, str],
        opencode_bin: str | None = None,
        opencode_args: list[str] | None = None,
        on_update: Callable[[str, dict], None] | None = None,
        rpc_timeout_secs: float = 0.0,
    ) -> None:
        self.cwd = os.path.abspath(cwd or os.getcwd())
        self.env = env
        self.opencode_bin = opencode_bin
        self.opencode_args = list(opencode_args or [])
        self.on_update = on_update
        self.rpc_timeout_secs = float(rpc_timeout_secs)

        self.updates: list[dict] = []
        self.session_id = ""
        self.stop_reason = ""
        self.last_usage: dict[str, Any] | None = None
        self.agent_capabilities: dict[str, Any] = {}
        self.stderr_text = ""
        self.protocol_error = ""

        self._proc: subprocess.Popen[str] | None = None
        self._write_lock = threading.Lock()
        self._updates_lock = threading.Lock()
        self._pending: dict[int, dict[str, Any]] = {}
        self._pending_lock = threading.Lock()
        self._next_id = 1
        self._stop = threading.Event()
        self._reader: threading.Thread | None = None
        # Process-group id captured at spawn (POSIX), so shutdown can signal the
        # group even after the group LEADER has already exited.
        self._pgid: int | None = None

    # -- lifecycle -----------------------------------------------------
    def start(self) -> dict[str, Any]:
        binpath = self.opencode_bin or shutil.which("opencode") or os.environ.get("OPENCODE_BIN")
        if not binpath:
            raise OpencodeACPError("opencode binary not found on PATH")
        # Own session/process group: on shutdown we signal the GROUP, so the
        # bash/tool children opencode spawns (builds, tests) die with it instead
        # of outliving a SIGTERM'd kanban worker (#76196 class).
        self._proc = subprocess.Popen(
            [binpath, *(self.opencode_args or ["acp"])],
            cwd=self.cwd,
            env=self.env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
        if os.name != "nt" and hasattr(os, "getpgid"):
            with contextlib.suppress(OSError):
                self._pgid = os.getpgid(self._proc.pid)
        threading.Thread(target=self._drain_stderr, daemon=True, name="opencode-acp-stderr").start()
        self._reader = threading.Thread(target=self._read_loop, daemon=True, name="opencode-acp-reader")
        self._reader.start()
        threading.Thread(target=self._death_probe, daemon=True, name="opencode-acp-death").start()

        result = self._rpc("initialize", {
            "protocolVersion": 1,
            "clientCapabilities": {
                "fs": {"readTextFile": False, "writeTextFile": False},
                "terminal": False,
                "elicitation": {"form": {}, "url": {}},
            },
            "clientInfo": {"name": "hermes-opencode-runtime", "version": "1.0"},
        })
        if int(result.get("protocolVersion", 0)) != 1:
            raise OpencodeACPError(f"unsupported protocolVersion {result.get('protocolVersion')!r}")
        self.agent_capabilities = result.get("agentCapabilities") or {}
        return result

    def new_session(self, mcp_servers: list | None = None) -> str:
        result = self._rpc("session/new", {
            "cwd": self.cwd,
            "mcpServers": mcp_servers or [],
        })
        sid = str(result.get("sessionId") or "")
        if not sid:
            raise OpencodeACPError("session/new returned no sessionId")
        self.session_id = sid
        return sid

    def resume_session(self, session_id: str, mcp_servers: list | None = None) -> str:
        caps = self.agent_capabilities.get("sessionCapabilities") or {}
        method = "session/resume" if caps.get("resume") else (
            "session/load" if self.agent_capabilities.get("loadSession") else "")
        if not method:
            return self.new_session(mcp_servers=mcp_servers)
        result = self._rpc(method, {
            "sessionId": session_id,
            "cwd": self.cwd,
            "mcpServers": mcp_servers or [],
        })
        self.session_id = str(result.get("sessionId") or session_id)
        return self.session_id

    def set_model(self, model: str) -> None:
        if not self.session_id:
            raise OpencodeACPError("set_model called before a session exists")
        self._rpc("session/set_model", {"sessionId": self.session_id, "modelId": model})

    def cancel(self) -> None:
        if self.session_id:
            with contextlib.suppress(Exception):
                self.notify("session/cancel", {"sessionId": self.session_id})

    def _signal_group(self, proc: subprocess.Popen, sig: int) -> None:
        """Signal the child's whole process group when it leads one (POSIX).

        The child is started with ``start_new_session=True``, so the tool
        subprocesses opencode spawns share its group; a bare ``proc.kill()``
        would orphan them. The pgid captured at spawn survives the leader's
        exit, so a group SIGKILL still reaches grandchildren. On Windows there
        is no process group: fall back to a single-process signal.
        """
        pgid = self._pgid
        if pgid is None and os.name != "nt" and hasattr(os, "getpgid"):
            with contextlib.suppress(OSError):
                pgid = os.getpgid(proc.pid)
        if pgid is not None and hasattr(os, "killpg"):
            try:
                os.killpg(pgid, sig)
                return
            except (ProcessLookupError, PermissionError, OSError):
                pass
        with contextlib.suppress(Exception):
            proc.send_signal(sig)

    def close(self, graceful_secs: float = 3.0) -> None:
        self._stop.set()
        sid = self.session_id
        if sid:
            with contextlib.suppress(Exception):
                self.notify("session/cancel", {"sessionId": sid})
            with contextlib.suppress(Exception):
                self._rpc("session/close", {"sessionId": sid}, timeout_secs=graceful_secs)
        proc = self._proc
        if proc is None:
            return
        with contextlib.suppress(Exception):
            if proc.poll() is None:
                self._signal_group(proc, signal.SIGTERM)
                proc.wait(timeout=graceful_secs)
        # Group SIGKILL unconditionally: the leader may be gone while a tool
        # child it spawned still lives in the same (captured) group.
        with contextlib.suppress(Exception):
            self._signal_group(proc, signal.SIGKILL)
        self._fail_all_pending("transport closed")

    def kill(self, grace_secs: float = 1.0) -> None:
        """Immediate group SIGTERM->SIGKILL for a hard-exit path.

        No session RPCs: the caller is inside a signal handler about to
        ``os._exit`` and cannot wait on the stdio channel. Killing the group
        takes ``opencode acp`` and the tools it spawned down together.
        """
        self._stop.set()
        proc = self._proc
        if proc is None:
            return
        with contextlib.suppress(Exception):
            if proc.poll() is None:
                self._signal_group(proc, signal.SIGTERM)
                proc.wait(timeout=grace_secs)
        # Group SIGKILL unconditionally: the leader may be gone while a tool
        # child it spawned still lives in the same (captured) group.
        with contextlib.suppress(Exception):
            self._signal_group(proc, signal.SIGKILL)
        self._fail_all_pending("transport killed")

    # -- turn ----------------------------------------------------------
    def prompt(self, text: str, *, timeout_secs: float | None = None) -> str:
        if not self.session_id:
            raise OpencodeACPError("prompt before session/new: no session id")
        timeout = timeout_secs if timeout_secs is not None else self.rpc_timeout_secs
        result = self._rpc(
            "session/prompt",
            {"sessionId": self.session_id, "prompt": [{"type": "text", "text": text}]},
            timeout_secs=timeout,
        )
        self.stop_reason = str(result.get("stopReason") or "")
        usage = result.get("usage")
        self.last_usage = usage if isinstance(usage, dict) else None
        return self.stop_reason

    # -- JSON-RPC ------------------------------------------------------
    def notify(self, method: str, params: dict) -> None:
        self._send({"jsonrpc": "2.0", "method": method, "params": params})

    def _send(self, payload: dict) -> None:
        proc = self._proc
        if proc is None or proc.poll() is not None:
            raise OpencodeACPError(self.protocol_error or "transport is not running")
        data = json.dumps(payload, separators=(",", ":")) + "\n"
        with self._write_lock:
            assert proc.stdin is not None
            proc.stdin.write(data)
            proc.stdin.flush()

    def _rpc(self, method: str, params: dict, timeout_secs: float | None = None) -> dict:
        if self._stop.is_set():
            raise OpencodeACPError(self.protocol_error or "client is stopped")
        with self._pending_lock:
            rid = self._next_id
            self._next_id += 1
            slot: dict[str, Any] = {"event": threading.Event(), "payload": None}
            self._pending[rid] = slot
        try:
            self._send({"jsonrpc": "2.0", "id": rid, "method": method, "params": params})
        except OpencodeACPError:
            self._pending.pop(rid, None)
            raise
        timeout = self.rpc_timeout_secs if timeout_secs is None else timeout_secs
        unbounded = timeout is None or timeout <= 0
        if not slot["event"].wait(None if unbounded else timeout):
            self._pending.pop(rid, None)
            raise OpencodeACPError(f"timeout waiting for {method} (id={rid})")
        payload = slot["payload"]
        if payload is None:
            self._pending.pop(rid, None)
            raise OpencodeACPError(f"{method} (id={rid}) aborted: {self.protocol_error}")
        if "error" in payload:
            err = payload.get("error") or {}
            raise OpencodeACPError(f"{method} failed: [{err.get('code')}] {err.get('message')}")
        return payload.get("result") or {}

    def _fail_all_pending(self, why: str) -> None:
        self.protocol_error = self.protocol_error or why
        with self._pending_lock:
            for slot in self._pending.values():
                slot["payload"] = None
                slot["event"].set()

    def _drain_stderr(self) -> None:
        proc = self._proc
        try:
            assert proc is not None and proc.stderr is not None
            for line in proc.stderr:
                with self._updates_lock:
                    self.stderr_text = (self.stderr_text + line)[-20000:]
        except Exception:
            pass

    def _read_loop(self) -> None:
        err = "stream ended"
        try:
            proc = self._proc
            assert proc is not None and proc.stdout is not None
            for line in proc.stdout:
                line = line.strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except json.JSONDecodeError:
                    continue
                self._dispatch(msg)
            if proc.poll() is not None:
                err = f"process exited rc={proc.returncode}"
        except Exception as exc:
            err = f"reader stopped: {exc}"
        self.protocol_error = err
        self._stop.set()
        self._fail_all_pending(err)

    def _dispatch(self, msg: dict) -> None:
        method = msg.get("method")
        rid = msg.get("id")
        if method == "session/update":
            self._record_update(msg.get("params") or {})
            return
        if method is not None and rid is None:
            return
        if rid is not None and "method" not in msg:
            with self._pending_lock:
                slot = self._pending.pop(int(rid), None)
            if slot is not None:
                slot["payload"] = msg
                slot["event"].set()
            return
        if rid is not None and method is not None:
            self._handle_server_request(msg)

    def _record_update(self, params: dict) -> None:
        update = params.get("update") or {}
        kind = str(update.get("sessionUpdate") or "")
        if not kind:
            return
        with self._updates_lock:
            self.updates.append({"sessionUpdate": kind, "update": update, "sessionId": params.get("sessionId")})
        if self.on_update is not None:
            with contextlib.suppress(Exception):
                self.on_update(kind, update)

    def _handle_server_request(self, msg: dict) -> None:
        rid = msg.get("id")
        method = str(msg.get("method") or "")
        params = msg.get("params") or {}
        try:
            if method == "session/request_permission":
                result: dict[str, Any] = {"outcome": "cancelled"}
                options = params.get("options") or []
                chosen = _default_permission_choice(options)
                if chosen is not None:
                    result = {"outcome": "selected", "optionId": str(chosen)}
            elif method == "elicitation/create":
                # Headless kanban worker: no human is available. Decline rather
                # than block the turn; the model receives the decline and should
                # use kanban_block for genuine human input.
                result = {"action": "decline"}
            else:
                self._send({"jsonrpc": "2.0", "id": rid, "error": {
                    "code": -32601, "message": f"method not found: {method}"}})
                return
        except Exception as exc:
            self._send({"jsonrpc": "2.0", "id": rid, "error": {"code": -32603, "message": str(exc)}})
            return
        self._send({"jsonrpc": "2.0", "id": rid, "result": result})

    def _death_probe(self, poll_secs: float = 10.0) -> None:
        """Unblock pending RPCs when the child dies (grandchildren can hold the pipe open)."""
        while not self._stop.wait(poll_secs):
            proc = self._proc
            if proc is None:
                return
            rc = proc.poll()
            if rc is None:
                continue
            with self._pending_lock:
                if not self._pending:
                    continue
            with self._updates_lock:
                stderr_tail = self.stderr_text[-2000:]
            self.protocol_error = (
                f"opencode acp child died mid-turn: exit_code={rc} "
                f"updates_seen={len(self.updates)} stderr_tail={stderr_tail[-500:]!r}"
            )
            self._fail_all_pending(self.protocol_error)
            return


def project_turn(client: OpencodeACPClient) -> OpencodeTurnResult:
    """Shape a finished ACP turn into text/usage without importing lane_facts."""
    with client._updates_lock:  # same module-private lock is the collection boundary
        updates = list(client.updates)
    text_parts: list[str] = []
    thought_parts: list[str] = []
    tool_calls: set[str] = set()
    peak_used = 0
    min_used: int | None = None
    cost_total = 0.0
    for item in updates:
        kind = item.get("sessionUpdate")
        u = item.get("update") or {}
        if kind == "agent_message_chunk":
            content = u.get("content") or {}
            if isinstance(content, dict) and content.get("type") == "text":
                text_parts.append(str(content.get("text") or ""))
        elif kind == "agent_thought_chunk":
            content = u.get("content") or {}
            if isinstance(content, dict) and content.get("type") == "text":
                thought_parts.append(str(content.get("text") or ""))
        elif kind in ("tool_call", "tool_call_update"):
            tcid = str(u.get("toolCallId") or "")
            if tcid:
                tool_calls.add(tcid)
        elif kind == "usage_update":
            try:
                used = int(u.get("used") or 0)
            except (TypeError, ValueError):
                used = 0
            if used:
                peak_used = max(peak_used, used)
                min_used = used if min_used is None else min(min_used, used)
            c = u.get("cost")
            if isinstance(c, (int, float)):
                cost_total += float(c)
            elif isinstance(c, dict):
                with contextlib.suppress(Exception):
                    cost_total += float(c.get("total") or c.get("amount") or 0.0)
    turn_growth = max(0, peak_used - (min_used or 0))
    usage: dict[str, Any] = {
        "input": max(0, peak_used - turn_growth),
        "output": turn_growth,
        "total": max(peak_used, turn_growth),
        "usage_updates": len(updates),
    }
    if client.last_usage:
        usage["input"] = max(int(client.last_usage.get("inputTokens") or 0), usage["input"])
        usage["output"] = max(int(client.last_usage.get("outputTokens") or 0), usage["output"])
        usage["total"] = max(int(client.last_usage.get("totalTokens") or 0), usage["total"])
    return OpencodeTurnResult(
        final_text="".join(text_parts),
        stop_reason=client.stop_reason,
        updates=updates,
        usage=usage,
        cost=cost_total,
        session_id=client.session_id,
        tool_iterations=len(tool_calls),
    )
