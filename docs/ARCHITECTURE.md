# Architecture

Hermes Mobile Panel is a unified Hermes plugin (backend + Desktop/Webapp frontend + agent tools + skill) with zero modifications to Hermes core.

## Component Topology

```text
┌──────────────────────────────────────────────────────────────────────┐
│ Hermes Desktop (Win/macOS/Linux) or Hermes Webapp (HTTPS Browser)    │
│                                                                      │
│  desktop/plugin.js  (Plain ESM, @hermes/plugin-sdk + React only)     │
│   ├─ Right-hand Mobile Panel (WebCodecs VideoDecoder -> <canvas>)    │
│   ├─ Isolated <textarea> keyboard sink inside [data-terminal="true"] │
│   ├─ Floating pop-out, fullscreen, device health drawer, settings    │
│   ├─ Status bar chip, Command Palette & rebindable keybinds          │
│   └─ Chat directive card ::hermes-mobile-panel-handover{id="..."}    │
└───────────────────────────────┬──────────────────────────────────────┘
                                │ Existing authenticated HTTPS + WSS
                                │ (single-use ticket via Sec-WebSocket-Protocol)
┌───────────────────────────────▼──────────────────────────────────────┐
│ Hermes Agent Host (Linux / macOS / Windows)                          │
│                                                                      │
│  __init__.py                                                         │
│   ├─ 6 agent tools (phone_view_*, phone_request_handover, ...)       │
│   ├─ pre_tool_call hook (Takeover + Private Mode lockout)            │
│   └─ Bundled skill registration (skills/hermes-mobile-panel/)        │
│                                                                      │
│  dashboard/control_state.py                                          │
│   └─ File-locked shared lock.json + profile-scoped handovers.json    │
│      + broadcast_plugin_event() push to connected Desktop clients    │
│                                                                      │
│  dashboard/plugin_api.py  (mounted at /api/plugins/hermes-mobile-panel)│
│   ├─ GET  /status, /device-info, /state, /handover/{id}              │
│   ├─ POST /mode, /handover/{id}/{complete|cancel}, /stream/ticket    │
│   └─ WS   /stream (binary H.264 downstream + JSON control upstream)  │
│                                                                      │
│  dashboard/scrcpy_bridge.py                                          │
│   ├─ Manages SHA-256 verified scrcpy-server-v5.1 binary              │
│   ├─ Ephemeral adb forward tcp:0 localabstract:scrcpy_<scid>         │
│   └─ Dual TCP sockets: video stream + scrcpy v5.1 binary control     │
└───────────────────────────────┬──────────────────────────────────────┘
                                │ USB or TCP ADB (127.0.0.1:5037)
┌───────────────────────────────▼──────────────────────────────────────┐
│ Android Device                                                       │
│  com.genymobile.scrcpy.Server (/data/local/tmp/hermes-mobile-panel-*)│
└──────────────────────────────────────────────────────────────────────┘
```

## Wire Protocols

### 1. WebSocket Authentication
1. Client sends `POST /api/plugins/hermes-mobile-panel/stream/ticket` over the normal authenticated Hermes REST channel.
2. Backend mints a short-lived single-use `PLUGIN_SOCKET` ticket and returns:
   - `wsPath`: `/api/plugins/hermes-mobile-panel/stream`
   - `protocols`: `["hermes-plugin-v1", "hermes-plugin-ticket.<ticket>"]`
3. Client resolves the sibling WebSocket URL via `resolveSiblingWsUrl(..., { stripGatewayCredential: true })` and connects with both subprotocols.
4. Hermes's `PluginApiWebSocketGate` validates and consumes the ticket once before handing the socket to `plugin_api.py`, which accepts with `subprotocol="hermes-plugin-v1"`.

### 2. Downstream Video Frames (Server → Client)
- **Text frames (JSON):** `ready`, `session` (width/height updates on rotation), `display_power`, `pong`, `error`.
- **Binary frames (H.264 Annex-B):** 9-byte big-endian header followed by raw H.264 bytes:
  - Byte `0`: bitmask (`1` = `FLAG_CONFIG` SPS/PPS, `2` = `FLAG_KEYFRAME`)
  - Bytes `1..8`: unsigned 64-bit presentation timestamp (`pts_us`)
  - Bytes `9..N`: Annex-B NAL payload

On the client, `FLAG_CONFIG` extracts `avc1.PPCCLL` from the SPS NAL unit and configures `VideoDecoder` with `optimizeForLatency: true` (preferring hardware acceleration, falling back cleanly to software if unavailable). Keyframes prepend the cached SPS/PPS config packet and draw decoded `VideoFrame`s straight to `<canvas>`.

### 3. Upstream Control Messages (Client → Server → scrcpy v5.1)
Client sends lightweight JSON events over the same WebSocket (`touch`, `scroll`, `text`, `key`, `nav`, `display_power`, `ping`, `disconnect`). `scrcpy_bridge.py` translates each message into scrcpy v5.1's exact big-endian binary control frames (`INJECT_TOUCH_EVENT` 32B, `INJECT_SCROLL_EVENT` 21B, `INJECT_KEYCODE` 14B, `INJECT_TEXT`, `BACK_OR_SCREEN_ON`, `SET_DISPLAY_POWER`, `ROTATE_DEVICE`, `EXPAND_NOTIFICATION_PANEL`) on the dedicated scrcpy control socket.

## Coexistence with Standalone scrcpy & Phone Harness
- Each stream uses a random 31-bit `scid` and `adb forward tcp:0` (OS-assigned loopback port), so it never collides with standalone `scrcpy` (default port `27183`).
- The server jar is pushed to an isolated device path (`/data/local/tmp/hermes-mobile-panel-scrcpy.jar`).
- Only one Mobile Panel stream runs per device serial at a time; opening a second viewer cleanly supersedes the first with WebSocket close code `4000` (which suppresses client auto-reconnect).
- `phone-harness` (`phone_exec`) shares the same ADB server seamlessly in Agent mode and is hard-blocked by `pre_tool_call` in Takeover and Private modes.
