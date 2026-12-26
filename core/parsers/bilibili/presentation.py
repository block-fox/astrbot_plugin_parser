"""Retrieve the public data displayed on Bilibili's video page."""

from asyncio import gather, timeout
from collections.abc import Awaitable
from html import unescape
from urllib.parse import urlsplit

from bilibili_api.comment import CommentResourceType, OrderType, get_comments_lazy
from bilibili_api.user import User
from bilibili_api.video import Video

from ...downloaders import AiohttpDownloader
from ...models.bilibili import (
    BilibiliAvatarLayer,
    BilibiliComment,
    BilibiliDetails,
    BilibiliImage,
    BilibiliVideo,
    DanmakuEntry,
    UploaderVideo,
)
from .video import VideoInfo


def _record(value) -> dict:
    return value if isinstance(value, dict) else {}


def _number(value) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


async def _optional(request: Awaitable) -> dict:
    try:
        async with timeout(4):
            return _record(await request)
    except Exception:
        return {}


def _asset(url, downloader: AiohttpDownloader, *, width: int = 0) -> BilibiliImage | None:
    if not isinstance(url, str) or not url:
        return None
    parts = urlsplit("https:" + url if url.startswith("//") else url)
    if parts.scheme not in {"https", "http"} or not (parts.hostname or "").endswith(".hdslb.com"):
        return None
    clean_url = parts._replace(scheme="https").geturl()
    if width and "@" not in parts.path and not parts.query:
        preview = f"{clean_url}@{width}w.webp"
        return BilibiliImage(clean_url, downloader.download(preview, backup_urls=(clean_url,)))
    return BilibiliImage(clean_url, downloader.download(clean_url, default_suffix=".png"))


def _avatar_layers(member: dict, downloader: AiohttpDownloader) -> list[BilibiliAvatarLayer]:
    item = _record(member.get("avatar_item"))
    canvas = _record(item.get("container_size"))
    layers = []
    for raw in _record(item.get("fallback_layers")).get("layers") or ():
        if not isinstance(raw, dict) or not raw.get("visible"):
            continue
        tags = _record(_record(raw.get("layer_config")).get("tags"))
        kind = next((key for key in ("AVATAR_LAYER", "PENDENT_LAYER", "ICON_LAYER") if key in tags), "")
        if not kind:
            continue
        spec = _record(raw.get("general_spec"))
        position = _record(spec.get("pos_spec"))
        size = _record(spec.get("size_spec"))
        resource = _record(raw.get("resource"))
        source = _record(_record(resource.get("res_image")).get("image_src"))
        source = source or _record(_record(resource.get("res_animation")).get("webp_src"))
        media = _asset(_record(source.get("remote")).get("url"), downloader, width=160)
        badge = {1: "big-vip", 2: "small-vip"}.get(_number(source.get("local")), "") if kind == "ICON_LAYER" else ""
        draw = _record(_record(resource.get("res_native_draw")).get("draw_src"))
        day = _record(_record(_record(draw.get("draw")).get("color_config")).get("day"))
        color = day.get("argb") or ""
        try:
            width = float(size["width"])
            height = float(size["height"])
            x = float(position["axis_x"]) - float(canvas["width"]) / 2
            y = float(position["axis_y"]) - float(canvas["height"]) / 2
            if position.get("coordinate_pos") == 2:
                x -= width / 2
                y -= height / 2
        except (KeyError, ValueError, TypeError):
            continue
        if 0 < width <= 2 and 0 < height <= 2 and abs(x) <= 2 and abs(y) <= 2:
            layers.append(BilibiliAvatarLayer(kind.split("_")[0].lower(), x, y, width, height, media, badge, color))
    if not layers:
        if pendant := _asset(_record(member.get("pendant")).get("image"), downloader, width=160):
            layers.append(BilibiliAvatarLayer("pendent", -.72, -.72, 1.44, 1.44, pendant))
        if badge := {1: "big-vip", 2: "small-vip"}.get(_number(_record(member.get("vip")).get("avatar_subscript"))):
            layers.append(BilibiliAvatarLayer("icon", .19, .19, .33, .33, badge=badge))
    return layers


