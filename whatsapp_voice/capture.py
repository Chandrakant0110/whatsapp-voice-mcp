"""Join a test call, capture only the caller's audio, and prepare a local draft."""
import asyncio
import audioop
import hashlib
import os
import tempfile
import wave
from pathlib import Path

from livekit import api, rtc
from .providers import FRAME_BYTES, RATE
from . import drafts
from .config import STATE, executable

CALLER = "whatsapp-recipient"
LISTEN_RATE = 16_000
PROMPTS = {
    "welcome": "नमस्ते। अपना काम बताइए। मैं सुन रहा हूँ।",
    "receipt": "ठीक है। अपना ड्राफ़्ट कोडेक्स में देख लेना।",
    "failure": "ड्राफ़्ट तैयार नहीं हुआ।",
}


def local_model():
    cached = Path.home() / ".cache/huggingface/hub/models--mlx-community--whisper-large-v3-turbo/snapshots"
    for candidate in sorted(cached.glob("*"), reverse=True):
        if (candidate / "weights.safetensors").is_file() and (candidate / "config.json").is_file():
            return candidate
    raise RuntimeError("Local Whisper model is missing")


async def transcribe(audio):
    with tempfile.TemporaryDirectory(prefix="whatsapp-voice-") as folder:
        folder = Path(folder)
        with wave.open(str(folder / "call.wav"), "wb") as wav:
            wav.setparams((1, 2, LISTEN_RATE, 0, "NONE", "not compressed"))
            wav.writeframes(audio)
        process = await asyncio.create_subprocess_exec(
            executable("mlx_whisper"), "--model", str(local_model()),
            "--language", "hi", "--verbose", "False", "--output-format", "txt",
            "--output-dir", str(folder), str(folder / "call.wav"),
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
            env={**os.environ, "HF_HUB_OFFLINE": "1"},
        )
        try:
            async with asyncio.timeout(24):
                if await process.wait():
                    raise RuntimeError("Local transcription failed")
            return " ".join((folder / "call.txt").read_text().split())
        finally:
            if process.returncode is None:
                process.kill()
                await process.wait()


