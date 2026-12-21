#!/usr/bin/env python3
"""Crave Saga X bug-feedback Telegram bot.

Private chats only. Every report is analysed locally in milliseconds,
turned into a ticket, and answered immediately; users can then track
progress, add supplements, and confirm fixes. Admins triage from the
same bot. A heartbeat thread + systemd watchdog keep it alive and
recovering on its own.

Run:  python3 bot.py           (see systemd/ for the service units)
"""

from __future__ import annotations

import json
import logging
import logging.handlers
import os
import re
import socket
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

BASE = Path(__file__).resolve().parent
DATA = BASE / "data"
sys.path.insert(0, str(BASE))

import analyzer
import checks
from handlers import GREETINGS, VERSION_LABELS, MessageHandlers
from store import OPEN_STATUSES, STATUSES, Store
from tgapi import TgClient, TgError, inline_keyboard, url_keyboard

TZ = timezone(timedelta(hours=8))  # Asia/Shanghai display

DATA.mkdir(parents=True, exist_ok=True)
_log = logging.getLogger("csx-bot")
_log.setLevel(logging.INFO)
_fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s")
_file_handler = logging.handlers.RotatingFileHandler(
    DATA / "bot.log", maxBytes=2_000_000, backupCount=3, encoding="utf-8"
)
_file_handler.setFormatter(_fmt)
_log.addHandler(_file_handler)
_stream = logging.StreamHandler()
_stream.setFormatter(_fmt)
_log.addHandler(_stream)

_SECRET_RE = re.compile(r"(bot|hsurr:)[^\s/]+")


def _redact(text: str) -> str:
    return _SECRET_RE.sub(r"\1<redacted>", text)


def log_info(msg: str, *args) -> None:
    _log.info(_redact(msg % args if args else msg))


def log_warn(msg: str, *args) -> None:
    _log.warning(_redact(msg % args if args else msg))


# Max new tickets per user per 10 minutes (admins exempt). 0 disables the limit.
RATE_LIMIT_TICKETS = 10


def load_admin_ids() -> set[int]:
    path = DATA / "admins.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return {int(x) for x in data.get("admin_ids", [])}
    except Exception:
        return set()


def fmt_time(iso: str) -> str:
    try:
        dt = datetime.fromisoformat(iso).astimezone(TZ)
        return dt.strftime("%m-%d %H:%M")
    except Exception:
        return iso or ""


