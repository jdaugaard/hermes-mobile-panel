"""Hermes Mobile Panel — agent tools, Private Mode enforcement hook, and skill registration.

Security boundary (honest documentation):
- While any device is in ``private`` mode, ``_on_pre_tool_call`` hard-blocks:
  ``phone_exec``, ``terminal``, ``execute_code``, ``vision_analyze``, and ``computer_use``.
- While any device is in ``takeover`` mode, ``_on_pre_tool_call`` blocks ``phone_exec``
  and any ``terminal`` / ``execute_code`` invocation referencing ``adb``, ``scrcpy``,
  or ``phone_harness``.
- The agent CANNOT unlock a human-held ``private`` or ``takeover`` lock through
  ``phone_resume``; only an explicit human action via Hermes Desktop / REST can
  transition control back to ``agent``.
"""

from __future__ import annotations

import importlib.util
import json
import logging
import os
import re
import sys
from pathlib import Path
from typing import Any, Optional

PLUGIN_ID = "hermes-mobile-panel"
_log = logging.getLogger(f"hermes_plugins.{PLUGIN_ID}")

_PLUGIN_DIR = Path(__file__).resolve().parent
_STATE_MOD_NAME = "hermes_mobile_panel_control_state"
_STATE_PATH = _PLUGIN_DIR / "dashboard" / "control_state.py"
_SKILL_PATH = _PLUGIN_DIR / "skills" / PLUGIN_ID / "SKILL.md"

# Tools hard-blocked across the Hermes tool boundary while Private Mode is active.
PRIVATE_MODE_BLOCKED_TOOLS = frozenset({
    "phone_exec",
    "terminal",
    "execute_code",
    "vision_analyze",
    "computer_use",
})

# Pattern blocking indirect ADB/scrcpy access while in Takeover Mode.
_TAKEOVER_SHELL_RE = re.compile(
    r"\b(?:adb|scrcpy|phone[-_]harness|5037|27183|app_process)\b",
    re.IGNORECASE,
)

_FM_END = re.compile(r"\n---\s*(?:\n|$)")


def _load_state_module():
    existing = sys.modules.get(_STATE_MOD_NAME)
    if existing is not None:
        return existing
    spec = importlib.util.spec_from_file_location(_STATE_MOD_NAME, _STATE_PATH)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Unable to load control_state from {_STATE_PATH}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[_STATE_MOD_NAME] = mod
    spec.loader.exec_module(mod)
    return mod


def _store():
    return _load_state_module().DEFAULT_STORE


def _broadcast(event: str, payload: dict[str, Any]) -> None:
    try:
        from hermes_cli.plugin_events import broadcast_plugin_event
        broadcast_plugin_event(PLUGIN_ID, event, payload)
    except Exception:
        pass


def _json_result(payload: dict[str, Any]) -> str:
    return json.dumps(payload, ensure_ascii=False)


# ---------------------------------------------------------------------------
# Enforced pre_tool_call security hook
# ---------------------------------------------------------------------------


def _on_pre_tool_call(
    tool_name: str = "",
    args: Optional[dict[str, Any]] = None,
    task_id: str = "",
    **kwargs,
) -> Optional[dict[str, Any]]:
    """Enforce Private Mode and Takeover Mode across Hermes tools."""
    _ = (task_id, kwargs)
    if not tool_name:
        return None
    try:
        store = _store()
        snap = store.snapshot()
    except Exception as exc:
        _log.warning("Control state check failed: %s", exc)
        return None

    private_dev = store.any_private_mode(snap)
    if private_dev is not None:
        if tool_name in PRIVATE_MODE_BLOCKED_TOOLS:
            reason = private_dev.get("reason") or "human entering sensitive input"
            return {
                "action": "block",
                "message": (
                    f"Blocked '{tool_name}': Android device is locked in Private Mode ({reason}). "
                    "Agent input, screenshots, accessibility reads, and shell/code execution are disabled "
                    "until the user completes or cancels the handover in Hermes Desktop."
                ),
            }
        return None

    takeover_dev = store.any_takeover_mode(snap)
    if takeover_dev is not None:
        if tool_name == "phone_exec":
            return {
                "action": "block",
                "message": (
                    "Blocked 'phone_exec': Android device is currently in human Takeover Mode. "
                    "Wait for the user to return control to Hermes before interacting with the phone."
                ),
            }
        if tool_name in ("terminal", "execute_code"):
            blob = json.dumps(args or {}, ensure_ascii=False)
            if _TAKEOVER_SHELL_RE.search(blob):
                return {
                    "action": "block",
                    "message": (
                        f"Blocked '{tool_name}': Android device is in human Takeover Mode; "
                        "direct ADB/scrcpy/phone-harness access is paused until control is returned."
                    ),
                }
    return None


