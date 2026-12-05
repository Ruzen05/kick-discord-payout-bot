import asyncio
import json
import time
from dataclasses import dataclass, field
from typing import Callable, Dict, Optional
import aiohttp
import websockets

KICK_CHANNEL_API = "https://kick.com/api/v2/channels/{slug}"
KICK_REALTIME_AUTH = "https://web.kick.com/api/v1/realtime/auth/connection"


@dataclass
class ViewerActivity:
    kick_username_lower: str
    message_count: int = 0
    first_seen_ts: Optional[float] = None
    last_seen_ts: Optional[float] = None
    recent_timestamps: list = field(default_factory=list)

    def record_message(self, ts: Optional[float] = None) -> None:
        now = ts or time.time()
        self.message_count += 1
        if self.first_seen_ts is None:
            self.first_seen_ts = now
        self.last_seen_ts = now
        self.recent_timestamps.append(now)
        # Keep only last 120 timestamps in RAM to prevent memory growth
        if len(self.recent_timestamps) > 120:
            self.recent_timestamps = self.recent_timestamps[-120:]

    @property
    def active_span_minutes(self) -> float:
        if self.first_seen_ts is None or self.last_seen_ts is None:
            return 0.0
        return max(0.0, (self.last_seen_ts - self.first_seen_ts) / 60.0)


class KickChatTracker:
    """Tracks Kick chat messages and active participation window per user."""

    def __init__(self, channel_slug: str):
        self.channel_slug = channel_slug.strip().lower()
        self.chatroom_id: Optional[int] = None
        self.channel_id: Optional[int] = None
        # Key: lowercase Kick username -> ViewerActivity
        self.viewers: Dict[str, ViewerActivity] = {}
        self._task: Optional[asyncio.Task] = None
        self._stop_event = asyncio.Event()

    async def fetch_channel_ids(self) -> bool:
        headers = {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/124.0.0.0 Safari/537.36"
            ),
            "Accept": "application/json, text/plain, */*",
            "Referer": f"https://kick.com/{self.channel_slug}",
        }
        try:
            async with aiohttp.ClientSession(headers=headers) as session:
                async with session.get(
                    KICK_CHANNEL_API.format(slug=self.channel_slug), timeout=15
                ) as resp:
                    if resp.status != 200:
                        print(f"[KickTracker] Channel lookup failed: HTTP {resp.status}")
                        return False
                    data = await resp.json()
                    self.channel_id = data.get("id")
                    chatroom = data.get("chatroom") or {}
                    self.chatroom_id = chatroom.get("id")
                    return bool(self.chatroom_id)
        except Exception as exc:
            print(f"[KickTracker] Error fetching channel IDs: {exc}")
            return False

    async def _get_realtime_auth(self, session: aiohttp.ClientSession) -> Optional[dict]:
        """Fetches Kick realtime connection auth payload if required by current endpoint."""
        try:
            async with session.post(KICK_REALTIME_AUTH, json={}, timeout=15) as resp:
                if resp.status == 200:
                    return await resp.json()
        except Exception:
            pass
        return None

    def _handle_raw_frame(self, raw: str) -> None:
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            return

        # Handle Centrifugo / Pusher-style payloads flexibly
        data_obj = payload.get("data")
        if isinstance(data_obj, str):
            try:
                data_obj = json.loads(data_obj)
            except json.JSONDecodeError:
                data_obj = {}

        # Centrifugo publication format: {"channel": "...", "data": {"data": "..."}}
        pub_data = None
        if isinstance(data_obj, dict) and "data" in data_obj and isinstance(data_obj["data"], str):
            try:
                pub_data = json.loads(data_obj["data"])
            except json.JSONDecodeError:
                pub_data = {}
        elif isinstance(data_obj, dict):
            pub_data = data_obj

        if not isinstance(pub_data, dict):
            return

        sender = pub_data.get("sender") or {}
        username = sender.get("username") or pub_data.get("username")
        if username:
            uname_key = str(username).strip().lower()
            if uname_key not in self.viewers:
                self.viewers[uname_key] = ViewerActivity(kick_username_lower=uname_key)
            self.viewers[uname_key].record_message()

    async def _run_loop(self) -> None:
        backoff = 5
        while not self._stop_event.is_set():
            if not self.chatroom_id:
                ok = await self.fetch_channel_ids()
                if not ok:
                    await asyncio.sleep(backoff)
                    backoff = min(backoff * 2, 120)
                    continue

            headers = {
                "User-Agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/124.0.0.0 Safari/537.36"
                ),
                "Origin": "https://kick.com",
            }
            async with aiohttp.ClientSession(headers=headers) as session:
                auth_info = await self._get_realtime_auth(session)
                ws_url = (
                    (auth_info or {}).get("ws_url")
                    or (auth_info or {}).get("url")
                    or "wss://ws-us2.pusher.com/app/32cbd69e4b950bf97679?protocol=7&client=js&version=7.6.0&flash=false"
                )
                token = (auth_info or {}).get("token")

                try:
                    async with websockets.connect(ws_url, ping_interval=25, ping_timeout=20) as ws:
                        backoff = 5
                        if token:
                            connect_frame = {"connect": {"token": token}, "id": 1}
                            await ws.send(json.dumps(connect_frame))
                            sub_frame = {
                                "subscribe": {
                                    "channel": f"chatrooms.{self.chatroom_id}.v2",
                                    "flag": 1,
                                },
                                "id": 2,
                            }
                            await ws.send(json.dumps(sub_frame))
                        else:
                            sub_frame = {
                                "event": "pusher:subscribe",
                                "data": {"auth": "", "channel": f"chatrooms.{self.chatroom_id}.v2"},
                            }
                            await ws.send(json.dumps(sub_frame))

                        while not self._stop_event.is_set():
                            msg = await asyncio.wait_for(ws.recv(), timeout=60)
                            if isinstance(msg, bytes):
                                msg = msg.decode("utf-8", errors="ignore")
                            if msg == "{}":
                                await ws.send("{}")
                                continue
                            self._handle_raw_frame(msg)

                except asyncio.TimeoutError:
                    continue
                except Exception as exc:
                    print(f"[KickTracker] Socket reconnecting in {backoff}s: {exc}")
                    await asyncio.sleep(backoff)
                    backoff = min(backoff * 2, 120)

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._stop_event.clear()
            self._task = asyncio.create_task(self._run_loop())

    async def stop(self) -> None:
        self._stop_event.set()
        if self._task:
            await self._task

    def get_stats(self, kick_username: str) -> ViewerActivity:
        key = kick_username.strip().lower()
        return self.viewers.get(key, ViewerActivity(kick_username_lower=key))

    def reset_session(self) -> None:
        self.viewers.clear()
