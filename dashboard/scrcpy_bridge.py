"""Async ADB + scrcpy-server v5.1 bridge for Hermes Mobile Panel.

Manages on-device scrcpy-server lifecycle over USB/TCP ADB using ephemeral
`adb forward tcp:0` ports and random `scid` values so it never collides with
standalone scrcpy instances or Phone Harness.

Supports both live H.264 video streaming and full interactive device control
via the scrcpy v5.1 binary control socket (touch, drag, swipe, scroll,
keyboard keycodes, Unicode text injection, Android navigation, display power
for physical screen-off mirroring, and device rotation).
"""

from __future__ import annotations

import asyncio
import dataclasses
import hashlib
import logging
import os
import re
import secrets
import shutil
import struct
import urllib.request
from pathlib import Path
from typing import AsyncIterator, Optional

_log = logging.getLogger("hermes_mobile_panel.scrcpy")

SCRCPY_VERSION = "5.1"
SCRCPY_SERVER_FILENAME = f"scrcpy-server-v{SCRCPY_VERSION}"
SCRCPY_SERVER_URL = (
    f"https://github.com/Genymobile/scrcpy/releases/download/"
    f"v{SCRCPY_VERSION}/{SCRCPY_SERVER_FILENAME}"
)
SCRCPY_SERVER_SHA256 = (
    "7adb82c9634e015df3b34d7eef44a2a0fde4cd2a5d302a886e438e47f15c1739"
)
DEVICE_SERVER_PATH = "/data/local/tmp/hermes-mobile-panel-scrcpy.jar"

# scrcpy v5.1 Streamer.java packet flags
PACKET_FLAG_SESSION = 1 << 63
PACKET_FLAG_CONFIG = 1 << 62
PACKET_FLAG_KEY_FRAME = 1 << 61
PTS_MASK = (1 << 61) - 1

CODEC_NAMES = {
    0x68323634: "h264",
    0x68323635: "h265",
    0x00617631: "av1",
}

# scrcpy v5.1 ControlMessage.java message types
TYPE_INJECT_KEYCODE = 0
TYPE_INJECT_TEXT = 1
TYPE_INJECT_TOUCH_EVENT = 2
TYPE_INJECT_SCROLL_EVENT = 3
TYPE_BACK_OR_SCREEN_ON = 4
TYPE_EXPAND_NOTIFICATION_PANEL = 5
TYPE_EXPAND_SETTINGS_PANEL = 6
TYPE_COLLAPSE_PANELS = 7
TYPE_SET_DISPLAY_POWER = 10
TYPE_ROTATE_DEVICE = 11
TYPE_RESET_VIDEO = 17

# Android MotionEvent & KeyEvent actions
ACTION_DOWN = 0
ACTION_UP = 1
ACTION_MOVE = 2

# scrcpy virtual pointer IDs
POINTER_ID_MOUSE = -1
POINTER_ID_GENERIC_FINGER = -2

# Common Android KeyEvent keycodes
KEYCODE_HOME = 3
KEYCODE_BACK = 4
KEYCODE_DPAD_UP = 19
KEYCODE_DPAD_DOWN = 20
KEYCODE_DPAD_LEFT = 21
KEYCODE_DPAD_RIGHT = 22
KEYCODE_VOLUME_UP = 24
KEYCODE_VOLUME_DOWN = 25
KEYCODE_POWER = 26
KEYCODE_TAB = 61
KEYCODE_ENTER = 66
KEYCODE_DEL = 67
KEYCODE_ESCAPE = 111
KEYCODE_FORWARD_DEL = 112
KEYCODE_MOVE_HOME = 122
KEYCODE_MOVE_END = 123
KEYCODE_APP_SWITCH = 187
KEYCODE_SLEEP = 223
KEYCODE_WAKEUP = 224

INJECT_TEXT_MAX_BYTES = 300


