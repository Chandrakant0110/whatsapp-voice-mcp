"""Authenticated MCP endpoint and signed WhatsApp webhook."""
import hashlib
import hmac
import json
from contextlib import asynccontextmanager

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.server.dependencies import get_access_token
from mcp.types import ToolAnnotations
from starlette.requests import Request
from starlette.responses import PlainTextResponse

from .pilot import Pilot

WEBHOOK_LIMIT = 128 * 1024


def create_app(config, providers, auth, inbound=None):
    @asynccontextmanager
    async def lifespan(_server):
        nonlocal pilot
        pilot = Pilot(config.database, providers)
        try:
            yield {}
        finally:
            if inbound is not None:
                await inbound.close()
            await pilot.close()

    pilot = None
    mcp = FastMCP("WhatsApp Voice Pilot", auth=auth, mask_error_details=True, lifespan=lifespan)

    def require_owner():
        token = get_access_token()
        claims = token.claims if token else {}
        verified = claims.get("email_verified") in (True, "true")
        if not verified or str(claims.get("email", "")).casefold() != config.owner_email.casefold():
            raise ToolError("This pilot is restricted to its configured owner.")

    @mcp.tool(
        annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True, openWorldHint=True),
    )
    async def call_me(message: str) -> dict:
        """After an explicit request, ring the owner's WhatsApp once, read the short message after answer, and hang up. Return an ID for checking progress."""
        require_owner()
        if not config.live_dial:
            return {"status": "live_dial_disabled"}
        try:
            return pilot.start(message)
        except ValueError as error:
            raise ToolError(str(error)) from error

    @mcp.tool(
        annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False),
    )
    async def call_status(call_id: str) -> dict:
        """Check whether an existing WhatsApp call rang, played the message, failed, or ended."""
        require_owner()
        return pilot.status(call_id)

    @mcp.custom_route("/healthz", methods=["GET"])
    async def health(_request):
        return PlainTextResponse("ready")

    @mcp.custom_route("/meta/webhook", methods=["GET"])
    async def verify(request: Request):
        query = request.query_params
        token = query.get("hub.verify_token", "")
        if (
            query.get("hub.mode") == "subscribe"
            and hmac.compare_digest(token.encode(), config.webhook_token.encode())
            and query.get("hub.challenge")
        ):
            return PlainTextResponse(query["hub.challenge"])
        return PlainTextResponse("Forbidden", status_code=403)

    @mcp.custom_route("/meta/webhook", methods=["POST"])
    async def webhook(request: Request):
        body = bytearray()
        async for chunk in request.stream():
            body.extend(chunk)
            if len(body) > WEBHOOK_LIMIT:
                return PlainTextResponse("Too large", status_code=413)
        expected = "sha256=" + hmac.new(
            config.meta_app_secret.encode(), body, hashlib.sha256
        ).hexdigest()
        provided = request.headers.get("X-Hub-Signature-256", "")
        if not hmac.compare_digest(provided.encode(), expected.encode()):
            return PlainTextResponse("Forbidden", status_code=403)
        try:
            payload = json.loads(body)
            for entry in payload.get("entry", ()):
                for change in entry.get("changes", ()):
                    value = change.get("value", {})
                    if change.get("field") != "calls":
                        continue
                    if value.get("metadata", {}).get("phone_number_id") != config.meta_phone_id:
                        continue
                    for event in value.get("calls", ()):
                        if event.get("direction") == "USER_INITIATED" and inbound is not None:
                            inbound.event(event)
                        else:
                            pilot.on_event(event, errors=value.get("errors", ()))
                    for event in value.get("statuses", ()):
                        pilot.on_event(event, status_event=True)
        except (ValueError, AttributeError, TypeError):
            return PlainTextResponse("Bad webhook", status_code=400)
        return PlainTextResponse("OK")

    return mcp.http_app(path="/mcp", stateless_http=True, json_response=True, max_request_body_size=65536)

