"""Cover migrated parser entry points and the QQ card metadata path."""

import base64
import json
from unittest.mock import AsyncMock, call
from urllib.parse import quote

import pytest

from data.plugins.astrbot_plugin_parser.core.exception import (
    ContentUnavailableError,
    ParseException,
    VerificationRequiredError,
)
from data.plugins.astrbot_plugin_parser.core.models import (
    ImageContent,
    MediaSource,
    TextContent,
    VideoContent,
)
from data.plugins.astrbot_plugin_parser.core.parsers import (
    BilibiliParser,
    CNBlogsParser,
    CSDNParser,
    DouyinParser,
    FanqieParser,
    GiteeParser,
    GitHubParser,
    GitLabParser,
    HupuParser,
    QQChannelParser,
    SteamParser,
    TiebaParser,
    ToutiaoParser,
    V2EXParser,
    WeChatArticleParser,
)
from data.plugins.astrbot_plugin_parser.core.service import ParserService
from data.plugins.astrbot_plugin_parser.core.utils.share import extract_qqchannel_card
from data.plugins.astrbot_plugin_parser.tests.parsers.cases import download_calls


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("parser_type", "url", "page"),
    [
        (
            CNBlogsParser,
            "https://www.cnblogs.com/ada/p/12345.html",
            '<h1 id="cb_post_title_url">Article</h1><div id="cnblogs_post_body">'
            '<pre>  code\n    indented</pre><img src="//img2024.cnblogs.com/p.png">'
            "<p>After</p></div>",
        ),
        (
            CSDNParser,
            "https://blog.csdn.net/ada/article/details/12345",
            '<h1 id="articleContentId">Article</h1><div id="content_views">'
            '<pre>  code\n    indented</pre><img src="//i-blog.csdnimg.cn/p.png">'
            "<p>After</p></div>",
        ),
    ],
)
async def test_dev_articles_keep_code_and_inline_image_order(
    make_parser, http, body_response, parser_type, url, page
):
    parser = make_parser(parser_type)
    http.get.side_effect = [body_response(page + "<aside>Unrelated</aside>")]
    result = await parser.parse(*parser.search_url(url))

    assert result.title == "Article"
    assert result.text == "  code\n    indented\nAfter"
    assert [type(item) for item in result.contents] == [
        TextContent,
        ImageContent,
        TextContent,
    ]


@pytest.mark.asyncio
async def test_mobile_hupu_uses_public_main_post(make_parser, http, body_response):
    parser = make_parser(HupuParser)
    page_props = {
        "threadData": {
            "data": {
                "basicInfo": {"tid": 12345, "status": 0},
                "visibleRange": "ALL_SEE",
            }
        },
        "threadInfo": {
            "t_detail": {
                "tid": 12345,
                "title": "Thread",
                "content": '<p>Main post</p><video src="//v.hupu.com/clip.mp4"></video>',
            },
            "t_author": {"username": "Ada"},
        },
        "initialRepliesData": {"content": "Do not show replies"},
    }
    state = json.dumps({"props": {"pageProps": page_props}})
    http.get.side_effect = [
        body_response(f'<script id="__NEXT_DATA__">{state}</script>')
    ]
    result = await parser.parse(*parser.search_url("https://m.hupu.com/bbs/12345.html"))

    assert result.url == "https://bbs.hupu.com/12345.html"
    assert result.author and result.author.name == "Ada"
    assert result.text == "Main post"
    assert len(result.video_contents) == 1
    assert len(download_calls(parser.downloader, ".mp4")) == 1


@pytest.mark.asyncio
async def test_v2ex_falls_back_to_plain_topic_text(make_parser, http, body_response):
    parser = make_parser(V2EXParser)
    http.get.side_effect = [
        body_response(
            json.dumps([{"id": 12345, "title": "Topic", "content": "<x>\ntext"}])
        )
    ]
    result = await parser.parse(
        *parser.search_url("https://www.v2ex.com/t/12345#reply12")
    )

    assert result.title == "Topic"
    assert result.text == "<x>\ntext"


