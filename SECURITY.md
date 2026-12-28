# Security & Trust Boundary Documentation

Hermes Mobile Panel is designed for local-first, human-in-the-loop collaboration with an Android device connected to a Hermes Agent host. This document states clearly what **is** technically enforced, which exact tools are and are not blocked, and where the trust boundary ends.

## Transport & Authentication

- **Zero extra exposed ports:** Video and control traffic ride the existing authenticated Hermes gateway connection (local loopback or encrypted remote HTTPS/WSS behind OAuth/token auth).
- **Single-use WebSocket tickets:** Every live stream mints a short-lived, single-use Hermes plugin WebSocket ticket (`POST /api/plugins/hermes-mobile-panel/stream/ticket`) redeemed once by `PluginApiWebSocketGate` via `Sec-WebSocket-Protocol: hermes-plugin-v1, hermes-plugin-ticket.<ticket>`. Tickets are never placed in URL query strings.
- **No cloud relay, no telemetry:** All video frames flow directly from ADB on the Hermes host to the authenticated Hermes Desktop / Webapp client. Nothing is recorded to disk or sent to third parties.
- **Ephemeral ADB forwards:** Each stream uses a random 31-bit `scid` and `adb forward tcp:0` bound to `127.0.0.1`, removed immediately on disconnect.
- **Pinned server binary checksum:** Auto-downloaded `scrcpy-server-v5.1` is verified against its SHA-256 digest before ever being pushed to the Android device.

## State Isolation, File Locking & Fail-Closed Reads

- **Profile-scoped handover details vs. minimal shared lock:**
  - The shared host lock (`<HERMES_ROOT>/plugin-data/hermes-mobile-panel/lock.json`) stores **only** device serial, control mode (`agent`, `takeover`, `private`), timestamps, `updated_by`, and `private_expires_at`. It never stores handover reasons, instructions, session IDs, or profile details.
  - Handover reasons, instructions, notes, and session IDs are stored strictly inside the active profile (`<ACTIVE_HERMES_HOME>/plugin-data/hermes-mobile-panel/handovers.json`).
- **Cross-thread & cross-process file locking:** Every read and read-modify-write acquires a sibling `.lock` file (`fcntl.flock` on POSIX / `msvcrt.locking` on Windows) so the agent plugin (`__init__.py`), dashboard backend (`dashboard/plugin_api.py`), and concurrent workers cannot overwrite each other's updates.
- **Fail-closed on unreadable, corrupt, or missing state:** If `lock.json` cannot be read, parsed, or validated (e.g., permission error, truncated JSON, missing `devices` or `mode` fields, or unknown mode) — or if `lock.json` goes missing after prior lock or handover state exists — `ControlStateStore` raises `ControlStateError` and `_on_pre_tool_call` fails closed by blocking the full Private Mode tool set rather than falling back to `agent` mode.
- **Session-scoped handover events:** Handover events carrying reasons, instructions, or handover records (`panel.open` / `state.changed`) are emitted strictly to the owning session's viewers via `emit_plugin_session_event`, never broadcast globally across other sessions or profiles. Cross-window lock sync emits only device/mode state.

## Handover Reachability & Timeout Behavior

- **Refused when nobody can respond:** `phone_request_handover` checks before acquiring any lock that:
  1. The turn is **not** running inside a scheduled cron job, delegated subagent child, detached fork, automated wake (`process_notification` / `delegation_result` / `kanban_wake`), messaging chat (WhatsApp, Telegram, Discord, Slack, etc.), or non-GUI CLI/TUI session.
  2. At least one live **Hermes Desktop or Webapp** client is currently attached to the session (`session_viewers()`).
  3. `adb` is available and an authorized Android device (`state == "device"`, matching the requested serial if provided) is connected.
  4. The request does **not** weaken an active Private Mode lock (e.g., `private` → `takeover`) or shorten an active/indefinite Private Mode lock's expiry.
- **Safe timeout downgrade:** When a `private` handover expires (`timeout_seconds`, 30–3600s), the device lock automatically transitions from `private` to `takeover`. General tools (`terminal`, `execute_code`, `process_manage`, `browser_exec`, `vision_analyze`, `computer_use`) are released so Hermes is never blocked indefinitely, while phone control stays paused until the user explicitly returns control to `agent` mode.

## Operating Modes & Exact Tool Enforcement Matrix

### Always Blocked (All Modes)
- **`write_file` and `patch`** (including find-and-replace, V4A `Update`/`Add`/`Delete`/`Move`/`Copy` headers with or without whitespace after `***`, unified/git diff headers, ancestor directory deletes/moves, and symlinked paths) targeting `hermes-mobile-panel`'s state/lock directory (`plugin-data/hermes-mobile-panel/`, including `lock.json`, `handovers.json`, legacy `state.json`, and lockfiles).

### Agent Mode (`agent`)
The agent may use companion tools (such as `phone_exec` from Phone Harness) while the user watches in real time. Only direct `write_file`/`patch` writes to this plugin's state/lock files are blocked.

