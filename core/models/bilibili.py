"""Shared data for Bilibili video cards and their copyable text."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, tzinfo
from typing import TYPE_CHECKING

from .media import MediaSource

if TYPE_CHECKING:
    from .result import ParseResult

CHAT_TEXT_LIMIT = 450


def _excerpt(text: str, limit: int = 420) -> str:
    """Only shorten the copyable chat preview. Keep original strings for the image."""
    text = text.strip()
    if len(text) <= limit:
        return text
    end = max(text.rfind(mark, limit // 2, limit) for mark in ("。", "！", "？", "\n", ". "))
    cutoff = end + 1 if end >= 0 else limit
    excerpt = text[:cutoff].rstrip()
    return excerpt + "…\n内容较长，请前往原视频查看全文。"


def _paragraphs(lines: list[str]) -> list[str]:
    """Keep links intact and pack short related lines into the same forward node."""
    parts = []
    current = ""
    for line in lines:
        if not line:
            continue
        if line.startswith("评论图片 ") and len(line) > CHAT_TEXT_LIMIT:
            line = "图片链接较长，请前往原视频查看评论图片。"
        if len(line) > CHAT_TEXT_LIMIT:
            line = _excerpt(line)
        if current and len(current) + len(line) + 1 > CHAT_TEXT_LIMIT:
            parts.append(current)
            current = ""
        current = f"{current}\n{line}" if current else line
    if current:
        parts.append(current)
    return parts


@dataclass(frozen=True, slots=True)
class BilibiliVideo:
    """Identify a part without keeping its signed URLs or preview assets alive."""

    bvid: str
    page_index: int
    cid: int
    duration: int


@dataclass(frozen=True, slots=True)
class BangumiEpisode:
    id: int
    number: str
    title: str
    cover: str
    badge: str
    aid: int
    cid: int
    bvid: str
    duration: int
    published: int | None
    requires_vip: bool

    @property
    def url(self) -> str:
        return f"https://www.bilibili.com/bangumi/play/ep{self.id}"

    @property
    def label(self) -> str:
        return f"第{self.number}话" if self.number.isdecimal() else self.number


@dataclass(frozen=True, slots=True)
class BangumiSelection:
    title: str
    episode: BangumiEpisode
    episodes: tuple[BangumiEpisode, ...]


@dataclass(slots=True)
class BangumiOverview:
    title: str
    poster: MediaSource | None
    audience: str
    release: str
    cast: str
    synopsis: str
    score: str
    rating_count: str
    season_titles: tuple[str, ...] = ()
    current_season: str = ""
    sections: tuple[str, ...] = ()
    extras: list[tuple[str, str, BilibiliImage]] = field(default_factory=list)

    def text_lines(self) -> list[str]:
        return list(filter(None, (
            self.title, self.audience, self.release,
            f"声优  {_excerpt(self.cast)}" if self.cast else "",
            f"简介  {_excerpt(self.synopsis)}" if self.synopsis else "",
            "  ".join(filter(None, (
                f"评分 {self.score} 分" if self.score else "", self.rating_count,
            ))),
        )))


@dataclass(slots=True)
class BilibiliImage:
    url: str
    source: MediaSource


@dataclass(slots=True)
class UploaderVideo:
    title: str
    bvid: str
    cover: BilibiliImage | None
    duration: str
    views: int
    danmaku: int


@dataclass(frozen=True, slots=True)
class DanmakuEntry:
    seconds: int
    text: str

    @property
    def time(self) -> str:
        hours, rest = divmod(self.seconds, 3600)
        minutes, seconds = divmod(rest, 60)
        prefix = f"{hours:02}:" if hours else ""
        return f"{prefix}{minutes:02}:{seconds:02}"


@dataclass(slots=True)
class BilibiliAvatarLayer:
    kind: str
    x: float
    y: float
    width: float
    height: float
    image: BilibiliImage | None = None
    badge: str = ""
    color: str = ""


@dataclass(slots=True)
class BilibiliComment:
    name: str
    message: str
    timestamp: int | None = None
    level: int = 0
    location: str = ""
    likes: int = 0
    reply_count: int = 0
    nickname_color: str = ""
    avatar: BilibiliImage | None = None
    avatar_layers: list[BilibiliAvatarLayer] = field(default_factory=list)
    pictures: list[BilibiliImage] = field(default_factory=list)
    emotes: dict[str, BilibiliImage] = field(default_factory=dict)
    card: BilibiliImage | None = None
    card_name: str = ""
    card_number: str = ""
    replies: list["BilibiliComment"] = field(default_factory=list)
    is_uploader: bool = False
    pinned: bool = False
    card_color: str = ""
    links: tuple[str, ...] = ()
    link_titles: dict[str, str] = field(default_factory=dict)
    search_links: tuple[str, ...] = ()

    @property
    def reply_hint(self) -> str:
        if self.reply_count > len(self.replies):
            return f"共 {self.reply_count} 条回复，请访问原视频查看"
        return ""

    def images(self):
        yield from (image for image in (self.avatar, self.card) if image is not None)
        yield from (layer.image for layer in self.avatar_layers if layer.image)
        yield from self.pictures
        yield from self.emotes.values()
        for reply in self.replies:
            yield from reply.images()

    def text_lines(self, zone: tzinfo, *, child: bool = False) -> list[str]:
        identity = [self.name]
        if self.is_uploader:
            identity.append("UP 主")
        if self.pinned:
            identity.append("置顶")
        if self.level:
            identity.append(f"LV{self.level}")
        if self.card_name:
            identity.append(" ".join(filter(None, (self.card_name, self.card_number))))
        if any(layer.badge or (layer.kind == "icon" and layer.image) for layer in self.avatar_layers):
            identity.append("大会员")
        details = "  ".join(filter(None, (
            format_bilibili_time(self.timestamp, zone),
            self.location,
            f"{self.likes:,} 赞",
        )))
        lines = ["  ".join(identity), _excerpt(self.message, 160 if child else 320)]
        lines.extend(f"评论图片 {picture.url}" for picture in self.pictures)
        lines.append(details)
        return lines


def format_bilibili_time(timestamp: int | None, zone: tzinfo, *, seconds: bool = True) -> str:
    pattern = "%Y-%m-%d %H:%M:%S" if seconds else "%Y-%m-%d %H:%M"
    return datetime.fromtimestamp(timestamp, zone).strftime(pattern) if timestamp else ""


@dataclass(slots=True)
class BilibiliDetails:
    bvid: str
    aid: int
    views: int
    danmaku: int
    likes: int
    coins: int
    favorites: int
    shares: int
    comment_count: int
    online: str = ""
    weekly: str = ""
    notice: str = ""
    tags: tuple[str, ...] = ()
    comments: list[BilibiliComment] = field(default_factory=list)
    cover: MediaSource | None = None
    stat_scope: str = ""
    bangumi_overview: BangumiOverview | None = None
    followers: int | None = None
    author_color: str = ""
    uploads: list[UploaderVideo] = field(default_factory=list)
    danmaku_list: list[DanmakuEntry] = field(default_factory=list)
    video: BilibiliVideo | None = None

    def metadata(self, timestamp: int | None, zone: tzinfo) -> list[str]:
        return [value for value in (
            self.weekly, self.stat_scope, f"{self.views:,} 播放", f"{self.danmaku:,} 弹幕",
            f"{self.online} 人在看" if self.online else "",
            format_bilibili_time(timestamp, zone), self.bvid,
            f"av{self.aid}" if self.aid else "", self.notice,
        ) if value]

    def text_sections(self, result: ParseResult, zone: tzinfo) -> list[tuple[str, str]]:
        """Return display names and bounded messages for one nested QQ chat record."""
        sections = []

        def add(label: str, *lines: str | None) -> None:
            for part in _paragraphs([line for line in lines if line]):
                sections.append((label, part))

        metadata = "  ".join(self.metadata(result.timestamp, zone))
        actions = (
            f"点赞 {self.likes:,}  投币 {self.coins:,}  "
            f"收藏 {self.favorites:,}  转发 {self.shares:,}  评论 {self.comment_count:,}"
        )
        add("解析文本", result.url, result.title, metadata, actions)
        if author := result.author:
            followers = f"粉丝 {self.followers:,}" if self.followers is not None else ""
            add("UP 主", author.name, followers, author.description)
        if self.bangumi_overview:
            add("番剧信息", *self.bangumi_overview.text_lines())
        else:
            add("视频简介", _excerpt(result.text.removeprefix("简介 ")))
            if self.tags:
                add("标签", "  ".join(self.tags))
        add("AI 总结", result.extra_info)
        for index, entry in enumerate(self.comments, 1):
            label = f"评论 {index}"
            add(label, *entry.text_lines(zone))
            replies = []
            for reply in entry.replies:
                lines = reply.text_lines(zone, child=True)
                lines[0] = f"↳ {lines[0]}"
                replies.extend(_paragraphs(lines))
            add(f"{label} 的回复", *replies, entry.reply_hint)
        if self.danmaku_list:
            add("弹幕选段", *(f"{row.time}  {row.text}" for row in self.danmaku_list))
        if self.uploads:
            add("UP 主的其他视频", *(f"{item.title}\nhttps://www.bilibili.com/video/{item.bvid}" for item in self.uploads))
        return sections
