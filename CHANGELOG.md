# Changelog

All notable changes to **Hermes Mobile Panel** are documented in this file.

## [0.3.0] — 2026-12-22

### Security
- **Keyboard isolation fix:** Clicking the Android canvas now focuses an isolated, off-screen `<textarea>` keyboard sink inside a `data-terminal="true"` container, preventing Hermes Desktop's global type-to-focus handler from leaking typed characters or passwords into the chat composer.
- **Desktop capture lockout in Private Mode:** Added `computer_use` to `PRIVATE_MODE_BLOCKED_TOOLS` so agents cannot capture Desktop screenshots of the Mobile Panel while Private Mode is active.

### Added
- Floating draggable & resizable **Pop-Out Mode** with one-click re-docking.
- **Fullscreen Mode** preserving both live video and the Android navigation toolbar (`Esc` exits fullscreen).
- Collapsible **Device Health Drawer** showing battery, charging state, temperature, Android version, Wi-Fi status, Phone Harness availability, live session duration, decoder hardware acceleration, and Private-Mode-aware foreground app status.
- Dedicated **Settings page** (`Settings → Plugins → Mobile Panel`) for default quality profile (including **`Native · 60fps`**), auto-connect on open, start with physical OLED screen off, auto-reconnect, and host diagnostics.
- Native rebindable keyboard shortcuts (`Ctrl+Shift+M` / `Cmd+Shift+M` to open Mobile Panel; optional keybinds and Command Palette entries for Toggle Private Mode and Toggle Physical Screen).
- Offline REST API test suite (`tests/test_plugin_api.py`), GitHub Actions CI, PR/issue templates, `docs/ARCHITECTURE.md`, `docs/TROUBLESHOOTING.md`, `CONTRIBUTING.md`, and `examples/config.yaml`.

### Fixed
- Handover auto-resume now falls back cleanly to the active composer when returning control from either the inline chat card or the Mobile Panel banner.

## [0.2.0] — 2026-12-22

### Added
- **Phase 2 (Interactive Control):** Dual-socket `scrcpy-server-v5.1` binary control channel supporting touch, long-press, drag/swipe, scroll wheel, special keycodes, full UTF-8/Unicode text injection, Android navigation (`Back`, `Home`, `Recents`, `Rotate`, `Power`, `Notifications`, `Vol-`, `Vol+`), physical OLED screen-off mirroring (`SET_DISPLAY_POWER`), and ADB device health telemetry.
- **Phase 3 (Agent Handover & Enforced Private Mode):** Atomic `ControlStateStore` (`agent` / `takeover` / `private` modes with fail-closed timeout/cancel and anti-self-unlock), 6 agent tools (`phone_view_open`, `phone_view_close`, `phone_get_control_state`, `phone_request_handover`, `phone_cancel_handover`, `phone_resume`), global `pre_tool_call` lockout hook, interactive chat directive `::hermes-mobile-panel-handover{id="..."}`, and bundled skill.

## [0.1.0] — 2026-12-21

### Added
- **Phase 1 (Live Mirroring Proof of Concept):** Right-hand Mobile Panel pane, status bar chip, Command Palette action, SHA-256 verified `scrcpy-server-v5.1` manager with ephemeral `adb forward tcp:0` + random `scid`, single-use `PluginApiWebSocketGate` ticket auth, and hardware-accelerated WebCodecs `VideoDecoder` H.264 rendering onto `<canvas>`.
