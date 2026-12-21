#!/usr/bin/env python3
"""Operator CLI for the Crave Saga X ticket bot.

Used by Muse (chat turns and the 30-minute patrol) to autonomously
verify new tickets and update reporters. Writes go to the same SQLite
store the bot uses; user-visible replies are queued in the outbox and
delivered privately by the running bot within seconds.

Commands:
    botctl.py list [--open] [--after ID]
    botctl.py show <CSX-code>
    botctl.py note <CSX-code> <text>        internal verification note
    botctl.py reply <CSX-code> <text>       private reply to reporter
    botctl.py status <CSX-code> <status>    change status + notify reporter
    botctl.py severity <CSX-code> <P0-P3>   adjust severity after re-check
    botctl.py check-site                    saga site reachability check
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

BASE = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE))

import checks
from analyzer import SEVERITIES
from store import STATUSES, Store

STATUS_NOTES = {
    "in_progress": "处理人员已经开始处理你的工单 🛠️",
    "waiting_user": "处理人员需要你补充一点信息，打开工单点「补充信息」发给我即可 💬",
    "fixed": "这个问题已修复 ✅ 请打开站点确认一下，正常了点工单里的「我确认已修复」；还有问题直接补充说明。",
    "closed": "你的工单已关闭 🏁 有新问题随时再发给我。",
    "duplicate": "这个问题已有人反馈过，你的工单已与主工单关联，修复后会同步通知你 🔁",
    "rejected": "这条反馈暂时无法受理，可能是信息不足或不属于本站问题；有更多细节欢迎重新提交 🚫",
    "triaged": "你的工单已完成初步核查，等待处理 🔎",
    "received": "你的工单已受理 📥",
}


def main() -> int:
    store = Store(BASE / "data" / "tickets.db")
    args = sys.argv[1:]
    if not args:
        print(__doc__)
        return 2
    command = args[0]

    if command == "check-site":
        result = checks.check_site()
        print(json.dumps(result, ensure_ascii=False))
        print(checks.site_summary(result))
        return 0

    if command == "list":
        after = 0
        if "--after" in args:
            after = int(args[args.index("--after") + 1])
        tickets = store.tickets_after(after) if after else store.list_open_tickets(limit=30)
        for ticket in tickets:
            analysis = json.loads(ticket.get("analysis_json") or "{}")
            print(json.dumps({
                "id": ticket["id"], "code": ticket["code"],
                "status": ticket["status"], "category": ticket["category"],
                "severity": ticket["severity"], "version": ticket["version"],
                "source": ticket.get("source") or "private",
                "title": ticket["title"],
                "needs_network_info": analysis.get("needs_network_info", False),
                "enough_to_locate": analysis.get("enough_to_locate", False),
                "known_issues": [k.get("id") for k in analysis.get("known_issues", [])],
                "site_ok": (analysis.get("site_check") or {}).get("ok"),
                "created_at": ticket["created_at"],
            }, ensure_ascii=False))
        return 0

    if command in ("show", "note", "reply", "status", "severity"):
        if len(args) < 2:
            print(f"usage: botctl.py {command} <CSX-code> ...", file=sys.stderr)
            return 2
        ticket = store.get_ticket_by_code(args[1])
        if not ticket:
            print(f"ticket not found: {args[1]}", file=sys.stderr)
            return 1
        if command == "show":
            print(json.dumps(ticket, ensure_ascii=False, indent=2))
            print("--- messages ---")
            for msg in store.list_messages(ticket["id"]):
                print(json.dumps(msg, ensure_ascii=False))
            print("--- events ---")
            for event in store.list_events(ticket["id"], limit=20):
                print(json.dumps(event, ensure_ascii=False))
            return 0
        if command == "note":
            text = " ".join(args[2:]).strip()
            if not text:
                print("note text required", file=sys.stderr)
                return 2
            store.add_event(ticket["id"], "muse", "verify_note", text[:500])
            print(f"note recorded on {ticket['code']}")
            return 0
        if command == "reply":
            text = " ".join(args[2:]).strip()
            if not text:
                print("reply text required", file=sys.stderr)
                return 2
            store.add_message(ticket["id"], "admin", 0, "text", text=text)
            store.add_event(ticket["id"], "muse", "reply", "已通过核查通道回复反馈者")
            store.enqueue_outbox(
                ticket["user_id"], ticket["id"],
                f"💬 处理人员回复了你的工单 {ticket['code']}：\n\n{text[:1500]}")
            print(f"reply queued for {ticket['code']} reporter")
            return 0
        if command == "severity":
            if len(args) < 3 or args[2] not in SEVERITIES:
                print("severity must be one of: " + ", ".join(SEVERITIES), file=sys.stderr)
                return 2
            with store._lock, store._conn:
                store._conn.execute(
                    "UPDATE tickets SET severity=? WHERE id=?", (args[2], ticket["id"]))
            store.add_event(ticket["id"], "muse", "severity",
                            f"严重度调整为 {args[2]}（{SEVERITIES[args[2]]}）")
            print(f"{ticket['code']} severity -> {args[2]}")
            return 0
        if command == "status":
            if len(args) < 3 or args[2] not in STATUSES:
                print("status must be one of: " + ", ".join(STATUSES), file=sys.stderr)
                return 2
            status = args[2]
            store.set_status(ticket["id"], status, "muse")
            note = STATUS_NOTES.get(status, STATUSES[status])
            store.enqueue_outbox(
                ticket["user_id"], ticket["id"],
                f"🎫 工单 {ticket['code']} 进度更新\n{note}")
            print(f"{ticket['code']} -> {status}, reporter notified via outbox")
            return 0

    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main())