def parse_comment(
    row: dict, downloader: AiohttpDownloader, *, child: bool = False, owner_id: int = 0,
) -> BilibiliComment:
    member = _record(row.get("member"))
    content = _record(row.get("content"))
    card = _record(_record(member.get("user_sailing")).get("cardbg"))
    card = card or _record(_record(member.get("user_sailing_v2")).get("cardbg"))
    fan = _record(card.get("fan"))
    number = " ".join(str(value) for value in (fan.get("num_prefix"), fan.get("num_desc")) if value) if fan.get("is_fan") else ""
    jump_url = _record(content.get("jump_url"))
    jump_titles = {}
    search_links = []
    for label, raw_info in jump_url.items():
        if not label or not isinstance(raw_info, dict):
            continue
        title = unescape(str(raw_info.get("title") or "")).strip()
        if title:
            jump_titles[label] = title
        if _record(raw_info.get("extra")).get("is_word_search"):
            search_links.append(label)
    location = str(_record(row.get("reply_control")).get("location") or "").strip()
    if location and not location.startswith("IP属地"):
        location = f"IP属地：{location}"
    return BilibiliComment(
        name=str(member.get("uname") or "B站用户"),
        message=str(content.get("message") or ""),
        timestamp=_number(row.get("ctime")) or None,
        level=_number(_record(member.get("level_info")).get("current_level")),
        location=location,
        likes=_number(row.get("like")),
        reply_count=_number(row.get("rcount")),
        nickname_color=str(_record(member.get("vip")).get("nickname_color") or ""),
        avatar=_asset(member.get("avatar"), downloader, width=160),
        avatar_layers=_avatar_layers(member, downloader),
        pictures=[
            image for raw in (content.get("pictures") or ())[:9]
            if (image := _asset(_record(raw).get("img_src"), downloader))
        ],
        emotes={
            label: image for label, raw in _record(content.get("emote")).items()
            if (image := _asset(_record(raw).get("url"), downloader, width=80))
        },
        card=_asset(card.get("image"), downloader),
        card_name=str(card.get("name") or ""),
        card_number=number,
        card_color=str(fan.get("color") or ""),
        links=tuple(label for label in jump_url if label),
        link_titles=jump_titles,
        search_links=tuple(search_links),
        is_uploader=bool(owner_id and owner_id == _number(member.get("mid") or row.get("mid"))),
        replies=[
            parse_comment(reply, downloader, child=True, owner_id=owner_id)
            for reply in (row.get("replies") or ())[:3] if isinstance(reply, dict)
        ] if not child else [],
    )


def hot_comments(data: dict, downloader: AiohttpDownloader, owner_id: int) -> list[BilibiliComment]:
    """The web client places the uploader's pinned comment above the hot list."""
    top = _record(data.get("top"))
    pinned = top if top.get("rpid") else _record(top.get("upper"))
    top_replies = data.get("top_replies")
    if not pinned and isinstance(top_replies, list) and top_replies:
        pinned = _record(top_replies[0])
    comments = []
    if pinned:
        item = parse_comment(pinned, downloader, owner_id=owner_id)
        item.pinned = True
        comments.append(item)
    for row in data.get("replies") or ():
        if not isinstance(row, dict) or (pinned.get("rpid") and row.get("rpid") == pinned["rpid"]):
            continue
        comments.append(parse_comment(row, downloader, owner_id=owner_id))
        if len(comments) == 3:
            break
    return comments


