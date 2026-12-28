"""Shared device control-mode lock and profile-scoped human-handover state.

Storage split (multi-profile isolation):
- Shared device lock (`<HERMES_ROOT>/plugin-data/hermes-mobile-panel/lock.json`):
  holds ONLY minimal device lock state (`serial`, `mode`, `updated_at`,
  `updated_by`, `private_expires_at`). No handover reasons, instructions,
  session IDs, or profile details are ever written here.
- Profile-scoped handovers (`<ACTIVE_HERMES_HOME>/plugin-data/hermes-mobile-panel/handovers.json`):
  holds handover reasons, instructions, session IDs, notes, and active handover
  IDs strictly inside the active profile.

Concurrency, event scoping & fail-closed invariants:
- Every read and read-modify-write acquires a cross-thread and cross-process
  file lock (sibling `.lock` file using `fcntl.flock` / `msvcrt.locking`) so
  agent-side (`__init__.py`), dashboard (`dashboard/plugin_api.py`), and any
  other worker processes cannot overwrite each other's updates.
- Corrupt, unreadable, schema-invalid, or unexpectedly missing lock files raise
  `ControlStateError` instead of silently falling back to `"agent"` mode, so
  callers fail closed.
- Modes are strictly one of: `"agent"`, `"takeover"`, `"private"`.
- Expiration of an agent-initiated `"private"` handover downgrades the device
  lock from `"private"` to `"takeover"` — releasing general tools while keeping
  phone control paused. Control NEVER automatically returns to `"agent"`.
- New agent handover requests cannot weaken an active `"private"` lock or
  shorten its expiry (including replacing an indefinite human Private Mode lock
  with a timed handover).
- Only an explicit human action (Desktop/Webapp UI / authenticated REST) may
  transition a device out of `"private"` or `"takeover"` back to `"agent"`.
- Handover events carrying reasons/instructions/handovers are emitted strictly
  to the owning session's viewers (`emit_plugin_session_event`), never globally.
"""

from __future__ import annotations

import copy
import json
import logging
import os
import secrets
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator, Optional

PLUGIN_ID = "hermes-mobile-panel"
VALID_MODES = frozenset({"agent", "takeover", "private"})
VALID_HANDOVER_MODES = frozenset({"takeover", "private"})
_MODE_PRIORITY = {"agent": 0, "takeover": 1, "private": 2}
DEFAULT_HANDOVER_TIMEOUT_S = 300
MIN_HANDOVER_TIMEOUT_S = 30
MAX_HANDOVER_TIMEOUT_S = 3600

DEFAULT_PLUGIN_SETTINGS: dict[str, Any] = {
    "adb_path": "",
    "default_serial": "",
    "scrcpy_server_path": "",
    "max_size": 1280,
    "max_fps": 30,
    "video_bit_rate": 4_000_000,
    "power_on": True,
    "power_off_on_close": False,
    "turn_screen_off": False,
}

_log = logging.getLogger(f"hermes_plugins.{PLUGIN_ID}.state")

_THREAD_LOCKS: dict[str, threading.RLock] = {}
_THREAD_LOCKS_GUARD = threading.Lock()
_HELD_LOCKS = threading.local()


class ControlStateError(RuntimeError):
    """Raised when a control-state or handover file is missing unexpectedly, unreadable, or invalid."""


def default_hermes_root() -> Path:
    """Shared Hermes root across profiles (for minimal device-mode locks)."""
    try:
        from hermes_constants import get_default_hermes_root
        return Path(get_default_hermes_root()).expanduser().resolve()
    except Exception:
        return Path(os.environ.get("HERMES_HOME", Path.home() / ".hermes")).expanduser().resolve()


def active_hermes_home() -> Path:
    """Active profile's Hermes home (for profile-scoped handover details & config)."""
    try:
        from hermes_constants import get_hermes_home
        return Path(get_hermes_home()).expanduser().resolve()
    except Exception:
        return Path(os.environ.get("HERMES_HOME", Path.home() / ".hermes")).expanduser().resolve()


def default_lock_path() -> Path:
    return default_hermes_root() / "plugin-data" / PLUGIN_ID / "lock.json"


def default_handovers_path() -> Path:
    return active_hermes_home() / "plugin-data" / PLUGIN_ID / "handovers.json"


def default_state_path() -> Path:
    """Backward-compatible alias for the shared lock path."""
    return default_lock_path()


