"""One test call per window, with a phone-scoped webhook lease."""
import asyncio
import fcntl
import os
import signal
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from secrets import token_urlsafe
from urllib.parse import parse_qs

import httpx
import uvicorn
from fastmcp.server.auth.providers.jwt import StaticTokenVerifier

from . import drafts
from .capture import Capture, local_model
from .config import GRAPH, STATE, SetupError, executable, runtime
from .providers import Providers
from .server import create_app

PRIVATE_PORT = 18400
PUBLIC_PORT = 18401
LOCAL = f"http://127.0.0.1:{PRIVATE_PORT}"
WEBHOOK = "/meta/webhook"


class VoiceProviders(Providers):
    finish_audio_after_hangup = True

    def __init__(self, config, run):
        super().__init__(config)
        self.run = run
        self.capture = Capture(self, run, lambda: (run / "armed").is_file())
        self.provider_id = None

    async def permission(self):
        if not (self.run / "armed").is_file():
            return "permission_required"
        return await super().permission()

    async def speak(self, _message):
        return self.capture.prompt("welcome")

    async def dial(self, call_id):
        with (self.run / "dial_attempted").open("x"):
            pass
        self.provider_id, room = await super().dial(call_id)
        return self.provider_id, room

    async def play(self, room, audio):
        draft_id = drafts.claim(self.provider_id, "outbound")
        if draft_id is None:
            raise RuntimeError("Call already captured.")
        try:
            await self.capture.conversation(room, audio, draft_id, inbound=False)
        finally:
            drafts.finish(draft_id, "capture_incomplete")


def listener(port):
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("127.0.0.1", port))
    sock.listen()
    return sock


def serve(run, mode, local_auth):
    config = runtime(run, dial=mode == "outbound")
    providers = VoiceProviders(config, run)
    auth = StaticTokenVerifier({local_auth: {
        "client_id": "local-owner", "scopes": [], "email": config.owner_email, "email_verified": True,
    }})
    app = create_app(config, providers, auth, inbound=providers.capture if mode == "inbound" else None)

    async def routes(scope, receive, send):
        if scope["type"] == "http" and scope["server"][1] == PUBLIC_PORT and scope["path"] not in (WEBHOOK, "/healthz"):
            await send({"type": "http.response.start", "status": 404, "headers": []})
            await send({"type": "http.response.body", "body": b""})
            return

        async def record(message):
            if (scope.get("path"), scope.get("method"), message.get("status")) == (WEBHOOK, "GET", 200):
                query = parse_qs(scope.get("query_string", b"").decode("ascii"))
                if query.get("hub.challenge"):
                    (run / "meta_challenge").touch()
            await send(message)

        await app(scope, receive, record)

    with listener(PRIVATE_PORT) as private, listener(PUBLIC_PORT) as public:
        server = uvicorn.Server(uvicorn.Config(routes, proxy_headers=False, access_log=False, log_level="warning"))
        asyncio.run(server.serve(sockets=[private, public]))


def verify_http(client, origin, process):
    for _ in range(48):
        if process.poll() is not None:
            break
        try:
            response = client.get(origin + "/healthz")
            if response.status_code == 200 and response.text == "ready":
                return
        except httpx.RequestError:
            pass
        time.sleep(0.25)
    raise SetupError("The local server or ngrok health check failed.")


def rpc(client, local_auth, name, arguments):
    response = client.post(LOCAL + "/mcp", headers={
        "Authorization": "Bearer " + local_auth, "Accept": "application/json, text/event-stream",
    }, json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
             "params": {"name": name, "arguments": arguments}})
    response.raise_for_status()
    result = response.json().get("result", {})
    if result.get("isError") or not isinstance(result.get("structuredContent"), dict):
        raise SetupError("The local call service rejected the request.")
    return result["structuredContent"]


def launch(run, mode, auth, log):
    return subprocess.Popen(
        [sys.executable, "-m", "whatsapp_voice", "_serve", str(run), mode],
        env={**os.environ, "WA_MCP_LOOPBACK_AUTH": auth}, stdout=log, stderr=log,
    )


def open_tunnel(origin, log):
    return subprocess.Popen(
        [executable("ngrok"), "http", str(PUBLIC_PORT), "--url", origin,
         "--inspect=false", "--log=stdout"], stdout=log, stderr=log,
    )


def stop_process(process):
    if process is not None and process.poll() is None:
        process.terminate()
        try:
            process.wait(8)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


def acquire(lock):
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        raise SetupError("Another call window is active.") from None


