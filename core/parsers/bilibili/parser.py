from asyncio import Lock, gather, timeout
from contextlib import suppress
from dataclasses import dataclass, replace
from pathlib import Path
from re import Match, fullmatch
from sys import platform as sys_platform
from typing import ClassVar
from urllib.parse import urlparse
from weakref import WeakValueDictionary

from aiohttp import ClientError
from bilibili_api import get_selected_client, request_settings, select_client
from bilibili_api.exceptions import ApiException
from bilibili_api.opus import Opus
from bilibili_api.video import MP4StreamDownloadURL, Video, VideoCodecs, VideoQuality
from msgspec import ValidationError, convert

from astrbot.api import logger

from ...config import PluginConfig
from ...constants import COMMON_HEADER
from ...downloaders import AiohttpDownloader
from ...exception import (
    DownloadException,
    DownloadLimitException,
    DurationLimitException,
    SizeLimitException,
)
from ...models import (
    Author,
    Content,
    GraphicsContent,
    ImageContent,
    MediaSource,
    ParseResult,
    Platform,
    SearchResult,
    SendGroup,
    VideoContent,
)
from ...models.bilibili import BilibiliVideo
from ...utils.transcode import transcode_video_audio_to_lc
from ..base import BaseParser, ParseException, handle
from .api import BilibiliApiClient
from .bangumi import Bangumi
from .common import VIDEO_BASE_URL, WEB_BASE_URL
from .danmaku import DanmakuRenderer
from .dynamic import DynamicData, DynamicInfo
from .login import BilibiliLogin
from .presentation import _number, _record, fetch_presentation
from .video import AIConclusion, PageInfo, VideoInfo

BLOCKED_PCDN_DOMAINS = (
    "mcdn.bilivideo.com",
    "mcdn.bilivideo.cn",
    "szbdyd.com",
    "mountaintoys.cn",
    "nexusedgeio.com",
    "ahdohpiechei.com",
)

_VIDEO_PAGE_QUERY = (
    r"/?(?:\?(?:[^&#\s<>\"'()\[\]，。；！？）】》」』]*&)*?"
    r"p=(?P<page_num>[0-9]{1,3})(?=$|[&#\s<>\"'()\[\]，。；！？）】》」』]))?"
)

_QUALITY_LABELS = {
    VideoQuality._360P: "360P 流畅",
    VideoQuality._480P: "480P 标清",
    VideoQuality._720P: "720P 高清",
    VideoQuality._1080P: "1080P 全高清",
    VideoQuality._1080P_PLUS: "1080P+ 增强版",
    VideoQuality._1080P_60: "1080P 60帧",
    VideoQuality._4K: "4K 超高清",
    VideoQuality._8K: "8K 超高清",
    VideoQuality.AI_REPAIR: "AI 修复",
}


@dataclass(frozen=True, slots=True)
class VideoStreams:
    video: tuple[str, ...]
    audio: tuple[str, ...] = ()
    quality: VideoQuality | None = None
    codec: VideoCodecs | None = None

    async def track_sizes(self, downloader: AiohttpDownloader) -> list[int]:
        async def size(url: str) -> int:
            headers = {**downloader.default_headers, "Range": "bytes=0-0", "Accept-Encoding": "identity"}
            try:
                async with timeout(5), downloader.client.get(url, headers=headers) as response:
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

        return await gather(size(self.video[0]), *(size(url) for url in self.audio[:1]))


@dataclass(frozen=True, slots=True)
class VideoDownloadOption:
    label: str
    streams: VideoStreams


def _is_pcdn_url(url: str) -> bool:
    if not url:
        return False
    try:
        host = (urlparse(url).hostname or "").lower()
        return any(host == d or host.endswith("." + d) for d in BLOCKED_PCDN_DOMAINS)
    except Exception:
        return False


def _stream_urls(stream, entries: list[dict], filter_pcdn: bool) -> tuple[str, ...]:
    urls = [stream.url, *(getattr(stream, "backup_url", None) or [])]
    for entry in entries:
        if stream.url in (
            entry.get("base_url"),
            entry.get("baseUrl"),
            entry.get("url"),
        ):
            urls.extend(entry.get("backup_url") or entry.get("backupUrl") or [])

    candidates: list[str] = []
    for url in urls:
        if not url:
            continue
        parts = urlparse(url)
        host = parts.hostname or ""
        if parts.scheme == "http" and (
            host == "bilivideo.com" or host.endswith(".bilivideo.com")
        ):
            url = parts._replace(scheme="https").geturl()
        if url not in candidates:
            candidates.append(url)
    if filter_pcdn:
        return tuple(url for url in candidates if not _is_pcdn_url(url)) or tuple(
            candidates
        )
    return tuple(candidates)