def load_plugin_settings() -> dict[str, Any]:
    """Read plugin settings from Hermes config.

    Precedence (highest wins):
      1. `plugins.entries.hermes-mobile-panel.settings` (current Hermes Settings UI / CLI path)
      2. `plugins.entries.hermes-mobile-panel.config` (legacy entry subtree)
      3. `plugins.config.hermes-mobile-panel` (legacy global subtree)
      4. `DEFAULT_PLUGIN_SETTINGS`
    """
    settings = dict(DEFAULT_PLUGIN_SETTINGS)
    cfg: Any = None
    try:
        from hermes_cli import config as config_mod
        reader = getattr(config_mod, "load_config_readonly", None) or getattr(config_mod, "load_config", None)
        if callable(reader):
            cfg = reader()
    except Exception:
        cfg = None

    if not isinstance(cfg, dict):
        return settings

    plugins_cfg = cfg.get("plugins")
    if not isinstance(plugins_cfg, dict):
        return settings

    # Legacy fallbacks first
    legacy_global = (plugins_cfg.get("config") or {}).get(PLUGIN_ID) if isinstance(plugins_cfg.get("config"), dict) else None
    if isinstance(legacy_global, dict):
        settings.update({k: v for k, v in legacy_global.items() if v is not None})

    entries = plugins_cfg.get("entries")
    entry = entries.get(PLUGIN_ID) if isinstance(entries, dict) else None
    if isinstance(entry, dict):
        legacy_entry = entry.get("config")
        if isinstance(legacy_entry, dict):
            settings.update({k: v for k, v in legacy_entry.items() if v is not None})
        saved_settings = entry.get("settings")
        if isinstance(saved_settings, dict):
            settings.update({k: v for k, v in saved_settings.items() if v is not None})

    return settings


def _lock_sentinel_path(path: Path) -> Path:
    return path.with_name(f".{path.name}.lock")


@contextmanager
def _file_lock(path: Path) -> Iterator[None]:
    """Serialize access to `path` across threads, separate module loads, and processes.

    Uses a sibling `.lock` file so atomic `os.replace()` on `path` never changes
    the locked inode. Re-entrant on the same thread; mutually exclusive across
    different threads (even across separate `importlib` module copies) and processes.
    """
    lock_path = _lock_sentinel_path(path)
    lock_key = str(lock_path.resolve(strict=False))

    held: dict[str, int] = getattr(_HELD_LOCKS, "counts", None)
    if held is None:
        held = {}
        _HELD_LOCKS.counts = held

    if held.get(lock_key, 0) > 0:
        held[lock_key] += 1
        try:
            yield
        finally:
            held[lock_key] -= 1
            if held[lock_key] <= 0:
                held.pop(lock_key, None)
        return

    with _THREAD_LOCKS_GUARD:
        tlock = _THREAD_LOCKS.setdefault(lock_key, threading.RLock())

    with tlock:
        try:
            lock_path.parent.mkdir(parents=True, exist_ok=True)
            handle = open(lock_path, "a+b")
        except OSError as exc:
            raise ControlStateError(f"Unable to open state lock file {lock_path}: {exc}") from exc

        try:
            if os.name == "nt":  # pragma: no cover - Windows locking path
                import msvcrt
                if handle.seek(0, os.SEEK_END) == 0:
                    handle.write(b"\0")
                    handle.flush()
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
            else:
                import fcntl
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        except OSError as exc:
            handle.close()
            raise ControlStateError(f"Unable to acquire state file lock {lock_path}: {exc}") from exc

        held[lock_key] = 1
        try:
            yield
        finally:
            held.pop(lock_key, None)
            try:
                if os.name == "nt":  # pragma: no cover - Windows locking path
                    import msvcrt
                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            finally:
                handle.close()


def _empty_lock_state() -> dict[str, Any]:
    return {
        "version": 2,
        "devices": {},
    }


def _empty_handovers_state() -> dict[str, Any]:
    return {
        "version": 2,
        "devices": {},
        "handovers": {},
    }


def _now() -> float:
    return time.time()


def _emit_session_event(session_id: str, event: str, payload: dict[str, Any]) -> bool:
    """Emit a plugin event strictly to the viewers of `session_id`."""
    sid = (session_id or "").strip()
    if not sid:
        return False
    try:
        from hermes_cli.plugin_events import emit_plugin_session_event
        return bool(emit_plugin_session_event(PLUGIN_ID, sid, event, payload))
    except Exception:
        return False


def _broadcast_lock_state(serial: str, mode: str, lock_data: dict[str, Any]) -> None:
    """Emit a profile-neutral lock notification containing ONLY device/mode lock data."""
    try:
        from hermes_cli.plugin_events import broadcast_plugin_event
        broadcast_plugin_event(
            PLUGIN_ID,
            "state.changed",
            {
                "serial": serial,
                "mode": mode,
                "lockState": copy.deepcopy(lock_data),
            },
        )
    except Exception:
        # Outside a running Desktop/serve gateway (CLI, unit tests), broadcasting is a no-op.
        pass


