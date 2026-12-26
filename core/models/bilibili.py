"""Shared data for Bilibili video cards and their copyable text."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, tzinfo

from .media import MediaSource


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
            f"声优  {self.cast}" if self.cast else "",
            f"简介  {self.synopsis}" if self.synopsis else "",
            " · ".join(filter(None, (
                f"评分 {self.score} 分" if self.score else "", self.rating_count,
            ))),
        )))


@dataclass(slots=True)
class BilibiliImage:
    url: str
    source: MediaSource


@dataclass(slots=True)
class RelatedVideo:
    title: str
    author: str
    cover: BilibiliImage
    duration: int
    views: int
    danmaku: int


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

    def text_lines(self, zone: tzinfo) -> list[str]:
        identity = [self.name]
        if self.level:
            identity.append(f"LV{self.level}")
        if self.card_name:
            identity.append(" ".join(filter(None, (self.card_name, self.card_number))))
        if any(layer.badge or (layer.kind == "icon" and layer.image) for layer in self.avatar_layers):
            identity.append("大会员")
        details = " · ".join(filter(None, (
            format_bilibili_time(self.timestamp, zone),
            self.location,
            f"{self.likes:,} 赞",
        )))
        lines = [" · ".join(identity), self.message]
        lines.extend(f"评论图片 {picture.url}" for picture in self.pictures)
        lines.append(details)
        for reply in self.replies:
            lines.extend(f"  {line}" for line in reply.text_lines(zone))
        if self.reply_hint:
            lines.append(self.reply_hint)
        return lines


def format_bilibili_time(timestamp: int | None, zone: tzinfo) -> str:
    return datetime.fromtimestamp(timestamp, zone).strftime("%Y-%m-%d %H:%M:%S") if timestamp else ""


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
    related: list[RelatedVideo] = field(default_factory=list)

    def metadata(self, timestamp: int | None, zone: tzinfo) -> list[str]:
        return [value for value in (
            self.weekly, self.stat_scope, f"{self.views:,} 播放", f"{self.danmaku:,} 弹幕",
            f"{self.online} 人在看" if self.online else "",
            format_bilibili_time(timestamp, zone), self.bvid,
            f"av{self.aid}" if self.aid else "", self.notice,
        ) if value]

    def text_sections(self, timestamp: int | None, zone: tzinfo) -> tuple[str, str, str, str]:
        metadata = " · ".join(self.metadata(timestamp, zone))
        actions = (
            f"点赞 {self.likes:,} · 投币 {self.coins:,} · "
            f"收藏 {self.favorites:,} · 转发 {self.shares:,}"
        )
        tags = "标签 " + " · ".join(self.tags) if self.tags else ""
        comments = "\n\n".join([
            f"评论 {self.comment_count:,}" + (" · 最热" if self.comments else ""),
            *("\n".join(comment.text_lines(zone)) for comment in self.comments),
        ])
        return metadata, actions, tags, comments
