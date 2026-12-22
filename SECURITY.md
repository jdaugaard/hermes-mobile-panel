# Security & Trust Boundary Documentation

Hermes Mobile Panel is designed for local-first, human-in-the-loop collaboration with an Android device connected to a Hermes Agent host. This document states clearly what **is** technically enforced and where the trust boundary ends.

## Transport & Authentication

- **Zero extra exposed ports:** Video and control traffic ride the existing authenticated Hermes gateway connection (local loopback or encrypted remote HTTPS/WSS behind OAuth/token auth).
- **Single-use WebSocket tickets:** Every live stream mints a short-lived, single-use Hermes plugin WebSocket ticket (`POST /api/plugins/hermes-mobile-panel/stream/ticket`) redeemed once by `PluginApiWebSocketGate` via `Sec-WebSocket-Protocol: hermes-plugin-v1, hermes-plugin-ticket.<ticket>`. Tickets are never placed in URL query strings.
- **No cloud relay, no telemetry:** All video frames flow directly from ADB on the Hermes host to the authenticated Hermes Desktop / Webapp client. Nothing is recorded to disk or sent to third parties.
- **Ephemeral ADB forwards:** Each stream uses a random 31-bit `scid` and `adb forward tcp:0` bound to `127.0.0.1`, removed immediately on disconnect.
- **Pinned server binary checksum:** Auto-downloaded `scrcpy-server-v5.1` is verified against its SHA-256 digest before ever being pushed to the Android device.

## Operating Modes & Private Mode Enforcement

### Agent Mode (`agent`)
The agent may use companion tools (such as `phone_exec` from Phone Harness) while the user watches in real time.

### Takeover Mode (`takeover`)
The user assumes manual control. The plugin's `pre_tool_call` hook blocks:
- `phone_exec`
- `terminal` and `execute_code` calls referencing `adb`, `scrcpy`, `phone_harness`, `5037`, `27183`, or `app_process`.

### Private Mode (`private`)
Designed for passwords, 2FA/OTP codes, payment approvals, and other sensitive interactions.

**Technically enforced inside Hermes:**
1. **`pre_tool_call` lockout:** Hard-blocks `phone_exec`, `terminal`, `execute_code`, `vision_analyze`, and `computer_use` globally across Hermes while any device is in Private Mode (preventing both direct phone access and Desktop screen captures of the Mobile Panel).
2. **No agent self-unlock:** `phone_resume` and `ControlStateStore.set_mode(..., updated_by="agent")` refuse to exit `private` or `takeover` mode. Only an explicit human action through the authenticated Desktop/Webapp UI (`POST /mode` or `POST /handover/<id>/complete`) can return control to `agent` mode.
3. **Fail-closed timeouts & cancellations:** If a handover expires or is cancelled, control stays paused and never silently reverts to `agent` mode.
4. **Keyboard isolation from chat:** Clicking the Android screen focuses an isolated, off-screen `<textarea>` inside a `data-terminal="true"` container that blocks Hermes Desktop's type-to-focus handler, stops event propagation, and immediately clears its DOM value (`value = ""`) so sensitive characters never leak into the chat composer or stay in DOM memory.
5. **No clipboard sync:** `scrcpy-server` is always launched with `clipboard_autosync=false`.
6. **No input logging or recording:** Keystrokes and injected text are never logged, and H.264 frames are never recorded to disk or forwarded to the model.
7. **Foreground app telemetry suppressed:** `GET /device-info` skips window/foreground-app inspection while Private Mode is active.

**Honest limitations (what Private Mode does NOT isolate):**
- **OS-level host boundary:** If another process outside Hermes runs as the same OS user on the host where `adb` listens (`127.0.0.1:5037`), or if a user disables the `hermes-mobile-panel` plugin hook, ADB itself is not OS-isolated from that host user.
- **Browser / Electron renderer trust:** Like all Hermes Desktop disk plugins, `desktop/plugin.js` runs in the renderer realm with normal app privileges (no external scripts or remote imports are permitted by `hermes plugins validate`).
- **Android `FLAG_SECURE`:** Banking apps, password managers, and DRM surfaces set Android `FLAG_SECURE`, causing `scrcpy-server` to render a black screen. Hermes Mobile Panel **never** attempts to bypass `FLAG_SECURE`. Complete those interactions on the physical Android device, then click **I've logged in · Return control**.
- **Dedicated unlocked Android device guidance:** If you dedicate an unlocked phone to an agent, keep banking apps, government eIDs, password managers, and primary personal accounts off that device.

## Reporting a Security Issue

Please do **not** open a public issue with exploit details or sensitive logs. Report security concerns privately via GitHub Security Advisories on the repository (or contact the maintainer directly) with reproduction steps and affected versions.