def _read_json_unlocked(path: Path) -> Optional[dict[str, Any]]:
    """Read a JSON object from `path`.

    Returns `None` ONLY when `path` does not exist (`FileNotFoundError`).
    Raises `ControlStateError` on permission errors, I/O errors, corrupt JSON,
    or a non-object JSON root so callers fail closed.
    """
    try:
        with open(path, "r", encoding="utf-8") as fh:
            raw = json.load(fh)
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        raise ControlStateError(f"Failed to read control state file {path}: {exc}") from exc

    if not isinstance(raw, dict):
        raise ControlStateError(f"Invalid control state in {path}: root must be a JSON object")
    return raw


def _write_json_unlocked(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
    try:
        encoded = json.dumps(data, indent=2, sort_keys=True)
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(encoded)
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError:
                pass
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        os.replace(tmp, path)
    finally:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass


def _normalize_lock_entry(serial: str, entry: Any, path: Path) -> dict[str, Any]:
    if not isinstance(entry, dict):
        raise ControlStateError(f"Invalid device lock entry for {serial!r} in {path}")
    if "mode" not in entry:
        raise ControlStateError(f"Missing 'mode' for {serial!r} in {path}")
    mode = entry["mode"]
    if mode not in VALID_MODES:
        raise ControlStateError(f"Invalid mode {mode!r} for {serial!r} in {path}")
    raw_exp = entry.get("private_expires_at")
    if raw_exp is None or raw_exp == "":
        private_expires_at: Optional[float] = None
    else:
        try:
            private_expires_at = float(raw_exp)
        except (TypeError, ValueError) as exc:
            raise ControlStateError(f"Invalid private_expires_at for {serial!r} in {path}") from exc
    try:
        updated_at = float(entry.get("updated_at") or 0.0)
    except (TypeError, ValueError) as exc:
        raise ControlStateError(f"Invalid updated_at for {serial!r} in {path}") from exc
    return {
        "serial": str(entry.get("serial") or serial),
        "mode": mode,
        "updated_at": updated_at,
        "updated_by": str(entry.get("updated_by") or "system"),
        "private_expires_at": private_expires_at,
    }


class ControlStateStore:
    """File-locked, fail-closed control-mode lock and profile-scoped handover registry."""

    def __init__(
        self,
        path: Optional[Path] = None,
        *,
        lock_path: Optional[Path] = None,
        handovers_path: Optional[Path] = None,
    ) -> None:
        self._lock_path_override = lock_path if lock_path is not None else path
        if handovers_path is not None:
            self._handovers_path_override: Optional[Path] = handovers_path
        elif self._lock_path_override is not None:
            self._handovers_path_override = self._lock_path_override.with_name(
                f"{self._lock_path_override.stem}.handovers.json"
            )
        else:
            self._handovers_path_override = None
        self._seen_lock_paths: set[str] = set()

    @property
    def lock_path(self) -> Path:
        return self._lock_path_override if self._lock_path_override is not None else default_lock_path()

    @property
    def handovers_path(self) -> Path:
        if self._handovers_path_override is not None:
            return self._handovers_path_override
        return default_handovers_path()

    @property
    def path(self) -> Path:
        """Primary shared lock path (backward-compatible alias)."""
        return self.lock_path

    def protected_paths(self) -> tuple[tuple[Path, ...], tuple[Path, ...]]:
        """Return `(protected_dirs, protected_files)` owned by this plugin."""
        lp = self.lock_path
        hp = self.handovers_path
        dirs: list[Path] = []
        for d in (lp.parent, hp.parent, default_lock_path().parent, default_handovers_path().parent):
            if d not in dirs:
                dirs.append(d)
        files: list[Path] = []
        for f in (
            lp,
            _lock_sentinel_path(lp),
            hp,
            _lock_sentinel_path(hp),
            lp.parent / "state.json",
            hp.parent / "state.json",
        ):
            if f not in files:
                files.append(f)
        return tuple(dirs), tuple(files)

    def _lock_expected_to_exist(self, lp: Path) -> bool:
        """Return True if prior state indicates `lock.json` should exist on disk."""
        key = str(lp.resolve(strict=False))
        if key in self._seen_lock_paths:
            return True
        try:
            if _lock_sentinel_path(lp).exists():
                return True
        except OSError:
            return True
        try:
            if self.handovers_path.exists():
                return True
        except OSError:
            return True
        return False

    def _mark_lock_seen(self, lp: Path) -> None:
        self._seen_lock_paths.add(str(lp.resolve(strict=False)))

    @contextmanager
    def _lock_both(self) -> Iterator[None]:
        """Acquire shared lock first, then profile handovers lock (fixed global ordering)."""
        lp = self.lock_path
        hp = self.handovers_path
        with _file_lock(lp):
            if hp.resolve(strict=False) == lp.resolve(strict=False):
                yield
            else:
                with _file_lock(hp):
                    yield

    def _read_lock_unlocked(self, *, require_if_expected: bool = True) -> dict[str, Any]:
        p = self.lock_path
        raw = _read_json_unlocked(p)
        if raw is None:
            if require_if_expected:
                raise ControlStateError(
                    f"Control lock file {p} is missing; failing closed until restored or initialized."
                )
            return _empty_lock_state()
        self._mark_lock_seen(p)
        if "devices" not in raw:
            raise ControlStateError(f"Missing 'devices' map in {p}: expected JSON object")
        raw_devices = raw["devices"]
        if not isinstance(raw_devices, dict):
            raise ControlStateError(f"Invalid 'devices' map in {p}: expected JSON object")
        devices = {
            str(serial): _normalize_lock_entry(str(serial), entry, p)
            for serial, entry in raw_devices.items()
        }
        return {
            "version": 2,
            "devices": devices,
        }

    def _read_handovers_unlocked(self) -> dict[str, Any]:
        p = self.handovers_path
        raw = _read_json_unlocked(p)
        if raw is None:
            return _empty_handovers_state()
        raw_devices = raw.get("devices")
        if raw_devices is None:
            raw_devices = {}
        if not isinstance(raw_devices, dict):
            raise ControlStateError(f"Invalid 'devices' map in {p}: expected JSON object")
        raw_handovers = raw.get("handovers")
        if raw_handovers is None:
            raw_handovers = {}
        if not isinstance(raw_handovers, dict):
            raise ControlStateError(f"Invalid 'handovers' map in {p}: expected JSON object")
        devices: dict[str, dict[str, Any]] = {}
        for serial, meta in raw_devices.items():
            if not isinstance(meta, dict):
                raise ControlStateError(f"Invalid profile device metadata for {serial!r} in {p}")
            devices[str(serial)] = {
                "reason": str(meta.get("reason") or "")[:300],
                "active_handover_id": meta.get("active_handover_id"),
            }
        handovers: dict[str, dict[str, Any]] = {}
        for hid, h in raw_handovers.items():
            if not isinstance(h, dict):
                raise ControlStateError(f"Invalid handover entry {hid!r} in {p}")
            handovers[str(hid)] = dict(h)
        return {
            "version": 2,
            "devices": devices,
            "handovers": handovers,
        }

    def _write_lock_unlocked(self, lock_data: dict[str, Any]) -> None:
        # Strictly strip to minimal lock fields so profile reasons/instructions never land in lock.json.
        sanitized = {
            "version": 2,
            "devices": {
                serial: {
                    "serial": str(entry.get("serial") or serial),
                    "mode": entry["mode"],
                    "updated_at": float(entry.get("updated_at") or 0.0),
                    "updated_by": str(entry.get("updated_by") or "system"),
                    "private_expires_at": entry.get("private_expires_at"),
                }
                for serial, entry in (lock_data.get("devices") or {}).items()
            },
        }
        _write_json_unlocked(self.lock_path, sanitized)
        self._mark_lock_seen(self.lock_path)

    def _write_handovers_unlocked(self, profile_data: dict[str, Any]) -> None:
        _write_json_unlocked(self.handovers_path, profile_data)

    @staticmethod
    def _expire_locks_unlocked(lock_data: dict[str, Any], now: float) -> bool:
        """Downgrade expired agent-initiated Private Mode locks to Takeover Mode.

        This releases general tools (`terminal`, `execute_code`, `process_manage`,
        `browser_exec`, `vision_analyze`, `computer_use`) while keeping phone
        control paused. Control NEVER automatically returns to `"agent"`.
        """
        changed = False
        for entry in lock_data["devices"].values():
            exp = entry.get("private_expires_at")
            if entry.get("mode") == "private" and exp is not None and float(exp) <= now:
                entry["mode"] = "takeover"
                entry["updated_at"] = now
                entry["updated_by"] = "system"
                entry["private_expires_at"] = None
                changed = True
        return changed

    @staticmethod
    def _expire_handovers_unlocked(
        profile_data: dict[str, Any],
        lock_data: dict[str, Any],
        now: float,
    ) -> tuple[bool, bool]:
        """Mark expired pending handovers as timed_out and downgrade private locks to takeover."""
        profile_changed = False
        lock_changed = False
        for hid, h in profile_data["handovers"].items():
            if h.get("status") == "pending" and float(h.get("expires_at") or 0) <= now:
                h["status"] = "timed_out"
                h["resolved_at"] = now
                h["note"] = h.get("note") or (
                    "Handover timed out; general tools released while phone control remains paused."
                )
                profile_changed = True

                # Ensure matching agent-initiated private lock downgrades to takeover
                serial = str(h.get("serial") or "__default__")
                dev_lock = lock_data["devices"].get(serial)
                dev_meta = profile_data["devices"].get(serial) or {}
                if (
                    dev_lock is not None
                    and dev_lock.get("mode") == "private"
                    and dev_lock.get("updated_by") == "agent"
                    and (
                        dev_meta.get("active_handover_id") == hid
                        or (
                            dev_lock.get("private_expires_at") is not None
                            and float(dev_lock["private_expires_at"]) <= now
                        )
                    )
                ):
                    dev_lock["mode"] = "takeover"
                    dev_lock["updated_at"] = now
                    dev_lock["updated_by"] = "system"
                    dev_lock["private_expires_at"] = None
                    lock_changed = True
        return profile_changed, lock_changed

    @staticmethod
    def _prune_old_handovers_unlocked(profile_data: dict[str, Any], max_keep: int = 50) -> None:
        handovers = profile_data["handovers"]
        if len(handovers) <= max_keep:
            return
        ordered = sorted(
            handovers.items(),
            key=lambda kv: float(kv[1].get("created_at") or 0),
        )
        for hid, h in ordered[:-max_keep]:
            if h.get("status") != "pending":
                handovers.pop(hid, None)

    @staticmethod
    def _merge_snapshot(lock_data: dict[str, Any], profile_data: dict[str, Any]) -> dict[str, Any]:
        """Merge shared device modes with active-profile handover metadata."""
        merged_devices: dict[str, dict[str, Any]] = {}
        all_serials = set(lock_data["devices"].keys()) | set(profile_data["devices"].keys())
        for serial in all_serials:
            lock_entry = lock_data["devices"].get(serial)
            meta = profile_data["devices"].get(serial) or {}
            merged_devices[serial] = {
                "serial": serial,
                "mode": lock_entry["mode"] if lock_entry is not None else "agent",
                "updated_at": lock_entry["updated_at"] if lock_entry is not None else 0.0,
                "updated_by": lock_entry["updated_by"] if lock_entry is not None else "system",
                "private_expires_at": lock_entry.get("private_expires_at") if lock_entry is not None else None,
                "reason": meta.get("reason", ""),
                "active_handover_id": meta.get("active_handover_id"),
            }
        return {
            "version": 2,
            "devices": merged_devices,
            "handovers": copy.deepcopy(profile_data["handovers"]),
        }

    @staticmethod
    def locked_devices(snap: dict[str, Any]) -> list[dict[str, Any]]:
        """Return every device currently in `private` or `takeover` mode, strictest first."""
        locked = [
            copy.deepcopy(entry)
            for entry in (snap.get("devices") or {}).values()
            if isinstance(entry, dict) and entry.get("mode") in ("private", "takeover")
        ]
        locked.sort(
            key=lambda e: (-_MODE_PRIORITY.get(str(e.get("mode") or "agent"), 0), str(e.get("serial") or ""))
        )
        return locked

    @staticmethod
    def any_private_mode(snap: dict[str, Any]) -> Optional[dict[str, Any]]:
        for entry in (snap.get("devices") or {}).values():
            if isinstance(entry, dict) and entry.get("mode") == "private":
                return entry
        return None

    @staticmethod
    def any_takeover_mode(snap: dict[str, Any]) -> Optional[dict[str, Any]]:
        for entry in (snap.get("devices") or {}).values():
            if isinstance(entry, dict) and entry.get("mode") == "takeover":
                return entry
        return None

    def lock_snapshot(self) -> dict[str, Any]:
        """Read ONLY the shared device lock file (profile-neutral, fail-closed).

        Does NOT create `.lock.json.lock` when a brand-new install has never
        created `lock.json` or `handovers.json`. Once `lock.json` has ever been
        created (or `.lock.json.lock` / `handovers.json` exists), a missing
        `lock.json` raises `ControlStateError` (fail-closed).
        """
        lp = self.lock_path
        expected = self._lock_expected_to_exist(lp)
        try:
            lock_exists = lp.exists()
        except OSError as exc:
            raise ControlStateError(f"Unable to stat control lock file {lp}: {exc}") from exc

        if not lock_exists and not expected:
            return _empty_lock_state()
        if not lock_exists and expected:
            raise ControlStateError(
                f"Control lock file {lp} is missing while prior lock or handover state exists."
            )

        now = _now()
        with _file_lock(lp):
            lock_data = self._read_lock_unlocked(require_if_expected=True)
            if self._expire_locks_unlocked(lock_data, now):
                self._write_lock_unlocked(lock_data)
            return copy.deepcopy(lock_data)

    def snapshot(self) -> dict[str, Any]:
        """Read merged shared lock + active-profile handover view (fail-closed)."""
        lp = self.lock_path
        expected = self._lock_expected_to_exist(lp)
        try:
            lock_exists = lp.exists()
        except OSError as exc:
            raise ControlStateError(f"Unable to stat control lock file {lp}: {exc}") from exc

        if not lock_exists and not expected:
            return {
                "version": 2,
                "devices": {},
                "handovers": {},
            }
        if not lock_exists and expected:
            raise ControlStateError(
                f"Control lock file {lp} is missing while prior lock or handover state exists."
            )

        now = _now()
        with self._lock_both():
            lock_data = self._read_lock_unlocked(require_if_expected=True)
            profile_data = self._read_handovers_unlocked()
            lock_changed = self._expire_locks_unlocked(lock_data, now)
            profile_changed, extra_lock_changed = self._expire_handovers_unlocked(profile_data, lock_data, now)
            if lock_changed or extra_lock_changed:
                self._write_lock_unlocked(lock_data)
            if profile_changed:
                self._write_handovers_unlocked(profile_data)
            return self._merge_snapshot(lock_data, profile_data)

    def get_device_state(self, serial: str = "") -> dict[str, Any]:
        snap = self.snapshot()
        devices = snap["devices"]
        locked = self.locked_devices(snap)
        requested = serial.strip()

        if not requested:
            # No serial specified: report the strictest outstanding locked device if any exists.
            if locked:
                entry = locked[0]
            else:
                entry = devices.get("__default__") or {
                    "serial": "__default__",
                    "mode": "agent",
                    "updated_at": 0.0,
                    "updated_by": "system",
                    "private_expires_at": None,
                    "reason": "",
                    "active_handover_id": None,
                }
        else:
            dev_entry = devices.get(requested)
            def_entry = devices.get("__default__")
            if dev_entry is None and def_entry is not None:
                entry = def_entry
            elif dev_entry is not None and def_entry is not None and (
                _MODE_PRIORITY.get(def_entry.get("mode", "agent"), 0)
                > _MODE_PRIORITY.get(dev_entry.get("mode", "agent"), 0)
            ):
                entry = def_entry
            elif dev_entry is not None:
                entry = dev_entry
            else:
                entry = {
                    "serial": requested,
                    "mode": "agent",
                    "updated_at": 0.0,
                    "updated_by": "system",
                    "private_expires_at": None,
                    "reason": "",
                    "active_handover_id": None,
                }

        active_handover = None
        hid = entry.get("active_handover_id")
        if hid and hid in snap["handovers"]:
            active_handover = snap["handovers"][hid]
        elif not requested:
            for h in snap["handovers"].values():
                if h.get("status") == "pending":
                    active_handover = h
                    break
        return {
            "device": entry,
            "activeHandover": active_handover,
            "anyPrivate": self.any_private_mode(snap),
            "anyTakeover": self.any_takeover_mode(snap),
            "lockedDevices": locked,
        }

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
        lp = self.lock_path
        expected = self._lock_expected_to_exist(lp)

        with self._lock_both():
            lock_data = self._read_lock_unlocked(require_if_expected=expected)
            profile_data = self._read_handovers_unlocked()
            self._expire_locks_unlocked(lock_data, now)
            self._expire_handovers_unlocked(profile_data, lock_data, now)

            prev_lock = lock_data["devices"].get(key) or {}
            prev_mode = prev_lock.get("mode", "agent")
            prev_meta = profile_data["devices"].get(key) or {}

            # Enforce security boundary: the agent cannot unlock or weaken private/takeover mode.
            if updated_by == "agent" and (
                (mode == "agent" and prev_mode in ("private", "takeover"))
                or (mode == "takeover" and prev_mode == "private")
            ):
                raise PermissionError(
                    f"Agent cannot transition from {prev_mode} to {mode}; human confirmation in Hermes Desktop is required."
                )

            next_hid = prev_meta.get("active_handover_id")
            if clear_handover:
                next_hid = None
            elif active_handover_id is not None:
                next_hid = active_handover_id

            # Human mode changes clear agent handover timeout; manual private stays private until human exits.
            private_expires_at = None if updated_by != "agent" or mode != "private" else prev_lock.get("private_expires_at")

            lock_data["devices"][key] = {
                "serial": key,
                "mode": mode,
                "updated_at": now,
                "updated_by": updated_by,
                "private_expires_at": private_expires_at,
            }
            profile_data["devices"][key] = {
                "reason": reason.strip()[:300],
                "active_handover_id": next_hid,
            }
            self._write_lock_unlocked(lock_data)
            self._write_handovers_unlocked(profile_data)
            snap = self._merge_snapshot(lock_data, profile_data)
            entry = copy.deepcopy(snap["devices"][key])
            lock_copy = copy.deepcopy(lock_data)

        # Broadcast only profile-neutral lock data (never profile handover details)
        _broadcast_lock_state(key, mode, lock_copy)
        return entry

    def release_all_locks(self, *, updated_by: str = "human", note: str = "") -> dict[str, Any]:
        """Human-only escape hatch releasing every locked device (including offline & __default__)."""
        if updated_by != "human":
            raise PermissionError("Only human confirmation in Hermes Desktop can release device locks.")
        now = _now()
        lp = self.lock_path
        expected = self._lock_expected_to_exist(lp)
        session_notifications: list[tuple[str, dict[str, Any], str]] = []

        with self._lock_both():
            lock_data = self._read_lock_unlocked(require_if_expected=expected)
            profile_data = self._read_handovers_unlocked()
            self._expire_locks_unlocked(lock_data, now)
            self._expire_handovers_unlocked(profile_data, lock_data, now)

            released_serials: list[str] = []
            for serial, entry in list(lock_data["devices"].items()):
                if entry.get("mode") in ("private", "takeover"):
                    entry["mode"] = "agent"
                    entry["updated_at"] = now
                    entry["updated_by"] = "human"
                    entry["private_expires_at"] = None
                    released_serials.append(serial)
                    profile_data["devices"][serial] = {
                        "reason": note.strip()[:300] or "Released by user",
                        "active_handover_id": None,
                    }

            for h in profile_data["handovers"].values():
                if h.get("status") in ("pending", "timed_out"):
                    h["status"] = "completed"
                    h["resolved_at"] = now
                    h["note"] = note.strip()[:500] or "Returned to Agent mode by user"
                    if h.get("session_id"):
                        session_notifications.append((str(h["session_id"]), copy.deepcopy(h), str(h.get("serial") or "__default__")))

            self._write_lock_unlocked(lock_data)
            self._write_handovers_unlocked(profile_data)
            snap = self._merge_snapshot(lock_data, profile_data)
            lock_copy = copy.deepcopy(lock_data)

        for sid, ho, serial in session_notifications:
            _emit_session_event(
                sid,
                "state.changed",
                {"serial": serial, "mode": "agent", "handover": ho, "state": snap},
            )
        _broadcast_lock_state("__all__", "agent", lock_copy)
        return {"released": released_serials, "snapshot": snap}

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
        expires_at = now + timeout
        hid = f"ho_{secrets.token_hex(6)}"
        lp = self.lock_path
        expected = self._lock_expected_to_exist(lp)

        with self._lock_both():
            lock_data = self._read_lock_unlocked(require_if_expected=expected)
            profile_data = self._read_handovers_unlocked()
            self._expire_locks_unlocked(lock_data, now)
            self._expire_handovers_unlocked(profile_data, lock_data, now)

            # Security invariant: a new handover MUST NOT weaken Private Mode or shorten its expiry.
            locks_to_check = [lock_data["devices"].get(key)]
            if key != "__default__":
                locks_to_check.append(lock_data["devices"].get("__default__"))
            for existing_lock in locks_to_check:
                if not existing_lock or existing_lock.get("mode") != "private":
                    continue
                if mode != "private":
                    raise PermissionError(
                        "Cannot request a 'takeover' handover while Private Mode is active; "
                        "only the user can release Private Mode."
                    )
                prev_exp = existing_lock.get("private_expires_at")
                if prev_exp is None:
                    raise PermissionError(
                        "Cannot replace an indefinite manual Private Mode lock with a timed handover; "
                        "wait for the user to release Private Mode."
                    )
                if expires_at < float(prev_exp):
                    raise PermissionError(
                        "Cannot shorten an active Private Mode lock's expiry via a new handover; "
                        "wait for the user to release Private Mode or use a longer timeout."
                    )

            # Supersede any prior pending handover on the same device in the active profile
            for existing in profile_data["handovers"].values():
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
                "expires_at": expires_at,
                "resolved_at": None,
                "note": "",
            }
            profile_data["handovers"][hid] = handover
            profile_data["devices"][key] = {
                "reason": clean_reason[:300],
                "active_handover_id": hid,
            }
            lock_data["devices"][key] = {
                "serial": key,
                "mode": mode,
                "updated_at": now,
                "updated_by": "agent",
                "private_expires_at": expires_at if mode == "private" else None,
            }
            self._prune_old_handovers_unlocked(profile_data)
            self._write_lock_unlocked(lock_data)
            self._write_handovers_unlocked(profile_data)
            snap = self._merge_snapshot(lock_data, profile_data)
            result = copy.deepcopy(handover)
            lock_copy = copy.deepcopy(lock_data)

        # Scope handover details strictly to the owning session's viewers (never broadcast globally)
        target_sid = result["session_id"]
        if target_sid:
            _emit_session_event(
                target_sid,
                "panel.open",
                {
                    "serial": "" if key == "__default__" else key,
                    "autoConnect": True,
                    "handoverId": hid,
                    "mode": mode,
                    "reason": clean_reason[:300],
                },
            )
            _emit_session_event(
                target_sid,
                "state.changed",
                {"serial": key, "mode": mode, "handover": result, "state": snap},
            )
        # Profile-neutral lock mode notification (device & mode only, zero handover details)
        _broadcast_lock_state(key, mode, lock_copy)
        return result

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
        lp = self.lock_path
        expected = self._lock_expected_to_exist(lp)
        with self._lock_both():
            lock_data = self._read_lock_unlocked(require_if_expected=expected)
            profile_data = self._read_handovers_unlocked()
            self._expire_locks_unlocked(lock_data, now)
            self._expire_handovers_unlocked(profile_data, lock_data, now)

            handover = profile_data["handovers"].get(hid)
            if handover is None:
                raise KeyError(f"Unknown handover id: {hid}")
            if handover["status"] not in ("pending", "timed_out"):
                return copy.deepcopy(handover)
            handover["status"] = "completed"
            handover["resolved_at"] = now
            handover["note"] = note.strip()[:500]

            key = handover["serial"]
            next_mode = "agent" if return_to_agent else "takeover"
            lock_data["devices"][key] = {
                "serial": key,
                "mode": next_mode,
                "updated_at": now,
                "updated_by": "human",
                "private_expires_at": None,
            }
            profile_data["devices"][key] = {
                "reason": "Handover completed by user",
                "active_handover_id": None,
            }
            self._write_lock_unlocked(lock_data)
            self._write_handovers_unlocked(profile_data)
            snap = self._merge_snapshot(lock_data, profile_data)
            result = copy.deepcopy(handover)
            lock_copy = copy.deepcopy(lock_data)

        if result.get("session_id"):
            _emit_session_event(
                str(result["session_id"]),
                "state.changed",
                {"serial": key, "mode": next_mode, "handover": result, "state": snap},
            )
        _broadcast_lock_state(key, next_mode, lock_copy)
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
        lp = self.lock_path
        expected = self._lock_expected_to_exist(lp)
        with self._lock_both():
            lock_data = self._read_lock_unlocked(require_if_expected=expected)
            profile_data = self._read_handovers_unlocked()
            self._expire_locks_unlocked(lock_data, now)
            self._expire_handovers_unlocked(profile_data, lock_data, now)

            handover = profile_data["handovers"].get(hid)
            if handover is None:
                raise KeyError(f"Unknown handover id: {hid}")
            if handover["status"] == "pending":
                handover["status"] = "cancelled"
                handover["resolved_at"] = now
                handover["note"] = note.strip()[:500] or f"Cancelled by {cancelled_by}"

            key = handover["serial"]
            prev_lock = lock_data["devices"].get(key) or {}
            prev_mode = prev_lock.get("mode", "takeover")
            # Stay safely out of agent mode:
            # - Human cancel drops private -> takeover (releases general tools, keeps phone paused).
            # - Agent cancel keeps private (with existing expiry) so agent cannot weaken Private Mode.
            safe_mode = prev_mode if prev_mode in ("private", "takeover") else "takeover"
            private_expires_at = prev_lock.get("private_expires_at")
            if cancelled_by == "human" and prev_mode == "private":
                safe_mode = "takeover"
                private_expires_at = None
            elif safe_mode != "private":
                private_expires_at = None

            lock_data["devices"][key] = {
                "serial": key,
                "mode": safe_mode,
                "updated_at": now,
                "updated_by": cancelled_by,
                "private_expires_at": private_expires_at,
            }
            profile_data["devices"][key] = {
                "reason": handover["note"],
                "active_handover_id": None,
            }
            self._write_lock_unlocked(lock_data)
            self._write_handovers_unlocked(profile_data)
            snap = self._merge_snapshot(lock_data, profile_data)
            result = copy.deepcopy(handover)
            lock_copy = copy.deepcopy(lock_data)

        if result.get("session_id"):
            _emit_session_event(
                str(result["session_id"]),
                "state.changed",
                {"serial": key, "mode": safe_mode, "handover": result, "state": snap},
            )
        _broadcast_lock_state(key, safe_mode, lock_copy)
        return result


DEFAULT_STORE = ControlStateStore()
