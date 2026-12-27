"""Stage videos in OneBot's temporary upload directory before message delivery."""

import asyncio
from base64 import b64encode
from collections import deque
from contextlib import suppress
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path, PurePosixPath, PureWindowsPath
from time import monotonic
from uuid import uuid4
from weakref import WeakValueDictionary

from aiocqhttp import CQHttp
from astrbot.api import logger

from ..downloaders.progress import current_download

# Keep each JSON frame below 1 MiB after base64 encoding. A small window hides
# round-trip latency without queueing an entire movie on the bot's WebSocket.
_CHUNK_SIZE = 512 * 1024
_WINDOW = 3
_RETENTION_SECONDS = 300
_CACHE_SECONDS = 180


@dataclass(frozen=True, slots=True)
class StagedVideo:
    uri: str
    expires: float


def _local_uri(value: str, filename: str) -> str:
    windows = PureWindowsPath(value)
    if windows.drive:
        if len(windows.drive) != 2 or not windows.drive[0].isalpha():
            raise ValueError("Expected a local drive")
        path = windows
    else:
        path = PurePosixPath(value)
    if not path.is_absolute() or ".." in path.parts or not path.name.endswith(filename) or value.startswith("//"):
        raise ValueError("Invalid OneBot upload path")
    return path.as_uri()


async def _upload(bot: CQHttp, self_id: str, path: Path, size: int) -> str:
    stream_id = uuid4().hex
    filename = f"parser-{stream_id}{path.suffix or '.mp4'}"
    count = (size + _CHUNK_SIZE - 1) // _CHUNK_SIZE
    metadata = {
        "stream_id": stream_id,
        "self_id": self_id,
        "filename": filename,
        "total_chunks": count,
        "file_size": size,
        "file_retention": _RETENTION_SECONDS * 1000,
    }
    digest = sha256()
    pending: deque[asyncio.Task] = deque()
    progress = current_download.get()
    acknowledged = 0

    async def send_chunk(index: int, chunk: bytes) -> None:
        nonlocal acknowledged
        async with asyncio.timeout(30):
            data = await bot.call_action(
                "upload_file_stream", **metadata, chunk_index=index,
                chunk_data=b64encode(chunk).decode("ascii"),
            )
        if (
            not isinstance(data, dict)
            or data.get("stream_id") != stream_id
            or data.get("status") != "chunk_received"
        ):
            raise ValueError("Missing OneBot chunk acknowledgement")
        acknowledged += len(chunk)
        if progress:
            progress.stage = (
                f"正在上传到协议端（{acknowledged / size:.1%}）\n"
                f"已上传 {acknowledged / 1048576:.1f} / {size / 1048576:.1f} MiB"
            )

    if progress:
        progress.stage = "正在上传到协议端（0%）"
    try:
        with path.open("rb") as source:
            for index in range(count):
                chunk = await asyncio.to_thread(source.read, _CHUNK_SIZE)
                if not chunk:
                    raise OSError("Local video changed during upload")
                digest.update(chunk)
                if index == 0:
                    # Establish stream support before filling the upload window.
                    await send_chunk(index, chunk)
                    continue
                pending.append(asyncio.create_task(send_chunk(index, chunk)))
                if len(pending) >= _WINDOW:
                    await pending.popleft()
        while pending:
            await pending.popleft()
        if acknowledged != size:
            raise OSError("Local video size changed during upload")
        if progress:
            progress.stage = "协议端正在合并并校验视频"
        checksum = digest.hexdigest()
        async with asyncio.timeout(90):
            result = await bot.call_action(
                "upload_file_stream", **metadata, is_complete=True, expected_sha256=checksum,
            )
        if (
            not isinstance(result, dict)
            or result.get("status") != "file_complete"
            or result.get("stream_id") != stream_id
            or result.get("file_size") != size
            or result.get("sha256") != checksum
            or not isinstance(result.get("file_path"), str)
        ):
            raise ValueError("OneBot did not verify the complete video")
        return _local_uri(result["file_path"], filename)
    except (Exception, asyncio.CancelledError):
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
        if acknowledged:
            # Only reset our own unfinished upload. SnowLuma reports reset as an error.
            with suppress(Exception):
                async with asyncio.timeout(3):
                    await bot.call_action("upload_file_stream", self_id=self_id, stream_id=stream_id, reset=True)
        raise


class OneBotVideoUploader:
    def __init__(self) -> None:
        self._slots = asyncio.Semaphore(2)
        self._locks: WeakValueDictionary[tuple, asyncio.Lock] = WeakValueDictionary()
        self._cache: dict[tuple, StagedVideo] = {}
        self._retry_after: dict[tuple[str, str], float] = {}

    def discard(self, video: StagedVideo) -> None:
        for key, cached in list(self._cache.items()):
            if cached is video:
                self._cache.pop(key)

    async def stage(self, bot: CQHttp, platform: str, self_id: str, path: Path) -> StagedVideo | None:
        account = (platform, self_id)
        stat = path.stat()
        if not 0 < stat.st_size <= 4 * 1024**3:
            return None
        key = (account, path, stat.st_ino, stat.st_size, stat.st_mtime_ns)
        if progress := current_download.get():
            await progress.wait()
            progress.sending = True
            progress.stage = "等待上传视频到协议端"
        lock = self._locks.setdefault(key, asyncio.Lock())
        async with lock, self._slots:
            now = monotonic()
            for old_key, cached in list(self._cache.items()):
                if cached.expires <= now:
                    self._cache.pop(old_key)
            if key in self._cache:
                return self._cache[key]
            if now < self._retry_after.get(account, 0):
                return None
            try:
                uri = await _upload(bot, self_id, path, stat.st_size)
            except Exception as exc:
                self._retry_after[account] = monotonic() + 60
                logger.warning(
                    "OneBot video upload failed after %.2fs (%s), using original delivery",
                    monotonic() - now, type(exc).__name__,
                )
                return None
            logger.info("OneBot staged %.1f MiB in %.2fs", stat.st_size / 1048576, monotonic() - now)
            video = StagedVideo(uri, monotonic() + _CACHE_SECONDS)
            self._cache[key] = video
            return video
