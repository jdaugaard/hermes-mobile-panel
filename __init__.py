"""Hermes Mobile Panel — agent tools, Private Mode enforcement hook, and skill registration.

Security boundary (honest documentation):
- Always blocked by ``_on_pre_tool_call``: ``write_file`` and ``patch`` (find-and-replace,
  V4A Update/Add/Delete/Move/Copy including optional whitespace after ``***``, and
  unified/git diff headers) targeting this plugin's own state/lock directory
  (``plugin-data/hermes-mobile-panel/``).
- While any device is in ``private`` mode — or if the control lock file is
  unreadable, corrupt, schema-invalid, or missing unexpectedly (fail-closed) —
  ``_on_pre_tool_call`` hard-blocks: ``phone_exec``, ``terminal``,
  ``execute_code``, ``process_manage``, ``browser_exec``, ``vision_analyze``,
  and ``computer_use`` (in addition to state-file writes).
- While any device is in ``takeover`` mode (including after a Private Mode
  handover times out), ``_on_pre_tool_call`` blocks ``phone_exec`` and any
  ``terminal`` / ``execute_code`` / ``process_manage`` / ``browser_exec``
  invocation referencing ``adb``, ``scrcpy``, ``phone_harness``, ports
  ``5037``/``27183``, ``app_process``, or this plugin's state/lock files.
- ``phone_request_handover`` refuses when no interactive Hermes Desktop/Webapp
  client can respond (e.g. cron/scheduled runs, messaging chats, CLI/TUI, or
  detached sessions), when no authorized Android device is connected via ADB,
  or when the request would weaken an active Private Mode lock or shorten its
  expiry.
- Handover events are scoped strictly to the owning session's viewers via
  ``emit_plugin_session_event``.
- The agent CANNOT unlock a human-held ``private`` or ``takeover`` lock through
  ``phone_resume``; calling ``phone_get_control_state`` or ``phone_resume``
  without a serial reports any outstanding locked device.
"""

from __future__ import annotations

import importlib.util
import json
import logging
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any, Optional

PLUGIN_ID = "hermes-mobile-panel"
_log = logging.getLogger(f"hermes_plugins.{PLUGIN_ID}")

_PLUGIN_DIR = Path(__file__).resolve().parent
_STATE_MOD_NAME = "hermes_mobile_panel_control_state"
_STATE_PATH = _PLUGIN_DIR / "dashboard" / "control_state.py"
_BRIDGE_MOD_NAME = "hermes_mobile_panel_scrcpy_bridge"
_BRIDGE_PATH = _PLUGIN_DIR / "dashboard" / "scrcpy_bridge.py"
_SKILL_PATH = _PLUGIN_DIR / "skills" / PLUGIN_ID / "SKILL.md"

# Tools hard-blocked across the Hermes tool boundary while Private Mode is active
# (and when the control lock file is unreadable/corrupt/missing unexpectedly — fail-closed).
PRIVATE_MODE_BLOCKED_TOOLS = frozenset({
    "phone_exec",
    "terminal",
    "execute_code",
    "process_manage",
    "browser_exec",
    "vision_analyze",
    "computer_use",
})

# File-mutating tools checked for writes to this plugin's own state/lock files.
_STATE_WRITE_TOOLS = frozenset({
    "write_file",
    "patch",
})

# Shell/code/process/Python-exec tools filtered during Takeover Mode.
_TAKEOVER_SHELL_TOOLS = frozenset({
    "terminal",
    "execute_code",
    "process_manage",
    "browser_exec",
})

# Pattern blocking indirect ADB/scrcpy access while in Takeover Mode.
_TAKEOVER_SHELL_RE = re.compile(
    r"\b(?:adb|scrcpy|phone[-_]harness|5037|27183|app_process)\b",
    re.IGNORECASE,
)

