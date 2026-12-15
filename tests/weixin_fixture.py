"""A local stand-in for Tencent's iLink Bot API and WeChat's media CDN."""

from __future__ import annotations

import itertools
import json
import queue
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlparse

from turn_fixture import wait_for_stored_turn

BOT_ID = "bot-0001@im.bot"
BOT_TOKEN = "fixture-bot-token-not-real-0000"
OWNER = "owner-0001@im.wechat"
STRANGER = "stranger-0002@im.wechat"
LOGIN_LINK = "https://liteapp.weixin.qq.com/q/fixture?qrcode=code-1"

# Report when the adapter has received the card's acknowledgement, after the fake
# server recorded the outgoing message but before the test advances wall time.
APPROVAL_DELIVERY_BOOTSTRAP = """
from agent.cli import backend
from agent.channels.weixin import WeixinAdapter

present = WeixinAdapter.ask_approval

async def observed_offer(adapter, message, prompt, owner):
    sent = await present(adapter, message, prompt, owner)
    if sent:
        backend._send({'type': 'fixture_offer_delivered', 'message_id': message.message_id})
    return sent

WeixinAdapter.ask_approval = observed_offer
"""


def wait_for_weixin_turn(task_db: Path, session_id: str, text: str, *, timeout: float = 15) -> None:
    wait_for_stored_turn(task_db, "weixin", session_id, text, timeout=timeout)


