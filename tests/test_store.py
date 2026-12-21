import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from store import Store


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name) / "test.db")

    def tearDown(self):
        self.tmp.cleanup()

    def test_ticket_lifecycle(self):
        self.store.upsert_user(42, "fan", "Fan", "zh")
        ticket = self.store.create_ticket(
            42, "黑屏", {"category": "cg", "severity": "P1",
                         "version": "jp", "summary": "黑屏"})
        self.assertTrue(ticket["code"].startswith("CSX-"))
        self.assertEqual(ticket["status"], "triaged")
        self.store.add_message(ticket["id"], "user", 42, "text",
                               text="黑屏", tg_message_id=7)
        found = self.store.find_ticket_by_tg_message(42, 7)
        self.assertEqual(found["id"], ticket["id"])
        self.store.set_status(ticket["id"], "in_progress", "admin")
        self.assertEqual(self.store.get_ticket(ticket["id"])["status"], "in_progress")
        self.assertEqual(len(self.store.list_user_tickets(42)), 1)
        self.assertEqual(len(self.store.list_open_tickets()), 1)

    def test_offset_kv(self):
        self.store.kv_set("offset", "123")
        self.assertEqual(self.store.kv_get("offset"), "123")

    def test_processed_idempotency(self):
        self.assertFalse(self.store.mark_processed(1))
        self.assertTrue(self.store.mark_processed(1))


if __name__ == "__main__":
    unittest.main()
