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


if __name__ == "__main__":
    unittest.main()
