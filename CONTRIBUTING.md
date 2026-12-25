# Contributing to Hermes Mobile Panel

Pull requests, bug reports, and device compatibility reports are welcome.

## Local Development Setup

1. Clone the repository and symlink it into your Hermes plugins directory:
   ```bash
   git clone https://github.com/jdaugaard/hermes-mobile-panel
   ln -sfn "$(pwd)/hermes-mobile-panel" ~/.hermes/plugins/hermes-mobile-panel
   hermes plugins enable hermes-mobile-panel --no-allow-tool-override
   ```
2. On split-host setups (remote Hermes gateway + local Desktop workstation), copy or sync `desktop/plugin.js` to your Desktop plugins directory:
   - Windows (Store / MSIX): `%LOCALAPPDATA%\hermes\desktop-plugins\hermes-mobile-panel\plugin.js`
   - macOS / Linux / standalone: `~/.hermes/desktop-plugins/hermes-mobile-panel/plugin.js`
3. Reload changes:
   - Frontend (`desktop/plugin.js`): **Ctrl+K → Reload desktop plugins** in Hermes Desktop (hot-reloads automatically).
   - Backend (`dashboard/*.py`, `__init__.py`, `plugin.yaml`): `hermes gateway restart` (or **Ctrl+K → Restart gateway**).

## Running Tests & Validation

```bash
# Python unit & API tests (no physical Android phone required)
pytest -q

# Desktop plugin syntax check
node --check desktop/plugin.js

# Official Hermes plugin validator (run on a machine with Hermes installed)
hermes plugins validate .
```

## Guardrails for Contributors

Please keep these invariants intact in every PR:

1. **No Hermes core forks:** Everything must work through official Hermes plugin surfaces.
2. **Allowed Desktop ESM imports only:** `desktop/plugin.js` is loaded uncompiled by Hermes Desktop and Hermes Webapp. Import **only** from `@hermes/plugin-sdk`, `react`, and `react/jsx-runtime`. Never import Node built-ins, raw external URLs, or npm packages directly.
3. **Theme tokens only:** Use Hermes CSS theme variables (`var(--ui-*)`, `text-foreground`, etc.) rather than hardcoded hex colors so light and dark themes stay native.
4. **Private Mode invariants:**
   - Never allow an agent tool (`phone_resume`, etc.) to exit a human-held `private` or `takeover` lock.
   - Never log keystrokes, injected text, or video frames.
   - Keep `clipboard_autosync=false` in `scrcpy-server` arguments.
   - Keep `GET /device-info` foreground-app telemetry suppressed during Private Mode.
   - Never attempt to bypass Android `FLAG_SECURE`.
   - Keep keyboard capture isolated from the Hermes chat composer (`data-terminal="true"` + hidden editable sink).
5. **No personal data in git:** Never commit device serials, LAN IPs, personal hostnames, screenshots with private data, or tokens.

## Contributing iOS Support

The plugin is currently Android-only because the maintainer does not own an iPhone for hardware verification. PRs adding **iOS 27+** support are welcome if they follow these constraints (WebDriverAgent for iOS 16–26 is intentionally out of scope):

1. **Optional dependencies only:** Keep Android (`adb` + `scrcpy-server`) working with zero new required packages. iOS dependencies (e.g. `pymobiledevice3` / `usbmuxd`) must degrade cleanly when absent and stay behind a thin backend interface matching `dashboard/scrcpy_bridge.py`.
2. **Explicit codec negotiation:** CoreDevice `displayservice` streams **HEVC**, not H.264. Negotiate `codec` in the WebSocket `ready` / `session` message so `desktop/plugin.js` decodes HEVC via WebCodecs (and surfaces a clear error if a client lacks HEVC support) rather than forcing host-side CPU transcoding.
3. **Private Mode parity:** Preserve every Private Mode invariant above:
   - Never log keystrokes, injected/pasted text, or video frames.
   - Keep foreground-app telemetry suppressed in `GET /device-info` during Private Mode.
   - Do not enable clipboard autosync. If Unicode text input uses pasteboard save/restore, disable or isolate it during Private Mode and document the tradeoff clearly.
   - Never attempt to bypass iOS secure-field or capture protections (`UIScreen.isCaptured`).
4. **Handle iOS 27+ platform caveats cleanly:**
   - **Camera/mic conflicts:** `displayservice` refuses to start while Camera, Voice Memos, or similar apps hold the sensor — return an actionable error instead of crashing.
   - **Idle stream teardown:** Stop the media stream promptly when the panel closes so the iOS screen-sharing indicator clears and apps can reclaim the camera/mic.
   - **Orientation & coordinates:** Map video pixels to logical screen points accurately across portrait and landscape rotations.
5. **Agent control boundary:** `phone-harness` has no local Linux iOS driver, so a mirroring + manual takeover/handover backend is a complete, mergeable first milestone — don't bundle speculative agent-automation layers into the same PR.
6. **Hardware test evidence:** Include offline `pytest` coverage (mocked tunnel/stream/control frames, no iPhone required), **plus** a manual test note in the PR covering a real iOS 27+ device (host OS, iOS version, Desktop/Webapp browser, HEVC decode status, Private Mode + handover flow, and clean disconnect). Note that iOS Simulators do not expose `displayservice` or `universalhidservice`.

Reference implementation: [`DIYgod/pinky`](https://github.com/DIYgod/pinky) (Apache-2.0), especially [`docs/notes/ios.md`](https://github.com/DIYgod/pinky/blob/main/docs/notes/ios.md).
