"""Pillow layout for high-resolution Bilibili cards and comment galleries."""

import asyncio
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from uuid import uuid4

from PIL import Image, ImageDraw, ImageFont, ImageOps

from ..models import MediaSource, ParseResult
from ..models.bilibili import BangumiOverview, BilibiliComment, BilibiliDetails, BilibiliImage, format_bilibili_time

WIDTH = 2048
MARGIN = 54
RIGHT = WIDTH - MARGIN
MAIN = MARGIN + 1360
SIDE = MAIN + 44
PAGE_HEIGHT = 5200
INK = "#18191c"
GRAY = "#61666d"
MUTED = "#848a93"
LINE = "#e3e5e7"
SOFT = "#f4f5f7"
BLUE = "#008ac5"
PINK = "#fb7299"
LANCZOS = Image.Resampling.LANCZOS


def _count(value: int) -> str:
    for scale, unit in ((100_000_000, "亿"), (10_000, "万")):
        if value >= scale:
            return f"{value / scale:.1f}".removesuffix(".0") + unit
    return str(value)


def _color(value: str, default: str) -> str:
    return value if re.fullmatch(r"#[0-9a-fA-F]{6}", value) else default


@lru_cache(maxsize=20)
def _font(path: Path, size: int):
    return ImageFont.truetype(str(path), size, layout_engine=ImageFont.Layout.BASIC)


def _dimensions(path: Path) -> tuple[int, int] | None:
    try:
        with Image.open(path) as image:
            if image.getexif().get(274) in (5, 6, 7, 8):
                return image.height, image.width
            return image.size
    except (OSError, ValueError, Image.DecompressionBombError):
        return None


def _paste(canvas: Image.Image, path: Path, box: tuple[int, int, int, int],
           radius: int, fit: bool, tint: str, crop_alpha: bool, region: tuple | None) -> None:
    x, y, w, h = box
    try:
        with Image.open(path) as source:
            if not crop_alpha and region is None:
                source.draft("RGB", (w, h))
            ImageOps.exif_transpose(source, in_place=True)
            if region:
                image = source.resize((w, h), LANCZOS, box=region)
                canvas.paste(image, (x, y), image if image.mode == "RGBA" else None)
                return
            if crop_alpha:
                source = source.crop(source.getbbox())
            if fit:
                image = ImageOps.fit(source, (w, h), method=LANCZOS)
            else:
                image = ImageOps.contain(source, (w, h), method=LANCZOS)
    except (OSError, ValueError, Image.DecompressionBombError):
        return
    x += (w - image.width) // 2
    y += (h - image.height) // 2
    if image.mode not in ("RGB", "RGBA"):
        image = image.convert("RGBA")
    alpha = image.getchannel("A") if image.mode == "RGBA" else None
    if tint:
        image = Image.new("RGB", image.size, tint)
    if radius:
        mask = Image.new("L", image.size)
        ImageDraw.Draw(mask).rounded_rectangle((0, 0, image.width - 1, image.height - 1), radius, fill=255)
        if alpha is not None:
            mask.paste(alpha, mask=mask)
        alpha = mask
    canvas.paste(image, (x, y), alpha)


@dataclass
class _Page:
    """Keep only drawing commands until all line breaks and picture sizes are known."""

    height: int = 0
    commands: list[Callable[[Image.Image, ImageDraw.ImageDraw], None]] = field(default_factory=list)

    def paint(self) -> Image.Image:
        image = Image.new("RGB", (WIDTH, self.height), "white")
        draw = ImageDraw.Draw(image)
        for command in self.commands:
            command(image, draw)
        return image


