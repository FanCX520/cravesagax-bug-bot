"""Minimal Telegram Bot API client (stdlib only).

Credential handling
-------------------
On the Muse VM the bot token lives in the Secure Vault connection
``custom.telegram-bot-api``. This client only ever builds URLs with a
surrogate placeholder; the real token is substituted on egress and is
never present in code, files, environment or logs.

For self-hosting elsewhere (e.g. Fan's own server), set the environment
variable CRAVE_TG_BOT_TOKEN and the client will use it directly. That
path is never used on the Muse VM.
"""

from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.request

API_HOST = "api.telegram.org"
CREDENTIAL_NAME = "custom.telegram-bot-api"

sys.path.insert(0, "/opt/muse/skills/custom-connector-setup/bin")
try:
    from dynamic_credentials import dynamic_credential_entry
except Exception:  # pragma: no cover - self-hosted fallback
    dynamic_credential_entry = None


class TgError(RuntimeError):
    def __init__(self, method: str, description: str, code: int = 0):
        super().__init__(f"{method} failed ({code}): {description}")
        self.method = method
        self.description = description
        self.code = code


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        raise TgError("http", "redirect refused", 0)


class TgClient:
    def __init__(self):
        self._opener = urllib.request.build_opener(_NoRedirect())
        self._env_token = os.environ.get("CRAVE_TG_BOT_TOKEN", "").strip()

    def _url(self, method: str) -> str:
        template = f"https://{API_HOST}/bot{{}}/{method}"
        if self._env_token:
            return template.replace("{}", self._env_token, 1)
        if dynamic_credential_entry is None:
            raise TgError(method, "credential helper unavailable", 0)
        entry = dynamic_credential_entry(CREDENTIAL_NAME)
        surrogate = str(entry.get("surrogate", "")).strip()
        if not surrogate.startswith("hsurr:"):
            raise TgError(method, "credential helper returned no surrogate", 0)
        # Insert the surrogate raw (not percent-quoted): with the
        # /bot{} path placement, quoting breaks the credential swap
        # and Telegram answers 404. Verified against getMe 2026-12-21.
        return template.replace("{}", surrogate, 1)

    def call(self, method: str, params: dict | None = None, timeout: float = 40) -> object:
        try:
            url = self._url(method)
        except TgError:
            raise
        except Exception as exc:
            raise TgError(method, f"credential unavailable ({type(exc).__name__})", 0)
        body = json.dumps(params or {}, ensure_ascii=False).encode("utf-8")
        request = urllib.request.Request(
            url,
            data=body,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with self._opener.open(request, timeout=timeout) as response:
                payload = json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            try:
                payload = json.loads(exc.read().decode("utf-8"))
                raise TgError(method, payload.get("description", exc.reason), exc.code)
            except TgError:
                raise
            except Exception:
                raise TgError(method, f"HTTP {exc.code}", exc.code)
        except TgError:
            raise
        except Exception as exc:
            raise TgError(method, f"network error: {type(exc).__name__}", 0)
        if not payload.get("ok"):
            raise TgError(method, payload.get("description", "unknown error"),
                          int(payload.get("error_code", 0)))
        return payload.get("result")

    # -- convenience wrappers ------------------------------------------------
    def get_me(self) -> dict:
        return self.call("getMe")

    def get_webhook_info(self) -> dict:
        return self.call("getWebhookInfo")

    def delete_webhook(self) -> bool:
        return bool(self.call("deleteWebhook", {"drop_pending_updates": False}))

    def get_updates(self, offset: int, timeout: int = 25) -> list[dict]:
        return self.call(
            "getUpdates",
            {
                "offset": offset,
                "timeout": timeout,
                "limit": 50,
                "allowed_updates": ["message", "callback_query"],
            },
            timeout=timeout + 15,
        ) or []

    def send_message(self, chat_id: int, text: str, reply_markup: dict | None = None,
                     reply_to: int | None = None) -> dict:
        params: dict = {
            "chat_id": chat_id,
            "text": text[:4096],
            "disable_web_page_preview": True,
        }
        if reply_markup:
            params["reply_markup"] = reply_markup
        if reply_to:
            params["reply_parameters"] = {"message_id": reply_to}
        try:
            return self.call("sendMessage", params)
        except TgError as exc:
            # The message being replied to may have been deleted while the
            # bot was offline; resend without the reply reference instead
            # of dropping the ack entirely.
            if reply_to and "message to be replied not found" in exc.description:
                params.pop("reply_parameters", None)
                return self.call("sendMessage", params)
            raise

    def edit_message_text(self, chat_id: int, message_id: int, text: str,
                          reply_markup: dict | None = None) -> dict:
        params: dict = {
            "chat_id": chat_id,
            "message_id": message_id,
            "text": text[:4096],
            "disable_web_page_preview": True,
        }
        if reply_markup:
            params["reply_markup"] = reply_markup
        return self.call("editMessageText", params)

    def answer_callback(self, callback_id: str, text: str = "") -> None:
        try:
            self.call("answerCallbackQuery", {"callback_query_id": callback_id, "text": text[:200]})
        except TgError:
            pass

    def send_chat_action(self, chat_id: int, action: str = "typing") -> None:
        try:
            self.call("sendChatAction", {"chat_id": chat_id, "action": action}, timeout=10)
        except TgError:
            pass

    def send_photo_by_id(self, chat_id: int, file_id: str, caption: str = "") -> None:
        try:
            self.call("sendPhoto", {"chat_id": chat_id, "photo": file_id,
                                    "caption": caption[:1000]})
        except TgError:
            pass

    def set_my_commands(self) -> None:
        commands = [
            {"command": "start", "description": "开始 / 主菜单"},
            {"command": "bug", "description": "提交 Bug（群里用 /bug 加描述）"},
            {"command": "report", "description": "提交 Bug"},
            {"command": "mytickets", "description": "我的工单"},
            {"command": "query", "description": "按编号查询工单"},
            {"command": "help", "description": "使用说明"},
            {"command": "cancel", "description": "取消当前操作"},
            {"command": "whoami", "description": "查看我的 Telegram ID"},
        ]
        self.call("setMyCommands", {"commands": commands})


def inline_keyboard(rows: list[list[tuple[str, str]]]) -> dict:
    """rows: list of rows, each a list of (label, callback_data)."""
    return {
        "inline_keyboard": [
            [{"text": label, "callback_data": data[:64]} for label, data in row]
            for row in rows
        ]
    }


def url_keyboard(rows: list[list[tuple[str, str]]]) -> dict:
    """rows: list of rows, each a list of (label, url)."""
    return {
        "inline_keyboard": [
            [{"text": label, "url": url} for label, url in row]
            for row in rows
        ]
    }