# ---------------------------------------------------------------------------
# scrcpy v5.1 binary control message encoders (exact ControlMessageReader.java)
# ---------------------------------------------------------------------------


def _float_to_u16_fixed(value: float) -> int:
    clamped = max(0.0, min(1.0, float(value)))
    if clamped >= 1.0:
        return 0xFFFF
    return int(clamped * 0x10000) & 0xFFFF


def _float_to_i16_fixed(value: float) -> int:
    clamped = max(-1.0, min(1.0, float(value)))
    if clamped >= 1.0:
        return 0x7FFF
    if clamped <= -1.0:
        return -0x8000
    return int(round(clamped * 0x8000))


def encode_inject_keycode(
    action: int,
    keycode: int,
    repeat: int = 0,
    meta_state: int = 0,
) -> bytes:
    """14-byte TYPE_INJECT_KEYCODE message."""
    return struct.pack(
        ">BBiii",
        TYPE_INJECT_KEYCODE,
        int(action) & 0xFF,
        int(keycode),
        int(repeat),
        int(meta_state),
    )


def encode_inject_text(text: str) -> bytes:
    """TYPE_INJECT_TEXT message (UTF-8, capped at scrcpy's 300-byte limit)."""
    encoded = text.encode("utf-8")
    if len(encoded) > INJECT_TEXT_MAX_BYTES:
        encoded = encoded[:INJECT_TEXT_MAX_BYTES].decode("utf-8", errors="ignore").encode("utf-8")
    return struct.pack(">BI", TYPE_INJECT_TEXT, len(encoded)) + encoded


def encode_inject_touch(
    action: int,
    pointer_id: int,
    x: int,
    y: int,
    screen_width: int,
    screen_height: int,
    pressure: float = 1.0,
    action_button: int = 0,
    buttons: int = 0,
) -> bytes:
    """32-byte TYPE_INJECT_TOUCH_EVENT message."""
    sw = max(1, min(0xFFFF, int(screen_width)))
    sh = max(1, min(0xFFFF, int(screen_height)))
    px = max(0, min(sw, int(x)))
    py = max(0, min(sh, int(y)))
    p_u16 = _float_to_u16_fixed(pressure if action != ACTION_UP else 0.0)
    return struct.pack(
        ">BBqiiHHHII",
        TYPE_INJECT_TOUCH_EVENT,
        int(action) & 0xFF,
        int(pointer_id),
        px,
        py,
        sw,
        sh,
        p_u16,
        int(action_button) & 0xFFFFFFFF,
        int(buttons) & 0xFFFFFFFF,
    )


def encode_inject_scroll(
    x: int,
    y: int,
    screen_width: int,
    screen_height: int,
    h_scroll: float,
    v_scroll: float,
    buttons: int = 0,
) -> bytes:
    """21-byte TYPE_INJECT_SCROLL_EVENT message (scroll range [-16, 16])."""
    sw = max(1, min(0xFFFF, int(screen_width)))
    sh = max(1, min(0xFFFF, int(screen_height)))
    px = max(0, min(sw, int(x)))
    py = max(0, min(sh, int(y)))
    h_i16 = _float_to_i16_fixed(max(-16.0, min(16.0, float(h_scroll))) / 16.0)
    v_i16 = _float_to_i16_fixed(max(-16.0, min(16.0, float(v_scroll))) / 16.0)
    return struct.pack(
        ">BiiHHhhI",
        TYPE_INJECT_SCROLL_EVENT,
        px,
        py,
        sw,
        sh,
        h_i16,
        v_i16,
        int(buttons) & 0xFFFFFFFF,
    )


def encode_back_or_screen_on(action: int) -> bytes:
    """2-byte TYPE_BACK_OR_SCREEN_ON message."""
    return struct.pack(">BB", TYPE_BACK_OR_SCREEN_ON, int(action) & 0xFF)