class Bot(MessageHandlers):
    def __init__(self):
        self.tg = TgClient()
        self.store = Store(DATA / "tickets.db")
        self.started_at = time.time()
        self.processed = 0
        self.last_error = ""
        self.bot_username = ""
        self._media_groups: dict[str, tuple[int, float]] = {}
        self._stop = threading.Event()

    def heartbeat_loop(self) -> None:
        notify_socket = os.environ.get("NOTIFY_SOCKET", "")
        while not self._stop.wait(10):
            payload = {
                "ts": time.time(),
                "iso": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "uptime_sec": int(time.time() - self.started_at),
                "processed_updates": self.processed,
                "bot": self.bot_username,
                "last_error": self.last_error[:200],
                "pid": os.getpid(),
            }
            try:
                (DATA / "heartbeat.json").write_text(
                    json.dumps(payload, ensure_ascii=False), encoding="utf-8"
                )
            except Exception:
                pass
            if notify_socket:
                try:
                    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
                        sock.connect(notify_socket)
                        sock.sendall(b"WATCHDOG=1")
                except Exception:
                    pass

    def sd_ready(self) -> None:
        notify_socket = os.environ.get("NOTIFY_SOCKET", "")
        if notify_socket:
            try:
                with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
                    sock.connect(notify_socket)
                    sock.sendall(b"READY=1")
            except Exception:
                pass

    def is_admin(self, tg_id: int) -> bool:
        return tg_id in load_admin_ids()

    def main_menu(self) -> dict:
        return inline_keyboard([
            [("🐛 提交 Bug", "menu:report"), ("🎫 我的工单", "menu:mytickets")],
            [("🔍 查询工单", "menu:query"), ("❓ 使用说明", "menu:help")],
        ])

    def send_menu(self, chat_id: int, text: str) -> None:
        self.tg.send_message(chat_id, text, reply_markup=self.main_menu())

    def ticket_deep_link(self, ticket_id: int) -> str:
        username = self.bot_username or "withkemo_avabot"
        return f"https://t.me/{username}?start=ticket_{ticket_id}"

    def private_button(self, ticket_id: int, label: str = "💬 私聊查看进度") -> dict:
        return url_keyboard([[(label, self.ticket_deep_link(ticket_id))]])

    def outbox_loop(self) -> None:
        """Deliver queued private notifications written by botctl/Muse."""
        while not self._stop.wait(5):
            try:
                for item in self.store.fetch_unsent_outbox():
                    markup = None
                    if item.get("ticket_id"):
                        markup = inline_keyboard(
                            [[("🎫 查看工单进度", f"t:view:{item['ticket_id']}")]])
                    try:
                        self.tg.send_message(item["user_id"], item["text"],
                                             reply_markup=markup)
                        self.store.mark_outbox_sent(item["id"])
                    except TgError as exc:
                        if exc.code in (400, 403):
                            self.store.mark_outbox_sent(item["id"])
                        log_warn("outbox delivery failed: %s", exc.description)
            except Exception as exc:
                log_warn("outbox loop error: %s", type(exc).__name__)

    def notify_admins(self, text: str, ticket_id: int | None = None) -> None:
        admins = load_admin_ids()
        if not admins:
            log_warn("no admins configured; ticket notification skipped")
            return
        markup = None
        if ticket_id:
            markup = inline_keyboard([
                [("🛠️ 开始处理", f"adm:st:{ticket_id}:in_progress"),
                 ("💬 等待补充", f"adm:st:{ticket_id}:waiting_user")],
                [("📋 查看工单", f"adm:view:{ticket_id}")],
            ])
        for admin_id in admins:
            try:
                self.tg.send_message(admin_id, text, reply_markup=markup)
            except TgError as exc:
                log_warn("admin notify failed: %s", exc.description)

    def notify_owner(self, ticket: dict, text: str) -> None:
        markup = inline_keyboard([[("🎫 查看工单进度", f"t:view:{ticket['id']}")]])
        try:
            self.tg.send_message(ticket["user_id"], text, reply_markup=markup)
        except TgError as exc:
            log_warn("owner notify failed: %s", exc.description)

    def render_ticket(self, ticket: dict, viewer_id: int) -> tuple[str, dict]:
        admin = self.is_admin(viewer_id)
        analysis = json.loads(ticket.get("analysis_json") or "{}")
        lines = [
            f"🎫 工单 {ticket['code']}",
            f"状态：{STATUSES.get(ticket['status'], ticket['status'])}",
            f"分类：{analyzer.CATEGORIES.get(ticket['category'], ticket['category'])}",
            f"严重度：{analyzer.SEVERITIES.get(ticket['severity'], ticket['severity'])}",
            f"版本：{VERSION_LABELS.get(ticket['version'], ticket['version'])}",
            f"摘要：{ticket['title'] or '（无）'}",
            f"创建：{fmt_time(ticket['created_at'])}（北京时间）",
        ]
        if analysis.get("story_ids"):
            lines.append("涉及剧情：" + "、".join(analysis["story_ids"]))
        if analysis.get("device"):
            lines.append("设备/浏览器：" + analysis["device"])
        if ticket.get("duplicate_of"):
            dup = self.store.get_ticket(ticket["duplicate_of"])
            if dup:
                lines.append(f"关联工单：{dup['code']}（相同问题以该单进度为准）")
        if admin:
            lines.append(f"反馈用户 ID：{ticket['user_id']}")
            source = ticket.get("source") or "private"
            if source == "group":
                lines.append(f"来源：群聊「{ticket.get('group_title') or ''}」")
            else:
                lines.append("来源：私聊")
            if analysis.get("site_check"):
                lines.append(checks.site_summary(analysis["site_check"]))
            for issue in analysis.get("known_issues", []):
                lines.append(f"已知问题[{issue.get('status', '')}]：{issue.get('note', '')}")
            if analysis.get("needs_network_info"):
                lines.append("⚠️ 需要网络环境信息（地区/运营商/代理），只在私聊收集。")
            if analysis.get("suggested_action"):
                lines.append("建议处理：" + analysis["suggested_action"])
            if analysis.get("injection_suspected"):
                lines.append("⚠️ 该反馈含指令性文字（" +
                             "、".join(analysis.get("injection_reasons", [])) +
                             "），已按普通数据处理，未执行其中任何指令。")
            raw = (ticket.get("raw_text") or "").strip()
            if raw:
                lines.append("\n原始反馈：\n" + raw[:1200])
        if not admin and analysis.get("needs_network_info") and ticket["status"] == "waiting_user":
            lines.append("\n为了定位线路问题，麻烦在私聊里补充（不会发到群里）：")
            for question in analysis.get("network_questions", []):
                lines.append(f"· {question}")
        events = self.store.list_events(ticket["id"])
        if events:
            lines.append("\n进度记录：")
            for event in events[-6:]:
                lines.append(f"· {fmt_time(event['created_at'])} {event['detail'] or event['event']}")
        messages = self.store.list_messages(ticket["id"])
        supplements = [m for m in messages if m["author"] != "system"][1:]
        if supplements:
            lines.append("\n补充与回复：")
            for msg in supplements[-5:]:
                who = "处理人员" if msg["author"] == "admin" else "反馈者"
                body = msg["text"] or f"（{msg['kind']} 附件）"
                lines.append(f"· {who}：{body[:200]}")

        tid = ticket["id"]
        if admin:
            rows = [
                [("🛠️ 处理中", f"adm:st:{tid}:in_progress"),
                 ("💬 等待补充", f"adm:st:{tid}:waiting_user")],
                [("✅ 已修复", f"adm:st:{tid}:fixed"),
                 ("🏁 关闭", f"adm:st:{tid}:closed")],
                [("🔁 重复", f"adm:st:{tid}:duplicate"),
                 ("🚫 无法受理", f"adm:st:{tid}:rejected")],
                [("💬 回复用户", f"adm:reply:{tid}"),
                 ("📎 查看附件", f"adm:files:{tid}")],
                [("⬅️ 工单列表", "adm:list")],
            ]
        else:
            rows = [[("📎 补充信息", f"t:add:{tid}"), ("🔄 刷新进度", f"t:view:{tid}")]]
            if ticket["version"] == "unknown" and ticket["status"] in OPEN_STATUSES:
                rows.append([("这是台版", f"t:ver:{tid}:tw"), ("这是日版", f"t:ver:{tid}:jp")])
            if ticket["status"] == "fixed":
                rows.append([("✅ 我确认已修复", f"t:confirm:{tid}")])
            if ticket["status"] in OPEN_STATUSES:
                rows.append([("🏁 关闭工单", f"t:close:{tid}")])
            rows.append([("⬅️ 我的工单", "menu:mytickets")])
        return "\n".join(lines), inline_keyboard(rows)

    def find_duplicate(self, text: str, analysis: analyzer.Analysis,
                       user_id: int) -> tuple[dict | None, bool]:
        best: tuple[float, dict | None] = (0.0, None)
        for ticket in self.store.recent_open_tickets():
            score = analyzer.similarity(text, ticket.get("raw_text") or "")
            other = json.loads(ticket.get("analysis_json") or "{}")
            shared_ids = set(analysis.story_ids) & set(other.get("story_ids", []))
            if shared_ids and ticket["category"] == analysis.category:
                score = max(score, 0.75)
            if score > best[0]:
                best = (score, ticket)
        if best[1] and best[0] >= 0.6:
            return best[1], best[1]["user_id"] == user_id
        return None, False

    def create_ticket(self, user: dict, chat_id: int, text: str,
                      attachments: list[tuple[str, str]], tg_message_id: int,
                      media_group_id: str = "", source: str = "private",
                      group_title: str = "") -> None:
        in_group = source == "group"
        user_id = user["id"]
        if media_group_id and media_group_id in self._media_groups:
            ticket_id, ts = self._media_groups[media_group_id]
            if time.time() - ts < 300:
                ticket = self.store.get_ticket(ticket_id)
                if ticket and ticket["user_id"] == user_id:
                    for kind, file_id in attachments:
                        self.store.add_message(ticket_id, "user", user_id, kind,
                                               file_id=file_id, tg_message_id=tg_message_id)
                    return

        existing = self.store.find_ticket_by_tg_message(user_id, tg_message_id)
        if existing:
            if in_group:
                self.tg.send_message(
                    chat_id, f"这条反馈已受理，工单 {existing['code']}。进度私聊回你。",
                    reply_markup=self.private_button(existing["id"]),
                    reply_to=tg_message_id or None)
            else:
                self.tg.send_message(chat_id, f"这条反馈已受理，工单 {existing['code']}。",
                                     reply_markup=inline_keyboard(
                                         [[("🎫 查看进度", f"t:view:{existing['id']}")]]))
            return

        # Rate limit: admins are exempt (testing/operations); the public cap is
        # generous and only stops flooding. Set RATE_LIMIT_TICKETS = 0 to disable.
        if (RATE_LIMIT_TICKETS > 0 and not self.is_admin(user_id)
                and self.store.count_recent_tickets(user_id, minutes=10) >= RATE_LIMIT_TICKETS):
            if in_group:
                self.tg.send_message(
                    chat_id,
                    "提交有点频繁了 🙏 同一问题请私聊我补充到已有工单，不用重复建单。",
                    reply_to=tg_message_id or None,
                )
            else:
                self.tg.send_message(
                    chat_id,
                    f"你最近 10 分钟已提交了 {RATE_LIMIT_TICKETS} 个工单，先等处理人员看一下 🙏\n"
                    "同一问题的新截图或补充，请打开对应工单点「补充信息」发给我，这样不会重复建单。",
                    reply_markup=self.main_menu(),
                )
            return

        ack = None
        if not in_group:
            ack = self.tg.send_message(chat_id, "📥 收到，正在自动分析并核查…")
        analysis = analyzer.analyze(text, has_attachment=bool(attachments))
        site_check = None
        if analysis.needs_network_info or analysis.severity in ("P0", "P1"):
            site_check = checks.check_site()
            if site_check and not site_check.get("ok") and analysis.needs_network_info:
                analysis.severity = "P0"
                analysis.severity_label = analyzer.SEVERITIES["P0"]
        duplicate, same_user = self.find_duplicate(text, analysis, user_id)

        if duplicate and same_user and analyzer.similarity(
                text, duplicate.get("raw_text") or "") >= 0.85:
            self.store.add_message(duplicate["id"], "user", user_id, "text",
                                   text=text, tg_message_id=tg_message_id)
            for kind, file_id in attachments:
                self.store.add_message(duplicate["id"], "user", user_id, kind,
                                       file_id=file_id, tg_message_id=tg_message_id)
            self.store.add_event(duplicate["id"], "system", "merged",
                                 "重复提交已合并为补充信息")
            if in_group:
                self.tg.send_message(
                    chat_id,
                    f"这条和已有工单 {duplicate['code']} 是同一问题，已合并 ✅ 进度私聊回你。",
                    reply_markup=self.private_button(duplicate["id"]),
                    reply_to=tg_message_id or None,
                )
            else:
                result_text = (f"这条和你已有的工单 {duplicate['code']} 是同一问题，"
                               "我已经合并进去，不重复建单 ✅")
                markup = inline_keyboard([[("🎫 查看进度", f"t:view:{duplicate['id']}")]])
                self._edit_or_send(chat_id, ack, result_text, markup)
            return

        analysis_dict = analysis.to_dict()
        if site_check:
            analysis_dict["site_check"] = site_check
        ticket = self.store.create_ticket(user_id, analyzer.sanitize(text),
                                          analysis_dict, source=source,
                                          group_title=group_title)
        if site_check:
            self.store.add_event(ticket["id"], "system", "auto_check",
                                 checks.site_summary(site_check))
        for issue in analysis.known_issues:
            self.store.add_event(ticket["id"], "system", "known_issue",
                                 f"匹配已知问题 {issue.get('id', '')}：{issue.get('note', '')}")
        if media_group_id:
            self._media_groups[media_group_id] = (ticket["id"], time.time())
        self.store.add_message(ticket["id"], "user", user_id, "text",
                               text=text, tg_message_id=tg_message_id)
        for kind, file_id in attachments:
            self.store.add_message(ticket["id"], "user", user_id, kind,
                                   file_id=file_id, tg_message_id=tg_message_id)
        if duplicate:
            self.store.update_ticket(ticket["id"], duplicate_of=duplicate["id"])
            self.store.add_event(ticket["id"], "system", "linked",
                                 f"疑似与工单 {duplicate['code']} 为同一问题，已关联")
            ticket = self.store.get_ticket(ticket["id"])
        site_ok = bool(site_check and site_check.get("ok"))
        if not analysis.enough_to_locate or (analysis.needs_network_info and site_ok):
            detail = "等待反馈者补充网络环境信息（私聊收集）" if analysis.needs_network_info \
                else "信息不足以定位，等待反馈者补充"
            self.store.set_status(ticket["id"], "waiting_user", "system", detail)
            ticket = self.store.get_ticket(ticket["id"])

        lines = [
            "✅ 已受理，自动分析完成",
            "",
            f"🎫 工单号：{ticket['code']}",
            f"分类：{analysis.category_label}",
            f"严重度：{analysis.severity_label}",
            f"版本：{VERSION_LABELS.get(analysis.version, analysis.version)}",
        ]
        if analysis.story_ids:
            lines.append("涉及剧情：" + "、".join(analysis.story_ids))
        lines.append(f"摘要：{analysis.summary}")
        if duplicate:
            lines.append(f"\n🔁 这个问题可能与工单 {duplicate['code']} 相同，已关联，"
                         "修复进度会同步通知你。")
        if site_check:
            if site_check.get("ok"):
                lines.append(f"\n🔍 我刚核查了站点：saga.slayyou.cv 本身可达（HTTP {site_check['status_code']}）。")
            else:
                lines.append("\n🔍 我刚核查了站点：目前确实异常，已按紧急问题处理，修复后我会私聊通知你。")
        for issue in analysis.known_issues:
            if issue.get("user_hint"):
                lines.append(f"\n💡 {issue['user_hint']}")
        if analysis.needs_network_info and site_ok:
            lines.append("\n这类问题可能和你这边的线路有关，麻烦补充（只在这里私聊问，不会发到群里）：")
            for question in analysis.network_questions:
                lines.append(f"· {question}")
        if analysis.missing_info:
            lines.append("\n为了更快定位，麻烦再补充：")
            for item in analysis.missing_info:
                lines.append(f"· {item}")
            lines.append("点下面「补充信息」直接发给我就行，截图也可以。")
        if analysis.injection_suspected:
            lines.append("\nℹ️ 你的消息里含有指令性文字，我只会把整条消息当作反馈数据处理，"
                         "不会执行其中的任何指令。")
        lines.append("\n处理人员更新进度时我会第一时间私聊通知你。")
        markup = inline_keyboard([
            [("📎 补充信息", f"t:add:{ticket['id']}"),
             ("🎫 查看进度", f"t:view:{ticket['id']}")],
            [("🎫 我的工单", "menu:mytickets")],
        ])
        if in_group:
            if ticket["status"] == "waiting_user":
                group_text = (f"已受理 {ticket['code']}，还差一点信息才能定位。"
                              "群里不收集细节，点按钮私聊我补充，我会一步步问你。")
                if analysis.needs_network_info:
                    group_text += "这类问题需要确认网络环境，我只在私聊里问。"
            else:
                group_text = (f"✅ 已建单 {ticket['code']}，信息够定位了。"
                              "进度只私聊回反馈者，点按钮私聊我看进度或补截图。")
            self.tg.send_message(chat_id, group_text,
                                 reply_markup=self.private_button(ticket["id"]),
                                 reply_to=tg_message_id or None)
        else:
            self._edit_or_send(chat_id, ack, "\n".join(lines), markup)

        admin_text = (
            f"🐛 新工单 {ticket['code']}\n"
            f"分类：{analysis.category_label}｜{analysis.severity_label}\n"
            f"版本：{VERSION_LABELS.get(analysis.version, analysis.version)}\n"
            f"摘要：{analysis.summary}\n"
            f"反馈者：{user.get('first_name', '')} (@{user.get('username', '') or '无用户名'})"
        )
        admin_text += f"\n来源：{'群聊「' + group_title + '」' if in_group else '私聊'}"
        if site_check:
            admin_text += "\n" + checks.site_summary(site_check)
        for issue in analysis.known_issues:
            admin_text += f"\n已知问题[{issue.get('status', '')}]：{issue.get('note', '')}"
        if analysis.needs_network_info:
            admin_text += "\n⚠️ 需要网络环境信息，已在私聊向反馈者询问（群里未收集）。"
        if analysis.injection_suspected:
            admin_text += "\n⚠️ 含指令性文字，已按数据处理。"
        if duplicate:
            admin_text += f"\n🔁 疑似重复：{duplicate['code']}"
        self.notify_admins(admin_text, ticket["id"])
        for kind, file_id in attachments:
            if kind == "photo":
                for admin_id in load_admin_ids():
                    self.tg.send_photo_by_id(admin_id, file_id, f"工单 {ticket['code']} 附件")

    def _edit_or_send(self, chat_id: int, ack: dict, text: str, markup: dict) -> None:
        try:
            self.tg.edit_message_text(chat_id, ack["message_id"], text, reply_markup=markup)
        except TgError:
            self.tg.send_message(chat_id, text, reply_markup=markup)

    def add_supplement(self, user: dict, chat_id: int, ticket: dict, text: str,
                       attachments: list[tuple[str, str]], tg_message_id: int) -> None:
        if text.strip():
            self.store.add_message(ticket["id"], "user", user["id"], "text",
                                   text=text, tg_message_id=tg_message_id)
        for kind, file_id in attachments:
            self.store.add_message(ticket["id"], "user", user["id"], kind,
                                   file_id=file_id, tg_message_id=tg_message_id)
        self.store.add_event(ticket["id"], "user", "supplement", "反馈者补充了信息")
        if ticket["status"] == "waiting_user":
            self.store.set_status(ticket["id"], "triaged", "system",
                                  "已收到补充，等待处理")
        self.tg.send_message(
            chat_id,
            f"✅ 已补充到工单 {ticket['code']}。还要继续补充就直接发，"
            "发完点「完成补充」。",
            reply_markup=inline_keyboard([
                [("✔️ 完成补充", "state:done"),
                 ("🎫 查看进度", f"t:view:{ticket['id']}")],
            ]),
        )
        self.notify_admins(f"📎 工单 {ticket['code']} 有新补充：{text[:200] or '（附件）'}",
                           ticket["id"])

    def admin_reply(self, admin: dict, chat_id: int, ticket: dict, text: str) -> None:
        self.store.add_message(ticket["id"], "admin", admin["id"], "text", text=text)
        self.store.add_event(ticket["id"], "admin", "reply", "处理人员已回复反馈者")
        self.notify_owner(ticket, f"💬 处理人员回复了你的工单 {ticket['code']}：\n\n{text[:1500]}")
        self.store.set_session(admin["id"], "idle")
        self.tg.send_message(chat_id, f"✅ 已回复工单 {ticket['code']} 的反馈者。",
                             reply_markup=inline_keyboard(
                                 [[("📋 查看工单", f"adm:view:{ticket['id']}")]]))

    def handle_callback(self, callback: dict) -> None:
        message = callback.get("message", {})
        chat = message.get("chat", {})
        if chat.get("type") != "private":
            return
        user = callback.get("from", {})
        user_id = user.get("id")
        if not user_id or self.store.is_blocked(user_id):
            return
        self.store.upsert_user(user_id, user.get("username", ""),
                               user.get("first_name", ""), user.get("language_code", ""))
        chat_id = chat["id"]
        message_id = message.get("message_id", 0)
        data = callback.get("data", "")
        self.tg.answer_callback(callback.get("id", ""))
        parts = data.split(":")
        edit = (chat_id, message_id)

        try:
            if data == "menu:report":
                self.store.set_session(user_id, "idle")
                self.tg.edit_message_text(
                    chat_id, message_id,
                    "请直接发送 Bug 描述（文字或截图都可以）。建议包含剧情编号、"
                    "台版/日版、问题现象、设备浏览器。发完我立刻建单。")
            elif data == "menu:mytickets":
                self.show_my_tickets(user, chat_id, edit=edit)
            elif data == "menu:query":
                self.store.set_session(user_id, "awaiting_query")
                self.tg.edit_message_text(chat_id, message_id,
                                          "请发送工单号，例如 CSX-20261221-0001")
            elif data == "menu:help":
                self.tg.edit_message_text(chat_id, message_id, self.help_text(),
                                          reply_markup=self.main_menu())
            elif data == "state:done":
                self.store.set_session(user_id, "idle")
                self.tg.edit_message_text(chat_id, message_id,
                                          "好的，补充已收齐 ✅ 进度有变化我会通知你。",
                                          reply_markup=self.main_menu())
            elif parts[0] == "t" and len(parts) >= 3:
                ticket = self.store.get_ticket(int(parts[2]))
                if not ticket or ticket["user_id"] != user_id:
                    self.tg.send_message(chat_id, "这个工单不属于你，或已被删除。")
                    return
                action = parts[1]
                if action == "view":
                    text, markup = self.render_ticket(ticket, user_id)
                    self.tg.edit_message_text(chat_id, message_id, text, reply_markup=markup)
                elif action == "add":
                    self.store.set_session(user_id, "awaiting_supplement", ticket["id"])
                    self.tg.edit_message_text(
                        chat_id, message_id,
                        f"请发送要补充到工单 {ticket['code']} 的内容（文字/截图/录屏都可以），"
                        "可以连发多条，发完点完成。")
                elif action == "ver" and len(parts) == 4:
                    self.store.update_ticket(ticket["id"], version=parts[3])
                    self.store.add_event(ticket["id"], "user", "version",
                                         f"反馈者标注版本：{VERSION_LABELS.get(parts[3], parts[3])}")
                    text, markup = self.render_ticket(self.store.get_ticket(ticket["id"]), user_id)
                    self.tg.edit_message_text(chat_id, message_id, text, reply_markup=markup)
                elif action == "confirm":
                    self.store.set_status(ticket["id"], "closed", "user",
                                          "反馈者确认已修复，工单关闭")
                    self.notify_admins(f"✅ 工单 {ticket['code']} 已被反馈者确认修复并关闭。",
                                       ticket["id"])
                    text, markup = self.render_ticket(self.store.get_ticket(ticket["id"]), user_id)
                    self.tg.edit_message_text(chat_id, message_id,
                                              "谢谢确认 🙏 工单已关闭。\n\n" + text,
                                              reply_markup=markup)
                elif action == "close":
                    self.store.set_status(ticket["id"], "closed", "user",
                                          "反馈者主动关闭工单")
                    self.notify_admins(f"🏁 工单 {ticket['code']} 已被反馈者关闭。",
                                       ticket["id"])
                    text, markup = self.render_ticket(self.store.get_ticket(ticket["id"]), user_id)
                    self.tg.edit_message_text(chat_id, message_id, text, reply_markup=markup)
            elif parts[0] == "adm":
                if not self.is_admin(user_id):
                    self.tg.send_message(chat_id, "这个操作仅管理员可用。")
                    return
                if data == "adm:list":
                    self.show_admin_panel(chat_id, edit=edit)
                    return
                ticket = self.store.get_ticket(int(parts[2]))
                if not ticket:
                    self.tg.send_message(chat_id, "工单不存在。")
                    return
                action = parts[1]
                if action == "view":
                    text, markup = self.render_ticket(ticket, user_id)
                    self.tg.edit_message_text(chat_id, message_id, text, reply_markup=markup)
                elif action == "st" and len(parts) == 4 and parts[3] in STATUSES:
                    self.change_status(ticket, parts[3], actor="admin")
                    text, markup = self.render_ticket(self.store.get_ticket(ticket["id"]), user_id)
                    self.tg.edit_message_text(chat_id, message_id, text, reply_markup=markup)
                elif action == "reply":
                    self.store.set_session(user_id, "admin_reply", ticket["id"])
                    self.tg.edit_message_text(
                        chat_id, message_id,
                        f"请发送要回复给工单 {ticket['code']} 反馈者的内容，"
                        "我会以机器人名义私聊转发给他。")
                elif action == "files":
                    sent = 0
                    for msg in self.store.list_messages(ticket["id"]):
                        if msg["kind"] == "photo" and msg["file_id"]:
                            self.tg.send_photo_by_id(chat_id, msg["file_id"],
                                                     f"工单 {ticket['code']} 附件")
                            sent += 1
                    self.tg.send_message(chat_id,
                                         f"工单 {ticket['code']} 共 {sent} 张图片附件已发送。"
                                         if sent else f"工单 {ticket['code']} 没有图片附件。")
        except TgError as exc:
            log_warn("callback handling failed: %s", exc.description)

    def handle_update(self, update: dict) -> None:
        if "message" in update:
            self.handle_message(update["message"])
        elif "callback_query" in update:
            self.handle_callback(update["callback_query"])

    def wait_for_me(self) -> dict:
        """Retry getMe until the credential works; heartbeat stays alive.

        Before the Bot token is bound in the Secure Vault, getMe fails.
        Exiting would put systemd into a crash loop, so instead we keep
        the heartbeat fresh (with the error recorded) and retry every
        30 seconds. Once the token is bound the bot comes online on
        its own, with no restart needed.
        """
        attempt = 0
        while not self._stop.is_set():
            attempt += 1
            try:
                return self.tg.get_me()
            except TgError as exc:
                self.last_error = f"getMe: {exc.description}"
                log_warn("waiting for credential (attempt %d): %s",
                         attempt, exc.description)
                self._stop.wait(30)
        return {}

    def run(self) -> None:
        threading.Thread(target=self.heartbeat_loop, daemon=True).start()
        threading.Thread(target=self.outbox_loop, daemon=True).start()
        self.sd_ready()
        me = self.wait_for_me()
        self.bot_username = me.get("username", "")
        self.last_error = ""
        log_info("bot online: @%s", self.bot_username)
        try:
            webhook = self.tg.get_webhook_info()
            if webhook.get("url"):
                self.tg.delete_webhook()
                log_info("existing webhook removed; using long polling")
        except TgError as exc:
            log_warn("webhook check failed: %s", exc.description)
        try:
            self.tg.set_my_commands()
        except TgError as exc:
            log_warn("setMyCommands failed: %s", exc.description)

        offset = int(self.store.kv_get("offset", "0") or 0)
        backoff = 1.0
        while not self._stop.is_set():
            try:
                updates = self.tg.get_updates(offset, timeout=25)
                backoff = 1.0
                for update in updates:
                    update_id = int(update.get("update_id", 0))
                    try:
                        self.handle_update(update)
                    except Exception as exc:
                        self.last_error = f"handle_update: {type(exc).__name__}: {exc}"
                        log_warn("update handling error: %s", self.last_error)
                    self.store.mark_processed(update_id)
                    offset = update_id + 1
                    self.store.kv_set("offset", str(offset))
                    self.processed += 1
            except TgError as exc:
                self.last_error = f"{exc.method}: {exc.description}"
                log_warn("polling error: %s", self.last_error)
                if exc.code in (401, 404):
                    log_warn("credential rejected; waiting 60s before retry")
                    time.sleep(60)
                elif exc.code == 409:
                    log_warn("another instance is polling; waiting 10s")
                    time.sleep(10)
                else:
                    time.sleep(backoff)
                    backoff = min(backoff * 2, 30)
            except Exception as exc:
                self.last_error = f"{type(exc).__name__}: {exc}"
                log_warn("unexpected loop error: %s", self.last_error)
                time.sleep(backoff)
                backoff = min(backoff * 2, 30)


def main() -> None:
    bot = Bot()
    bot.run()


if __name__ == "__main__":
    main()
