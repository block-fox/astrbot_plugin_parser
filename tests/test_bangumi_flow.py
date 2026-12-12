"""Exercise the numbered episode menu and the on-demand download policies."""

from contextlib import asynccontextmanager
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from bilibili_api.video import VideoCodecs, VideoQuality

from data.plugins.astrbot_plugin_parser import main as parser_main
from data.plugins.astrbot_plugin_parser.main import ParserPlugin
from data.plugins.astrbot_plugin_parser.core.exception import DownloadException, SizeLimitException
from data.plugins.astrbot_plugin_parser.core.models import MediaSource, VideoContent
from data.plugins.astrbot_plugin_parser.core.models.bilibili import BangumiEpisode, BangumiSelection
from data.plugins.astrbot_plugin_parser.core.parsers.bilibili import BilibiliParser
from data.plugins.astrbot_plugin_parser.core.parsers.bilibili.bangumi import BangumiDownloadOption
from data.plugins.astrbot_plugin_parser.core.parsers.bilibili.parser import VideoStreams


EPISODE = BangumiEpisode(1, "1", "第一集", "", "会员", 4, 5, "", 21 * 60, None, True)


@pytest.mark.asyncio
async def test_bangumi_menu_is_scoped_and_returns_to_download_prompt(monkeypatch):
    plugin = ParserPlugin.__new__(ParserPlugin)
    plugin.cfg = SimpleNamespace(
        search=SimpleNamespace(timeout=60),
        rules=SimpleNamespace(whitelist=[], blacklist=[]),
    )
    clock = Mock(return_value=100)
    monkeypatch.setattr(parser_main, "monotonic", clock)
    plugin.bangumi_menus = {}
    plugin.bangumi_downloads = {}
    plugin.sender = SimpleNamespace(
        search_selections=SimpleNamespace(cancel=AsyncMock()),
        send_parse_result=AsyncMock(return_value=True),
    )
    plugin.search_renderer = SimpleNamespace(render_bangumi_episodes=AsyncMock(return_value=b"grid"))
    other = replace(EPISODE, id=2, number="2", title="第二集")
    first_result = SimpleNamespace(bangumi=BangumiSelection("番剧", EPISODE, (EPISODE, other)))
    next_result = SimpleNamespace(bangumi=replace(first_result.bangumi, episode=other))
    downloaded = object()
    option = BangumiDownloadOption("720P 高清", VideoStreams(("video",)))
    oversized = BangumiDownloadOption("4K 超高清", VideoStreams(("large-video",)))
    bangumi = SimpleNamespace(
        download_options=AsyncMock(return_value=(oversized, option)),
        estimate_download=AsyncMock(side_effect=[1100 * parser_main.MIB, 42 * parser_main.MIB, 42 * parser_main.MIB]),
        max_size=1024 * parser_main.MIB,
        download=AsyncMock(return_value=downloaded),
    )
    plugin.service = SimpleNamespace(
        parse_url=AsyncMock(return_value=next_result),
        bangumi=Mock(return_value=bangumi),
        search_thumbnail=Mock(),
    )

    def event(sender):
        return Mock(
            unified_msg_origin="group", get_sender_id=Mock(return_value=sender),
            send=AsyncMock(), plain_result=Mock(side_effect=lambda text: text),
        )

    owner, stranger = event("requester"), event("other")
    assert await plugin._send_chat_result(owner, first_result)
    owner.send.assert_awaited_once_with("若要下载本集请回 1，查看其他剧集请回 2")
    assert not await plugin._handle_bangumi_reply(stranger, "2")
    assert await plugin._handle_bangumi_reply(owner, "2")
    plugin.search_renderer.render_bangumi_episodes.assert_awaited_once()
    assert await plugin._handle_bangumi_reply(owner, "2")
    plugin.service.parse_url.assert_awaited_once_with(other.url)
    owner.send.assert_awaited_with("若要下载本集请回 1，查看其他剧集请回 2")
    clock.return_value += 90
    owner.message_str = "1"

    async def download(_episode, _option):
        assert owner.send.await_args.args[0].startswith("正在开始下载")
        return downloaded

    bangumi.download.side_effect = download
    await plugin.on_bangumi_reply(owner)
    bangumi.download_options.assert_awaited_once_with(other)
    assert "2. 720P 高清" in owner.send.await_args.args[0]
    bangumi.estimate_download.assert_not_awaited()
    bangumi.download.assert_not_awaited()
    assert await plugin._handle_bangumi_reply(owner, "1")
    assert "预计 1,100.0 MiB" in owner.send.await_args.args[0]
    assert "超过 1,024 MiB 上限" in owner.send.await_args.args[0]
    assert await plugin._handle_bangumi_reply(owner, "确认下载")
    bangumi.download.assert_not_awaited()
    assert await plugin._handle_bangumi_reply(owner, "2")
    assert "预计 42.0 MiB" in owner.send.await_args.args[0]
    assert not await plugin._handle_bangumi_reply(stranger, "确认下载")
    bangumi.download.assert_not_awaited()
    assert await plugin._handle_bangumi_reply(owner, "取消下载")
    assert not await plugin._handle_bangumi_reply(owner, "确认下载")
    bangumi.download.assert_not_awaited()
    assert await plugin._handle_bangumi_reply(owner, "1")
    assert await plugin._handle_bangumi_reply(owner, "2")
    assert await plugin._handle_bangumi_reply(owner, "确认下载")
    await plugin.bangumi_downloads[plugin._bangumi_key(owner)][1]
    bangumi.download.assert_awaited_once_with(other, option)
    plugin.sender.send_parse_result.assert_awaited_with(owner, downloaded)
    clock.return_value += parser_main.BANGUMI_MENU_SECONDS + 1
    await plugin.on_bangumi_reply(owner)
    owner.send.assert_awaited_with("番剧选单已过期，请重新发送番剧链接")
    bangumi.download.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("membership", [0, 1])