def dashboard_setup():
    """Expose a verification-only webhook while the owner configures the Meta app."""
    if not sys.stdin.isatty():
        raise SetupError("Open webhook-setup in a private interactive Terminal.")
    with tempfile.TemporaryDirectory(prefix="dashboard-", dir=STATE) as folder:
        run = Path(folder)
        config = runtime(run, dial=False)
        with (STATE / "runner.lock").open("a") as lock, (run / "runtime.log").open("w") as log, httpx.Client(
            timeout=6, trust_env=False,
        ) as client:
            acquire(lock)
            server = tunnel = None
            try:
                server = launch(run, "dashboard", token_urlsafe(32), log)
                verify_http(client, LOCAL, server)
                tunnel = open_tunnel(config.public_url, log)
                verify_http(client, config.public_url, tunnel)
                print("Meta dashboard callback:", config.public_url + WEBHOOK)
                print("Meta dashboard verify token:", config.webhook_token)
                input("Verify the callback and subscribe to calls in Meta, then press Enter here. ")
                if (run / "meta_challenge").exists():
                    print("Meta callback challenge confirmed.")
                else:
                    print("No new challenge observed. Check the app's existing webhook configuration.")
            finally:
                for process in (tunnel, server):
                    stop_process(process)


def wait_for_call(client, local_auth, run, mode):
    phase = run / "phase"
    if mode == "inbound":
        phase.write_text("ready_for_inbound")
        end = time.monotonic() + 240
        while time.monotonic() < end and not (run / "voice-connected").exists():
            time.sleep(0.5)
        if not (run / "voice-connected").exists():
            return "window_expired"
        phase.write_text("listening")
        end = time.monotonic() + 90
        while time.monotonic() < end:
            if (run / "voice-result").is_file():
                status = (run / "voice-result").read_text().strip()
                if status:
                    return status
            time.sleep(0.5)
        return "capture_timeout"

    result = rpc(client, local_auth, "call_me", {"message": "WhatsApp voice transcript test"})
    if not (call_id := result.get("call_id")):
        raise SetupError("No call was queued.")
    end = time.monotonic() + 105
    while time.monotonic() < end:
        result = rpc(client, local_auth, "call_status", {"call_id": call_id})
        status = result["status"]
        phase.write_text(status)
        if status not in ("queued", "dialing", "ringing", "answered", "playing"):
            return status
        time.sleep(1)
    return "status_timeout"


def run_call(run, mode, local_auth):
    config = runtime(run, dial=mode == "outbound")
    local_model()
    executable("mlx_whisper")
    if not all((STATE / "prompts" / f"{name}.pcm").is_file() for name in ("welcome", "receipt", "failure")):
        raise SetupError("Run setup to prepare the spoken prompts.")
    callback = config.public_url + WEBHOOK
    entry = GRAPH + config.meta_phone_id
    server = tunnel = None
    with (STATE / "runner.lock").open("a") as lock, (run / "runtime.log").open("w") as log:
        acquire(lock)
        with httpx.Client(timeout=6, trust_env=False) as client, httpx.Client(
            timeout=12, trust_env=False, headers={"Authorization": "Bearer " + config.meta_token},
        ) as meta:
            def routes():
                response = meta.get(entry, params={"fields": "id,display_phone_number,webhook_configuration"})
                response.raise_for_status()
                body = response.json()
                if "".join(filter(str.isdecimal, body.get("display_phone_number", ""))) != config.test_number:
                    raise SetupError("Meta returned a different phone number; stopped.")
                return body.get("webhook_configuration") or {}

            attempted_override = False
            try:
                previous = routes()
                if previous.get("phone_number"):
                    raise SetupError("The test number has a phone-level callback already configured.")
                server = launch(run, mode, local_auth, log)
                verify_http(client, LOCAL, server)
                tunnel = open_tunnel(config.public_url, log)
                verify_http(client, config.public_url, tunnel)
                if (client.post(callback, json={}).status_code != 403
                        or client.post(config.public_url + "/mcp", json={}).status_code != 404):
                    raise SetupError("Public endpoint isolation check failed.")
                attempted_override = True
                response = meta.post(entry, json={"webhook_configuration": {
                    "override_callback_uri": callback, "verify_token": config.webhook_token,
                }})
                response.raise_for_status()
                current = routes()
                if (current.get("phone_number") != callback
                        or current.get("application") != previous.get("application")
                        or not (run / "meta_challenge").is_file()):
                    raise SetupError("Meta did not verify the test-number callback.")
                (run / "armed").touch()
                return wait_for_call(client, local_auth, run, mode)
            finally:
                (run / "armed").unlink(missing_ok=True)
                try:
                    if attempted_override and routes().get("phone_number") == callback:
                        response = meta.post(entry, json={"webhook_configuration": {"override_callback_uri": ""}})
                        response.raise_for_status()
                        if routes().get("phone_number"):
                            raise SetupError("Meta still reports a phone-level callback. Review it before retrying.")
                finally:
                    for process in (tunnel, server):
                        stop_process(process)


def run_worker(run, mode):
    def stop(_signal, _frame):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, stop)
    phase = run / "phase"
    phase.write_text("verifying_webhook")
    try:
        phase.write_text(run_call(run, mode, token_urlsafe(32)))
    except SetupError as error:
        phase.write_text(str(error))
    except KeyboardInterrupt:
        phase.write_text("interrupted")
    except Exception as error:
        # Avoid endpoint URLs, credentials, and provider payloads in diagnostics.
        phase.write_text("runner_failed_" + type(error).__name__)
