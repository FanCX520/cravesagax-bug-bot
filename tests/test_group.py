import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import analyzer
import bot as bot_module
from test_bot_flow import FakeTg, make_message


def group_message(user_id, text, message_id=1, title="测试群", entities=None):
    msg = make_message(user_id, text, chat_type="supergroup", message_id=message_id)
    msg["chat"]["id"] = -100123
    msg["chat"]["title"] = title
    if entities:
        msg["entities"] = entities
    return msg


class GroupFlowTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        bot_module.DATA = Path(self.tmp.name)
        (bot_module.DATA / "admins.json").write_text(
            json.dumps({"admin_ids": [999]}), encoding="utf-8")
        self.bot = bot_module.Bot()
        self.bot.tg = FakeTg()
        self.bot.bot_username = "withkemo_avabot"
        self._orig_check_site = bot_module.checks.check_site
        bot_module.checks.check_site = lambda: {
            "ok": True, "status_code": 200, "latency_ms": 12,
            "error": "", "url": "https://saga.slayyou.cv/",
        }

    def tearDown(self):
        bot_module.checks.check_site = self._orig_check_site
        self.tmp.cleanup()

    def test_plain_group_message_ignored_and_not_stored(self):
        self.bot.handle_update({"update_id": 1, "message": group_message(
            42, "日版黑屏了大家看看")})
        self.assertEqual(self.bot.tg.sent, [])
        self.assertEqual(self.bot.store.list_user_tickets(42), [])

    def test_group_bug_command_creates_ticket_with_minimal_ack(self):
        self.bot.handle_update({"update_id": 1, "message": group_message(
            42, "/bug 日版 ev001_01 进 R18 段黑屏，安卓 Edge", message_id=5)})
        tickets = self.bot.store.list_user_tickets(42)
        self.assertEqual(len(tickets), 1)
        self.assertEqual(tickets[0]["source"], "group")
        group_replies = [s for s in self.bot.tg.sent if s["chat_id"] == -100123]
        self.assertEqual(len(group_replies), 1)
        ack = group_replies[0]
        self.assertIn(tickets[0]["code"], ack["text"])
        self.assertIn("私聊", ack["text"])
        # progress details stay out of the group
        self.assertNotIn("严重度", ack["text"])
        self.assertNotIn("运营商", ack["text"])
        buttons = ack["markup"]["inline_keyboard"][0]
        self.assertIn("start=ticket_", buttons[0]["url"])

    def test_group_mention_network_issue_asks_only_in_private(self):
        text = "@withkemo_avabot 网站打不开，一直转圈"
        entities = [{"type": "mention", "offset": 0, "length": 15}]
        self.bot.handle_update({"update_id": 1, "message": group_message(
            43, text, message_id=6, entities=entities)})
        tickets = self.bot.store.list_user_tickets(43)
        self.assertEqual(len(tickets), 1)
        self.assertEqual(tickets[0]["status"], "waiting_user")
        group_replies = [s for s in self.bot.tg.sent if s["chat_id"] == -100123]
        self.assertNotIn("运营商", group_replies[0]["text"])
        self.assertNotIn("IP", group_replies[0]["text"])

        # reporter opens the deep link privately -> network questions appear there
        self.bot.handle_update({"update_id": 2, "message": make_message(
            43, f"/start ticket_{tickets[0]['id']}", message_id=7)})
        private_texts = [s["text"] for s in self.bot.tg.sent if s["chat_id"] == 43]
        self.assertTrue(any("运营商" in t for t in private_texts))
        state, ticket_id = self.bot.store.get_session(43)
        self.assertEqual(state, "awaiting_supplement")
        self.assertEqual(ticket_id, tickets[0]["id"])

        self.bot.handle_update({"update_id": 3, "message": make_message(
            43, "广东电信，没开代理，打开一直转圈", message_id=8)})
        messages = self.bot.store.list_messages(tickets[0]["id"])
        self.assertTrue(any("广东电信" in m["text"] for m in messages))

    def test_group_bug_without_description_prompts_usage(self):
        self.bot.handle_update({"update_id": 1, "message": group_message(
            44, "/bug", message_id=9)})
        self.assertEqual(self.bot.store.list_user_tickets(44), [])
        self.assertTrue(any("/bug" in s["text"] for s in self.bot.tg.sent))

    def test_outbox_delivers_private_notification(self):
        self.bot.handle_update({"update_id": 1, "message": make_message(
            42, "台版语音没声音", message_id=2)})
        ticket = self.bot.store.list_user_tickets(42)[0]
        self.bot.store.enqueue_outbox(42, ticket["id"], "核查完成：站点正常，请补充截图")
        waits = iter([False, True])
        self.bot._stop.wait = lambda timeout: next(waits)
        self.bot.outbox_loop()
        self.assertTrue(any("核查完成" in s["text"] for s in self.bot.tg.sent
                            if s["chat_id"] == 42))
        self.assertEqual(self.bot.store.fetch_unsent_outbox(), [])


class AnalyzerLocateTests(unittest.TestCase):
    def test_network_issue_flags_and_questions(self):
        result = analyzer.analyze("网站打不开，一直转圈")
        self.assertTrue(result.needs_network_info)
        self.assertTrue(result.network_questions)
        self.assertFalse(result.enough_to_locate)

    def test_story_issue_enough_to_locate(self):
        result = analyzer.analyze("日版 ev001_01 进 R18 段黑屏")
        self.assertTrue(result.enough_to_locate)
        self.assertTrue(any(k["id"] == "r18-cg-fixed-v7" for k in result.known_issues))

    def test_vague_report_not_enough(self):
        result = analyzer.analyze("有个问题")
        self.assertFalse(result.enough_to_locate)


if __name__ == "__main__":
    unittest.main()


class SiteCheckRetryTests(unittest.TestCase):
    def test_timeout_retries_once_before_declaring_down(self):
        import checks
        calls = {"n": 0}

        def flaky_probe(url, timeout):
            calls["n"] += 1
            if calls["n"] == 1:
                return {"url": url, "ok": False, "status_code": 0,
                        "latency_ms": 4000, "error": "URLError: timed out"}
            return {"url": url, "ok": True, "status_code": 200,
                    "latency_ms": 300, "error": ""}

        original = checks._probe
        checks._probe = flaky_probe
        checks._CACHE["result"] = None
        try:
            result = checks.check_site()
        finally:
            checks._probe = original
            checks._CACHE["result"] = None
        self.assertTrue(result["ok"])
        self.assertEqual(calls["n"], 2)
