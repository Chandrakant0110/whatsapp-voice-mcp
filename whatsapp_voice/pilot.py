"""Single-recipient call state and lifecycle."""
import asyncio
import hashlib
import logging
import sqlite3
import time
import uuid
from dataclasses import dataclass, field

log = logging.getLogger(__name__)
ACTIVE = ("queued", "dialing", "ringing", "answered", "playing")
DEDUPE_SECONDS = 120


@dataclass
class Call:
    id: str
    provider_id: str | None = None
    sdp: asyncio.Future = field(default_factory=lambda: asyncio.get_running_loop().create_future())
    answered: asyncio.Event = field(default_factory=asyncio.Event)
    ended: asyncio.Event = field(default_factory=asyncio.Event)
    end_reason: str | None = None


class Pilot:
    def __init__(self, database, providers):
        self.db = sqlite3.connect(database)
        self.db.row_factory = sqlite3.Row
        self.db.execute("""CREATE TABLE IF NOT EXISTS calls (
            id TEXT PRIMARY KEY, digest TEXT NOT NULL, status TEXT NOT NULL,
            created REAL NOT NULL, provider_id TEXT
        )""")
        self.db.execute("""UPDATE calls SET status='interrupted'
            WHERE status IN ('queued','dialing','ringing','answered','playing')""")
        self.db.commit()
        self.providers = providers
        self.active = None
        self.task = None
        self.dial_attempted = False

    def status(self, call_id):
        row = self.db.execute(
            "SELECT id AS call_id, status, provider_id AS whatsapp_call_id FROM calls WHERE id=?",
            (call_id,),
        ).fetchone()
        return dict(row) if row else {"status": "unknown_call"}

    def update(self, call, status):
        with self.db:
            self.db.execute(
                "UPDATE calls SET status=?, provider_id=? WHERE id=?",
                (status, call.provider_id, call.id),
            )

    def start(self, message):
        message = " ".join(message.split())
        if not 1 <= len(message) <= 280:
            raise ValueError("Use a message between 1 and 280 characters.")
        digest = hashlib.sha256(message.encode()).hexdigest()
        now = time.time()
        row = self.db.execute(
            """SELECT id FROM calls WHERE digest=? AND created>=?
               AND status NOT IN ('permission_required', 'call_not_allowed', 'permission_failed', 'speech_failed')
               ORDER BY created DESC LIMIT 1""",
            (digest, now - DEDUPE_SECONDS),
        ).fetchone()
        if row:
            return {**self.status(row["id"]), "reused": True}
        if self.active:
            return {**self.status(self.active.id), "busy": True}
        if self.dial_attempted:
            return {"status": "pilot_dial_already_attempted"}
        recent = self.db.execute(
            """SELECT id FROM calls WHERE status='interrupted' AND created>=?
               ORDER BY created DESC LIMIT 1""",
            (now - DEDUPE_SECONDS,),
        ).fetchone()
        if recent:
            return {**self.status(recent["id"]), "busy": True}

        call = Call(uuid.uuid4().hex)
        with self.db:
            self.db.execute(
                "INSERT INTO calls (id, digest, status, created) VALUES (?, ?, 'queued', ?)",
                (call.id, digest, now),
            )
        self.active = call
        self.task = asyncio.create_task(self.run(call, message))
        return self.status(call.id)

    def on_event(self, item, *, status_event=False, errors=()):
        call = self.active
        if not call or self.status(call.id)["status"] == "queued":
            return
        provider_id = item.get("id")
        if not isinstance(provider_id, str) or not provider_id:
            return
        if status_event:
            if item.get("type") != "call":
                return
        elif item.get("direction") != "BUSINESS_INITIATED":
            return

        if call.provider_id:
            if call.provider_id != provider_id:
                return
        elif item.get("biz_opaque_callback_data") != call.id:
            return
        call.provider_id = provider_id

        status = str(item.get("status", "")).upper()
        current = self.status(call.id)["status"]
        if call.ended.is_set() or current not in ACTIVE:
            return
        if status_event:
            if status == "RINGING" and current == "dialing":
                self.update(call, "ringing")
            elif status == "ACCEPTED" and not call.answered.is_set():
                self.update(call, "answered")
                call.answered.set()
            elif status == "REJECTED":
                call.end_reason = "rejected_or_busy"
                call.ended.set()
        elif item.get("event") == "connect":
            session = item.get("session") or {}
            sdp = session.get("sdp")
            if session.get("sdp_type") == "answer" and isinstance(sdp, str) and sdp:
                if not call.sdp.done():
                    call.sdp.set_result(sdp)
        elif item.get("event") == "terminate":
            if status == "FAILED":
                # Meta can report busy separately, or simply report rejection.
                busy = any("busy" in str(error.get("message", "")).lower() for error in errors)
                call.end_reason = "rejected_or_busy" if busy else "call_failed"
            elif not item.get("start_time") and not call.answered.is_set():
                call.end_reason = "no_answer"
            else:
                call.end_reason = "ended_before_full_playback"
            call.ended.set()

    async def run(self, call, message):
        outcome = "interrupted"
        stage = "permission"
        remote_ended = False
        try:
            async with asyncio.timeout(95):
                permission = await self.providers.permission()
                if permission != "allowed":
                    outcome = permission
                    return
                stage = "speech"
                audio = await self.providers.speak(message)
                stage = "dial"
                self.dial_attempted = True
                self.update(call, "dialing")
                provider_id, room = await self.providers.dial(call.id)
                if call.provider_id and call.provider_id != provider_id:
                    raise RuntimeError("Dial and webhook call IDs disagree")
                call.provider_id = provider_id
                self.update(call, self.status(call.id)["status"])
                stage = "media"
                playback = asyncio.create_task(self.deliver(call, room, audio))
                ended = asyncio.create_task(call.ended.wait())
                try:
                    await asyncio.wait((playback, ended), return_when=asyncio.FIRST_COMPLETED)
                    remote_ended = ended.done()
                    if (remote_ended and not playback.done()
                            and getattr(self.providers, "finish_audio_after_hangup", False) is True
                            and self.status(call.id)["status"] == "playing"):
                        await playback
                    if playback.done() and not playback.cancelled() and playback.exception() is None:
                        outcome = "delivered"
                    elif remote_ended:
                        outcome = call.end_reason
                    else:
                        await playback
                finally:
                    for task in (playback, ended):
                        task.cancel()
                    await asyncio.gather(playback, ended, return_exceptions=True)
        except TimeoutError:
            outcome = "timed_out"
        except Exception as error:
            log.warning("Call %s failed at %s (%s)", call.id, stage, type(error).__name__)
            outcome = f"{stage}_failed"
        finally:
            if call.provider_id and not remote_ended and not call.ended.is_set():
                try:
                    async with asyncio.timeout(8):
                        await self.providers.hangup(call.provider_id)
                except Exception:
                    log.warning("Hangup could not be verified for %s", call.id)
                    if outcome == "delivered":
                        outcome = "played_hangup_unconfirmed"
            self.update(call, outcome)
            self.active = None

    async def deliver(self, call, room, audio):
        sdp = await call.sdp
        await self.providers.connect(call.provider_id, sdp)
        await call.answered.wait()
        self.update(call, "playing")
        await self.providers.play(room, audio)

    async def close(self):
        if self.task and not self.task.done():
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
        self.db.close()
