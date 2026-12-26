"""Load Bilibili card media and provide a Pillow fallback for browserless hosts."""

import asyncio
import re
from functools import lru_cache
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont, ImageOps

from astrbot.api import logger

from ..models.bilibili import BangumiOverview, BilibiliComment, BilibiliImage, format_bilibili_time
from .bilibili_web import render_web_card


_BROWSER_SLOTS = asyncio.Semaphore(2)
WIDTH = 1060
LEFT = 30
RIGHT = WIDTH - LEFT
INK = "#18191c"
MUTED = "#6d7480"
GRAY = "#e3e5e7"
ORANGE = "#ffb027"


@lru_cache(maxsize=32)
def _icon(folder: Path, name: str) -> Image.Image | None:
    try:
        with Image.open(folder / f"{name}.png") as image:
            icon = image.convert("RGBA")
            return icon.crop(icon.getbbox())
    except OSError:
        return None


def _image(path: Path | None) -> Image.Image | None:
    if path is None:
        return None
    try:
        with Image.open(path) as image:
            return image.convert("RGBA")
    except (OSError, ValueError):
        return None


class BilibiliCard:
    def __init__(self, font_path: Path, folder: Path, paths: dict):
        self.fonts = {size: ImageFont.truetype(str(font_path), size)
                      for size in (13, 14, 15, 16, 17, 18, 22, 31)}
        self.folder = folder
        self.paths = paths
        self.image = Image.new("RGB", (WIDTH, 1500), "white")
        self.draw = ImageDraw.Draw(self.image)
        self.y = 28

    def reserve(self, bottom: int) -> None:
        if bottom > self.image.height:
            expanded = Image.new("RGB", (WIDTH, bottom + 512), "white")
            expanded.paste(self.image)
            self.image = expanded
            self.draw = ImageDraw.Draw(expanded)

    def label(self, x: int, y: int, text: str, size: int, color: str = INK, *, bold=False):
        self.reserve(y + size + 8)
        self.draw.text((x, y), text, font=self.fonts[size], fill=color, anchor="lt",
                       stroke_width=int(bold), stroke_fill=color)

    def width(self, text: str, size: int) -> int:
        return round(self.fonts[size].getlength(text))

    def fit_text(self, text: str, size: int, width: int) -> str:
        single = " ".join(text.split())
        if self.width(single, size) <= width:
            return single
        while self.width(single + "…", size) > width:
            single = single[:-1]
        return single + "…"

    def paragraph(self, text: str, x: int, y: int, size: int, *, color=INK, emotes=None, max_width=None) -> int:
        right = x + max_width if max_width is not None else RIGHT
        line_height = size + 9
        left = x
        emotes = emotes or {}
        for line_index, line in enumerate(text.split("\n")):
            if line_index:
                y += line_height
                x = left
            for part in re.split(r"(\[[^\[\]\n]+\])", line):
                emoji = self.media(emotes.get(part))
                if emoji is not None:
                    if x + size > right:
                        x, y = left, y + line_height
                    self.paste(emoji, x, y, size + 1, size + 1)
                    x += size + 4
                    continue
                run, run_x = "", x
                for character in part:
                    advance = self.width(character, size)
                    if x + advance > right and x > left:
                        self.label(run_x, y, run, size, color)
                        x, y = left, y + line_height
                        run, run_x = "", x
                    run += character
                    x += advance
                if run:
                    self.label(run_x, y, run, size, color)
        return y + line_height

    def media(self, attachment: BilibiliImage | None):
        return _image(self.paths.get(attachment.source.origin)) if attachment else None

    def paste(self, image, x, y, w, h, *, circle=False, fill=False):
        w, h = round(w), round(h)
        self.reserve(round(y) + h)
        resized = ImageOps.fit(image, (w, h)) if fill or circle else ImageOps.contain(image, (w, h))
        if circle:
            mask = Image.new("L", resized.size)
            ImageDraw.Draw(mask).ellipse((0, 0, w - 1, h - 1), fill=255)
            resized.putalpha(mask)
        self.image.paste(resized, (round(x), round(y)), resized)

    def icon(self, name: str, x: int, y: int, size: int):
        if icon := _icon(self.folder, name):
            self.paste(icon, x, y, size, size)

    def divider(self, x=LEFT):
        self.draw.line((x, self.y, RIGHT, self.y), fill=GRAY)

    @staticmethod
    def compact(value: int) -> str:
        return f"{value / 10000:.1f} 万" if value >= 10000 else f"{value:,}"

    def top(self, result, details, zone):
        title_bottom = self.paragraph(result.title, LEFT, self.y + 6, 31, max_width=720)
        overview = details.bangumi_overview
        if result.author and overview is None:
            avatar = result.author.avatar
            if image := _image(self.paths.get(avatar.origin) if avatar else None):
                self.paste(image, 788, self.y, 38, 38, circle=True)
            self.label(836, self.y, self.fit_text(result.author.name, 17, 193), 17, INK)
            if result.author.description:
                bio = self.fit_text(result.author.description, 13, 193)
                self.label(836, self.y + 24, bio, 13, MUTED)
        self.y = max(title_bottom, self.y + 42) + 8
        x = LEFT
        for value in details.metadata(result.timestamp, zone):
            if x + self.width(value, 14) > RIGHT:
                self.y += 23
                x = LEFT
            if value == details.weekly:
                w = self.width(value, 14) + 28
                self.draw.rounded_rectangle((x, self.y - 3, x + w, self.y + 19), 3, fill="#fff7e9")
                self.icon("weekly", x + 5, self.y, 14)
                self.label(x + 21, self.y, value, 14, ORANGE)
                x += w + 11
            else:
                self.label(x, self.y, value, 14, MUTED)
                x += self.width(value, 14) + 18
        self.y += 32
        cover = details.cover or (result.video_contents[0].cover if result.video_contents else None)
        if image := _image(self.paths.get(cover.origin) if cover else None):
            self.paste(image, LEFT, self.y, 1000, 563, fill=True)
            self.y += 581
        for index, (icon, count) in enumerate((
            ("like", details.likes), ("coin", details.coins),
            ("favorite", details.favorites), ("share", details.shares),
        )):
            x = LEFT + index * 132
            self.icon(icon, x, self.y, 26)
            self.label(x + 37, self.y + 6, self.compact(count), 16, MUTED)
        self.y += 43
        self.divider()
        self.y += 23
        if overview is not None:
            self.bangumi_intro(overview, result.author)
            return
        if result.text:
            self.y = self.paragraph(result.text.removeprefix("简介 "), LEFT, self.y, 17) + 10
        x = LEFT
        for tag in details.tags:
            tag = self.fit_text(tag, 15, RIGHT - LEFT - 25)
            w = self.width(tag, 15) + 25
            if x + w > RIGHT:
                x, self.y = LEFT, self.y + 39
            self.reserve(self.y + 34)
            self.draw.rounded_rectangle((x, self.y, x + w, self.y + 30), 15, fill="#f1f2f3")
            self.label(x + 12, self.y + 7, tag, 15, MUTED)
            x += w + 10
        if details.tags:
            self.y += 47
        if result.extra_info:
            summary_y = self.y
            self.label(LEFT + 13, self.y, "AI 总结", 14, MUTED, bold=True)
            self.y = self.paragraph(result.extra_info, LEFT + 13, self.y + 25, 15, color=MUTED) + 16
            self.draw.line((LEFT, summary_y, LEFT, self.y - 10), fill="#b8bec6", width=2)

    def bangumi_intro(self, overview: BangumiOverview, author) -> None:
        top = self.y
        poster = _image(self.paths.get(overview.poster.origin)) if overview.poster else None
        poster_width, poster_height = 146, 196
        x = LEFT
        if poster is not None:
            poster = ImageOps.fit(poster, (poster_width, poster_height))
            mask = Image.new("L", poster.size)
            ImageDraw.Draw(mask).rounded_rectangle(
                (0, 0, poster_width - 1, poster_height - 1), radius=6, fill=255,
            )
            self.reserve(top + poster_height)
            self.image.paste(poster, (LEFT, top), mask)
            x += poster_width + 17

        self.y = self.paragraph(overview.title, x, top + 2, 22) + 3
        if overview.audience:
            self.y = self.paragraph(overview.audience, x, self.y, 14, color=MUTED)
        if overview.release:
            self.y = self.paragraph(overview.release, x, self.y + 2, 14, color=MUTED)
        if overview.cast:
            self.y = self.paragraph("声优  " + overview.cast, x, self.y, 14, color=MUTED)
        if overview.synopsis:
            self.y = self.paragraph("简介  " + overview.synopsis, x, self.y, 15)

        footer_x = x
        if overview.score:
            self.label(x, self.y + 3, f"{overview.score} 分", 22, "#ff9052")
            if overview.rating_count:
                self.label(x, self.y + 30, overview.rating_count, 13, MUTED)
            footer_x += max(self.width(overview.rating_count, 13), self.width(f"{overview.score} 分", 22)) + 20
        if author:
            avatar = _image(self.paths.get(author.avatar.origin)) if author.avatar else None
            name = self.fit_text(author.name, 14, RIGHT - footer_x - 45)
            label_x = footer_x + 11
            badge_width = self.width(name, 14) + (47 if avatar else 22)
            self.reserve(self.y + 42)
            self.draw.rounded_rectangle((footer_x, self.y + 4, footer_x + badge_width, self.y + 36), 6, fill="#f1f2f3")
            if avatar:
                self.paste(avatar, label_x, self.y + 8, 24, 24, circle=True)
                label_x += 29
            self.label(label_x, self.y + 13, name, 14, "#fb7299")
        if overview.score or author:
            self.y += 47
        if poster is not None:
            self.y = max(self.y, top + poster_height)
        self.y += 18

    def avatar(self, comment: BilibiliComment, x: int, y: int, size: int):
        avatar = self.media(comment.avatar)
        if avatar is not None and not any(layer.kind == "avatar" for layer in comment.avatar_layers):
            self.paste(avatar, x, y, size, size, circle=True)
        for layer in comment.avatar_layers:
            px, py = x + (layer.x + .5) * size, y + (layer.y + .5) * size
            w, h = layer.width * size, layer.height * size
            layer_image = self.media(layer.image)
            if layer.kind == "avatar":
                layer_image = layer_image if layer_image is not None else avatar
            if layer.badge:
                layer_image = _icon(self.folder, layer.badge)
            if layer_image is not None:
                self.paste(layer_image, px, py, w, h, circle=layer.kind == "avatar")
            elif re.fullmatch(r"#[\da-fA-F]{8}", layer.color):
                self.reserve(round(py + h) + 1)
                self.draw.ellipse((px, py, px + w, py + h), fill="#" + layer.color[-6:])

    def comment(self, entry: BilibiliComment, zone, *, child=False):
        avatar_x, body_x, size = (98, 136, 27) if child else (31, 98, 46)
        self.avatar(entry, avatar_x, self.y, size)
        name = self.fit_text(entry.name, 15, 430)
        color = entry.nickname_color if re.fullmatch(r"#[\da-fA-F]{6}", entry.nickname_color) else MUTED
        self.label(body_x, self.y + 4, name, 15, color)
        self.icon(f"level_{entry.level}", body_x + self.width(name, 15) + 9, self.y + 5, 25)
        if image := self.media(entry.card):
            image = image.crop(image.getbbox())
            self.paste(image, 906, self.y - 3, 34, 27)
            if entry.card_number:
                self.label(946, self.y + 4, self.fit_text(entry.card_number, 13, 82), 13, MUTED)
        self.y = self.paragraph(entry.message, body_x, self.y + 29, 16 if child else 18, emotes=entry.emotes)
        pic_x = body_x
        for picture in entry.pictures:
            if image := self.media(picture):
                if pic_x + 170 > RIGHT:
                    self.y += 225
                    pic_x = body_x
                self.paste(image, pic_x, self.y, 170, 216)
                pic_x += 183
        if pic_x != body_x:
            self.y += 225
        info = " · ".join(filter(None, (format_bilibili_time(entry.timestamp, zone), entry.location)))
        self.label(body_x, self.y, info, 13, MUTED)
        like_x = body_x + self.width(info, 13) + 17
        self.icon("comment-like", like_x, self.y, 13)
        self.label(like_x + 19, self.y, f"{entry.likes:,}", 13, MUTED)
        self.y += 31
        for reply in entry.replies:
            self.comment(reply, zone, child=True)
        if entry.reply_hint:
            self.label(body_x, self.y, entry.reply_hint, 13, MUTED)
            self.y += 27
        if not child:
            self.divider(body_x)
            self.y += 23

    def render(self, result, details, zone):
        self.top(result, details, zone)
        self.divider()
        self.y += 24
        self.label(LEFT, self.y, "评论", 22, bold=True)
        self.label(84, self.y + 5, f"{details.comment_count:,}", 14, MUTED)
        if details.comments:
            self.label(155, self.y + 5, "最热", 15)
        self.y += 49
        for comment in details.comments:
            self.comment(comment, zone)
        return self.image.crop((0, 0, WIDTH, self.y + 3))


