"""Read bilidown arguments and resolve only the requested video or episode."""

import re
from dataclasses import dataclass
from urllib.parse import parse_qs, urlsplit

from bilibili_api.video import VideoQuality

from ...exception import ContentUnavailableError, ParseException
from ...models.bilibili import BangumiSelection, BilibiliVideo
from ...utils.redirect import resolve_redirect
from .parser import BilibiliParser, VideoDownloadOption
from .presentation import _number, _record


@dataclass(frozen=True, slots=True)
class DownloadTarget:
    kind: str
    value: str
    page: int | None = None


@dataclass(frozen=True, slots=True)
class DownloadArgs:
    target: DownloadTarget
    quality: VideoQuality = VideoQuality._720P
    danmaku: bool = False
    episode: int | None = None


@dataclass(frozen=True, slots=True)
class DownloadDetails:
    selection: BangumiSelection | BilibiliVideo
    title: str
    options: tuple[VideoDownloadOption, ...]


_QUALITY_NAMES = {
    "360p": VideoQuality._360P,
    "480p": VideoQuality._480P,
    "720p": VideoQuality._720P,
    "1080p": VideoQuality._1080P,
    "1080p+": VideoQuality._1080P_PLUS,
    "1080p60": VideoQuality._1080P_60,
    "4k": VideoQuality._4K,
    "8k": VideoQuality._8K,
    "ai": VideoQuality.AI_REPAIR,
}
_DEFAULTS = {"默认", "跳过", "-"}
_YES = {"是", "要", "有", "开", "开启", "弹幕", "带弹幕", "1", "yes", "y", "true", "on"}
_NO = {"否", "不要", "无", "关", "关闭", "无弹幕", "不带弹幕", "0", "no", "n", "false", "off"}
_ID = r"(?:BV[0-9a-zA-Z]{10}|(?:av|ep|ss|md)[0-9]{1,20})"
_BAD_TARGET = "请输入 AV、BV、ep、ss、md 号，或 B 站视频、番剧链接。"


def _episode_number(value: str) -> int:
    match = re.fullmatch(r"(?:第|[pP])?([0-9]{1,6})(?:集|话|[pP])?", value)
    if not match or int(match[1]) < 1:
        raise ParseException("集数或分 P 序号请填从 1 开始的整数。")
    return int(match[1])


def parse_target(value: str) -> DownloadTarget:
    value = value.strip().strip("<>《》")
    page = None
    if not re.fullmatch(_ID, value, re.I | re.ASCII):
        try:
            url = urlsplit(value if "://" in value else "https://" + value.lstrip("/"))
        except ValueError as exc:
            raise ParseException(_BAD_TARGET) from exc
        if url.scheme not in {"http", "https"}:
            raise ParseException(_BAD_TARGET)
        host = url.netloc.lower()
        if host in {"b23.tv", "bili2233.cn"} and url.path.strip("/"):
            return DownloadTarget("short", url._replace(scheme="https", fragment="").geturl())
        if host not in {"bilibili.com", "www.bilibili.com", "m.bilibili.com"}:
            raise ParseException(_BAD_TARGET)
        match = re.fullmatch(
            rf"/(?:[a-z]{{2}}(?:-[a-z0-9]+)?/)?(?:video/|bangumi/(?:play|media)/)?({_ID})/?",
            url.path, re.I | re.ASCII,
        )
        if not match:
            raise ParseException(_BAD_TARGET)
        value = match[1]
        query = parse_qs(url.query)
        if value[:2].lower() in {"av", "bv"} and "p" in query:
            page = _episode_number(query["p"][0])
    kind = value[:2].lower()
    if kind == "bv":
        return DownloadTarget(kind, "BV" + value[2:], page)
    if int(value[2:]) == 0:
        raise ParseException(_BAD_TARGET)
    return DownloadTarget(kind, value[2:], page)


def parse_download_args(values: list[str], *, guided: bool = False) -> DownloadArgs:
    # In the direct command an explicit toggle or episode marker can skip a field.
    if not guided and 1 < len(values) < 4:
        fields = values[1:]
        if fields[0].lower() in _YES | _NO:
            fields.insert(0, "默认")
        if len(fields) < 3 and re.fullmatch(r"(?:第[0-9]+[话集]|[pP][0-9]+|[0-9]+[话集])", fields[-1]):
            fields = fields[:-1] + ["默认"] * (3 - len(fields)) + fields[-1:]
        values = [values[0], *fields]
    if not 1 <= len(values) <= 4:
        raise ParseException("参数顺序为 ID 或链接、清晰度、是否压制弹幕、集数或分 P。")
    target = parse_target(values[0])
    quality, danmaku, episode = values[1:] + ["默认"] * (4 - len(values))
    if quality in _DEFAULTS:
        quality = "720p"
    quality = quality.lower().removesuffix("帧").removesuffix("fps")
    if quality.isdecimal():
        quality += "p"
    if quality not in _QUALITY_NAMES:
        raise ParseException("清晰度可填 360P、480P、720P、1080P、1080P+、1080P60、4K、8K 或 AI。")
    danmaku = danmaku.lower()
    if danmaku not in _YES | _NO | _DEFAULTS:
        raise ParseException("是否压制弹幕请填「是」或「否」，也可用 1 或 0。")
    number = None if episode in _DEFAULTS else _episode_number(episode)
    return DownloadArgs(target, _QUALITY_NAMES[quality], danmaku in _YES, number)


async def resolve_download(parser: BilibiliParser, args: DownloadArgs) -> DownloadDetails:
    target = args.target
    if target.kind == "short":
        url = await resolve_redirect(
            parser.session, target.value, headers=parser.headers, proxy=parser.proxy,
            retries=parser.cfg.network.download_retry_times,
        )
        target = parse_target(url)
        if target.kind == "short":
            raise ParseException("短链接未能定位到视频，请发送完整的 B 站链接。")
    if target.kind in {"ep", "ss", "md"}:
        selection = await parser.bangumi.select_episode(target.kind, int(target.value), args.episode)
        episode = selection.episode
        title = f"《{selection.title}》{episode.label} {episode.title}".strip()
        options = await parser.bangumi.download_options(episode)
        return DownloadDetails(selection, title, options)

    if target.kind == "av":
        video = await parser._get_video(avid=int(target.value))
    else:
        video = await parser._get_video(bvid=target.value)
    info = await video.get_info()
    pages = info.get("pages") or [info]
    number = args.episode or target.page or 1
    if number > len(pages):
        raise ParseException(f"该视频共 {len(pages)} 个分 P，请选择范围内的序号。")
    page = _record(pages[number - 1])
    cid = _number(page.get("cid"))
    bvid = info.get("bvid")
    if not cid or not bvid:
        raise ContentUnavailableError("B 站未返回该分 P 的播放信息。")
    part = BilibiliVideo(bvid, number - 1, cid, _number(page.get("duration") or info.get("duration")))
    title = str(info.get("title") or bvid)
    if len(pages) > 1 and page.get("part"):
        title += f"  {page['part']}"
    options = await parser.video_options(part, video=video)
    return DownloadDetails(part, title, options)
