"""Meta, OpenAI speech, and LiveKit connector adapters."""
import asyncio

import httpx
from aiohttp import ClientTimeout
from google.protobuf.duration_pb2 import Duration
from livekit import api, rtc

RATE = 24_000
FRAME_BYTES = 960  # 20 ms of 24 kHz mono signed 16-bit PCM


class Providers:
    def __init__(self, config):
        self.config = config

    async def permission(self):
        c = self.config
        url = f"https://graph.facebook.com/v{c.graph_version}/{c.meta_phone_id}/call_permissions"
        async with httpx.AsyncClient(timeout=10) as client:
            response = await client.get(
                url,
                params={"user_wa_id": c.recipient},
                headers={"Authorization": f"Bearer {c.meta_token}"},
            )
        response.raise_for_status()
        body = response.json()
        permission = body.get("permission", {}).get("status")
        if permission == "no_permission":
            return "permission_required"
        for action in body.get("actions", ()):
            if action.get("action_name") == "start_call":
                return "allowed" if action.get("can_perform_action") is True else "call_not_allowed"
        raise ValueError("Meta did not return a start_call decision")

    def livekit(self):
        c = self.config
        return api.LiveKitAPI(
            c.livekit_url, c.livekit_key, c.livekit_secret,
            timeout=ClientTimeout(total=12), failover=False,
        )

    async def dial(self, call_id):
        c = self.config
        async with self.livekit() as client:
            result = await client.connector.dial_whatsapp_call(
                api.DialWhatsAppCallRequest(
                    whatsapp_phone_number_id=c.meta_phone_id,
                    whatsapp_to_phone_number=c.recipient,
                    whatsapp_api_key=c.meta_token,
                    whatsapp_cloud_api_version=c.graph_version,
                    whatsapp_biz_opaque_callback_data=call_id,
                    room_name=f"whatsapp-{call_id}",
                    participant_identity="whatsapp-recipient",
                    ringing_timeout=Duration(seconds=40),
                )
            )
        if not result.whatsapp_call_id or not result.room_name:
            raise ValueError("LiveKit did not return the call ID and room")
        return result.whatsapp_call_id, result.room_name

    async def connect(self, provider_id, sdp):
        async with self.livekit() as client:
            await client.connector.connect_whatsapp_call(
                api.ConnectWhatsAppCallRequest(
                    whatsapp_call_id=provider_id, sdp={"type": "answer", "sdp": sdp}
                )
            )

    async def hangup(self, provider_id):
        async with self.livekit() as client:
            await client.connector.disconnect_whatsapp_call(
                api.DisconnectWhatsAppCallRequest(
                    whatsapp_call_id=provider_id,
                    whatsapp_api_key=self.config.meta_token,
                    disconnect_reason=api.DisconnectWhatsAppCallRequest.BUSINESS_INITIATED,
                )
            )

    async def play(self, room_name, audio):
        c = self.config
        token = (
            api.AccessToken(c.livekit_key, c.livekit_secret)
            .with_identity("announcement")
            .with_grants(api.VideoGrants(
                room_join=True, room=room_name, can_publish=True, can_subscribe=False
            ))
            .to_jwt()
        )
        room = rtc.Room()
        source = rtc.AudioSource(RATE, 1, queue_size_ms=250)
        try:
            await room.connect(c.livekit_url, token, rtc.RoomOptions(auto_subscribe=False))
            track = rtc.LocalAudioTrack.create_audio_track("announcement", source)
            publication = await room.local_participant.publish_track(
                track, rtc.TrackPublishOptions(source=rtc.TrackSource.SOURCE_MICROPHONE)
            )
            await asyncio.wait_for(publication.wait_for_subscription(), 10)
            # Leave a brief silence after the message so the remote playout can drain.
            audio += bytes(RATE // 2)
            for offset in range(0, len(audio), FRAME_BYTES):
                frame = audio[offset:offset + FRAME_BYTES]
                await source.capture_frame(rtc.AudioFrame(frame, RATE, 1, len(frame) // 2))
            await source.wait_for_playout()
        finally:
            try:
                await room.disconnect()
            finally:
                await source.aclose()
