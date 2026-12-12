"""Local setup and encrypted credential storage for macOS."""
import getpass
import json
import logging
import os
import re
import secrets
import shutil
import sys
import time
import warnings
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit

import httpx

STATE = Path.home() / "Library/Application Support/WhatsApp Voice MCP"
SERVICE = "WhatsApp Voice MCP"
ACCOUNT = "local-installation-v1"
GRAPH = "https://graph.facebook.com/v26.0/"


class SetupError(Exception):
    """An error that can be shown without disclosing credentials."""


def ensure_state():
    STATE.mkdir(mode=0o700, parents=True, exist_ok=True)
    if STATE.is_symlink() or STATE.stat().st_uid != os.getuid() or STATE.stat().st_mode & 0o077:
        raise SetupError("The application data directory must be private and owned by this user.")


def executable(name):
    path = shutil.which(name)
    if path:
        return path
    for parent in (Path("/opt/homebrew/bin"), Path("/usr/local/bin"), Path.home() / ".local/bin"):
        file = parent / name
        if file.is_file() and os.access(file, os.X_OK):
            return str(file)
    raise SetupError(f"Install {name} and make it available on PATH.")


def keychain():
    if sys.platform != "darwin":
        raise SetupError("This release uses macOS Keychain.")
    from keyring.backends.macOS import Keyring
    return Keyring()


def load(*, optional=False):
    try:
        raw = keychain().get_password(SERVICE, ACCOUNT)
        if raw is not None:
            return json.loads(raw)
    except Exception:
        raise SetupError("Could not read the macOS Keychain entry.") from None
    if optional:
        return {}
    raise SetupError("Run the setup command in a local Terminal first.")


def meta_get(path, params, bearer=None):
    # Avoid HTTP client INFO logs because token exchange parameters are sensitive.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    headers = {"Authorization": "Bearer " + bearer} if bearer else {}
    try:
        with httpx.Client(timeout=15, follow_redirects=False, trust_env=False) as client:
            response = client.get(GRAPH + path, params=params, headers=headers)
            data = response.json()
    except (httpx.HTTPError, ValueError):
        raise SetupError("Meta could not be reached or returned an invalid response.") from None
    if not response.is_success or not isinstance(data, dict):
        raise SetupError(f"Meta rejected the {path.rsplit('/', 1)[-1]} request (HTTP {response.status_code}).")
    return data


def check_token(token, app_id, app_secret, phone_id, *, exchanged=False):
    info = meta_get("debug_token", {"input_token": token}, app_id + "|" + app_secret).get("data", {})
    expiry = info.get("expires_at")
    if str(info.get("app_id")) != app_id or info.get("type") != "USER" or info.get("is_valid") is not True:
        raise SetupError("Meta did not verify a valid user token issued to this app.")
    if "whatsapp_business_messaging" not in info.get("scopes", ()):
        raise SetupError("The token is missing the whatsapp_business_messaging permission.")
    minimum = 30 * 86400 if exchanged else 0
    if type(expiry) is not int or expiry <= time.time() + minimum:
        raise SetupError("Meta did not return the expected token lifetime. Use a fresh temporary user token.")
    phone = meta_get(phone_id, {"fields": "id,display_phone_number"}, token)
    digits = re.sub(r"[^0-9]", "", phone.get("display_phone_number", ""))
    if str(phone.get("id")) != phone_id or not re.fullmatch(r"1555[0-9]{7}", digits):
        raise SetupError("Use a Meta public test number with the +1 555 prefix for this release.")
    return expiry, digits


def exchange(app_id, app_secret, short):
    # The token is sent only to Meta over HTTPS and never written to disk.
    data = meta_get("oauth/access_token", {
        "grant_type": "fb_exchange_token", "client_id": app_id,
        "client_secret": app_secret, "fb_exchange_token": short,
    })
    token = data.get("access_token")
    if not isinstance(token, str) or not token:
        raise SetupError("Meta did not return an access token.")
    return token


def field(label, saved, key, *, hidden=False):
    suffix = " [Enter to keep saved]" if saved.get(key) else ""
    read = getpass.getpass if hidden else input
    value = read(label + suffix + ": ").strip() or saved.get(key)
    if not value:
        raise SetupError(f"{label} is required.")
    return value


def setup():
    if not sys.stdin.isatty():
        raise SetupError("Open setup in a private interactive Terminal.")
    ensure_state()
    saved = load(optional=True)
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        settings = {
            "app_id": field("Meta App ID", saved, "app_id"),
            "meta_phone_id": field("Meta public test Phone Number ID", saved, "meta_phone_id"),
            "recipient": field("Your verified WhatsApp number with country code", saved, "recipient").removeprefix("+"),
            "public_url": field("Your reserved ngrok HTTPS origin", saved, "public_url").rstrip("/"),
            "livekit_url": field("LiveKit Cloud WebSocket URL", saved, "livekit_url"),
            "meta_app_secret": field("Meta App Secret", saved, "meta_app_secret", hidden=True),
            "livekit_key": field("LiveKit API Key", saved, "livekit_key", hidden=True),
            "livekit_secret": field("LiveKit API Secret", saved, "livekit_secret", hidden=True),
        }
        short = getpass.getpass("Fresh temporary Meta access token (hidden): ").strip()
    for key in ("app_id", "meta_phone_id", "recipient"):
        if not re.fullmatch(r"[1-9][0-9]{7,20}", settings[key]):
            raise SetupError(f"Invalid {key}. Use digits without spaces.")
    if len(settings["recipient"]) > 15:
        raise SetupError("Enter your number in international format.")
    for key, scheme, suffixes in (
        ("public_url", "https", (".ngrok-free.app", ".ngrok-free.dev", ".ngrok.app", ".ngrok.dev")),
        ("livekit_url", "wss", (".livekit.cloud",)),
    ):
        url = urlsplit(settings[key])
        if (url.scheme != scheme or not url.hostname or not url.hostname.endswith(suffixes)
                or url.path not in ("", "/") or url.port is not None or url.username or url.password
                or url.query or url.fragment):
            raise SetupError(f"Invalid {key}. Use the assigned service origin.")
    if not short:
        raise SetupError("Paste a fresh temporary token.")
    token = exchange(settings["app_id"], settings["meta_app_secret"], short)
    expiry, number = check_token(token, settings["app_id"], settings["meta_app_secret"],
                                 settings["meta_phone_id"], exchanged=True)
    settings.update(meta_token=token, test_number=number, expires_at=expiry,
                    webhook_token=saved.get("webhook_token") or secrets.token_urlsafe(32))
    try:
        keychain().set_password(SERVICE, ACCOUNT, json.dumps(settings))
    except Exception:
        raise SetupError("macOS Keychain did not save the credentials.") from None
    print(f"Verified and saved to macOS Keychain. Meta expiry: {datetime.fromtimestamp(expiry, timezone.utc):%Y-%m-%d %H:%M UTC}.")


def runtime(run, *, dial):
    ensure_state()
    saved = load()
    if saved["expires_at"] <= time.time():
        raise SetupError("The Meta token has expired. Run setup again.")
    return SimpleNamespace(**saved, database=str(run / "calls.sqlite"), graph_version="26.0",
                           owner_email="owner@localhost.invalid", live_dial=dial)
