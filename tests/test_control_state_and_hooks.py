"""Unit tests for control_state, handover lifecycle, and Private Mode pre_tool_call enforcement."""

from __future__ import annotations

import importlib.util
import json
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "dashboard"))

import control_state  # noqa: E402


def _load_plugin_init():
    spec = importlib.util.spec_from_file_location("hermes_mobile_panel_init_test", ROOT / "__init__.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_handover_lifecycle_and_fail_closed_cancel():
    with tempfile.TemporaryDirectory() as td:
        store = control_state.ControlStateStore(Path(td) / "state.json")

        # Initial mode is agent
        st = store.get_device_state("DEV1")
        assert st["device"]["mode"] == "agent"

        # Agent requests private handover
        ho = store.request_handover(
            serial="DEV1",
            session_id="sess_123",
            reason="Sign in to app",
            instructions="Enter email and password",
            mode="private",
            timeout_seconds=120,
        )
        assert ho["status"] == "pending"
        assert ho["mode"] == "private"
        assert store.get_device_state("DEV1")["device"]["mode"] == "private"

        # Security invariant: agent CANNOT unlock private mode
        try:
            store.set_mode("DEV1", "agent", updated_by="agent")
            assert False, "Agent must not be allowed to exit private mode"
        except PermissionError:
            pass

        # Cancelling handover keeps device safely paused (NOT agent!)
        cancelled = store.cancel_handover(ho["id"], cancelled_by="human")
        assert cancelled["status"] == "cancelled"
        assert store.get_device_state("DEV1")["device"]["mode"] == "takeover"

        # New handover completed by human returns control to agent
        ho2 = store.request_handover(serial="DEV1", reason="2FA check", mode="private")
        done = store.complete_handover(ho2["id"], return_to_agent=True)
        assert done["status"] == "completed"
        assert store.get_device_state("DEV1")["device"]["mode"] == "agent"


def test_handover_timeout_never_returns_control_to_agent():
    with tempfile.TemporaryDirectory() as td:
        store = control_state.ControlStateStore(Path(td) / "state.json")
        ho = store.request_handover(serial="DEV2", reason="Login", mode="private", timeout_seconds=30)

        # Manually backdate expires_at to simulate timeout
        raw = json.loads(store.path.read_text(encoding="utf-8"))
        raw["handovers"][ho["id"]]["expires_at"] = time.time() - 10
        store.path.write_text(json.dumps(raw), encoding="utf-8")

        fetched = store.get_handover(ho["id"])
        assert fetched["status"] == "timed_out"
        # Control MUST still be private (never unexpectedly returned to agent!)
        assert store.get_device_state("DEV2")["device"]["mode"] == "private"


def test_pre_tool_call_enforces_private_and_takeover_modes():
    with tempfile.TemporaryDirectory() as td:
        store = control_state.ControlStateStore(Path(td) / "state.json")
        plugin = _load_plugin_init()
        orig_store_fn = plugin._store
        plugin._store = lambda: store
        try:
            # Agent mode allows phone_exec & terminal
            assert plugin._on_pre_tool_call("phone_exec", {"code": "screen()"}) is None
            assert plugin._on_pre_tool_call("terminal", {"command": "adb devices"}) is None

            # Private mode hard-blocks phone_exec, terminal, execute_code, vision_analyze
            res_json = json.loads(plugin.phone_request_handover({"reason": "Login", "mode": "private", "serial": "DEV3"}))
            assert res_json["ok"] is True
            assert res_json["directive"].startswith("::hermes-mobile-panel-handover{id=")

            for blocked in ("phone_exec", "terminal", "execute_code", "vision_analyze", "computer_use"):
                verdict = plugin._on_pre_tool_call(blocked, {"command": "echo hi"})
                assert verdict is not None and verdict["action"] == "block", f"{blocked} should be blocked"

            # Agent cannot self-unlock via phone_resume
            resume_blocked = json.loads(plugin.phone_resume({"serial": "DEV3"}))
            assert resume_blocked["ok"] is False
            assert resume_blocked["mode"] == "private"

            # Takeover mode blocks phone_exec and adb shell commands, allows unrelated terminal
            store.set_mode("DEV3", "takeover", updated_by="human")
            assert plugin._on_pre_tool_call("phone_exec", {"code": "tap(1,2)"})["action"] == "block"
            assert plugin._on_pre_tool_call("terminal", {"command": "adb shell screencap"})["action"] == "block"
            assert plugin._on_pre_tool_call("terminal", {"command": "ls -la"}) is None

            # Human returns control to agent -> unblocked
            store.set_mode("DEV3", "agent", updated_by="human")
            assert plugin._on_pre_tool_call("phone_exec", {"code": "screen()"}) is None
            resume_ok = json.loads(plugin.phone_resume({"serial": "DEV3"}))
            assert resume_ok["ok"] is True
        finally:
            plugin._store = orig_store_fn
