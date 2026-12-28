# Hermes Mobile Panel (`hermes-mobile-panel`)

Live Android screen mirroring, interactive mouse/keyboard control, and human-agent handover directly inside **Hermes Desktop** (Windows, macOS, Linux) and **Hermes Webapp** — with zero Hermes core forks, zero extra open ports, and zero cloud relays.

## Screenshots

![Live H.264 Android screen mirroring inside Hermes Desktop](docs/assets/mobile-panel-live.png)

*Live H.264 Android mirroring, Agent/Takeover/Private controls, and hardware navigation inside Hermes Desktop.*

![Interactive Private Mode human-agent handover card in Hermes chat](docs/assets/handover-card.png)

*Inline Private Mode handover card with enforced tool lockout and one-click return of control.*

## Use Cases

- **Android App Developers & QA:** Build and install debug APKs (`adb install -r app-debug.apk`), watch Hermes test flows live right next to your code and chat, pop out the viewer, inspect UI changes in real time, and click **Takeover** whenever you want to tap through a screen manually. Works with both physical Android phones and local **Android Emulators** (`emulator-5554`).
- **Human-in-the-Loop Mobile Automation:** Pair with [`phone-harness`](https://github.com/phone-harness/phone-harness) so Hermes can operate mobile-only apps and hand over logins, 2FA prompts, or approvals safely in **Private Mode** without ever seeing your credentials.
- **Zero-Tunnel Remote Phone Control:** Operate a USB-attached Android device plugged into a remote Linux/macOS Hermes host from any Windows/macOS/Linux Desktop or HTTPS browser — reusing your existing authenticated Hermes gateway with no extra exposed ports.

## How Human-Agent Handover Works

Ask Hermes to perform a task on an Android phone alongside [`phone-harness`](https://github.com/phone-harness/phone-harness). When Hermes reaches a login screen or 2FA prompt:

1. Hermes calls `phone_request_handover` and enters **Private Mode**.
2. The right-hand **Mobile Panel** opens and connects to the live Android screen.
3. An interactive handover card appears directly in the chat transcript.
4. Hermes's `pre_tool_call` hook locks out `phone_exec`, `terminal`, `execute_code`, `process_manage`, `browser_exec`, `vision_analyze`, `computer_use`, and writes to the plugin's own state files while keyboard input is isolated from the chat composer.
5. You sign in with your mouse and keyboard directly inside Hermes, then click **I've logged in · Return control**.
6. Hermes automatically resumes from the current app state.

You can also open and control the Android device independently at any time — **Phone Harness is completely optional**.

## Features

- **Live H.264 mirroring (`WebCodecs`):** Low-latency hardware-accelerated decoding onto `<canvas>` over Hermes's own authenticated HTTPS/WSS gateway using `scrcpy-server` v5.1.
- **Full interactive control:** Mouse tap, long-press, drag/swipe, scroll wheel, right-click Back, isolated Unicode keyboard input & paste, Android nav bar (`Back`, `Home`, `Recents`, `Rotate`, `Power`, `Notifications`, `Vol-`, `Vol+`), and **physical OLED screen-off mirroring (`OLED Off`)**.
- **Human-in-the-loop handover & enforced Private Mode:** 6 agent tools (`phone_view_open`, `phone_view_close`, `phone_get_control_state`, `phone_request_handover`, `phone_cancel_handover`, `phone_resume`), inline chat cards (`::hermes-mobile-panel-handover{id="..."}`), fail-closed timeouts/cancellations, and `pre_tool_call` lockout.
- **Native Desktop & Webapp polish:** Floating draggable pop-out viewer, fullscreen mode, collapsible device health drawer (battery, temp, Android OS, Wi-Fi, Phone Harness status, session timer), quality presets (`720p` → `Native · 60fps`), Settings page (`Settings → Plugins → Mobile Panel`), status bar chip, Command Palette commands, and rebindable keyboard shortcuts (`Ctrl+Shift+M` / `Cmd+Shift+M`).

## Prerequisites (Host & Android Setup)

No root and no unlocked bootloader are required — stock Android works out of the box, as do Android Emulators.

### 1. On the Hermes Host (where the Android device connects)
Install **ADB (Android Platform Tools)**:
- **Debian / Ubuntu:** `sudo apt install adb`
- **macOS (Homebrew):** `brew install android-platform-tools`
- **Windows:** `winget install Google.PlatformTools` (or download Android SDK Platform Tools)

### 2. On Your Android Device (or Emulator)
- **Physical phone (USB or Wireless ADB):**
  1. Open **Settings → About phone** and tap **Build number** 7 times to enable **Developer options**.
  2. Open **Settings → Developer options** and turn on **USB debugging**.
  3. *(Samsung One UI)* If USB debugging is blocked, disable **Auto Blocker** under **Settings → Security and privacy → Auto Blocker**.
  4. Connect the phone to the Hermes host via USB (or pair over Wi-Fi with `adb pair` / `adb connect`), unlock the phone, and accept the **Allow USB debugging** prompt (*Always allow from this computer*).
  5. Verify on the Hermes host that `adb devices` lists your device as `device` (not `unauthorized` or `offline`).
- **Android Emulator:** Start any AVD from Android Studio / `emulator`; it automatically registers with `adb devices` (`emulator-5554`) and can be selected in the Mobile Panel dropdown.
- *(Optional tips for a dedicated 24/7 desk/CI phone: enable **Disable adb authorization timeout** in Developer options, set battery charge protection to 80%, and keep banking apps, government eIDs, and password managers off dedicated unlocked devices.)*

## Compatibility Matrix

| Layer | Supported | Notes |
| --- | --- | --- |
| **Hermes Agent host** | Linux, macOS, Windows (`>= 1.0.0`) | Requires `adb` (Android Platform Tools) on the host where the Android device is connected. |
| **Hermes Desktop** | Windows (MSIX / Store & standalone), macOS, Linux | Uses official `@hermes/plugin-sdk` + Chromium WebCodecs. |
| **Hermes Webapp** | Chrome, Edge, Safari 16.4+, Firefox 130+ | Served automatically from the host over HTTPS/WSS (`VideoDecoder` requires a secure context). |
| **Android device** | Android 8+ (verified on Android 16 / One UI 8.5) & Emulators | Stock Android, locked bootloader, no root required. USB or TCP ADB debugging enabled. |
| **iOS device** | Not supported yet | See [iOS Support](#ios-support) below — contributions from iOS 27+ device owners welcome. |
| **scrcpy server** | `scrcpy-server-v5.1` (Apache-2.0) | Downloaded on demand from official GitHub Releases and verified via pinned SHA-256, or configured via `scrcpy_server_path`. |
| **Phone Harness** | Optional companion (`>= 0.3.x`) | Not required for manual mirroring/control or APK testing; paired automatically for AI-driven Android tasks. |

### iOS Support

Hermes Mobile Panel is **Android-only** today because it isn't tested on iPhone hardware yet.

If you're interested in contributing iOS support, the target path is **iOS 27+ only** via Apple's CoreDevice / RemoteXPC services (e.g. [`pymobiledevice3`](https://github.com/doronz88/pymobiledevice3)): it runs cross-platform over `usbmuxd` with a no-root userspace tunnel, requires no Xcode or on-device app install, and provides live HEVC video (`displayservice`) plus touch/keyboard input (`universalhidservice`). WebDriverAgent for iOS 16–26 is intentionally out of scope due to Xcode signing/re-signing overhead and lower-quality MJPEG streaming. Note that iOS Simulators do not expose `displayservice` or `universalhidservice`, so development and verification require a real device.

[`DIYgod/pinky`](https://github.com/DIYgod/pinky) (Apache-2.0) has a working implementation and detailed engineering notes in [`docs/notes/ios.md`](https://github.com/DIYgod/pinky/blob/main/docs/notes/ios.md). See [`CONTRIBUTING.md`](./CONTRIBUTING.md#contributing-ios-support) for the contributor checklist and open an issue or PR if you have an iOS 27+ iPhone and want to collaborate on a backend.

## Installation

### 1. Single-Host Setup (Desktop & Gateway on the same machine)

```bash
hermes plugins install https://github.com/jdaugaard/hermes-mobile-panel
hermes plugins enable hermes-mobile-panel --no-allow-tool-override
hermes gateway restart
```

In Hermes Desktop, press **Ctrl+K → Reload desktop plugins** (or restart Desktop) and press **Ctrl+Shift+M** (or click **Phone** in the bottom-right status bar).

### 2. Split-Host / Remote Gateway Setup (e.g. Linux server + Windows/macOS Desktop)

1. **On the Hermes host** (where the Android device is connected via ADB):
   ```bash
   hermes plugins install https://github.com/jdaugaard/hermes-mobile-panel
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

## Disclosures

- Runs local `adb` commands on the Hermes host to list devices, read battery/device health, and forward a per-session loopback port (`adb forward tcp:0`).
- On first stream (unless `scrcpy_server_path` is provided), downloads `scrcpy-server-v5.1` from the official Genymobile GitHub Release and verifies its pinned SHA-256 checksum before pushing it to `/data/local/tmp/hermes-mobile-panel-scrcpy.jar`.
- Streams H.264 video and control events strictly over your existing authenticated Hermes gateway WebSocket — zero third-party relays, zero telemetry, zero video recording, and zero input logging.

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