class BilibiliCard:
    def __init__(self, config, paths: dict[MediaSource, Path | None]):
        self.font_path = config.font_path
        self.folder = config.resource_dir / "bilibili"
        self.zone = config.timezone
        self.paths = paths
        self.pages = [_Page()]
        self.y = MARGIN

    def room(self, height: int) -> None:
        if self.y + height + MARGIN > PAGE_HEIGHT:
            self.pages[-1].height = min(PAGE_HEIGHT, self.y + MARGIN)
            self.pages.append(_Page())
            self.y = MARGIN

    def path(self, item: BilibiliImage | MediaSource | None) -> Path | None:
        source = item.source if isinstance(item, BilibiliImage) else item
        return self.paths.get(source.origin) if source else None

    def label(self, x, y, text, size, color=INK, *, bold=False):
        font = _font(self.font_path, size)
        pos = (round(x), round(y + size / 2))
        self.pages[-1].commands.append(
            lambda _, draw: draw.text(pos, text, fill=color, font=font, anchor="lm")
        )

    def box(self, x, y, w, h, color, radius=0):
        rect = (x, y, x + w - 1, y + h - 1)
        self.pages[-1].commands.append(
            lambda _, draw: draw.rounded_rectangle(rect, radius=radius, fill=color)
        )

    def picture(self, path, x, y, w, h, *, radius=0, fit=False, tint="", crop_alpha=False, region=None):
        if not path:
            return
        box = round(x), round(y), max(1, round(w)), max(1, round(h))
        self.pages[-1].commands.append(
            lambda image, _: _paste(image, path, box, radius, fit, tint, crop_alpha, region)
        )

    def icon(self, name, x, y, size, tint=""):
        self.picture(self.folder / f"{name}.png", x, y, size, size, tint=tint)

    def width(self, text, size):
        return round(_font(self.font_path, size).getlength(text))

    def fit(self, text, size, width):
        text = " ".join(text.split())
        if self.width(text, size) <= width:
            return text
        lo, hi = 0, len(text)
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if self.width(text[:mid] + "…", size) <= width:
                lo = mid
            else:
                hi = mid - 1
        return text[:lo] + "…"

    def flow(self, text, left, right, size, color=INK, *, bold=False, start=None, emotes=None,
             links=(), link_titles=None, search_links=()):
        """Wrap rich text without splitting inline emotes or coloring unrelated text."""
        if not text:
            return
        line_height = size + 16
        x = start if start is not None else left
        emotes = emotes or {}
        link_titles = link_titles or {}
        tokens = sorted(set(links).union(emotes) - {""}, key=len, reverse=True)
        pattern = "(" + "|".join(map(re.escape, tokens)) + ")" if tokens else ""
        self.room(line_height)
        for index, line in enumerate(text.replace("\r", "").split("\n")):
            if index:
                self.y += line_height
                self.room(line_height)
                x = left
            for part in re.split(pattern, line) if pattern else [line]:
                if not part:
                    continue
                if path := self.path(emotes.get(part)):
                    if x + size + 10 > right:
                        self.y += line_height
                        self.room(line_height)
                        x = left
                    self.picture(path, x, self.y - 3, size + 7, size + 7)
                    x += size + 10
                    continue
                run = ""
                run_x = x
                shade = BLUE if part in links else color
                display = link_titles.get(part, part)
                for char in display:
                    advance = self.width(char, size)
                    if x + advance > right and x > left:
                        if run:
                            self.label(run_x, self.y, run, size, shade, bold=bold)
                        self.y += line_height
                        self.room(line_height)
                        run_x = x = left
                        run = ""
                    run += char
                    x += advance
                if run:
                    self.label(run_x, self.y, run, size, shade, bold=bold)
                if part in search_links:
                    icon_size = max(15, round(size * .57))
                    if x + icon_size + 4 > right and x > left:
                        self.y += line_height
                        self.room(line_height)
                        x = left
                    self.magnifier(x + 2, self.y + (size - icon_size) // 2, icon_size)
                    x += icon_size + 7
        self.y += line_height

    def magnifier(self, x, y, size):
        line_width = max(2, round(size / 8))
        circle = round(x), round(y), round(x + size * .65), round(y + size * .65)
        handle = (round(x + size * .54), round(y + size * .54),
                  round(x + size), round(y + size))
        self.pages[-1].commands.append(
            lambda _, draw: (
                draw.ellipse(circle, outline=BLUE, width=line_width),
                draw.line(handle, fill=BLUE, width=line_width),
            )
        )

    def top(self, result: ParseResult, info: BilibiliDetails, cover: MediaSource | None):
        author = result.author
        start = self.y
        self.flow(result.title, MARGIN, MAIN, 40, bold=True)
        self.y += 10
        x = MARGIN
        for value in info.metadata(result.timestamp, self.zone):
            weekly = value == info.weekly
            value = self.fit(value, 23, MAIN - MARGIN - 56)
            width = self.width(value, 23) + (52 if weekly else 0)
            if x + width > MAIN:
                x = MARGIN
                self.y += 42
            if weekly:
                self.box(x, self.y - 7, width, 40, "#fff6e6", 8)
                self.icon("weekly", x + 9, self.y - 1, 26)
            self.label(x + (41 if weekly else 0), self.y, value, 23, "#e78912" if weekly else GRAY)
            x += width + 26
        bottom = self.y + 58
        if author:
            self.y = start
            self.picture(self.path(author.avatar), SIDE, self.y, 92, 92, radius=46, fit=True)
            text_x = SIDE + 113
            name = self.fit(author.name, 29, RIGHT - text_x)
            self.label(text_x, self.y, name, 29, _color(info.author_color, INK), bold=True)
            self.y += 45
            if info.followers is not None:
                self.label(text_x, self.y, f"粉丝 {_count(info.followers)}", 23, GRAY)
                self.y += 36
            if author.description:
                self.label(text_x, self.y, self.fit(author.description, 22, RIGHT - text_x), 22, MUTED)
                self.y += 37
            bottom = max(bottom, self.y + 23, start + 122)
        self.y = bottom
        self.sidebar(result, info)
        sidebar_bottom = self.y
        self.y = bottom
        if path := self.path(cover):
            self.box(MARGIN, self.y, 1360, 765, "#101114", 12)
            self.picture(path, MARGIN, self.y, 1360, 765, radius=12)
            self.y += 782
        for i, (name, count) in enumerate((
            ("like", info.likes), ("coin", info.coins), ("favorite", info.favorites), ("share", info.shares),
        )):
            x = MARGIN + i * 203
            self.icon(name, x, self.y + 5, 50, GRAY)
            self.label(x + 64, self.y + 17, _count(count), 27, GRAY)
        self.y += 83
        self.box(MARGIN, self.y, MAIN - MARGIN, 2, LINE)
        self.y += 28
        if info.bangumi_overview:
            self.series(info.bangumi_overview)
        else:
            self.flow(result.text.removeprefix("简介 "), MARGIN, MAIN, 29)
            self.tags(info.tags)
        if result.extra_info:
            self.room(104)
            self.y += 18
            self.label(MARGIN, self.y, "AI 总结", 26, BLUE, bold=True)
            self.y += 45
            self.flow(result.extra_info, MARGIN, MAIN, 26, GRAY)
        if len(self.pages) == 1:
            self.y = max(self.y, sidebar_bottom)
        self.y += 24

    def tags(self, tags):
        if not tags:
            return
        x = MARGIN
        self.y += 14
        self.room(60)
        for tag in tags:
            tag = self.fit(tag, 24, MAIN - MARGIN - 48)
            width = self.width(tag, 24) + 44
            if x + width > MAIN:
                x = MARGIN
                self.y += 66
                self.room(60)
            self.box(x, self.y, width, 52, SOFT, 26)
            self.label(x + 22, self.y + 13, tag, 24, GRAY)
            x += width + 18
        self.y += 60

    def series(self, overview: BangumiOverview):
        start = self.y
        x = MARGIN
        if poster := self.path(overview.poster):
            self.picture(poster, x, self.y, 248, 332, radius=12, fit=True)
            x += 276
        self.flow(overview.title, x, MAIN, 34, bold=True)
        self.flow(overview.audience, x, MAIN, 24, GRAY)
        self.flow(overview.release, x, MAIN, 24, GRAY)
        if overview.score:
            self.label(x, self.y + 3, f"{overview.score} 分", 30, "#fa8e3c", bold=True)
            self.label(x + 130, self.y + 8, overview.rating_count, 23, GRAY)
            self.y += 52
        if overview.cast:
            self.flow("声优　" + overview.cast, x, MAIN, 24, GRAY)
        self.flow(overview.synopsis, x, MAIN, 27)
        if poster:
            self.y = max(self.y, start + 332)
        if overview.extras:
            self.room(292)
            self.y += 26
            self.label(MARGIN, self.y, self.fit("　".join(overview.sections), 24, MAIN - MARGIN), 24, GRAY)
            self.y += 46
            for index, (label, title, cover) in enumerate(overview.extras):
                x = MARGIN + index * 275
                self.picture(self.path(cover), x, self.y, 256, 144, radius=9, fit=True)
                self.label(x, self.y + 158, self.fit(f"{label}  {title}", 22, 256), 22, GRAY)
            self.y += 202

    def sidebar(self, result: ParseResult, info: BilibiliDetails):
        width = RIGHT - SIDE
        self.box(SIDE, self.y, width, 72, SOFT, 12)
        self.label(SIDE + 24, self.y + 20, "弹幕列表", 29, bold=True)
        count = _count(info.danmaku) + " 条"
        self.label(RIGHT - 24 - self.width(count, 23), self.y + 24, count, 23, GRAY)
        self.y += 94
        if info.danmaku_list:
            self.label(SIDE + 16, self.y, "时间", 22, MUTED)
            self.label(SIDE + 124, self.y, "弹幕内容", 22, MUTED)
            self.y += 43
            for row in info.danmaku_list:
                self.label(SIDE + 16, self.y, row.time, 22, MUTED)
                self.label(SIDE + 124, self.y, self.fit(row.text, 24, width - 134), 24, GRAY)
                self.y += 48
        else:
            self.label(SIDE + 16, self.y, "暂未获取到弹幕" if info.danmaku else "暂无弹幕", 24, MUTED)
            self.y += 50
        if result.bangumi:
            self.episodes(result.bangumi, info.bangumi_overview)
        elif info.uploads:
            self.y += 16
            self.box(SIDE, self.y, width, 2, LINE)
            self.label(SIDE, self.y + 26, "UP 主的其他视频", 29, bold=True)
            self.y += 81
            for video in info.uploads:
                x = SIDE + 222
                self.box(SIDE, self.y, 202, 114, SOFT, 10)
                self.picture(self.path(video.cover), SIDE, self.y, 202, 114, radius=10, fit=True)
                if video.duration:
                    length = self.width(video.duration, 18) + 16
                    self.box(SIDE + 194 - length, self.y + 78, length, 29, "#24252a", 5)
                    self.label(SIDE + 202 - length, self.y + 83, video.duration, 18, "white")
                first = self.fit(video.title, 25, RIGHT - x)
                if first != video.title and first.endswith("…"):
                    self.label(x, self.y + 2, first[:-1], 25)
                    self.label(x, self.y + 38, self.fit(video.title[len(first)-1:], 25, RIGHT - x), 25)
                else:
                    self.label(x, self.y + 2, first, 25)
                meta = f"{_count(video.views)} 播放   {_count(video.danmaku)} 弹幕"
                self.label(x, self.y + 84, self.fit(meta, 21, RIGHT - x), 21, MUTED)
                self.y += 140

    def episodes(self, selection, overview):
        episodes = selection.episodes
        current = selection.episode.id
        self.y += 18
        self.label(SIDE, self.y, "选集", 29, bold=True)
        self.label(SIDE + 84, self.y + 4, f"共 {len(episodes)} 话", 22, GRAY)
        self.y += 54
        if overview and len(overview.season_titles) > 1:
            x = SIDE
            for title in overview.season_titles:
                title_width = self.width(title, 23)
                if x > SIDE and x + title_width > RIGHT:
                    self.y += 38
                    x = SIDE
                color = BLUE if title == overview.current_season else GRAY
                self.label(x, self.y, self.fit(title, 23, RIGHT - x), 23, color)
                x += title_width + 24
            self.y += 46
        index = next((i for i, ep in enumerate(episodes) if ep.id == current), 0)
        first = max(0, min(index // 5 - 2, (len(episodes) - 1) // 5 - 5)) * 5
        for i, ep in enumerate(episodes[first:first + 30]):
            x = SIDE + i % 5 * 109
            if i and not i % 5:
                self.y += 85
            active = ep.id == current
            self.box(x, self.y, 96, 72, "#dff6fd" if active else SOFT, 10)
            label = self.fit(ep.number or ep.title, 25, 86)
            self.label(x + (96 - self.width(label, 25)) // 2, self.y + (34 if ep.badge else 23), label, 25, BLUE if active else INK)
            if ep.badge:
                badge = self.fit(ep.badge, 16, 84)
                self.label(x + (96 - self.width(badge, 16)) // 2, self.y + 5, badge, 16, PINK)
        self.y += 90

    def avatar(self, entry: BilibiliComment, x: int, size: int):
        avatar = self.path(entry.avatar)
        if not any(layer.kind == "avatar" for layer in entry.avatar_layers):
            self.picture(avatar, x, self.y, size, size, radius=size // 2, fit=True)
        for layer in entry.avatar_layers:
            px = x + (layer.x + .5) * size
            py = self.y + (layer.y + .5) * size
            w, h = layer.width * size, layer.height * size
            path = self.path(layer.image)
            if layer.kind == "avatar":
                self.picture(path or avatar, px, py, w, h, radius=round(w / 2), fit=True)
            elif layer.badge:
                self.icon(layer.badge, px, py, w)
            elif path:
                self.picture(path, px, py, w, h)
            elif re.fullmatch(r"#[\da-fA-F]{8}", layer.color):
                self.box(round(px), round(py), round(w), round(h), "#" + layer.color[-6:], round(w / 2))

    def gallery(self, pictures, left, name):
        images = []
        for picture in pictures:
            path = self.path(picture)
            if path and (size := _dimensions(path)):
                images.append((path, size))
        # Give tall screenshots their own rows and split them at full reading width.
        columns = 2 if len(images) > 1 and all(h <= 2.5 * w for _, (w, h) in images) else 1
        gap = 20
        available = (RIGHT - left - (columns - 1) * gap) // columns
        for i in range(0, len(images), columns):
            row = []
            for path, (w, h) in images[i:i + columns]:
                # Preserve the original aspect ratio, especially for phone screenshots.
                scale = min(available / w, max(1, 720 / max(w, h)))
                if h * scale > 3000:
                    self.tall_picture(path, w, h, left, name)
                    continue
                row.append((path, max(1, round(w * scale)), max(1, round(h * scale))))
            if not row:
                continue
            height = max(h for _, _, h in row)
            if self.y + height + 146 > PAGE_HEIGHT - MARGIN:
                self.room(height + 146)
                self.label(left, self.y, self.fit(name + " 的评论配图", 25, RIGHT - left), 25, GRAY)
                self.y += 48
            x = left
            for path, w, h in row:
                self.picture(path, x, self.y, w, h, radius=10)
                x += w + gap
            self.y += height + gap

    def tall_picture(self, path: Path, width: int, height: int, left: int, name: str):
        target = min(width, RIGHT - left, 1080)
        top = 0
        while top < height:
            if PAGE_HEIGHT - self.y - MARGIN < 800:
                self.room(800)
                self.label(left, self.y, self.fit(name + " 的评论配图", 25, RIGHT - left), 25, GRAY)
                self.y += 48
            space = PAGE_HEIGHT - self.y - MARGIN - 146
            stop = min(height, top + int(space * width / target))
            rows = max(1, round((stop - top) * target / width))
            self.picture(path, left, self.y, target, rows, region=(0, top, width, stop))
            self.y += rows + 20
            top = stop

    def comment(self, entry: BilibiliComment, *, child=False):
        self.room(240)
        x, left, size = (MARGIN + 126, MARGIN + 204, 52) if child else (MARGIN + 12, MARGIN + 126, 86)
        self.avatar(entry, x, size)
        name = self.fit(entry.name, 26, 720)
        name_color = _color(entry.nickname_color, GRAY)
        self.label(left, self.y + 9, name, 26, name_color, bold=True)
        cursor = left + self.width(name, 26) + 12
        self.icon(f"level_{entry.level}", cursor, self.y - 8, 60)
        cursor += 56
        if entry.is_uploader:
            cursor += 6
            self.box(cursor, self.y + 10, 36, 23, PINK, 4)
            self.label(cursor + (36 - self.width("UP", 21)) // 2, self.y + 11, "UP", 21, "white")
            cursor += 36
        if not child and (card := self.path(entry.card)):
            self.picture(card, RIGHT - 220, self.y - 15, 78, 72, crop_alpha=True)
            if entry.card_number:
                self.label(RIGHT - 130, self.y + 8, self.fit(entry.card_number, 20, 130), 20, _color(entry.card_color, MUTED))
        self.y += 8 if child else 57
        start = cursor + 22 if child else left
        if entry.pinned:
            # The outlined badge occupies only the first line of the comment body.
            self.box(start, self.y - 3, 64, 38, PINK, 5)
            self.box(start + 2, self.y - 1, 60, 34, "white", 3)
            self.label(start + 8, self.y + 4, "置顶", 24, PINK)
            start += 74
        self.flow(entry.message, left, RIGHT, 28 if child else 31, start=start,
                  links=entry.links, link_titles=entry.link_titles, search_links=entry.search_links,
                  emotes=entry.emotes)
        if (child or entry.pinned) and not entry.message:
            self.y += 54
        self.y += 8
        self.gallery(entry.pictures, left, entry.name)
        self.room(62)
        like_x = left
        time = format_bilibili_time(entry.timestamp, self.zone, seconds=False)
        for value in (time, entry.location):
            if value:
                self.label(like_x, self.y + 4, value, 23, MUTED)
                like_x += self.width(value, 23) + 30
        self.icon("comment-like", like_x, self.y, 32, MUTED)
        self.label(like_x + 42, self.y + 4, _count(entry.likes), 23, MUTED)
        self.y += 62
        for reply in entry.replies:
            self.comment(reply, child=True)
        if entry.reply_hint:
            self.room(44)
            self.label(left, self.y, entry.reply_hint, 23, GRAY)
            self.y += 44
        if not child:
            self.box(left, self.y, RIGHT - left, 2, LINE)
            self.y += 42

    def layout(self, result: ParseResult, info: BilibiliDetails, cover):
        self.top(result, info, cover)
        self.room(370)
        self.box(MARGIN, self.y, RIGHT - MARGIN, 2, LINE)
        self.y += 40
        self.label(MARGIN, self.y, "评论", 37, bold=True)
        total = f"{info.comment_count:,}"
        self.label(MARGIN + 95, self.y + 8, total, 25, MUTED)
        if info.comments:
            self.label(MARGIN + 145 + self.width(total, 25), self.y + 7, "最热", 26, GRAY)
        self.y += 82
        for entry in info.comments:
            self.comment(entry)
        self.pages[-1].height = self.y + 12
        return self.pages


async def _load_paths(result, info, cover, load_media):
    sources = [cover, result.author.avatar if result.author else None]
    if overview := info.bangumi_overview:
        sources.append(overview.poster)
        sources.extend(item.source for _, _, item in overview.extras)
    for comment in info.comments:
        sources.extend(image.source for image in comment.images())
    sources.extend(video.cover.source for video in info.uploads if video.cover)
    origins = dict.fromkeys(source.origin for source in sources if source)
    # Avatars and emotes frequently occur in several layers and replies.
    unique = {origin.url or origin: origin for origin in origins}

    async def load(source):
        try:
            async with asyncio.timeout(5):
                return await load_media(result, source)
        except Exception:
            return None

    loaded = await asyncio.gather(*(load(source) for source in unique.values()))
    paths = dict(zip(unique, loaded, strict=True))
    return {origin: paths[origin.url or origin] for origin in origins}


async def _layout(result, details, config, load_media):
    cover = details.cover or (result.video_contents[0].cover if result.video_contents else None)
    paths = await _load_paths(result, details, cover, load_media)
    card = BilibiliCard(config, paths)
    return await asyncio.to_thread(card.layout, result, details, cover)


async def render_bilibili_card(result, details, config, load_media) -> Image.Image:
    """Single-image API used when embedding a card inside a repost."""
    pages = await _layout(result, details, config, load_media)
    return await asyncio.to_thread(pages[0].paint)


def _save_pages(pages: list[_Page], folder: Path) -> list[Path]:
    paths = []
    try:
        for page in pages:
            path = folder / f"card_{uuid4().hex}.png"
            paths.append(path)
            with page.paint() as image:
                image.save(path, format="PNG", compress_level=4)
        return paths
    except Exception:
        for path in paths:
            path.unlink(missing_ok=True)
        raise


async def render_bilibili_pages(result, config, load_media) -> list[Path]:
    pages = await _layout(result, result.bilibili, config, load_media)
    return await asyncio.to_thread(_save_pages, pages, config.temp_dir)
