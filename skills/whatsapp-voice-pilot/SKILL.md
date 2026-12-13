---
name: whatsapp-voice-pilot
description: Place, repeat, or diagnose outbound test calls through the local Codex WhatsApp Voice pilot. Use for stale delivered statuses, Meta or LiveKit credential checks, webhook and ngrok readiness, and verifying that a fresh call actually reached RINGING.
---

# WhatsApp Voice Pilot

Use the configured WhatsApp voice MCP server and its existing test recipient. A request to check the connection calls for read-only diagnostics. An explicit request to call or call again authorizes one new test call.

## Identify the launcher

Read the WhatsApp voice entry in `$CODEX_HOME/config.toml` or `~/.codex/config.toml` and match its arguments.

- **Packaged `-m whatsapp_voice` launcher.** Use `call_and_transcribe` for an explicitly requested test call, then poll `voice_pilot_status(run_id)` with the returned run ID. Each request creates a separate run. Use `whatsapp-voice-mcp check` for credential and installation diagnostics. The package stores call state under `~/Library/Application Support/WhatsApp Voice MCP`. Report ringing only when the new run reports it. Follow the package instructions when the installation needs attention. [Package setup and tests](https://github.com/Chandrakant0110/whatsapp-voice-mcp#install-and-connect)
- **Local `whatsapp_local_mcp.py` launcher.** Use the remaining steps in this skill. This launcher uses a fixed run directory and may return an earlier status until that directory is archived.

## Locate the local pilot

Find the `whatsapp_local_mcp.py` argument in the enabled `mcp_servers.whatsapp_voice` entry. Its parent is the pilot work directory. Inspect the entry point if the layout has changed. This launcher uses the following files and directories.

- `whatsapp-codex-pilot/` for the current `call_me` run
- `whatsapp-pilot.lock` for the runner lock
- `whatsapp_readiness.py` for read-only Meta and LiveKit checks
- `whatsapp-live.env` for private configuration

Keep tokens, secrets, full phone numbers, callback URLs, and raw logs out of chat and publishable files. The readiness script loads its credentials directly. Report only the necessary status, permission, and expiration fields.

## Recognize the stale result

`call_me` creates `whatsapp-codex-pilot/` before starting its background task. If that folder already exists, it returns the previous local status and skips the dial. A response of `delivered` with `dial_attempted: true` can come entirely from the previous database and marker. Compare the run artifacts before making a claim about a new call. `voice_pilot_status` describes a separate voice session and cannot verify `call_me`.

## Check the connection

For diagnosis, use the configured interpreter to run `whatsapp_readiness.py` from the pilot work directory. A ready result shows the expected Meta test sender, Calling enabled, call permission with `start_call: True`, and LiveKit Room API credential acceptance. If the user asks about access-token validity, use Meta's read-only token debugger with the configured credentials in process memory and report validity, expiry, and WhatsApp scopes. Room API acceptance verifies the credentials for that API. Audio playback needs evidence from a completed call.

Check the current `phase` and `result.log` before investigating ngrok. The pilot normally starts the temporary webhook and ngrok tunnel during an authorized run, verifies the Meta challenge, and restores the callback and stops the processes on exit. An idle tunnel can therefore be offline. During an active run, look for the HTTPS check, Meta challenge acceptance, the test-number callback confirmation, and the permission check. Let the existing runner own the temporary callback lifecycle.

## Start one fresh call

1. Read `call_status` and the current run's `phase`. For an active or unclear run, inspect its logs and let it settle. For a completed run, archive its folder with the command below. If the folder is already absent, proceed directly to the call.
2. Invoke `whatsapp_voice.call_me` once. Omit the message for the built-in Hindi test announcement, or use a short sentence in the requested language. The tool accepts up to 280 characters. The runner also requires synthesized audio to be under 15 seconds, so keep custom speech comfortably below that duration.
3. Expect an initial `queued` result. Follow the same run until it ends. If the tool response times out, inspect the new run directory and status before deciding whether anything was submitted. Stop after the requested attempt and report the outcome.

Run this archive command from the confirmed pilot work directory. It keeps the old database and logs together and uses the same lock as the runner.

```bash
python3 - <<'PY'
from datetime import datetime, timezone
from pathlib import Path
import fcntl

work = Path.cwd()
if not (work / "whatsapp_local_mcp.py").is_file():
    raise SystemExit("Run from the configured pilot work directory.")

run = work / "whatsapp-codex-pilot"
with (work / "whatsapp-pilot.lock").open("r+") as lock:
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        raise SystemExit("Another pilot run holds the lock.")
    phase = run / "phase"
    terminal_phases = {"finished", "stopped", "local_runner_failed", "local_speech_failed"}
    if not phase.is_file() or phase.read_text().strip() not in terminal_phases:
        raise SystemExit("The previous run has no confirmed terminal phase.")
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S-%fZ")
    archive = work / f"whatsapp-codex-pilot-prior-{stamp}"
    if archive.exists():
        raise SystemExit("Archive already exists.")
    run.rename(archive)
    print(archive.name)
PY
```

Keep the archive name for comparing records. The MCP tool creates the new run folder itself. Preserve the archived dial marker and keep each requested call in its own run.

## Verify the result

- The new `whatsapp-first-dial.attempted` marker records an attempt. Verify its creation time and use the `calls` table in the new `whatsapp-first-call.sqlite` opened read-only to compare `id` and `provider_id` with the archive. A fresh local ID plus a distinct Meta provider ID confirms a new call was created.
- Require an observed `ringing` state in the fresh database or `Call status: ringing` in the fresh `result.log` to say that Meta reported ringing. The runner changes to that state on a signed Meta `RINGING` event for the matching call. If polling misses that state, report the states observed.
- Wait for the terminal `phase` and check cleanup. `playing` means playback started, and `delivered` means the runner completed playback. Use the recipient's report to confirm what they heard. For `no_answer`, `rejected_or_busy`, errors, or missing evidence, report the last verified stage. A further dial requires a new request.
