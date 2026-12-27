"""Confirm a standalone video after the OneBot send response was lost."""

from asyncio import sleep, timeout, to_thread
from dataclasses import dataclass
from pathlib import Path
from time import monotonic

from aiocqhttp.exceptions import Error as OneBotError
from aiohttp import ClientError, ClientSession, ClientTimeout, DummyCookieJar
from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_message_event import (
    AiocqhttpMessageEvent,
)

from .url import is_trusted_https_url

POLL_INTERVAL = 15
CONFIRM_SECONDS = 15 * 60
_SAMPLE_BYTES = 32 * 1024
_QQ_MEDIA_DOMAINS = ("multimedia.nt.qq.com.cn", "tc.qq.com", "grouptalk.c2c.qq.com", "qpic.cn")


def message_id(message: object) -> str | None:
    value = message.get("message_id") if isinstance(message, dict) else None
    if isinstance(value, str) or type(value) is int:
        try:
            number = int(value)
            return str(number) if number else None
        except ValueError:
            pass
    return None


def _video_data(message: object) -> dict | None:
    segments = message.get("message") if isinstance(message, dict) else None
    if not isinstance(segments, list) or len(segments) != 1:
        return None
    segment = segments[0]
    if isinstance(segment, dict) and segment.get("type") == "video":
        data = segment.get("data")
        return data if isinstance(data, dict) else None
    return None


def _read_samples(path: Path, size: int) -> dict[int, bytes]:
    length = min(_SAMPLE_BYTES, size)
    offsets = (0, (size - length) // 2, size - length)
    samples = {}
    with path.open("rb") as video:
        for offset in dict.fromkeys(offsets):
            video.seek(offset)
            chunk = video.read(length)
            if len(chunk) != length:
                return {}
            samples[offset] = chunk
    return samples


async def _matches_qq_video(
    session: ClientSession, url: object, size: int, samples: dict[int, bytes],
) -> bool | None:
    if not isinstance(url, str) or not is_trusted_https_url(url, _QQ_MEDIA_DOMAINS):
        return None
    try:
        for start, expected in samples.items():
            end = start + len(expected) - 1
            headers = {"Range": f"bytes={start}-{end}", "Accept-Encoding": "identity"}
            async with session.get(url, headers=headers, allow_redirects=False) as reply:
                content_range = reply.headers.get("Content-Range", "")
                if reply.status != 206 or not content_range.startswith(f"bytes {start}-{end}/"):
                    return None
                if content_range != f"bytes {start}-{end}/{size}":
                    return False
                if await reply.content.readexactly(len(expected)) != expected:
                    return False
    except (ClientError, OSError, EOFError):
        return None
    return True


@dataclass(frozen=True, slots=True)
class OneBotVideoTarget:
    self_id: str
    peer_id: str
    group: bool

    @classmethod
    def from_event(cls, event: AiocqhttpMessageEvent) -> "OneBotVideoTarget":
        group = not event.is_private_chat()
        peer = event.get_group_id() if group else event.get_sender_id()
        return cls(event.get_self_id(), peer, group)

    def params(self) -> dict:
        return {"self_id": self.self_id, "group_id" if self.group else "user_id": self.peer_id}

    def _candidate(self, message: dict, since: int) -> bool:
        sender = message.get("sender")
        sender_id = sender.get("user_id") if isinstance(sender, dict) else None
        timestamp = str(message.get("time", ""))
        if str(message.get("user_id", sender_id)) != str(self.self_id):
            return False
        if not timestamp.isdecimal() or int(timestamp) < since:
            return False
        if self.group:
            return str(message.get("group_id")) == str(self.peer_id)
        return (
            message.get("message_type") == "private"
            and str(message.get("target_id", self.peer_id)) == str(self.peer_id)
        )

    async def confirm(
        self,
        event: AiocqhttpMessageEvent,
        path: Path,
        size: int,
        source: str,
        since: int,
        known: dict[str, float],
    ) -> str | None:
        action = "get_group_msg_history" if self.group else "get_friend_msg_history"
        deadline = monotonic() + CONFIRM_SECONDS
        rejected: set[str] = set()
        try:
            samples = await to_thread(_read_samples, path, size)
        except OSError:
            samples = {}
        async with ClientSession(
            timeout=ClientTimeout(total=5), cookie_jar=DummyCookieJar(), auto_decompress=False,
        ) as session:
            while (remaining := deadline - monotonic()) > 0:
                next_poll = monotonic() + POLL_INTERVAL
                try:
                    async with timeout(min(12, remaining)):
                        history = await event.bot.call_action(action, **self.params(), count=50)
                except (OneBotError, OSError):
                    history = None
                messages = history.get("messages") if isinstance(history, dict) else None
                for message in messages if isinstance(messages, list) else ():
                    mid = message_id(message)
                    if not mid or mid in known or mid in rejected or not self._candidate(message, since):
                        continue
                    if (data := _video_data(message)) is None:
                        continue
                    if source and source in (data.get("file"), data.get("url")):
                        return mid
                    if not samples or (remaining := deadline - monotonic()) <= 0:
                        continue
                    try:
                        async with timeout(min(15, remaining)):
                            # SnowLuma's filename is shared by all videos. Resolve
                            # the URL for this message and compare it to our output.
                            url = data.get("url")
                            matches = await _matches_qq_video(session, url, size, samples)
                            if matches is None:
                                detail = await event.bot.call_action(
                                    "get_msg", self_id=self.self_id, message_id=int(mid),
                                )
                                url = (_video_data(detail) or {}).get("url")
                                matches = await _matches_qq_video(session, url, size, samples)
                    except (OneBotError, OSError):
                        continue
                    if matches:
                        return mid
                    if matches is False:
                        rejected.add(mid)
                await sleep(max(0, min(next_poll, deadline) - monotonic()))
        return None
