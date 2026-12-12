import json
import tempfile
import time
import unittest
from functools import partial
from pathlib import Path
from unittest.mock import patch

from whatsapp_voice import config, drafts
from whatsapp_voice.__main__ import client_config


class ReleaseTest(unittest.TestCase):
    def test_config_contains_only_launch_command(self):
        entry = client_config()["mcpServers"]["whatsapp-voice"]
        self.assertEqual(set(entry), {"command", "args"})
        self.assertTrue(Path(entry["command"]).is_absolute())
        self.assertEqual(entry["args"], ["-m", "whatsapp_voice"])

    def test_checks_token_scope_expiry_and_test_phone(self):
        data = {
            "app_id": "fake-app-id", "type": "USER", "is_valid": True,
            "scopes": ["whatsapp_business_messaging"], "expires_at": int(time.time()) + 58 * 86400,
        }
        with patch.object(config, "meta_get", side_effect=[
            {"data": data}, {"id": "fake-phone-id", "display_phone_number": "+1 (555) 000-0000"},
        ]):
            self.assertEqual(config.check_token("synthetic", "fake-app-id", "synthetic",
                                                "fake-phone-id", exchanged=True),
                             (data["expires_at"], "15550000000"))

        with patch.object(config, "meta_get", side_effect=[
            {"data": data}, {"id": "fake-phone-id", "display_phone_number": "+44 7700 900123"},
        ]):
            with self.assertRaisesRegex(config.SetupError, "public test number"):
                config.check_token("synthetic", "fake-app-id", "synthetic", "fake-phone-id")

        with patch.object(config, "meta_get", return_value={"data": dict(data, expires_at=1)}):
            with self.assertRaisesRegex(config.SetupError, "lifetime"):
                config.check_token("synthetic", "fake-app-id", "synthetic", "fake-phone-id")

    def test_keychain_adapter_reads_one_local_entry(self):
        with patch.object(config, "keychain") as backend:
            backend.return_value.get_password.return_value = json.dumps({"meta_token": "synthetic"})
            self.assertEqual(config.load()["meta_token"], "synthetic")
            backend.return_value.get_password.assert_called_once_with(config.SERVICE, config.ACCOUNT)

    def test_drafts_are_distinct_and_approval_is_once(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(
            drafts, "database", partial(drafts.database, Path(tmp)),
        ):
            inbound = drafts.claim("synthetic-call-1", "inbound")
            self.assertIsNone(drafts.claim("synthetic-call-1", "inbound"))
            drafts.finish(inbound, "pending", "Original")
            self.assertTrue(drafts.approve(inbound, "Reviewed"))
            self.assertFalse(drafts.approve(inbound, "Duplicate"))
            self.assertEqual(drafts.get(inbound)["draft"], "Reviewed")

            outbound = drafts.claim("synthetic-call-2", "outbound")
            drafts.finish(outbound, "transcribed", "Caller reply")
            self.assertFalse(drafts.approve(outbound, "Unexpected approval"))
            self.assertEqual(drafts.get(outbound)["transcript"], "Caller reply")