@pytest.mark.asyncio
async def test_steam_only_uses_store_media(
    make_parser, http, body_response, downloader, ytdlp_downloader
):
    parser = make_parser(SteamParser)
    ytdlp_downloader.download_video_relaxed.return_value = (
        downloader.download.return_value
    )
    data = {
        "steam_appid": 12345,
        "name": "Game",
        "header_image": "https://shared.steamstatic.com/cover.jpg",
        "screenshots": [{"path_full": "https://example.invalid/screenshot.jpg"}],
        "movies": [
            {"mp4": {"max": "https://example.invalid/trailer.mp4"}},
            {"hls_h264": "https://video.steamstatic.com/master.m3u8"},
        ],
    }
    http.get.side_effect = [
        body_response(json.dumps({"12345": {"success": True, "data": data}}))
    ]
    result = await parser.parse(
        *parser.search_url("https://store.steampowered.com/app/12345/Game/")
    )

    assert result.title == "Game"
    assert len(result.img_contents) == 1
    assert len(result.video_contents) == 1
    assert result.send_groups[0].contents[0].text == result.header
    assert ytdlp_downloader.download_video_relaxed.call_args.args == (
        "https://video.steamstatic.com/master.m3u8",
    )
    assert not download_calls(downloader, ".mp4")


@pytest.mark.asyncio
async def test_toutiao_preserves_the_public_playback_query(
    make_parser, http, body_response
):
    parser = make_parser(ToutiaoParser)
    query = "Action=GetPlayInfo&X-Amz-Credential=a%2Fb"
    token = base64.b64encode(json.dumps({"GetPlayInfoToken": query}).encode()).decode()
    state = quote(
        json.dumps(
            {
                "articleInfo": {
                    "gid": "12345",
                    "title": "Video",
                    "playAuthTokenV2": token,
                }
            }
        )
    )
    video_url = "https://v11-x.toutiaovod.com/public/clip?signature=abc"
    variants = {
        "Result": {
            "Data": {
                "PlayInfoList": [
                    {"MainPlayUrl": "https://example.invalid/clip", "Bitrate": 100},
                    {"MainPlayUrl": video_url, "Bitrate": 50, "Format": "mp4"},
                ]
            }
        }
    }
    http.get.side_effect = [
        body_response(f"<script>{state}</script>"),
        body_response(json.dumps(variants)),
    ]
    result = await parser.parse(
        *parser.search_url("https://www.toutiao.com/video/12345/")
    )

    assert len(result.video_contents) == 1
    assert str(http.get.call_args.args[0]) == f"https://vod.bytedanceapi.com/?{query}"
    assert download_calls(parser.downloader, ".mp4")[-1].args == (video_url,)


@pytest.mark.asyncio
async def test_toutiao_micro_post_reads_thread_base(make_parser, http, body_response):
    parser = make_parser(ToutiaoParser)
    base = {
        "groupId": "12345",
        "content": "Post",
        "user": {"info": {"name": "Ada"}},
        "largeImageList": [{"urlList": [{"url": "https://p3.toutiaoimg.com/a.jpg"}]}],
    }
    state = quote(json.dumps({"articleInfo": {"thread": {"threadBase": base}}}))
    http.get.side_effect = [body_response(f"<script>{state}</script>")]
    result = await parser.parse(*parser.search_url("https://m.toutiao.com/w/12345/"))

    assert result.text == "Post"
    assert result.author and result.author.name == "Ada"
    assert len(result.img_contents) == 1


@pytest.mark.asyncio
async def test_gitlab_nested_project_excludes_confidential_work_items(
    make_parser, http, body_response
):
    parser = make_parser(GitLabParser)
    url = "https://gitlab.com/namespace/subgroup/project"
    project = {
        "id": 42,
        "path_with_namespace": "namespace/subgroup/project",
        "visibility": "public",
        "web_url": url,
    }
    issue_url = f"{url}/-/work_items/1"
    issue = {
        "project_id": 42,
        "iid": 1,
        "confidential": True,
        "issue_type": "issue",
        "web_url": issue_url,
        "title": "Issue",
    }
    http.get.side_effect = [
        body_response(json.dumps(project)),
        body_response(json.dumps(issue)),
        body_response(json.dumps(project)),
        body_response(json.dumps({**issue, "confidential": False})),
    ]
    with pytest.raises(ContentUnavailableError):
        await parser.parse(*parser.search_url(issue_url))
    result = await parser.parse(*parser.search_url(issue_url))

    assert result.url == issue_url
    assert result.title == "namespace/subgroup/project #1 · Issue"
    assert (
        http.get.call_args_list[0].args[0].endswith("/namespace%2Fsubgroup%2Fproject")
    )


