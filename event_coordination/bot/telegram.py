"""Telegram Bot API long polling for the private U3 conversation."""
import json
import logging
import re
from collections.abc import Mapping
from threading import Event, Lock, Thread
from time import sleep
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from .model import Incoming

LOG = logging.getLogger(__name__)


class TelegramError(Exception):
    def __init__(self, status, retry_after=0, description=""):
        self.status = status
        self.retry_after = retry_after
        self.description = description if isinstance(description, str) else ""
        super().__init__(f"Telegram Bot API status {status}")


def object_value(value):
    return value if isinstance(value, Mapping) else {}


def private_update(update, bot_id):
    update_id = update.get("update_id")
    if type(update_id) is not int or update_id < 0:
        return None
    query = object_value(update.get("callback_query"))
    message = object_value(query.get("message") if query else update.get("message"))
    sender = object_value(query.get("from") if query else message.get("from"))
    chat = object_value(message.get("chat"))
    sender_id = sender.get("id")
    if (type(sender_id) is not int or not 0 < sender_id < 2**63 or sender.get("is_bot") is not False
            or chat.get("type") != "private" or chat.get("id") != sender_id
            or message.get("business_connection_id")):
        return None
    if query:
        query_id, callback = query.get("id"), query.get("data")
        if not isinstance(query_id, str) or not isinstance(callback, str) or not callback:
            return None
        message_id = message.get("message_id")
        if type(message_id) is not int or message_id <= 0 or message.get("date") == 0:
            return None
        return Incoming(sender_id, f"{bot_id}:{update_id}:c:{query_id}", callback=callback,
                        message_id=message_id), query_id
    message_id = message.get("message_id")
    if type(message_id) is not int:
        return None
    text = message.get("text", "")
    photos = message.get("photo")
    photo = ""
    if isinstance(photos, list) and photos:
        photo = object_value(photos[-1]).get("file_id", "")
    return Incoming(sender_id, f"{bot_id}:{update_id}:m:{message_id}",
                    text=text if isinstance(text, str) else "",
                    photo=photo if isinstance(photo, str) else ""), None


def message_parts(text, *, limit=2000):
    """Stay within Telegram's text limit even for supplementary Unicode characters."""
    while len(text) > limit:
        cut = text.rfind("\n", 0, limit)
        if cut < limit // 2:
            cut = limit
        yield text[:cut]
        text = text[cut:].lstrip("\n")
    if text:
        yield text


class TelegramClient:
    def __init__(self, token):
        if not re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]+", token):
            raise ValueError("Set TELEGRAM_BOT_TOKEN to the BotFather token")
        self._base = f"https://api.telegram.org/bot{token}/"

    def call(self, method, params=None, *, timeout=15):
        request = Request(self._base + method, data=json.dumps(params or {}).encode("utf-8"),
                          headers={"Content-Type": "application/json"})
        try:
            with urlopen(request, timeout=timeout) as response:
                status = response.status
                payload = json.load(response)
        except HTTPError as exc:
            status = exc.code
            with exc:
                try:
                    payload = json.load(exc)
                except (ValueError, OSError):
                    payload = {}
        except (URLError, OSError, ValueError) as exc:
            raise TelegramError(0) from None
        if isinstance(payload, dict):
            if payload.get("ok") is True and "result" in payload:
                return payload["result"]
            code = payload.get("error_code", status)
            delay = object_value(payload.get("parameters")).get("retry_after", 0)
            description = payload.get("description", "")
            raise TelegramError(
                code if type(code) is int else status,
                delay if type(delay) is int and delay > 0 else 0,
                description if isinstance(description, str) else "",
            )
        raise TelegramError(status)

    def send(self, sender_id, reply, *, message_id=None):
        parts = list(message_parts(reply.text))
        for index, part in enumerate(parts):
            params = {"chat_id": sender_id, "text": part, "link_preview_options": {"is_disabled": True}}
            if index == len(parts) - 1 and reply.buttons:
                params["reply_markup"] = {"inline_keyboard": [
                    [{"text": button.label, "callback_data": button.callback}] for button in reply.buttons
                ]}
            if message_id is not None and reply.replace and len(parts) == 1:
                try:
                    self.call("editMessageText", {**params, "message_id": message_id})
                    return
                except TelegramError as exc:
                    if exc.status != 400:
                        raise
            self.call("sendMessage", params)


def deliver_update(client, assistant, bot_id, update, *, join_handler=None):
    if join_handler is not None and join_handler.handle(update) is not None:
        return
    parsed = private_update(update, bot_id)
    if parsed is None:
        return
    incoming, query_id = parsed
    if query_id:
        try:
            client.call("answerCallbackQuery", {"callback_query_id": query_id})
        except TelegramError as exc:
            if exc.status != 400:
                raise
    reply = assistant.handle(incoming)
    try:
        client.send(incoming.sender, reply, message_id=incoming.message_id)
    except TelegramError as exc:
        if exc.status != 403:
            raise


class TickScheduler:
    """Run one in-process tick loop. Skips a beat if the previous tick is still running."""

    def __init__(self, tick, *, wait=1.0):
        self._tick = tick
        self._wait = wait if isinstance(wait, (int, float)) and wait > 0 else 1.0
        self._stop = Event()
        self._busy = Lock()
        self._thread = None

    @property
    def alive(self) -> bool:
        thread = self._thread
        return thread is not None and thread.is_alive()

    def start(self):
        if self._tick is None or self._thread is not None:
            return self
        self._thread = Thread(target=self._loop, name="u4-tick", daemon=True)
        self._thread.start()
        return self

    def stop(self, timeout=5):
        self._stop.set()
        thread = self._thread
        if thread is not None:
            thread.join(timeout=timeout)
        self._thread = None

    def _loop(self):
        while not self._stop.is_set():
            if self._busy.acquire(blocking=False):
                try:
                    self._tick()
                except Exception:
                    LOG.exception("Background tick failed")
                finally:
                    self._busy.release()
            if self._stop.wait(timeout=self._wait):
                break


def poll(client, assistant, bot_id, *, join_handler=None, tick=None, tick_wait=1.0):
    offset = None
    delay = 1
    scheduler = TickScheduler(tick, wait=tick_wait).start() if tick is not None else None
    try:
        while True:
            try:
                allowed = ["message", "callback_query"]
                if join_handler is not None:
                    allowed = ["message", "callback_query", "chat_join_request"]
                params = {"timeout": 30, "allowed_updates": allowed}
                if offset is not None:
                    params["offset"] = offset
                updates = client.call("getUpdates", params, timeout=40)
                for update in updates:
                    deliver_update(client, assistant, bot_id, update, join_handler=join_handler)
                    offset = update["update_id"] + 1
                if not updates:
                    offset = None
                delay = 1
            except TelegramError as exc:
                if exc.status in {400, 401, 404, 409}:
                    raise
                LOG.warning("Telegram Bot API status %s. Повтор запроса после паузы.", exc.status)
                sleep(max(exc.retry_after, delay))
                delay = min(30, delay * 2)
    finally:
        if scheduler is not None:
            scheduler.stop()
