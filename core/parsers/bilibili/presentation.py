"""Retrieve the public data displayed on Bilibili's video page."""

from asyncio import gather, timeout
from collections.abc import Awaitable
from urllib.parse import urlsplit

from bilibili_api.comment import CommentResourceType, OrderType, get_comments_lazy
from bilibili_api.video import Video

from ...downloaders import AiohttpDownloader
from ...models.bilibili import (
    BilibiliAvatarLayer, BilibiliComment, BilibiliDetails, BilibiliImage, RelatedVideo,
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


def _asset(url, downloader: AiohttpDownloader) -> BilibiliImage | None:
    if not isinstance(url, str) or not url:
        return None
    parts = urlsplit("https:" + url if url.startswith("//") else url)
    if parts.scheme not in {"https", "http"} or not (parts.hostname or "").endswith(".hdslb.com"):
        return None
    clean_url = parts._replace(scheme="https").geturl()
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
        media = _asset(_record(source.get("remote")).get("url"), downloader)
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
        if pendant := _asset(_record(member.get("pendant")).get("image"), downloader):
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
    return BilibiliComment(
        name=str(member.get("uname") or "B站用户"),
        message=str(content.get("message") or ""),
        timestamp=_number(row.get("ctime")) or None,
        level=_number(_record(member.get("level_info")).get("current_level")),
        location=str(_record(row.get("reply_control")).get("location") or ""),
        likes=_number(row.get("like")),
        reply_count=_number(row.get("rcount")),
        nickname_color=str(_record(member.get("vip")).get("nickname_color") or ""),
        avatar=_asset(member.get("avatar"), downloader),
        avatar_layers=_avatar_layers(member, downloader),
        pictures=[
            image for raw in (content.get("pictures") or ())[:9]
            if (image := _asset(_record(raw).get("img_src"), downloader))
        ],
        emotes={
            label: image for label, raw in _record(content.get("emote")).items()
            if (image := _asset(_record(raw).get("url"), downloader))
        },
        card=_asset(card.get("image"), downloader),
        card_name=str(card.get("name") or ""),
        card_number=number,
        card_color=str(fan.get("color") or ""),
        links=tuple(label for label in _record(content.get("jump_url")) if label),
        is_uploader=bool(owner_id and owner_id == _number(member.get("mid"))),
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


def related_videos(rows, downloader: AiohttpDownloader, *, series: bool = False) -> list[RelatedVideo]:
    videos = []
    for row in rows:
        if not isinstance(row, dict) or not row.get("title"):
            continue
        if series:
            latest = _record(row.get("new_ep"))
            picture = latest.get("cover") or row.get("cover")
            byline = latest.get("index_show") or row.get("subtitle")
        else:
            picture = row.get("pic")
            byline = _record(row.get("owner")).get("name")
        cover = _asset(str(picture or "") + "@282w_160h_1c.webp", downloader)
        if not cover:
            continue
        stat = _record(row.get("stat"))
        videos.append(RelatedVideo(
            str(row["title"]), str(byline or ""), cover,
            _number(row.get("duration")), _number(stat.get("view")), _number(stat.get("danmaku")),
        ))
        if len(videos) == 16:
            break
    return videos


async def fetch_presentation(
    video: Video, info: VideoInfo, raw: dict, page_index: int, downloader: AiohttpDownloader
) -> tuple[BilibiliDetails, str]:
    details = BilibiliDetails(
        info.bvid, _number(raw.get("aid")), info.stat.view, info.stat.danmaku,
        info.stat.like, info.stat.coin, info.stat.favorite, info.stat.share, info.stat.reply,
    )
    if not details.aid:
        return details, ""
    related, online, comments = await gather(
        _optional(video.get_detail()),
        _optional(video.get_online(page_index=page_index)),
        _optional(get_comments_lazy(
            details.aid, CommentResourceType.VIDEO, order=OrderType.LIKE,
            credential=video.credential,
        )),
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
    details.related = related_videos(related.get("Related") or (), downloader)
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