@pytest.mark.asyncio
async def test_gitee_ignores_issue_from_another_repository(
    make_parser, http, body_response
):
    parser = make_parser(GiteeParser)
    url = "https://gitee.com/team/repo"
    issue_url = f"{url}/issues/IAB123"
    repo = {
        "id": 42,
        "full_name": "team/repo",
        "public": True,
        "private": False,
        "html_url": f"{url}.git",
    }
    issue = {
        "number": "IAB123",
        "repository": {"id": 99},
        "html_url": issue_url,
        "title": "Issue",
    }
    http.get.side_effect = [
        body_response(json.dumps(repo)),
        body_response(json.dumps(issue)),
    ]
    with pytest.raises(ContentUnavailableError):
        await parser.parse(*parser.search_url(issue_url))


@pytest.mark.asyncio
async def test_tieba_uses_config_cookie_and_preserves_first_post(
    make_parser, http, body_response
):
    parser = make_parser(TiebaParser, cookies="BDUSS=fixture; TIEBA_NEW_PC=1")
    url = "https://tieba.baidu.com/p/12345"
    http.get.side_effect = [
        body_response(
            """<h3 class="core_title_txt">Thread</h3>
            <div class="l_post" data-field='{"author":{"user_name":"Ada"}}'>
              <div class="d_post_content">Before<img data-original="//imgsrc.baidu.com/a.jpg">
              After<video src="https://video.bdstatic.com/b.mp4"></video></div>
            </div><div class="l_post"><div class="d_post_content">Reply</div></div>"""
        )
    ]
    result = await parser.parse(*parser.search_url(url))

    assert parser.login_flow and parser.check_login
    assert result.title == "Thread"
    assert result.author and result.author.name == "Ada"
    assert [type(item) for item in result.contents] == [
        TextContent,
        ImageContent,
        TextContent,
        VideoContent,
    ]
    assert result.text == "Before\nAfter"
    assert (
        http.get.call_args.kwargs["headers"]["Cookie"]
        == "BDUSS=fixture; TIEBA_NEW_PC=0"
    )


@pytest.mark.asyncio
async def test_public_wechat_article_preserves_inline_order(
    make_parser, http, body_response, downloader, tmp_path
):
    parser = make_parser(WeChatArticleParser)
    url = "https://mp.weixin.qq.com/s/fixture_article"
    image_bytes = b"\x89PNG\r\n\x1a\nimage data"
    image_path = tmp_path / "cover.png"
    image_path.write_bytes(image_bytes)
    load_image = AsyncMock(return_value=image_path)
    downloader.download.side_effect = lambda url, **_: MediaSource.from_url(
        url, load_image
    )
    http.get.side_effect = [
        body_response(
            """<h1 id="activity-name">Article</h1><span id="js_name">Publisher</span>
            <div id="js_content"><p>Paragraph</p><img data-src="https://mmbiz.qpic.cn/cover">
            <p>Continuation</p><img data-src="https://example.invalid/private"></div>""",
        ),
    ]
    result = await parser.parse(*parser.search_url(url))

    http.get.assert_called_once()
    assert http.get.call_args.args == (url,)
    assert http.get.call_args.kwargs["allow_redirects"] is False
    headers = http.get.call_args.kwargs["headers"]
    assert headers["Referer"] == url
    assert "Chrome/131.0.0.0" in headers["User-Agent"]
    assert headers["Accept"].startswith("text/html,")
    assert headers["Accept-Language"].startswith("zh-CN,")
    assert "Cookie" not in headers
    assert result.title == "Article"
    assert result.author and result.author.name == "Publisher"
    assert result.timestamp is None
    assert [type(item) for item in result.contents] == [
        TextContent,
        ImageContent,
        TextContent,
    ]
    assert result.text == "Paragraph\nContinuation"
    (image,) = result.img_contents
    assert image.url == "https://mmbiz.qpic.cn/cover"
    assert image.path is None
    assert download_calls(downloader, ".jpg") == [
        call(image.url, headers={"Referer": url}, default_suffix=".jpg")
    ]
    load_image.assert_not_awaited()
    assert (await image.get_path()).read_bytes() == image_bytes


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("show_cover", "meta_cover", "script_cover", "expected_cover"),
    [
        (True, "//mmbiz.qpic.cn/og", "https://mmbiz.qpic.cn/js", "og"),
        (True, "https://example.invalid/cover", "https://mmbiz.qpic.cn/js", "js"),
        (True, "https://example.invalid/cover", "", None),
        (True, "https://mmbiz.qpic.cn/inline", "", None),
        (False, "https://mmbiz.qpic.cn/og", "", None),
    ],
)
async def test_wechat_article_cover_and_publish_time(
    make_parser,
    http,
    body_response,
    downloader,
    show_cover,
    meta_cover,
    script_cover,
    expected_cover,
):
    parser = make_parser(WeChatArticleParser, show_cover=show_cover)
    downloader.download.side_effect = lambda url, **_: MediaSource.from_url(
        url, AsyncMock()
    )
    url = "https://mp.weixin.qq.com/s/fixture_article"
    http.get.side_effect = [
        body_response(
            f"""
            <meta property="og:title" content="Article">
            <meta property="og:image" content="{meta_cover}">
            <script>var msg_cdn_url = '{script_cover}'; var ct = "1700000000";</script>
            <div id="js_content"><p>Before</p><img data-src="https://mmbiz.qpic.cn/inline">
            <p>After</p></div>""",
        )
    ]
    result = await parser.parse(*parser.search_url(url))
    expected_urls = ["https://mmbiz.qpic.cn/inline"]
    if expected_cover:
        expected_urls.insert(0, f"https://mmbiz.qpic.cn/{expected_cover}")
    assert [image.url for image in result.img_contents] == expected_urls
    assert result.timestamp == 1700000000
    assert result.text == "Before\nAfter"
    (group,) = result.send_groups
    header = group.contents[0]
    assert isinstance(header, TextContent)
    assert header.text == "Article\n发布时间：2023-11-14 22:13:20"
    assert group.contents[1:] == result.contents
    http.get.assert_called_once()