async def play(source, audio):
    padded = audio + bytes(RATE // 2)
    for offset in range(0, len(padded), FRAME_BYTES):
        frame = padded[offset:offset + FRAME_BYTES]
        await source.capture_frame(rtc.AudioFrame(frame, RATE, 1, len(frame) // 2))
    await source.wait_for_playout()


async def listen(stream):
    # Frames are 20 ms. Preserve brief lead-in audio and finish at a pause.
    captured = bytearray()
    speech_frames = quiet_frames = 0
    for _ in range(1000):
        try:
            event = await asyncio.wait_for(anext(stream), 1.5)
        except (StopAsyncIteration, TimeoutError):
            break
        frame = event.frame.data.tobytes()
        captured.extend(frame)
        if audioop.rms(frame, 2) >= 180:
            speech_frames += 1
            quiet_frames = 0
        else:
            quiet_frames += 1
        if speech_frames >= 6 and quiet_frames >= 85:
            break
        if not speech_frames:
            if quiet_frames >= 350:
                break
            del captured[:-12_800]
    return bytes(captured) if speech_frames >= 6 else b""


class Capture:
    def __init__(self, providers, run_dir, gate):
        self.providers = providers
        self.config = providers.config
        self.run_dir = run_dir
        self.gate = gate
        self.active = None
        self.result = run_dir / "voice-result"

    def event(self, event):
        session = event.get("session") or {}
        provider_id = event.get("id")
        sdp = session.get("sdp")
        if (
            not self.gate() or self.active is not None
            or event.get("direction") != "USER_INITIATED" or event.get("event") != "connect"
            or str(event.get("from", "")).removeprefix("+") != self.config.recipient
            or session.get("sdp_type") != "offer" or not isinstance(sdp, str) or not sdp
            or not isinstance(provider_id, str) or not provider_id
        ):
            return
        draft_id = drafts.claim(provider_id, "inbound")
        if draft_id is not None:
            (self.run_dir / "voice-connected").touch()
            self.active = asyncio.create_task(self.receive(provider_id, sdp, draft_id))

    async def receive(self, provider_id, sdp, draft_id):
        c = self.config
        room_name = "whatsapp-in-" + hashlib.sha256(provider_id.encode()).hexdigest()[:24]
        accepted = False
        receipt_finished = False
        try:
            async with self.providers.livekit() as client:
                await client.connector.accept_whatsapp_call(api.AcceptWhatsAppCallRequest(
                    whatsapp_phone_number_id=c.meta_phone_id, whatsapp_api_key=c.meta_token,
                    whatsapp_cloud_api_version=c.graph_version, whatsapp_call_id=provider_id,
                    room_name=room_name, participant_identity=CALLER,
                    sdp={"type": "offer", "sdp": sdp},
                ))
            accepted = True
            await self.conversation(room_name, self.prompt("welcome"), draft_id, inbound=True)
            receipt_finished = True
        except asyncio.CancelledError:
            drafts.finish(draft_id, "interrupted")
            raise
        except Exception as error:
            drafts.finish(draft_id, "capture_failed")
            print("Inbound capture:", type(error).__name__, flush=True)
        finally:
            if accepted:
                try:
                    async with asyncio.timeout(8):
                        await self.providers.hangup(provider_id)
                except Exception as error:
                    print("Inbound hangup:", type(error).__name__, flush=True)
            status = drafts.get(draft_id)["status"]
            if status == "pending" and not receipt_finished:
                status = "draft_saved_receipt_unconfirmed"
            self.result.write_text(status + "\n")

    def prompt(self, name):
        return (STATE / "prompts" / (name + ".pcm")).read_bytes()

    async def conversation(self, room_name, greeting, draft_id, *, inbound):
        c = self.config
        token = api.AccessToken(c.livekit_key, c.livekit_secret).with_identity("announcement").with_grants(
            api.VideoGrants(room_join=True, room=room_name, can_publish=True, can_subscribe=True)
        ).to_jwt()
        room = rtc.Room()
        source = rtc.AudioSource(RATE, 1, queue_size_ms=250)
        caller_track = asyncio.get_running_loop().create_future()

        @room.on("track_subscribed")
        def on_track(track, _publication, participant):
            if participant.identity == CALLER and track.kind == rtc.TrackKind.KIND_AUDIO and not caller_track.done():
                caller_track.set_result(track)

        stream = None
        try:
            async with asyncio.timeout(62):
                await room.connect(c.livekit_url, token, rtc.RoomOptions(auto_subscribe=True))
                track = rtc.LocalAudioTrack.create_audio_track("announcement", source)
                publication = await room.local_participant.publish_track(
                    track, rtc.TrackPublishOptions(source=rtc.TrackSource.SOURCE_MICROPHONE)
                )
                await asyncio.wait_for(publication.wait_for_subscription(), 10)
                await play(source, greeting)
                remote = await asyncio.wait_for(caller_track, 8)
                stream = rtc.AudioStream(remote, sample_rate=LISTEN_RATE, num_channels=1,
                                         frame_size_ms=20, capacity=100)
                audio = await listen(stream.__aiter__())
                transcript = await transcribe(audio) if audio else ""
                status = ("pending" if inbound else "transcribed") if transcript else "no_speech"
                drafts.finish(draft_id, status, transcript or None)
                if inbound:
                    await play(source, self.prompt("receipt" if transcript else "failure"))
        finally:
            if stream is not None:
                await stream.aclose()
            try:
                await room.disconnect()
            finally:
                await source.aclose()

    async def close(self):
        if self.active is not None and not self.active.done():
            self.active.cancel()
            await asyncio.gather(self.active, return_exceptions=True)