### Takeover Mode (`takeover`)
The user assumes manual control (or a Private Mode handover has timed out or been cancelled by the user). The plugin's `pre_tool_call` hook blocks:
- `phone_exec`
- `terminal`, `execute_code`, `process_manage`, and `browser_exec` calls whose serialized arguments reference `adb`, `scrcpy`, `phone-harness`/`phone_harness`, ports `5037` or `27183`, `app_process`, or `hermes-mobile-panel`'s state/lock files.
- `write_file` and `patch` targeting `hermes-mobile-panel`'s state/lock files.

Unrelated `terminal`, `execute_code`, `process_manage`, `browser_exec`, `vision_analyze`, and `computer_use` calls remain **allowed** in Takeover Mode.

### Private Mode (`private`)
Designed for passwords, 2FA/OTP codes, payment approvals, and other sensitive interactions.

**Technically enforced inside Hermes:**
1. **`pre_tool_call` hard lockout:** While any device is in `private` mode (or the lock file is unreadable/corrupt/missing unexpectedly), the hook hard-blocks:
   - `phone_exec` (Phone Harness)
   - `terminal`
   - `execute_code`
   - `process_manage`
   - `browser_exec` (runs full Python with stdlib)
   - `vision_analyze`
   - `computer_use`
   - `write_file` and `patch` targeting `hermes-mobile-panel`'s state/lock files
2. **No agent self-unlock or weakening:** `phone_resume`, `ControlStateStore.set_mode(..., updated_by="agent")`, and `phone_request_handover` refuse to transition `private`/`takeover` back to `agent`, downgrade `private` to `takeover`, or shorten an active/manual Private Mode expiry. Calling `phone_get_control_state` or `phone_resume` without a serial reports any outstanding locked device. Only an explicit human action through the authenticated Desktop/Webapp UI (`POST /mode` or `POST /handover/<id>/complete`) can return control to `agent` mode (including releasing offline or `__default__` locks).
3. **Keyboard isolation from chat:** Clicking the Android screen focuses an isolated, off-screen `<textarea>` inside a `data-terminal="true"` container that blocks Hermes Desktop's type-to-focus handler, stops event propagation, and immediately clears its DOM value (`value = ""`) so sensitive characters never leak into the chat composer or stay in DOM memory.
4. **No clipboard sync:** `scrcpy-server` is always launched with `clipboard_autosync=false`.
5. **No input logging or recording:** Keystrokes and injected text are never logged, and H.264 frames are never recorded to disk or forwarded to the model.
6. **Foreground app telemetry suppressed:** `GET /device-info` skips window/foreground-app inspection while Private Mode is active (and fails closed if the lock file cannot be read).

## What Is NOT Blocked (Honest Limitations)

- **Other plugins' phone or Android tools:** The `pre_tool_call` blocklist explicitly covers `phone_exec` (from `phone-harness`) plus built-in shell/code/process/browser-Python/vision/desktop-control tools. Tools registered under other names by third-party or custom phone/Android plugins or MCP servers (for example `hermes-mobile`, `hermes-android`, `android-emulator`, or custom ADB MCP servers) are **not** automatically intercepted by name. Disable or restrict untrusted phone plugins if you require strict Private Mode isolation across them.
- **Non-shell / non-vision Hermes tools in Private Mode:** Built-in read/web/memory/chat tools such as `read_file`, `search_files`, `web_search`, `web_extract`, `memory`, `clarify`, and unrelated MCP tools remain callable during Private Mode.
- **Pre-existing background PTY sessions in Takeover Mode:** Private Mode hard-blocks `process_manage` completely. In Takeover Mode (where `process_manage` is filtered by ADB/scrcpy/state keywords), writing arbitrary input to an already-open interactive PTY without mentioning those keywords is not intercepted.
- **OS-level host boundary:** If another process outside Hermes runs as the same OS user on the host where `adb` listens (`127.0.0.1:5037`), or if a user disables the `hermes-mobile-panel` plugin hook, ADB itself is not OS-isolated from that host user.
- **Browser / Electron renderer trust:** Like all Hermes Desktop disk plugins, `desktop/plugin.js` runs in the renderer realm with normal app privileges (no external scripts or remote imports are permitted by `hermes plugins validate`).
- **Android `FLAG_SECURE`:** Banking apps, password managers, and DRM surfaces set Android `FLAG_SECURE`, causing `scrcpy-server` to render a black screen. Hermes Mobile Panel **never** attempts to bypass `FLAG_SECURE`. Complete those interactions on the physical Android device, then click **I've logged in · Return control**.
- **Dedicated unlocked Android device guidance:** If you dedicate an unlocked phone to an agent, keep banking apps, government eIDs, password managers, and primary personal accounts off that device.

## Reporting a Security Issue

Please do **not** open a public issue with exploit details or sensitive logs. Report security concerns privately via GitHub Security Advisories on the repository (or contact the maintainer directly) with reproduction steps and affected versions.