# ---------------------------------------------------------------------------
# Agent-facing tools
# ---------------------------------------------------------------------------


def phone_view_open(args: dict[str, Any], **kwargs) -> str:
    _ = kwargs
    serial = str((args or {}).get("serial") or "").strip()
    reason = str((args or {}).get("reason") or "").strip()
    _broadcast(
        "panel.open",
        {
            "serial": serial,
            "autoConnect": True,
            "reason": reason[:300],
        },
    )
    return _json_result({
        "ok": True,
        "action": "panel.open",
        "serial": serial or "auto",
        "message": "Requested Hermes Desktop to open and connect the Mobile Panel.",
    })


def phone_view_close(args: dict[str, Any], **kwargs) -> str:
    _ = kwargs
    serial = str((args or {}).get("serial") or "").strip()
    _broadcast("panel.close", {"serial": serial})
    return _json_result({
        "ok": True,
        "action": "panel.close",
        "serial": serial or "all",
        "message": "Requested Hermes Desktop to disconnect the Mobile Panel live stream.",
    })


def phone_get_control_state(args: dict[str, Any], **kwargs) -> str:
    _ = kwargs
    serial = str((args or {}).get("serial") or "").strip()
    state = _store().get_device_state(serial)
    return _json_result({"ok": True, **state})


def phone_request_handover(args: dict[str, Any], **kwargs) -> str:
    reason = str((args or {}).get("reason") or "").strip()
    if not reason:
        return _json_result({"ok": False, "error": "'reason' is required"})
    instructions = str((args or {}).get("instructions") or "").strip()
    mode = str((args or {}).get("mode") or "private").strip().lower()
    serial = str((args or {}).get("serial") or "").strip()
    timeout_s = int((args or {}).get("timeout_seconds") or 300)
    session_id = str(
        kwargs.get("session_id")
        or os.environ.get("HERMES_UI_SESSION_ID")
        or os.environ.get("HERMES_SESSION_ID")
        or ""
    ).strip()

    try:
        handover = _store().request_handover(
            serial=serial,
            session_id=session_id,
            reason=reason,
            instructions=instructions,
            mode=mode,
            timeout_seconds=timeout_s,
        )
    except ValueError as exc:
        return _json_result({"ok": False, "error": str(exc)})

    directive = f'::hermes-mobile-panel-handover{{id="{handover["id"]}"}}'
    return _json_result({
        "ok": True,
        "handover": handover,
        "directive": directive,
        "next_step": (
            f"Emit `{directive}` alone on its own paragraph in your reply and end your turn. "
            f"Device control is now locked in '{handover['mode']}' mode until the user confirms."
        ),
    })


def phone_cancel_handover(args: dict[str, Any], **kwargs) -> str:
    _ = kwargs
    handover_id = str((args or {}).get("handover_id") or "").strip()
    serial = str((args or {}).get("serial") or "").strip()
    note = str((args or {}).get("note") or "").strip()
    store = _store()

    if not handover_id:
        dev_state = store.get_device_state(serial)
        active = dev_state.get("activeHandover")
        if not active:
            return _json_result({"ok": False, "error": "No active handover found to cancel."})
        handover_id = str(active["id"])

    try:
        cancelled = store.cancel_handover(handover_id, cancelled_by="agent", note=note)
    except KeyError as exc:
        return _json_result({"ok": False, "error": str(exc)})

    return _json_result({
        "ok": True,
        "handover": cancelled,
        "message": (
            "Handover marked cancelled. Control remains safely paused until the user "
            "explicitly returns control to Hermes in the Mobile Panel."
        ),
    })


def phone_resume(args: dict[str, Any], **kwargs) -> str:
    _ = kwargs
    serial = str((args or {}).get("serial") or "").strip()
    state = _store().get_device_state(serial)
    mode = state["device"]["mode"]
    if mode != "agent":
        return _json_result({
            "ok": False,
            "mode": mode,
            "activeHandover": state.get("activeHandover"),
            "error": (
                f"Cannot resume: device is still in '{mode}' mode. Only the user can "
                "release Private/Takeover mode from Hermes Desktop."
            ),
        })
    return _json_result({
        "ok": True,
        "mode": "agent",
        "message": "Control is in agent mode; safe to continue operating the device.",
    })


# ---------------------------------------------------------------------------
# Tool schemas & registration
# ---------------------------------------------------------------------------

