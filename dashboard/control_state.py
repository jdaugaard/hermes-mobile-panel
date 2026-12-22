"""Shared control-mode and human-handover state for Hermes Mobile Panel.

Persisted atomically as JSON under `<HERMES_HOME>/plugin-data/hermes-mobile-panel/state.json`
so the agent-side plugin (`__init__.py`) and backend API (`dashboard/plugin_api.py`)
always observe a single authoritative state across threads and hot-remounts.

Security invariants:
- Modes are strictly one of: "agent", "takeover", "private".
- Private Mode and Takeover Mode are fail-closed: expiration or cancellation of a
  handover NEVER automatically returns control to "agent".
- Only an explicit human action (Desktop UI / authenticated REST endpoint) may
  transition a device out of "private" or "takeover" back to "agent".
"""

from __future__ import annotations

import copy
import json
import logging
import os
import secrets
import threading
import time
from pathlib import Path
from typing import Any, Optional

PLUGIN_ID = "hermes-mobile-panel"
VALID_MODES = frozenset({"agent", "takeover", "private"})
VALID_HANDOVER_MODES = frozenset({"takeover", "private"})
DEFAULT_HANDOVER_TIMEOUT_S = 300
MIN_HANDOVER_TIMEOUT_S = 30
MAX_HANDOVER_TIMEOUT_S = 3600

_log = logging.getLogger(f"hermes_plugins.{PLUGIN_ID}.state")
_LOCK = threading.RLock()


def default_state_path() -> Path:
    try:
        from hermes_cli.config import get_process_hermes_home
        base = Path(get_process_hermes_home()).resolve()
    except Exception:
        base = Path(os.environ.get("HERMES_HOME", Path.home() / ".hermes")).expanduser().resolve()
    return base / "plugin-data" / PLUGIN_ID / "state.json"


def _empty_state() -> dict[str, Any]:
    return {
        "version": 1,
        "devices": {},
        "handovers": {},
    }


def _now() -> float:
    return time.time()


def _broadcast(event: str, payload: dict[str, Any]) -> None:
    try:
        from hermes_cli.plugin_events import broadcast_plugin_event
        broadcast_plugin_event(PLUGIN_ID, event, payload)
    except Exception:
        # Outside a running Desktop/serve gateway (CLI, unit tests), broadcasting is a no-op.
        pass


