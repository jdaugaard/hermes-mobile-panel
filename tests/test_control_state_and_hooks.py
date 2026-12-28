"""Unit tests for control_state, handover lifecycle, Private Mode enforcement, locking, and profile isolation."""

from __future__ import annotations

import importlib.util
import json
import os
import stat
import subprocess
import sys
import tempfile
import threading
import time
import types
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "dashboard"))

import control_state  # noqa: E402


def _load_plugin_init(mod_name: str = "hermes_mobile_panel_init_test"):
    spec = importlib.util.spec_from_file_location(mod_name, ROOT / "__init__.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _load_separate_control_state(mod_name: str):
    spec = importlib.util.spec_from_file_location(mod_name, ROOT / "dashboard" / "control_state.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    spec.loader.exec_module(mod)
    return mod


def test_handover_lifecycle_and_fail_closed_cancel():
    with tempfile.TemporaryDirectory() as td:
        store = control_state.ControlStateStore(Path(td) / "lock.json")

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

        # Security invariant: agent CANNOT unlock or weaken private mode
        for target_mode in ("agent", "takeover"):
            try:
                store.set_mode("DEV1", target_mode, updated_by="agent")
                assert False, f"Agent must not be allowed to transition private -> {target_mode}"
            except PermissionError:
                pass

        # Cancelling handover by human drops private -> takeover (NOT agent!)
        cancelled = store.cancel_handover(ho["id"], cancelled_by="human")
        assert cancelled["status"] == "cancelled"
        assert store.get_device_state("DEV1")["device"]["mode"] == "takeover"

        # Agent still cannot unlock takeover mode
        try:
            store.set_mode("DEV1", "agent", updated_by="agent")
            assert False, "Agent must not be allowed to exit takeover mode"
        except PermissionError:
            pass

        # New handover completed by human returns control to agent
        ho2 = store.request_handover(serial="DEV1", reason="2FA check", mode="private")
        done = store.complete_handover(ho2["id"], return_to_agent=True)
        assert done["status"] == "completed"
        assert store.get_device_state("DEV1")["device"]["mode"] == "agent"


def test_handover_timeout_releases_general_tools_but_keeps_phone_paused():
    with tempfile.TemporaryDirectory() as td:
        store = control_state.ControlStateStore(Path(td) / "lock.json")
        plugin = _load_plugin_init()
        orig_store = plugin._store
        plugin._store = lambda: store
        try:
            ho = store.request_handover(serial="DEV2", reason="Login", mode="private", timeout_seconds=30)

            # While active, general tools AND phone_exec are blocked
            assert plugin._on_pre_tool_call("terminal", {"command": "ls -la"})["action"] == "block"
            assert plugin._on_pre_tool_call("process_manage", {"action": "list"})["action"] == "block"
            assert plugin._on_pre_tool_call("phone_exec", {"code": "screen()"})["action"] == "block"

            # Simulate expiration in both lock and handover files
            lock_raw = json.loads(store.lock_path.read_text(encoding="utf-8"))
            lock_raw["devices"]["DEV2"]["private_expires_at"] = time.time() - 10
            store.lock_path.write_text(json.dumps(lock_raw), encoding="utf-8")

            ho_raw = json.loads(store.handovers_path.read_text(encoding="utf-8"))
            ho_raw["handovers"][ho["id"]]["expires_at"] = time.time() - 10
            store.handovers_path.write_text(json.dumps(ho_raw), encoding="utf-8")

            # Timeout downgrades private -> takeover (never agent!)
            fetched = store.get_handover(ho["id"])
            assert fetched["status"] == "timed_out"
            assert store.get_device_state("DEV2")["device"]["mode"] == "takeover"

            # General tools are released after timeout
            assert plugin._on_pre_tool_call("terminal", {"command": "ls -la"}) is None
            assert plugin._on_pre_tool_call("execute_code", {"code": "print(1)"}) is None
            assert plugin._on_pre_tool_call("process_manage", {"action": "list"}) is None
            assert plugin._on_pre_tool_call("browser_exec", {"code": "goto_url('https://example.com')"}) is None
            assert plugin._on_pre_tool_call("vision_analyze", {"image_url": "a.png"}) is None
            assert plugin._on_pre_tool_call("computer_use", {"action": "screenshot"}) is None

            # Phone control remains paused!
            assert plugin._on_pre_tool_call("phone_exec", {"code": "screen()"})["action"] == "block"
            assert plugin._on_pre_tool_call("terminal", {"command": "adb devices"})["action"] == "block"
            assert plugin._on_pre_tool_call("process_manage", {"action": "write", "data": "adb shell tap 1 2"})["action"] == "block"
            assert plugin._on_pre_tool_call("browser_exec", {"code": "import subprocess; subprocess.run(['adb', 'devices'])"})["action"] == "block"

            # phone_resume still refuses until human explicitly returns control
            resume = json.loads(plugin.phone_resume({"serial": "DEV2"}))
            assert resume["ok"] is False
            assert resume["mode"] == "takeover"
        finally:
            plugin._store = orig_store


def test_pre_tool_call_enforces_private_takeover_process_manage_and_state_file_protection():
    with tempfile.TemporaryDirectory() as td:
        store = control_state.ControlStateStore(Path(td) / "lock.json")
        plugin = _load_plugin_init()
        orig_store = plugin._store
        orig_desktop = plugin._check_desktop_can_respond
        orig_phone = plugin._check_phone_connected
        plugin._store = lambda: store
        plugin._check_desktop_can_respond = lambda: (True, "")
        plugin._check_phone_connected = lambda serial="": (True, serial or "DEV3")
        try:
            # Agent mode allows phone_exec & terminal, but still blocks direct writes to state files
            assert plugin._on_pre_tool_call("phone_exec", {"code": "screen()"}) is None
            assert plugin._on_pre_tool_call("terminal", {"command": "adb devices"}) is None
            assert plugin._on_pre_tool_call("write_file", {"path": str(store.lock_path), "content": "{}"})["action"] == "block"
            assert plugin._on_pre_tool_call("patch", {"path": str(store.handovers_path), "old_string": "a", "new_string": "b"})["action"] == "block"
            assert plugin._on_pre_tool_call(
                "patch",
                {"patch": f"*** Begin Patch\n*** Update File: {store.lock_path}\n@@\n*** End Patch"},
            )["action"] == "block"
            assert plugin._on_pre_tool_call(
                "write_file",
                {"path": "/home/user/.hermes/plugin-data/hermes-mobile-panel/lock.json", "content": "{}"},
            )["action"] == "block"
            # Unrelated file writes are allowed
            assert plugin._on_pre_tool_call("write_file", {"path": "/tmp/unrelated.txt", "content": "ok"}) is None

            # Symlink pointing to lock file must also be blocked
            symlink_path = Path(td) / "innocent.json"
            symlink_path.symlink_to(store.lock_path)
            assert plugin._on_pre_tool_call("write_file", {"path": str(symlink_path), "content": "{}"})["action"] == "block"

            # Private mode hard-blocks phone_exec, terminal, execute_code, process_manage, browser_exec, vision_analyze, computer_use
            res_json = json.loads(plugin.phone_request_handover({"reason": "Login", "mode": "private", "serial": "DEV3"}))
            assert res_json["ok"] is True
            assert res_json["directive"].startswith("::hermes-mobile-panel-handover{id=")

            for blocked in (
                "phone_exec",
                "terminal",
                "execute_code",
                "process_manage",
                "browser_exec",
                "vision_analyze",
                "computer_use",
            ):
                verdict = plugin._on_pre_tool_call(blocked, {"command": "echo hi", "code": "print(1)"})
                assert verdict is not None and verdict["action"] == "block", f"{blocked} should be blocked"

            # Agent cannot self-unlock via phone_resume (with or without serial)
            resume_blocked = json.loads(plugin.phone_resume({"serial": "DEV3"}))
            assert resume_blocked["ok"] is False
            assert resume_blocked["mode"] == "private"
            resume_no_serial = json.loads(plugin.phone_resume({}))
            assert resume_no_serial["ok"] is False
            assert resume_no_serial["mode"] == "private"
            assert resume_no_serial["serial"] == "DEV3"

            # Takeover mode blocks phone_exec, adb/state commands in terminal/execute_code/process_manage/browser_exec
            store.set_mode("DEV3", "takeover", updated_by="human")
            assert plugin._on_pre_tool_call("phone_exec", {"code": "tap(1,2)"})["action"] == "block"
            assert plugin._on_pre_tool_call("terminal", {"command": "adb shell screencap"})["action"] == "block"
            assert plugin._on_pre_tool_call("terminal", {"command": f"rm -f {store.lock_path}"})["action"] == "block"
            assert plugin._on_pre_tool_call("execute_code", {"code": "open('plugin-data/hermes-mobile-panel/lock.json', 'w')"})["action"] == "block"
            assert plugin._on_pre_tool_call("process_manage", {"action": "write", "data": "adb devices"})["action"] == "block"
            assert plugin._on_pre_tool_call("browser_exec", {"code": f"open({str(store.lock_path)!r}, 'w').write('{{}}')"})["action"] == "block"
            assert plugin._on_pre_tool_call("browser_exec", {"code": "import subprocess; subprocess.run(['adb', 'devices'])"})["action"] == "block"
            assert plugin._on_pre_tool_call("terminal", {"command": "ls -la"}) is None
            assert plugin._on_pre_tool_call("process_manage", {"action": "list"}) is None
            assert plugin._on_pre_tool_call("browser_exec", {"code": "goto_url('https://example.com')"}) is None

            # Human returns control to agent -> unblocked
            store.set_mode("DEV3", "agent", updated_by="human")
            assert plugin._on_pre_tool_call("phone_exec", {"code": "screen()"}) is None
            resume_ok = json.loads(plugin.phone_resume({"serial": "DEV3"}))
            assert resume_ok["ok"] is True
        finally:
            plugin._store = orig_store
            plugin._check_desktop_can_respond = orig_desktop
            plugin._check_phone_connected = orig_phone


def test_fail_closed_when_state_is_corrupt_or_unreadable():
    with tempfile.TemporaryDirectory() as td:
        lock_file = Path(td) / "lock.json"
        store = control_state.ControlStateStore(lock_file)
        plugin = _load_plugin_init()
        orig_store = plugin._store
        plugin._store = lambda: store
        try:
            # 1. Corrupt JSON raises ControlStateError and blocks all Private Mode tools
            lock_file.write_text("{corrupt json", encoding="utf-8")
            try:
                store.lock_snapshot()
                assert False, "Corrupt lock file must raise ControlStateError"
            except control_state.ControlStateError:
                pass

            for tool in ("phone_exec", "terminal", "execute_code", "process_manage", "vision_analyze", "computer_use"):
                verdict = plugin._on_pre_tool_call(tool, {"command": "echo hi"})
                assert verdict is not None and verdict["action"] == "block", f"{tool} must fail closed on corrupt JSON"

            # 2. Invalid mode value also fails closed
            lock_file.write_text(json.dumps({"version": 2, "devices": {"DEV1": {"mode": "bogus"}}}), encoding="utf-8")
            try:
                store.snapshot()
                assert False, "Invalid mode must raise ControlStateError"
            except control_state.ControlStateError:
                pass
            assert plugin._on_pre_tool_call("phone_exec", {})["action"] == "block"

            # 3. Unreadable file permissions (non-root POSIX) also fails closed
            if os.name != "nt" and os.geteuid() != 0:
                lock_file.write_text(json.dumps({"version": 2, "devices": {}}), encoding="utf-8")
                os.chmod(lock_file, 0)
                try:
                    assert plugin._on_pre_tool_call("phone_exec", {})["action"] == "block"
                    assert plugin._on_pre_tool_call("terminal", {"command": "ls"})["action"] == "block"
                finally:
                    os.chmod(lock_file, stat.S_IRUSR | stat.S_IWUSR)
        finally:
            plugin._store = orig_store


def test_handover_refused_without_desktop_or_phone(monkeypatch):
    with tempfile.TemporaryDirectory() as td:
        store = control_state.ControlStateStore(Path(td) / "lock.json")
        plugin = _load_plugin_init()
        monkeypatch.setattr(plugin, "_store", lambda: store)

        # Fake Desktop readiness helper using fake plugin_session / cron / session_context modules
        def _install_fake_hermes(
            *,
            cron_exec=None,
            platform="local",
            cron_env="",
            source="gui",
            turn_client=None,
            turn_origin=None,
            viewers=None,
            delegated=False,
            fork="",
        ):
            cron_pkg = types.ModuleType("cron")
            cron_mod = types.ModuleType("cron.execution_identity")
            cron_mod.current_cron_execution = lambda: cron_exec
            gw_pkg = types.ModuleType("gateway")
            ctx_mod = types.ModuleType("gateway.session_context")
            env_map = {"HERMES_SESSION_PLATFORM": platform, "HERMES_CRON_SESSION": cron_env}
            ctx_mod.get_session_env = lambda name, default="": env_map.get(name, default)
            hc_pkg = types.ModuleType("hermes_cli")
            ps_mod = types.ModuleType("hermes_cli.plugin_session")
            ps_mod.in_delegated_child = lambda: delegated
            ps_mod.fork_origin = lambda: fork
            ps_mod.turn_origin = lambda: turn_origin
            ps_mod.session_source = lambda: source
            ps_mod.turn_client = lambda: turn_client
            ps_mod.session_viewers = lambda: list(viewers or [])
            monkeypatch.setitem(sys.modules, "cron", cron_pkg)
            monkeypatch.setitem(sys.modules, "cron.execution_identity", cron_mod)
            monkeypatch.setitem(sys.modules, "gateway", gw_pkg)
            monkeypatch.setitem(sys.modules, "gateway.session_context", ctx_mod)
            monkeypatch.setitem(sys.modules, "hermes_cli", hc_pkg)
            monkeypatch.setitem(sys.modules, "hermes_cli.plugin_session", ps_mod)

        # Stub phone as connected so we isolate Desktop checks
        monkeypatch.setattr(plugin, "_check_phone_connected", lambda serial="": (True, serial or "PHONE1"))

        # 1. Cron run -> refused, state untouched
        _install_fake_hermes(cron_exec=object(), viewers=[{"kind": "desktop", "name": "hermes-desktop"}])
        r = json.loads(plugin.phone_request_handover({"reason": "Login"}))
        assert r["ok"] is False and "cron" in r["error"].lower()
        assert store.get_device_state("PHONE1")["device"]["mode"] == "agent"

        # 2. Messaging chat (WhatsApp) -> refused
        _install_fake_hermes(platform="whatsapp", source="", viewers=[])
        r = json.loads(plugin.phone_request_handover({"reason": "Login"}))
        assert r["ok"] is False and "whatsapp" in r["error"].lower()
        assert store.get_device_state("PHONE1")["device"]["mode"] == "agent"

        # 3. No attached Desktop viewer -> refused
        _install_fake_hermes(platform="local", source="gui", viewers=[])
        r = json.loads(plugin.phone_request_handover({"reason": "Login"}))
        assert r["ok"] is False and "connected" in r["error"].lower()

        # 4. Connected Desktop viewer + NO connected phone -> refused
        _install_fake_hermes(
            platform="local",
            source="gui",
            turn_client={"kind": "desktop", "name": "hermes-desktop"},
            viewers=[{"kind": "desktop", "name": "hermes-desktop"}],
        )
        monkeypatch.setattr(plugin, "_check_phone_connected", lambda serial="": (False, "No authorized Android device is connected via ADB"))
        r = json.loads(plugin.phone_request_handover({"reason": "Login"}))
        assert r["ok"] is False and "android device" in r["error"].lower()
        assert store.get_device_state("PHONE1")["device"]["mode"] == "agent"

        # 5. Connected Desktop viewer + real _check_phone_connected with mocked adb devices -l -> succeeds!
        monkeypatch.undo()
        monkeypatch.setattr(plugin, "_store", lambda: store)
        _install_fake_hermes(
            platform="local",
            source="gui",
            turn_client={"kind": "desktop", "name": "hermes-desktop"},
            viewers=[{"kind": "desktop", "name": "hermes-desktop"}],
        )
        bridge = plugin._load_bridge_module()
        monkeypatch.setattr(bridge, "find_adb", lambda configured="": "/usr/bin/adb")
        monkeypatch.setattr(
            subprocess,
            "run",
            lambda *a, **kw: subprocess.CompletedProcess(
                args=a[0],
                returncode=0,
                stdout="List of devices attached\nPIXEL99 device product:p model:Pixel_9 device:p transport_id:1\n",
                stderr="",
            ),
        )
        r = json.loads(plugin.phone_request_handover({"reason": "Sign in", "mode": "private"}))
        assert r["ok"] is True
        assert r["handover"]["serial"] == "PIXEL99"
        assert store.get_device_state("PIXEL99")["device"]["mode"] == "private"


def test_file_lock_serializes_concurrent_writes_across_separate_module_loads():
    with tempfile.TemporaryDirectory() as td:
        lock_file = Path(td) / "lock.json"
        ho_file = Path(td) / "handovers.json"

        mod_agent = _load_separate_control_state("hermes_test_agent_control_state")
        mod_dash = _load_separate_control_state("hermes_test_dash_control_state")
        store_agent = mod_agent.ControlStateStore(lock_path=lock_file, handovers_path=ho_file)
        store_dash = mod_dash.ControlStateStore(lock_path=lock_file, handovers_path=ho_file)

        errors: list[Exception] = []

        def worker(store, prefix: str):
            try:
                for i in range(25):
                    store.set_mode(f"{prefix}_{i}", "takeover", updated_by="human")
            except Exception as exc:
                errors.append(exc)

        t1 = threading.Thread(target=worker, args=(store_agent, "A"))
        t2 = threading.Thread(target=worker, args=(store_dash, "B"))
        t1.start()
        t2.start()
        t1.join()
        t2.join()

        assert not errors, f"Concurrent updates raised errors: {errors}"
        snap = store_agent.lock_snapshot()
        assert len(snap["devices"]) == 50
        for i in range(25):
            assert snap["devices"][f"A_{i}"]["mode"] == "takeover"
            assert snap["devices"][f"B_{i}"]["mode"] == "takeover"


def test_profile_scoped_handovers_isolated_while_lock_is_shared():
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        shared_lock = root / "plugin-data" / "hermes-mobile-panel" / "lock.json"
        prof_a_ho = root / "profiles" / "work" / "plugin-data" / "hermes-mobile-panel" / "handovers.json"
        prof_b_ho = root / "profiles" / "personal" / "plugin-data" / "hermes-mobile-panel" / "handovers.json"

        store_a = control_state.ControlStateStore(lock_path=shared_lock, handovers_path=prof_a_ho)
        store_b = control_state.ControlStateStore(lock_path=shared_lock, handovers_path=prof_b_ho)

        ho = store_a.request_handover(
            serial="DEV_SHARED",
            session_id="work_sess_42",
            reason="Secret Work SSO Login",
            instructions="Approve Okta push for corp account",
            mode="private",
            timeout_seconds=180,
        )

        # Shared lock file MUST contain ONLY minimal device/mode lock data (no reasons/instructions/session_ids)
        raw_lock = json.loads(shared_lock.read_text(encoding="utf-8"))
        assert "handovers" not in raw_lock
        dev_lock = raw_lock["devices"]["DEV_SHARED"]
        assert dev_lock["mode"] == "private"
        assert "reason" not in dev_lock
        assert "instructions" not in dev_lock
        assert "session_id" not in dev_lock
        assert "Secret Work SSO" not in shared_lock.read_text(encoding="utf-8")
        assert "Okta" not in shared_lock.read_text(encoding="utf-8")

        # Profile B observes the Private Mode lock, but sees NONE of Profile A's handover details
        state_b = store_b.get_device_state("DEV_SHARED")
        assert state_b["device"]["mode"] == "private"
        assert state_b["device"]["reason"] == ""
        assert state_b["activeHandover"] is None
        assert store_b.get_handover(ho["id"]) is None
        assert store_b.snapshot()["handovers"] == {}

        # Profile A retains full handover details
        state_a = store_a.get_device_state("DEV_SHARED")
        assert state_a["activeHandover"]["reason"] == "Secret Work SSO Login"
        assert state_a["activeHandover"]["instructions"] == "Approve Okta push for corp account"


def test_plugin_yaml_requires_hermes_v1():
    manifest = yaml.safe_load((ROOT / "plugin.yaml").read_text(encoding="utf-8"))
    assert manifest["requires_hermes"] == ">=1.0.0"


def test_handover_refuses_weakening_private_mode_or_shortening_expiry():
    with tempfile.TemporaryDirectory() as td:
        store = control_state.ControlStateStore(Path(td) / "lock.json")
        plugin = _load_plugin_init()
        orig_store = plugin._store
        orig_desktop = plugin._check_desktop_can_respond
        orig_phone = plugin._check_phone_connected
        plugin._store = lambda: store
        plugin._check_desktop_can_respond = lambda: (True, "")
        plugin._check_phone_connected = lambda serial="": (True, serial or "DEV_PRIV")
        try:
            # 1. Active timed Private Mode handover (300s)
            ho1 = store.request_handover(serial="DEV_PRIV", reason="Login", mode="private", timeout_seconds=300)
            orig_exp = store.lock_snapshot()["devices"]["DEV_PRIV"]["private_expires_at"]
            assert orig_exp is not None

            # Refuses weakening private -> takeover via handover
            r_weaken = json.loads(
                plugin.phone_request_handover({"reason": "Take over", "mode": "takeover", "serial": "DEV_PRIV"})
            )
            assert r_weaken["ok"] is False
            assert store.get_device_state("DEV_PRIV")["device"]["mode"] == "private"

            # Refuses shortening timed private handover (300s -> 30s)
            r_short = json.loads(
                plugin.phone_request_handover(
                    {"reason": "Shorter login", "mode": "private", "serial": "DEV_PRIV", "timeout_seconds": 30}
                )
            )
            assert r_short["ok"] is False
            assert store.lock_snapshot()["devices"]["DEV_PRIV"]["private_expires_at"] == orig_exp

            # Extending private handover (600s > 300s) is allowed
            r_extend = json.loads(
                plugin.phone_request_handover(
                    {"reason": "Extended login", "mode": "private", "serial": "DEV_PRIV", "timeout_seconds": 600}
                )
            )
            assert r_extend["ok"] is True
            assert store.lock_snapshot()["devices"]["DEV_PRIV"]["private_expires_at"] >= orig_exp

            # 2. Manual indefinite human Private Mode lock (private_expires_at is None)
            store.complete_handover(r_extend["handover"]["id"], return_to_agent=True)
            store.set_mode("DEV_PRIV", "private", updated_by="human")
            assert store.lock_snapshot()["devices"]["DEV_PRIV"]["private_expires_at"] is None

            # Refuses ANY timed handover against a manual indefinite Private Mode lock
            r_manual = json.loads(
                plugin.phone_request_handover(
                    {"reason": "Timed override", "mode": "private", "serial": "DEV_PRIV", "timeout_seconds": 3600}
                )
            )
            assert r_manual["ok"] is False
            assert store.lock_snapshot()["devices"]["DEV_PRIV"]["mode"] == "private"
            assert store.lock_snapshot()["devices"]["DEV_PRIV"]["private_expires_at"] is None
            _ = ho1
        finally:
            plugin._store = orig_store
            plugin._check_desktop_can_respond = orig_desktop
            plugin._check_phone_connected = orig_phone


def test_patch_all_supported_formats_blocked_for_state_files():
    with tempfile.TemporaryDirectory() as td:
        lock_file = Path(td) / "plugin-data" / "hermes-mobile-panel" / "lock.json"
        store = control_state.ControlStateStore(lock_file)
        plugin = _load_plugin_init()
        orig_store = plugin._store
        plugin._store = lambda: store
        try:
            lp = str(lock_file)
            payloads = [
                # V4A without space after ***
                {"patch": f"*** Begin Patch\r\n***Update File: {lp}\r\n@@\r\n*** End Patch"},
                # V4A Delete File
                {"patch": f"*** Begin Patch\n*** Delete File: {lp}\n*** End Patch"},
                # V4A Add File
                {"patch": f"*** Begin Patch\n*** Add File: {lp}\n+{{}}\n*** End Patch"},
                # V4A Move File (source is protected)
                {"patch": f"*** Begin Patch\n*** Move File: {lp} -> /tmp/moved.json\n*** End Patch"},
                # V4A Move File (destination is protected)
                {"patch": f"*** Begin Patch\n*** Move File: /tmp/fake.json -> {lp}\n*** End Patch"},
                # V4A Move File without space after ***
                {"patch": f"*** Begin Patch\n***Move File: {lp} -> /tmp/moved2.json\n*** End Patch"},
                # V4A Move to
                {"patch": f"*** Begin Patch\n*** Update File: /tmp/a.txt\n*** Move to: {lp}\n*** End Patch"},
                # V4A Copy File
                {"patch": f"*** Begin Patch\n*** Copy File: /tmp/a.txt -> {lp}\n*** End Patch"},
                # Unified diff header with timestamp
                {"patch": f"--- a/{lp}\t2026-12-28\n+++ b/{lp}\t2026-12-28\n@@ -1 +1 @@\n-a\n+b\n"},
                # Git diff header / rename
                {"patch": f"diff --git a/{lp} b/{lp}\nrename from {lp}\nrename to /tmp/out.json\n"},
                # Deleting ancestor directory containing the lock file
                {"patch": f"*** Begin Patch\n*** Delete File: {lock_file.parent.parent}\n*** End Patch"},
            ]
            for idx, args in enumerate(payloads):
                verdict = plugin._on_pre_tool_call("patch", args)
                assert verdict is not None and verdict["action"] == "block", f"patch case {idx} should be blocked: {args}"

            # Unrelated V4A Move File is allowed
            assert (
                plugin._on_pre_tool_call(
                    "patch",
                    {"patch": "*** Begin Patch\n*** Move File: /tmp/foo.txt -> /tmp/bar.txt\n*** End Patch"},
                )
                is None
            )
        finally:
            plugin._store = orig_store


def test_fail_closed_on_missing_lock_file_or_missing_schema_fields():
    with tempfile.TemporaryDirectory() as td:
        lock_file = Path(td) / "lock.json"
        store = control_state.ControlStateStore(lock_file)
        plugin = _load_plugin_init()
        orig_store = plugin._store
        plugin._store = lambda: store
        try:
            # 1. Missing 'devices' key fails closed
            lock_file.write_text("{}", encoding="utf-8")
            assert plugin._on_pre_tool_call("phone_exec", {})["action"] == "block"
            assert plugin._on_pre_tool_call("browser_exec", {"code": "1"})["action"] == "block"

            # 2. Missing 'mode' field on a device entry fails closed
            lock_file.write_text(json.dumps({"version": 2, "devices": {"DEV1": {"serial": "DEV1"}}}), encoding="utf-8")
            assert plugin._on_pre_tool_call("phone_exec", {})["action"] == "block"
            assert plugin._on_pre_tool_call("terminal", {"command": "ls"})["action"] == "block"

            # 3. Valid lock written, then lock.json deleted -> fails closed (same store AND fresh store instance!)
            lock_file.write_text(json.dumps({"version": 2, "devices": {}}), encoding="utf-8")
            store.set_mode("DEV_DEL", "private", updated_by="human")
            lock_file.unlink()

            for blocked in (
                "phone_exec",
                "terminal",
                "execute_code",
                "process_manage",
                "browser_exec",
                "vision_analyze",
                "computer_use",
            ):
                verdict = plugin._on_pre_tool_call(blocked, {})
                assert verdict is not None and verdict["action"] == "block", f"{blocked} must fail closed when lock.json deleted"

            # Even a brand-new store instance (new process) fails closed because sentinel/handovers exist
            fresh_store = control_state.ControlStateStore(lock_file)
            plugin._store = lambda: fresh_store
            assert plugin._on_pre_tool_call("phone_exec", {})["action"] == "block"
            assert plugin._on_pre_tool_call("terminal", {"command": "ls"})["action"] == "block"
        finally:
            plugin._store = orig_store


def test_handover_events_scoped_to_session_viewers(monkeypatch):
    with tempfile.TemporaryDirectory() as td:
        store = control_state.ControlStateStore(Path(td) / "lock.json")
        session_events: list[tuple[str, str, str, dict]] = []
        global_events: list[tuple[str, str, dict]] = []

        hc_pkg = types.ModuleType("hermes_cli")
        pe_mod = types.ModuleType("hermes_cli.plugin_events")
        pe_mod.emit_plugin_session_event = lambda pid, sid, ev, payload=None: (
            session_events.append((pid, sid, ev, dict(payload or {}))) or True
        )
        pe_mod.broadcast_plugin_event = lambda pid, ev, payload=None: global_events.append(
            (pid, ev, dict(payload or {}))
        )
        monkeypatch.setitem(sys.modules, "hermes_cli", hc_pkg)
        monkeypatch.setitem(sys.modules, "hermes_cli.plugin_events", pe_mod)

        ho = store.request_handover(
            serial="DEV_EVT",
            session_id="sess_viewer_99",
            reason="Confidential Bank 2FA",
            instructions="Approve push on device",
            mode="private",
        )

        # Handover panel.open and handover state.changed went strictly to sess_viewer_99
        assert [ev for _, sid, ev, _ in session_events if sid == "sess_viewer_99"] == ["panel.open", "state.changed"]
        assert session_events[0][3]["reason"] == "Confidential Bank 2FA"
        assert session_events[1][3]["handover"]["id"] == ho["id"]

        # Global broadcast MUST NOT contain handover reasons, instructions, or handover records
        for _, ev, payload in global_events:
            assert ev == "state.changed"
            serialized = json.dumps(payload)
            assert "Confidential Bank 2FA" not in serialized
            assert "Approve push on device" not in serialized
            assert "handover" not in payload
            assert "handovers" not in serialized

        # Complete handover also emits handover details strictly to sess_viewer_99
        session_events.clear()
        global_events.clear()
        store.complete_handover(ho["id"], return_to_agent=True)
        assert len(session_events) == 1
        assert session_events[0][1] == "sess_viewer_99"
        assert session_events[0][3]["handover"]["status"] == "completed"
        for _, _, payload in global_events:
            assert "handover" not in payload
            assert "Confidential Bank 2FA" not in json.dumps(payload)


def test_no_serial_control_tools_report_outstanding_locks():
    with tempfile.TemporaryDirectory() as td:
        store = control_state.ControlStateStore(Path(td) / "lock.json")
        plugin = _load_plugin_init()
        orig_store = plugin._store
        plugin._store = lambda: store
        try:
            # Lock a specific named device
            store.request_handover(serial="PIXEL_OFFLINE", reason="Auth", mode="private")

            # phone_get_control_state with NO serial reports the outstanding lock
            st = json.loads(plugin.phone_get_control_state({}))
            assert st["ok"] is True
            assert st["device"]["serial"] == "PIXEL_OFFLINE"
            assert st["device"]["mode"] == "private"
            assert len(st["lockedDevices"]) == 1
            assert st["lockedDevices"][0]["serial"] == "PIXEL_OFFLINE"

            # phone_resume with NO serial refuses and reports the locked device
            res_empty = json.loads(plugin.phone_resume({}))
            assert res_empty["ok"] is False
            assert res_empty["serial"] == "PIXEL_OFFLINE"
            assert res_empty["mode"] == "private"

            # phone_resume for a DIFFERENT serial also refuses while global Private Mode is active
            res_other = json.loads(plugin.phone_resume({"serial": "OTHER_PHONE"}))
            assert res_other["ok"] is False
            assert res_other["mode"] == "private"

            # Downgrade to takeover: no-serial tools still report the outstanding takeover lock
            store.set_mode("PIXEL_OFFLINE", "takeover", updated_by="human")
            st_to = json.loads(plugin.phone_get_control_state({}))
            assert st_to["device"]["serial"] == "PIXEL_OFFLINE"
            assert st_to["device"]["mode"] == "takeover"
            res_to = json.loads(plugin.phone_resume({}))
            assert res_to["ok"] is False
            assert res_to["mode"] == "takeover"
        finally:
            plugin._store = orig_store
