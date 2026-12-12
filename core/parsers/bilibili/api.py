"""Bilibili API access shared by parser features."""

from __future__ import annotations

import asyncio
import html
import json
import re
from collections.abc import Callable
from typing import Any
from urllib.parse import quote

from aiohttp import ClientSession
from bilibili_api.video import Video

from astrbot.api import logger

from ...models import SearchResult
from .common import WEB_BASE_URL
from .login import BilibiliLogin


class BilibiliApiClient:
    """Provide Bilibili search and video API operations."""

    def __init__(
        self,
        session_provider: Callable[[], ClientSession],
        login: BilibiliLogin,
        headers: dict[str, str],
        retry_times: int,
    ) -> None:
        self._session_provider = session_provider
        self.login = login
        self.headers = headers
        self.retry_times = max(1, retry_times)
        self.search_api = "https://api.bilibili.com/x/web-interface/search/type"
        self._search_ready = False

    @property
    def session(self) -> ClientSession:
        """Return the parser-owned HTTP session."""
        return self._session_provider()

    async def search_videos(
        self, keyword: str, *, page: int = 1, count: int = 10
    ) -> list[SearchResult]:
        """Search Bilibili videos and normalize the result items.

        Args:
            keyword: Search phrase.
            page: One-based result page.
            count: Maximum number of results to return.

        Returns:
            Normalized Bilibili video search results.
        """
        rows = await self._search_rows(keyword, "video", page)
        results = []
        for row in rows[:count]:
            if not isinstance(row, dict):
                continue
            if video_id := str(row.get("bvid") or "").strip():
                cover = str(row.get("pic") or "").strip()
                if cover.startswith("//"):
                    cover = "https:" + cover
                results.append(
                    SearchResult(
                        platform="bilibili",
                        item_id=video_id,
                        title=self._plain_text(row.get("title")),
                        url=str(
                            row.get("arcurl") or f"{WEB_BASE_URL}/video/{video_id}"
                        ),
                        subtitle=" · ".join(
                            value
                            for value in (
                                str(row.get("author") or ""),
                                str(row.get("duration") or ""),
                                self._format_count(row.get("play")),
                            )
                            if value
                        ),
                        thumbnail=cover,
                        author=str(row.get("author") or "").strip(),
                        duration=str(row.get("duration") or "0:00"),
                        play_count=self._safe_int(row.get("play")),
                    )
                )
        return results

    async def search_bangumi(self, keyword: str, *, count: int) -> list[SearchResult]:
        groups = await asyncio.gather(
            self._search_rows(keyword, "media_bangumi", 1),
            self._search_rows(keyword, "media_ft", 1),
        )
        results: dict[int, SearchResult] = {}
        for row in (*groups[0], *groups[1]):
            if not isinstance(row, dict) or (season_id := self._safe_int(row.get("season_id"))) <= 0:
                continue
            if season_id in results:
                continue
            cover = str(row.get("cover") or "").strip()
            if cover.startswith("//"):
                cover = "https:" + cover
            score = row.get("media_score")
            score = score.get("score") if isinstance(score, dict) else None
            category = self._plain_text(row.get("season_type_name") or row.get("styles") or "番剧／影视")
            results[season_id] = SearchResult(
                platform="bilibili",
                item_id=f"ss{season_id}",
                title=self._plain_text(row.get("title")),
                url=f"{WEB_BASE_URL}/bangumi/play/ss{season_id}",
                thumbnail=cover,
                author=f"{category}  ·  {score} 分" if score is not None else category,
            )
        return list(results.values())[:count]

    async def _search_rows(self, keyword: str, search_type: str, page: int) -> list:
        params = {"search_type": search_type, "keyword": keyword, "page": page}
        headers = dict(self.headers)
        headers["Referer"] = f"https://search.bilibili.com/all?keyword={quote(keyword)}"

        for attempt in range(1, self.retry_times + 1):
            try:
                await self._prepare_search_session(keyword)
                async with self.session.get(
                    self.search_api, params=params, headers=headers
                ) as response:
                    response.raise_for_status()
                    body = await response.text()
                    data = self._parse_search_response(
                        body, response.headers.get("content-type")
                    )
            except Exception as exc:
                self._search_ready = False
                logger.warning(
                    "Bilibili search failed (%s/%s): %s",
                    attempt,
                    self.retry_times,
                    exc,
                )
                if attempt < self.retry_times:
                    await asyncio.sleep(attempt)
                continue

            if data.get("code") != 0:
                logger.warning(
                    "Bilibili search returned code=%s message=%s",
                    data.get("code"),
                    data.get("message"),
                )
                if attempt < self.retry_times:
                    await asyncio.sleep(attempt)
                continue

            response_data = data.get("data")
            rows = response_data.get("result") if isinstance(response_data, dict) else None
            return rows if isinstance(rows, list) else []

        return []

    async def create_video(
        self, *, bvid: str | None = None, avid: int | None = None
    ) -> Video:
        """Create a bilibili-api video object with the current login credential.

        Args:
            bvid: Bilibili video identifier.
            avid: Numeric Bilibili video identifier.

        Raises:
            ValueError: Neither identifier was supplied.
        """
        credential = await self.login.credential
        if avid:
            return Video(aid=avid, credential=credential)
        if bvid:
            return Video(bvid=bvid, credential=credential)
        raise ValueError("Either bvid or avid must be provided")

    async def get_video_info(self, video: Video) -> dict[str, Any]:
        """Fetch metadata for a Bilibili video.

        Args:
            video: Video object created by bilibili-api.

        Returns:
            Raw video metadata returned by bilibili-api.
        """
        return await video.get_info()

    async def get_download_url_data(self, video: Video, page_index: int) -> dict:
        """Fetch and normalize download metadata for a video page.

        Args:
            video: Video object created by bilibili-api.
            page_index: Zero-based page index.

        Returns:
            Download metadata with normalized video codec labels.
        """
        data = await video.get_download_url(page_index=page_index)
        for video_data in data.get("dash", {}).get("video", []):
            codecs = video_data.get("codecs", "")
            if isinstance(codecs, str) and codecs.startswith("hvc1"):
                video_data["codecs"] = f"hev,{codecs}"
        return data

    async def _prepare_search_session(self, keyword: str) -> None:
        """Warm the Bilibili web session before querying its search endpoint.

        Args:
            keyword: Search phrase used to build the referer URL.
        """
        if self._search_ready:
            return
        headers = dict(self.headers)
        headers["Referer"] = f"https://search.bilibili.com/all?keyword={quote(keyword)}"
        async with self.session.get(WEB_BASE_URL, headers=headers) as response:
            response.raise_for_status()
            await response.read()
        self._search_ready = True

    @staticmethod
    def _parse_search_response(body: str, content_type: str | None) -> dict[str, Any]:
        if (
            content_type and "json" in content_type.lower()
        ) or body.lstrip().startswith("{"):
            value = json.loads(body)
            if isinstance(value, dict):
                return value
        preview = " ".join(body.strip().split())[:160]
        raise ValueError(
            "Unexpected Bilibili search response content type: "
            f"{content_type or 'unknown'}; preview={preview}"
        )

    @staticmethod
    def _plain_text(value: Any) -> str:
        return html.unescape(re.sub(r"<[^>]+>", "", str(value or "")))

    @staticmethod
    def _safe_int(value: Any) -> int:
        try:
            return int(value)
        except (TypeError, ValueError):
            return 0

    @classmethod
    def _format_count(cls, value: Any) -> str:
        count = cls._safe_int(value)
        if count <= 0:
            return ""
        if count >= 10000:
            return f"{count / 10000:.1f}万播放"
        if count >= 1000:
            return f"{count / 1000:.1f}k播放"
        return f"{count}播放"
