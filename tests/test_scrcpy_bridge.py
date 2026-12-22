"""Unit tests for scrcpy_bridge parsing and scrcpy v5.1 binary control encoders."""

from __future__ import annotations

import struct
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "dashboard"))

import scrcpy_bridge as sb  # noqa: E402


def test_parse_adb_devices():
    sample = """List of devices attached
EXAMPLE123456          device usb:1-4 product:demo model:Pixel_9 device:tokay transport_id:2
OFFLINE000001          offline
UNAUTH0000002          unauthorized
"""
    devices = sb.parse_adb_devices(sample)
    assert len(devices) == 3
    assert devices[0].serial == "EXAMPLE123456"
    assert devices[0].state == "device"
    assert devices[0].model == "Pixel 9"
    assert devices[0].transport_id == "2"
    assert devices[1].state == "offline"
    assert devices[2].state == "unauthorized"


def test_parse_scrcpy_session_header():
    flags = 0x80000000
    hdr = struct.pack(">III", flags, 576, 1280)
    kind, fields = sb.parse_scrcpy_header(hdr)
    assert kind == "session"
    assert fields == (576, 1280, 0)


def test_parse_scrcpy_session_header_client_resize():
    flags = 0x80000001
    hdr = struct.pack(">III", flags, 1280, 576)
    kind, fields = sb.parse_scrcpy_header(hdr)
    assert kind == "session"
    assert fields == (1280, 576, 1)


def test_parse_scrcpy_config_packet_header():
    pts_and_flags = sb.PACKET_FLAG_CONFIG
    hdr = struct.pack(">QI", pts_and_flags, 42)
    kind, fields = sb.parse_scrcpy_header(hdr)
    assert kind == "packet"
    assert fields == (0, 1, 0, 42)


def test_parse_scrcpy_keyframe_packet_header():
    pts = 1234567
    pts_and_flags = sb.PACKET_FLAG_KEY_FRAME | pts
    hdr = struct.pack(">QI", pts_and_flags, 8192)
    kind, fields = sb.parse_scrcpy_header(hdr)
    assert kind == "packet"
    assert fields == (pts, 0, 1, 8192)


def test_parse_scrcpy_delta_packet_header():
    pts = 2345678
    hdr = struct.pack(">QI", pts, 1024)
    kind, fields = sb.parse_scrcpy_header(hdr)
    assert kind == "packet"
    assert fields == (pts, 0, 0, 1024)


def test_encode_inject_keycode():
    raw = sb.encode_inject_keycode(sb.ACTION_DOWN, sb.KEYCODE_HOME, repeat=0, meta_state=0)
    assert len(raw) == 14
    t, act, kc, rep, meta = struct.unpack(">BBiii", raw)
    assert (t, act, kc, rep, meta) == (sb.TYPE_INJECT_KEYCODE, 0, 3, 0, 0)


def test_encode_inject_text_unicode():
    raw = sb.encode_inject_text("Hej æøå")
    t, length = struct.unpack_from(">BI", raw, 0)
    assert t == sb.TYPE_INJECT_TEXT
    payload = raw[5:]
    assert len(payload) == length
    assert payload.decode("utf-8") == "Hej æøå"


def test_encode_inject_touch_32_bytes():
    raw = sb.encode_inject_touch(
        sb.ACTION_DOWN,
        sb.POINTER_ID_GENERIC_FINGER,
        295,
        640,
        590,
        1280,
        pressure=1.0,
    )
    assert len(raw) == 32
    t, act, pid, x, y, sw, sh, p, ab, btns = struct.unpack(">BBqiiHHHII", raw)
    assert (t, act, pid, x, y, sw, sh, p, ab, btns) == (
        sb.TYPE_INJECT_TOUCH_EVENT,
        0,
        -2,
        295,
        640,
        590,
        1280,
        0xFFFF,
        0,
        0,
    )


def test_encode_inject_touch_up_zero_pressure():
    raw = sb.encode_inject_touch(sb.ACTION_UP, -2, 10, 20, 590, 1280, pressure=1.0)
    _, act, _, _, _, _, _, p, _, _ = struct.unpack(">BBqiiHHHII", raw)
    assert act == sb.ACTION_UP
    assert p == 0


def test_encode_inject_scroll_21_bytes():
    raw = sb.encode_inject_scroll(100, 200, 590, 1280, h_scroll=0.0, v_scroll=-4.0)
    assert len(raw) == 21
    t, x, y, sw, sh, h, v, btns = struct.unpack(">BiiHHhhI", raw)
    assert (t, x, y, sw, sh, h, btns) == (sb.TYPE_INJECT_SCROLL_EVENT, 100, 200, 590, 1280, 0, 0)
    # -4 / 16 = -0.25 -> -0.25 * 32768 = -8192
    assert v == -8192


def test_encode_display_power_and_nav():
    assert sb.encode_set_display_power(False) == bytes([10, 0])
    assert sb.encode_set_display_power(True) == bytes([10, 1])
    assert sb.encode_back_or_screen_on(0) == bytes([4, 0])
    assert sb.encode_empty_control(sb.TYPE_ROTATE_DEVICE) == bytes([11])
