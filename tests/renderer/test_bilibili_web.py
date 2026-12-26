"""Regression checks for Bilibili desktop cards."""

from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest
from PIL import Image

from data.plugins.astrbot_plugin_parser.core.models import Author, MediaSource, ParseResult, Platform
from data.plugins.astrbot_plugin_parser.core.models.bilibili import BilibiliComment, BilibiliDetails, BilibiliImage
from data.plugins.astrbot_plugin_parser.core.parsers.bilibili.presentation import hot_comments, related_videos
from data.plugins.astrbot_plugin_parser.core.renderer import bilibili_card
from data.plugins.astrbot_plugin_parser.core.renderer.bilibili_web import _page_html


@pytest.mark.parametrize("nested", [True, False])
def test_desktop_pin_and_reply_author(nested):
    top = {"rpid": 1, "member": {"mid": "22"}, "replies": [{"member": {"mid": "22"}}]}
    rows = [top, {"rpid": 2}, {"rpid": 3}, {"rpid": 4}]
    data = {"top": {"upper": top} if nested else top, "replies": rows}
    comments = hot_comments(data, Mock(), 22)
    assert [c.pinned for c in comments] == [True, False, False]
    assert comments[0].is_uploader and comments[0].replies[0].is_uploader
    assert not comments[1].is_uploader


def test_video_template_escapes_text_and_uses_local_media(make_parser_config, plugin_dir, tmp_path):
    cfg = make_parser_config("bilibili")
    cfg.resource_dir = plugin_dir / "resources"
    path = tmp_path / "cover.png"
    Image.new("RGB", (48, 27), "purple").save(path)
    cover = MediaSource.from_path(path)
    downloader = Mock()
    downloader.download.return_value = cover
    related = related_videos([
        {"title": "ignored", "pic": "https://example.invalid/invalid.jpg"},
        {"title": "下一条", "pic": "//i0.hdslb.com/video.jpg", "duration": 78},
    ], downloader)
    assert len(related) == 1
    comment = BilibiliComment(
        "用户名", "<img> [笑] (关注)", links=("(关注)",),
        emotes={"[笑]": BilibiliImage("", cover)}, pictures=[BilibiliImage("", cover)] * 3,
        nickname_color="red;display:none", location="IP属地：北京",
    )
    info = BilibiliDetails("BV12345", 23, 12345, 2, 3, 4, 5, 6, 7, comments=[comment], related=related)
    result = ParseResult(Platform("bilibili", "B站"), title="<script>1</script>", author=Author("UP"))
    html = _page_html(result, info, cfg, {cover: path}, cover)
    assert "&lt;script&gt;1&lt;/script&gt;" in html and "&lt;img&gt;" in html
    assert "red;display:none" not in html and "i0.hdslb.com" not in html
    assert 'class="emote"' in html and 'class="link">(关注)' in html
    assert "IP属地：北京" in html and "下一条" in html and "01:18" in html
    assert html.count("data:image/webp;") == 6
    missing = _page_html(result, info, cfg, {cover: None}, cover)
    assert "[笑]" in missing and "接下来播放" not in missing


@pytest.mark.asyncio
async def test_missing_browser_uses_pillow(make_parser_config, plugin_dir: Path, monkeypatch):
    cfg = make_parser_config("bilibili")
    cfg.resource_dir = plugin_dir / "resources"
    cfg.font_path = cfg.resource_dir / "HYSongYunLangHeiW-1.ttf"
    monkeypatch.setattr(bilibili_card, "render_web_card", Mock(side_effect=ImportError))
    result = ParseResult(Platform("bilibili", "B站"), title="缺少浏览器")
    info = BilibiliDetails("BV12345", 23, 1, 2, 3, 4, 5, 6, 7)
    image = await bilibili_card.render_bilibili_card(result, info, cfg, AsyncMock())
    assert image.width == bilibili_card.WIDTH and image.height > 100
