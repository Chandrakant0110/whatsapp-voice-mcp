# WhatsApp Voice MCP

Run a personal WhatsApp voice pilot on your Mac. Call your Meta public test number to leave a task draft, or ask an MCP client to call you once and transcribe your reply. The assistant displays the transcript or draft for review. This release uses Hindi speech and local transcription.

## Set up with an AI assistant

Give this README or the repository link to a local AI agent with Terminal access, such as Claude Code or Codex. You can also use ChatGPT to walk you through the commands. Paste this prompt:

> Read this README and help me install WhatsApp Voice MCP on my Mac for my local MCP client. Check the requirements, install the package in a virtual environment, and merge the generated MCP entry into my client's config while keeping my other servers. Pause for any account sign-ins, dashboard steps, or hidden Terminal prompts I need to complete. Guide me through the checks and tell me when the MCP tools are ready. Wait for me to explicitly request a live test call.

Enter Meta and LiveKit credentials only in the hidden prompts in your own Terminal. Enter the webhook verify token in the Meta dashboard. Keep these values out of AI chats and shared logs. An assistant without Terminal access can guide you through the same steps. This release requires a local MCP host that can launch a stdio process on your Mac.

## Requirements

- Apple Silicon Mac with Python 3.12 and the Hindi voice **Lekha** installed in macOS.
- A dedicated Meta Developer app for the pilot with WhatsApp Cloud API, a **public test number**, and your personal phone verified as a test recipient. Enable calling for the test number and subscribe the app to the test WhatsApp Business Account. Keep the phone-level callback unset. See [Meta Calling](https://developers.facebook.com/documentation/business-messaging/whatsapp/calling) and [LiveKit webhooks](https://docs.livekit.io/telephony/connectors/whatsapp/#setting-up-webhooks).
- A LiveKit Cloud project with your own project URL and API keys.
- `ngrok` authenticated locally with a reserved HTTPS origin, plus `ffmpeg` and `mlx_whisper` on your PATH. Use ngrok's local configuration for its auth token.
- Download the local Whisper model to the default Hugging Face cache before the first call:
  ```sh
  hf download mlx-community/whisper-large-v3-turbo
  ```

## Install and connect

From a checkout, use a private Terminal:

```sh
python3.12 -m venv .venv
.venv/bin/pip install .
.venv/bin/whatsapp-voice-mcp setup
.venv/bin/whatsapp-voice-mcp check
.venv/bin/whatsapp-voice-mcp webhook-setup
.venv/bin/whatsapp-voice-mcp config
```

Setup asks for your app ID and secret, test Phone Number ID, verified personal number, ngrok origin, LiveKit details, and a fresh temporary **user** token for that Meta app. Enter secrets directly into the hidden Terminal prompts. It exchanges the token with Meta, verifies the returned expiry and test-number access, and writes the verified credentials to **macOS Keychain**. Meta controls expiration. Repeat setup with a fresh temporary token when it expires. See [Meta's long-lived token guide](https://developers.facebook.com/docs/facebook-login/guides/access-tokens/get-long-lived/).

During `webhook-setup`, copy the displayed callback URL and verify token into the dedicated app's WhatsApp configuration. Verify the callback, subscribe to the `calls` field and then press Enter in Terminal. The tunnel runs during setup and each requested call window.

Merge the generated `mcpServers` entry into your local MCP client's configuration. It contains an absolute Python path and module arguments. Claude Desktop and other local stdio hosts accept this format. For Codex CLI, use:

```sh
codex mcp add whatsapp-voice -- "$PWD/.venv/bin/python" -m whatsapp_voice
```

Restart or reconnect the client to refresh its tool list. Web-only MCP clients require a separately hosted authenticated HTTP MCP; the ngrok URL here is for Meta's webhook. See [MCP local host setup](https://py.sdk.modelcontextprotocol.io/get-started/real-host/).

## Test

1. **Inbound.** Ask the assistant to open an inbound draft window. Wait for `ready_for_inbound`, then call the test number from your verified phone within four minutes. Speak after the greeting. A short confirmation plays once a draft is saved. Ask the assistant to show the latest draft here.
2. **Outbound.** Explicitly ask the assistant to call you once and transcribe your reply. The runner verifies the phone's webhook and outbound permission on Meta before dialing. If permission is missing, give your business permission using WhatsApp's call-permission flow before trying again. Answer and speak after the greeting.
3. **Review.** Correct the transcript before approving a draft. The MCP records approval. Any follow-up execution is handled by your MCP host in response to your explicit approval in chat.

A call window applies a temporary webhook override to your public test number and normally clears it when done. If the Mac loses power or network during a window and the override persists, restore the test number's callback before retrying. The second local port exposes just webhook and health routes through ngrok. Keep the Mac online while testing. The release intentionally only supports Meta public test numbers with the `+1 555` prefix.

Credentials live in Keychain. Transcripts and call state are in `~/Library/Application Support/WhatsApp Voice MCP` under your account. Transcripts are local SQLite data in a private directory and can contain sensitive information. When you ask your MCP host to read a transcript, that host receives its text. To erase local records, close active call windows and remove the app data directory. Runtime files, audio, and credentials belong outside the repository.
