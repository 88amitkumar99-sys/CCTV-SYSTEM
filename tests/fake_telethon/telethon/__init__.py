"""Tiny stand-in for telethon, used only by tests/test_downloader_api.py (the real package is not installable here)."""
import asyncio
import datetime
import os

from . import errors

STATE = {"authorized": False, "need_2fa": False, "messages": [], "fail_ids": {}, "slow": 0.0, "calls": []}


class _File:
    def __init__(self, name, size):
        self.name, self.size = name, size


class Msg:
    def __init__(self, mid, name, size, caption="", date=None):
        self.id = mid
        self.file = _File(name, size)
        self.document = object()
        self.message = caption
        self.date = date or datetime.datetime(2026, 11, 22, 12, 0, tzinfo=datetime.timezone.utc)


class TelegramClient:
    def __init__(self, session, api_id, api_hash, **kw):
        self.connected = False

    def is_connected(self):
        return self.connected

    async def connect(self):
        self.connected = True

    async def disconnect(self):
        self.connected = False

    async def is_user_authorized(self):
        return STATE["authorized"]

    async def send_code_request(self, phone):
        class R:
            phone_code_hash = "HASH"
        return R()

    async def sign_in(self, phone=None, code=None, phone_code_hash=None, password=None):
        if password is not None:
            if password != "pw":
                raise errors.RPCError("PASSWORD_HASH_INVALID")
            STATE["authorized"] = True
            return
        if code != "12345":
            raise errors.PhoneCodeInvalidError("bad")
        if STATE["need_2fa"]:
            raise errors.SessionPasswordNeededError("2fa")
        STATE["authorized"] = True

    async def log_out(self):
        STATE["authorized"] = False

    async def get_input_entity(self, target):
        STATE["calls"].append(("entity", target))
        if target == "@nobody":
            raise ValueError("Cannot find any entity")
        return target

    async def send_file(self, entity, path, caption="", thumb=None, supports_streaming=False, progress_callback=None, **kw):
        size = os.path.getsize(path)
        STATE["calls"].append(("send_file", entity, os.path.basename(path), caption))
        sent = 0
        while sent < size:
            sent = min(size, sent + max(1, size // 4))
            if progress_callback:
                progress_callback(sent, size)
            await asyncio.sleep(0)

    async def iter_messages(self, entity, **kw):
        for m in sorted(STATE["messages"], key=lambda m: m.date, reverse=True):
            yield m

    async def download_media(self, msg, file=None, thumb=None, progress_callback=None):
        if thumb is not None:
            return b"\xff\xd8thumb" if msg.id != 99 else None
        left = STATE["fail_ids"].get(msg.id, 0)
        if left:
            STATE["fail_ids"][msg.id] = left - 1
            raise errors.RPCError("boom")
        sent, step = 0, max(1, msg.file.size // 4)
        with open(file, "wb") as f:
            while sent < msg.file.size:
                n = min(step, msg.file.size - sent)
                f.write(b"x" * n)
                sent += n
                if progress_callback:
                    progress_callback(sent, msg.file.size)
                await asyncio.sleep(STATE["slow"])
        return file