class FakeIlink:
    """Scripted iLink: login states, a queue of inbound messages, recorded replies."""

    def __init__(self, *, drop_first_approval_ack: bool = False, include_date: bool = False, poll_date_at_start: bool = False,
                 date_skew_seconds: int = 0, send_date_skew_seconds: int | None = None) -> None:
        self.login_states = ["wait", "scaned", "confirmed"]
        self.inbound: queue.Queue[dict] = queue.Queue()
        self.update_answers: queue.Queue[dict] = queue.Queue()
        self.send_answers: queue.Queue[dict] = queue.Queue()
        self.sent: list[dict] = []
        self.send_results: list[tuple[dict, int]] = []
        self.polls: list[dict] = []
        self.poll_receipts: dict[str, tuple[int, int]] = {}
        self.pause_next_poll: tuple[threading.Event, threading.Event] | None = None
        self.headers: list[dict] = []
        self.media: dict[str, bytes] = {}
        self.media_requests: list[str] = []
        # Replies and typing changes in the order they reached the service: ("text", ...) or ("typing", status).
        self.timeline: list[tuple[str, object]] = []
        self.upload_requests: list[dict] = []
        self.uploads: dict[str, bytes] = {}
        # Message ids from a counter: Windows' monotonic clock (Python 3.11) ticks every 15.6 ms, so ids
        # made from it repeat for messages put back to back, and the adapter drops repeats.
        self._message_ids = itertools.count(1)
        self._clock_ms = int(time.time()) * 1000
        self._clock_directory: Path | None = None
        self._clock_ticks = itertools.count()
        self.hold_approval_ack: threading.Event | None = None
        self.drop_first_approval_ack = drop_first_approval_ack
        # Answers the CDN gives uploads before taking one: (status, headers, body).
        self.upload_failures: list[tuple[int, dict[str, str], bytes]] = []
        self.upload_attempts = 0
        # Every message delivered, in order; a cursor is how many of them a client has read, so a
        # poll whose answer never arrived (a cancelled long poll) gets the same messages again.
        self._log: list[dict] = []
        self._sync = threading.Lock()
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def send_header(self, keyword, value):
                if keyword != "Date" or include_date:
                    super().send_header(keyword, value)

            def date_time_string(self, timestamp=None):
                clock_ms = fake.clock_ms
                is_poll = self.path == "/ilink/bot/getupdates"
                if is_poll and poll_date_at_start:
                    clock_ms = self.poll_started_ms
                skew = (send_date_skew_seconds if self.path == "/ilink/bot/sendmessage"
                        and send_date_skew_seconds is not None else date_skew_seconds)
                second = clock_ms // 1000 + skew
                stamp = super().date_time_string(second)
                if is_poll:
                    self.poll_date_second = second
                    weekday, day, month, year, time_gmt = stamp.split(" ", 4)
                    return f"{weekday} {day}-{month}-{year} {time_gmt}"
                return stamp

            def log_message(self, *_args):
                return

            def _json(self, payload: dict) -> None:
                body = json.dumps(payload).encode()
                self.send_response(200)
                if self.path == "/ilink/bot/getupdates":
                    for message in payload.get("msgs", ()):
                        fake.poll_receipts[str(message.get("message_id"))] = (self.poll_started_ms // 1000,
                                                                             self.poll_date_second)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                url = urlparse(self.path)
                query = parse_qs(url.query)
                if url.path == "/ilink/bot/get_bot_qrcode":
                    self._json({"qrcode": "code-1", "qrcode_img_content": LOGIN_LINK})
                elif url.path == "/ilink/bot/get_qrcode_status":
                    state = fake.login_states.pop(0) if len(fake.login_states) > 1 else fake.login_states[0]
                    answer: dict = {"status": state}
                    if state == "confirmed":
                        answer.update(ilink_bot_id=BOT_ID, bot_token=BOT_TOKEN, baseurl=fake.base,
                                      ilink_user_id=OWNER)
                    self._json(answer)
                elif url.path == "/c2c/download":
                    key = query.get("encrypted_query_param", [""])[0]
                    fake.media_requests.append(key)
                    data = fake.media.get(key)
                    if data is None:
                        self.send_error(404)
                        return
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                else:
                    self.send_error(404)

            def do_POST(self):
                body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
                url = urlparse(self.path)
                if url.path == "/c2c/upload":
                    fake.upload_attempts += 1
                    if fake.upload_failures:
                        status, headers, answer = fake.upload_failures.pop(0)
                        self.send_response(status)
                        for name, value in headers.items():
                            self.send_header(name, value)
                        self.send_header("Content-Length", str(len(answer)))
                        self.end_headers()
                        self.wfile.write(answer)
                        return
                    reference = f"enc-{len(fake.uploads) + 1}"
                    fake.uploads[reference] = body
                    self.send_response(200)
                    self.send_header("x-encrypted-param", reference)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                payload = json.loads(body or b"{}")
                fake.headers.append(dict(self.headers))
                if self.path == "/ilink/bot/getupdates":
                    self.poll_started_ms = fake.clock_ms
                    fake.polls.append(payload)
                    if fake.pause_next_poll is not None:
                        started, respond = fake.pause_next_poll
                        fake.pause_next_poll = None
                        started.set()
                        respond.wait(5)
                    try:
                        self._json(fake.update_answers.get_nowait())
                        return
                    except queue.Empty:
                        pass
                    sent = str(payload.get("get_updates_buf") or "")
                    read = int(sent.removeprefix("cursor-")) if sent.startswith("cursor-") else 0
                    deadline = time.monotonic() + 0.3
                    while True:
                        with fake._sync:
                            unread = fake._log[read:]
                        if unread or time.monotonic() >= deadline:
                            break
                        try:
                            arrived = fake.inbound.get(timeout=0.05)
                        except queue.Empty:
                            continue
                        with fake._sync:
                            fake._log.append(arrived)
                    self._json({"ret": 0, "msgs": unread, "get_updates_buf": f"cursor-{read + len(unread)}",
                                "longpolling_timeout_ms": 500})
                elif self.path == "/ilink/bot/getuploadurl":
                    fake.upload_requests.append(payload)
                    self._json({"ret": 0, "upload_param": f"up-{len(fake.upload_requests)}"})
                elif self.path == "/ilink/bot/getconfig":
                    self._json({"ret": 0, "typing_ticket": f"ticket-{payload.get('ilink_user_id')}"})
                elif self.path == "/ilink/bot/sendtyping":
                    fake.timeline.append(("typing", payload.get("status")))
                    self._json({"ret": 0})
                elif self.path == "/ilink/bot/sendmessage":
                    fake.sent.append(payload["msg"])
                    item = payload["msg"]["item_list"][0]
                    fake.timeline.append(("text", item["text_item"]["text"]) if "text_item" in item else ("media", item["type"]))
                    if item.get("text_item", {}).get("text", "").startswith("需要你批准"):
                        if fake.drop_first_approval_ack:
                            fake.drop_first_approval_ack = False
                            fake.send_results.append((payload["msg"], 0))
                            self.close_connection = True  # Accept the card, close before an HTTP response.
                            return
                        if fake.hold_approval_ack:
                            fake.hold_approval_ack.wait(5)
                    try:
                        response = fake.send_answers.get_nowait()
                    except queue.Empty:
                        response = {"ret": 0}
                    fake.send_results.append((payload["msg"], response.get("errcode") or response.get("ret") or 0))
                    self._json(response)
                else:
                    self.send_error(404)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.base = f"http://127.0.0.1:{self.server.server_port}"
        self.cdn = f"{self.base}/c2c"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    @property
    def _cursor(self) -> int:
        """How many messages have been delivered: the cursor of a client that read them all."""
        with self._sync:
            return len(self._log)

    @property
    def clock_ms(self) -> int:
        return self._clock_ms

    @clock_ms.setter
    def clock_ms(self, milliseconds: int) -> None:
        self._clock_ms = milliseconds
        if self._clock_directory is not None:
            # Publish a complete tick in the filename so child processes can read during a clock advance.
            (self._clock_directory / f"{next(self._clock_ticks):08d}-{milliseconds}").touch()

    def host_clock(self):
        """Run the adapter's wall clock on fixture time while keeping monotonic deadlines live."""
        return patch("agent.channels.weixin.time", Mock(wraps=time, time_ns=lambda: self.clock_ms * 1_000_000))

    def clock_bootstrap(self, directory: Path) -> str:
        """Use the same wall clock in a backend subprocess."""
        directory.mkdir()
        self._clock_directory = directory
        self.clock_ms = self._clock_ms
        return f"""
import time
from pathlib import Path
from unittest.mock import Mock
from agent.channels import weixin as fixture_weixin

fixture_clock_directory = Path({str(directory)!r})

def fixture_time_ns():
    tick = max(path.name for path in fixture_clock_directory.iterdir())
    return int(tick.split("-", 1)[1]) * 1_000_000

fixture_weixin.time = Mock(wraps=time, time_ns=fixture_time_ns)
"""

    def text_message(self, text: str, *, sender: str = OWNER, message_id: str = "", context_token: str = "ctx-1",
                     advance_ms: int = 5000) -> dict:
        # Let a human reply compose after the card's clock margin without waiting in real time.
        self.clock_ms += advance_ms
        return {"create_time_ms": self.clock_ms, "from_user_id": sender, "to_user_id": BOT_ID, "message_id": message_id or f"m-{next(self._message_ids)}",
                "context_token": context_token, "item_list": [{"type": 1, "text_item": {"text": text}}]}

    def replies_to(self, user: str) -> list[str]:
        return ["".join(item["text_item"]["text"] for item in message["item_list"])
                for message in self.sent if message["to_user_id"] == user and "text_item" in message["item_list"][0]]

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