@pytest.mark.asyncio
async def test_fanqie_share_resolves_book_metadata(
    make_parser, http, response, body_response
):
    parser = make_parser(FanqieParser)
    share_url = "https://changdunovel.com/t/example"
    book_url = "https://fanqienovel.com/page/12345"
    http.get.side_effect = [
        response(status=302, headers={"Location": book_url}),
        body_response(
            """<meta property="og:title" content="Book"><meta name="author" content="Lin">
            <meta property="og:description" content="Synopsis">
            <meta property="og:image" content="https://p1.byteimg.com/cover.jpg">"""
        ),
    ]
    result = await parser.parse(*parser.search_url(share_url))

    assert result.url == book_url
    assert result.title == "Book"
    assert result.author and result.author.name == "Lin"
    assert result.text == "Synopsis"
    assert len(result.img_contents) == 1


@pytest.mark.asyncio
async def test_github_only_accepts_repository_homepage(
    make_parser, http, body_response
):
    parser = make_parser(GitHubParser)
    url = "https://github.com/example/project"
    with pytest.raises(ParseException):
        parser.search_url(f"{url}/issues/1")
    http.get.side_effect = [
        body_response(
            '<meta property="og:image" content="https://opengraph.githubassets.com/code/example/project">'
        )
    ]
    result = await parser.parse(*parser.search_url(url))
    assert result.title == "example/project"
    assert len(result.img_contents) == 1
    (group,) = result.send_groups
    assert group.contents == result.img_contents
    assert group.render_card is False


@pytest.mark.asyncio
async def test_public_page_rejects_untrusted_redirect(make_parser, http, response):
    parser = make_parser(WeChatArticleParser)
    http.get.side_effect = [
        response(
            status=302, headers={"Location": "https://example.invalid/s/elsewhere"}
        )
    ]
    with pytest.raises(ContentUnavailableError):
        await parser.parse(*parser.search_url("https://mp.weixin.qq.com/s/original"))
    http.get.assert_called_once()


@pytest.mark.asyncio
async def test_wechat_article_reports_verification_redirect(
    make_parser, http, response
):
    parser = make_parser(WeChatArticleParser)
    http.get.side_effect = [
        response(status=302, headers={"Location": "/mp/wappoc_appmsgcaptcha?fixture=1"})
    ]
    with pytest.raises(VerificationRequiredError):
        await parser.parse(*parser.search_url("https://mp.weixin.qq.com/s/original"))
    http.get.assert_called_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("with_id", [True, False])
