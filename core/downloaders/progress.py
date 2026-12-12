"""Track and pause an individual episode download."""

from asyncio import Event
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass

from aiohttp import ClientResponse


@dataclass(slots=True)
class TransferProgress:
    received: int = 0
    total: int | None = None


class DownloadProgress:
    def __init__(self, title: str) -> None:
        self.title = title
        self.stage = "检查播放权限和画质"
        self.tracks: dict[str, TransferProgress] = {}
        self._ready = Event()
        self._ready.set()
        self._idle = Event()
        self._idle.set()
        self._responses: set[ClientResponse] = set()
        self.generation = 0
        self.sending = False

    @property
    def paused(self) -> bool:
        return not self._ready.is_set()

    async def wait(self) -> None:
        await self._ready.wait()

    async def pause(self) -> None:
        self._ready.clear()
        self.generation += 1
        for response in self._responses:
            response.close()
        await self._idle.wait()

    def resume(self) -> None:
        self._ready.set()

    @asynccontextmanager
    async def observe(self, response: ClientResponse):
        self._responses.add(response)
        self._idle.clear()
        try:
            yield
        finally:
            self._responses.discard(response)
            if not self._responses:
                self._idle.set()

    def begin_variant(self, label: str) -> None:
        self.stage = label
        self.tracks.clear()

    def summary(self) -> str:
        status = "已暂停" if self.paused else self.stage
        progress = ""
        if self.tracks and not self.sending:
            received = sum(track.received for track in self.tracks.values())
            total = sum(track.total or 0 for track in self.tracks.values())
            mib = 1024 * 1024
            if total and all(track.total is not None for track in self.tracks.values()):
                progress = f"\n已下载 {received / mib:.1f} / {total / mib:.1f} MiB（{received / total:.1%}）"
            else:
                progress = f"\n已下载 {received / mib:.1f} MiB"
        return f"{self.title}\n{status}{progress}"


current_download: ContextVar[DownloadProgress | None] = ContextVar(
    "parser_episode_download", default=None,
)
