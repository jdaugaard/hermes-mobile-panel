# Troubleshooting

## No Android device detected
- Run `adb devices -l` on the **Hermes host** (the machine running `hermes-gateway`, not necessarily your Desktop workstation).
- If the device shows `unauthorized`, unlock the phone and accept the **Allow USB debugging** prompt (check *Always allow from this computer*).
- If `adb` is not on the service `PATH`, set `plugins.entries.hermes-mobile-panel.settings.adb_path` in `~/.hermes/config.yaml` (or via **Settings → Plugins → Mobile Panel**) to the full path (e.g. `/usr/bin/adb`).

## Panel shows "No ready device" or old UI after updating
- **Frontend (`desktop/plugin.js`):** In Hermes Desktop, run **Ctrl+K → Reload desktop plugins** (or restart Desktop). On split-host setups, make sure you copied the latest `desktop/plugin.js` to your workstation's `desktop-plugins/hermes-mobile-panel/plugin.js`:
  - Windows Store / MSIX: `%LOCALAPPDATA%\hermes\desktop-plugins\hermes-mobile-panel\plugin.js`
  - macOS / Linux / standalone: `~/.hermes/desktop-plugins/hermes-mobile-panel/plugin.js`
- **Backend (`dashboard/*.py` / `__init__.py`):** Updating backend routes or agent tools requires restarting the Hermes gateway (`hermes gateway restart`, or **Ctrl+K → Restart gateway** in Desktop).

## Stream connects ("Live") but screen stays black
- **Phone screen asleep:** Tap the **Power** button in the bottom toolbar (or keep `power_on: true` in config) so Android emits its initial H.264 keyframe.
- **Android `FLAG_SECURE`:** Banking apps, password managers, DRM video, and some authentication dialogs deliberately block screen capture at the OS level, producing a black frame. Hermes Mobile Panel never bypasses `FLAG_SECURE` — complete that step directly on the physical Android device and click **I've logged in · Return control**.
- **Hardware decoder quirk:** The viewer automatically falls back from `prefer-hardware` → `no-preference` → `prefer-software` when configuring `VideoDecoder`. If a specific browser profile fails to decode H.264, try lowering the quality preset to `720p · 24fps` or testing in Chromium/Electron.

## WebCodecs `VideoDecoder` unavailable in Hermes Webapp
- Browsers expose `VideoDecoder` only in **secure contexts** (`https://` or `http://localhost`). Accessing Hermes Webapp over plain `http://<lan-ip>` will disable WebCodecs — use HTTPS (e.g. reverse proxy with TLS or Tailscale HTTPS) or localhost.

## WebSocket fails with code `1006` behind a reverse proxy
- Ensure your reverse proxy (Caddy, Nginx, Traefik) supports WebSocket upgrades (`Upgrade` / `Connection` headers) and forwards `Sec-WebSocket-Protocol` untouched to Hermes without buffering.

## Agent still blocked after closing a handover
- By design, **cancelling or timing out** a handover never automatically returns phone control to the agent (fail-closed safety). When a Private Mode handover times out, general tools (`terminal`, `execute_code`, `process_manage`, `browser_exec`, `vision_analyze`, `computer_use`) are released while phone control stays paused in Takeover Mode. Click **Agent** in the Mobile Panel's **Control** bar (or **Release** in the **Active Locks** section for offline/default devices) to re-enable agent access.

## Orphaned ADB forwards after a crash
- Inspect active forwards on the Hermes host with `adb forward --list` and remove any stale `localabstract:scrcpy_*` entry with `adb forward --remove tcp:<port>`.
