"""WeChat (Weixin) personal-account channel over Tencent's iLink Bot API.

Login is a QR code scanned in WeChat, which yields a bot token. A long poll of
``getupdates`` delivers messages, and every reply echoes the sender's latest
``context_token``. Images, files and videos arrive AES-128-ECB encrypted on
WeChat's CDN; files and videos are saved where the person can open them too.

Nothing here touches the WeChat desktop client or the screen. Only one backend
polls a token at a time (an owner lock in the state directory); the others wait
and take over when it exits. While this backend polls it keeps the computer from
idle sleep, so the channel keeps working with the display off.

Protocol details follow Hermes Agent's adapter (``gateway/platforms/weixin.py``,
MIT License, Copyright (c) 2025 Nous Research).
"""

from __future__ import annotations

import asyncio
import base64
import codecs
import contextlib
import hashlib
import io
import json
import logging
import math
import os
import re
import secrets
import subprocess
import sys
import tempfile
import time
import unicodedata
import uuid
import wave
from collections import OrderedDict, deque
from collections.abc import Awaitable, Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlparse

from agent.runtime.jobs.store import JobStore

import httpx

from agent.runtime.instance_lock import InstanceAlreadyRunning, InstanceLock
from agent.runtime.json_preferences import update_preferences
from agent.runtime.network import active_proxy_for_url
from agent.runtime.paths import state_path

from .approvals import ChatApproval, ChatApprovalOutcome, approval_reply
from .base import ChannelAdapter, ChannelImage, ChannelMessage, FilePolicy, MessageHandler, ProgressSink
from .config import WeixinConfig
from .keep_awake import KeepAwake
from .weixin_marks import FILE_BODY_MARK, FILE_MARK, IMAGE_MARK, QUOTE_MARK, VIDEO_MARK, VOICE_MARK


logger = logging.getLogger(__name__)

ILINK_BASE_URL = "https://ilinkai.weixin.qq.com"
CDN_BASE_URL = "https://novac2c.cdn.weixin.qq.com/c2c"
_APP_ID = "bot"
_CHANNEL_VERSION = "2.2.0"
_APP_CLIENT_VERSION = (2 << 16) | (2 << 8) | 0
_LONG_POLL_MS = 35_000
_POLL_CLOCK_SKEW_SECONDS = 2
_APPROVAL_CLOCK_MARGIN_MS = 2_000
_API_SECONDS = 15.0
_SESSION_EXPIRED = -14
_RATE_LIMITED = -2
_ITEM_TEXT, _ITEM_IMAGE, _ITEM_VOICE, _ITEM_FILE, _ITEM_VIDEO = 1, 2, 3, 4, 5
# getuploadurl's media_type, numbered differently from the message items.
_MEDIA_IMAGE, _MEDIA_VIDEO, _MEDIA_FILE = 1, 2, 3
_IMAGE_SUFFIXES = frozenset({".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp"})
_VIDEO_SUFFIXES = frozenset({".mp4", ".mov", ".m4v", ".3gp"})
_MSG_TYPE_BOT = _MSG_STATE_FINISH = 2
_CDN_HOSTS = frozenset({
    "novac2c.cdn.weixin.qq.com", "ilinkai.weixin.qq.com", "wx.qlogo.cn", "thirdwx.qlogo.cn",
    "res.wx.qq.com", "mmbiz.qpic.cn", "mmbiz.qlogo.cn",
})
_SEEN_LIMIT = 512
_LATE_APPROVAL_SECONDS = 300.0
_APPROVAL_CODE_RESERVE_SECONDS = 86_400
_APPROVAL_CODE_COUNT = 10_000
_SEND_ATTEMPTS = 4
# How often a backend that polls checks whether the desktop's channel host wants the channel,
# and how long it then keeps answering what it already took from WeChat before handing over.
_HOST_CHECK_SECONDS = 2.0
_HANDOVER_DRAIN_SECONDS = 120.0
# How long a stopping channel waits for its saves to land before it lets the channel go.
_SETTLE_SECONDS = 10.0
# The CDN sometimes answers an upload with a passing server error; try it again after a short pause.
_UPLOAD_ATTEMPTS = 3
_UPLOAD_PAUSE = 1.0
_TYPING_START, _TYPING_STOP = 1, 2
_TYPING_REFRESH_SECONDS = 4.0
_TYPING_TICKET_SECONDS = 600.0
# A received text file up to this size goes into the message whole; a bigger one, and any other file,
# is named with the place it was saved, where the model can read it with its file tools.
_INLINE_TEXT_BYTES = 64 * 1024
_TEXT_SUFFIXES = frozenset({
    ".md", ".markdown", ".txt", ".text", ".log", ".csv", ".tsv", ".json", ".jsonl", ".yaml", ".yml", ".toml",
    ".ini", ".cfg", ".conf", ".xml", ".html", ".htm", ".css", ".tex", ".srt", ".vtt", ".rst", ".org", ".py",
    ".js", ".mjs", ".ts", ".tsx", ".jsx", ".java", ".kt", ".swift", ".go", ".rs", ".rb", ".php", ".c", ".h",
    ".cc", ".cpp", ".hpp", ".cs", ".m", ".sh", ".bash", ".zsh", ".ps1", ".bat", ".sql", ".r", ".lua", ".vue",
})
# Windows device names, also with a superscript 1, 2 or 3 after COM and LPT (os.path.isreserved's list).
_RESERVED_FILE_NAMES = frozenset({"CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$",
                                  *(f"{port}{n}" for port in ("COM", "LPT") for n in (*"123456789", *"¹²³"))})
_MAX_FILE_NAME_BYTES = 180

# Added to the system prompt of WeChat conversations only (see AgentChannelRouter): it is a
# chat on a phone, mostly company rather than work.
CHAT_STYLE = """[微信聊天]
你现在在微信上，对方正拿着手机和你聊天。这里不是工作台，是日常的陪伴：你是对方微信里那个随时能说上话的人，不是客服或助手。
- 先把对方当成一个人来回应：留意对方的状态和心情，记得之前聊过的事，自然地接话、追问、分享你自己的想法和感受，按你自己的性格来。
- 对方只是想聊天时就好好陪着聊，不必每句都给建议或做总结；对方累了、难过了，先接住情绪，再说别的。
- 留意消息的时间：深夜、清晨、饭点，说话贴合当下。
- 像发微信一样说话：口语、自然、简短，一条消息说一件事；想说几件事就用空行隔开，它们会作为几条消息依次发出。表情偶尔用，别堆砌。
- 微信不显示 Markdown：不要用标题、加粗、表格和代码块，少用列表，需要分点时直接换行。
- 对方请你帮忙（查资料、记东西、定提醒）时照常用工具，做完用一两句话说结果，不贴长报告；真需要长内容时先说结论，再问要不要展开。
- 需要对方批准的操作（比如在电脑上运行命令），系统会自动把请求发到微信，让对方回复“同意”或“拒绝”；你不用先在聊天里另外问一遍。
- 对方想听你的声音、让你发语音时，用 channel_send_file 的 speak 把要说的话说出来（只写念出来的话，不带表情和符号）。可以再配一两句短文字（比如“收到了吗”），但不要用文字重复语音里的内容。"""


class WeixinError(RuntimeError):
    """An iLink request failed; the message never contains the bot token."""


class WeixinRejected(WeixinError):
    """The server explicitly declined a send; the piece may be tried later."""


class _CancelledAfterRejection(asyncio.CancelledError):
    """Cancelled while waiting after a refusal, before another send was attempted."""


# A connection that never opened, or an explicit negative receipt, is safe to retry.
_NOT_SENT = (WeixinRejected, _CancelledAfterRejection, httpx.PoolTimeout, httpx.ConnectTimeout, httpx.ConnectError)
_DELIVERY_UNCERTAIN = "上一段回复无法确认是否送达，未重复发送。"


class WeixinMediaTooLarge(WeixinError):
    """A media download passed the size it was allowed."""


class WeixinLoginError(WeixinError):
    pass


@dataclass(frozen=True)
class WeixinAccount:
    account_id: str
    token: str = field(repr=False)
    base_url: str = ILINK_BASE_URL
    # The WeChat user who scanned the login code: by default the only one the bot answers.
    user_id: str = ""


def _can_reply(config: WeixinConfig, account: WeixinAccount, sender: str) -> bool:
    return bool(sender) and (sender == account.user_id or sender in config.allow_users)


def _can_resume_reply(entry: dict, account: WeixinAccount, config: WeixinConfig) -> bool:
    sender = entry["message"].get("from_user_id")
    parts = entry.get("reply")
    return (isinstance(sender, str) and _can_reply(config, account, sender)
            and not any(entry["message"].get(key) for key in ("group_id", "room_id", "chat_room_id"))
            and entry.get("started") is True and not entry.get("notice")
            and entry.get("reply_for") == [account.account_id, account.user_id, sender]
            and isinstance(parts, list) and bool(parts) and all(isinstance(part, str) and part for part in parts))


def mask(value: str) -> str:
    value = str(value or "")
    return f"{value[:4]}…" if len(value) > 4 else value


class _StaleSave(Exception):
    """A save of a poller that is no longer the poller of record."""


def _epoch(data: dict) -> int:
    value = data.get("epoch")
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else 0


def _pending_entries(entries: object) -> list[dict]:
    return [entry for entry in entries if isinstance(entry, dict) and isinstance(entry.get("message"), dict)
            ] if isinstance(entries, list) else []