@pytest.mark.parametrize("single", [None, "duration", "size"])
async def test_bangumi_download_checks_account_and_independent_limits(
    make_parser_config, monkeypatch, tmp_path, membership, single
):
    config = make_parser_config(
        "bilibili", video_quality="_4K", video_codec_list=["AVC"], video_low_quality="_1080P",
    )
    parser = BilibiliParser(config)
    bangumi = parser.bangumi
    high = VideoStreams(("high",), quality=VideoQuality._4K, codec=VideoCodecs.AVC)
    low = VideoStreams(("low",), quality=VideoQuality._1080P, codec=VideoCodecs.AVC)
    credential = Mock(has_sessdata=Mock(return_value=True), get_cookies=Mock(return_value={"SESSDATA": "token"}))

    async def account_cookie(_self):
        return credential

    monkeypatch.setattr(type(parser.login), "credential", property(account_cookie))
    monkeypatch.setattr(bangumi, "_get", AsyncMock(return_value={
        "code": 0, "data": {"isLogin": True, "vipStatus": membership},
    }))
    playback = AsyncMock(return_value={})
    monkeypatch.setattr(bangumi, "_playback", playback)
    monkeypatch.setattr(parser, "_select_streams", lambda data, quality: high if quality == VideoQuality._4K else low)
    path = tmp_path / "video.mp4"
    path.write_bytes(b"video")
    variant = Mock(return_value=VideoContent(MediaSource.from_path(path)))
    monkeypatch.setattr(bangumi, "_variant", variant)
    bangumi.high_only_size = path.stat().st_size if single == "size" else 0
    bangumi.high_only_duration = EPISODE.duration if single == "duration" else 0

    if membership == 0:
        with pytest.raises(DownloadException, match="没有大会员"):
            await bangumi.download(EPISODE)
        playback.assert_not_awaited()
    else:
        result = await bangumi.download(EPISODE)
        assert len(result.send_groups) == (2 if single else 3)
        assert result.merge_video_messages
        assert result.media_max_size > config.max_size
        assert variant.call_count == (1 if single else 2)


@pytest.mark.asyncio
async def test_bangumi_checks_combined_track_size_before_downloading(make_parser_config):
    parser = BilibiliParser(make_parser_config(
        "bilibili", video_quality="_720P", video_codec_list=["AVC"],
    ))
    bangumi = parser.bangumi
    bangumi.max_size = 100
    streams = VideoStreams(("video",), ("audio",))
    track_sizes = {"video": 92, "audio": 9}

    @asynccontextmanager
    async def get(url, *, headers):
        assert headers["Range"] == "bytes=0-0"
        yield SimpleNamespace(
            status=206, headers={"Content-Range": f"bytes 0-0/{track_sizes[url]}"},
        )

    bangumi.downloader._client = SimpleNamespace(get=get)
    with pytest.raises(SizeLimitException):
        await bangumi._check_track_sizes(streams)
    track_sizes["video"] = 91
    await bangumi._check_track_sizes(streams)
