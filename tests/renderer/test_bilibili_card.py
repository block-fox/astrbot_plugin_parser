"""Bilibili preview sources, text grouping and paged PNGs."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from PIL import Image

from data.plugins.astrbot_plugin_parser.core.models import Author, MediaSource, ParseResult, Platform
from data.plugins.astrbot_plugin_parser.core.models.bilibili import (
    BilibiliComment, BilibiliDetails, BilibiliImage,
)
from data.plugins.astrbot_plugin_parser.core.parsers.bilibili.presentation import (
    fetch_danmaku, hot_comments, parse_comment, uploader_videos,
)
from data.plugins.astrbot_plugin_parser.core.renderer.bilibili_card import PAGE_HEIGHT, WIDTH
from data.plugins.astrbot_plugin_parser.core.service import ParserService


@pytest.mark.parametrize("nested", [True, False])
def test_desktop_pin_and_reply_author(nested):
    top = {"rpid": 1, "member": {"mid": "22"}, "replies": [{"member": {"mid": "22"}}]}
    rows = [top, {"rpid": 2}, {"rpid": 3}, {"rpid": 4}]
    data = {"top": {"upper": top} if nested else top, "replies": rows}
    comments = hot_comments(data, Mock(), 22)
    assert [c.pinned for c in comments] == [True, False, False]
    assert comments[0].is_uploader and comments[0].replies[0].is_uploader
    assert not comments[1].is_uploader


def test_comment_keeps_link_titles_search_markers_and_ip_location():
    comment = parse_comment({
        "member": {"uname": "UP"},
        "content": {
            "message": "av12345678 搜索词",
            "jump_url": {
                "av12345678": {"title": "视频标题", "state": 0},
                "搜索词": {"title": "搜索词", "extra": {"is_word_search": True}},
            },
        },
        "reply_control": {"location": "IP属地：福建"},
    }, Mock())

    assert comment.link_titles == {"av12345678": "视频标题", "搜索词": "搜索词"}
    assert comment.search_links == ("搜索词",)
    assert comment.location == "IP属地：福建"


def test_card_flow_draws_search_magnifier_and_uses_unstroked_text(make_parser_config, plugin_dir):
    from data.plugins.astrbot_plugin_parser.core.renderer.bilibili_card import BilibiliCard

    cfg = make_parser_config("bilibili")
    cfg.resource_dir = plugin_dir / "resources"
    cfg.font_path = cfg.resource_dir / "HYSongYunLangHeiW-1.ttf"
    card = BilibiliCard(cfg, {})
    card.flow("av12345678 搜索词", 20, 500, 24, links=("av12345678", "搜索词"),
              link_titles={"av12345678": "视频标题", "搜索词": "搜索词"}, search_links=("搜索词",))

    card.pages[0].paint()
    assert len(card.pages[0].commands) == 4


def test_uploads_only_include_other_posts_from_the_same_account():
    info = BilibiliDetails("BV1", 23, 1, 2, 3, 4, 5, 6, 7)
    rows = [
        {"mid": 7, "title": "本期", "bvid": "BV1"},
        {"mid": 8, "title": "其他作者", "bvid": "BV2"},
        {"mid": 7, "title": "同一视频", "bvid": "BV3", "aid": 23},
        {"mid": 7, "title": "投稿", "bvid": "BV4", "length": "00:25", "play": 20},
        {"mid": 7, "title": "重复", "bvid": "BV4"},
        {"owner": {"mid": 7}, "title": "另一条", "bvid": "BV5", "stat": {"view": 99}},
    ]
    videos = uploader_videos(rows, 7, info, Mock())
    assert [(v.title, v.views) for v in videos] == [("投稿", 20), ("另一条", 99)]


@pytest.mark.asyncio
async def test_danmaku_samples_selected_part_and_survives_missing_segment():
    async def segment(*, cid, from_seg, to_seg):
        assert cid == 4321 and from_seg == to_seg
        if from_seg == 2:
            raise OSError
        return [
            SimpleNamespace(dm_time=from_seg * 360 + 21.5, mode=1, text="重复"),
            SimpleNamespace(dm_time=from_seg * 360 + 5, mode=5, text=f"片段{from_seg}"),
            SimpleNamespace(dm_time=0, mode=7, text="特殊弹幕"),
        ]

    video = SimpleNamespace(get_danmakus=AsyncMock(side_effect=segment))
    rows = await fetch_danmaku(video, 4321, 1750, 9)
    assert video.get_danmakus.await_count == 3
    assert [(row.time, row.text) for row in rows] == [
        ("00:05", "片段0"), ("00:21", "重复"), ("24:05", "片段4"),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("dimensions, count", [((900, 1800), 5), ((720, 6900), 1)])
async def test_comment_pictures_keep_aspect_ratio_and_paginate(
    make_parser_config, plugin_dir, tmp_path, dimensions, count,
):
    cfg = make_parser_config("bilibili")
    cfg.resource_dir = plugin_dir / "resources"
    cfg.font_path = cfg.resource_dir / "HYSongYunLangHeiW-1.ttf"
    path = tmp_path / "screenshot.png"
    color = (110, 33, 177)
    Image.new("RGB", dimensions, color).save(path)
    source = MediaSource.from_path(path)
    picture = BilibiliImage("", source)
    missing = BilibiliImage("", MediaSource.from_path(tmp_path / "missing.png"))
    comment = BilibiliComment("评论者", "配图", pictures=[picture] * count + [missing])
    info = BilibiliDetails("BV1", 23, 1, 2, 3, 4, 5, 6, 7, comments=[comment])
    result = ParseResult(Platform("bilibili", "B站"), title="标题", author=Author("作者"), bilibili=info)
    paths = await ParserService(cfg).renderer.render_cards(result)
    assert len(paths) == 2
    pixels = 0
    for file in paths:
        with Image.open(file) as image:
            assert image.format == "PNG" and image.width == WIDTH and image.height <= PAGE_HEIGHT
            pixels += sum(count for count, rgb in image.getcolors(50000) if rgb == color)
    original_pixels = dimensions[0] * dimensions[1] * count
    assert original_pixels * .98 <= pixels <= original_pixels