async def render_bilibili_card(result, details, config, load_media) -> Image.Image:
    sources = {}
    if result.author and result.author.avatar:
        sources[result.author.avatar.origin] = None
    if cover := details.cover or (result.video_contents[0].cover if result.video_contents else None):
        sources[cover.origin] = None
    if overview := details.bangumi_overview:
        if overview.poster:
            sources[overview.poster.origin] = None
        for _, _, image in overview.extras:
            sources[image.source.origin] = None
    for comment in details.comments:
        for image in comment.images():
            sources[image.source.origin] = None
    for video in details.related:
        sources[video.cover.source.origin] = None

    async def load(source):
        try:
            async with asyncio.timeout(5):
                return await load_media(result, source)
        except Exception:
            return None

    paths = dict(zip(sources, await asyncio.gather(*(load(source) for source in sources)), strict=True))

    try:
        async with _BROWSER_SLOTS:
            return await asyncio.to_thread(render_web_card, result, details, config, paths, cover)
    except Exception as exc:
        logger.warning("Bilibili web card unavailable (%s), using Pillow", type(exc).__name__)

    def draw():
        card = BilibiliCard(config.font_path, config.resource_dir / "bilibili", paths)
        return card.render(result, details, config.timezone)

    return await asyncio.to_thread(draw)