_TOOL_DEFS = [
    (
        "phone_view_open",
        {
            "name": "phone_view_open",
            "description": "Open and focus the live Android Mobile Panel in Hermes Desktop so the user can watch or interact with the device.",
            "parameters": {
                "type": "object",
                "properties": {
                    "serial": {"type": "string", "description": "Optional Android device serial."},
                    "reason": {"type": "string", "description": "Optional short note explaining why the panel is being opened."},
                },
            },
        },
        phone_view_open,
    ),
    (
        "phone_view_close",
        {
            "name": "phone_view_close",
            "description": "Disconnect/close the active Android live stream in Hermes Desktop's Mobile Panel.",
            "parameters": {
                "type": "object",
                "properties": {
                    "serial": {"type": "string", "description": "Optional Android device serial."},
                },
            },
        },
        phone_view_close,
    ),
    (
        "phone_get_control_state",
        {
            "name": "phone_get_control_state",
            "description": "Check the Android device's current control mode (agent, takeover, or private) and any active human handover request.",
            "parameters": {
                "type": "object",
                "properties": {
                    "serial": {"type": "string", "description": "Optional Android device serial."},
                },
            },
        },
        phone_get_control_state,
    ),
    (
        "phone_request_handover",
        {
            "name": "phone_request_handover",
            "description": (
                "Pause agent interaction, open the live Android Mobile Panel, lock the device into Private Mode "
                "(default for logins, passwords, 2FA, or payments) or Takeover Mode, and return an interactive "
                "transcript directive (`::hermes-mobile-panel-handover{id=\"...\"}`) to emit in chat."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "reason": {
                        "type": "string",
                        "description": "Short human-readable explanation of what input is needed (e.g. 'Sign in to your account').",
                    },
                    "instructions": {
                        "type": "string",
                        "description": "Optional step-by-step guidance for the user.",
                    },
                    "mode": {
                        "type": "string",
                        "enum": ["private", "takeover"],
                        "default": "private",
                        "description": "'private' for credentials/2FA/sensitive screens (strict lockout); 'takeover' for general manual control.",
                    },
                    "serial": {"type": "string", "description": "Optional Android device serial."},
                    "timeout_seconds": {
                        "type": "integer",
                        "default": 300,
                        "description": "Handover expiration in seconds (30-3600). Timeout keeps control safely paused.",
                    },
                },
                "required": ["reason"],
            },
        },
        phone_request_handover,
    ),
    (
        "phone_cancel_handover",
        {
            "name": "phone_cancel_handover",
            "description": "Cancel a pending handover request. Control stays safely paused until the user explicitly returns it.",
            "parameters": {
                "type": "object",
                "properties": {
                    "handover_id": {"type": "string", "description": "Handover ID to cancel (defaults to active handover)."},
                    "serial": {"type": "string", "description": "Optional Android device serial."},
                    "note": {"type": "string", "description": "Optional cancellation note."},
                },
            },
        },
        phone_cancel_handover,
    ),
    (
        "phone_resume",
        {
            "name": "phone_resume",
            "description": "Verify that the user has returned control to agent mode before resuming automated device actions.",
            "parameters": {
                "type": "object",
                "properties": {
                    "serial": {"type": "string", "description": "Optional Android device serial."},
                },
            },
        },
        phone_resume,
    ),
]


def _parse_frontmatter(text: str) -> dict[str, str]:
    text = text.lstrip("\ufeff")
    if not text.startswith("---"):
        return {}
    end = _FM_END.search(text[3:])
    if not end:
        return {}
    data: dict[str, str] = {}
    for line in text[3:end.start() + 3].splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or ":" not in stripped:
            continue
        key, value = stripped.split(":", 1)
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        data[key.strip()] = value
    return data


def register(ctx) -> None:
    """Register Mobile Panel agent tools, Private Mode enforcement hook, and skill."""
    for name, schema, handler in _TOOL_DEFS:
        ctx.register_tool(
            name=name,
            toolset=PLUGIN_ID,
            schema=schema,
            handler=handler,
            emoji="📱",
        )
    ctx.register_hook("pre_tool_call", _on_pre_tool_call)
    if _SKILL_PATH.is_file():
        try:
            fm = _parse_frontmatter(_SKILL_PATH.read_text(encoding="utf-8"))
            try:
                ctx.register_skill(PLUGIN_ID, _SKILL_PATH, description=fm.get("description", ""), frontmatter=fm)
            except TypeError:
                ctx.register_skill(PLUGIN_ID, _SKILL_PATH, description=fm.get("description", ""))
        except Exception as exc:
            _log.warning("Could not register %s skill: %s", PLUGIN_ID, exc)
