"""Minimal Telegram Bot API client (messages, chat detection, streamable video upload)."""
import os

import requests

from ..util import mask
from .transfer import MultipartBody

API = os.environ.get("TELEGRAM_API_BASE", "https://api.telegram.org").rstrip("/")


class TelegramError(Exception):
    def __init__(self, msg, retry_after=None, fatal=False):
        super().__init__(msg)
        self.retry_after = retry_after
        self.fatal = fatal


def _url(token, method):
    return f"{API}/bot{token}/{method}"


def _parse(resp):
    try:
        j = resp.json()
    except ValueError:
        raise TelegramError(f"HTTP {resp.status_code} (not JSON)")
    if not j.get("ok"):
        params = j.get("parameters") or {}
        raise TelegramError(j.get("description", f"HTTP {resp.status_code}"),
                            retry_after=params.get("retry_after"),
                            fatal=resp.status_code in (400, 401, 403, 404))
    return j["result"]


def call(token, method, data=None, timeout=20):
    if not token:
        raise TelegramError("Bot token is empty", fatal=True)
    try:
        return _parse(requests.post(_url(token, method), data=data or {}, timeout=timeout))
    except requests.RequestException as e:
        raise TelegramError(mask(e))


def get_me(token):
    return call(token, "getMe", timeout=15)


def send_message(token, chat_id, text):
    if not chat_id:
        raise TelegramError("Chat ID is empty", fatal=True)
    return call(token, "sendMessage", {"chat_id": chat_id, "text": text[:4000]}, timeout=20)


def detect_chat(token):
    """Look at the latest messages sent to the bot and return the newest chat."""
    updates = call(token, "getUpdates", {"limit": 50, "timeout": 0}, timeout=20)
    for u in reversed(updates):
        for key in ("message", "channel_post", "edited_message", "my_chat_member"):
            m = u.get(key)
            if m and m.get("chat"):
                c = m["chat"]
                name = c.get("title") or " ".join(x for x in (c.get("first_name"), c.get("last_name")) if x) \
                    or c.get("username") or ""
                return {"chat_id": str(c["id"]), "name": name}
    return None


def send_video(token, chat_id, path, caption, transfer, thumb=None, duration=None, width=None, height=None):
    """Upload a streamable MP4. `transfer` tracks progress and lets the caller cancel."""
    if not token:
        raise TelegramError("Bot token is empty", fatal=True)
    if not chat_id:
        raise TelegramError("Chat ID is empty", fatal=True)
    fields = {"chat_id": chat_id, "caption": caption, "supports_streaming": "true"}
    if duration:
        fields["duration"] = str(int(round(duration)))
    if width and height:
        fields["width"] = str(int(width))
        fields["height"] = str(int(height))
    files = [("video", os.path.basename(path), path, "video/mp4")]
    if thumb and os.path.exists(thumb):
        fields["thumbnail"] = "attach://thumb"
        files.append(("thumb", "thumb.jpg", thumb, "image/jpeg"))
    body = MultipartBody(fields, files, transfer)
    try:
        resp = requests.post(_url(token, "sendVideo"), data=body,
                             headers={"Content-Type": body.content_type}, timeout=(15, 240))
    except requests.RequestException as e:
        transfer.check()                      # a cancel can surface as a connection error
        raise TelegramError(mask(e))
    finally:
        body.close()
    return _parse(resp)