class ControlStateStore:
    """Thread-safe, disk-backed control-mode and handover registry."""

    def __init__(self, path: Optional[Path] = None) -> None:
        self._path_override = path

    @property
    def path(self) -> Path:
        return self._path_override if self._path_override is not None else default_state_path()

    def _read_locked(self) -> dict[str, Any]:
        p = self.path
        if not p.is_file():
            return _empty_state()
        try:
            raw = json.loads(p.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                return _empty_state()
            raw.setdefault("version", 1)
            raw.setdefault("devices", {})
            raw.setdefault("handovers", {})
            return raw
        except Exception as exc:
            _log.warning("Failed to read state file %s: %s", p, exc)
            return _empty_state()

    def _write_locked(self, data: dict[str, Any]) -> None:
        p = self.path
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_name(f".state.{os.getpid()}.{secrets.token_hex(4)}.tmp")
        try:
            tmp.write_text(json.dumps(data, indent=2, sort_keys=True), encoding="utf-8")
            os.replace(tmp, p)
        finally:
            tmp.unlink(missing_ok=True)

    def _expire_handovers_locked(self, data: dict[str, Any], now: float) -> bool:
        """Mark expired pending handovers as timed_out WITHOUT returning control to agent."""
        changed = False
        for h in data["handovers"].values():
            if h.get("status") == "pending" and float(h.get("expires_at") or 0) <= now:
                h["status"] = "timed_out"
                h["resolved_at"] = now
                h["note"] = h.get("note") or "Handover timed out; control remains paused for safety."
                changed = True
        return changed

    def _prune_old_handovers_locked(self, data: dict[str, Any], max_keep: int = 50) -> None:
        handovers = data["handovers"]
        if len(handovers) <= max_keep:
            return
        ordered = sorted(
            handovers.items(),
            key=lambda kv: float(kv[1].get("created_at") or 0),
        )
        for hid, h in ordered[:-max_keep]:
            if h.get("status") != "pending":
                handovers.pop(hid, None)

    def snapshot(self) -> dict[str, Any]:
        with _LOCK:
            data = self._read_locked()
            if self._expire_handovers_locked(data, _now()):
                self._write_locked(data)
            return copy.deepcopy(data)

    def get_device_state(self, serial: str = "") -> dict[str, Any]:
        snap = self.snapshot()
        key = serial.strip() or "__default__"
        devices = snap["devices"]
        entry = devices.get(key)
        if entry is None and key != "__default__":
            entry = devices.get("__default__")
        if entry is None:
            entry = {
                "serial": key,
                "mode": "agent",
                "updated_at": 0.0,
                "updated_by": "system",
                "reason": "",
                "active_handover_id": None,
            }
        active_handover = None
        hid = entry.get("active_handover_id")
        if hid and hid in snap["handovers"]:
            active_handover = snap["handovers"][hid]
        return {
            "device": entry,
            "activeHandover": active_handover,
            "anyPrivate": self.any_private_mode(snap),
            "anyTakeover": self.any_takeover_mode(snap),
        }

    @staticmethod
    def any_private_mode(snap: dict[str, Any]) -> Optional[dict[str, Any]]:
        for entry in (snap.get("devices") or {}).values():
            if entry.get("mode") == "private":
                return entry
        return None

    @staticmethod
    def any_takeover_mode(snap: dict[str, Any]) -> Optional[dict[str, Any]]:
        for entry in (snap.get("devices") or {}).values():
            if entry.get("mode") == "takeover":
                return entry
        return None

    def set_mode(
        self,
        serial: str,
        mode: str,
        *,
        updated_by: str = "human",
        reason: str = "",
        active_handover_id: Optional[str] = None,
        clear_handover: bool = False,
    ) -> dict[str, Any]:
        if mode not in VALID_MODES:
            raise ValueError(f"Invalid mode {mode!r}; expected one of {sorted(VALID_MODES)}")
        key = serial.strip() or "__default__"
        now = _now()
        with _LOCK:
            data = self._read_locked()
            self._expire_handovers_locked(data, now)
            prev = data["devices"].get(key) or {}
            prev_mode = prev.get("mode", "agent")

            # Enforce security boundary: the agent cannot unlock human-held private/takeover mode.
            if updated_by == "agent" and mode == "agent" and prev_mode in ("private", "takeover"):
                raise PermissionError(
                    f"Agent cannot exit {prev_mode} mode; human confirmation in Hermes Desktop is required."
                )

            next_hid = prev.get("active_handover_id")
            if clear_handover:
                next_hid = None
            elif active_handover_id is not None:
                next_hid = active_handover_id

            entry = {
                "serial": key,
                "mode": mode,
                "updated_at": now,
                "updated_by": updated_by,
                "reason": reason.strip()[:300],
                "active_handover_id": next_hid,
            }
            data["devices"][key] = entry
            self._write_locked(data)
            snap = copy.deepcopy(data)

        _broadcast("state.changed", {"serial": key, "mode": mode, "state": snap})
        return entry

    def request_handover(
        self,
        *,
        serial: str = "",
        session_id: str = "",
        reason: str,
        instructions: str = "",
        mode: str = "private",
        timeout_seconds: int = DEFAULT_HANDOVER_TIMEOUT_S,
    ) -> dict[str, Any]:
        if mode not in VALID_HANDOVER_MODES:
            raise ValueError(f"Handover mode must be 'private' or 'takeover', got {mode!r}")
        clean_reason = reason.strip()
        if not clean_reason:
            raise ValueError("Handover reason must be non-empty")
        timeout = max(MIN_HANDOVER_TIMEOUT_S, min(MAX_HANDOVER_TIMEOUT_S, int(timeout_seconds)))
        key = serial.strip() or "__default__"
        now = _now()
        hid = f"ho_{secrets.token_hex(6)}"

        with _LOCK:
            data = self._read_locked()
            self._expire_handovers_locked(data, now)

            # Supersede any prior pending handover on the same device
            for existing in data["handovers"].values():
                if existing.get("serial") == key and existing.get("status") == "pending":
                    existing["status"] = "cancelled"
                    existing["resolved_at"] = now
                    existing["note"] = "Superseded by a newer handover request."

            handover = {
                "id": hid,
                "serial": key,
                "session_id": session_id.strip(),
                "mode": mode,
                "reason": clean_reason[:300],
                "instructions": instructions.strip()[:1000],
                "status": "pending",
                "created_at": now,
                "expires_at": now + timeout,
                "resolved_at": None,
                "note": "",
            }
            data["handovers"][hid] = handover
            data["devices"][key] = {
                "serial": key,
                "mode": mode,
                "updated_at": now,
                "updated_by": "agent",
                "reason": clean_reason[:300],
                "active_handover_id": hid,
            }
            self._prune_old_handovers_locked(data)
            self._write_locked(data)
            snap = copy.deepcopy(data)

        _broadcast(
            "panel.open",
            {
                "serial": "" if key == "__default__" else key,
                "autoConnect": True,
                "handoverId": hid,
                "mode": mode,
                "reason": clean_reason[:300],
            },
        )
        _broadcast("state.changed", {"serial": key, "mode": mode, "handover": handover, "state": snap})
        return copy.deepcopy(handover)

    def get_handover(self, handover_id: str) -> Optional[dict[str, Any]]:
        snap = self.snapshot()
        return snap["handovers"].get(handover_id.strip())

    def complete_handover(
        self,
        handover_id: str,
        *,
        note: str = "",
        return_to_agent: bool = True,
    ) -> dict[str, Any]:
        """Human confirms handover is complete and optionally returns control to Hermes."""
        hid = handover_id.strip()
        now = _now()
        with _LOCK:
            data = self._read_locked()
            self._expire_handovers_locked(data, now)
            handover = data["handovers"].get(hid)
            if handover is None:
                raise KeyError(f"Unknown handover id: {hid}")
            if handover["status"] not in ("pending", "timed_out"):
                return copy.deepcopy(handover)
            handover["status"] = "completed"
            handover["resolved_at"] = now
            handover["note"] = note.strip()[:500]

            key = handover["serial"]
            next_mode = "agent" if return_to_agent else "takeover"
            data["devices"][key] = {
                "serial": key,
                "mode": next_mode,
                "updated_at": now,
                "updated_by": "human",
                "reason": "Handover completed by user",
                "active_handover_id": None,
            }
            self._write_locked(data)
            snap = copy.deepcopy(data)
            result = copy.deepcopy(handover)

        _broadcast(
            "state.changed",
            {"serial": key, "mode": next_mode, "handover": result, "state": snap},
        )
        return result

    def cancel_handover(
        self,
        handover_id: str,
        *,
        cancelled_by: str = "human",
        note: str = "",
    ) -> dict[str, Any]:
        """Cancel a handover while keeping control SAFELY paused (never auto-returning to agent)."""
        hid = handover_id.strip()
        now = _now()
        with _LOCK:
            data = self._read_locked()
            self._expire_handovers_locked(data, now)
            handover = data["handovers"].get(hid)
            if handover is None:
                raise KeyError(f"Unknown handover id: {hid}")
            if handover["status"] == "pending":
                handover["status"] = "cancelled"
                handover["resolved_at"] = now
                handover["note"] = note.strip()[:500] or f"Cancelled by {cancelled_by}"

            key = handover["serial"]
            prev_mode = (data["devices"].get(key) or {}).get("mode", "takeover")
            # Stay safely out of agent mode (keep private if agent cancelled, else takeover)
            safe_mode = prev_mode if prev_mode in ("private", "takeover") else "takeover"
            if cancelled_by == "human" and prev_mode == "private":
                safe_mode = "takeover"
            data["devices"][key] = {
                "serial": key,
                "mode": safe_mode,
                "updated_at": now,
                "updated_by": cancelled_by,
                "reason": handover["note"],
                "active_handover_id": None,
            }
            self._write_locked(data)
            snap = copy.deepcopy(data)
            result = copy.deepcopy(handover)

        _broadcast(
            "state.changed",
            {"serial": key, "mode": safe_mode, "handover": result, "state": snap},
        )
        return result


DEFAULT_STORE = ControlStateStore()