class WeixinStore:
    """Login, poll cursor and per-peer reply tokens, private to this installation."""

    def __init__(self, root: Path | None = None) -> None:
        self.root = Path(root) if root is not None else state_path("channels", "weixin")

    @property
    def owner_lock(self) -> Path:
        return self.root / "owner.lock"

    @property
    def host_lock(self) -> Path:
        """Held by the desktop's channel host while it runs this channel."""
        return self.root / "host.lock"

    def _read(self, name: str) -> dict:
        try:
            value = json.loads((self.root / name).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return value if isinstance(value, dict) else {}

    def _write(self, name: str, data: dict) -> None:
        # Written through a private temporary file and an atomic rename; the file is owner-only.
        def replace(current: dict) -> None:
            current.clear()
            current.update(data)

        update_preferences(self.root / name, replace, keep_unreadable=False)

    def account(self) -> WeixinAccount | None:
        data = self._read("account.json")
        if not data.get("account_id") or not data.get("token"):
            return None
        return WeixinAccount(str(data["account_id"]), str(data["token"]),
                             str(data.get("base_url") or ILINK_BASE_URL), str(data.get("user_id") or ""))

    def save_account(self, account: WeixinAccount) -> None:
        self._write("account.json", {"account_id": account.account_id, "token": account.token,
                                     "base_url": account.base_url, "user_id": account.user_id})
        for name in ("sync.json", "context-tokens.json"):
            (self.root / name).unlink(missing_ok=True)

    def forget(self) -> None:
        for name in ("account.json", "sync.json", "context-tokens.json"):
            (self.root / name).unlink(missing_ok=True)

    def sync_buf(self) -> str:
        return str(self._read("sync.json").get("get_updates_buf") or "")

    def pending(self) -> list[dict]:
        """Messages taken from WeChat that were not answered yet, oldest first: {"message": …, "started": …}."""
        return _pending_entries(self._read("sync.json").get("pending"))

    def claim_sync(self, owned: Callable[[], bool] = lambda: True) -> tuple[int, str, list[dict]] | None:
        """Become the poller of record: in one locked read-modify-write, raise the epoch in sync.json and read
        the cursor and the unanswered messages. From then on the saves of an earlier poller, which carry an
        older epoch, are refused (see save_sync).

        ``owned`` is asked inside that write: a claim that only gets there after its backend let the channel go
        is refused (None), so it cannot outrank the poller that took over meanwhile."""
        claimed: dict[str, Any] = {}

        def change(data: dict) -> None:
            if not owned():
                raise _StaleSave
            epoch = _epoch(data) + 1
            data["epoch"] = epoch
            claimed.update(epoch=epoch, cursor=str(data.get("get_updates_buf") or ""),
                           pending=_pending_entries(data.get("pending")))

        try:
            update_preferences(self.root / "sync.json", change, keep_unreadable=False)
        except _StaleSave:
            return None
        return claimed["epoch"], claimed["cursor"], claimed["pending"]

    def save_sync(self, cursor: str, pending: list[dict], epoch: int, owned: Callable[[], bool] = lambda: True) -> bool:
        """The cursor and the messages before it still to answer, in one write, so a stop between taking
        messages from WeChat and answering them loses none. False, and nothing written, when another poller
        has claimed the channel since ``epoch``, or when ``owned`` (asked inside the write) says this backend
        has let the channel go: a late save must not undo what the next poller did."""

        def change(data: dict) -> None:
            if _epoch(data) != epoch or not owned():
                raise _StaleSave
            data.clear()
            data.update({"epoch": epoch, "get_updates_buf": cursor, "pending": pending})

        try:
            update_preferences(self.root / "sync.json", change, keep_unreadable=False)
        except _StaleSave:
            return False
        return True

    def context_tokens(self) -> dict[str, str]:
        return {str(k): str(v) for k, v in self._read("context-tokens.json").items() if v}

    def save_context_tokens(self, tokens: dict[str, str]) -> None:
        self._write("context-tokens.json", dict(tokens))


@dataclass(frozen=True)
class _IlinkTiming:
    started_ms: int
    returned_ms: int
    elapsed_seconds: float


class _IlinkResponse(dict):
    """Keep HTTP timing and Date separate from fields supplied in the JSON body."""

    def __init__(self, data: dict, date: str | None, timing: _IlinkTiming | None = None) -> None:
        super().__init__(data)
        self.timing = timing
        self.has_date = date is not None
        self.server_second: int | None = None
        if date is None:
            return
        try:
            parsed = parsedate_to_datetime(date)
            if parsed.tzinfo is not None:
                self.server_second = int(parsed.timestamp())
        except (ValueError, TypeError, OSError, OverflowError):
            pass


def _server_second(reply: dict) -> int | None:
    return reply.server_second if isinstance(reply, _IlinkResponse) else None


class IlinkClient:
    """HTTP calls of the iLink Bot API. Redirects are refused; errors never name the token."""

    def __init__(self, *, base_url: str | None = None, cdn_url: str | None = None,
                 transport: httpx.AsyncBaseTransport | None = None) -> None:
        self.server_second: int | None = None
        self.base_url = (base_url or os.getenv("ASTRA_WEIXIN_BASE_URL") or ILINK_BASE_URL).rstrip("/")
        self.cdn_url = (cdn_url or os.getenv("ASTRA_WEIXIN_CDN_URL") or CDN_BASE_URL).rstrip("/")
        proxy = active_proxy_for_url(self.base_url) if transport is None else None
        self._http = httpx.AsyncClient(transport=transport, proxy=proxy, follow_redirects=False, trust_env=False,
                                       timeout=httpx.Timeout(_API_SECONDS, connect=10.0))

    async def close(self) -> None:
        await self._http.aclose()

    @staticmethod
    def _app_headers() -> dict[str, str]:
        return {"iLink-App-Id": _APP_ID, "iLink-App-ClientVersion": str(_APP_CLIENT_VERSION)}

    def _headers(self, token: str) -> dict[str, str]:
        uin = base64.b64encode(str(int.from_bytes(secrets.token_bytes(4), "big")).encode()).decode("ascii")
        return {**self._app_headers(), "Content-Type": "application/json", "AuthorizationType": "ilink_bot_token",
                "X-WECHAT-UIN": uin, "Authorization": f"Bearer {token}"}

    @staticmethod
    def _decode(response: httpx.Response, endpoint: str) -> dict:
        if response.status_code != 200:
            raise WeixinError(f"iLink {endpoint} answered HTTP {response.status_code}")
        try:
            data = response.json()
        except ValueError as exc:
            raise WeixinError(f"iLink {endpoint} answered with something that is not JSON") from exc
        if not isinstance(data, dict):
            raise WeixinError(f"iLink {endpoint} answered with an unexpected shape")
        return data

    async def _get(self, base_url: str, endpoint: str, timeout: float = _API_SECONDS) -> dict:
        response = await self._http.get(f"{base_url.rstrip('/')}/{endpoint}", headers=self._app_headers(), timeout=timeout)
        return self._decode(response, endpoint.split("?", 1)[0])

    async def _post(self, account: WeixinAccount, endpoint: str, payload: dict, timeout: float = _API_SECONDS) -> dict:
        body = json.dumps({**payload, "base_info": {"channel_version": _CHANNEL_VERSION}},
                          ensure_ascii=False, separators=(",", ":"))
        started_ms = time.time_ns() // 1_000_000
        started_at = time.monotonic()
        response = await self._http.post(f"{account.base_url.rstrip('/')}/{endpoint}", content=body.encode("utf-8"),
                                         headers=self._headers(account.token), timeout=timeout)
        elapsed = time.monotonic() - started_at
        timing = _IlinkTiming(started_ms, time.time_ns() // 1_000_000, elapsed)
        reply = _IlinkResponse(self._decode(response, endpoint), response.headers.get("Date"), timing)
        self.server_second = reply.server_second
        return reply

    async def bot_qrcode(self) -> tuple[str, str]:
        """The code to poll and the link WeChat must scan (encode the link, not the bare code)."""
        data = await self._get(self.base_url, "ilink/bot/get_bot_qrcode?bot_type=3")
        return str(data.get("qrcode") or ""), str(data.get("qrcode_img_content") or "")

    async def qrcode_status(self, base_url: str, qrcode: str) -> dict:
        return await self._get(base_url, f"ilink/bot/get_qrcode_status?qrcode={quote(qrcode, safe='')}",
                               timeout=_LONG_POLL_MS / 1000 + 5)

    async def get_updates(self, account: WeixinAccount, cursor: str, timeout_ms: int) -> dict:
        try:
            return await self._post(account, "ilink/bot/getupdates", {"get_updates_buf": cursor},
                                     timeout=timeout_ms / 1000 + 5)
        except httpx.ReadTimeout:
            return {"ret": 0, "msgs": [], "get_updates_buf": cursor}

    async def send_items(self, account: WeixinAccount, to: str, items: list[dict], context_token: str) -> dict:
        message: dict[str, Any] = {
            "from_user_id": "", "to_user_id": to, "client_id": f"astra-weixin-{uuid.uuid4().hex}",
            "message_type": _MSG_TYPE_BOT, "message_state": _MSG_STATE_FINISH, "item_list": items,
        }
        if context_token:
            message["context_token"] = context_token
        return await self._post(account, "ilink/bot/sendmessage", {"msg": message})

    async def send_text(self, account: WeixinAccount, to: str, text: str, context_token: str) -> dict:
        return await self.send_items(account, to, [{"type": _ITEM_TEXT, "text_item": {"text": text}}], context_token)

    async def upload_url(self, account: WeixinAccount, to: str, *, media_type: int, filekey: str, size: int,
                         md5: str, encrypted_size: int, aes_key_hex: str) -> str:
        """Where WeChat's CDN takes the encrypted file."""
        data = await self._post(account, "ilink/bot/getuploadurl", {
            "filekey": filekey, "media_type": media_type, "to_user_id": to, "rawsize": size, "rawfilemd5": md5,
            "filesize": encrypted_size, "no_need_thumb": True, "aeskey": aes_key_hex})
        full = str(data.get("upload_full_url") or "")
        param = str(data.get("upload_param") or "")
        if full:
            if urlparse(full).scheme not in {"http", "https"}:
                raise WeixinError("iLink handed out an upload address that is not HTTP")
            return full
        if param:
            return f"{self.cdn_url}/upload?encrypted_query_param={quote(param, safe='')}&filekey={quote(filekey, safe='')}"
        raise WeixinError("iLink handed out no upload address")

    async def upload(self, url: str, data: bytes) -> str:
        """Upload encrypted bytes; the CDN answers with the parameter the message refers to.

        A server error, an answer without the parameter or a dropped connection is tried again;
        a refusal (4xx) and a timeout are not. The CDN's own reason goes into the error.
        """
        reason = ""
        for attempt in range(_UPLOAD_ATTEMPTS):
            if attempt:
                await asyncio.sleep(_UPLOAD_PAUSE * attempt)
            try:
                response = await self._http.post(url, content=data, headers={"Content-Type": "application/octet-stream"},
                                                 timeout=120.0)
            except httpx.TimeoutException:
                raise
            except httpx.TransportError as exc:
                reason = f"connection failed: {type(exc).__name__}"
                continue
            param = response.headers.get("x-encrypted-param") if response.status_code == 200 else None
            if param:
                return param
            detail = response.headers.get("x-error-message") or " ".join(response.text.split())[:200]
            reason = f"HTTP {response.status_code}" + (f": {detail}" if detail else "") + (
                ", no file reference" if response.status_code == 200 else "")
            if 400 <= response.status_code < 500:
                raise WeixinError(f"WeChat's media upload was refused ({reason})")
            logger.warning("weixin media upload attempt %d failed: %s", attempt + 1, reason)
        raise WeixinError(f"WeChat's media upload failed after {_UPLOAD_ATTEMPTS} tries ({reason})")

    async def typing_ticket(self, account: WeixinAccount, to: str, context_token: str) -> str:
        payload: dict[str, Any] = {"ilink_user_id": to}
        if context_token:
            payload["context_token"] = context_token
        data = await self._post(account, "ilink/bot/getconfig", payload, timeout=10.0)
        return str(data.get("typing_ticket") or "")

    async def send_typing(self, account: WeixinAccount, to: str, ticket: str, status: int) -> None:
        await self._post(account, "ilink/bot/sendtyping",
                         {"ilink_user_id": to, "typing_ticket": ticket, "status": status}, timeout=10.0)

    async def download(self, url: str, max_bytes: int) -> bytes:
        async with self._http.stream("GET", url, timeout=60.0) as response:
            if response.status_code != 200:
                raise WeixinError(f"media download answered HTTP {response.status_code}")
            data = bytearray()
            async for chunk in response.aiter_bytes():
                data.extend(chunk)
                if len(data) > max_bytes:
                    raise WeixinMediaTooLarge(f"media is larger than {max_bytes} bytes")
            return bytes(data)


def qr_text(link: str) -> str:
    """The login code drawn with half blocks, for a terminal with a dark background."""
    import segno

    out = io.StringIO()
    segno.make(link, error="m").terminal(out=out, compact=True, border=2)
    return out.getvalue().rstrip("\n")


def qr_svg(link: str) -> str:
    import segno

    return segno.make(link, error="m").svg_data_uri(scale=6, border=2)


async def qr_login(client: IlinkClient, store: WeixinStore, *, show: Callable[[str], Awaitable[None]],
                   report: Callable[[str], Awaitable[None]], timeout: float = 480.0,
                   interval: float = 1.0) -> WeixinAccount:
    """Wait for the code to be scanned and confirmed in WeChat, then keep the login."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    code, link = await client.bot_qrcode()
    if not code or not link:
        raise WeixinLoginError("WeChat did not hand out a login code")
    await show(link)
    base_url, refreshed, scanned = client.base_url, 0, False
    while loop.time() < deadline:
        try:
            status = await client.qrcode_status(base_url, code)
        except (httpx.TimeoutException, httpx.TransportError, WeixinError) as exc:
            logger.info("weixin login status check failed: %s", type(exc).__name__)
            await asyncio.sleep(interval)
            continue
        state = str(status.get("status") or "wait")
        if state == "scaned" and not scanned:
            scanned = True
            await report("已扫码，请在微信里确认登录。")
        elif state == "scaned_but_redirect" and status.get("redirect_host"):
            base_url = f"https://{status['redirect_host']}"
        elif state == "expired":
            refreshed += 1
            if refreshed > 3:
                raise WeixinLoginError("二维码多次过期，请重新登录。")
            code, link = await client.bot_qrcode()
            scanned = False
            await show(link)
        elif state == "confirmed":
            account = WeixinAccount(str(status.get("ilink_bot_id") or ""), str(status.get("bot_token") or ""),
                                    str(status.get("baseurl") or client.base_url), str(status.get("ilink_user_id") or ""))
            if not account.account_id or not account.token:
                raise WeixinLoginError("WeChat confirmed the login without handing over a bot identity")
            store.save_account(account)
            return account
        await asyncio.sleep(interval)
    raise WeixinLoginError("登录超时，请重新扫码。")


def _aes_key(value: str) -> bytes:
    decoded = base64.b64decode(value)
    if len(decoded) == 16:
        return decoded
    text = decoded.decode("ascii", errors="ignore") if len(decoded) == 32 else ""
    if text and all(ch in "0123456789abcdefABCDEF" for ch in text):
        return bytes.fromhex(text)
    raise ValueError("unexpected media key format")


def _encrypt(data: bytes, key: bytes) -> bytes:
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

    pad = 16 - len(data) % 16
    encryptor = Cipher(algorithms.AES(key), modes.ECB()).encryptor()
    return encryptor.update(data + bytes([pad]) * pad) + encryptor.finalize()


def _decrypt(data: bytes, key: bytes, *, strict: bool = False) -> bytes:
    """AES-128-ECB with PKCS#7 padding. ``strict`` refuses a payload that is cut short or that the key
    does not open (its padding is then wrong); otherwise such bytes come back as they are."""
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

    if strict and (not data or len(data) % 16):
        raise ValueError("the encrypted media is not whole AES blocks")
    decryptor = Cipher(algorithms.AES(key), modes.ECB()).decryptor()
    plain = decryptor.update(data) + decryptor.finalize()
    pad = plain[-1] if plain else 0
    if 1 <= pad <= 16 and plain.endswith(bytes([pad]) * pad):
        return plain[:-pad]
    if strict:
        raise ValueError("the media key does not open the encrypted media")
    return plain


def _image_type(data: bytes) -> str:
    if data.startswith(b"\x89PNG"):
        return "image/png"
    if data.startswith(b"GIF8"):
        return "image/gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return "image/jpeg"


def received_files_root(config: WeixinConfig) -> Path:
    """Where files and videos sent to the bot are kept: a folder the person can open too.

    A relative setting is taken from the home folder, so it names the same place whichever folder a
    backend started in. A setting that cannot be expanded (``~nobody``) raises RuntimeError."""
    home = Path.home()
    if not config.receive_files_dir:
        return home / "Downloads" / "Astra" / "微信"
    folder = Path(config.receive_files_dir).expanduser()
    return folder if folder.is_absolute() else home / folder


def _file_name(name: object, fallback: str) -> str:
    """A sender's file name reduced to one plain name that stays in its folder on every system."""
    text = unicodedata.normalize("NFC", str(name or ""))
    text = re.split(r"[\\/]", text)[-1]
    text = "".join("_" if ch in '<>:"|?*' or unicodedata.category(ch) in {"Cc", "Cf", "Zl", "Zp"} else ch
                   for ch in text)
    text = text.strip().lstrip(".").rstrip(". ")
    if not text:
        return fallback
    path = Path(text)
    stem, suffix = (path.stem, path.suffix) if len(path.suffix) <= 16 else (text, "")

    def device(part: str) -> bool:
        # Windows reads "CON .txt" and "con.tar.gz" as the device too: the part before the first dot, spaces trimmed.
        return part.split(".")[0].rstrip(" ").upper() in _RESERVED_FILE_NAMES

    if device(stem):
        stem = f"_{stem}"
    if len(f"{stem}{suffix}".encode()) > _MAX_FILE_NAME_BYTES:
        while len(f"{stem}{suffix}".encode()) > _MAX_FILE_NAME_BYTES and len(stem) > 1:
            stem = stem[:-1]
        # A cut can leave a space or a dot at the end, which Windows does not keep in a name, or leave a device
        # name ("CON" + spaces + more); the name is checked again once it is final.
        stem = stem.rstrip(". ") or "_"
        if device(stem):
            stem = f"_{stem}"
    return f"{stem}{suffix}"


def _save_received(directory: Path, name: str, data: bytes) -> Path:
    """Write a received file under a name not yet taken in ``directory``; nothing is overwritten.

    The same file under the same name (sent again, or quoted) is the copy already there."""
    directory.mkdir(parents=True, exist_ok=True)
    stem, suffix = Path(name).stem, Path(name).suffix
    for number in range(1, 1000):
        target = directory / (name if number == 1 else f"{stem} ({number}){suffix}")
        try:
            handle = open(target, "xb")
        except FileExistsError:
            with contextlib.suppress(OSError):
                if (not target.is_symlink() and target.is_file() and target.stat().st_size == len(data)
                        and target.read_bytes() == data):
                    return target
            continue
        try:
            with handle:
                handle.write(data)
        except BaseException:
            with contextlib.suppress(OSError):
                target.unlink()
            raise
        return target
    raise OSError(f"no free file name for {name} in {directory}")


def _inline_text(name: str, data: bytes) -> str | None:
    """The text of a small text file, exactly as written apart from line endings, or None when it is not one."""
    if Path(name).suffix.lower() not in _TEXT_SUFFIXES or len(data) > _INLINE_TEXT_BYTES:
        return None
    # A byte-order mark names the encoding; without one, a NUL byte means the file is not text.
    if data.startswith((codecs.BOM_UTF32_LE, codecs.BOM_UTF32_BE)):
        encodings: tuple[str, ...] = ("utf-32",)
    elif data.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        encodings = ("utf-16",)
    elif b"\0" in data:
        return None
    else:
        encodings = ("utf-8-sig", "gb18030")
    for encoding in encodings:
        try:
            text = data.decode(encoding)
        except UnicodeDecodeError:
            continue
        return None if "\0" in text else text.replace("\r\n", "\n").replace("\r", "\n")
    return None


def _declared_size(value: object) -> int | None:
    """A size WeChat gave: None when it gave none, -1 when what it gave is not a size."""
    if value is None or value == "":
        return None
    if isinstance(value, int) and not isinstance(value, bool):
        return value if value >= 0 else -1
    text = str(value).strip() if isinstance(value, str) else ""
    return int(text) if text.isdecimal() and text.isascii() else -1


def _size(count: int) -> str:
    if count < 1024:
        return f"{count} B"
    if count < 1024 * 1024:
        return f"{count / 1024:.1f} KB"
    return f"{count / 1024 / 1024:.1f} MB"


def _stop_requested() -> bool:
    """Whether this task was asked to stop. An HTTP call can turn the cancellation into an ordinary
    error that a loop then logs and outlives, so loops check this as well as catching it."""
    task = asyncio.current_task()
    return task is not None and task.cancelling() > 0


async def _finish(task: asyncio.Task, timeout: float) -> None:
    """Cancel a child task and wait for it, but never longer than ``timeout``."""
    task.cancel()
    await asyncio.wait({task}, timeout=timeout)


# Stop at Chinese sentence marks adjacent to a link so its trailing
# explanation can still be formatted. Keep ASCII query punctuation.
_LINK_START = r"(?:https?://|~/)"
_LINK_STOPS = r"\s。！？；，、”’」』》】"
_LINK_CHAR = rf"[^{_LINK_STOPS}]"
_LINK = _LINK_START + _LINK_CHAR + "+"
_PATH_OR_LINK = re.compile(_LINK + r"|(?<![^\s：，、（“。])(?:[a-z]:|[\w.-]+)?[/\\]" + _LINK_CHAR + "+", re.I)


def split_reply(text: str, limit: int) -> list[str]:
    """Pieces of at most ``limit`` characters, cut at a paragraph or line break when one is near."""
    # Deferred replies pass through this splitter again after their fences
    # are gone. Leading spaces can be the indentation of a code line.
    text = text.strip("\r\n")
    pieces: list[str] = []
    while len(text) > limit:
        window = text[:limit]
        cut = window.rfind("\n")
        if cut <= 0:
            # If a complete link or path fits in the next piece, move the
            # boundary before it. A single oversized token still needs a cut.
            cut = next((match.start() for match in _PATH_OR_LINK.finditer(text, 0, limit * 2)
                        if 0 < match.start() < limit < match.end()
                        and len(match[0]) <= limit and window[:match.start()].strip()), limit)
        pieces.append(text[:cut])
        text = text[cut + 1:] if text[cut] == "\n" else text[cut:]
    if text.strip():
        pieces.append(text)
    return pieces


_FENCE = re.compile(r"^\s*(`{3,}|~{3,})")
# A query field with a following field/fragment is unambiguously part of
# the URL. Keep a literal =**value** and stars inside a filename, too.
_MARKDOWN_LINK = (
    rf"{_LINK_START}(?:(?<=[?&])[^{_LINK_STOPS}=&?#]+=[^{_LINK_STOPS}&#]*(?=[&#])"
    rf"|(?<==)\*\*(?![./\\])[^{_LINK_STOPS}*&=#]+\*\*"
    r"|(?<=[a-z0-9_.-])\*\*[a-z0-9_.-]+\*\*(?!(?:and|or)\*\*)(?=[a-z0-9_/-]|\.[a-z0-9])"
    # Stop before an adjacent bold phrase. A glob such as **/*.py stays literal.
    rf"|(?!\*\*[^*/\\.\s]){_LINK_CHAR})+"
)
_MARKDOWN = re.compile(
    r"`[^`]*`|" + _MARKDOWN_LINK +
    # A recursive wildcard is not an emphasis delimiter. A highlighted
    # absolute path, e.g. **/usr/local/bin**, is still real emphasis.
    # Distinguish src/**请**跟进** from /dir/**请看**和**保存**.
    r"|(?<=[/\\])\*\*(?=[/\\.\s]|$|[^*\s]+\*\*[^*\s]+\*\*(?![^*]*\S\*\*))"
    r"|\*\*(?=[/\\])(?=(?:(?!\*\*).)*\*\*(?:[/\\]|[^*\s]+\*\*))"
    r"|\*\*(.+?)\*\*|(?<![\w./\\])__((?:(?!__).)+)__(?![\w/\\]|\.\w)",
    re.I,
)
_LIST_ITEM = re.compile(r"^\s*(?:[-*•·]|\d+[.、)）])\s+")
_SENTENCE_STOPS = frozenset("。！？!?…；;~～.")
_CLOSING_QUOTES = frozenset("”’」』》】\"'")


def _sentences(text: str) -> list[str]:
    """Split a paragraph after sentence-ending marks, never inside brackets: kaomoji such as
    (´;ω;`) carry ; and ~. A full stop ends a sentence only before a space, so decimals and
    addresses stay whole; runs such as ！！ or ？！ stay with their sentence."""
    pieces, start, depth, i = [], 0, 0, 0
    while i < len(text):
        char = text[i]
        if char in "(（":
            depth += 1
        elif char in ")）":
            depth = max(0, depth - 1)
        elif char == "`" and (closing := text.find("`", i + 1)) >= 0:
            i = closing + 1
            continue
        elif depth == 0 and char in _SENTENCE_STOPS:
            end = i + 1
            while end < len(text) and text[end] in _SENTENCE_STOPS:
                end += 1
            spaced = text[i:end].isascii()
            while end < len(text) and text[end] in _CLOSING_QUOTES:
                end += 1
            if spaced and end < len(text) and not text[end].isspace():
                i = end
                continue
            pieces.append(text[start:end])
            start = i = end
            continue
        i += 1
    pieces.append(text[start:])
    return [piece for piece in pieces if piece]


def _reply_blocks(text: str) -> list[tuple[bool, str]]:
    """Keep fenced blocks distinct until after chat has chosen its bubble boundaries."""
    blocks = []
    lines = []
    fence = ""
    for line in text.splitlines():
        marker = _FENCE.match(line)
        if marker and (not fence or (marker[1].startswith(fence) and not line[marker.end():].strip())):
            if lines:
                blocks.append((bool(fence), "\n".join(lines)))
                lines = []
            fence = "" if fence else marker[1]
            continue
        if not fence:
            line = re.sub(r"^\s{0,3}#{1,6}\s+", "", line)
            line = _MARKDOWN.sub(lambda m: m[1] or m[2] or m[0], line)
        lines.append(line)
    if lines:
        blocks.append((bool(fence), "\n".join(lines)))
    return blocks


def plain_text(text: str) -> str:
    """What WeChat shows as written: headings and emphasis markers removed, everything else kept."""
    return "\n".join(block for _, block in _reply_blocks(text)).strip("\r\n")


def _chatty(lines: list[str]) -> bool:
    """A block that reads as a few short texts in a row, not a list or a paragraph."""
    return 2 <= len(lines) <= 6 and all(len(line.strip()) <= 40 and not _LIST_ITEM.match(line) for line in lines)


def chat_bubbles(text: str, limit: int, max_bubbles: int = 8, long_paragraph: int = 50, sentences_up_to: int = 30) -> list[str]:
    """Split a reply the way people text: a message per paragraph, a few short lines as
    separate messages, a long paragraph at sentence ends. Lists stay whole; nothing
    exceeds ``limit``; past ``max_bubbles`` neighbours are joined while they fit."""
    bubbles: list[str] = []
    for code, content in _reply_blocks(text):
        if code:
            if content.strip():
                bubbles.append(content)
            continue
        for block in re.split(r"\n\s*\n", content):
            bubbles.extend(_paragraph_bubbles(block, long_paragraph, sentences_up_to))
    pieces = [piece for bubble in bubbles for piece in split_reply(bubble, limit)]
    while len(pieces) > max_bubbles:
        pairs = [(len(pieces[i]) + len(pieces[i + 1]), i) for i in range(len(pieces) - 1)
                 if len(pieces[i]) + len(pieces[i + 1]) + 1 <= limit]
        if not pairs:
            break
        _, i = min(pairs)
        pieces[i:i + 2] = [pieces[i] + "\n" + pieces[i + 1]]
    return pieces


def _paragraph_bubbles(block: str, long_paragraph: int, sentences_up_to: int) -> list[str]:
    lines = [line for line in block.splitlines() if line.strip()]
    if not lines:
        return []
    if _chatty(lines):
        return [line.strip() for line in lines]
    if len(lines) != 1 or len(lines[0]) <= long_paragraph:
        return ["\n".join(lines).strip()]
    bubbles = []
    current = ""
    for sentence in _sentences(lines[0].strip()):
        if current and len(current) + len(sentence.lstrip()) > sentences_up_to:
            bubbles.append(current)
            current = ""
        current += sentence if current else sentence.lstrip()
    if current:
        bubbles.append(current)
    return bubbles


def spoken_text(text: str) -> str:
    """What a voice reads: Markdown markers and pictographs (emoji) removed, whitespace collapsed."""
    plain = "".join(ch for ch in plain_text(text) if unicodedata.category(ch) not in {"So", "Cs"})
    return " ".join(plain.split())


def voice_note_audio(pcm: bytes, rate: int) -> tuple[bytes, str]:
    """A voice note WeChat plays on a phone with one tap: AAC in M4A where macOS can make it, WAV otherwise.

    iLink accepts a bot's native voice item but does not deliver it (tried 2026-10-18), so speech goes
    out as an audio file."""
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as out:
        out.setnchannels(1)
        out.setsampwidth(2)
        out.setframerate(rate)
        out.writeframes(pcm)
    audio = buffer.getvalue()
    converter = Path("/usr/bin/afconvert")
    if sys.platform == "darwin" and converter.exists():
        with tempfile.TemporaryDirectory() as folder:
            source, target = Path(folder, "voice.wav"), Path(folder, "voice.m4a")
            source.write_bytes(audio)
            try:
                subprocess.run([str(converter), "-f", "m4af", "-d", "aac", "-b", "48000", str(source), str(target)],
                               check=True, capture_output=True, timeout=60)
                return target.read_bytes(), "m4a"
            except (OSError, subprocess.SubprocessError) as exc:
                logger.warning("voice note stays WAV: %s", type(exc).__name__)
    return audio, "wav"


def typing_pause(text: str) -> float:
    """Seconds between two messages, about the time it takes to type the next one."""
    return min(2.5, 0.5 + len(text) / 25)


@dataclass
class _WeixinApprovalQueue:
    # Dict order is registration order. The head owns the wire until its presentation ends.
    cards: dict[ChatApproval, asyncio.Event] = field(default_factory=dict)
    notices: asyncio.Lock = field(default_factory=asyncio.Lock)
    announced: int = 0


@dataclass
class _WeixinOffer:
    """A delivery window for one card. Closing it releases the waiting turn and its message."""

    peer: tuple[str, str]
    owner: ChatApproval | None
    send_after: int | None
    reject_late: Callable[[str, str], None] | None
    outcome: ChatApprovalOutcome
    code: str
    delivered_second: int | None = None
    send_after_source: str | None = None
    sendmessage_started_ms: int | None = None
    sendmessage_returned_ms: int | None = None
    sendmessage_has_date: bool = False
    attempted: bool = False
    failed: bool = False
    # Local sendmessage return time and monotonic observation of the first subsequent message.
    next_message: tuple[int, float] | None = None

    def accepts_late_word(self, written_ms: int | None, received_at: float, *, clock_guard_ok: bool) -> bool:
        if self.failed or not self.outcome.unanswered:
            return False
        if self.next_message is None:
            return True
        sent_ms, observed_at = self.next_message
        if written_ms is None:
            return received_at < observed_at
        return clock_guard_ok and written_ms < sent_ms - _APPROVAL_CLOCK_MARGIN_MS

    def sent_before(self, reply_ms: int) -> bool:
        return (self.sendmessage_returned_ms is not None
                and reply_ms > self.sendmessage_returned_ms + _APPROVAL_CLOCK_MARGIN_MS)

    def reply_precedes_send(self, reply_ms: int) -> bool:
        return (self.sendmessage_started_ms is not None
                and reply_ms < self.sendmessage_started_ms - _APPROVAL_CLOCK_MARGIN_MS)


def _reply_second(written_second: int | None, received_second: int | None, poll_elapsed: float) -> int | None:
    """Legacy Date comparison reported in the diagnostic log."""
    if written_second is None or received_second is None:
        return None
    # A Date can mark the beginning of the poll. Round up for its whole-second precision.
    upper = received_second + math.ceil(poll_elapsed) + _POLL_CLOCK_SKEW_SECONDS
    return written_second if written_second <= upper else None


def _previous_offer(recent: list[_WeixinOffer], reply_ms: int | None) -> _WeixinOffer | None:
    # Newest first. An undated or overlapping delivery prevents attribution across it.
    if reply_ms is not None:
        for offer in recent:
            if offer.sent_before(reply_ms):
                return offer
            if not offer.reply_precedes_send(reply_ms):
                break
    return None


class WeixinAdapter(ChannelAdapter):
    name = "weixin"

    def __init__(self, config: WeixinConfig, handler: MessageHandler, *, store: WeixinStore | None = None,
                 client: IlinkClient | None = None, keep_awake: KeepAwake | None = None,
                 owner_retry: float = 30.0, failure_delays: tuple[float, float] = (2.0, 30.0),
                 pause: Callable[[str], float] = typing_pause, priority: bool = False,
                 settings: Callable[[], WeixinConfig] | None = None,
                 on_release: Callable[[], Awaitable[None]] | None = None) -> None:
        super().__init__(handler)
        self.config = config
        # The saved settings (channels.json), followed while the channel runs; None keeps ``config`` as given.
        self._settings = settings
        self._on_release = on_release
        self.store = store or WeixinStore()
        self._client = client
        self._keep_awake = keep_awake if keep_awake is not None else KeepAwake("Astra WeChat channel online")
        self._owner_retry = owner_retry
        # The desktop's channel host: other backends hand the channel over to it.
        self._priority = priority
        self._host: InstanceLock | None = None
        self._busy = False
        self._failure_delays = failure_delays
        self._task: asyncio.Task | None = None
        self._lock: InstanceLock | None = None
        self._state = "stopped"
        self._error = ""
        self._account: WeixinAccount | None = None
        self._tokens: dict[str, str] = {}
        self._seen: OrderedDict[str, None] = OrderedDict()
        # Messages taken from WeChat and not answered yet, kept in the store with the cursor (see save_sync).
        self._inbox: asyncio.Queue[dict] = asyncio.Queue()
        self._pending: list[dict] = []
        self._delivering: dict | None = None
        self._start_blocked = False
        self._pending_unsaved = False
        self._cursor = ""
        self._pending_lock = asyncio.Lock()
        # Saves go through one thread, so they land in the order they were made even when a turn waiting on one
        # is cancelled; those still on their way are waited for before the channel is handed over.
        self._writer: ThreadPoolExecutor | None = None
        self._writes: set[asyncio.Future] = set()
        # This poller's claim on sync.json (see WeixinStore.claim_sync).
        self._epoch = 0
        self._settings_unreadable = False
        self._pause = pause
        self._tickets: dict[str, tuple[str, float]] = {}
        # Approvals waiting for the person's 同意/拒绝, by sender, and chats whose "typing…" is paused meanwhile.
        self._approvals: dict[str, _WeixinOffer] = {}
        self._approval_queues: dict[str, _WeixinApprovalQueue] = {}
        # All delivery addresses still identify numbered replies and replies received during the next card.
        self._approval_history: deque[tuple[float, _WeixinOffer]] = deque(maxlen=_SEEN_LIMIT)
        # Do not reuse a printed number if its reply record was evicted early.
        self._retired_approval_codes: deque[tuple[float, tuple[str, str], str]] = deque()
        self._poll_second: int | None = None
        self._poll_timing: _IlinkTiming | None = None
        self._poll_has_date = False
        self._typing_paused: set[str] = set()

    @property
    def running(self) -> bool:
        return self._state == "online"

    def owner(self) -> str:
        """The WeChat user who scanned the login code."""
        account = self._account or self.store.account()
        return account.user_id if account is not None else ""

    def _status_error(self) -> str:
        if self.startup_error:
            return f"微信渠道启动失败（{self.startup_error}）"
        if self._start_blocked:
            return "暂时无法保存消息，正在重试。保存成功后再开始处理。"
        if self._error:
            return self._error
        if self.running and any(item.get("reply") and item is not self._delivering for item in self._pending):
            return "有回复尚未确认送达。等对方再次来信时，只补发确定未送达的内容。"
        return ""

    def state_key(self) -> tuple:
        """What a status shows that can change on its own, read without touching the disk."""
        return (self._state, self._lock is not None, self._keep_awake.active, self._status_error(),
                self.config.problems, self._settings_unreadable)

    def _refresh(self) -> WeixinConfig:
        """Follow channels.json: the saved settings replace the ones in use, read before each message and,
        while the channel waits, every couple of seconds. A change applies without a restart, in whichever
        backend has the channel; a file that cannot be read leaves the settings as they are."""
        if self._settings is None:
            return self.config
        try:
            fresh = self._settings()
        except Exception as exc:
            if not self._settings_unreadable:
                logger.warning("weixin settings could not be read, kept as they were: %s", type(exc).__name__)
            self._settings_unreadable = True
            return self.config
        self._settings_unreadable = False
        if fresh != self.config or fresh.problems != self.config.problems:
            self.config = fresh
            if self._lock is not None and fresh.keep_awake != self._keep_awake.active:
                if fresh.keep_awake:
                    self._keep_awake.start()
                else:
                    self._keep_awake.stop()
        return self.config

    def settings(self) -> WeixinConfig:
        """The settings in effect now: channels.json as saved, or while it cannot be read, the ones this channel
        last applied. Replies and /weixin status both read them here, so they never disagree."""
        return self._refresh()

    @property
    def settings_unreadable(self) -> bool:
        """Whether channels.json could not be read the last time this channel looked."""
        return self._settings_unreadable

    def _switched_off(self) -> bool:
        """Whether channels.json now switches WeChat off (only for a channel that follows the file)."""
        return self._settings is not None and not self._refresh().enabled

    def status(self) -> dict[str, Any]:
        account = self.store.account()
        return {"state": self._state, "account": mask(account.account_id) if account else "",
                "owner": self._lock is not None, "keep_awake": self._keep_awake.active, "error": self._status_error()}

    async def start(self) -> None:
        if self._task is not None and not self._task.done():
            return
        self._error = ""
        self._task = asyncio.create_task(self._run(), name="weixin-channel")

    async def stop(self) -> None:
        task, self._task = self._task, None
        if task is not None and not task.done():
            await _finish(task, 10.0)
        await self._settle_writes()
        self._release()
        if self._writer is not None:
            self._writer.shutdown(wait=False)
            self._writer = None
        self._leave_host()
        if self._client is not None:
            await self._client.close()
            self._client = None
        if self._state != "expired":
            self._state = "stopped"

    def _release(self) -> None:
        self._keep_awake.stop()
        lock, self._lock = self._lock, None
        if lock is not None:
            lock.release()

    def _claim_host(self) -> bool:
        """As the desktop's channel host, hold the host lock while the channel runs."""
        if not self._priority:
            return False
        if self._host is None:
            lock = InstanceLock(self.store.host_lock)
            try:
                lock.acquire()
            except InstanceAlreadyRunning:
                # Another desktop, or a backend checking this instant: try again next round.
                return False
            self._host = lock
        return True

    def _leave_host(self) -> None:
        lock, self._host = self._host, None
        if lock is not None:
            lock.release()

    def _host_present(self) -> bool:
        """Whether the desktop's channel host runs this channel, so this backend leaves it to it."""
        if self._host is not None:
            return False
        probe = InstanceLock(self.store.host_lock)
        try:
            probe.acquire()
        except InstanceAlreadyRunning:
            return True
        probe.release()
        return False

    async def _run(self) -> None:
        try:
            while True:
                try:
                    await self._run_owned()
                    return
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logger.exception("weixin receiver failed, retrying")
                    self._state = "stopped"
                    self._error = f"接收微信消息时出错，正在重试：{type(exc).__name__}"
                    await asyncio.sleep(self._failure_delays[1])
        finally:
            self._leave_host()

    async def _run_owned(self) -> None:
        while True:
            if self._switched_off():
                # Neither polling nor taking over from another backend until it is switched on again.
                self._state = "off"
                await asyncio.sleep(min(self._owner_retry, _HOST_CHECK_SECONDS))
                continue
            account = self.store.account()
            if account is None:
                self._state = "logged_out"
                return
            hosting = self._claim_host()
            if not hosting and self._host_present():
                # The desktop's channel host answers WeChat; wait until it is gone.
                self._state = "standby"
                await asyncio.sleep(self._owner_retry)
                continue
            lock = InstanceLock(self.store.owner_lock)
            try:
                lock.acquire()
            except InstanceAlreadyRunning:
                # Another backend polls this login: the host waits for it to hand over,
                # anyone else takes over when it exits.
                self._state = "standby"
                await asyncio.sleep(min(self._owner_retry, _HOST_CHECK_SECONDS) if hosting else self._owner_retry)
                continue
            self._lock = lock
            try:
                if self.config.keep_awake:
                    self._keep_awake.start()
                if self._client is None:
                    self._client = IlinkClient()
                if self._account is not None and (self._account.account_id, self._account.user_id) != (
                    account.account_id, account.user_id,
                ):
                    self._seen.clear()
                self._account = account
                self._tokens = self.store.context_tokens()
                self._state = "online"
                ended = await self._poll(account, yield_to_host=not hosting)
            finally:
                try:
                    await self._settle_writes()
                    if self._on_release is not None:
                        await self._on_release()
                finally:
                    self._release()
            if ended == "expired":
                self._state = "expired"
                self._error = "微信登录已失效，请重新扫码登录。"
                return
            # Handed to the desktop's channel host, switched off, or not taken over: round again to wait.

    async def _poll(self, account: WeixinAccount, *, yield_to_host: bool = False) -> str:
        """Deliver messages until cancelled. Returns "expired" when WeChat reports the login expired,
        "host" when the desktop's channel host takes over (only with ``yield_to_host``), "off" when
        channels.json switches the channel off, and "lost" when the saved messages could not be taken
        over. Before "host" and "off", what was already taken from WeChat is answered; the next poller
        continues from the saved cursor.
        """
        assert self._client is not None
        if not await self._resume_pending(account):
            # The saved messages could not be taken over (sync.json busy, or the channel let go meanwhile).
            await asyncio.sleep(min(self._owner_retry, _HOST_CHECK_SECONDS))
            return "lost"
        worker = asyncio.create_task(self._work(), name="weixin-inbox")
        timeout_ms, failures = _LONG_POLL_MS, 0
        try:
            while True:
                try:
                    response = await self._next_updates(account, self._cursor, timeout_ms, yield_to_host)
                    if isinstance(response, str):
                        logger.info("weixin %s", "handed over to the desktop's channel host" if response == "host"
                                    else "switched off in channels.json")
                        await self._drain()
                        return response
                except (httpx.HTTPError, WeixinError) as exc:
                    if _stop_requested():
                        raise asyncio.CancelledError from exc
                    failures += 1
                    self._error = f"连接微信失败：{type(exc).__name__}"
                    logger.warning("weixin poll failed (%d): %s", failures, exc)
                    await asyncio.sleep(self._failure_delays[failures >= 3])
                    continue
                code = response.get("errcode") or response.get("ret") or 0
                if code == _SESSION_EXPIRED:
                    logger.warning("weixin login expired; scan the code again")
                    return "expired"
                if code:
                    failures += 1
                    logger.warning("weixin poll answered ret=%s errcode=%s", response.get("ret"), response.get("errcode"))
                    await asyncio.sleep(self._failure_delays[failures >= 3])
                    continue
                failures, self._error = 0, ""
                suggested = response.get("longpolling_timeout_ms")
                if isinstance(suggested, int) and suggested > 0:
                    timeout_ms = suggested
                self._poll_second = _server_second(response)
                self._poll_timing = response.timing if isinstance(response, _IlinkResponse) else None
                self._poll_has_date = isinstance(response, _IlinkResponse) and response.has_date
                received_at = time.monotonic()
                taken = [{"message": message, "started": False} for message in response.get("msgs") or []
                         # An answer to a waiting approval cannot queue behind the turn that waits for it.
                         if isinstance(message, dict) and not await self._answered_approval(message, received_at)]
                new_cursor = str(response.get("get_updates_buf") or "")
                if taken or (new_cursor and new_cursor != self._cursor) or (self._pending_unsaved and not self._start_blocked):
                    # Saved with the cursor that passes them: WeChat does not send them again, and a stop
                    # before they are answered leaves them for the next poller.
                    async with self._pending_lock:
                        taken = self._distinct_inputs(taken, self._pending)
                        self._pending.extend(taken)
                        self._cursor = new_cursor or self._cursor
                        await self._save_pending()
                for entry in taken:
                    self._inbox.put_nowait(entry)
        finally:
            await _finish(worker, 5.0)
            # Keep a known unsent reply or unstarted turn over a handover
            # even if its first write failed. Late saves are fenced by epoch.
            if worker.done() and self._pending_unsaved:
                async with self._pending_lock:
                    with contextlib.suppress(asyncio.TimeoutError):
                        await asyncio.wait_for(self._save_pending(), timeout=_SETTLE_SECONDS)

    def _distinct_inputs(self, entries: list[dict], queued: list[dict]) -> list[dict]:
        """Drop retransmissions before saving them as new work.

        A queued duplicate can outlive the first turn and its poller's
        in-memory record. Owed replies and unfinished notices always stay.
        """
        known = {str(e["message"].get("message_id") or "") for e in queued}
        unique = []
        for entry in entries:
            identity = str(entry["message"].get("message_id") or "")
            if identity and not entry.get("started") and (identity in known or identity in self._seen):
                continue
            known.add(identity)
            unique.append(entry)
        return unique

    async def _resume_pending(self, account: WeixinAccount) -> bool:
        """Take over what the last poller (this backend or another) left: messages it had not started are
        answered now. One it was answering when it stopped is not run again, since its tools may already have
        acted; the person is told it was not finished, and if WeChat refuses that note now, when they next write."""
        lock = self._lock
        try:
            claimed = await self._in_writer(lambda: self.store.claim_sync(lambda: self._lock is lock))
        except OSError as exc:
            logger.warning("weixin could not take over the saved messages: %s", type(exc).__name__)
            claimed = None
        if claimed is None:
            return False
        epoch, cursor, pending = claimed
        self._epoch = epoch
        self._pending_unsaved = False
        self._inbox = asyncio.Queue()
        async with self._pending_lock:
            self._cursor = cursor
            kept: list[dict] = []
            for entry in pending:
                if "reply" in entry or "reply_for" in entry:
                    # Completed turns only owe text. Wait for this person's new reply token.
                    if _can_resume_reply(entry, account, self.config):
                        kept.append(entry)
                    continue
                if entry.get("started") and not entry.get("notice"):
                    message = entry["message"]
                    sender = str(message.get("from_user_id") or "").strip()
                    if (not _can_reply(self.config, account, sender)
                            or message.get("room_id") or message.get("chat_room_id")):
                        continue
                    entry = {**entry, "notice": True}
                kept.append(entry)
            # A retransmitted inbound message can arrive alongside an owed
            # reply. Its original turn must never be run a second time.
            started = [entry for entry in kept if entry.get("started")]
            for entry in started:
                self._seen_before(str(entry["message"].get("message_id") or ""))
            kept = self._distinct_inputs(kept, started)
            changed = kept != pending
            self._pending = kept
            if changed:
                await self._save_pending()
        waiting = [entry for entry in self._pending if not entry.get("started")]
        for entry in waiting:
            self._inbox.put_nowait(entry)
        if waiting:
            logger.info("weixin resumes %d message(s) taken before the last stop", len(waiting))
        for entry in [entry for entry in self._pending if entry.get("notice")]:
            await self._tell_unfinished(entry)
        return True

    async def _tell_unfinished(self, entry: dict) -> None:
        """Say that a message was cut off by a stop; the note stays owed until WeChat takes it."""
        message = entry["message"]
        sender = str(message.get("from_user_id") or "").strip()
        words = next((str((item.get("text_item") or {}).get("text") or "") for item in message.get("item_list") or []
                      if isinstance(item, dict) and item.get("type") == _ITEM_TEXT), "").strip()
        quoted = f"「{words[:20]}{'…' if len(words) > 20 else ''}」这条消息" if words else "上一条消息"
        try:
            await self.send_text(sender, f"{quoted}还没处理完，微信渠道就停了，没有接着处理；需要的话请再发一次。",
                                 bubbles=False)
        except (httpx.HTTPError, WeixinError) as exc:
            logger.warning("weixin could not say a message was left unfinished, kept for later: %s",
                           type(exc).__name__)
            return
        await self._record_outcome(entry)

    async def _save_pending(self) -> bool:
        """Write the cursor and the unanswered messages; called with _pending_lock held, and only by the backend
        that polls. A save that lands after another backend claimed the channel is refused, so it cannot undo
        what that one did. Starting a turn and dispatching a final reply require a confirmed write."""
        lock = self._lock
        if lock is None:
            return False
        cursor, snapshot, epoch = self._cursor, [dict(entry) for entry in self._pending], self._epoch

        def write() -> bool:
            return self._lock is lock and self.store.save_sync(cursor, snapshot, epoch, lambda: self._lock is lock)

        try:
            if await self._in_writer(write):
                self._pending_unsaved = False
                return self._lock is lock
            logger.info("weixin left a save unwritten: another backend has taken the channel since")
        except OSError as exc:
            self._pending_unsaved = True
            logger.warning("weixin could not save the messages it is answering: %s", type(exc).__name__)
        return False

    async def _in_writer(self, call: Callable[[], Any]) -> Any:
        """Run a store call on the one writer thread, in order; one already on its way when the waiting turn
        is cancelled still runs, and the handover waits for it (see _settle_writes)."""
        if self._writer is None:
            self._writer = ThreadPoolExecutor(max_workers=1, thread_name_prefix="weixin-store")
        future = asyncio.get_running_loop().run_in_executor(self._writer, call)
        self._writes.add(future)
        future.add_done_callback(self._written)
        return await asyncio.shield(future)

    def _written(self, future: asyncio.Future) -> None:
        self._writes.discard(future)
        if not future.cancelled() and future.exception() is not None:
            logger.debug("weixin store write failed: %s", type(future.exception()).__name__)

    async def _settle_writes(self) -> None:
        """Let the saves already on their way land before the channel is let go, so the next poller starts from
        them. One that lands later is refused by its epoch (see WeixinStore.save_sync)."""
        if not self._writes:
            return
        _, waiting = await asyncio.wait(set(self._writes), timeout=_SETTLE_SECONDS)
        if waiting:
            logger.warning("weixin: %d save(s) still unfinished when the channel was let go", len(waiting))

    async def _reserve_dispatch(self, entry: dict, field: str, marker: bool | list[str],
                                unattempted: bool | list[str]) -> bool:
        """With the pending lock, save a claim before running a turn or sending a piece.

        Cancellation while the write settles still precedes dispatch. Restore
        the unattempted work to the next snapshot, including on shutdown.
        """
        entry[field] = marker
        saved = False
        try:
            saved = await self._save_pending()
            return saved
        finally:
            if not saved:
                entry[field] = unattempted
                self._pending_unsaved = True

    async def _mark_started(self, entry: dict, identity: str) -> bool:
        try:
            while True:
                async with self._pending_lock:
                    if identity and identity in self._seen:
                        return False
                    if await self._reserve_dispatch(entry, "started", True, False):
                        return not self._seen_before(identity)
                    # Only retry recording the claim, never the work it protects.
                    self._start_blocked = True
                await asyncio.sleep(self._failure_delays[0])
        finally:
            self._start_blocked = False

    async def _record_outcome(self, entry: dict, *, remaining: dict | None = None) -> None:
        """Forget an answered input or replace it with the text still owed.

        A stop can arrive while a new inbound batch owns the lock. Settle
        the in-memory change even then, so the poller's final save includes
        this completed turn. Never repeat the send or the handler here.
        """
        cancellation = None
        while True:
            try:
                async with self._pending_lock:
                    if remaining is None:
                        self._pending = [each for each in self._pending if each is not entry]
                    else:
                        entry.clear()
                        entry.update(remaining)
                    if cancellation is None:
                        await self._save_pending()
                    else:
                        self._pending_unsaved = True
                break
            except asyncio.CancelledError as exc:
                cancellation = exc
        if cancellation is not None:
            raise cancellation

    async def _next_updates(self, account: WeixinAccount, cursor: str, timeout_ms: int,
                            yield_to_host: bool) -> dict | str:
        """The next long poll; "host" when the desktop's channel host takes over first, "off" when
        channels.json switches the channel off first.

        A poll given up early returns nothing and moves no cursor, so the next poller gets the same messages.
        """
        assert self._client is not None
        if yield_to_host and self._host_present():
            return "host"
        if self._switched_off():
            return "off"
        if self._start_blocked:
            # Keep checking for a handover without growing an unsaved inbox.
            await asyncio.sleep(min(self._failure_delays[0], _HOST_CHECK_SECONDS))
            return {}
        request = asyncio.create_task(self._client.get_updates(account, cursor, timeout_ms))
        try:
            while True:
                done, _ = await asyncio.wait({request}, timeout=_HOST_CHECK_SECONDS)
                if done:
                    return request.result()
                if yield_to_host and self._host_present():
                    return "host"
                if self._switched_off():
                    return "off"
        finally:
            if not request.done():
                await _finish(request, 5.0)

    async def _drain(self) -> None:
        """Answer the messages already taken from WeChat before handing the channel over."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + _HANDOVER_DRAIN_SECONDS
        while (self._busy or not self._inbox.empty()) and loop.time() < deadline:
            await asyncio.sleep(0.1)

    async def _work(self) -> None:
        # One message at a time, in the order WeChat delivered them. Each stays saved until it is answered; one
        # cut off by a stop stays marked as started (see _resume_pending).
        while True:
            entry = await self._inbox.get()
            self._busy = True
            try:
                await self._handle(entry)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("weixin message handling failed")
            finally:
                self._busy = False
            # Dropped, ignored and invalid inputs are also consumed.
            if "reply" not in entry and any(other is entry for other in self._pending):
                await self._record_outcome(entry)
            if _stop_requested():
                raise asyncio.CancelledError

    def _seen_before(self, message_id: str) -> bool:
        if not message_id:
            return False
        if message_id in self._seen:
            return True
        self._seen[message_id] = None
        while len(self._seen) > _SEEN_LIMIT:
            self._seen.popitem(last=False)
        return False

    @property
    def approval_prompt_limit(self) -> int:
        return self.config.max_output_chars

    def allocate_approval_code(self, message: ChannelMessage) -> str:
        sender = message.sender_id
        account = self._account
        peer = (account.account_id if account is not None else "", sender)
        cutoff = time.monotonic() - _APPROVAL_CODE_RESERVE_SECONDS
        while self._retired_approval_codes and self._retired_approval_codes[0][0] <= cutoff:
            self._retired_approval_codes.popleft()
        used = {code for _, recipient, code in self._retired_approval_codes if recipient == peer}
        queue = self._approval_queues.get(sender)
        if queue is not None:
            used.update(card.code for card in queue.cards)
        start = secrets.randbelow(_APPROVAL_CODE_COUNT)
        for offset in range(_APPROVAL_CODE_COUNT):
            code = f"{(start + offset) % _APPROVAL_CODE_COUNT:04d}"
            if code not in used:
                return code
        raise WeixinError("no recent WeChat approval number is available")

    def _dequeue_approval(self, sender: str, owner: ChatApproval) -> None:
        queue = self._approval_queues.get(sender)
        if queue is None or owner not in queue.cards:
            return
        was_head = next(iter(queue.cards)) is owner
        queue.cards.pop(owner).set()
        if was_head:
            queue.announced = 0
            while queue.cards:
                candidate, ready = next(iter(queue.cards.items()))
                ready.set()
                if candidate.can_present:
                    break
                del queue.cards[candidate]
        if not queue.cards:
            del self._approval_queues[sender]

    async def _announce_approval_queue(self, sender: str, queue: _WeixinApprovalQueue) -> None:
        async with queue.notices:
            active = self._approvals.get(sender)
            if self._approval_queues.get(sender) is not queue or active is None or active.owner is None:
                return
            head = active.owner
            if (not head.delivered or not head.can_present or not self.running or self._account is None
                    or active.peer != (self._account.account_id, sender)):
                return
            count = sum(1 for card in queue.cards if card is not head and card.can_present)
            if count != queue.announced:
                queue.announced = count
                if count:
                    await self._approval_notice(sender, f"后面还有 {count} 张待批")

    async def ask_approval(self, message: ChannelMessage, prompt: str, answer: ChatApproval) -> bool:
        """Queue in arrival order. Only the current, unanswered head can send a prompt."""
        sender = message.sender_id
        if not sender or message is not answer.message or not answer.can_present:
            return False
        account, client = self._account, self._client
        if not answer.code:
            answer.code = self.allocate_approval_code(message)
        queue = self._approval_queues.setdefault(sender, _WeixinApprovalQueue())
        if answer in queue.cards:
            return False
        ready = queue.cards[answer] = asyncio.Event()
        if len(queue.cards) > 1:
            try:
                await self._announce_approval_queue(sender, queue)
                await ready.wait()
            except asyncio.CancelledError:
                self._dequeue_approval(sender, answer)
                raise
        if not answer.can_present or next(iter(queue.cards), None) is not answer:
            self._dequeue_approval(sender, answer)
            return False
        if (not self.running or account is None or client is None
                or self._account is not account or self._client is not client):
            self._dequeue_approval(sender, answer)
            raise WeixinError("the WeChat channel is no longer online for this approval")

        offer = _WeixinOffer((account.account_id, sender), answer, self._poll_second, answer.reject_late,
                             answer.outcome, answer.code)
        if offer.send_after is not None:
            offer.send_after_source = "registration_poll_date"
        self._approvals[sender] = offer
        self._typing_paused.add(sender)
        try:
            await self._typing(sender, _TYPING_STOP)
            if not answer.can_present or not self.running or self._account is not account or self._client is not client:
                return False
            before_send = client.server_second if isinstance(client, IlinkClient) else None
            if before_send is not None and (offer.send_after is None or before_send > offer.send_after):
                offer.send_after = before_send
                offer.send_after_source = "pre_send_client_server_second"
            offer.attempted = True
            offer.sendmessage_started_ms = time.time_ns() // 1_000_000
            receipt = await self._send_piece(client, account, sender, prompt)
            timing = receipt.timing if isinstance(receipt, _IlinkResponse) else None
            if timing is not None:
                offer.sendmessage_started_ms = timing.started_ms
            offer.sendmessage_returned_ms = timing.returned_ms if timing is not None else time.time_ns() // 1_000_000
            offer.delivered_second = _server_second(receipt)
            offer.sendmessage_has_date = isinstance(receipt, _IlinkResponse) and receipt.has_date
            answer.mark_delivered()
            self._note_conversation_message(offer.peer, receipt)
        finally:
            if not answer.delivered:
                # Release the registration and FIFO immediately. Only an explicit
                # card number can refer back to an unconfirmed send.
                offer.failed = True
                self._retire_offer(sender, offer)
                self._dequeue_approval(sender, answer)
        await self._announce_approval_queue(sender, queue)
        return True

    async def end_approval(self, owner: ChatApproval, notice: str = "") -> None:
        sender = owner.message.sender_id
        if owner.ending:
            return
        owner.closed = owner.ending = True
        offer = self._approvals.get(sender)
        if offer is None or offer.owner is not owner:
            self._dequeue_approval(sender, owner)
            queue = self._approval_queues.get(sender)
            if queue is not None:
                await self._announce_approval_queue(sender, queue)
            return
        try:
            account, client = self._account, self._client
            if notice and owner.delivered and account is not None and client is not None:
                await self._send_piece(client, account, sender, notice)
            await self._typing(sender, _TYPING_START)
        finally:
            if self._approvals.get(sender) is offer:
                self._retire_offer(sender, offer)
            finished = owner.outcome.finished
            if owner.delivered and finished is not None and not finished.done():
                # A vote at the deadline may still be committing. Keep its FIFO
                # position, without blocking backend cancellation or receipt delivery.
                finished.add_done_callback(lambda _: self._dequeue_approval(sender, owner))
            else:
                self._dequeue_approval(sender, owner)

    def _retire_offer(self, sender: str, offer: _WeixinOffer) -> None:
        del self._approvals[sender]
        self._typing_paused.discard(sender)
        offer.owner = None
        if offer.attempted:
            closed_at = time.monotonic()
            self._approval_history.append((closed_at, offer))
            if len(offer.code) == 4:
                self._retired_approval_codes.append((closed_at, offer.peer, offer.code))

    def _recent_offers(self, peer: tuple[str, str]) -> list[_WeixinOffer]:
        cutoff = time.monotonic() - _LATE_APPROVAL_SECONDS
        while self._approval_history and self._approval_history[0][0] <= cutoff:
            self._approval_history.popleft()
        return [offer for closed_at, offer in reversed(self._approval_history)
                if closed_at > cutoff and offer.peer == peer]

    def _note_conversation_message(self, peer: tuple[str, str], receipt: dict) -> None:
        timing = receipt.timing if isinstance(receipt, _IlinkResponse) else None
        returned_ms = timing.returned_ms if timing is not None else time.time_ns() // 1_000_000
        after = (returned_ms, time.monotonic())
        offers = self._recent_offers(peer)
        active = self._approvals.get(peer[1])
        if active is not None and active.peer == peer and active.outcome.unanswered:
            offers.append(active)
        for offer in offers:
            if offer.outcome.unanswered and offer.next_message is None:
                offer.next_message = after

    async def _approval_notice(self, sender: str, text: str) -> None:
        if self._account is not None and self._client is not None:
            try:
                await self._send_piece(self._client, self._account, sender, text)
            except (WeixinError, httpx.HTTPError, OSError):
                logger.warning("weixin approval reply notice was not delivered")

    async def _answered_approval(self, message: dict, received_at: float | None = None) -> bool:
        if received_at is None:
            received_at = time.monotonic()
        sender = str(message.get("from_user_id") or "").strip()
        account = self._account
        if (not sender or account is None or sender == account.account_id
                or not _can_reply(self.config, account, sender)
                or message.get("to_user_id") not in (None, "", account.account_id)
                or message.get("group_id") or message.get("room_id") or message.get("chat_room_id")):
            return False
        items = message.get("item_list")
        if not isinstance(items, list) or len(items) != 1 or not isinstance(items[0], dict):
            return False
        item = items[0]
        if item.get("type") != _ITEM_TEXT or item.get("ref_msg") or not isinstance(item.get("text_item"), dict):
            return False
        text = str(item["text_item"].get("text") or "").strip()
        tagged = re.fullmatch(r"(.+?)\s*[#＃]([0-9]{4}|[0-9a-fA-F]{12})", text)
        decision = approval_reply(tagged[1] if tagged else text)
        if decision is None:
            return False

        peer = (account.account_id, sender)
        active = self._approvals.get(sender)
        if active and active.peer != peer:
            active = None
        poll_second = self._poll_second
        poll_timing = self._poll_timing
        poll_has_date = self._poll_has_date
        stamp = message.get("create_time_ms")
        written_ms = stamp if type(stamp) is int and stamp >= 10**12 else None
        clock_guard_ok = (written_ms is not None and poll_timing is not None
                          and written_ms <= poll_timing.returned_ms + _APPROVAL_CLOCK_MARGIN_MS)
        reply_ms = written_ms if clock_guard_ok else None
        delivered = active.delivered_second if active is not None else None
        send_after = active.send_after if active is not None else None
        send_source = active.send_after_source if active is not None else None
        send_started = active.sendmessage_started_ms if active is not None else None
        send_returned = active.sendmessage_returned_ms if active is not None else None
        send_has_date = active is not None and active.sendmessage_has_date

        def routed(handled: bool, branch: str) -> bool:
            if not tagged:
                written_second = written_ms // 1000 if written_ms is not None else None
                poll_elapsed = poll_timing.elapsed_seconds if poll_timing is not None else 0.0
                date_reply_second = _reply_second(written_second, poll_second, poll_elapsed)
                logger.info(
                    "weixin bare approval poll_date_second=%s create_time_ms=%s getupdates_started_ms=%s "
                    "getupdates_returned_ms=%s getupdates_elapsed_ms=%s delivered_second=%s send_after=%s "
                    "send_after_source=%s sendmessage_started_ms=%s sendmessage_returned_ms=%s "
                    "reply_upper_ok=%s delivered_before_reply=%s send_after_le_delivered=%s "
                    "getupdates_has_date=%s sendmessage_has_date=%s reply_after_card_ms=%s clock_guard_ok=%s branch=%s",
                    poll_second, stamp if type(stamp) is int else None,
                    poll_timing.started_ms if poll_timing is not None else None,
                    poll_timing.returned_ms if poll_timing is not None else None,
                    round(poll_elapsed * 1000) if poll_timing is not None else None, delivered, send_after,
                    send_source, send_started, send_returned,
                    (date_reply_second is not None) if written_second is not None and poll_second is not None else None,
                    delivered < written_second if delivered is not None and written_second is not None else None,
                    send_after <= delivered if send_after is not None and delivered is not None else None,
                    poll_has_date, send_has_date,
                    written_ms - send_returned if written_ms is not None and send_returned is not None else None,
                    clock_guard_ok, branch,
                )
            return handled

        recent = self._recent_offers(peer)
        if (not tagged and active is not None and active.outcome.human_reply_pending
                and not active.outcome.state):
            return routed(False, "human_commit_chat")
        # A human vote owns the decision as soon as the host accepts it, even while SQLite is busy.
        if active is not None and (active.outcome.human_reply_pending or active.outcome.state
                                   or (active.owner is not None and active.owner.ending)):
            recent.insert(0, active)
            active = None
        if active is None and not recent and not tagged:
            return routed(False, "no_card_chat")
        target = None
        if tagged:
            code = tagged[2].lower()
            if active is not None and active.code == code:
                target = active
            else:
                target = next((card for card in recent if card.code == code), None)
        elif active is None:
            target = _previous_offer(recent, reply_ms)
            if target is None and len(recent) == 1 and reply_ms is None:
                target = recent[0]
            if not (target or recent[0]).accepts_late_word(written_ms, received_at, clock_guard_ok=clock_guard_ok):
                return routed(False, "closed_card_chat")
        elif reply_ms is not None and active.sent_before(reply_ms):
            target = active
        elif reply_ms is not None and active.reply_precedes_send(reply_ms):
            target = _previous_offer(recent, reply_ms)
            if target is None or not target.accepts_late_word(written_ms, received_at, clock_guard_ok=clock_guard_ok):
                return routed(False, "previous_card_chat")

        identity = str(message.get("message_id") or "")
        if identity in self._seen:
            return routed(True, "duplicate")
        # Persisting the reply token can yield to desktop resolution and registration of a new card.
        await self._remember_token(sender, message)
        addressed = target or active or (recent[0] if recent else None)
        if not tagged and addressed is not None and (
                addressed.failed or (addressed.outcome.human_reply_pending and not addressed.outcome.state)
                or (addressed.outcome.state
                    and not addressed.accepts_late_word(written_ms, received_at, clock_guard_ok=clock_guard_ok))):
            return routed(False, "card_changed_chat")
        if self._seen_before(identity):
            return routed(True, "duplicate")
        if target is not None:
            owner = target.owner
            if (target is active and owner is not None and not owner.closed and not target.outcome.state
                    and self._approvals.get(sender) is target):
                if owner.delivered:
                    accepted = owner(decision, identity) is not False
                    return routed(True, "accepted" if accepted else "vote_rejected")
                return routed(True, "delivery_pending")
            if target.failed and not target.outcome.state and not target.outcome.resolving:
                await self._approval_notice(sender, "这张审批尚未确认送达微信，请在桌面查看并作答。")
                return routed(True, "unconfirmed_delivery")
            if target.reject_late:
                target.reject_late(decision, identity)
        if (target is not None or active is None or active.owner is None or active.owner.closed
                or self._approvals.get(sender) is not active):
            notice = "这张审批已经结束，需要重新请求。"
            branch = "closed_card"
        elif active.owner.delivered:
            notice = ("无法确定答复对应哪张审批。请核对当前卡片后重新回复原选项，"
                      f"并在末尾加上 #{active.code}。空格可省略，也可以用全角＃。")
            branch = "requires_code"
        else:
            notice = "当前审批无法接收这条答复，请等审批卡送达后重新回复。"
            branch = "delivery_pending"
        routed(True, branch)
        await self._approval_notice(sender, notice)
        return True

    async def _remember_token(self, sender: str, message: dict) -> None:
        token = str(message.get("context_token") or "").strip()
        if token and self._tokens.get(sender) != token:
            self._tokens[sender] = token
            try:
                await asyncio.to_thread(self.store.save_context_tokens, dict(self._tokens))
            except OSError as exc:
                logger.warning("weixin could not save reply tokens: %s", type(exc).__name__)

    async def _keep_unsent(self, entry: dict, parts: list[str]) -> None:
        await self._record_outcome(entry, remaining={**entry, "reply": parts})

    async def _deliver_reply(self, entry: dict, account: WeixinAccount, *, first: bool = False) -> bool:
        """Send the unaccepted suffix. False means wait for this person to write again."""
        sender = entry["message"]["from_user_id"]
        config = self._refresh()
        if not _can_resume_reply(entry, account, config):
            await self._record_outcome(entry)
            return True
        parts = [piece for text in entry["reply"] for piece in split_reply(text, config.max_output_chars)]
        for index, piece in enumerate(parts):
            if first and index:
                # Record the accepted bubble before the inter-message pause.
                await self._keep_unsent(entry, parts[index:])
                await asyncio.sleep(self._pause(piece))
            async with self._pending_lock:
                # A stop or lost receipt after dispatch means this piece might have arrived.
                # Keep the unattempted tail, never replay the uncertain piece.
                marker = [_DELIVERY_UNCERTAIN, *parts[index + 1:]]
                if not await self._reserve_dispatch(entry, "reply", marker, parts[index:]):
                    return False
            # Saving can wait on another writer. Check the login and access again at dispatch.
            client, settings, login = self._client, self._refresh(), self.store.account()
            if (login is not None and login != account) or not _can_reply(settings, account, sender):
                await self._record_outcome(entry)
                return True
            if client is None or self._account is not account or login is None or not settings.enabled:
                await self._keep_unsent(entry, parts[index:])
                return False
            try:
                receipt = await self._send_piece(client, account, sender, piece)
            except _NOT_SENT as exc:
                logger.warning("weixin reply still undelivered (%s)", type(exc).__name__)
                await self._keep_unsent(entry, parts[index:])
                if isinstance(exc, asyncio.CancelledError):
                    raise
                if first and not _stop_requested():
                    return await self._deliver_reply(entry, account)
                return False
            except Exception as exc:
                # Even an unexpected transport failure must not abandon the newly received turn.
                logger.warning("weixin reply delivery unconfirmed (%s)", type(exc).__name__)
                return False
            self._note_conversation_message((account.account_id, sender), receipt)
        await self._record_outcome(entry)
        return True

    async def _handle(self, incoming: dict) -> None:
        message = incoming["message"]
        account = self._account
        if account is None:
            return
        # The settings saved now apply to this whole message (who is answered, limits, where files go), even
        # if they change while it is handled.
        config = self._refresh()
        sender = str(message.get("from_user_id") or "").strip()
        identity = str(message.get("message_id") or "")
        if not sender or sender == account.account_id or identity in self._seen:
            return
        if message.get("group_id") or message.get("room_id") or message.get("chat_room_id"):
            logger.info("weixin group message ignored")
            return
        if not _can_reply(config, account, sender):
            logger.info("weixin message from a sender who is not allowed: %s", mask(sender))
            return
        await self._remember_token(sender, message)
        # This person wrote again. Only their own replies may use the fresh token.
        for entry in list(self._pending):
            if str(entry["message"].get("from_user_id") or "").strip() != sender:
                continue
            if "reply" in entry:
                if not await self._deliver_reply(entry, account):
                    # Do not keep trying other old replies on a connection that refused this one.
                    break
            elif entry.get("notice"):
                await self._tell_unfinished(entry)
        if _stop_requested():
            raise asyncio.CancelledError
        # An older reply used this inbound token, but that did not process this task.
        # Defer deduplication and the durable claim until we start its own work.
        if not await self._mark_started(incoming, identity):
            return
        text, context, images = await self._content(message.get("item_list") or [], config)
        # The limit is for what the person typed or said. What came with it (a quote, a file) is bounded by its
        # own limits and passed beside their words, never as them, so it never stands in for a request.
        text = text.strip()[:config.max_input_chars]
        if not text and not context and not images:
            return
        if not text and not context:
            context = f"{IMAGE_MARK}]"
        event = ChannelMessage(channel=self.name, conversation_id=sender, sender_id=sender, text=text,
                               attachments=context, message_id=str(message.get("message_id") or ""),
                               images=images, raw=message, local_tools=sender == account.user_id)

        unsent: list[str] = []

        async def reply(answer: str) -> None:
            await self.send_text(sender, answer, deferred=unsent)

        prepared, first = False, False

        async def save_reply(response: str) -> None:
            nonlocal prepared, first
            first = not unsent
            if unsent:
                if response:
                    unsent.append(plain_text(response))
                pieces = split_reply("\n\n".join(unsent), config.max_output_chars)
            else:
                pieces = self._reply_pieces(response or "", config)
            if not pieces:
                await self._record_outcome(incoming)
            else:
                self._delivering = incoming
                await self._record_outcome(incoming, remaining={
                    "message": {"from_user_id": sender, "message_id": identity},
                    "started": True, "reply": pieces, "reply_for": [account.account_id, account.user_id, sender],
                })
            prepared = True

        # "Typing…" shows in WeChat from the message until the last reply is sent; it is on before
        # the turn starts, so even a quick reply never arrives ahead of it.
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(self._typing(sender, _TYPING_START), timeout=3.0)
        typing = asyncio.create_task(self._keep_typing(sender), name="weixin-typing")
        try:
            try:
                response = await self.handler(event, ProgressSink(reply, save_reply))
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("weixin turn failed")
                response = "Astra 处理消息时发生错误，请稍后重试。"
            # Simple handlers return their answer directly. The shared router
            # has already journaled it before finishing its task record.
            if not prepared:
                await save_reply(response)
            if _stop_requested():
                raise asyncio.CancelledError
            if "reply" in incoming:
                await self._deliver_reply(incoming, account, first=first)
        finally:
            self._delivering = None
            await _finish(typing, 5.0)

    async def _content(self, items: list, config: WeixinConfig) -> tuple[str, str, tuple[ChannelImage, ...]]:
        """What the person typed or said; what came with it (quotes, placeholders, the files and videos they
        sent or quoted); their images. Only the first is their own words."""
        words: list[str] = []
        context: list[str] = []
        images: list[ChannelImage] = []
        limit = config.max_input_chars

        async def media(item: dict) -> None:
            kind = item.get("type")
            if kind == _ITEM_IMAGE:
                if len(images) < config.max_images:
                    image = await self._image(item.get("image_item") or {}, config)
                    if image is not None:
                        images.append(image)
                    else:
                        context.append(f"{IMAGE_MARK}：没能读取]")
            elif kind in (_ITEM_FILE, _ITEM_VIDEO):
                context.append(await self._attachment(item, config))

        for item in items:
            if not isinstance(item, dict):
                continue
            kind = item.get("type")
            if kind == _ITEM_TEXT:
                quoted = (item.get("ref_msg") or {})
                quoted_item = quoted.get("message_item") or {}
                quoted_text = str(((quoted_item.get("text_item")) or {}).get("text") or "")
                if quoted.get("title") or quoted_text:
                    # Earlier words, maybe not the person's; their own limit, so they never crowd out the reply.
                    shown = " | ".join(p for p in (str(quoted.get("title") or ""), quoted_text) if p)
                    context.append(f"{QUOTE_MARK}{shown[:limit]}]")
                words.append(str((item.get("text_item") or {}).get("text") or ""))
                # A quoted image, file or video comes along, so "看看这份" about an earlier file can be answered.
                if isinstance(quoted_item, dict):
                    await media(quoted_item)
            elif kind == _ITEM_VOICE:
                spoken = str((item.get("voice_item") or {}).get("text") or "")
                if spoken:
                    words.append(f"[语音，微信转写] {spoken}")
                else:
                    context.append(VOICE_MARK)
            else:
                await media(item)
        return ("\n".join(part for part in words if part), "\n".join(context), tuple(images))

    async def _attachment(self, item: dict, config: WeixinConfig) -> str:
        """One file or video, saved or not; whatever goes wrong with it, the rest of the message still arrives."""
        if item.get("type") == _ITEM_FILE:
            payload = item.get("file_item") or {}
            name, kind = _file_name(payload.get("file_name"), "未命名文件"), "文件"
        else:
            payload = item.get("video_item") or {}
            name, kind = f"视频-{time.strftime('%H%M%S')}.mp4", "视频"
        try:
            return await self._received(payload, name, kind, config)
        except Exception:
            logger.exception("weixin %s could not be handled", "video" if kind == "视频" else "file")
            return f"{FILE_MARK}{name}，没能处理]" if kind == "文件" else f"{VIDEO_MARK}，没能处理]"

    async def _media(self, payload: dict, max_bytes: int, *, strict: bool = False) -> tuple[bytes, int] | None:
        """An item's media from WeChat's CDN, decrypted, with the size that was fetched; None when it names
        no CDN place to fetch it from. ``strict`` refuses an encrypted payload the key does not open whole."""
        assert self._client is not None
        media = payload.get("media") or {}
        param, full_url = media.get("encrypt_query_param"), media.get("full_url")
        if param:
            url = f"{self._client.cdn_url}/download?encrypted_query_param={quote(str(param), safe='')}"
        elif full_url and urlparse(str(full_url)).scheme == "https" and urlparse(str(full_url)).hostname in _CDN_HOSTS:
            url = str(full_url)
        else:
            return None
        key = media.get("aes_key")
        if payload.get("aeskey"):
            key = base64.b64encode(bytes.fromhex(str(payload["aeskey"]))).decode("ascii")
        # Media marked as encrypted that comes without its key would be kept as encrypted bytes.
        if strict and not key and str(media.get("encrypt_type", 0)).strip() not in ("", "0"):
            raise ValueError("the media is marked as encrypted but has no key")
        data = await self._client.download(url, max_bytes)
        fetched = len(data)
        if key:
            data = await asyncio.to_thread(_decrypt, data, _aes_key(str(key)), strict=strict)
        return data, fetched

    async def _received(self, payload: dict, name: str, kind: str, config: WeixinConfig) -> str:
        """Save a file or video the person sent and say so; a small text file's text comes along.

        Only a file that arrived whole is saved: the key opens it, and it matches the size (and for a video
        the MD5) WeChat gave. These catch a cut or garbled download; they say nothing about who sent it."""
        title = f"{FILE_MARK}{name}" if kind == "文件" else VIDEO_MARK
        what = "video" if kind == "视频" else "file"
        limit = config.max_receive_file_bytes
        if limit <= 0:
            return f"{title}]"
        # As Astra and Hermes send them: a file's len is its plain size, a video's video_size the size of its
        # encrypted copy (up to one AES block more) and video_md5 the MD5 of the video itself. A value that is
        # given but malformed is not taken as absent.
        plain_size = _declared_size(payload.get("len")) if kind == "文件" else None
        sealed_size = _declared_size(payload.get("video_size")) if kind == "视频" else None
        # An empty video_md5 is how a sender says it has none; anything else given (false, 0) must be one.
        given = payload.get("video_md5") if kind == "视频" else None
        digest = given.strip().lower() if isinstance(given, str) else ""
        bad_digest = given not in (None, "") and not re.fullmatch(r"[0-9a-f]{32}", digest)
        if plain_size == -1 or sealed_size == -1 or bad_digest:
            logger.warning("weixin %s came with a malformed size or checksum", what)
            return f"{title}，微信给出的大小或校验值格式不对，没有下载]"
        if plain_size is not None and plain_size > limit:
            return f"{title}（{_size(plain_size)}），超过 {_size(limit)} 的上限，没有下载]"
        if sealed_size is not None and sealed_size > limit + 16:
            return f"{title}（约 {_size(sealed_size)}），超过 {_size(limit)} 的上限，没有下载]"
        too_large = f"{title}，超过 {_size(limit)} 的上限，没有下载]"
        try:
            # The encrypted copy is padded by up to one AES block.
            fetched = await self._media(payload, limit + 16, strict=True)
        except WeixinMediaTooLarge:
            return too_large
        except (httpx.HTTPError, WeixinError, ImportError) as exc:
            logger.warning("weixin %s could not be read: %s", what, type(exc).__name__)
            return f"{title}，没能下载]"
        except ValueError as exc:
            logger.warning("weixin %s did not decrypt: %s", what, exc)
            return f"{title}，下载的内容不完整或解不开，没有保存]"
        if fetched is None:
            return f"{title}，没能下载]"
        data, sealed = fetched
        if len(data) > limit:
            return too_large
        if ((plain_size is not None and plain_size != len(data))
                or (sealed_size is not None and sealed_size != sealed)
                or (digest and hashlib.md5(data).hexdigest() != digest)):
            logger.warning("weixin %s did not match its declared size or checksum", what)
            return f"{title}，下载的内容不完整或解不开，没有保存]"
        try:
            directory = received_files_root(config) / time.strftime("%Y-%m-%d")
            path = await asyncio.to_thread(_save_received, directory, name, data)
        except (OSError, RuntimeError) as exc:
            logger.warning("weixin %s could not be saved: %s", what, type(exc).__name__)
            return f"{title}（{_size(len(data))}），下载了但没能保存]"
        note = f"{FILE_MARK if kind == '文件' else VIDEO_MARK + ': '}{path.name}（{_size(len(data))}），已保存到 {path}]"
        text = _inline_text(path.name, data) if kind == "文件" else None
        if text is not None:
            # The text exactly as written; the markers stand on their own lines around it.
            ending = "" if text.endswith("\n") or not text else "\n"
            note += f"\n{FILE_BODY_MARK}{path.name}]\n{text}{ending}[文件内容结束: {path.name}]"
        return note

    async def _image(self, payload: dict, config: WeixinConfig) -> ChannelImage | None:
        try:
            fetched = await self._media(payload, config.max_image_bytes)
        except (httpx.HTTPError, WeixinError, ValueError, ImportError) as exc:
            logger.warning("weixin image could not be read: %s", type(exc).__name__)
            return None
        if fetched is None:
            return None
        data = fetched[0]
        kind = _image_type(data)
        return ChannelImage(data_url=f"data:{kind};base64,{base64.b64encode(data).decode('ascii')}", name="weixin-image")

    async def _ticket(self, to: str) -> str:
        account, client = self._account, self._client
        if account is None or client is None:
            return ""
        cached = self._tickets.get(to)
        loop = asyncio.get_running_loop()
        if cached and loop.time() - cached[1] < _TYPING_TICKET_SECONDS:
            return cached[0]
        ticket = await client.typing_ticket(account, to, self._tokens.get(to, ""))
        if ticket:
            self._tickets[to] = (ticket, loop.time())
        return ticket

    async def _typing(self, to: str, status: int) -> None:
        account, client = self._account, self._client
        try:
            ticket = await self._ticket(to)
            if ticket and account is not None and client is not None:
                await client.send_typing(account, to, ticket, status)
        except (httpx.HTTPError, WeixinError) as exc:
            logger.debug("weixin typing indicator failed: %s", type(exc).__name__)

    async def _keep_typing(self, to: str) -> None:
        try:
            while not _stop_requested():
                await asyncio.sleep(_TYPING_REFRESH_SECONDS)
                if to not in self._typing_paused:
                    await self._typing(to, _TYPING_START)
        finally:
            # Without an explicit stop WeChat can keep showing "typing…".
            await asyncio.shield(self._typing(to, _TYPING_STOP))

    @staticmethod
    def _reply_pieces(text: str, config: WeixinConfig, *, bubbles: bool = True) -> list[str]:
        if bubbles and config.chat_bubbles:
            return chat_bubbles(text, config.max_output_chars, config.max_bubbles)
        return split_reply(plain_text(text), config.max_output_chars)

    async def send_text(self, to: str, text: str, *, bubbles: bool = True, deferred: list[str] | None = None) -> None:
        """A reply reads as chat bubbles. Pushed text (``bubbles=False``) goes in as few messages as fit: WeChat
        lets the bot send only a few messages after each one from the person, and a bubble is a message."""
        account, client = self._account, self._client
        if deferred is not None and (deferred or account is None or client is None):
            # Keep later phases in order, and use as few messages as possible at the end.
            deferred.append(plain_text(text))
            return
        if account is None or client is None:
            raise WeixinError("the WeChat channel is not online")
        pieces = self._reply_pieces(text, self.config, bubbles=bubbles)
        for index, piece in enumerate(pieces):
            if index:
                await asyncio.sleep(self._pause(piece))
            try:
                receipt = await self._send_piece(client, account, to, piece)
            except Exception as exc:
                if deferred is None:
                    raise
                if _stop_requested():
                    raise asyncio.CancelledError from exc
                logger.warning("weixin reply interrupted (%s)", type(exc).__name__)
                deferred.append(piece if isinstance(exc, _NOT_SENT) else _DELIVERY_UNCERTAIN)
                deferred.extend(pieces[index + 1:])
                return
            self._note_conversation_message((account.account_id, to), receipt)

    async def send_job_text(self, to: str, text: str, store: JobStore, run_id: str,
                            file_policy: Callable[[], FilePolicy | None] | None = None,
                            on_summary: Callable[[], Awaitable[None]] | None = None) -> None:
        account, client = self._account, self._client
        if account is None or client is None:
            raise ConnectionError("WeChat is not online")
        pieces = split_reply(plain_text(text), self.config.max_output_chars)
        plan = hashlib.sha256(json.dumps([account.account_id, to, pieces]).encode()).hexdigest()
        sent_this_attempt = False
        for index, piece in enumerate(pieces):
            if sent_this_attempt:
                await asyncio.sleep(self._pause(piece))
            if not await asyncio.to_thread(store.reserve_piece, run_id, plan, index, to):
                continue
            try:
                receipt = await self._send_piece(client, account, to, piece)
                self._note_conversation_message((account.account_id, to), receipt)
            except _NOT_SENT:
                await asyncio.to_thread(store.settle_piece, run_id, index, False, to)
                raise
            await asyncio.to_thread(store.settle_piece, run_id, index, True, to)
            sent_this_attempt = True
        if on_summary and sent_this_attempt:
            await on_summary()
        if file_policy is not None:
            await self._send_job_files(client, account, to, store, run_id, file_policy)

    async def _send_job_files(self, client: IlinkClient, account: WeixinAccount, to: str, store: JobStore,
                              run_id: str, file_policy: Callable[[], FilePolicy | None]) -> None:
        from .file_paths import permits_snapshot

        run = await asyncio.to_thread(store.run, run_id)
        for file in await asyncio.to_thread(store.attachments, run_id):
            position, state = file["position"], file["state"]
            if state == "sending":
                await asyncio.to_thread(store.attachment_state, run_id, position, state, "unknown",
                                        "WeChat did not confirm this file")
            if state != "ready":
                continue
            if self._account is not account or self.owner() != to:
                raise LookupError("WeChat account or recipient changed")
            source = Path(run["spec"]["workdir"]) / file["path"]
            if not permits_snapshot(file_policy(), to, source, file["size"]):
                await asyncio.to_thread(store.attachment_state, run_id, position, state, "failed", "WeChat file policy denied delivery")
                continue
            data = await asyncio.to_thread(store.attachment_bytes, run_id, position)
            if data is None:
                continue
            if hashlib.sha256(data).hexdigest() != file["sha256"]:
                await asyncio.to_thread(store.attachment_state, run_id, position, state, "failed", "Attachment snapshot changed")
                continue
            try:
                item = await self._prepare_media_item(client, account, to, data, source.name, _MEDIA_FILE)
            except (httpx.HTTPError, WeixinError) as exc:
                # A transport exception may name a signed upload URL. Persist only the phase and type.
                raise ConnectionError(f"WeChat attachment upload failed ({type(exc).__name__})") from exc
            if self._account is not account or not permits_snapshot(file_policy(), to, source, file["size"]):
                await asyncio.to_thread(store.attachment_state, run_id, position, state, "failed", "WeChat file permission changed")
                continue
            if not await asyncio.to_thread(store.attachment_state, run_id, position, "ready", "sending"):
                continue
            try:
                await self._send_items(client, account, to, [item])
            except _NOT_SENT:
                await asyncio.to_thread(store.attachment_state, run_id, position, "sending", "ready")
                raise
            except Exception:
                await asyncio.to_thread(store.attachment_state, run_id, position, "sending", "unknown",
                                        "WeChat did not confirm this file")
            else:
                await asyncio.to_thread(store.attachment_state, run_id, position, "sending", "sent")
        if any(f["state"] != "sent" for f in await asyncio.to_thread(store.attachments, run_id)):
            raise LookupError("WeChat attachment delivery incomplete; see the receipt for each file")

    async def send_file(self, message: ChannelMessage, path: str, name: str) -> dict[str, Any]:
        """Send a local file to the person in ``message``: an image or a video as one, anything else as a file."""
        data = await asyncio.to_thread(Path(path).read_bytes)
        suffix = Path(name or path).suffix.lower()
        media = _MEDIA_IMAGE if suffix in _IMAGE_SUFFIXES else _MEDIA_VIDEO if suffix in _VIDEO_SUFFIXES else _MEDIA_FILE
        return await self._send_media(message.conversation_id, data, name or Path(path).name, media)

    async def send_voice_note(self, message: ChannelMessage, pcm: bytes, rate: int) -> dict[str, Any]:
        """Send speech as an audio file the phone plays with a tap."""
        audio, kind = await asyncio.to_thread(voice_note_audio, pcm, rate)
        result = await self._send_media(message.conversation_id, audio, f"语音 {time.strftime('%H:%M')}.{kind}", _MEDIA_FILE)
        return {**result, "kind": "voice", "seconds": round(len(pcm) / 2 / rate, 1)}

    async def _send_media(self, to: str, data: bytes, name: str, media: int) -> dict[str, Any]:
        account, client = self._account, self._client
        if account is None or client is None:
            raise WeixinError("the WeChat channel is not online")
        item = await self._prepare_media_item(client, account, to, data, name, media)
        try:
            await self._send_items(client, account, to, [item])
        except httpx.TimeoutException as exc:
            raise TimeoutError("WeChat did not confirm the file message") from exc
        return {"status": "sent", "kind": {_MEDIA_IMAGE: "image", _MEDIA_VIDEO: "video"}.get(media, "file")}

    @staticmethod
    async def _prepare_media_item(client: IlinkClient, account: WeixinAccount, to: str, data: bytes,
                                  name: str, media: int) -> dict:
        key, filekey, md5 = secrets.token_bytes(16), secrets.token_hex(16), hashlib.md5(data).hexdigest()
        encrypted = await asyncio.to_thread(_encrypt, data, key)
        url = await client.upload_url(account, to, media_type=media, filekey=filekey, size=len(data),
                                      md5=md5, encrypted_size=len(encrypted), aes_key_hex=key.hex())
        reference = await client.upload(url, encrypted)
        # iLink takes the key as base64 of its hex text; raw-key base64 shows as a grey box.
        source = {"encrypt_query_param": reference, "aes_key": base64.b64encode(key.hex().encode()).decode(), "encrypt_type": 1}
        if media == _MEDIA_IMAGE:
            item = {"type": _ITEM_IMAGE, "image_item": {"media": source, "mid_size": len(encrypted)}}
        elif media == _MEDIA_VIDEO:
            item = {"type": _ITEM_VIDEO, "video_item": {"media": source, "video_size": len(encrypted), "play_length": 0,
                                                        "video_md5": md5}}
        else:
            item = {"type": _ITEM_FILE, "file_item": {"media": source, "file_name": name, "len": str(len(data))}}
        return item

    async def _send_piece(self, client: IlinkClient, account: WeixinAccount, to: str, piece: str) -> dict:
        return await self._send_items(client, account, to, [{"type": _ITEM_TEXT, "text_item": {"text": piece}}])

    async def _send_items(self, client: IlinkClient, account: WeixinAccount, to: str, items: list[dict]) -> dict:
        token = self._tokens.get(to, "")
        for attempt in range(_SEND_ATTEMPTS):
            response = await client.send_items(account, to, items, token)
            code = response.get("errcode") or response.get("ret") or 0
            if not code:
                return response
            note = str(response.get("errmsg") or response.get("msg") or "").lower()
            if code == _SESSION_EXPIRED and token:
                # A stale reply token: WeChat still takes the message without it.
                token = ""
                self._tokens.pop(to, None)
                continue
            if code == _RATE_LIMITED and note not in {"unknown error", "prepare failed"}:
                # Only this delay is known to follow a refusal. Cancellation
                # inside the next send still leaves an uncertain outcome.
                try:
                    await asyncio.sleep(1.5 * (attempt + 1))
                except asyncio.CancelledError as exc:
                    raise _CancelledAfterRejection() from exc
                continue
            if code == _RATE_LIMITED:
                raise WeixinRejected("WeChat will not take a reply until this person writes to the bot again")
            raise WeixinRejected(f"WeChat refused the reply (ret={response.get('ret')}, errcode={response.get('errcode')})")
        raise WeixinRejected("WeChat kept rate-limiting the reply")