# Pattern catching shell/code references to this plugin's state files.
_STATE_SHELL_RE = re.compile(
    r"plugin-data[/\\]+hermes-mobile-panel|"
    r"hermes-mobile-panel[/\\]+(?:\.)?(?:lock|handovers|state)\.json",
    re.IGNORECASE,
)

# All supported V4A + unified/git diff header patterns for `patch`.
# Mirrors tools/builtin/files/v4a.py leniency (`***` followed by zero or more spaces, CRLF-tolerant).
_V4A_SINGLE_RE = re.compile(
    r"^\*\*\*\s*(?:Update|Add|Delete)\s+File:\s*(.+?)\s*$",
    re.MULTILINE | re.IGNORECASE,
)
_V4A_MOVE_RE = re.compile(
    r"^\*\*\*\s*(?:Move|Copy)\s+File:\s*(.+?)\s*->\s*(.+?)\s*$",
    re.MULTILINE | re.IGNORECASE,
)
_V4A_MOVE_TO_RE = re.compile(
    r"^\*\*\*\s*Move\s+to:\s*(.+?)\s*$",
    re.MULTILINE | re.IGNORECASE,
)
_UNIFIED_HEADER_RE = re.compile(
    r"^(?:\+\+\+|---)\s+(?:[ab]/)?(.+?)(?:\t.*)?\s*$",
    re.MULTILINE,
)
_GIT_DIFF_RE = re.compile(
    r"^diff\s+--git\s+(?:a/)?(.+?)\s+(?:b/)?(.+?)\s*$",
    re.MULTILINE,
)
_GIT_RENAME_RE = re.compile(
    r"^(?:rename|copy)\s+(?:from|to)\s+(.+?)\s*$",
    re.MULTILINE,
)

_INTERACTIVE_PLATFORMS = frozenset({"local", "desktop", "gui", "webapp", "web"})
_INTERACTIVE_SOURCES = frozenset({"gui", "desktop", "webapp"})
_INTERACTIVE_CLIENT_KINDS = frozenset({"desktop", "webapp"})
_INTERACTIVE_CLIENT_NAMES = frozenset({"hermes-desktop", "hermes-webapp"})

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


def _load_bridge_module():
    existing = sys.modules.get(_BRIDGE_MOD_NAME)
    if existing is not None:
        return existing
    spec = importlib.util.spec_from_file_location(_BRIDGE_MOD_NAME, _BRIDGE_PATH)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Unable to load scrcpy_bridge from {_BRIDGE_PATH}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[_BRIDGE_MOD_NAME] = mod
    spec.loader.exec_module(mod)
    return mod


def _store():
    return _load_state_module().DEFAULT_STORE


def _resolve_current_session_id(kwargs: Optional[dict[str, Any]] = None) -> str:
    kw = kwargs or {}
    platform = _session_env("HERMES_SESSION_PLATFORM", "").strip().lower()
    return str(
        (_session_env("HERMES_SESSION_CHAT_ID", "") if platform == "local" else "")
        or kw.get("session_id")
        or _session_env("HERMES_UI_SESSION_ID", "")
        or _session_env("HERMES_SESSION_ID", "")
        or ""
    ).strip()


def _emit_to_current_session_or_broadcast(
    event: str,
    payload: dict[str, Any],
    *,
    session_id: str = "",
    allow_global_fallback: bool = True,
) -> None:
    if session_id:
        try:
            from hermes_cli.plugin_events import emit_plugin_session_event
            emit_plugin_session_event(PLUGIN_ID, session_id, event, payload)
            return
        except Exception:
            if not allow_global_fallback:
                return
    if not allow_global_fallback:
        return
    try:
        from hermes_cli.plugin_events import broadcast_plugin_event
        broadcast_plugin_event(PLUGIN_ID, event, payload)
    except Exception:
        pass


def _json_result(payload: dict[str, Any]) -> str:
    return json.dumps(payload, ensure_ascii=False)


# ---------------------------------------------------------------------------
# State-file protection helpers
# ---------------------------------------------------------------------------


