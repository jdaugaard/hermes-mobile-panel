"""Offline FastAPI tests for dashboard/plugin_api.py (no physical Android device required)."""

from __future__ import annotations

import importlib.util
import sys
import tempfile
import types
from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]


def _load_plugin_api():
    spec = importlib.util.spec_from_file_location("hermes_mobile_panel_api_test", ROOT / "dashboard" / "plugin_api.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _make_test_app(monkeypatch, tmp_path: Path):
    api = _load_plugin_api()
    sb = api._bridge
    cs = api._state_mod

    store = cs.ControlStateStore(tmp_path / "lock.json")
    fake_device = sb.AndroidDevice(
        serial="TESTDEV001",
        state="device",
        model="Test Phone",
        device="testdev",
        product="testprod",
        transport_id="1",
    )

    async def fake_list_devices(adb_path: str):
        return [fake_device]

    async def fake_health(adb_path: str, serial: str, *, include_foreground: bool = True):
        data = {
            "serial": serial,
            "batteryLevel": 85,
            "charging": True,
            "batteryTempC": 25.0,
            "androidVersion": "16",
            "wifiConnected": True,
        }
        if include_foreground:
            data["foregroundApp"] = "com.example.demo"
        return data

    monkeypatch.setattr(api, "_store", store)
    monkeypatch.setattr(sb, "find_adb", lambda configured="": configured or "/usr/bin/adb")
    monkeypatch.setattr(sb, "list_devices", fake_list_devices)
    monkeypatch.setattr(sb, "get_device_health", fake_health)
    monkeypatch.setattr(sb, "resolve_scrcpy_server", lambda *a, **kw: tmp_path / "scrcpy-server-v5.1")
    (tmp_path / "scrcpy-server-v5.1").write_bytes(b"placeholder")

    app = FastAPI()
    app.include_router(api.router, prefix="/api/plugins/hermes-mobile-panel")
    return TestClient(app), store, api


def test_status_and_device_info_private_mode_redaction(monkeypatch):
    with tempfile.TemporaryDirectory() as td:
        client, store, _ = _make_test_app(monkeypatch, Path(td))

        r = client.get("/api/plugins/hermes-mobile-panel/status")
        assert r.status_code == 200
        body = r.json()
        assert body["plugin"] == "hermes-mobile-panel"
        assert body["adbAvailable"] is True
        assert body["devices"][0]["serial"] == "TESTDEV001"

        # Agent mode includes foregroundApp
        r_agent = client.get("/api/plugins/hermes-mobile-panel/device-info?serial=TESTDEV001")
        assert r_agent.status_code == 200
        assert r_agent.json()["foregroundApp"] == "com.example.demo"
        assert r_agent.json()["privateMode"] is False

        # Private mode MUST suppress foregroundApp
        store.set_mode("TESTDEV001", "private", updated_by="human")
        r_priv = client.get("/api/plugins/hermes-mobile-panel/device-info?serial=TESTDEV001")
        assert r_priv.status_code == 200
        assert "foregroundApp" not in r_priv.json()
        assert r_priv.json()["privateMode"] is True

        # Corrupt state MUST fail closed (500, never leak foregroundApp)
        store.lock_path.write_text("{corrupt", encoding="utf-8")
        r_corrupt = client.get("/api/plugins/hermes-mobile-panel/device-info?serial=TESTDEV001")
        assert r_corrupt.status_code == 500


def test_mode_and_handover_rest_endpoints(monkeypatch):
    with tempfile.TemporaryDirectory() as td:
        client, store, _ = _make_test_app(monkeypatch, Path(td))

        # Switch to takeover via REST
        r_mode = client.post(
            "/api/plugins/hermes-mobile-panel/mode",
            json={"serial": "TESTDEV001", "mode": "takeover"},
        )
        assert r_mode.status_code == 200
        assert r_mode.json()["device"]["mode"] == "takeover"

        # Invalid mode returns 400
        r_bad = client.post(
            "/api/plugins/hermes-mobile-panel/mode",
            json={"serial": "TESTDEV001", "mode": "invalid"},
        )
        assert r_bad.status_code == 400

        # Request handover via store, inspect via REST, complete via REST
        ho = store.request_handover(serial="TESTDEV001", reason="Sign in", mode="private")
        r_get = client.get(f"/api/plugins/hermes-mobile-panel/handover/{ho['id']}")
        assert r_get.status_code == 200
        assert r_get.json()["handover"]["status"] == "pending"

        r_done = client.post(
            f"/api/plugins/hermes-mobile-panel/handover/{ho['id']}/complete",
            json={"returnToAgent": True},
        )
        assert r_done.status_code == 200
        assert r_done.json()["handover"]["status"] == "completed"
        assert store.get_device_state("TESTDEV001")["device"]["mode"] == "agent"

        # Cancel handover keeps device safely paused (fail-closed)
        ho2 = store.request_handover(serial="TESTDEV001", reason="2FA", mode="private")
        r_cancel = client.post(f"/api/plugins/hermes-mobile-panel/handover/{ho2['id']}/cancel")
        assert r_cancel.status_code == 200
        assert r_cancel.json()["handover"]["status"] == "cancelled"
        assert store.get_device_state("TESTDEV001")["device"]["mode"] == "takeover"


def test_plugin_reads_saved_entries_settings_with_precedence(monkeypatch):
    with tempfile.TemporaryDirectory() as td:
        client, _, api = _make_test_app(monkeypatch, Path(td))

        fake_cfg = {
            "plugins": {
                "config": {
                    "hermes-mobile-panel": {
                        "max_size": 720,
                        "max_fps": 24,
                        "default_serial": "LEGACY_SERIAL",
                    }
                },
                "entries": {
                    "hermes-mobile-panel": {
                        "settings": {
                            "max_size": 1600,
                            "max_fps": 60,
                            "video_bit_rate": 8_000_000,
                            "default_serial": "SAVED_SERIAL",
                            "turn_screen_off": True,
                        }
                    }
                },
            }
        }
        hc_pkg = types.ModuleType("hermes_cli")
        cfg_mod = types.ModuleType("hermes_cli.config")
        cfg_mod.load_config_readonly = lambda: fake_cfg
        monkeypatch.setitem(sys.modules, "hermes_cli", hc_pkg)
        monkeypatch.setitem(sys.modules, "hermes_cli.config", cfg_mod)

        r = client.get("/api/plugins/hermes-mobile-panel/status")
        assert r.status_code == 200
        body = r.json()
        assert body["defaultSerial"] == "SAVED_SERIAL"
        assert body["defaults"]["maxSize"] == 1600
        assert body["defaults"]["maxFps"] == 60
        assert body["defaults"]["videoBitRate"] == 8_000_000
        assert body["defaults"]["turnScreenOff"] is True
        assert api._plugin_config()["default_serial"] == "SAVED_SERIAL"


def test_offline_and_default_locked_devices_visible_and_releasable(monkeypatch):
    with tempfile.TemporaryDirectory() as td:
        client, store, _ = _make_test_app(monkeypatch, Path(td))

        # Lock an offline device (not in fake_list_devices) AND __default__
        store.set_mode("OFFLINE_PHONE", "private", updated_by="human")
        store.set_mode("__default__", "takeover", updated_by="human")

        # GET /status surfaces BOTH locked devices even though only TESTDEV001 is online
        r_status = client.get("/api/plugins/hermes-mobile-panel/status")
        assert r_status.status_code == 200
        locked = r_status.json()["lockedDevices"]
        assert [(d["serial"], d["mode"]) for d in locked] == [
            ("OFFLINE_PHONE", "private"),
            ("__default__", "takeover"),
        ]

        # Releasing the offline device directly succeeds
        r_rel_offline = client.post(
            "/api/plugins/hermes-mobile-panel/mode",
            json={"serial": "OFFLINE_PHONE", "mode": "agent"},
        )
        assert r_rel_offline.status_code == 200
        assert [(d["serial"], d["mode"]) for d in r_rel_offline.json()["lockedDevices"]] == [
            ("__default__", "takeover"),
        ]

        # Releasing __default__ via releaseAll clears all remaining locks
        store.set_mode("OFFLINE_TWO", "private", updated_by="human")
        r_rel_all = client.post(
            "/api/plugins/hermes-mobile-panel/mode",
            json={"mode": "agent", "releaseAll": True},
        )
        assert r_rel_all.status_code == 200
        assert r_rel_all.json()["lockedDevices"] == []
        assert set(r_rel_all.json()["released"]) == {"__default__", "OFFLINE_TWO"}
        assert store.locked_devices(store.snapshot()) == []