class BilibiliParser(BaseParser):
    """Bilibli 解析器"""

    platform: ClassVar[Platform] = Platform(name="bilibili", display_name="B站")

    def __init__(self, config: PluginConfig):
        super().__init__(config)
        if get_selected_client()[0] == "curl_cffi":
            # On Windows curl_cffi can miss reachable IPv4 records for Bilibili.
            if sys_platform == "win32":
                select_client("aiohttp")
            else:
                request_settings.set("impersonate", "chrome131")
        self.headers = COMMON_HEADER.copy()
        self.mycfg = config.parser.bilibili
        self.headers.update(
            {
                "Referer": f"{WEB_BASE_URL}/",
                "Origin": WEB_BASE_URL,
            }
        )

        self.video_quality = getattr(
            VideoQuality, str(self.mycfg.video_quality).upper(), VideoQuality._720P
        )
        self.video_low_quality = getattr(
            VideoQuality, str(getattr(self.mycfg, "video_low_quality", "")).upper(), None
        )
        self.video_codecs = [
            getattr(VideoCodecs, str(c).upper(), VideoCodecs.AVC)
            for c in (self.mycfg.video_codec_list or ["AVC"])
        ]
        self.login = BilibiliLogin(config)
        self.login_flow = self.login.run
        self.check_login = self.login.check
        self.api_client = BilibiliApiClient(
            lambda: self.session,
            self.login,
            self.headers,
            retry_times=config.network.download_retry_times,
        )
        self.downloader = AiohttpDownloader(
            config, headers=self.headers, proxy=self.proxy
        )
        self._resources.push_async_callback(self.downloader.close)
        self._request_locks: WeakValueDictionary[Path, Lock] = WeakValueDictionary()
        self.bangumi = Bangumi(self)
        self.danmaku = DanmakuRenderer(getattr(config.rules, "danmaku_concurrency", None) or 1)

    async def search(
        self, keyword: str, *, page: int = 1, count: int = 10
    ) -> list[SearchResult]:
        """Search Bilibili videos and return normalized parser results.

        Args:
            keyword: Search phrase.
            page: One-based result page.
            count: Maximum number of results.

        Returns:
            Search results that can be parsed by their video URLs.
        """
        return await self.api_client.search_videos(keyword, page=page, count=count)

    def search_thumbnail(self, result: SearchResult) -> ImageContent | None:
        if not result.thumbnail:
            return None
        headers = self.headers.copy()
        headers["Referer"] = "https://search.bilibili.com"
        return ImageContent(
            self.downloader.download(
                result.thumbnail, default_suffix=".jpg", headers=headers
            )
        )

    @handle("b23.tv", r"b23\.tv/[A-Za-z\d\._?%&+\-=/#]+")
    @handle("bili2233", r"bili2233\.cn/[A-Za-z\d\._?%&+\-=/#]+")
    async def _parse_short_link(self, searched: Match[str]):
        """解析短链"""
        url = f"https://{searched.group(0)}"
        return await self.parse_with_redirect(url, headers=self.headers)

    @handle("BV", r"^(?P<bvid>BV[0-9a-zA-Z]{10})(?:\s)?(?P<page_num>\d{1,3})?$")
    @handle(
        "/BV",
        r"bilibili\.com/(?:(?:video|[a-z]{2}(?:-[A-Za-z0-9]+)?)/)*"
        r"(?P<bvid>BV[0-9a-zA-Z]{10})" + _VIDEO_PAGE_QUERY,
    )
    async def _parse_bv(self, searched: Match[str]):
        """解析视频信息"""
        bvid = str(searched.group("bvid"))
        page_num = int(searched.group("page_num") or 1)

        return await self.parse_video(bvid=bvid, page_num=page_num)

    @handle("av", r"^av(?P<avid>\d{6,})(?:\s)?(?P<page_num>\d{1,3})?$")
    @handle(
        "/av",
        r"bilibili\.com/(?:(?:video|[a-z]{2}(?:-[A-Za-z0-9]+)?)/)*"
        r"av(?P<avid>\d{6,})" + _VIDEO_PAGE_QUERY,
    )
    async def _parse_av(self, searched: Match[str]):
        """解析视频信息"""
        avid = int(searched.group("avid"))
        page_num = int(searched.group("page_num") or 1)

        return await self.parse_video(avid=avid, page_num=page_num)

    @handle("/dynamic/", r"bilibili\.com/dynamic/(?P<dynamic_id>\d+)")
    @handle("t.bili", r"t\.bilibili\.com/(?P<dynamic_id>\d+)")
    async def _parse_dynamic(self, searched: Match[str]):
        """解析动态信息"""
        dynamic_id = int(searched.group("dynamic_id"))
        return await self.parse_dynamic(dynamic_id)

    @handle("live.bili", r"live\.bilibili\.com/(?P<room_id>\d+)")
    async def _parse_live(self, searched: Match[str]):
        """解析直播信息"""
        room_id = int(searched.group("room_id"))
        return await self.parse_live(room_id)

    @handle(
        "bilibili.com/bangumi/play/",
        r"(?<![\w.@/-])(?:https?://)?(?:www\.)?bilibili\.com/bangumi/play/(?P<kind>ep|ss)(?P<id>\d{1,20})(?![\w])",
    )
    async def _parse_bangumi(self, searched: Match[str]) -> ParseResult:
        """Render the selected episode using public season data."""
        kind, content_id = searched.group("kind", "id")
        return await self.bangumi.preview(kind, int(content_id))

    @handle("/favlist", r"favlist\?fid=(?P<fav_id>\d+)")
    async def _parse_favlist(self, searched: Match[str]):
        """解析收藏夹信息"""
        fav_id = int(searched.group("fav_id"))
        return await self.parse_favlist(fav_id)

    @handle("/read/", r"bilibili\.com/read/cv(?P<read_id>\d+)")
    async def _parse_read(self, searched: Match[str]):
        """解析专栏信息"""
        read_id = int(searched.group("read_id"))
        return await self.parse_read_with_opus(read_id)

    @handle("/opus/", r"bilibili\.com/opus/(?P<opus_id>\d+)")
    async def _parse_opus(self, searched: Match[str]):
        """解析图文动态信息"""
        opus_id = int(searched.group("opus_id"))
        return await self.parse_opus(opus_id)

    async def parse_video(
        self,
        *,
        bvid: str | None = None,
        avid: int | None = None,
        page_num: int = 1,
    ):
        """解析视频信息

        Args:
            bvid (str | None): bvid
            avid (int | None): avid
            page_num (int): 页码
        """

        video = await self._get_video(bvid=bvid, avid=avid)
        # 转换为 msgspec struct
        raw_video = await video.get_info()
        video_info = convert(raw_video, VideoInfo)
        # 获取简介
        description = video_info.desc.strip()
        text = f"简介 {description}" if description and description != "-" else ""
        # up
        author = Author(
            video_info.owner.name,
            avatar=self.downloader.download(
                video_info.owner.face, default_suffix=".jpg"
            )
            if video_info.owner.face
            else None,
        )
        # 处理分 p
        page_info = video_info.extract_info_with_page(page_num)

        url = f"{VIDEO_BASE_URL}/{video_info.bvid}"
        url += f"?p={page_info.index + 1}" if page_info.index > 0 else ""

        cover = (
            self.downloader.download(page_info.cover, default_suffix=".jpg")
            if page_info.cover
            else None
        )
        ai_summary, variants, (details, signature) = await gather(
            self._video_summary(video, page_info.index),
            self._video_variants(video, video_info.bvid, page_info, cover),
            fetch_presentation(video, video_info, raw_video, page_info.index, self.downloader),
        )
        author.description = signature

        dimensions = None
        if (dimension := page_info.dimension) is not None:
            width, height = dimension.width, dimension.height
            if width is not None and height is not None and min(width, height) > 0:
                dimensions = (width, height)
        if not variants:
            source = self._video_source(
                video, video_info.bvid, page_info.index, page_info.duration
            )
            variants = [
                ("", VideoContent(
                    source,
                    cover=cover,
                    duration=page_info.duration,
                    title=page_info.part_title or "",
                    dimensions=dimensions,
                ))
            ]

        return self.result(
            url=url,
            title=page_info.title,
            timestamp=page_info.timestamp,
            text=text,
            author=author,
            contents=[content for _, content in variants],
            send_groups=[
                SendGroup(forward=True, copy_card_text=True),
                *(
                    SendGroup(contents=[content], forward=False, label=label)
                    for label, content in variants
                ),
            ],
            extra={"info": ai_summary} if ai_summary else {},
            bilibili=details,
            merge_video_messages=bool(getattr(self.mycfg, "merge_video_messages", False)),
        )

    def _video_source(
        self,
        video: Video,
        bvid: str,
        index: int,
        duration: int,
        quality: VideoQuality | None = None,
    ) -> MediaSource:
        # Fetch signed playback URLs when the media is requested.
        async def download_video():
            if duration > self.cfg.max_duration:
                raise DurationLimitException
            variant = f"-{quality.value}" if quality else ""
            output_path = self.cfg.temp_dir / f"{bvid}-{index + 1}{variant}.mp4"
            converted = output_path.with_name(f"{output_path.stem}_lc.mp4")
            if converted.is_file():
                return converted
            if output_path.is_file():
                return output_path
            video_urls, audio_urls = await self.extract_download_urls(
                video=video, page_index=index, quality=quality
            )
            if not video_urls:
                raise DownloadException("未找到视频下载地址")
            v_url = video_urls[0]
            if not audio_urls:
                source.url = v_url
                return await self.downloader.download(
                    v_url,
                    file_name=output_path.name,
                    backup_urls=video_urls[1:],
                    parallel=True,
                )
            try:
                return await self.downloader.download_av_and_merge(
                    v_url,
                    audio_urls[0],
                    output_path=output_path,
                    video_backups=video_urls[1:],
                    audio_backups=audio_urls[1:],
                    parallel=True,
                )
            except DownloadLimitException:
                raise
            except DownloadException:
                logger.warning(
                    f"Bilibili DASH download failed for {bvid} part "
                    f"{index + 1}, trying HTML5 MP4"
                )
                playurl = await video.get_download_url(
                    page_index=index, html5=True
                )
                playurl = playurl.get("video_info") or playurl
                entries = playurl.get("durl") or []
                if len(entries) != 1 or not str(playurl.get("format", "")).startswith(
                    "mp4"
                ):
                    raise DownloadException("B站移动端未返回完整的 MP4 下载地址")
                mp4 = MP4StreamDownloadURL(url=entries[0].get("url") or "")
                candidates = _stream_urls(
                    mp4, entries, bool(getattr(self.mycfg, "block_pcdn", False))
                )
                if not candidates:
                    raise DownloadException("B站移动端未返回 MP4 下载地址")
                path = await self.downloader.download(
                    candidates[0],
                    file_name=output_path.name,
                    backup_urls=candidates[1:],
                    parallel=True,
                )
                source.url = candidates[0]
                return path

        source = MediaSource(download_video)
        return source

    async def chat_preview(self, result: ParseResult, part: BilibiliVideo) -> ParseResult:
        """Only the chat copy uses one deferred stream, regardless of configured API variants."""
        video = await self._get_video(bvid=part.bvid)
        preview = replace(
            result.video_contents[0],
            source=self._video_source(
                video, part.bvid, part.page_index, part.duration, VideoQuality._720P
            ),
            duration=part.duration,
        )
        return replace(
            result,
            contents=[preview],
            send_groups=[result.send_groups[0], SendGroup(contents=[preview])],
        )

    def quality_options(
        self, data: dict, maximum: VideoQuality,
    ) -> tuple[VideoDownloadOption, ...]:
        """List only streams returned for this account and supported codecs."""
        source = data.get("video_info") or data
        if not source.get("dash"):
            stream = self._select_streams(data, maximum)
            with suppress(ValueError):
                stream = replace(stream, quality=VideoQuality(_number(source.get("quality"))))
            return (VideoDownloadOption(_QUALITY_LABELS.get(stream.quality, "原始画质"), stream),)

        available = {
            _number(row.get("id")) for row in _record(source["dash"]).get("video") or []
            if isinstance(row, dict)
        }
        options = []
        for quality in sorted(VideoQuality, key=lambda value: value.value, reverse=True):
            if quality.value not in available or quality.value > maximum.value:
                continue
            with suppress(DownloadException):
                streams = self._select_streams(data, quality)
                # The detector can return a lower quality when a codec is unavailable.
                if streams.quality == quality:
                    label = _QUALITY_LABELS.get(quality, quality.name)
                    options.append(VideoDownloadOption(label, streams))
        if not options:
            raise DownloadException("当前没有可选的下载画质。")
        return tuple(options)

    async def video_options(
        self, part: BilibiliVideo, *, video: Video | None = None,
    ) -> tuple[VideoDownloadOption, ...]:
        if part.duration > self.cfg.max_duration:
            raise DurationLimitException
        if video is None:
            video = await self._get_video(bvid=part.bvid)
        data = await video.get_download_url(page_index=part.page_index)
        maximum = max(self.video_quality, VideoQuality._1080P, key=lambda q: q.value)
        return self.quality_options(data, maximum)

    async def download_options(
        self, part: BilibiliVideo, *, danmaku: bool,
    ) -> tuple[VideoDownloadOption, ...]:
        options = await self.video_options(part)
        if danmaku:
            return options
        hd = tuple(
            option for option in options
            if option.streams.quality and option.streams.quality.value > VideoQuality._720P.value
        )
        if not hd:
            raise DownloadException("本视频当前没有可用的更高清画质。")
        return hd

    async def estimate_download(self, option: VideoDownloadOption) -> int | None:
        sizes = await option.streams.track_sizes(self.downloader)
        return sum(sizes) if all(sizes) else None

    async def _download_selected(self, part: BilibiliVideo, streams: VideoStreams) -> Path:
        # A preview may have fallen back to a lower quality. Use a separate cache
        # for the exact user selection, shared by the plain and danmaku versions.
        quality = streams.quality.value if streams.quality else "mp4"
        codec = streams.codec.name.lower() if streams.codec else "native"
        output = self.cfg.temp_dir / f"{part.bvid}-{part.page_index + 1}-{part.cid}-{quality}-{codec}-selected.mp4"
        converted = output.with_name(f"{output.stem}_lc.mp4")
        lock = self._request_locks.setdefault(output, Lock())
        async with lock:
            if converted.is_file():
                path = converted
            else:
                source = self._variant_source(streams, output, None)
                path = await source.get_path()
                if path.stat().st_size > self.cfg.max_size:
                    raise SizeLimitException
                path = await transcode_video_audio_to_lc(path)
            if path.stat().st_size > self.cfg.max_size:
                raise SizeLimitException
            return path

    async def requested_video(
        self, part: BilibiliVideo, option: VideoDownloadOption, *, danmaku: bool,
    ) -> ParseResult:
        if part.duration > self.cfg.max_duration:
            raise DurationLimitException
        path = await self._download_selected(part, option.streams)
        if danmaku:
            video = await self._get_video(bvid=part.bvid)
            path = await self.danmaku.render(video, part.cid, path, self.cfg.max_size)
        label = "弹幕版视频" if danmaku else "视频"
        content = VideoContent(MediaSource.from_path(path), duration=part.duration)
        return self.result(
            send_groups=[
                SendGroup(render_card=False),
                SendGroup(contents=[content], label=f"{label}（{option.label}）"),
            ],
            send_video_directly=True,
        )

    @staticmethod
    async def _video_summary(video: Video, page_index: int) -> str:
        if video.credential.has_sessdata():
            with suppress(Exception):
                async with timeout(4):
                    cid = await video.get_cid(page_index)
                    conclusion = await video.get_ai_conclusion(cid)
                    return convert(conclusion, AIConclusion).summary
        return ""

    async def _video_variants(
        self, video: Video, bvid: str, page: PageInfo, cover: MediaSource | None
    ) -> list[tuple[str, VideoContent]]:
        low_limit = self.video_low_quality
        if low_limit is None or page.duration > self.cfg.max_duration:
            return []
        try:
            data = await video.get_download_url(page_index=page.index)
            high = self._select_streams(data, self.video_quality)
        except Exception:
            logger.warning("Bilibili quality selection failed for %s", bvid, exc_info=True)
            return []

        selected = [("高清版视频", high)]
        if high.quality is not None:
            lower_qualities = [
                q for q in VideoQuality
                if q.value < high.quality.value and q.value <= low_limit.value
            ]
            if lower_qualities:
                with suppress(DownloadException):
                    low = self._select_streams(
                        data, max(lower_qualities, key=lambda q: q.value)
                    )
                    if low.quality is not None and low.video != high.video:
                        selected.append(("低清版视频", low))

        variants: list[tuple[str, VideoContent]] = []
        audio_sources: dict[tuple[str, ...], MediaSource] = {}
        for label, streams in selected:
            if streams.audio and streams.audio not in audio_sources:
                audio_sources[streams.audio] = self.downloader.download(
                    streams.audio[0], default_suffix=".m4a", backup_urls=streams.audio[1:]
                )
            quality_id = streams.quality.value if streams.quality else "mp4"
            codec_id = streams.codec.name.lower() if streams.codec else "native"
            output = self.cfg.temp_dir / f"{bvid}-{page.index + 1}-{quality_id}-{codec_id}.mp4"
            source = self._variant_source(streams, output, audio_sources.get(streams.audio))
            if streams.quality:
                label = self._quality_label(streams, label)
            else:
                label = "视频"
            content = VideoContent(
                source, cover=cover, duration=page.duration, title=page.part_title or ""
            )
            variants.append((label, content))
        return variants

    @staticmethod
    def _quality_label(streams: VideoStreams, label: str) -> str:
        if streams.quality is None:
            return label
        quality = _QUALITY_LABELS.get(streams.quality, streams.quality.name)
        return f"{label}（{quality}）"

    def _variant_source(
        self, streams: VideoStreams, output: Path, audio: MediaSource | None,
        *, downloader: AiohttpDownloader | None = None,
    ) -> MediaSource:
        transfer = downloader or self.downloader
        async def download() -> Path:
            if output.is_file():
                return output
            if streams.audio:
                return await transfer.download_av_and_merge(
                    streams.video[0],
                    streams.audio[0],
                    output_path=output,
                    video_backups=streams.video[1:],
                    audio_backups=streams.audio[1:],
                    parallel=True,
                    audio_source=audio,
                )
            return await transfer.download(
                streams.video[0],
                file_name=output.name,
                backup_urls=streams.video[1:],
                parallel=True,
            )

        return MediaSource(download)

    async def parse_dynamic(self, dynamic_id: int) -> ParseResult:
        """Fetch a Bilibili dynamic post and resolve its content.

        Args:
            dynamic_id: Identifier of the dynamic post.

        Returns:
            The parsed dynamic post.
        """
        from bilibili_api.dynamic import Dynamic

        dynamic = Dynamic(dynamic_id, await self.login.credential)
        if await dynamic.is_article():
            result = await self._parse_opus_obj(dynamic.turn_to_opus())
            result.url = f"https://t.bilibili.com/{dynamic_id}"
            return result
        dynamic_info = convert(await dynamic.get_info(), DynamicData).item
        return await self._parse_dynamic_info(dynamic_info)

    async def _parse_dynamic_info(self, dynamic_info: DynamicInfo) -> ParseResult:
        """Resolve a dynamic post and any embedded original post.

        Args:
            dynamic_info: Details of the post to render.

        Returns:
            The post with lazy media and its original post, if available.
        """
        author = Author(
            dynamic_info.name,
            avatar=self.downloader.download(dynamic_info.avatar, default_suffix=".jpg")
            if dynamic_info.avatar
            else None,
        )

        contents: list[Content] = []
        extra = {}
        major = dynamic_info.modules.major
        if major and major.type == "MAJOR_TYPE_ARCHIVE" and major.archive:
            if bvid := major.archive.bvid:
                try:
                    video = await self.parse_video(bvid=bvid)
                    contents.extend(video.video_contents)
                    extra = video.extra
                except (ApiException, OSError, ValidationError, ParseException) as exc:
                    logger.warning(
                        f"Could not resolve video {bvid} in a dynamic post: {exc}"
                    )

        if not contents:
            for image in dynamic_info.images:
                width, height = image.width, image.height
                contents.append(
                    ImageContent(
                        self.downloader.download(image.url, default_suffix=".jpg"),
                        dimensions=(width, height)
                        if width and height and min(width, height) > 0
                        else None,
                    )
                )

        repost = None
        if (
            dynamic_info.type == "DYNAMIC_TYPE_FORWARD"
            and (original := dynamic_info.orig)
            and original.get("visible", True)
            and original.get("type") != "DYNAMIC_TYPE_NONE"
        ):
            repost = await self._parse_dynamic_info(convert(original, DynamicInfo))

        text = dynamic_info.text or ""
        send_groups = []
        if repost or (text and contents):
            media = contents + (repost.contents if repost else [])
            if media:
                send_groups.append(SendGroup(contents=media, render_card=True))

        return self.result(
            url=f"https://t.bilibili.com/{dynamic_info.id_str}",
            title=dynamic_info.title or "",
            text=text,
            timestamp=dynamic_info.timestamp,
            author=author,
            contents=contents,
            send_groups=send_groups,
            extra=extra,
            repost=repost,
        )

    async def parse_opus(self, opus_id: int):
        """解析图文动态信息

        Args:
            opus_id (int): 图文动态 id
        """
        opus = Opus(opus_id, await self.login.credential)
        return await self._parse_opus_obj(opus)

    async def parse_read_with_opus(self, read_id: int):
        """解析专栏信息, 使用 Opus 接口
        Args:
            read_id (int): 专栏 id
        """
        from bilibili_api.article import Article

        article = Article(read_id)
        return await self._parse_opus_obj(await article.turn_to_opus())

    async def _parse_opus_obj(self, bili_opus: Opus):
        """解析图文动态信息
        Args:
            opus_id (int): 图文动态 id
        Returns:
            ParseResult: 解析结果
        """
        from .opus import ImageNode, OpusItem, TextNode

        opus_info = await bili_opus.get_info()
        if not isinstance(opus_info, dict):
            raise ParseException("获取图文动态信息失败")
        # 转换为结构体
        opus_data = convert(opus_info, OpusItem)
        logger.debug(f"opus_data: {opus_data}")
        name, avatar_url = opus_data.name_avatar
        author = Author(
            name,
            avatar=self.downloader.download(avatar_url, default_suffix=".jpg")
            if avatar_url
            else None,
        )
        # 按顺序处理图文内容（参考 parse_read 的逻辑）
        contents: list[Content] = []
        current_text = ""
        for node in opus_data.gen_text_img():
            if isinstance(node, ImageNode):
                width, height = node.width, node.height
                dimensions = (
                    (width, height)
                    if width is not None
                    and height is not None
                    and min(width, height) > 0
                    else None
                )
                contents.append(
                    GraphicsContent(
                        self.downloader.download(node.url, default_suffix=".jpg"),
                        text=current_text.strip(),
                        alt=node.alt or "",
                        dimensions=dimensions,
                    )
                )
                current_text = ""
            elif isinstance(node, TextNode):
                current_text += node.text
        return self.result(
            title=opus_data.title or "",
            author=author,
            timestamp=opus_data.timestamp,
            contents=contents,
            text=current_text.strip(),
            # Keep text and images in their parsed order.
        )

    async def parse_live(self, room_id: int):
        """解析直播信息

        Args:
            room_id (int): 直播 id

        Returns:
            ParseResult: 解析结果
        """
        from bilibili_api.live import LiveRoom

        from .live import RoomData

        room = LiveRoom(room_display_id=room_id, credential=await self.login.credential)
        info_dict = await room.get_room_info()

        room_data = convert(info_dict, RoomData)
        contents: list[Content] = []
        # 下载封面
        if cover := room_data.cover:
            cover_task = self.downloader.download(cover, default_suffix=".jpg")
            contents.append(ImageContent(cover_task))

        # 下载关键帧
        if keyframe := room_data.keyframe:
            keyframe_task = self.downloader.download(keyframe, default_suffix=".jpg")
            contents.append(ImageContent(keyframe_task))

        author = Author(
            room_data.name,
            avatar=self.downloader.download(room_data.avatar, default_suffix=".jpg")
            if room_data.avatar
            else None,
        )

        url = f"{WEB_BASE_URL}/blackboard/live/live-activity-player.html?enterTheRoom=0&cid={room_id}"
        return self.result(
            url=url,
            title=room_data.title,
            text=room_data.detail,
            contents=contents,
            author=author,
        )

    async def parse_favlist(self, fav_id: int):
        """解析收藏夹信息

        Args:
            fav_id (int): 收藏夹 id

        Returns:
            list[GraphicsContent]: 图文内容列表
        """
        from bilibili_api.favorite_list import get_video_favorite_list_content

        from .favlist import FavData

        # 只会取一页，20 个
        fav_dict = await get_video_favorite_list_content(fav_id)

        if fav_dict["medias"] is None:
            raise ParseException("收藏夹内容为空, 或被风控")

        favdata = convert(fav_dict, FavData)

        return self.result(
            title=favdata.title,
            timestamp=favdata.timestamp,
            author=Author(
                favdata.info.upper.name,
                avatar=self.downloader.download(
                    favdata.info.upper.face, default_suffix=".jpg"
                )
                if favdata.info.upper.face
                else None,
            ),
            contents=[
                GraphicsContent(
                    self.downloader.download(fav.cover, default_suffix=".jpg"),
                    text=fav.desc,
                )
                for fav in favdata.medias
            ],
        )

    async def _get_video(
        self, *, bvid: str | None = None, avid: int | None = None
    ) -> Video:
        """解析视频信息

        Args:
            bvid (str | None): bvid
            avid (int | None): avid
        """
        if avid:
            return Video(aid=avid, credential=await self.login.credential)
        elif bvid:
            return Video(bvid=bvid, credential=await self.login.credential)
        else:
            raise ParseException("avid 和 bvid 至少指定一项")

    async def extract_download_urls(
        self,
        video: Video | None = None,
        *,
        bvid: str | None = None,
        avid: int | None = None,
        page_index: int = 0,
        quality: VideoQuality | None = None,
    ) -> tuple[tuple[str, ...], tuple[str, ...]]:
        """解析视频下载链接

        Args:
            bvid (str | None): bvid
            avid (int | None): avid
            page_index (int): 页索引 = 页码 - 1
        """

        if video is None:
            video = await self._get_video(bvid=bvid, avid=avid)

        download_url_data = await video.get_download_url(page_index=page_index)
        streams = self._select_streams(download_url_data, quality or self.video_quality)
        return streams.video, streams.audio

    def _select_streams(
        self, download_url_data: dict, quality: VideoQuality,
        *, codecs: list[VideoCodecs] | None = None,
    ) -> VideoStreams:
        from bilibili_api.video import (
            AudioStreamDownloadURL,
            VideoDownloadURLDataDetecter,
            VideoStreamDownloadURL,
        )

        source = download_url_data.get("video_info") or download_url_data
        dash = source.get("dash") or {}
        # Normalize hvc1 streams so bilibili-api can recognize them as HEV.
        for video_data in dash.get("video") or []:
            codec_name = video_data.get("codecs", "")
            if isinstance(codec_name, str) and codec_name.startswith("hvc1"):
                video_data["codecs"] = f"hev,{codec_name}"
        detecter = VideoDownloadURLDataDetecter(download_url_data)
        streams = detecter.detect_best_streams(
            video_max_quality=quality,
            codecs=self.video_codecs if codecs is None else codecs,
            no_dolby_video=True,
            no_hdr=True,
        )
        if not streams:
            raise DownloadException("未找到可下载的视频流（可能是所选编码无对应流）")
        video_stream = streams[0]
        filter_pcdn = bool(getattr(self.mycfg, "block_pcdn", False))
        if isinstance(video_stream, MP4StreamDownloadURL):
            urls = _stream_urls(video_stream, source.get("durl") or [], filter_pcdn)
            if not urls:
                raise DownloadException("未找到视频下载地址")
            return VideoStreams(urls)
        if not isinstance(video_stream, VideoStreamDownloadURL):
            raise DownloadException("未找到可下载的视频流")
        logger.debug(
            f"视频流质量: {video_stream.video_quality.name}, 编码: {video_stream.video_codecs}"
        )

        video_urls = _stream_urls(video_stream, dash.get("video") or [], filter_pcdn)
        if not video_urls:
            raise DownloadException("未找到视频下载地址")
        audio_stream = streams[1] if len(streams) > 1 else None
        if not isinstance(audio_stream, AudioStreamDownloadURL):
            return VideoStreams(
                video_urls, quality=video_stream.video_quality, codec=video_stream.video_codecs
            )
        logger.debug(f"音频流质量: {audio_stream.audio_quality.name}")
        audio_entries = list(dash.get("audio") or [])
        flac_audio = (dash.get("flac") or {}).get("audio")
        if flac_audio:
            audio_entries.append(flac_audio)
        audio_entries.extend((dash.get("dolby") or {}).get("audio") or [])
        return VideoStreams(
            video_urls,
            _stream_urls(audio_stream, audio_entries, filter_pcdn),
            video_stream.video_quality,
            video_stream.video_codecs,
        )
