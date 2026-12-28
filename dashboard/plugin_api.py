"""Hermes Mobile Panel — FastAPI backend plugin router (/api/plugins/hermes-mobile-panel/).

Provides:
  - GET  /status                   — ADB availability, devices, control state, active handovers
  - GET  /device-info              — Battery, charging, temperature, foreground app (suppressed in Private Mode)
  - GET  /state                    — Current control-mode & handover snapshot
  - POST /mode                     — Human UI mode switch (agent | takeover | private)
  - GET  /handover/{handover_id}   — Fetch handover request details for chat card
  - POST /handover/{id}/complete   — Human confirms completion & returns control to Hermes
  - POST /handover/{id}/cancel     — Human cancels handover (keeps control safely paused)
  - POST /stream/ticket            — Mints single-use Hermes plugin WebSocket ticket
  - WS   /stream                   — Bidirectional H.264 video + scrcpy v5.1 control channel
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import logging
import os
import struct
import sys
import time
from pathlib import Path
from typing import Any, Optional

from fastapi import APIRouter, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse

PLUGIN_ID = "hermes-mobile-panel"
PLUGIN_VERSION = "0.3.0"

_log = logging.getLogger(f"hermes_plugins.{PLUGIN_ID}")

_DASHBOARD_DIR = Path(__file__).resolve().parent


def _load_sibling(mod_name: str, filename: str):
    path = _DASHBOARD_DIR / filename
    spec = importlib.util.spec_from_file_location(mod_name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Unable to load {filename} from {path}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    spec.loader.exec_module(mod)
    return mod


_bridge = _load_sibling(f"hermes_dashboard_plugin_{PLUGIN_ID}_scrcpy_bridge", "scrcpy_bridge.py")
_state_mod = _load_sibling(f"hermes_dashboard_plugin_{PLUGIN_ID}_control_state", "control_state.py")
_store = _state_mod.DEFAULT_STORE

router = APIRouter()

# Active stream registry (serial -> active session handle + cancel event + ws)
_active_streams: dict[str, dict[str, Any]] = {}
_streams_lock = asyncio.Lock()


def _hermes_home() -> Path:
    return _state_mod.active_hermes_home()


def _plugin_data_dir() -> Path:
    return _hermes_home() / "plugin-data" / PLUGIN_ID


def _plugin_config() -> dict[str, Any]:
    return _state_mod.load_plugin_settings()


def _caller_identity(request: Request) -> tuple[dict[str, str], Optional[str], Optional[str]]:
    """Extract (identity_dict, session_token, sign_in) from an already-authenticated HTTP request."""
    session = getattr(request.state, "session", None)
    if session is not None:
        identity = {
            "user_id": str(getattr(session, "user_id", "") or "user"),
            "provider": str(getattr(session, "provider", "") or "oauth"),
        }
        issuer = getattr(session, "issuer", "") or ""
        if issuer:
            identity["issuer"] = str(issuer)
        sign_in = None
        try:
            from hermes_cli.webapp_sign_in import sign_in_of
            sign_in = sign_in_of(request)
        except Exception:
            pass
        return identity, None, sign_in

    native = getattr(request.state, "native_http_principal", None)
    if isinstance(native, dict):
        return {
            "user_id": str(native.get("subject") or "local"),
            "provider": "local",
        }, None, None

    token_principal = getattr(request.state, "token_principal", None)
    if isinstance(token_principal, dict):
        return {
            "user_id": str(token_principal.get("user_id") or token_principal.get("subject") or "token"),
            "provider": str(token_principal.get("provider") or "token"),
        }, None, None

    return {"user_id": "local", "provider": "local"}, None, None


def _pick_device(devices: list[Any], requested_serial: str, default_serial: str) -> Optional[Any]:
    ready = [d for d in devices if d.state == "device"]
    if not ready:
        return None
    for target in (requested_serial.strip(), default_serial.strip()):
        if target:
            for d in ready:
                if d.serial == target:
                    return d
            if target == requested_serial.strip():
                return None
    return ready[0]


async def _read_json_body(request: Request) -> dict[str, Any]:
    raw = await request.body()
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except Exception as exc:
        raise HTTPException(400, "Invalid JSON body") from exc
    if not isinstance(parsed, dict):
        raise HTTPException(400, "JSON body must be an object")
    return parsed


# ---------------------------------------------------------------------------
# Status, Device Health, Mode & Handover REST routes
# ---------------------------------------------------------------------------


@router.get("/status")
async def get_status():
    cfg = _plugin_config()
    adb_path = _bridge.find_adb(str(cfg.get("adb_path") or ""))
    devices: list[dict[str, str]] = []
    adb_error: Optional[str] = None
    if adb_path:
        try:
            devices = [d.to_dict() for d in await _bridge.list_devices(adb_path)]
        except Exception as exc:
            adb_error = str(exc)

    server_ready = False
    server_error: Optional[str] = None
    try:
        _bridge.resolve_scrcpy_server(
            _plugin_data_dir(),
            str(cfg.get("scrcpy_server_path") or ""),
            allow_download=False,
        )
        server_ready = True
    except Exception as exc:
        server_error = str(exc)

    try:
        control_snapshot = _store.snapshot()
    except _state_mod.ControlStateError as exc:
        raise HTTPException(500, str(exc)) from exc
    return {
        "plugin": PLUGIN_ID,
        "version": PLUGIN_VERSION,
        "scrcpyVersion": _bridge.SCRCPY_VERSION,
        "adbAvailable": bool(adb_path),
        "adbError": adb_error,
        "scrcpyServerReady": server_ready,
        "scrcpyServerError": server_error,
        "devices": devices,
        "defaultSerial": str(cfg.get("default_serial") or ""),
        "activeSerials": list(_active_streams.keys()),
        "controlState": control_snapshot,
        "lockedDevices": _store.locked_devices(control_snapshot),
        "defaults": {
            "maxSize": int(cfg.get("max_size", 1280)),
            "maxFps": int(cfg.get("max_fps", 30)),
            "videoBitRate": int(cfg.get("video_bit_rate", 4_000_000)),
            "turnScreenOff": bool(cfg.get("turn_screen_off", False)),
        },
    }


@router.get("/device-info")
async def get_device_info(serial: str = Query(default="")):
    cfg = _plugin_config()
    adb_path = _bridge.find_adb(str(cfg.get("adb_path") or ""))
    if not adb_path:
        raise HTTPException(503, "adb binary not found on Hermes host")
    devices = await _bridge.list_devices(adb_path)
    device = _pick_device(devices, serial, str(cfg.get("default_serial") or ""))
    if device is None:
        raise HTTPException(404, "No ready Android device connected")

    # Respect Private Mode: never query foreground app / window focus while private (fail closed)!
    try:
        dev_state = _store.get_device_state(device.serial)
    except _state_mod.ControlStateError as exc:
        raise HTTPException(500, str(exc)) from exc
    is_private = bool(dev_state.get("anyPrivate") or dev_state["device"]["mode"] == "private")
    health = await _bridge.get_device_health(
        adb_path,
        device.serial,
        include_foreground=not is_private,
    )
    health["privateMode"] = is_private
    health["model"] = device.model
    health["phoneHarnessAvailable"] = (_hermes_home() / "plugins" / "phone-harness").exists()
    return health


@router.get("/state")
async def get_control_state(serial: str = Query(default="")):
    try:
        return {
            "snapshot": _store.snapshot(),
            "deviceState": _store.get_device_state(serial),
        }
    except _state_mod.ControlStateError as exc:
        raise HTTPException(500, str(exc)) from exc


@router.post("/mode")
async def set_control_mode(request: Request):
    body = await _read_json_body(request)
    mode = str(body.get("mode") or "").strip().lower()
    serial = str(body.get("serial") or "").strip()
    reason = str(body.get("reason") or "").strip()
    release_all = bool(body.get("releaseAll", False))
    if mode not in _state_mod.VALID_MODES:
        raise HTTPException(400, f"Invalid mode {mode!r}; expected agent, takeover, or private")

    try:
        if release_all and mode == "agent":
            res = _store.release_all_locks(updated_by="human", note=reason)
            snap = res["snapshot"]
            return {
                "ok": True,
                "released": res["released"],
                "device": {"serial": "__all__", "mode": "agent"},
                "snapshot": snap,
                "lockedDevices": _store.locked_devices(snap),
            }

        # If human explicitly returns to agent mode, also clear any pending handover on that device
        if mode == "agent":
            snap = _store.snapshot()
            key = serial or "__default__"
            for hid, h in list(snap.get("handovers", {}).items()):
                if h.get("status") in ("pending", "timed_out") and h.get("serial") in (key, serial):
                    try:
                        _store.complete_handover(hid, note="Returned to Agent mode by user", return_to_agent=True)
                    except KeyError:
                        pass
        entry = _store.set_mode(
            serial,
            mode,
            updated_by="human",
            reason=reason,
            clear_handover=(mode == "agent"),
        )
        snap = _store.snapshot()
        return {
            "ok": True,
            "device": entry,
            "snapshot": snap,
            "lockedDevices": _store.locked_devices(snap),
        }
    except _state_mod.ControlStateError as exc:
        raise HTTPException(500, str(exc)) from exc


@router.get("/handover/{handover_id}")
async def get_handover(handover_id: str):
    try:
        handover = _store.get_handover(handover_id)
        if handover is None:
            raise HTTPException(404, f"Handover '{handover_id}' not found")
        return {
            "ok": True,
            "handover": handover,
            "deviceState": _store.get_device_state(handover.get("serial", "")),
        }
    except _state_mod.ControlStateError as exc:
        raise HTTPException(500, str(exc)) from exc


@router.post("/handover/{handover_id}/complete")
async def complete_handover(handover_id: str, request: Request):
    body = await _read_json_body(request)
    note = str(body.get("note") or "")
    return_to_agent = bool(body.get("returnToAgent", True))
    try:
        handover = _store.complete_handover(
            handover_id,
            note=note,
            return_to_agent=return_to_agent,
        )
        snap = _store.snapshot()
    except KeyError as exc:
        raise HTTPException(404, str(exc)) from exc
    except _state_mod.ControlStateError as exc:
        raise HTTPException(500, str(exc)) from exc
    return {"ok": True, "handover": handover, "snapshot": snap}


@router.post("/handover/{handover_id}/cancel")
async def cancel_handover(handover_id: str, request: Request):
    body = await _read_json_body(request)
    note = str(body.get("note") or "")
    try:
        handover = _store.cancel_handover(handover_id, cancelled_by="human", note=note)
        snap = _store.snapshot()
    except KeyError as exc:
        raise HTTPException(404, str(exc)) from exc
    except _state_mod.ControlStateError as exc:
        raise HTTPException(500, str(exc)) from exc
    return {"ok": True, "handover": handover, "snapshot": snap}


# ---------------------------------------------------------------------------
# WebSocket ticket & bidirectional video + control stream
# ---------------------------------------------------------------------------


@router.post("/stream/ticket")
async def create_stream_ticket(request: Request):
    body = await _read_json_body(request)
    cfg = _plugin_config()
    adb_path = _bridge.find_adb(str(cfg.get("adb_path") or ""))
    if not adb_path:
        raise HTTPException(503, "adb binary not found on Hermes host")

    try:
        devices = await _bridge.list_devices(adb_path)
    except Exception as exc:
        raise HTTPException(503, f"adb devices failed: {exc}")

    requested_serial = str(body.get("serial") or "")
    device = _pick_device(devices, requested_serial, str(cfg.get("default_serial") or ""))
    if device is None:
        if requested_serial:
            raise HTTPException(404, f"Requested Android device '{requested_serial}' is not online")
        raise HTTPException(404, "No authorized Android device connected to ADB")

    try:
        await asyncio.to_thread(
            _bridge.resolve_scrcpy_server,
            _plugin_data_dir(),
            str(cfg.get("scrcpy_server_path") or ""),
            allow_download=True,
        )
    except Exception as exc:
        raise HTTPException(503, f"scrcpy-server unavailable: {exc}")

    identity, session_token, sign_in = _caller_identity(request)
    from hermes_cli.dashboard_auth.ws_tickets import TTL_SECONDS
    from hermes_cli.web_routers.webapp import mint_socket_ticket
    from hermes_cli.web_session_sockets import PLUGIN_SOCKET

    ticket = mint_socket_ticket(
        identity,
        PLUGIN_SOCKET,
        session_token=session_token,
        sign_in=sign_in,
        profile_home=str(_hermes_home()),
        plugin=PLUGIN_ID,
    )

    return JSONResponse(
        {
            "ticket": ticket,
            "subprotocol": f"hermes-plugin-ticket.{ticket}",
            "protocols": ["hermes-plugin-v1", f"hermes-plugin-ticket.{ticket}"],
            "ttlSeconds": TTL_SECONDS,
            "wsPath": f"/api/plugins/{PLUGIN_ID}/stream",
            "device": device.to_dict(),
        },
        headers={"Cache-Control": "no-store"},
    )


_TOUCH_ACTIONS = {
    "down": _bridge.ACTION_DOWN,
    "up": _bridge.ACTION_UP,
    "move": _bridge.ACTION_MOVE,
}

_NAV_KEYCODES = {
    "home": _bridge.KEYCODE_HOME,
    "recents": _bridge.KEYCODE_APP_SWITCH,
    "power": _bridge.KEYCODE_POWER,
    "wake": _bridge.KEYCODE_WAKEUP,
    "sleep": _bridge.KEYCODE_SLEEP,
    "vol_up": _bridge.KEYCODE_VOLUME_UP,
    "vol_down": _bridge.KEYCODE_VOLUME_DOWN,
}


async def _dispatch_control_command(session: Any, ws: WebSocket, data: dict[str, Any]) -> None:
    """Translate a JSON control event from Desktop into a scrcpy v5.1 binary control packet.

    Security note: NEVER log `text` or `keycode` payloads so passwords/PINs entered
    in Private Mode never reach logs.
    """
    kind = data.get("type")
    if kind == "touch":
        action_val = data.get("action")
        action = _TOUCH_ACTIONS.get(str(action_val).lower()) if isinstance(action_val, str) else int(action_val or 0)
        if action not in (0, 1, 2):
            return
        nx = float(data.get("x", 0.0))
        ny = float(data.get("y", 0.0))
        pointer_id = int(data.get("pointerId", _bridge.POINTER_ID_GENERIC_FINGER))
        pressure = float(data.get("pressure", 1.0 if action != 1 else 0.0))
        await session.send_touch_normalized(action, nx, ny, pointer_id=pointer_id, pressure=pressure)
    elif kind == "scroll":
        nx = float(data.get("x", 0.5))
        ny = float(data.get("y", 0.5))
        h_scroll = float(data.get("hScroll", 0.0))
        v_scroll = float(data.get("vScroll", 0.0))
        await session.send_scroll_normalized(nx, ny, h_scroll, v_scroll)
    elif kind == "text":
        text = str(data.get("text") or "")
        if text:
            await session.send_text(text)
    elif kind == "key":
        keycode = int(data.get("keycode", 0))
        if keycode <= 0:
            return
        action_raw = data.get("action")
        action = None
        if action_raw == "down" or action_raw == 0:
            action = _bridge.ACTION_DOWN
        elif action_raw == "up" or action_raw == 1:
            action = _bridge.ACTION_UP
        meta = int(data.get("metaState", 0))
        await session.send_keycode(keycode, action=action, meta_state=meta)
    elif kind == "nav":
        nav_action = str(data.get("action") or "").strip().lower()
        if nav_action == "back":
            await session.send_back_or_screen_on()
        elif nav_action == "rotate":
            await session.rotate_device()
        elif nav_action == "notifications":
            await session.expand_notifications()
        elif nav_action == "collapse":
            await session.collapse_panels()
        elif nav_action in _NAV_KEYCODES:
            await session.send_keycode(_NAV_KEYCODES[nav_action])
    elif kind == "display_power":
        on = bool(data.get("on", True))
        ok = await session.set_display_power(on)
        await ws.send_text(json.dumps({"type": "display_power", "on": session.display_power, "ok": ok}))


async def _handle_client_messages(ws: WebSocket, session: Any, stop_event: asyncio.Event) -> None:
    """Receive interactive control / ping / disconnect messages from the Desktop pane."""
    try:
        while not stop_event.is_set():
            msg = await ws.receive()
            msg_type = msg.get("type")
            if msg_type == "websocket.disconnect":
                stop_event.set()
                return
            text = msg.get("text")
            if not text:
                continue
            try:
                data = json.loads(text)
            except Exception:
                continue
            if not isinstance(data, dict):
                continue
            kind = data.get("type")
            if kind == "ping":
                await ws.send_text(
                    json.dumps(
                        {
                            "type": "pong",
                            "t": data.get("t"),
                            "serverTimeMs": int(time.time() * 1000),
                        }
                    )
                )
            elif kind == "disconnect":
                stop_event.set()
                return
            else:
                await _dispatch_control_command(session, ws, data)
    except (WebSocketDisconnect, RuntimeError):
        stop_event.set()
    except asyncio.CancelledError:
        pass


@router.websocket("/stream")
async def stream_device(
    ws: WebSocket,
    serial: str = Query(default=""),
    max_size: int = Query(default=0, ge=0, le=2560),
    max_fps: int = Query(default=0, ge=0, le=120),
    video_bit_rate: int = Query(default=0, ge=0, le=20_000_000),
    turn_screen_off: bool = Query(default=False),
):
    offered = list(ws.scope.get("subprotocols") or [])
    chosen_subprotocol = "hermes-plugin-v1" if "hermes-plugin-v1" in offered else None
    await ws.accept(subprotocol=chosen_subprotocol)

    cfg = _plugin_config()
    adb_path = _bridge.find_adb(str(cfg.get("adb_path") or ""))
    if not adb_path:
        await ws.send_text(json.dumps({"type": "error", "message": "adb not found on host"}))
        await ws.close(code=1011, reason="adb_missing")
        return

    try:
        devices = await _bridge.list_devices(adb_path)
    except Exception as exc:
        await ws.send_text(json.dumps({"type": "error", "message": f"adb error: {exc}"}))
        await ws.close(code=1011, reason="adb_error")
        return

    device = _pick_device(devices, serial, str(cfg.get("default_serial") or ""))
    if device is None:
        await ws.send_text(json.dumps({"type": "error", "message": "No ready Android device found"}))
        await ws.close(code=4404, reason="no_device")
        return

    try:
        server_path = await asyncio.to_thread(
            _bridge.resolve_scrcpy_server,
            _plugin_data_dir(),
            str(cfg.get("scrcpy_server_path") or ""),
            allow_download=True,
        )
    except Exception as exc:
        await ws.send_text(json.dumps({"type": "error", "message": f"scrcpy-server error: {exc}"}))
        await ws.close(code=1011, reason="server_missing")
        return

    stream_cfg = _bridge.StreamConfig(
        serial=device.serial,
        max_size=max_size or int(cfg.get("max_size", 1280)),
        max_fps=max_fps or int(cfg.get("max_fps", 30)),
        video_bit_rate=video_bit_rate or int(cfg.get("video_bit_rate", 4_000_000)),
        power_on=bool(cfg.get("power_on", True)),
        power_off_on_close=bool(cfg.get("power_off_on_close", False)),
        control=True,
        turn_screen_off=turn_screen_off or bool(cfg.get("turn_screen_off", False)),
    )

    session = _bridge.ScrcpySession(adb_path, server_path, stream_cfg)
    stop_event = asyncio.Event()
    stream_entry = {"session": session, "stop": stop_event, "ws": ws}

    # Replace any stale session for the same device serial cleanly
    async with _streams_lock:
        previous = _active_streams.get(device.serial)
        _active_streams[device.serial] = stream_entry
    if previous is not None:
        previous["stop"].set()
        try:
            await previous["session"].close()
        except Exception:
            pass
        try:
            await previous["ws"].close(code=4000, reason="superseded")
        except Exception:
            pass

    rx_task: Optional[asyncio.Task] = None
    try:
        meta = await session.start()
        await ws.send_text(
            json.dumps(
                {
                    "type": "ready",
                    "serial": device.serial,
                    "model": device.model,
                    "deviceName": meta["deviceName"],
                    "codec": meta["codec"],
                    "controlEnabled": meta["controlEnabled"],
                    "displayPower": meta["displayPower"],
                    "scrcpyVersion": _bridge.SCRCPY_VERSION,
                    "controlState": _store.get_device_state(device.serial),
                }
            )
        )

        async def _pump_video() -> None:
            async for item in session.packets():
                if stop_event.is_set():
                    break
                if isinstance(item, _bridge.SessionMeta):
                    await ws.send_text(
                        json.dumps(
                            {
                                "type": "session",
                                "width": item.width,
                                "height": item.height,
                                "isClientResize": item.is_client_resize,
                            }
                        )
                    )
                else:
                    flags = (1 if item.is_config else 0) | (2 if item.is_keyframe else 0)
                    frame = struct.pack(">BQ", flags, item.pts_us) + item.data
                    await ws.send_bytes(frame)

        rx_task = asyncio.create_task(_handle_client_messages(ws, session, stop_event))
        tx_task = asyncio.create_task(_pump_video())
        done, pending = await asyncio.wait(
            {rx_task, tx_task},
            return_when=asyncio.FIRST_COMPLETED,
        )
        stop_event.set()
        for task in pending:
            task.cancel()
        for task in pending:
            try:
                await task
            except (asyncio.CancelledError, WebSocketDisconnect, Exception):
                pass
        for task in done:
            exc = task.exception() if not task.cancelled() else None
            if exc is not None and not isinstance(exc, (WebSocketDisconnect, asyncio.CancelledError)):
                raise exc
    except WebSocketDisconnect:
        pass
    except asyncio.CancelledError:
        pass
    except Exception as exc:
        _log.warning("Stream error for %s: %s", device.serial, exc)
        try:
            await ws.send_text(json.dumps({"type": "error", "message": str(exc)}))
        except Exception:
            pass
    finally:
        stop_event.set()
        if rx_task is not None:
            rx_task.cancel()
            try:
                await rx_task
            except Exception:
                pass
        await session.close()
        async with _streams_lock:
            if _active_streams.get(device.serial) is stream_entry:
                _active_streams.pop(device.serial, None)
        try:
            await ws.close()
        except Exception:
            pass
