"""Test TapTap and Linux DO community post parsing."""

import json
from urllib.parse import parse_qs, urlsplit

import pytest

from data.plugins.astrbot_plugin_parser.core.exception import (
    LoginRequiredError,
    VerificationRequiredError,
)
from data.plugins.astrbot_plugin_parser.core.models import ImageContent, TextContent
from data.plugins.astrbot_plugin_parser.core.parsers import LinuxDoParser, TapTapParser
from data.plugins.astrbot_plugin_parser.tests.parsers.cases import CASES


@pytest.mark.asyncio
async def test_taptap_preserves_inline_images_and_footer(
    make_parser, http, body_response
):
    parser = make_parser(TapTapParser)
    url = CASES["taptap"]["moment"].url
    post_id = url.rsplit("/", 1)[-1]
    http.get.side_effect = [
        body_response(
            json.dumps(
                {
                    "data": {
                        "moment": {
                            "id_str": post_id,
                            "created_time": 1700000000,
                            "topic": {"title": "Announcement"},
                            "author": {"user": {"name": "Studio"}},
                        },
                        "first_post": {
                            "contents": {
                                "json": [
                                    {
                                        "type": "paragraph",
                                        "children": [
                                            {"text": "Before "},
                                            {"text": "image"},
                                        ],
                                    },
                                    {
                                        "type": "image",
                                        "info": {
                                            "img": {
                                                "original_url": "https://img.tapimg.com/inline.jpg"
                                            }
                                        },
                                    },
                                    {
                                        "type": "paragraph",
                                        "children": [{"text": "After image"}],
                                    },
                                ]
                            },
                            "footer_images": [
                                {"original_url": "https://img.tapimg.com/footer.jpg"}
                            ],
                        },
                    }
                }
            )
        )
    ]

    result = await parser.parse(*parser.search_url(url))

    assert result.title == "Announcement"
    assert result.author and result.author.name == "Studio"
    assert result.timestamp == 1700000000
    assert result.text == "Before image\nAfter image"
    assert [type(item) for item in result.contents] == [
        TextContent,
        ImageContent,
        TextContent,
        ImageContent,
    ]
    assert result.send_groups[0].contents[1:] == result.contents


@pytest.mark.asyncio
async def test_taptap_resolves_pinned_video_as_hls(
    make_parser, http, body_response, ytdlp_downloader
):
    parser = make_parser(TapTapParser)
    url = CASES["taptap"]["explore"].url
    post_id = url.rsplit("/", 1)[-1]
    playlist = "https://pl.taptap.cn/hls/video.m3u8?ts=1"
    variant = "https://pl.taptap.cn/hls/high.m3u8?ts=1"
    http.get.side_effect = [
        body_response(
            json.dumps(
                {
                    "data": {
                        "moment": {
                            "id_str": post_id,
                            "topic": {"pin_video": {"video_id": 7}},
                        }
                    }
                }
            )
        ),
        body_response(
            json.dumps(
                {
                    "data": {
                        "list": [
                            {
                                "video_id": 7,
                                "play_url": {"url": playlist},
                                "info": {"duration": 59},
                            }
                        ]
                    }
                }
            )
        ),
        body_response(
            "#EXTM3U\n"
            "#EXT-X-STREAM-INF:BANDWIDTH=1000\nlow.m3u8\n"
            "#EXT-X-STREAM-INF:BANDWIDTH=2000\nhigh.m3u8?ts=1\n"
        ),
    ]

    result = await parser.parse(*parser.search_url(url))

    assert result.url == f"https://www.taptap.cn/moment/{post_id}"
    assert result.video_contents[0].duration == 59
    assert ytdlp_downloader.download_hls_video.call_args.args == (variant,)
    _, video_request, playlist_request = http.get.call_args_list
    assert parse_qs(urlsplit(video_request.args[0]).query)["video_ids"] == ["7"]
    assert playlist_request.args == (playlist,)


@pytest.mark.asyncio
async def test_linuxdo_selects_main_post_and_scopes_cookie(
    make_parser, http, body_response, downloader
):
    parser = make_parser(LinuxDoParser, cookies="_t=test-session")
    url = CASES["linuxdo"]["topic"].url
    topic_id = int(url.rsplit("/", 1)[-1])
    http.get.side_effect = [
        body_response(
            json.dumps(
                {
                    "id": topic_id,
                    "title": "Discourse topic",
                    "post_stream": {
                        "posts": [
                            {"post_number": 2, "cooked": "<p>Reply</p>"},
                            {
                                "post_number": 1,
                                "created_at": "2026-01-01T00:00:00Z",
                                "display_username": "Member",
                                "avatar_template": "/avatar/{size}.png",
                                "cooked": '<p>Main post</p><img src="/uploads/image.jpg">',
                            },
                        ]
                    },
                }
            )
        )
    ]

    result = await parser.parse(*parser.search_url(f"https://linux.do/t/{topic_id}/42"))

    assert result.url == url
    assert result.author and result.author.name == "Member"
    assert result.timestamp == 1767225600
    assert result.text == "Main post"
    assert isinstance(result.contents[1], ImageContent)
    assert http.get.call_args.kwargs["headers"]["Cookie"] == "_t=test-session"
    assert http.get.call_args.kwargs["allow_redirects"] is False
    assert all(
        "Cookie" not in call.kwargs.get("headers", {})
        for call in downloader.download.call_args_list
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "headers", "error"),
    [
        (401, {}, LoginRequiredError),
        (403, {"cf-mitigated": "challenge"}, VerificationRequiredError),
    ],
)
async def test_linuxdo_reports_access_requirements(
    make_parser, http, response, status, headers, error
):
    parser = make_parser(LinuxDoParser)
    http.get.side_effect = [response(status=status, headers=headers)]

    with pytest.raises(error):
        await parser.parse(*parser.search_url(CASES["linuxdo"]["topic"].url))
