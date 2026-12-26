"""Bilibili season previews and on-demand episode downloads."""

from asyncio import Lock, Semaphore, gather, timeout
from contextlib import suppress
from dataclasses import dataclass
from re import fullmatch
from typing import TYPE_CHECKING
from urllib.parse import urlsplit
from weakref import WeakValueDictionary

from aiohttp import ClientError, ClientTimeout
from bilibili_api.comment import CommentResourceType, OrderType, get_comments_lazy
from bilibili_api.video import Video, VideoQuality

from ...downloaders import AiohttpDownloader
from ...downloaders.progress import current_download
from ...exception import ContentUnavailableError, DownloadException, DownloadLimitException, SizeLimitException
from ...models import Author, ImageContent, MediaSource, ParseResult, SendGroup, VideoContent
from ...models.bilibili import BangumiEpisode, BangumiOverview, BangumiSelection, BilibiliDetails
from ...utils.transcode import transcode_video_audio_to_lc
from .common import WEB_BASE_URL
from .presentation import _asset, _number, _optional, _record, fetch_danmaku, hot_comments

if TYPE_CHECKING:
    from .parser import BilibiliParser, VideoStreams


API = "https://api.bilibili.com"
MIB = 1024 * 1024


@dataclass(frozen=True, slots=True)
class BangumiDownloadOption:
    label: str
    streams: "VideoStreams"


def cover_url(value: object) -> str:
    url = str(value or "")
    parts = urlsplit("https:" + url if url.startswith("//") else url)
    if parts.scheme in {"http", "https"} and (parts.hostname or "").endswith(".hdslb.com"):
        return parts._replace(scheme="https").geturl()
    return ""


def _episode(row: dict, fallback_cover: str) -> BangumiEpisode:
    badge = str(row.get("badge") or "")
    return BangumiEpisode(
        id=_number(row.get("id")),
        number=str(row.get("title") or ""),
        title=str(row.get("long_title") or ""),
        cover=cover_url(row.get("cover")) or fallback_cover,
        badge=badge,
        aid=_number(row.get("aid")),
        cid=_number(row.get("cid")),
        bvid=str(row.get("bvid") or ""),
        duration=(_number(row.get("duration")) + 999) // 1000,
        published=_number(row.get("pub_time")) or None,
        requires_vip="会员" in badge or (not badge and _number(row.get("status")) == 13),
    )


def _count(value: object, label: str) -> str:
    number = _number(value)
    if number >= 100_000_000:
        return f"{number / 100_000_000:.1f} 亿{label}"
    if number >= 10_000:
        return f"{number / 10_000:.1f} 万{label}"
    return f"{number:,} {label}"