def _protected_paths_safe(store: Any = None) -> tuple[tuple[Path, ...], tuple[Path, ...]]:
    if store is not None and hasattr(store, "protected_paths"):
        try:
            return store.protected_paths()
        except Exception:
            pass
    base = Path(os.environ.get("HERMES_HOME", Path.home() / ".hermes")).expanduser().resolve()
    data_dir = base / "plugin-data" / PLUGIN_ID
    return (
        (data_dir,),
        (
            data_dir / "lock.json",
            data_dir / ".lock.json.lock",
            data_dir / "handovers.json",
            data_dir / ".handovers.json.lock",
            data_dir / "state.json",
        ),
    )


def _agent_base_dirs() -> tuple[Path, ...]:
    bases: list[Path] = []
    try:
        from agent.runtime_cwd import resolve_agent_cwd
        resolved = resolve_agent_cwd()
        if resolved:
            bases.append(Path(resolved))
    except Exception:
        pass
    try:
        bases.append(Path.cwd())
    except OSError:
        pass
    return tuple(bases)


def _clean_patch_path(raw: str) -> str:
    cleaned = raw.strip().strip('"').strip("'")
    if cleaned.startswith(("a/", "b/")) and len(cleaned) > 2:
        # Preserve original alongside stripped in caller when needed
        return cleaned
    return cleaned


def _extract_file_targets(tool_name: str, args: Optional[dict[str, Any]]) -> list[tuple[str, bool]]:
    """Return `(path_str, is_destructive_dir_op)` targets from `write_file`/`patch` args."""
    if not isinstance(args, dict):
        return []
    targets: list[tuple[str, bool]] = []
    for key in ("path", "file_path", "target_path", "destination", "dest", "old_path", "new_path"):
        val = args.get(key)
        if isinstance(val, str) and val.strip():
            targets.append((val.strip(), False))
    if tool_name == "patch":
        patch_text = args.get("patch")
        if isinstance(patch_text, str) and patch_text:
            normalized = patch_text.replace("\r\n", "\n").replace("\r", "\n")
            for match in _V4A_SINGLE_RE.finditer(normalized):
                raw = match.group(1).strip().strip('"').strip("'")
                is_delete = "delete" in match.group(0).lower()
                if raw and raw != "/dev/null":
                    targets.append((raw, is_delete))
            for match in _V4A_MOVE_RE.finditer(normalized):
                for grp in (match.group(1), match.group(2)):
                    raw = grp.strip().strip('"').strip("'")
                    if raw and raw != "/dev/null":
                        targets.append((raw, True))
            for match in _V4A_MOVE_TO_RE.finditer(normalized):
                raw = match.group(1).strip().strip('"').strip("'")
                if raw and raw != "/dev/null":
                    targets.append((raw, True))
            for match in _UNIFIED_HEADER_RE.finditer(normalized):
                raw = match.group(1).strip().strip('"').strip("'")
                if raw and raw != "/dev/null":
                    targets.append((raw, False))
            for match in _GIT_DIFF_RE.finditer(normalized):
                for grp in (match.group(1), match.group(2)):
                    raw = grp.strip().strip('"').strip("'")
                    if raw and raw != "/dev/null":
                        targets.append((raw, True))
            for match in _GIT_RENAME_RE.finditer(normalized):
                raw = match.group(1).strip().strip('"').strip("'")
                if raw and raw != "/dev/null":
                    targets.append((raw, True))
    return targets


