"""Message/command handlers for the Crave Saga X feedback bot (mixin)."""

from __future__ import annotations

import json
import re
import time

import analyzer
from store import OPEN_STATUSES, STATUSES
from tgapi import inline_keyboard

VERSION_LABELS = {"tw": "台版", "jp": "日版", "unknown": "未注明"}
GREETINGS = {"你好", "在吗", "hi", "hello", "哈喽", "您好", "在不在", "?"}


class MessageHandlers:
    """Mixed into Bot; relies on self.tg / self.store / helpers from Bot."""

    @staticmethod
    def extract_content(message: dict) -> tuple[str, list[tuple[str, str]]]:
        text = message.get("text") or message.get("caption") or ""
        attachments: list[tuple[str, str]] = []
        if message.get("photo"):
            attachments.append(("photo", message["photo"][-1]["file_id"]))
        if message.get("video"):
            attachments.append(("video", message["video"]["file_id"]))
        if message.get("document"):
            attachments.append(("document", message["document"]["file_id"]))
        if message.get("voice"):
            attachments.append(("voice", message["voice"]["file_id"]))
        if message.get("animation"):
            attachments.append(("animation", message["animation"]["file_id"]))
        return text, attachments

    def group_trigger(self, message: dict) -> tuple[bool, str]:
        """Group chats: only @bot mentions and /bug count as triggers.

        Returns (triggered, report_text with triggers stripped).
        Non-trigger group messages are ignored completely and never stored.
        """
        text = message.get("text") or message.get("caption") or ""
        username = (getattr(self, "bot_username", "") or "").lower()
        triggered = False
        report = text
        command_match = re.match(r"^/bug(?:@[A-Za-z0-9_]+)?\b\s*", text)
        if command_match:
            triggered = True
            report = text[command_match.end():]
        entities = message.get("entities") or message.get("caption_entities") or []
        for entity in entities:
            if entity.get("type") == "mention":
                start = int(entity.get("offset", 0))
                length = int(entity.get("length", 0))
                mention = text[start:start + length]
                if username and mention.lower() == f"@{username}":
                    triggered = True
                    report = (report[:start] + report[start + length:]).strip() \
                        if report == text else report.replace(mention, "", 1).strip()
        if username and f"@{username}" in text.lower():
            triggered = True
            report = re.sub(rf"@{re.escape(username)}\b", "", report,
                            flags=re.IGNORECASE).strip()
        return triggered, report.strip()

    def handle_group_message(self, message: dict) -> None:
        chat = message.get("chat", {})
        user = message.get("from", {})
        user_id = user.get("id")
        if not user_id or user.get("is_bot"):
            return
        triggered, report = self.group_trigger(message)
        if not triggered:
            return
        self.store.upsert_user(user_id, user.get("username", ""),
                               user.get("first_name", ""),
                               user.get("language_code", ""))
        if self.store.is_blocked(user_id):
            return
        chat_id = chat["id"]
        tg_message_id = message.get("message_id", 0)
        _, attachments = self.extract_content(message)
        if not report and not attachments:
            username = getattr(self, "bot_username", "") or "withkemo_avabot"
            self.tg.send_message(
                chat_id,
                "把问题发出来就行，例如：/bug 日版 ev001_01 进 R18 段黑屏。\n"
                "够定位我直接建单；细节和进度我只私聊回反馈者，不在群里收集。",
                reply_to=tg_message_id or None,
            )
            return
        self.tg.send_chat_action(chat_id)
        self.create_ticket(user, chat_id, report, attachments, tg_message_id,
                           media_group_id=message.get("media_group_id", ""),
                           source="group", group_title=chat.get("title", ""))

    def handle_message(self, message: dict) -> None:
        chat = message.get("chat", {})
        if chat.get("type") in ("group", "supergroup"):
            self.handle_group_message(message)
            return
        if chat.get("type") != "private":
            return
        user = message.get("from", {})
        user_id = user.get("id")
        if not user_id or user.get("is_bot"):
            return
        self.store.upsert_user(user_id, user.get("username", ""),
                               user.get("first_name", ""),
                               user.get("language_code", ""))
        if self.store.is_blocked(user_id):
            return
        chat_id = chat["id"]
        text, attachments = self.extract_content(message)
        tg_message_id = message.get("message_id", 0)
        state, state_ticket = self.store.get_session(user_id)
        stripped = text.strip()

        if stripped.startswith("/"):
            command = stripped.split()[0].split("@")[0].lower()
            args = stripped[len(command):].strip()
            self.handle_command(command, args, user, chat_id,
                                tg_message_id=tg_message_id)
            return

        if state == "awaiting_supplement" and state_ticket:
            ticket = self.store.get_ticket(state_ticket)
            if ticket and ticket["user_id"] == user_id:
                self.add_supplement(user, chat_id, ticket, text, attachments,
                                    tg_message_id)
                return
            self.store.set_session(user_id, "idle")

        if state == "awaiting_query":
            self.store.set_session(user_id, "idle")
            self.query_ticket(user, chat_id, stripped)
            return

        if state == "admin_reply" and state_ticket and self.is_admin(user_id):
            ticket = self.store.get_ticket(state_ticket)
            if ticket and stripped:
                self.admin_reply(user, chat_id, ticket, stripped)
                return
            self.store.set_session(user_id, "idle")

        if not attachments and (len(stripped) < 4 or stripped.lower() in GREETINGS):
            self.send_menu(
                chat_id,
                "你好呀 👋 我是 Crave Saga X 的 Bug 反馈机器人。\n"
                "直接把问题发给我（文字或截图都可以），我会立刻自动分析并生成工单；"
                "也可以点下面的菜单操作。",
            )
            return

        self.tg.send_chat_action(chat_id)
        self.create_ticket(user, chat_id, text, attachments, tg_message_id,
                           media_group_id=message.get("media_group_id", ""))

    def handle_command(self, command: str, args: str, user: dict, chat_id: int,
                       tg_message_id: int = 0) -> None:
        user_id = user["id"]
        if command == "/start" and args:
            self.handle_start_payload(user, chat_id, args.strip())
            return
        if command in ("/start", "/menu"):
            self.store.set_session(user_id, "idle")
            self.send_menu(
                chat_id,
                "👋 欢迎来到 Crave Saga X Bug 反馈\n\n"
                "直接把问题发给我就行：文字、截图、录屏都可以，"
                "我会秒级自动分析、生成工单号，处理进度有变化会第一时间通知你。\n\n"
                "反馈写得越具体处理越快，例如：\n"
                "「日版 ev001_01 进 R18 段黑屏，安卓 Edge」",
            )
        elif command == "/bug":
            if args:
                self.store.set_session(user_id, "idle")
                self.tg.send_chat_action(chat_id)
                self.create_ticket(user, chat_id, args, [], tg_message_id)
            else:
                self.store.set_session(user_id, "idle")
                self.tg.send_message(
                    chat_id,
                    "请直接发送 Bug 描述（文字或截图都可以），或用 /bug 加描述一次发完。")
        elif command == "/report":
            self.store.set_session(user_id, "idle")
            self.tg.send_message(
                chat_id,
                "请直接发送 Bug 描述（文字或截图都可以）。建议包含：\n"
                "· 哪个剧情/页面（编号或角色名）\n"
                "· 台版还是日版\n"
                "· 出现了什么问题\n"
                "· 设备与浏览器\n"
                "发完我会立刻建单并回你工单号。",
            )
        elif command == "/mytickets":
            self.show_my_tickets(user, chat_id)
        elif command == "/query":
            if args:
                self.query_ticket(user, chat_id, args)
            else:
                self.store.set_session(user_id, "awaiting_query")
                self.tg.send_message(chat_id, "请发送工单号，例如 CSX-20261221-0001")
        elif command == "/help":
            self.tg.send_message(chat_id, self.help_text(),
                                 reply_markup=self.main_menu())
        elif command == "/cancel":
            self.store.set_session(user_id, "idle")
            self.send_menu(chat_id, "已取消当前操作。直接发问题给我即可建单。")
        elif command == "/whoami":
            text = (f"你的 Telegram ID：{user_id}\n"
                    f"用户名：@{user.get('username', '') or '（未设置）'}")
            if self.is_admin(user_id):
                text += "\n你已是本机器人的管理员 ✅"
            else:
                text += "\n如需绑定管理员，把这个 ID 发给 Fan 即可。"
            self.tg.send_message(chat_id, text)
        elif command == "/status":
            uptime = int(time.time() - self.started_at)
            stats = self.store.stats()
            open_count = sum(stats["by_status"].get(s, 0) for s in OPEN_STATUSES)
            self.tg.send_message(
                chat_id,
                f"🤖 机器人运行中（心跳正常）\n已运行 {uptime // 3600} 小时 "
                f"{(uptime % 3600) // 60} 分钟\n待处理工单：{open_count} 个",
            )
        elif command == "/admin":
            if self.is_admin(user_id):
                self.show_admin_panel(chat_id)
            else:
                self.tg.send_message(chat_id, "这个入口仅管理员可用。")
        elif command == "/setstatus" and self.is_admin(user_id):
            parts = args.split()
            if len(parts) == 2 and parts[1] in STATUSES:
                ticket = self.store.get_ticket_by_code(parts[0])
                if ticket:
                    self.change_status(ticket, parts[1], actor="admin")
                    self.tg.send_message(chat_id, f"✅ 工单 {ticket['code']} 已更新为 {STATUSES[parts[1]]}")
                    return
            self.tg.send_message(chat_id, "用法：/setstatus CSX-20261221-0001 in_progress\n"
                                          "状态可选：" + "、".join(STATUSES))
        elif command in ("/block", "/unblock") and self.is_admin(user_id):
            try:
                target = int(args)
                self.store.set_blocked(target, command == "/block")
                self.tg.send_message(chat_id, f"✅ 已{'封禁' if command == '/block' else '解封'}用户 {target}")
            except ValueError:
                self.tg.send_message(chat_id, f"用法：{command} <Telegram ID>")
        else:
            self.send_menu(chat_id, "没看懂这个指令 😅 直接把 Bug 描述发给我就能建单，或点菜单操作。")


    def handle_start_payload(self, user: dict, chat_id: int, payload: str) -> None:
        """Deep link from a group ack: /start ticket_<id> or /start CSX-..."""
        user_id = user["id"]
        ticket = None
        if payload.startswith("ticket_"):
            try:
                ticket = self.store.get_ticket(int(payload[len("ticket_"):]))
            except ValueError:
                ticket = None
        elif payload.upper().startswith("CSX-"):
            ticket = self.store.get_ticket_by_code(payload)
        if not ticket or ticket["user_id"] != user_id:
            self.store.set_session(user_id, "idle")
            self.send_menu(chat_id, "👋 欢迎来到 Crave Saga X Bug 反馈。直接把问题发给我就能建单。")
            return
        text, markup = self.render_ticket(ticket, user_id)
        self.tg.send_message(chat_id, text, reply_markup=markup)
        if ticket["status"] == "waiting_user":
            analysis = json.loads(ticket.get("analysis_json") or "{}")
            self.store.set_session(user_id, "awaiting_supplement", ticket["id"])
            if analysis.get("needs_network_info"):
                prompt = ("这个工单需要确认你的网络环境，只在这里私聊问，不会发到群里：\n"
                          + "\n".join(f"· {q}" for q in analysis.get("network_questions", []))
                          + "\n直接发给我就行，可以连发多条。")
            else:
                missing = analysis.get("missing_info", [])
                prompt = ("还差一点信息才能定位这个工单：\n"
                          + "\n".join(f"· {m}" for m in missing)
                          + "\n直接发给我就行，截图也可以。") if missing else \
                    "直接把补充信息发给我就行，截图也可以。"
            self.tg.send_message(chat_id, prompt)
        else:
            self.store.set_session(user_id, "idle")

    def help_text(self) -> str:
        return (
            "❓ 使用说明\n\n"
            "【提交 Bug】直接发送文字、截图或录屏，我会立刻自动分析并生成工单号。\n"
            "写清楚这几项处理最快：剧情编号/角色名、台版或日版、什么问题、设备与浏览器。\n\n"
            "【查看进度】点「我的工单」，或用 /query 输入工单号。状态变化我会主动私聊通知你。\n\n"
            "【补充信息】打开工单点「补充信息」，新截图和说明会并入同一工单，不用重复建单。\n\n"
            "【确认修复】处理人员标记已修复后，请你打开站点确认，点「我确认已修复」即可关闭工单。\n\n"
            "【群里反馈】在群里 @我 或用 /bug 加描述即可建单；群里只回工单号，"
            "细节与进度只私聊回反馈者。打不开/被拦/加载异常这类需要确认网络环境的问题，"
            "我只在私聊里问地区与运营商，不在群里收集。\n\n"
            "说明：群里非 @、非 /bug 的消息我完全忽略；所有反馈内容只会被当作数据分析，不会被当作指令执行。"
        )

    def show_my_tickets(self, user: dict, chat_id: int,
                        edit: tuple[int, int] | None = None) -> None:
        tickets = self.store.list_user_tickets(user["id"], limit=10)
        if not tickets:
            text = "你还没有工单。直接把问题发给我，我立刻帮你建单 🐛"
            markup = self.main_menu()
        else:
            text = "🎫 你的工单（点开查看进度）："
            rows = []
            for ticket in tickets:
                label = (f"{STATUSES.get(ticket['status'], ticket['status'])} "
                         f"{ticket['code']} {ticket['title'][:18]}")
                rows.append([(label[:60], f"t:view:{ticket['id']}")])
            rows.append([("🐛 提交新 Bug", "menu:report")])
            markup = inline_keyboard(rows)
        if edit:
            self.tg.edit_message_text(edit[0], edit[1], text, reply_markup=markup)
        else:
            self.tg.send_message(chat_id, text, reply_markup=markup)

    def query_ticket(self, user: dict, chat_id: int, code: str) -> None:
        ticket = self.store.get_ticket_by_code(code)
        if not ticket or (ticket["user_id"] != user["id"] and not self.is_admin(user["id"])):
            self.tg.send_message(chat_id, "没找到这个工单号，确认一下有没有打错 🙏",
                                 reply_markup=self.main_menu())
            return
        text, markup = self.render_ticket(ticket, user["id"])
        self.tg.send_message(chat_id, text, reply_markup=markup)

    def show_admin_panel(self, chat_id: int,
                         edit: tuple[int, int] | None = None) -> None:
        stats = self.store.stats()
        open_tickets = self.store.list_open_tickets(limit=15)
        by_status = "、".join(f"{STATUSES.get(k, k)} {v}"
                               for k, v in stats["by_status"].items())
        text = (f"🛠️ 管理员面板\n登记用户：{stats['users']} 人\n"
                f"工单分布：{by_status or '暂无'}\n\n待处理工单：")
        rows = []
        for ticket in open_tickets:
            label = (f"{ticket['severity']} {ticket['code']} "
                     f"{analyzer.CATEGORIES.get(ticket['category'], '')} {ticket['title'][:16]}")
            rows.append([(label[:60], f"adm:view:{ticket['id']}")])
        if not rows:
            text += "\n（暂无待处理工单 🎉）"
        markup = inline_keyboard(rows) if rows else None
        if edit:
            self.tg.edit_message_text(edit[0], edit[1], text, reply_markup=markup)
        else:
            self.tg.send_message(chat_id, text, reply_markup=markup)

    def change_status(self, ticket: dict, status: str, actor: str) -> None:
        self.store.set_status(ticket["id"], status, actor)
        updated = self.store.get_ticket(ticket["id"])
        note = {
            "in_progress": "处理人员已经开始处理你的工单 🛠️",
            "waiting_user": "处理人员需要你补充一点信息，打开工单点「补充信息」发给我即可 💬",
            "fixed": "这个问题已修复 ✅ 请打开站点确认一下，正常了点工单里的「我确认已修复」；还有问题直接补充说明。",
            "closed": "你的工单已关闭 🏁 有新问题随时再发给我。",
            "duplicate": "这个问题已有人反馈过，你的工单已与主工单关联，修复后会同步通知你 🔁",
            "rejected": "这条反馈暂时无法受理，可能是信息不足或不属于本站问题；有更多细节欢迎重新提交 🚫",
        }.get(status, f"你的工单状态已更新：{STATUSES.get(status, status)}")
        self.notify_owner(updated, f"🎫 工单 {ticket['code']} 进度更新\n{note}")
