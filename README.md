# Hermes Mobile Panel (`hermes-mobile-panel`)

Live Android screen mirroring, interactive mouse/keyboard control, and human-agent handover directly inside **Hermes Desktop** (Windows, macOS, Linux) and **Hermes Webapp** — with zero Hermes core forks, zero extra open ports, and zero cloud relays.

## Screenshots

<table>
  <tr>
    <td align="center" valign="top">
      <img src="docs/assets/mobile-panel-live.png" alt="Hermes Mobile Panel live Android screen mirroring inside Hermes Desktop" width="320" /><br />
      <sub>Live H.264 Android mirroring, control bar, and hardware navigation inside Hermes Desktop</sub>
    </td>
    <td align="center" valign="top">
      <img src="docs/assets/handover-card.png" alt="Interactive Private Mode human-agent handover card in Hermes chat" width="360" /><br />
      <sub>Inline Private Mode handover card with tool lockout and one-click return of control</sub>
    </td>
  </tr>
</table>

## What It Does

Ask Hermes to perform a task on an Android phone (e.g. installing an app and checking offers) alongside [`phone-harness`](https://github.com/phone-harness/phone-harness). When Hermes hits a login screen or 2FA prompt:

1. Hermes calls `phone_request_handover` and enters **Private Mode**.
2. The right-hand **Mobile Panel** opens and connects to the live Android screen.
3. An interactive handover card appears directly in the chat transcript.
4. Hermes's `pre_tool_call` hook locks out `phone_exec`, `terminal`, `execute_code`, `vision_analyze`, and `computer_use` while keyboard input is isolated from the chat composer.
5. You sign in with your mouse and keyboard directly inside Hermes, then click **I've logged in · Return control**.
6. Hermes automatically resumes from the current app state.

You can also open and control the Android device independently at any time — **Phone Harness is completely optional**.

## Features

- **Live H.264 mirroring (`WebCodecs`):** Low-latency hardware-accelerated decoding onto `<canvas>` over Hermes's own authenticated HTTPS/WSS gateway using `scrcpy-server` v5.1.
- **Full interactive control:** Mouse tap, long-press, drag/swipe, scroll wheel, right-click Back, isolated Unicode keyboard input & paste, Android nav bar (`Back`, `Home`, `Recents`, `Rotate`, `Power`, `Notifications`, `Vol-`, `Vol+`), and **physical OLED screen-off mirroring (`OLED Off`)**.
- **Human-in-the-loop handover & enforced Private Mode:** 6 agent tools (`phone_view_open`, `phone_view_close`, `phone_get_control_state`, `phone_request_handover`, `phone_cancel_handover`, `phone_resume`), inline chat cards (`::hermes-mobile-panel-handover{id="..."}`), fail-closed timeouts/cancellations, and `pre_tool_call` lockout.
- **Native Desktop & Webapp polish:** Floating draggable pop-out viewer, fullscreen mode, collapsible device health drawer (battery, temp, Android OS, Wi-Fi, Phone Harness status, session timer), quality presets (`720p` → `Native · 60fps`), Settings page (`Settings → Plugins → Mobile Panel`), status bar chip, Command Palette commands, and rebindable keyboard shortcuts (`Ctrl+Shift+M` / `Cmd+Shift+M`).

## Compatibility Matrix

| Layer | Supported | Notes |
| --- | --- | --- |
| **Hermes Agent host** | Linux, macOS, Windows (`>= 0.21.6`) | Requires `adb` (Android Platform Tools) on the host where the Android phone is connected. |
| **Hermes Desktop** | Windows (MSIX / Store & standalone), macOS, Linux | Uses official `@hermes/plugin-sdk` + Chromium WebCodecs. |
| **Hermes Webapp** | Chrome, Edge, Safari 16.4+, Firefox 130+ | Served automatically from the host over HTTPS/WSS (`VideoDecoder` requires a secure context). |
| **Android device** | Android 8+ (verified on Android 16 / One UI 8.5) | Stock Android, locked bootloader, no root required. USB or TCP ADB debugging enabled. |
| **scrcpy server** | `scrcpy-server-v5.1` (Apache-2.0) | Downloaded on demand and verified via pinned SHA-256, or configured via `scrcpy_server_path`. |
| **Phone Harness** | Optional companion (`>= 0.3.x`) | Not required for manual mirroring/control; paired automatically for AI-driven Android tasks. |

## Quickstart

### 1. Single-Host Setup (Desktop & Gateway on the same machine)

```bash
git clone https://github.com/jdaugaard/hermes-mobile-panel ~/.hermes/plugins/hermes-mobile-panel
hermes plugins enable hermes-mobile-panel --no-allow-tool-override
hermes gateway restart
```

In Hermes Desktop, press **Ctrl+K → Reload desktop plugins** (or restart Desktop) and press **Ctrl+Shift+M** (or click **Phone** in the bottom-right status bar).

### 2. Split-Host / Remote Gateway Setup (e.g. Linux server + Windows/macOS Desktop)

1. **On the Hermes host** (where the Android phone is plugged in via USB ADB):
   ```bash
   git clone https://github.com/jdaugaard/hermes-mobile-panel ~/.hermes/plugins/hermes-mobile-panel
   hermes plugins enable hermes-mobile-panel --no-allow-tool-override
   hermes gateway restart
   ```
   *(Optional: if you use messaging/cron platforms and want the 6 `phone_*` agent tools restricted to Desktop & CLI, run `hermes tools disable --platform <platform> hermes-mobile-panel` for each non-Desktop platform.)*
2. **On your client:**
   - **Hermes Webapp (browser):** Nothing to copy — the gateway serves `desktop/plugin.js` automatically.
   - **Hermes Desktop:** Copy `desktop/plugin.js` into your local Desktop plugins directory:
     - **Windows (Microsoft Store / MSIX):** `%LOCALAPPDATA%\hermes\desktop-plugins\hermes-mobile-panel\plugin.js`
     - **macOS / Linux / standalone Windows:** `~/.hermes/desktop-plugins/hermes-mobile-panel/plugin.js`

## Configuration

All settings are optional and have sensible defaults. See [`examples/config.yaml`](./examples/config.yaml) for a documented `~/.hermes/config.yaml` snippet, or configure viewer preferences directly in **Settings → Plugins → Mobile Panel**.

## Documentation

- [`docs/ARCHITECTURE.md`](./docs/ARCHITECTURE.md) — Transport flow, scrcpy v5.1 binary protocol, ticket auth, and Private Mode enforcement
- [`SECURITY.md`](./SECURITY.md) — Threat model, technically enforced guarantees, honest trust boundaries, and `FLAG_SECURE`
- [`docs/TROUBLESHOOTING.md`](./docs/TROUBLESHOOTING.md) — Common ADB, WebCodecs, remote-gateway, and platform fixes
- [`CONTRIBUTING.md`](./CONTRIBUTING.md) — Local development workflow, test suite, and PR checklist
- [`CHANGELOG.md`](./CHANGELOG.md) — Release history

## Uninstall & Cleanup

```bash
hermes plugins disable hermes-mobile-panel
rm -rf ~/.hermes/plugins/hermes-mobile-panel ~/.hermes/plugin-data/hermes-mobile-panel
```

On remote Desktop workstations, remove `<desktop-plugins>/hermes-mobile-panel/`. On the Android device, optionally run `adb shell rm -f /data/local/tmp/hermes-mobile-panel-scrcpy.jar`.

## License

MIT — see [`LICENSE`](./LICENSE) and [`THIRD_PARTY_NOTICES.md`](./THIRD_PARTY_NOTICES.md).