def _path_is_protected(
    raw_path: str,
    protected_dirs: tuple[Path, ...],
    protected_files: tuple[Path, ...],
    *,
    block_ancestors: bool = False,
) -> bool:
    if not raw_path:
        return False
    normalized_str = raw_path.replace("\\", "/")
    parts_lower = [p.lower() for p in Path(normalized_str).parts]
    for idx in range(len(parts_lower) - 1):
        if parts_lower[idx] == "plugin-data" and parts_lower[idx + 1] == PLUGIN_ID:
            return True

    expanded = Path(os.path.expanduser(os.path.expandvars(raw_path)))
    candidates: list[Path] = []
    if expanded.is_absolute():
        candidates.append(expanded)
    else:
        for base in _agent_base_dirs():
            candidates.append(base / expanded)
        if not candidates:
            candidates.append(expanded)

    norm_dirs: set[Path] = set()
    for d in protected_dirs:
        norm_dirs.add(Path(os.path.abspath(d)))
        try:
            norm_dirs.add(d.resolve(strict=False))
        except OSError:
            pass

    norm_files: set[Path] = set()
    for f in protected_files:
        norm_files.add(Path(os.path.abspath(f)))
        try:
            norm_files.add(f.resolve(strict=False))
        except OSError:
            pass

    for cand in candidates:
        variants = [Path(os.path.abspath(cand))]
        try:
            variants.append(cand.resolve(strict=False))
        except OSError:
            pass
        for v in variants:
            if v in norm_files or v in norm_dirs:
                return True
            for d in norm_dirs:
                if d in v.parents:
                    return True
                if block_ancestors and v in d.parents:
                    return True
    return False


def _targets_plugin_state_files(
    tool_name: str,
    args: Optional[dict[str, Any]],
    protected_dirs: tuple[Path, ...],
    protected_files: tuple[Path, ...],
) -> bool:
    if tool_name not in _STATE_WRITE_TOOLS:
        return False
    for target, is_destructive_dir_op in _extract_file_targets(tool_name, args):
        if _path_is_protected(
            target,
            protected_dirs,
            protected_files,
            block_ancestors=is_destructive_dir_op,
        ):
            return True
    return False


def _shell_references_plugin_state(
    blob: str,
    protected_dirs: tuple[Path, ...],
    protected_files: tuple[Path, ...],
) -> bool:
    if _STATE_SHELL_RE.search(blob):
        return True
    norm_blob = blob.replace("\\", "/")
    for p in (*protected_files, *protected_dirs):
        for variant in (str(p), str(p.resolve(strict=False))):
            clean = variant.replace("\\", "/")
            if clean and clean in norm_blob:
                return True
    return False


# ---------------------------------------------------------------------------
# Handover preflight checks (Desktop/Webapp reachability + connected phone)
# ---------------------------------------------------------------------------


def _session_env(name: str, default: str = "") -> str:
    try:
        from gateway.session_context import get_session_env
        return str(get_session_env(name, default) or "")
    except Exception:
        return str(os.environ.get(name, default) or "")


