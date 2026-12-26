import json
from unittest.mock import AsyncMock, Mock

import pytest

from data.plugins.astrbot_plugin_parser.core.models import SearchResult
from data.plugins.astrbot_plugin_parser.core.parsers.bilibili import BilibiliParser
from data.plugins.astrbot_plugin_parser.core.parsers.bilibili.api import (
    BilibiliApiClient,
)
from data.plugins.astrbot_plugin_parser.tests.parsers.cases import download_calls


@pytest.mark.asyncio
async def test_search_videos_normalizes_results(response, http_session):
    payload = {
        "code": 0,
        "data": {
            "result": [
                {
                    "bvid": "BV1xx411c7mD",
                    "title": "<em>Parser</em> &amp; video",
                    "arcurl": "https://www.bilibili.com/video/BV1xx411c7mD",
                    "author": "Example creator",
                    "pic": "//i.example/cover.jpg",
                    "duration": "3:21",
                    "play": 12000,
                },
                {"title": "Missing video id"},
            ]
        },
    }
    http_session.get.side_effect = [
        response(),
        response(
            html=json.dumps(payload), headers={"content-type": "application/json"}
        ),
    ]
    client = BilibiliApiClient(
        lambda: http_session,
        Mock(),
        {"User-Agent": "test"},
        retry_times=1,
    )

    (item,) = await client.search_videos("parser", count=5)

    assert item.platform == "bilibili"
    assert item.item_id == "BV1xx411c7mD"
    assert item.title == "Parser & video"
    assert item.url == "https://www.bilibili.com/video/BV1xx411c7mD"
    assert item.subtitle == "Example creator  3:21  1.2万播放"
    assert item.thumbnail == "https://i.example/cover.jpg"
    assert item.author == "Example creator"
    assert item.duration == "3:21"
    assert item.play_count == 12000


def test_parse_search_response_rejects_html():
    with pytest.raises(ValueError, match="Unexpected Bilibili search response"):
        BilibiliApiClient._parse_search_response("<html>denied</html>", "text/html")


@pytest.mark.asyncio
async def test_parser_search_delegates_to_api_client(make_parser, monkeypatch):
    parser = make_parser(
        BilibiliParser,
        video_quality="720P",
        video_codec_list=["AVC"],
    )
    result = SearchResult(
        platform="bilibili",
        item_id="BV1xx411c7mD",
        title="Example video",
        url="https://www.bilibili.com/video/BV1xx411c7mD",
    )
    search_videos = AsyncMock(return_value=[result])
    monkeypatch.setattr(parser.api_client, "search_videos", search_videos)

    assert parser.supports_search
    assert await parser.search("example", page=2, count=5) == [result]
    search_videos.assert_awaited_once_with("example", page=2, count=5)


def test_search_thumbnail_uses_bilibili_search_referer(make_parser):
    parser = make_parser(
        BilibiliParser,
        video_quality="720P",
        video_codec_list=["AVC"],
    )
    result = SearchResult(
        platform="bilibili",
        item_id="BV1xx411c7mD",
        title="Example",
        url="https://www.bilibili.com/video/BV1xx411c7mD",
        thumbnail="https://i.example/cover.jpg",
    )

    media = parser.search_thumbnail(result)

    assert media is not None
    assert len(download_calls(parser.downloader, ".jpg")) == 1
    args, kwargs = download_calls(parser.downloader, ".jpg")[-1]
    assert args == (result.thumbnail,)
    assert kwargs["headers"]["Referer"] == "https://search.bilibili.com"