async def fetch_danmaku(video: Video, cid: int, duration: int, limit: int) -> list[DanmakuEntry]:
    """Sample at most three six-minute segments instead of loading an entire film."""
    if not cid:
        return []

    async def segment(index: int) -> list[DanmakuEntry]:
        try:
            async with timeout(4):
                rows = await video.get_danmakus(cid=cid, from_seg=index, to_seg=index)
            entries = []
            for row in rows:
                if row.mode not in (1, 2, 3, 4, 5, 6) or not row.text:
                    continue
                text = " ".join(row.text.split())
                if text:
                    entries.append(DanmakuEntry(max(0, _number(row.dm_time)), text))
            return entries
        except Exception:
            return []

    last = max(0, duration - 1) // 360
    batches = await gather(*(segment(index) for index in sorted({0, last // 2, last})))
    rows = sorted((row for batch in batches for row in batch), key=lambda row: row.seconds)
    seen = set()
    unique = []
    for row in rows:
        if row.text not in seen:
            seen.add(row.text)
            unique.append(row)
    if len(unique) <= limit:
        return unique
    return [unique[i * (len(unique) - 1) // (limit - 1)] for i in range(limit)]


def uploader_videos(rows, owner_id: int, details: BilibiliDetails, downloader: AiohttpDownloader) -> list[UploaderVideo]:
    videos = []
    seen = {details.bvid}
    for row in rows:
        if not isinstance(row, dict) or not row.get("title"):
            continue
        mid = _number(row.get("mid") or _record(row.get("owner")).get("mid"))
        bvid = str(row.get("bvid") or "")
        if not owner_id or mid != owner_id or not bvid or bvid in seen:
            continue
        if details.aid and _number(row.get("aid")) == details.aid:
            continue
        seen.add(bvid)
        stat = _record(row.get("stat"))
        picture = str(row.get("pic") or "")
        cover = _asset(picture, downloader, width=420)
        duration = row.get("length") or ""
        if not duration and row.get("duration"):
            minutes, seconds = divmod(_number(row["duration"]), 60)
            duration = f"{minutes:02}:{seconds:02}"
        videos.append(UploaderVideo(
            unescape(str(row["title"])), bvid, cover, str(duration),
            _number(row.get("play", stat.get("view"))), _number(row.get("video_review", stat.get("danmaku"))),
        ))
        if len(videos) == 3:
            break
    return videos


async def fetch_presentation(
    video: Video, info: VideoInfo, raw: dict, page_index: int, downloader: AiohttpDownloader
) -> tuple[BilibiliDetails, str]:
    details = BilibiliDetails(
        info.bvid, _number(raw.get("aid")), info.stat.view, info.stat.danmaku,
        info.stat.like, info.stat.coin, info.stat.favorite, info.stat.share, info.stat.reply,
    )
    pages = raw.get("pages") or ()
    page = _record(pages[page_index]) if 0 <= page_index < len(pages) else {}
    cid = _number(page.get("cid") or (raw.get("cid") if not page_index else 0))
    duration = _number(page.get("duration") or info.duration)
    details.video = BilibiliVideo(info.bvid, page_index, cid, duration)
    if not details.aid:
        return details, ""
    related, online, comments, details.danmaku_list, space = await gather(
        _optional(video.get_detail()),
        _optional(video.get_online(page_index=page_index)),
        _optional(get_comments_lazy(
            details.aid, CommentResourceType.VIDEO, order=OrderType.LIKE,
            credential=video.credential,
        )),
        fetch_danmaku(video, cid, duration, 9),
        _optional(User(info.owner.mid, credential=video.credential).get_videos(ps=10)),
    )
    profile = _record(related.get("Card"))
    card = _record(profile.get("card"))
    # The video owner is authoritative. A related card may describe a different account.
    description = ""
    if _number(card.get("mid")) == info.owner.mid:
        description = str(card.get("sign") or "").strip()
        if profile.get("follower") is not None:
            details.followers = _number(profile["follower"])
        details.author_color = str(_record(card.get("vip")).get("nickname_color") or "")
    uploads = _record(space.get("list")).get("vlist") or ()
    details.uploads = uploader_videos(uploads, info.owner.mid, details, downloader)
    if not details.uploads:
        details.uploads = uploader_videos(related.get("Related") or (), info.owner.mid, details, downloader)
    tags = related.get("Tags") or raw.get("tags") or ()
    details.tags = tuple(dict.fromkeys(
        str(tag["tag_name"]) for tag in tags if isinstance(tag, dict) and tag.get("tag_name")
    ))
    if _record(online.get("show_switch")).get("total") and online.get("total") is not None:
        details.online = str(online["total"])
    view = _record(related.get("View")) or raw
    for honor in _record(view.get("honor_reply")).get("honor") or ():
        if isinstance(honor, dict) and honor.get("type") == 2:
            details.weekly = str(honor.get("desc") or "")
            break
    for field in ("argue_info", "argue_msg", "video_argue"):
        warning = view.get(field)
        details.notice = str(_record(warning).get("argue_msg") or (warning if isinstance(warning, str) else ""))
        if details.notice:
            break
    details.comments = hot_comments(comments, downloader, info.owner.mid)
    return details, description
