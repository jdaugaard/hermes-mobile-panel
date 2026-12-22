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