async def test_qqchannel_routes_card_and_has_preview_fallback(
    make_parser, http, body_response, with_id
):
    parser = make_parser(QQChannelParser)
    service = ParserService(parser.cfg)
    service._parsers[parser.platform.name] = parser
    share_url = "https://pd.qq.com/qqweb/qunpro/share?contentID=PUBLIC"
    card = extract_qqchannel_card(
        json.dumps(
            {
                "meta": {
                    "feed": {
                        "jumpUrl": share_url,
                        "title": "Preview",
                        "cover": "https://channel.qpic.cn/cover",
                        "busiData": json.dumps(
                            {"share_biz_data": {"feed_id": "B_public123"}}
                        )
                        if with_id
                        else "",
                    }
                }
            }
        )
    )
    assert card is not None
    http.post.side_effect = [
        body_response(
            json.dumps(
                {
                    "retcode": 0,
                    "data": {
                        "feed": {
                            "title": {
                                "contents": [{"text_content": {"text": "Full title"}}]
                            },
                            "contents": {
                                "contents": [{"text_content": {"text": "Full body"}}]
                            },
                            "images": [{"url": "https://channel.qpic.cn/detail"}],
                            "videos": [{"play_url": "https://video.qq.com/clip.mp4"}],
                        }
                    },
                }
            )
        )
    ]
    result = await service.parse_message(card.url, "test-session", channel_card=card)
    assert result and result.title == ("Full title" if with_id else "Preview")
    if with_id:
        assert result.text == "Full body"
        assert result.img_contents and result.video_contents
        assert http.post.call_args.kwargs["json"]["feedId"] == "B_public123"
    else:
        assert len(result.img_contents) == 1
        http.post.assert_not_called()
    assert await service.parse_message(card.url, "test-session") is None


@pytest.mark.asyncio
async def test_bilibili_episode_returns_introduction(make_parser, http, response):
    parser = make_parser(
        BilibiliParser, video_quality="_720P", video_codec_list=["AVC"]
    )
    url = "https://www.bilibili.com/bangumi/play/ep812"
    http.get.side_effect = [
        response(
            {
                "code": 0,
                "result": {
                    "season_title": "Season",
                    "evaluate": "Synopsis",
                    "episodes": [{"id": 812, "long_title": "Episode"}],
                },
            }
        )
    ]
    result = await parser.parse(*parser.search_url(url))
    assert result.title == "Season  Episode"
    assert result.text == "Synopsis"
    assert result.bangumi.episode.id == 812
    assert not result.video_contents
    assert http.get.call_args.kwargs["params"] == {"ep_id": 812}


@pytest.mark.asyncio
async def test_bilibili_episode_uses_episode_stats_and_season_audience(make_parser, monkeypatch):
    parser = make_parser(BilibiliParser, video_quality="_720P", video_codec_list=["AVC"])
    season = {
        "season_id": 888,
        "season_title": "Season",
        "stat": {"views": 55000, "likes": 6000, "danmakus": 1200},
        "episodes": [{"id": 812, "aid": 21, "cid": 22, "long_title": "Episode"}],
    }

    async def get(path, referer, *, params):
        if path == "/pgc/view/web/season":
            return {"code": 0, "result": season}
        if path == "/pgc/season/episode/web/info" and params == {"ep_id": 812}:
            return {"code": 0, "data": {"stat": {"view": 623, "dm": 42, "like": 78}}}
        return {"code": 0, "data": {}}

    monkeypatch.setattr(parser.bangumi, "_get", get)
    monkeypatch.setattr("data.plugins.astrbot_plugin_parser.core.parsers.bilibili.bangumi.fetch_danmaku", AsyncMock(return_value=[]))
    comments = AsyncMock(return_value={"replies": [{
        "reply_control": {"location": "IP属地：广西"},
        "replies": [{"reply_control": {"location": "IP属地：浙江"}}],
    }]})
    monkeypatch.setattr("data.plugins.astrbot_plugin_parser.core.parsers.bilibili.bangumi.get_comments_lazy", comments)
    result = await parser.bangumi.preview("ep", 812)
    details = result.bilibili
    assert comments.await_args.args[0] == 21
    assert details.comments[0].location == "IP属地：广西"
    assert details.comments[0].replies[0].location == "IP属地：浙江"
    assert (details.views, details.danmaku, details.likes) == (623, 42, 78)
    assert details.bangumi_overview.audience.startswith("5.5 万播放")


@pytest.mark.asyncio
async def test_douyin_live_falls_back_to_public_page(
    make_parser, http, response, body_response
):
    parser = make_parser(DouyinParser)
    payload = json.dumps(
        [
            1,
            "7:"
            + json.dumps(
                {
                    "data": {
                        "room": {
                            "title": "Live room",
                            "status": 2,
                            "owner": {"nickname": "Host"},
                        }
                    }
                }
            ),
        ]
    )
    http.get.side_effect = [
        response({}),
        body_response(f"<script>self.__rsc_f.push({payload})</script>"),
    ]
    result = await parser.parse(*parser.search_url("https://live.douyin.com/98765"))
    assert result.title == "Live room"
    assert result.author and result.author.name == "Host"
    assert not result.video_contents