def _check_desktop_can_respond() -> tuple[bool, str]:
    """Verify an interactive Hermes Desktop/Webapp user can actually answer a handover."""
    # 1. Refuse scheduled / cron runs
    try:
        from cron.execution_identity import current_cron_execution
        if current_cron_execution() is not None:
            return (
                False,
                "Cannot request a phone handover during a scheduled cron run: "
                "no interactive Hermes Desktop or Webapp user can respond.",
            )
    except Exception:
        pass
    if _session_env("HERMES_CRON_SESSION", "") == "1":
        return (
            False,
            "Cannot request a phone handover during a scheduled cron run: "
            "no interactive Hermes Desktop or Webapp user can respond.",
        )

    # 2. Check session context via public plugin_session API (fail-closed if unavailable)
    try:
        from hermes_cli.plugin_session import (
            fork_origin,
            in_delegated_child,
            session_source,
            session_viewers,
            turn_client,
            turn_origin,
        )
    except Exception:
        return (
            False,
            "Cannot verify an active Hermes Desktop or Webapp session: "
            "refusing phone handover when no interactive Desktop user can respond.",
        )

    if in_delegated_child():
        return (
            False,
            "Cannot request a phone handover from a delegated subagent child: "
            "return to the parent Desktop session to request human input.",
        )

    origin_fork = fork_origin()
    if origin_fork:
        return (
            False,
            f"Cannot request a phone handover from detached fork '{origin_fork}'.",
        )

    origin = turn_origin()
    if origin:
        return (
            False,
            f"Cannot request a phone handover during an automated '{origin}' turn: "
            "no interactive Desktop user is waiting to respond.",
        )

    platform = _session_env("HERMES_SESSION_PLATFORM", "").strip().lower()
    if platform and platform not in _INTERACTIVE_PLATFORMS:
        return (
            False,
            f"Cannot request a phone handover from '{platform}' chat: "
            "Mobile Panel handovers require an interactive Hermes Desktop or Webapp session.",
        )

    source = (session_source() or "").strip().lower()
    if source and source not in _INTERACTIVE_SOURCES:
        return (
            False,
            f"Cannot request a phone handover from a '{source}' session: "
            "Mobile Panel handovers require Hermes Desktop or Webapp.",
        )

    client = turn_client()
    if isinstance(client, dict):
        kind = str(client.get("kind") or "").strip().lower()
        if kind and kind not in _INTERACTIVE_CLIENT_KINDS:
            return (
                False,
                f"Cannot request a phone handover from a '{kind}' client: "
                "Mobile Panel handovers require Hermes Desktop or Webapp.",
            )

    viewers = session_viewers() or []
    has_desktop_viewer = False
    for viewer in viewers:
        if not isinstance(viewer, dict):
            continue
        v_kind = str(viewer.get("kind") or "").strip().lower()
        v_name = str(viewer.get("name") or "").strip().lower()
        if v_kind in _INTERACTIVE_CLIENT_KINDS or v_name in _INTERACTIVE_CLIENT_NAMES:
            has_desktop_viewer = True
            break
        if not v_kind and source in _INTERACTIVE_SOURCES:
            has_desktop_viewer = True
            break

    if not has_desktop_viewer:
        return (
            False,
            "No Hermes Desktop or Webapp client is currently connected to this session to respond "
            "to a phone handover. Open this conversation in Hermes Desktop or Webapp and retry.",
        )

    return True, ""


