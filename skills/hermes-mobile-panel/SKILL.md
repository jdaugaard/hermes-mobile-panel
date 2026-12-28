---
name: hermes-mobile-panel
description: Use when mirroring Android in Desktop or handing over login/sensitive steps to the user.
---

# Hermes Mobile Panel — Human-Agent Collaboration Workflow

Use this skill whenever you are operating an Android device (e.g., via `phone_exec` / Phone Harness) inside Hermes Desktop or Webapp and need to show the live screen or hand control over to the human.

## Core Tools

- `phone_view_open(serial?, reason?)` — Opens the live right-hand **Mobile Panel** in Hermes Desktop so the user can watch you work in real time.
- `phone_view_close(serial?)` — Closes/disconnects the Mobile Panel stream when finished.
- `phone_get_control_state(serial?)` — Inspects current control mode (`agent`, `takeover`, `private`) and any active handover.
- `phone_request_handover(reason, instructions?, mode?, serial?, timeout_seconds?)` — Locks the device into `private` (default for auth/passwords/2FA/payments) or `takeover` mode, opens the Mobile Panel, and returns a transcript directive.
- `phone_cancel_handover(handover_id?, serial?, note?)` — Cancels a pending handover (control stays safely paused until the user explicitly resumes).
- `phone_resume(serial?)` — Verifies that the user has returned control before resuming automated `phone_exec` actions.

## Mandatory Handover Rule (Logins, Passwords, 2FA, Payments, Sensitive Screens)

Whenever you encounter a login screen, password field, PIN, passkey, 2FA/OTP prompt, payment/checkout confirmation, or any screen requiring human judgment:

1. **STOP immediately** — do NOT attempt to type passwords, PINs, OTP codes, or capture further screenshots of sensitive fields.
2. Call `phone_request_handover(reason="Sign in to <App>", instructions="...", mode="private")`.
3. In your reply, emit the exact directive returned by the tool **alone on its own paragraph**:
   ```markdown
   ::hermes-mobile-panel-handover{id="ho_..."}
   ```
4. **End your turn.** Do not call `phone_exec`, `terminal`, `execute_code`, `process_manage`, `browser_exec`, `vision_analyze`, or `computer_use` while Private Mode is active — the `pre_tool_call` hook enforces a hard block until the user clicks **I've logged in · Return control** in the card or Mobile Panel (or the handover times out and downgrades to Takeover Mode, releasing general tools while keeping phone control paused).
5. When the user clicks **I've logged in · Return control**, Hermes automatically receives a follow-up turn with control unlocked. Call `phone_get_control_state` (or `phone_resume`) if unsure, then continue the task from the current on-device app state.

## Trust Boundary Notes

- `phone_request_handover` requires an interactive Hermes Desktop or Webapp client connected to the current session and an authorized Android device connected via ADB; scheduled cron runs, messaging chats, and detached sessions are refused, and a new handover cannot weaken Private Mode or shorten its expiry.
- In **Private Mode**, the plugin blocks `phone_exec`, `terminal`, `execute_code`, `process_manage`, `browser_exec`, `vision_analyze`, `computer_use`, and modifications to the plugin's own state/lock files, fails closed if the lock file is unreadable or missing unexpectedly, disables clipboard autosync, and never logs user keystrokes or records video.
- Android `FLAG_SECURE` screens (banking apps, password managers, DRM) intentionally render black in scrcpy and are never bypassed — instruct the user to complete those steps on the physical phone if needed.
- You cannot programmatically unlock a human-held `private` or `takeover` lock; only the user can return control.
