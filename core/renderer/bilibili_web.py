"""Render the Bilibili desktop layout from the parser's local media, offline."""

import base64
import re
import sys
from functools import lru_cache
from io import BytesIO
from pathlib import Path

from PIL import Image, ImageOps

from ..config import PluginConfig
from ..models import MediaSource, ParseResult
from ..models.bilibili import BilibiliComment, BilibiliDetails, BilibiliImage, format_bilibili_time


def _count(value: int) -> str:
    for scale, unit in ((100_000_000, "亿"), (10_000, "万")):
        if value >= scale:
            return f"{value / scale:.1f}".removesuffix(".0") + unit
    return str(value)


def _duration(seconds: int) -> str:
    hours, rest = divmod(seconds, 3600)
    minutes, seconds = divmod(rest, 60)
    prefix = f"{hours:02}:" if hours else ""
    return f"{prefix}{minutes:02}:{seconds:02}"


def _color(value: str, default: str = "inherit") -> str:
    return value if re.fullmatch(r"#[0-9a-fA-F]{6}", value) else default


def _data_url(mime: str, data: bytes) -> str:
    return f"data:image/{mime};base64,{base64.b64encode(data).decode('ascii')}"


@lru_cache(maxsize=2)
def _template(folder: Path):
    from jinja2 import Environment, FileSystemLoader, StrictUndefined

    env = Environment(
        loader=FileSystemLoader(folder), autoescape=True, undefined=StrictUndefined,
        trim_blocks=True, lstrip_blocks=True,
    )
    icons = {p.stem: _data_url("svg+xml", p.read_bytes()) for p in folder.glob("*.svg")}
    logo = folder.parents[1] / "views" / "parser" / "logos" / "bilibili.png"
    icons["logo"] = _data_url("png", logo.read_bytes())
    env.globals.update(icons=icons, count=_count, duration=_duration, color=_color)
    return env.get_template("video.html")


def _thumbnail(path: Path, size: int) -> str:
    """Flatten animated images and bound the size of each inlined resource."""
    try:
        with Image.open(path) as original:
            original.thumbnail((size, size))
            image = ImageOps.exif_transpose(original)
            buf = BytesIO()
            image.save(buf, "WEBP", quality=94, method=1)
            return _data_url("webp", buf.getvalue())
    except (OSError, ValueError, Image.DecompressionBombError):
        return ""


def _page_html(
    result: ParseResult, details: BilibiliDetails, config: PluginConfig,
    paths: dict[MediaSource, Path | None], cover: MediaSource | None,
) -> str:
    @lru_cache(maxsize=None)
    def thumbnail(path: Path, size: int) -> str:
        return _thumbnail(path, size)

    def media(item: MediaSource | BilibiliImage | None, size: int = 144) -> str:
        source = item.source if isinstance(item, BilibiliImage) else item
        path = paths.get(source.origin) if source else None
        return thumbnail(path, size) if path else ""

    def message(entry: BilibiliComment):
        tokens = sorted(set(entry.links).union(entry.emotes) - {""}, key=len, reverse=True)
        if not tokens:
            yield entry.message, "", False
            return
        pattern = "(" + "|".join(map(re.escape, tokens)) + ")"
        for piece in re.split(pattern, entry.message):
            if piece:
                yield piece, media(entry.emotes.get(piece), 64), piece in entry.links

    def date(timestamp: int | None) -> str:
        return format_bilibili_time(timestamp, config.timezone)

    related = [video for video in details.related if media(video.cover, 282)]
    episodes = ()
    if selection := result.bangumi:
        # Keep the linked episode in view even for a very long season.
        index = next((i for i, ep in enumerate(selection.episodes) if ep.id == selection.episode.id), 0)
        last_row = (len(selection.episodes) - 1) // 5
        start = max(0, min(index // 5 - 2, last_row - 5)) * 5
        episodes = selection.episodes[start:start + 30]
    return _template(config.resource_dir / "bilibili").render(
        result=result, info=details, author=result.author, series=details.bangumi_overview,
        cover=media(cover, 1600), related=related, episodes=episodes,
        media=media, date=date, message=message,
    )


def render_web_card(
    result: ParseResult, details: BilibiliDetails, config: PluginConfig,
    paths: dict[MediaSource, Path | None], cover: MediaSource | None,
) -> Image.Image:
    """Run Playwright in a worker thread with an ephemeral offline context."""
    from playwright.sync_api import sync_playwright

    html = _page_html(result, details, config, paths, cover)
    with sync_playwright() as playwright:
        channel = "msedge" if sys.platform == "win32" else None
        browser = playwright.chromium.launch(channel=channel, timeout=6000)
        try:
            page = browser.new_page(
                viewport={"width": 1440, "height": 900}, device_scale_factor=1.25,
                offline=True, java_script_enabled=False, locale="zh-CN",
            )
            page.set_default_timeout(6000)
            page.set_content(html)
            png = page.locator("body").screenshot(animations="disabled")
        finally:
            browser.close()
    with Image.open(BytesIO(png)) as screenshot:
        return screenshot.convert("RGB")