def _check_phone_connected(serial: str = "") -> tuple[bool, str]:
    """Verify ADB is available and a ready Android device is connected.

    Returns `(True, resolved_serial)` on success or `(False, error_message)` on failure.
    """
    state_mod = _load_state_module()
    bridge = _load_bridge_module()
    cfg = state_mod.load_plugin_settings()
    adb_path = bridge.find_adb(str(cfg.get("adb_path") or ""))
    if not adb_path:
        return (
            False,
            "adb binary not found on the Hermes host; connect an Android device before requesting a handover.",
        )

    try:
        proc = subprocess.run(
            [adb_path, "devices", "-l"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except Exception as exc:
        return False, f"Failed to check connected Android devices via adb: {exc}"

    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "").strip() or f"adb exited with code {proc.returncode}"
        return False, f"Failed to list Android devices via adb: {err}"

    devices = bridge.parse_adb_devices(proc.stdout or "")
    ready = [d for d in devices if d.state == "device"]
    requested = serial.strip()
    if requested:
        for d in ready:
            if d.serial == requested:
                return True, d.serial
        return (
            False,
            f"Requested Android device '{requested}' is not connected and authorized via ADB.",
        )

    if not ready:
        return (
            False,
            "No authorized Android device is connected via ADB; connect a phone before requesting a handover.",
        )

    default_serial = str(cfg.get("default_serial") or "").strip()
    if default_serial:
        for d in ready:
            if d.serial == default_serial:
                return True, d.serial
    return True, ready[0].serial


# ---------------------------------------------------------------------------
# Enforced pre_tool_call security hook
# ---------------------------------------------------------------------------


def _on_pre_tool_call(
    tool_name: str = "",
    args: Optional[dict[str, Any]] = None,
    task_id: str = "",
    **kwargs,
) -> Optional[dict[str, Any]]:
    """Enforce Private Mode, Takeover Mode, state-file protection, and fail-closed reads."""
    _ = (task_id, kwargs)
    if not tool_name:
        return None

    store = None
    try:
        store = _store()
    except Exception as exc:
        _log.warning("Control state store failed to load (failing closed): %s", exc)
        protected_dirs, protected_files = _protected_paths_safe(None)
        if _targets_plugin_state_files(tool_name, args, protected_dirs, protected_files) or (
            tool_name in PRIVATE_MODE_BLOCKED_TOOLS
        ):
            return {
                "action": "block",
                "message": (
                    f"Blocked '{tool_name}': Hermes Mobile Panel control state could not be loaded "
                    f"({exc}). Failing closed to protect Private Mode."
                ),
            }
        return None

    protected_dirs, protected_files = _protected_paths_safe(store)

    # Always block direct file writes/patches targeting this plugin's own state/lock files.
    if _targets_plugin_state_files(tool_name, args, protected_dirs, protected_files):
        return {
            "action": "block",
            "message": (
                f"Blocked '{tool_name}': Direct modification of Hermes Mobile Panel state/lock files "
                "is prohibited. Only the user can release Private/Takeover mode from Hermes Desktop."
            ),
        }

    # Fail closed if the shared lock file cannot be read, validated, or went missing unexpectedly.
    try:
        lock_snap = store.lock_snapshot()
    except Exception as exc:
        _log.warning("Control state check failed (failing closed): %s", exc)
        if tool_name in PRIVATE_MODE_BLOCKED_TOOLS:
            return {
                "action": "block",
                "message": (
                    f"Blocked '{tool_name}': Hermes Mobile Panel control state could not be read "
                    f"({exc}). Failing closed to protect Private Mode until the lock file is readable."
                ),
            }
        return None

    private_dev = store.any_private_mode(lock_snap)
    if private_dev is not None:
        if tool_name in PRIVATE_MODE_BLOCKED_TOOLS:
            return {
                "action": "block",
                "message": (
                    f"Blocked '{tool_name}': Android device is locked in Private Mode. "
                    "Agent input, screenshots, accessibility reads, background process control, "
                    "browser Python execution, and shell/code execution are disabled until the user "
                    "completes or cancels the handover in Hermes Desktop (or the handover times out)."
                ),
            }
        return None

    takeover_dev = store.any_takeover_mode(lock_snap)
    if takeover_dev is not None:
        if tool_name == "phone_exec":
            return {
                "action": "block",
                "message": (
                    "Blocked 'phone_exec': Android device is currently in human Takeover Mode. "
                    "Wait for the user to return control to Hermes before interacting with the phone."
                ),
            }
        if tool_name in _TAKEOVER_SHELL_TOOLS:
            blob = json.dumps(args or {}, ensure_ascii=False)
            if _TAKEOVER_SHELL_RE.search(blob) or _shell_references_plugin_state(
                blob, protected_dirs, protected_files
            ):
                return {
                    "action": "block",
                    "message": (
                        f"Blocked '{tool_name}': Android device is in human Takeover Mode; "
                        "direct ADB/scrcpy/phone-harness access and state-file changes are paused "
                        "until control is returned."
                    ),
                }
    return None


# ---------------------------------------------------------------------------
# Agent-facing tools
# ---------------------------------------------------------------------------


def phone_view_open(args: dict[str, Any], **kwargs) -> str:
    serial = str((args or {}).get("serial") or "").strip()
    reason = str((args or {}).get("reason") or "").strip()
    sid = _resolve_current_session_id(kwargs)
    _emit_to_current_session_or_broadcast(
        "panel.open",
        {
            "serial": serial,
            "autoConnect": True,
            "reason": reason[:300],
        },
        session_id=sid,
        allow_global_fallback=not bool(reason),
    )
    return _json_result({
        "ok": True,
        "action": "panel.open",
        "serial": serial or "auto",
        "message": "Requested Hermes Desktop to open and connect the Mobile Panel.",
    })


def phone_view_close(args: dict[str, Any], **kwargs) -> str:
    serial = str((args or {}).get("serial") or "").strip()
    sid = _resolve_current_session_id(kwargs)
    _emit_to_current_session_or_broadcast(
        "panel.close",
        {"serial": serial},
        session_id=sid,
        allow_global_fallback=True,
    )
    return _json_result({
        "ok": True,
        "action": "panel.close",
        "serial": serial or "all",
        "message": "Requested Hermes Desktop to disconnect the Mobile Panel live stream.",
    })


def phone_get_control_state(args: dict[str, Any], **kwargs) -> str:
    _ = kwargs
    serial = str((args or {}).get("serial") or "").strip()
    try:
        state = _store().get_device_state(serial)
    except Exception as exc:
        return _json_result({"ok": False, "error": str(exc)})
    return _json_result({"ok": True, **state})


def phone_request_handover(args: dict[str, Any], **kwargs) -> str:
    reason = str((args or {}).get("reason") or "").strip()
    if not reason:
        return _json_result({"ok": False, "error": "'reason' is required"})
    instructions = str((args or {}).get("instructions") or "").strip()
    mode = str((args or {}).get("mode") or "private").strip().lower()
    if mode not in ("private", "takeover"):
        return _json_result({"ok": False, "error": f"Handover mode must be 'private' or 'takeover', got {mode!r}"})
    serial = str((args or {}).get("serial") or "").strip()
    timeout_s = int((args or {}).get("timeout_seconds") or 300)

    desktop_ok, desktop_err = _check_desktop_can_respond()
    if not desktop_ok:
        return _json_result({"ok": False, "error": desktop_err})

    phone_ok, phone_or_err = _check_phone_connected(serial)
    if not phone_ok:
        return _json_result({"ok": False, "error": phone_or_err})
    resolved_serial = phone_or_err

    session_id = _resolve_current_session_id(kwargs)

    try:
        handover = _store().request_handover(
            serial=resolved_serial,
            session_id=session_id,
            reason=reason,
            instructions=instructions,
            mode=mode,
            timeout_seconds=timeout_s,
        )
    except (PermissionError, ValueError, RuntimeError) as exc:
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

    try:
        if not handover_id:
            dev_state = store.get_device_state(serial)
            active = dev_state.get("activeHandover")
            if not active:
                return _json_result({"ok": False, "error": "No active handover found to cancel."})
            handover_id = str(active["id"])

        cancelled = store.cancel_handover(handover_id, cancelled_by="agent", note=note)
    except (KeyError, RuntimeError) as exc:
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
    try:
        state = _store().get_device_state(serial)
    except Exception as exc:
        return _json_result({"ok": False, "error": str(exc)})
    mode = state["device"]["mode"]
    locked = state.get("lockedDevices") or []
    any_private = state.get("anyPrivate")

    # Refuse resume if the target device is locked, if any device is in global Private Mode,
    # or if no serial was specified and any device holds an outstanding lock.
    if mode != "agent" or any_private is not None or (not serial and locked):
        blocking = any_private or (state["device"] if mode != "agent" else locked[0])
        blocking_mode = blocking["mode"]
        blocking_serial = blocking["serial"]
        return _json_result({
            "ok": False,
            "mode": blocking_mode,
            "serial": blocking_serial,
            "activeHandover": state.get("activeHandover"),
            "lockedDevices": locked,
            "error": (
                f"Cannot resume: device '{blocking_serial}' is still in '{blocking_mode}' mode. "
                "Only the user can release Private/Takeover mode from Hermes Desktop."
            ),
        })
    return _json_result({
        "ok": True,
        "mode": "agent",
        "lockedDevices": [],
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
            "description": "Check the Android device's current control mode (agent, takeover, or private), any outstanding locked devices, and any active human handover request.",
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
                "transcript directive (`::hermes-mobile-panel-handover{id=\"...\"}`) to emit in chat. "
                "Requires an interactive Hermes Desktop/Webapp session and a connected Android device."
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
                        "description": "Handover expiration in seconds (30-3600). On timeout, general tools release while phone control remains paused.",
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