def encode_set_display_power(on: bool) -> bytes:
    """2-byte TYPE_SET_DISPLAY_POWER message (false = physical screen-off mirroring)."""
    return struct.pack(">BB", TYPE_SET_DISPLAY_POWER, 1 if on else 0)


def encode_empty_control(msg_type: int) -> bytes:
    """1-byte parameterless control message (rotate, notifications, collapse, reset)."""
    return struct.pack(">B", int(msg_type) & 0xFF)


# ---------------------------------------------------------------------------
# Data structures & ADB discovery
# ---------------------------------------------------------------------------


@dataclasses.dataclass(frozen=True)
class AndroidDevice:
    serial: str
    state: str
    model: str = ""
    product: str = ""
    device: str = ""
    transport_id: str = ""

    def to_dict(self) -> dict[str, str]:
        return dataclasses.asdict(self)


@dataclasses.dataclass(frozen=True)
class SessionMeta:
    width: int
    height: int
    is_client_resize: bool = False


@dataclasses.dataclass(frozen=True)
class VideoPacket:
    pts_us: int
    is_config: bool
    is_keyframe: bool
    data: bytes


@dataclasses.dataclass(frozen=True)
class StreamConfig:
    serial: str
    max_size: int = 1280
    max_fps: int = 30
    video_bit_rate: int = 4_000_000
    power_on: bool = True
    power_off_on_close: bool = False
    control: bool = True
    turn_screen_off: bool = False


def find_adb(configured_path: str = "") -> Optional[str]:
    """Locate the adb executable."""
    candidates = [
        configured_path.strip(),
        os.environ.get("HERMES_MOBILE_PANEL_ADB", "").strip(),
        os.environ.get("ADB", "").strip(),
    ]
    for candidate in candidates:
        if candidate and os.path.isfile(candidate):
            return candidate
    found = shutil.which("adb")
    if found:
        return found
    for fallback in (
        "/usr/bin/adb",
        "/usr/lib/android-sdk/platform-tools/adb",
        "/opt/homebrew/bin/adb",
    ):
        if os.path.isfile(fallback):
            return fallback
    return None


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def resolve_scrcpy_server(
    data_dir: Path,
    configured_path: str = "",
    *,
    allow_download: bool = True,
) -> Path:
    """Return path to a verified scrcpy-server-v5.1 binary."""
    explicit = configured_path.strip() or os.environ.get("SCRCPY_SERVER_PATH", "").strip()
    if explicit:
        p = Path(explicit).expanduser()
        if not p.is_file():
            raise FileNotFoundError(f"Configured scrcpy-server not found: {p}")
        return p

    managed = data_dir / SCRCPY_SERVER_FILENAME
    if managed.is_file():
        if _sha256_file(managed) == SCRCPY_SERVER_SHA256:
            return managed
        _log.warning("Managed scrcpy-server hash mismatch; removing %s", managed)
        managed.unlink(missing_ok=True)

    if not allow_download:
        raise FileNotFoundError(
            f"scrcpy-server v{SCRCPY_VERSION} not found at {managed} (download disabled)"
        )

    data_dir.mkdir(parents=True, exist_ok=True)
    tmp = data_dir / f".{SCRCPY_SERVER_FILENAME}.tmp.{secrets.token_hex(4)}"
    try:
        _log.info("Downloading official scrcpy-server v%s to %s", SCRCPY_VERSION, managed)
        with urllib.request.urlopen(SCRCPY_SERVER_URL, timeout=60) as resp:
            data = resp.read()
        digest = hashlib.sha256(data).hexdigest()
        if digest != SCRCPY_SERVER_SHA256:
            raise RuntimeError(
                f"Downloaded scrcpy-server SHA-256 mismatch: expected {SCRCPY_SERVER_SHA256}, got {digest}"
            )
        tmp.write_bytes(data)
        os.replace(tmp, managed)
        return managed
    finally:
        tmp.unlink(missing_ok=True)


