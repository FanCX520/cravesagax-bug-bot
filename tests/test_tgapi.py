import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import tgapi


class TgUrlTests(unittest.TestCase):
    def test_surrogate_inserted_raw_not_quoted(self):
        # Regression: percent-quoting the surrogate breaks the credential
        # swap for the /bot{} placement and Telegram answers 404.
        original = tgapi.dynamic_credential_entry
        tgapi.dynamic_credential_entry = lambda name: {
            "surrogate": "hsurr:abc123",
            "placement": {"url_path_segment": "/bot{}"},
        }
        try:
            client = tgapi.TgClient()
            client._env_token = ""
            url = client._url("getMe")
        finally:
            tgapi.dynamic_credential_entry = original
        self.assertEqual(url, "https://api.telegram.org/bothsurr:abc123/getMe")
        self.assertNotIn("%3A", url)

    def test_missing_surrogate_raises_tg_error(self):
        original = tgapi.dynamic_credential_entry
        tgapi.dynamic_credential_entry = lambda name: {"surrogate": ""}
        try:
            client = tgapi.TgClient()
            client._env_token = ""
            with self.assertRaises(tgapi.TgError):
                client._url("getMe")
        finally:
            tgapi.dynamic_credential_entry = original


class SendMessageReplyFallbackTests(unittest.TestCase):
    def test_deleted_reply_target_resends_without_reply(self):
        client = tgapi.TgClient()
        calls = []

        def fake_call(method, params=None, timeout=30):
            calls.append(dict(params or {}))
            if len(calls) == 1:
                raise tgapi.TgError(method, "Bad Request: message to be replied not found", 400)
            return {"message_id": 42}

        client.call = fake_call
        result = client.send_message(123, "hi", reply_to=999)
        self.assertEqual(result["message_id"], 42)
        self.assertEqual(len(calls), 2)
        self.assertIn("reply_parameters", calls[0])
        self.assertNotIn("reply_parameters", calls[1])

    def test_other_errors_still_raise(self):
        client = tgapi.TgClient()

        def fake_call(method, params=None, timeout=30):
            raise tgapi.TgError(method, "Bad Request: chat not found", 400)

        client.call = fake_call
        with self.assertRaises(tgapi.TgError):
            client.send_message(123, "hi", reply_to=999)


if __name__ == "__main__":
    unittest.main()