class Bangumi:
    def __init__(self, parser: "BilibiliParser") -> None:
        self.parser = parser
        settings = getattr(parser.cfg, "bangumi_download", None)
        self.max_size = max(1, getattr(settings, "max_size_mb", None) or 1024) * MIB
        self.max_duration = max(1, getattr(settings, "max_minutes", None) or 240) * 60
        size = getattr(settings, "high_only_size_mb", None)
        minutes = getattr(settings, "high_only_minutes", None)
        self.high_only_size = max(0, 300 if size is None else size) * MIB
        self.high_only_duration = max(0, 30 if minutes is None else minutes) * 60
        self.downloader = AiohttpDownloader(
            parser.cfg,
            headers=parser.headers,
            proxy=parser.proxy,
            timeout=ClientTimeout(total=max(1, getattr(settings, "timeout_seconds", None) or 900)),
            max_size=self.max_size,
        )
        parser._resources.push_async_callback(self.downloader.close)
        self._download_slots = Semaphore(2)
        self._output_locks: WeakValueDictionary[str, Lock] = WeakValueDictionary()

    async def _get(self, path: str, referer: str, *, params=None, cookies=None) -> dict:
        async with self.parser.session.get(
            API + path,
            params=params,
            headers={**self.parser.headers, "Referer": referer},
            cookies=cookies,
            allow_redirects=False,
        ) as response:
            response.raise_for_status()
            return _record(await response.json(content_type=None))

    async def preview(self, kind: str, content_id: int) -> ParseResult:
        url = f"{WEB_BASE_URL}/bangumi/play/{kind}{content_id}"
        parameter = "ep_id" if kind == "ep" else "season_id"
        response = await self._get("/pgc/view/web/season", url, params={parameter: content_id})
        data = _record(response.get("result")) if response.get("code") == 0 else {}
        if not data:
            raise ContentUnavailableError("B 站未返回番剧或影视信息")

        season_cover = cover_url(data.get("cover"))
        episodes = tuple(
            _episode(row, season_cover) for row in data.get("episodes") or []
            if isinstance(row, dict) and _number(row.get("id")) > 0
        )
        if kind == "ep":
            episode = next((item for item in episodes if item.id == content_id), None)
            if episode is None:
                for section in data.get("section") or []:
                    episode = next((
                        _episode(row, season_cover) for row in _record(section).get("episodes") or []
                        if isinstance(row, dict) and _number(row.get("id")) == content_id
                    ), None)
                    if episode is not None:
                        break
        else:
            episode = episodes[0] if episodes else None
        if episode is not None and not episodes:
            episodes = (episode,)

        title = str(data.get("season_title") or data.get("title") or "B 站影视")
        intro = str(data.get("evaluate") or "")
        score = _record(data.get("rating")).get("score")
        latest = str(_record(data.get("new_ep")).get("desc") or "")
        description = "\n".join(filter(None, (intro, f"评分 {score}" if score is not None else "", latest)))
        cover = self._cover(episode.cover if episode else season_cover)
        details = await self._presentation(data, episode, cover)
        stats = _record(data.get("stat"))
        published = str(_record(data.get("publish")).get("pub_time") or "")[:4]
        rating_count = _record(data.get("rating")).get("count")
        seasons = [s for s in data.get("seasons") or () if _record(s).get("season_title")]
        sections = [s for s in data.get("section") or () if _record(s).get("title")]
        overview = BangumiOverview(
            title=title,
            poster=self._cover(season_cover),
            audience="  ".join(filter(None, (
                _count(stats["views"], "播放") if "views" in stats else "",
                _count(stats["danmakus"], "弹幕") if "danmakus" in stats else "",
                str(stats.get("follow_text") or ""),
            ))),
            release="  ".join(filter(None, (
                " / ".join(details.tags), published if published.isdecimal() else "",
                latest.replace(",", "，"),
            ))),
            cast=" / ".join(line.strip() for line in str(data.get("actors") or "").splitlines() if line.strip()),
            synopsis=intro,
            score=str(score) if score is not None else "",
            rating_count=_count(rating_count, "人评分") if rating_count else "",
            season_titles=tuple(str(s["season_title"]) for s in seasons),
            current_season=next((
                str(s["season_title"]) for s in seasons if s.get("season_id") == data.get("season_id")
            ), ""),
            sections=tuple(str(s["title"]) for s in sections),
        )
        if sections:
            for extra in (sections[0].get("episodes") or ())[:5]:
                if image := _asset(_record(extra).get("cover"), self.parser.downloader, width=520):
                    overview.extras.append((str(extra.get("title") or ""), str(extra.get("long_title") or ""), image))
        details.bangumi_overview = overview
        uploader = _record(data.get("up_info"))
        author = (
            Author(str(uploader["uname"]), avatar=self._cover(cover_url(uploader.get("avatar"))))
            if uploader.get("uname") else None
        )
        selection = BangumiSelection(title, episode, episodes) if episode is not None else None
        episode_title = "  ".join(filter(None, (title, episode.label, episode.title))) if episode else title
        return self.parser.result(
            url=episode.url if episode else url,
            title=episode_title,
            text=description,
            timestamp=episode.published if episode else None,
            author=author,
            contents=[ImageContent(cover)] if cover is not None else [],
            send_groups=[SendGroup(forward=True, render_card=True, copy_card_text=True)],
            bilibili=details,
            bangumi=selection,
        )

    def _cover(self, url: str) -> MediaSource | None:
        return self.parser.downloader.download(url, default_suffix=".jpg") if url else None

    async def _presentation(
        self, data: dict, episode: BangumiEpisode | None, cover: MediaSource | None
    ) -> BilibiliDetails:
        stat = _record(data.get("stat"))
        details = BilibiliDetails(
            episode.bvid if episode else "", episode.aid if episode else 0,
            _number(stat.get("views")), _number(stat.get("danmakus")),
            _number(stat.get("likes")), _number(stat.get("coins")),
            _number(stat.get("favorites") or stat.get("favorite")),
            _number(stat.get("share")), _number(stat.get("reply")),
            tags=tuple(str(style) for style in data.get("styles") or []),
            notice=episode.badge if episode else "",
            cover=cover,
            stat_scope="全季播放与互动",
        )
        if episode is None or not episode.aid:
            return details

        episode_stats, online, comments, details.danmaku_list = await gather(
            self._episode_stats(episode),
            _optional(self._get(
                "/x/player/online/total", episode.url, params={"aid": episode.aid, "cid": episode.cid},
            )),
            self._comments(episode),
            fetch_danmaku(Video(aid=episode.aid), episode.cid, episode.duration, 16),
        )
        if episode_stats:
            details.stat_scope = ""
        for field, key in (
            ("views", "view"), ("danmaku", "danmaku"), ("likes", "like"),
            ("coins", "coin"), ("favorites", "favorite"), ("shares", "share"),
            ("comment_count", "reply"),
        ):
            if key in episode_stats:
                setattr(details, field, _number(episode_stats[key]))
        audience = _record(online.get("data"))
        if _record(audience.get("show_switch")).get("total") and audience.get("total") is not None:
            details.online = str(audience["total"])
        page = _record(comments.get("page"))
        cursor = _record(comments.get("cursor"))
        comment_count = page.get("acount", cursor.get("all_count"))
        if comment_count is not None:
            details.comment_count = _number(comment_count)
        owner_id = _number(_record(comments.get("upper")).get("mid")) or _number(
            _record(data.get("up_info")).get("mid")
        )
        details.comments = hot_comments(comments, self.parser.downloader, owner_id)
        return details

    async def _episode_stats(self, episode: BangumiEpisode) -> dict:
        response = await _optional(self._get(
            "/pgc/season/episode/web/info", episode.url, params={"ep_id": episode.id},
        ))
        entry = _record(response.get("result")) or _record(response.get("data"))
        stat = _record(entry.get("stat"))
        if stat:
            return {**stat, "danmaku": stat.get("dm", stat.get("danmaku", 0))}
        view = await _optional(self._get("/x/web-interface/view", episode.url, params={"aid": episode.aid}))
        return _record(_record(view.get("data")).get("stat"))

    async def _comments(self, episode: BangumiEpisode) -> dict:
        # The legacy endpoint often omits reply_control.location, including on replies.
        comments = await _optional(get_comments_lazy(
            episode.aid, CommentResourceType.VIDEO, order=OrderType.LIKE,
            credential=await self.parser.login.credential,
        ))
        top = _record(comments.get("top"))
        if comments.get("replies") or comments.get("top_replies") or top.get("upper") or top.get("rpid"):
            return comments
        base = {"oid": episode.aid, "type": 1}
        response = await _optional(self._get(
            "/x/v2/reply", episode.url, params={**base, "sort": 2, "pn": 1, "ps": 3},
        ))
        if response.get("code") != 0:
            response = await _optional(self._get(
                "/x/v2/reply/main", episode.url, params={**base, "mode": 3},
            ))
        return _record(response.get("data"))

    async def _authorized_playback(self, episode: BangumiEpisode) -> dict:
        if episode.duration and episode.duration > self.max_duration:
            raise DownloadLimitException("本集超过番剧下载时长限制")
        credential = await self.parser.login.credential
        cookies = (
            {key: value for key, value in credential.get_cookies().items()
             if key in {"SESSDATA", "buvid3", "buvid4"} and value}
            if credential is not None and credential.has_sessdata() else None
        )
        if episode.requires_vip:
            if not cookies:
                raise DownloadException("本集需要大会员，当前未配置有效的 B 站 Cookie，无法下载")
            async with timeout(10):
                nav = await self._get("/x/web-interface/nav", episode.url, cookies=cookies)
            account = _record(nav.get("data"))
            if nav.get("code") != 0 or not account.get("isLogin"):
                raise DownloadException("B 站 Cookie 未登录或已失效，无法下载会员剧集")
            vip = _record(account.get("vip"))
            if _number(account.get("vipStatus", vip.get("status"))) != 1:
                raise DownloadException("Cookie 所属账号没有大会员，无法下载本集")

        return await self._playback(episode, cookies)

    async def download_options(self, episode: BangumiEpisode) -> tuple[BangumiDownloadOption, ...]:
        data = await self._authorized_playback(episode)
        if not data.get("dash"):
            stream = self.parser._select_streams(data, self.parser.video_quality)
            return (BangumiDownloadOption("原始画质", stream),)
        available = {
            _number(row.get("id")) for row in _record(data.get("dash")).get("video") or []
            if isinstance(row, dict)
        }
        options = []
        for quality in sorted(VideoQuality, key=lambda value: value.value, reverse=True):
            if quality.value not in available or quality.value > self.parser.video_quality.value:
                continue
            with suppress(DownloadException):
                streams = self.parser._select_streams(data, quality)
                if streams.quality == quality:
                    label = self.parser._quality_label(streams, "").strip("（）")
                    options.append(BangumiDownloadOption(label, streams))
        if not options:
            raise DownloadException("本集没有可选的下载画质")
        return tuple(options)

    async def estimate_download(self, option: BangumiDownloadOption) -> int | None:
        sizes = await self._track_sizes(option.streams)
        return sum(sizes) if all(sizes) else None

    async def download(
        self, episode: BangumiEpisode, option: BangumiDownloadOption | None = None,
        *, danmaku: bool = False,
    ) -> ParseResult:
        """Prepare the confirmed quality, or use the configured automatic variants."""
        if option is not None:
            video = self._variant(episode, option.streams, {})
            async with self._download_slots:
                source = await video.get_path()
            label = "视频"
            if danmaku:
                timeline = await self.parser._get_video(avid=episode.aid, bvid=episode.bvid)
                path = await self.parser.danmaku.render(
                    timeline, episode.cid, source, self.max_size
                )
                video = VideoContent(
                    MediaSource.from_path(path),
                    duration=episode.duration,
                    title=episode.title,
                )
                label = "弹幕版视频"
            return self.parser.result(
                url=episode.url,
                send_groups=[
                    SendGroup(render_card=False),
                    SendGroup(contents=[video], label=f"{label}（{option.label}）"),
                ],
                send_video_directly=True,
                media_max_size=self.max_size,
            )
        async with self._download_slots:
            data = await self._authorized_playback(episode)
            sources: dict[tuple[str, ...], MediaSource] = {}
            high, high_content, size = await self._high_variant(episode, data, sources)
            high_only = (
                self.high_only_size > 0 and size >= self.high_only_size
                or self.high_only_duration > 0 and episode.duration >= self.high_only_duration
            )
            variants = [SendGroup(
                contents=[high_content], label=self.parser._quality_label(high, "高清版视频"),
            )]
            if not high_only and (low := self._lower_stream(data, high)):
                variants.append(SendGroup(
                    contents=[self._variant(episode, low, sources)],
                    label=self.parser._quality_label(low, "低清版视频"),
                ))

        return self.parser.result(
            url=episode.url,
            send_groups=[SendGroup(render_card=False), *variants],
            merge_video_messages=True,
            media_max_size=self.max_size,
        )

    async def _high_variant(
        self, episode: BangumiEpisode, data: dict,
        audio_sources: dict[tuple[str, ...], MediaSource],
    ) -> tuple["VideoStreams", VideoContent, int]:
        preferred = self.parser._select_streams(data, self.parser.video_quality)

        def candidates():
            yield preferred
            if preferred.quality is None:
                return
            available = {
                _number(row.get("id")) for row in _record(data.get("dash")).get("video") or []
                if isinstance(row, dict)
            }
            qualities = sorted(
                (quality for quality in VideoQuality
                 if quality.value in available and quality.value <= preferred.quality.value),
                key=lambda quality: quality.value,
                reverse=True,
            )
            for quality in qualities:
                for codec in self.parser.video_codecs:
                    with suppress(DownloadException):
                        stream = self.parser._select_streams(data, quality, codecs=[codec])
                        if stream.quality == quality:
                            yield stream

        tried: set[tuple[str, ...]] = set()
        for stream in candidates():
            if stream.video in tried:
                continue
            tried.add(stream.video)
            video = self._variant(episode, stream, audio_sources)
            try:
                path = await video.get_path()
            except SizeLimitException:
                continue
            return stream, video, path.stat().st_size
        raise DownloadLimitException("可用画质均超过番剧下载体积限制")

    async def _playback(self, episode: BangumiEpisode, cookies) -> dict:
        async with timeout(15):
            response = await self._get(
                "/pgc/player/web/playurl", episode.url, cookies=cookies,
                params={"ep_id": episode.id, "cid": episode.cid, "qn": 127, "fnval": 4048, "fourk": 1},
            )
        data = _record(response.get("result") or response.get("data"))
        streams = _record(data.get("video_info")) or data
        if response.get("code") != 0 or not streams:
            raise DownloadException("当前账号无法获取本集的完整播放地址")
        if any(_number(item.get(key)) for item in (data, streams) for key in ("is_preview", "drm_type")):
            raise DownloadException("B 站仅返回试看或受保护的播放流，无法下载完整剧集")
        if not streams.get("dash") and len(streams.get("durl") or []) != 1:
            raise DownloadException("B 站未返回可直接下载的完整剧集")
        return streams

    def _lower_stream(self, data: dict, high: "VideoStreams") -> "VideoStreams | None":
        limit = self.parser.video_low_quality
        if limit is None or high.quality is None:
            return None
        quality = max(
            (q for q in VideoQuality if q.value < high.quality.value and q.value <= limit.value),
            default=None, key=lambda q: q.value,
        )
        if quality is not None:
            with suppress(DownloadException):
                low = self.parser._select_streams(data, quality)
                if low.quality is not None and low.video != high.video:
                    return low
        return None

    def _variant(
        self, episode: BangumiEpisode, streams: "VideoStreams",
        audio_sources: dict[tuple[str, ...], MediaSource],
    ) -> VideoContent:
        if streams.audio and streams.audio not in audio_sources:
            audio_sources[streams.audio] = self.downloader.download(
                streams.audio[0], default_suffix=".m4a", backup_urls=streams.audio[1:],
            )
        quality = streams.quality.value if streams.quality is not None else "mp4"
        codec = streams.codec.name.lower() if streams.codec else "native"
        filename = f"bili-ep{episode.id}-{quality}-{codec}.mp4"
        output = self.parser.cfg.temp_dir / filename
        source = self.parser._variant_source(
            streams, output, audio_sources.get(streams.audio), downloader=self.downloader,
        )
        lock = self._output_locks.get(filename)
        if lock is None:
            lock = self._output_locks[filename] = Lock()

        async def load():
            async with lock:
                progress = current_download.get()
                if progress is not None:
                    await progress.wait()
                    progress.begin_variant(self.parser._quality_label(streams, "下载"))
                converted = output.with_name(f"{output.stem}_lc.mp4")
                if converted.is_file():
                    path = converted
                else:
                    if not output.is_file():
                        await self._check_track_sizes(streams)
                    path = await source.get_path()
                if path.stat().st_size > self.max_size:
                    path.unlink(missing_ok=True)
                    raise SizeLimitException
                if progress is not None:
                    progress.stage = "处理音视频"
                ready = path if path == converted else await transcode_video_audio_to_lc(path)
                if ready.stat().st_size > self.max_size:
                    ready.unlink(missing_ok=True)
                    raise SizeLimitException
                return ready

        return VideoContent(MediaSource(load), duration=episode.duration, title=episode.title)

    async def _track_sizes(self, streams: "VideoStreams") -> list[int]:
        async def size(url: str) -> int:
            headers = {**self.parser.headers, "Range": "bytes=0-0", "Accept-Encoding": "identity"}
            try:
                async with timeout(5), self.downloader.client.get(url, headers=headers) as response:
                    if response.status == 206:
                        matched = fullmatch(r"bytes 0-0/(\d+)", response.headers.get("Content-Range", ""))
                        if matched:
                            return int(matched[1])
                    if (
                        response.status == 200
                        and response.headers.get("Content-Encoding", "identity").lower() == "identity"
                    ):
                        return response.content_length or 0
            except (ClientError, TimeoutError):
                pass
            return 0

        return await gather(size(streams.video[0]), *(size(url) for url in streams.audio[:1]))

    async def _check_track_sizes(self, streams: "VideoStreams") -> None:
        sizes = await self._track_sizes(streams)
        # The final MP4 is checked again after merging and audio conversion.
        if sum(sizes) > self.max_size:
            raise SizeLimitException