def parse_adb_devices(output: str) -> list[AndroidDevice]:
    """Parse `adb devices -l` stdout into structured AndroidDevice entries."""
    devices: list[AndroidDevice] = []
    for raw_line in output.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("List of devices") or line.startswith("*"):
            continue
        parts = line.split()
        if len(parts) < 2:
            continue
        serial, state = parts[0], parts[1]
        kv: dict[str, str] = {}
        for token in parts[2:]:
            if ":" in token:
                k, v = token.split(":", 1)
                kv[k] = v
        devices.append(
            AndroidDevice(
                serial=serial,
                state=state,
                model=kv.get("model", "").replace("_", " "),
                product=kv.get("product", ""),
                device=kv.get("device", ""),
                transport_id=kv.get("transport_id", ""),
            )
        )
    return devices


async def _run_adb(adb_path: str, *args: str, timeout: float = 15.0) -> tuple[int, str, str]:
    proc = await asyncio.create_subprocess_exec(
        adb_path,
        *args,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        raise TimeoutError(f"adb {' '.join(args)} timed out after {timeout}s")
    return (
        proc.returncode or 0,
        stdout_b.decode("utf-8", errors="replace"),
        stderr_b.decode("utf-8", errors="replace"),
    )


async def list_devices(adb_path: str) -> list[AndroidDevice]:
    rc, stdout, stderr = await _run_adb(adb_path, "devices", "-l", timeout=10.0)
    if rc != 0:
        raise RuntimeError(f"adb devices failed ({rc}): {stderr.strip() or stdout.strip()}")
    return parse_adb_devices(stdout)


async def get_device_health(adb_path: str, serial: str, *, include_foreground: bool = True) -> dict[str, object]:
    """Read lightweight battery, Wi-Fi, OS, and optional foreground app telemetry via ADB."""
    info: dict[str, object] = {"serial": serial}
    rc, out, _ = await _run_adb(adb_path, "-s", serial, "shell", "dumpsys battery", timeout=6.0)
    if rc == 0:
        for line in out.splitlines():
            s = line.strip()
            if s.startswith("level:"):
                try:
                    info["batteryLevel"] = int(s.split(":", 1)[1].strip())
                except ValueError:
                    pass
            elif s.startswith("temperature:"):
                try:
                    info["batteryTempC"] = round(int(s.split(":", 1)[1].strip()) / 10.0, 1)
                except ValueError:
                    pass
            elif s.startswith("AC powered:") and "true" in s.lower():
                info["charging"] = True
            elif s.startswith("USB powered:") and "true" in s.lower():
                info["charging"] = True
            elif s.startswith("Wireless powered:") and "true" in s.lower():
                info["charging"] = True
        info.setdefault("charging", False)

    rc_ver, out_ver, _ = await _run_adb(
        adb_path, "-s", serial, "shell", "getprop ro.build.version.release", timeout=4.0
    )
    if rc_ver == 0 and out_ver.strip():
        info["androidVersion"] = out_ver.strip()

    rc_wifi, out_wifi, _ = await _run_adb(
        adb_path,
        "-s",
        serial,
        "shell",
        "dumpsys wifi | grep -m1 'mWifiInfo' || true",
        timeout=5.0,
    )
    if rc_wifi == 0 and out_wifi.strip():
        info["wifiConnected"] = "state: COMPLETED" in out_wifi or "SSID:" in out_wifi and "<unknown ssid>" not in out_wifi.lower()
        m_ssid = re.search(r'SSID:\s*"?([^",]+)"?', out_wifi)
        if m_ssid and m_ssid.group(1).strip().lower() not in ("<unknown ssid>", "none", ""):
            info["wifiSsid"] = m_ssid.group(1).strip()

    if include_foreground:
        rc2, out2, _ = await _run_adb(
            adb_path,
            "-s",
            serial,
            "shell",
            "dumpsys window | grep -E 'mCurrentFocus|mFocusedApp' | head -n 2",
            timeout=6.0,
        )
        if rc2 == 0:
            m = re.search(r"([a-zA-Z0-9_]+(?:\.[a-zA-Z0-9_]+)+)/", out2)
            if m:
                info["foregroundApp"] = m.group(1)
    return info


def parse_scrcpy_header(header_bytes: bytes) -> tuple[str, tuple[int, ...]]:
    """Decode a 12-byte scrcpy v5.1 Streamer header."""
    if len(header_bytes) != 12:
        raise ValueError(f"Expected 12-byte scrcpy header, got {len(header_bytes)}")
    first_u32 = struct.unpack_from(">I", header_bytes, 0)[0]
    if first_u32 & 0x80000000:
        flags, width, height = struct.unpack(">III", header_bytes)
        return ("session", (width, height, flags & 1))
    pts_and_flags, packet_size = struct.unpack(">QI", header_bytes)
    is_config = 1 if (pts_and_flags & PACKET_FLAG_CONFIG) else 0
    is_keyframe = 1 if (pts_and_flags & PACKET_FLAG_KEY_FRAME) else 0
    pts_us = pts_and_flags & PTS_MASK
    return ("packet", (pts_us, is_config, is_keyframe, packet_size))


class ScrcpySession:
    """Manages one scrcpy-server v5.1 H.264 video + control session over ADB forward."""

    def __init__(self, adb_path: str, server_path: Path, config: StreamConfig) -> None:
        self.adb_path = adb_path
        self.server_path = server_path
        self.config = config
        self.scid: int = secrets.randbelow(0x7FFFFFFF)
        self.local_port: Optional[int] = None
        self.proc: Optional[asyncio.subprocess.Process] = None
        self.reader: Optional[asyncio.StreamReader] = None
        self.writer: Optional[asyncio.StreamWriter] = None
        self.ctrl_reader: Optional[asyncio.StreamReader] = None
        self.ctrl_writer: Optional[asyncio.StreamWriter] = None
        self._ctrl_lock = asyncio.Lock()
        self.device_name: str = ""
        self.codec: str = "h264"
        self.video_width: int = 0
        self.video_height: int = 0
        self.display_power: bool = True
        self._closed = False
        self._stderr_lines: list[str] = []
        self._stderr_task: Optional[asyncio.Task] = None
        self._ctrl_drain_task: Optional[asyncio.Task] = None

    @property
    def socket_name(self) -> str:
        return f"scrcpy_{self.scid:08x}"

    async def _ensure_server_pushed(self) -> None:
        expected_size = self.server_path.stat().st_size
        rc, out, _ = await _run_adb(
            self.adb_path,
            "-s",
            self.config.serial,
            "shell",
            f"stat -c %s {DEVICE_SERVER_PATH} 2>/dev/null || echo 0",
            timeout=8.0,
        )
        if rc == 0 and out.strip() == str(expected_size):
            return
        rc, stdout, stderr = await _run_adb(
            self.adb_path,
            "-s",
            self.config.serial,
            "push",
            str(self.server_path),
            DEVICE_SERVER_PATH,
            timeout=20.0,
        )
        if rc != 0:
            raise RuntimeError(
                f"Failed to push scrcpy-server to device: {stderr.strip() or stdout.strip()}"
            )

    async def _drain_stderr(self) -> None:
        if not self.proc or not self.proc.stderr:
            return
        try:
            while True:
                line = await self.proc.stderr.readline()
                if not line:
                    break
                text = line.decode("utf-8", errors="replace").strip()
                if text:
                    self._stderr_lines.append(text)
                    if len(self._stderr_lines) > 30:
                        self._stderr_lines.pop(0)
                    _log.debug("[scrcpy:%s] %s", self.config.serial, text)
        except asyncio.CancelledError:
            pass

    async def _drain_control_rx(self) -> None:
        """Discard device-to-client messages (clipboard autosync is disabled)."""
        if not self.ctrl_reader:
            return
        try:
            while not self._closed:
                chunk = await self.ctrl_reader.read(4096)
                if not chunk:
                    break
        except (asyncio.CancelledError, OSError):
            pass

    async def start(self) -> dict[str, object]:
        """Push server, create ephemeral ADB forward, start server, open video + control sockets."""
        await self._ensure_server_pushed()

        if self.config.power_on:
            try:
                await _run_adb(
                    self.adb_path,
                    "-s",
                    self.config.serial,
                    "shell",
                    "input",
                    "keyevent",
                    "KEYCODE_WAKEUP",
                    timeout=5.0,
                )
            except Exception as exc:
                _log.debug("Wakeup keyevent skipped for %s: %s", self.config.serial, exc)

        rc, stdout, stderr = await _run_adb(
            self.adb_path,
            "-s",
            self.config.serial,
            "forward",
            "tcp:0",
            f"localabstract:{self.socket_name}",
            timeout=10.0,
        )
        if rc != 0:
            raise RuntimeError(f"adb forward failed: {stderr.strip() or stdout.strip()}")
        try:
            self.local_port = int(stdout.strip().splitlines()[-1].strip())
        except (IndexError, ValueError) as exc:
            raise RuntimeError(f"Unexpected adb forward port output: {stdout!r}") from exc

        server_args = [
            f"CLASSPATH={DEVICE_SERVER_PATH}",
            "app_process",
            "/",
            "com.genymobile.scrcpy.Server",
            SCRCPY_VERSION,
            f"scid={self.scid:08x}",
            "log_level=info",
            "tunnel_forward=true",
            "video=true",
            "audio=false",
            f"control={'true' if self.config.control else 'false'}",
            "video_codec=h264",
            f"max_size={max(0, int(self.config.max_size))}",
            f"max_fps={max(1, int(self.config.max_fps))}",
            f"video_bit_rate={max(250_000, int(self.config.video_bit_rate))}",
            "send_device_meta=true",
            "send_stream_meta=true",
            "send_frame_meta=true",
            "send_dummy_byte=true",
            "clipboard_autosync=false",
            f"power_on={'true' if self.config.power_on else 'false'}",
            f"power_off_on_close={'true' if self.config.power_off_on_close else 'false'}",
            "stay_awake=false",
            "cleanup=true",
        ]
        shell_cmd = " ".join(server_args)
        self.proc = await asyncio.create_subprocess_exec(
            self.adb_path,
            "-s",
            self.config.serial,
            "shell",
            shell_cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        self._stderr_task = asyncio.create_task(self._drain_stderr())

        # 1) Connect video socket and consume the 1-byte dummy byte
        deadline = asyncio.get_running_loop().time() + 8.0
        last_err: Optional[Exception] = None
        while asyncio.get_running_loop().time() < deadline:
            if self.proc.returncode is not None:
                detail = "; ".join(self._stderr_lines[-5:]) or f"exit code {self.proc.returncode}"
                raise RuntimeError(f"scrcpy-server exited prematurely: {detail}")
            try:
                reader, writer = await asyncio.wait_for(
                    asyncio.open_connection("127.0.0.1", self.local_port),
                    timeout=1.0,
                )
                try:
                    dummy = await asyncio.wait_for(reader.readexactly(1), timeout=1.5)
                    if len(dummy) == 1:
                        self.reader = reader
                        self.writer = writer
                        break
                except (asyncio.IncompleteReadError, asyncio.TimeoutError, OSError) as exc:
                    last_err = exc
                    writer.close()
                    try:
                        await writer.wait_closed()
                    except Exception:
                        pass
            except (OSError, asyncio.TimeoutError) as exc:
                last_err = exc
            await asyncio.sleep(0.06)

        if self.reader is None:
            detail = "; ".join(self._stderr_lines[-5:]) or str(last_err or "timeout")
            await self.close()
            raise RuntimeError(f"Could not connect to scrcpy-server video socket: {detail}")

        # 2) Connect control socket (DesktopConnection.java accepts control immediately after video)
        if self.config.control:
            try:
                c_reader, c_writer = await asyncio.wait_for(
                    asyncio.open_connection("127.0.0.1", self.local_port),
                    timeout=5.0,
                )
                self.ctrl_reader = c_reader
                self.ctrl_writer = c_writer
                self._ctrl_drain_task = asyncio.create_task(self._drain_control_rx())
            except Exception as exc:
                await self.close()
                raise RuntimeError(f"Could not connect to scrcpy-server control socket: {exc}") from exc

        # 3) Video handshake: 64-byte device name + 4-byte codec id
        try:
            name_raw = await asyncio.wait_for(self.reader.readexactly(64), timeout=5.0)
            codec_raw = await asyncio.wait_for(self.reader.readexactly(4), timeout=5.0)
        except Exception as exc:
            await self.close()
            raise RuntimeError(f"scrcpy handshake failed: {exc}") from exc

        self.device_name = name_raw.split(b"\x00", 1)[0].decode("utf-8", errors="replace").strip()
        codec_id = struct.unpack(">I", codec_raw)[0]
        if codec_id in (0, 1):
            await self.close()
            raise RuntimeError(f"scrcpy-server disabled video stream (code={codec_id})")
        self.codec = CODEC_NAMES.get(codec_id, f"0x{codec_id:08x}")

        if self.config.control and self.config.turn_screen_off:
            await self.set_display_power(False)

        return {
            "deviceName": self.device_name,
            "codec": self.codec,
            "controlEnabled": bool(self.ctrl_writer is not None),
            "displayPower": self.display_power,
        }

    async def send_control_bytes(self, payload: bytes) -> bool:
        """Write raw scrcpy control message bytes (never logs sensitive payloads)."""
        if self._closed or self.ctrl_writer is None:
            return False
        async with self._ctrl_lock:
            if self._closed or self.ctrl_writer is None:
                return False
            self.ctrl_writer.write(payload)
            await self.ctrl_writer.drain()
            return True

    async def send_touch_normalized(
        self,
        action: int,
        nx: float,
        ny: float,
        *,
        pointer_id: int = POINTER_ID_GENERIC_FINGER,
        pressure: float = 1.0,
        action_button: int = 0,
        buttons: int = 0,
    ) -> bool:
        if self.video_width <= 0 or self.video_height <= 0:
            return False
        cx = max(0.0, min(1.0, float(nx)))
        cy = max(0.0, min(1.0, float(ny)))
        x = int(round(cx * self.video_width))
        y = int(round(cy * self.video_height))
        msg = encode_inject_touch(
            action=action,
            pointer_id=pointer_id,
            x=x,
            y=y,
            screen_width=self.video_width,
            screen_height=self.video_height,
            pressure=pressure,
            action_button=action_button,
            buttons=buttons,
        )
        return await self.send_control_bytes(msg)

    async def send_scroll_normalized(
        self,
        nx: float,
        ny: float,
        h_scroll: float,
        v_scroll: float,
        buttons: int = 0,
    ) -> bool:
        if self.video_width <= 0 or self.video_height <= 0:
            return False
        cx = max(0.0, min(1.0, float(nx)))
        cy = max(0.0, min(1.0, float(ny)))
        x = int(round(cx * self.video_width))
        y = int(round(cy * self.video_height))
        msg = encode_inject_scroll(
            x=x,
            y=y,
            screen_width=self.video_width,
            screen_height=self.video_height,
            h_scroll=h_scroll,
            v_scroll=v_scroll,
            buttons=buttons,
        )
        return await self.send_control_bytes(msg)

    async def send_keycode(self, keycode: int, *, action: Optional[int] = None, meta_state: int = 0) -> bool:
        if action is None:
            ok1 = await self.send_control_bytes(encode_inject_keycode(ACTION_DOWN, keycode, 0, meta_state))
            ok2 = await self.send_control_bytes(encode_inject_keycode(ACTION_UP, keycode, 0, meta_state))
            return ok1 and ok2
        return await self.send_control_bytes(encode_inject_keycode(action, keycode, 0, meta_state))

    async def send_text(self, text: str) -> bool:
        if not text:
            return True
        chunk = ""
        for ch in text:
            if len((chunk + ch).encode("utf-8")) > INJECT_TEXT_MAX_BYTES:
                if not await self.send_control_bytes(encode_inject_text(chunk)):
                    return False
                chunk = ch
            else:
                chunk += ch
        if chunk:
            return await self.send_control_bytes(encode_inject_text(chunk))
        return True

    async def send_back_or_screen_on(self) -> bool:
        ok1 = await self.send_control_bytes(encode_back_or_screen_on(ACTION_DOWN))
        ok2 = await self.send_control_bytes(encode_back_or_screen_on(ACTION_UP))
        return ok1 and ok2

    async def set_display_power(self, on: bool) -> bool:
        ok = await self.send_control_bytes(encode_set_display_power(on))
        if ok:
            self.display_power = bool(on)
        return ok

    async def rotate_device(self) -> bool:
        return await self.send_control_bytes(encode_empty_control(TYPE_ROTATE_DEVICE))

    async def expand_notifications(self) -> bool:
        return await self.send_control_bytes(encode_empty_control(TYPE_EXPAND_NOTIFICATION_PANEL))

    async def collapse_panels(self) -> bool:
        return await self.send_control_bytes(encode_empty_control(TYPE_COLLAPSE_PANELS))

    async def packets(self) -> AsyncIterator[SessionMeta | VideoPacket]:
        """Yield SessionMeta and VideoPacket records from the live scrcpy stream."""
        if self.reader is None:
            raise RuntimeError("ScrcpySession has not been started")
        while not self._closed:
            try:
                hdr = await self.reader.readexactly(12)
            except asyncio.IncompleteReadError:
                break
            kind, fields = parse_scrcpy_header(hdr)
            if kind == "session":
                width, height, is_resize = fields
                self.video_width = width
                self.video_height = height
                yield SessionMeta(width=width, height=height, is_client_resize=bool(is_resize))
                continue
            pts_us, is_config, is_keyframe, packet_size = fields
            if packet_size <= 0 or packet_size > 16 * 1024 * 1024:
                raise RuntimeError(f"Invalid scrcpy packet size: {packet_size}")
            try:
                payload = await self.reader.readexactly(packet_size)
            except asyncio.IncompleteReadError:
                break
            yield VideoPacket(
                pts_us=pts_us,
                is_config=bool(is_config),
                is_keyframe=bool(is_keyframe),
                data=payload,
            )

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True

        for w in (self.ctrl_writer, self.writer):
            if w is not None:
                try:
                    w.close()
                    await asyncio.wait_for(w.wait_closed(), timeout=1.0)
                except Exception:
                    pass
        self.ctrl_writer = None
        self.ctrl_reader = None
        self.writer = None
        self.reader = None

        for task in (self._ctrl_drain_task, self._stderr_task):
            if task is not None:
                task.cancel()
                try:
                    await task
                except Exception:
                    pass
        self._ctrl_drain_task = None
        self._stderr_task = None

        if self.proc is not None:
            if self.proc.returncode is None:
                try:
                    self.proc.terminate()
                    await asyncio.wait_for(self.proc.wait(), timeout=2.0)
                except Exception:
                    try:
                        self.proc.kill()
                        await asyncio.wait_for(self.proc.wait(), timeout=2.0)
                    except Exception:
                        pass
            self.proc = None

        if self.local_port is not None:
            port = self.local_port
            self.local_port = None
            try:
                await _run_adb(
                    self.adb_path,
                    "-s",
                    self.config.serial,
                    "forward",
                    "--remove",
                    f"tcp:{port}",
                    timeout=5.0,
                )
            except Exception:
                pass
