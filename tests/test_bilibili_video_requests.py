"""Verify the OneBot forward, quote routing, and deferred Bilibili media."""

from asyncio import Event, gather, wait_for
from base64 import b64decode
from io import BytesIO
from dataclasses import replace
from types import MethodType, SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock

import pytest
from aiocqhttp.exceptions import ActionFailed, NetworkError
from astrbot.api.event import MessageChain
from astrbot.core.message.components import Plain, Reply, Video
from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_message_event import AiocqhttpMessageEvent
from astrbot.core.star.star_handler import star_handlers_registry
from bilibili_api.video import VideoQuality
from PIL import Image as PillowImage
from data.plugins.astrbot_plugin_parser.core import sender as delivery
from data.plugins.astrbot_plugin_parser.core.config import PluginConfig
from data.plugins.astrbot_plugin_parser.core.downloaders.progress import current_download
from data.plugins.astrbot_plugin_parser.core.exception import DownloadException, SizeLimitException
from data.plugins.astrbot_plugin_parser.core.models import (
    MediaSource,
    ParseResult,
    Platform,
    SendGroup,
    VideoContent,
)
from data.plugins.astrbot_plugin_parser.core.models.bilibili import (
    BangumiEpisode,
    BangumiSelection,
    BilibiliDetails,
    BilibiliVideo,
)
from data.plugins.astrbot_plugin_parser.core.parsers.bilibili.danmaku import _Timeline
from data.plugins.astrbot_plugin_parser.core.parsers.bilibili.download import parse_download_args
from data.plugins.astrbot_plugin_parser.core.parsers.bilibili.parser import (
    BilibiliParser,
    VideoDownloadOption,
    VideoStreams,
)
from data.plugins.astrbot_plugin_parser.core.service import ParserService
from data.plugins.astrbot_plugin_parser.core.utils import video_delivery
from data.plugins.astrbot_plugin_parser.main import ParserPlugin

PART = BilibiliVideo("BV1wHCNz1EhS", 1, 123, 45)
HD = VideoDownloadOption("1080P 全高清", VideoStreams(("hd",), ("audio",), VideoQuality._1080P))
SD = VideoDownloadOption("720P 高清", VideoStreams(("sd",), ("audio",), VideoQuality._720P))


async def reply(plugin, event, text, quote=None):
    event.message_str = text
    chain = [Plain(text)]
    if quote is not None:
        chain.insert(0, Reply(id=quote))
    event.get_messages.return_value = chain
    await plugin.on_bangumi_reply(event)


@pytest.fixture
def setup_chat(make_parser_config):
    cfg = make_parser_config(
        "bilibili", video_quality="_4K", video_low_quality="_1080P", video_codec_list=["AVC"]
    )
    cfg.rules.whitelist = []
    cfg.rules.blacklist = []
    cfg.rules.require_at_in_group = True
    cfg.context = SimpleNamespace(get_config=lambda origin: {"wake_prefix": ["-", "惠惠"]})
    cfg.send.show_download_fail_tip = True
    service = ParserService(cfg)
    parser = BilibiliParser(cfg)
    service._parsers["bilibili"] = parser
    plugin = ParserPlugin.__new__(ParserPlugin)
    plugin.cfg = cfg
    plugin.service = service
    plugin.sender = delivery.MessageSender(cfg, service)
    plugin.bilibili_menus = {}
    plugin.bangumi_downloads = {}
    plugin.video_requests = {}
    event = Mock(spec=AiocqhttpMessageEvent)
    event.unified_msg_origin = "onebot:Group:100"
    event.get_self_id.return_value = "101"
    event.get_group_id.return_value = "100"
    event.get_sender_id.return_value = "102"
    event.get_extra.return_value = None
    event.is_admin.return_value = False
    event.is_private_chat.return_value = False
    event.bot = Mock(call_action=AsyncMock(return_value={"message_id": -4}))
    event.plain_result.side_effect = lambda s: s
    event.chain_result.side_effect = MessageChain
    return plugin, parser, event


@pytest.mark.asyncio
async def test_chat_uses_one_720p_video_and_routes_exact_quote(setup_chat, monkeypatch, tmp_path):
    plugin, parser, event = setup_chat
    original_load = AsyncMock()
    variants = [VideoContent(MediaSource(original_load)) for _ in range(2)]
    result = parser.result(
        title="标题",
        contents=variants,
        bilibili=BilibiliDetails(PART.bvid, 1, 1, 1, 0, 0, 0, 0, 0, video=PART),
        send_groups=[SendGroup(copy_card_text=True), *(SendGroup([v]) for v in variants)],
    )
    path = tmp_path / "720.mp4"
    path.write_bytes(b"video")
    monkeypatch.setattr(parser, "_get_video", AsyncMock())
    monkeypatch.setattr(parser, "_video_source", Mock(return_value=MediaSource.from_path(path)))
    monkeypatch.setattr(delivery, "transcode_video_audio_to_lc", AsyncMock(return_value=path))
    monkeypatch.setattr(parser, "requested_video", AsyncMock())
    monkeypatch.setattr(parser, "download_options", AsyncMock(side_effect=[(HD, SD), (HD,)]))
    monkeypatch.setattr(parser, "estimate_download", AsyncMock(return_value=2 * 1024 * 1024))
    assert await plugin._send_chat_result(event, result)
    event.send.assert_not_awaited()
    original_load.assert_not_awaited()
    assert parser._video_source.call_args.args[1:] == (PART.bvid, 1, 45, VideoQuality._720P)
    assert event.bot.call_action.await_args.args == ("send_group_forward_msg",)
    messages = event.bot.call_action.await_args.kwargs["messages"]
    nodes = [m["data"]["content"][0] for m in messages]
    assert [n["type"] for n in nodes] == ["node", "video", "text", "text"]
    assert (
        nodes[-2]["data"]["text"]
        == "需要更高清的视频，引用这条消息回复1，需要有弹幕的回复2（不需要@机器人）"
    )
    assert "-开启解析" in nodes[-1]["data"]["text"] and "-关闭解析" in nodes[-1]["data"]["text"]
    assert len(result.video_contents) == 2
    plugin.sender.send_parse_result = AsyncMock(return_value=True)
    event.message_str = "2"
    for chain in ([Plain("2")], [Reply(id=5), Plain("2")]):
        event.get_messages.return_value = chain
        await plugin.on_bangumi_reply(event)
    event.stop_event.assert_not_called()
    parser.requested_video.assert_not_awaited()
    event.get_messages.return_value = [Reply(id="-4"), Plain(" 2 ")]
    event.unified_msg_origin = "other"
    await plugin.on_bangumi_reply(event)
    assert not plugin.video_requests
    event.unified_msg_origin = "onebot:Group:100"
    # A newer result in the same group must not replace the quoted part.
    plugin.sender.previews[(event.unified_msg_origin, "6")] = (float("inf"), replace(PART, cid=456))
    await plugin.on_bangumi_reply(event)
    parser.download_options.assert_awaited_once_with(PART, danmaku=True)
    assert "请选择弹幕版画质" in event.send.await_args.args[0]
    assert "2. 720P 高清" in event.send.await_args.args[0]
    assert not plugin.video_requests
    parser.estimate_download.assert_not_awaited()
    await reply(plugin, event, "确认下载")
    assert "请先回复画质编号" in event.send.await_args.args[0]
    await reply(plugin, event, "1")
    parser.estimate_download.assert_awaited_once_with(HD)
    assert "预计 2.0 MiB" in event.send.await_args.args[0]
    assert "压制弹幕" in event.send.await_args.args[0]
    assert not plugin.video_requests
    parser.requested_video.assert_not_awaited()
    event.get_sender_id.return_value = "103"
    await reply(plugin, event, "确认下载")
    assert not plugin.video_requests
    event.get_sender_id.return_value = "102"
    await reply(plugin, event, "确认下载")
    await reply(plugin, event, "确认下载")
    await gather(*(request.task for request in plugin.video_requests.values()))
    parser.requested_video.assert_awaited_once_with(PART, HD, danmaku=True)
    await reply(plugin, event, "1", quote=-4)
    assert "请选择下载画质" in event.send.await_args.args[0]
    assert not plugin.video_requests
    await reply(plugin, event, "1")
    assert "确认下载" in event.send.await_args.args[0]
    assert not plugin.video_requests
    await reply(plugin, event, "确认下载")
    await gather(*(request.task for request in plugin.video_requests.values()))
    parser.requested_video.assert_awaited_with(PART, HD, danmaku=False)
    plugin.sender.previews[(event.unified_msg_origin, "-4")] = (0, PART)
    await reply(plugin, event, "2", quote=-4)
    assert "过期" in event.send.await_args.args[0]
    assert parser.requested_video.await_count == 2


@pytest.mark.asyncio
async def test_episode_prompt_in_forward_and_confirmed_danmaku(setup_chat, monkeypatch):
    plugin, parser, event = setup_chat
    event.is_private_chat.return_value = True
    episode = BangumiEpisode(1, "1", "标题", "", "", 42, 43, "", 45, None, False)
    selection = BangumiSelection("番剧", episode, (episode,))
    result = parser.result(
        title="标题", bangumi=selection, send_groups=[SendGroup(copy_card_text=True)]
    )
    assert await plugin._send_chat_result(event, result)
    assert event.bot.call_action.await_args.args == ("send_private_forward_msg",)
    msg = event.bot.call_action.await_args.kwargs["messages"]
    assert msg[-1]["data"]["content"][0]["data"]["text"] == delivery.BANGUMI_PROMPT
    event.send.assert_not_awaited()
    assert not plugin.bilibili_menus
    option = VideoDownloadOption("720P", VideoStreams(("stream",)))
    monkeypatch.setattr(parser.bangumi, "download_options", AsyncMock(return_value=(option,)))
    monkeypatch.setattr(parser.bangumi, "estimate_download", AsyncMock(return_value=1024))
    monkeypatch.setattr(parser.bangumi, "download", AsyncMock())
    plugin.sender.send_parse_result = AsyncMock(return_value=True)
    plugin.search_renderer = SimpleNamespace(
        render_bangumi_episodes=AsyncMock(return_value=b"grid")
    )
    event.get_messages.return_value = [Reply(id=-4), Plain("3")]
    await plugin.on_bangumi_reply(event)
    plugin.search_renderer.render_bangumi_episodes.assert_awaited_once()
    event.get_messages.return_value = [Reply(id=-4), Plain("2")]
    await plugin.on_bangumi_reply(event)
    assert "弹幕版画质" in event.send.await_args.args[0]
    event.message_str = "1"
    event.get_messages.return_value = [Reply(id=86, sender_id="999"), Plain("1")]
    await plugin.on_bangumi_reply(event)
    parser.bangumi.estimate_download.assert_not_awaited()
    event.get_messages.return_value = [Plain("1")]
    await plugin.on_bangumi_reply(event)
    assert "确认下载" in event.send.await_args.args[0]
    parser.bangumi.download.assert_not_awaited()
    event.message_str = "确认下载"
    await plugin.on_bangumi_reply(event)
    await plugin.bangumi_downloads[plugin._bilibili_key(event)][1]
    parser.bangumi.download.assert_awaited_once_with(episode, option, danmaku=True)
    assert not plugin.bilibili_menus


@pytest.mark.asyncio
async def test_video_menu_filters_by_mode_and_codec_without_downloading(setup_chat, monkeypatch):
    _, parser, _ = setup_chat
    data = {"video_info": {"dash": {"video": [
        {"id": quality.value} for quality in (
            VideoQuality._8K, VideoQuality._4K, VideoQuality._1080P, VideoQuality._720P,
        )
    ]}}}
    video = SimpleNamespace(get_download_url=AsyncMock(return_value=data))
    monkeypatch.setattr(parser, "_get_video", AsyncMock(return_value=video))
    # A 4K stream is advertised but unsupported by the configured codec.
    def select(data, quality):
        return SD.streams if quality == VideoQuality._720P else HD.streams

    monkeypatch.setattr(parser, "_select_streams", Mock(side_effect=select))
    monkeypatch.setattr(parser, "_variant_source", Mock())
    assert await parser.download_options(PART, danmaku=True) == (HD, SD)
    video.get_download_url.assert_awaited_once_with(page_index=1)
    assert await parser.download_options(PART, danmaku=False) == (HD,)
    parser._select_streams.side_effect = None
    parser._select_streams.return_value = SD.streams
    with pytest.raises(DownloadException, match="没有可用的更高清"):
        await parser.download_options(PART, danmaku=False)
    assert await parser.download_options(PART, danmaku=True) == (SD,)
    parser._variant_source.assert_not_called()


@pytest.mark.asyncio
async def test_oversize_reselection_cancellation_and_switching_modes(setup_chat, monkeypatch):
    plugin, parser, event = setup_chat
    plugin.sender.previews[(event.unified_msg_origin, "5")] = (float("inf"), PART)
    monkeypatch.setattr(parser, "download_options", AsyncMock(return_value=(HD, SD)))
    monkeypatch.setattr(parser, "estimate_download", AsyncMock(side_effect=[1000, plugin.cfg.max_size + 1, None]))
    monkeypatch.setattr(parser, "requested_video", AsyncMock())
    await reply(plugin, event, "2", quote=5)
    await reply(plugin, event, "2")
    await reply(plugin, event, "9")
    assert "画质编号无效" in event.send.await_args.args[0]
    await reply(plugin, event, "确认下载")
    assert "请先回复画质编号" in event.send.await_args.args[0]
    await reply(plugin, event, "1")
    assert "超过 10 MiB 上限" in event.send.await_args.args[0]
    await reply(plugin, event, "确认下载")
    assert "请先回复画质编号" in event.send.await_args.args[0]
    await reply(plugin, event, "2")
    assert "暂未提供媒体大小" in event.send.await_args.args[0]
    await reply(plugin, event, "1", quote=5)
    await reply(plugin, event, "确认下载")
    assert "请先回复画质编号" in event.send.await_args.args[0]
    await reply(plugin, event, "取消下载")
    await reply(plugin, event, "确认下载")
    assert not plugin.bilibili_menus and not plugin.video_requests
    parser.requested_video.assert_not_awaited()


@pytest.mark.asyncio
async def test_confirmed_danmaku_uses_selected_stream_and_audio_without_downgrade(
    setup_chat, monkeypatch, tmp_path,
):
    _, parser, _ = setup_chat
    video = Mock()
    monkeypatch.setattr(parser, "_get_video", AsyncMock(return_value=video))
    monkeypatch.setattr(parser.danmaku, "render", AsyncMock(return_value=tmp_path / "dm.mp4"))
    path = tmp_path / "1080.mp4"
    path.write_bytes(b"test")
    merge = AsyncMock(return_value=path)
    monkeypatch.setattr(parser.downloader, "download_av_and_merge", merge)
    monkeypatch.setattr(
        "data.plugins.astrbot_plugin_parser.core.parsers.bilibili.parser.transcode_video_audio_to_lc",
        AsyncMock(return_value=path),
    )
    result = await parser.requested_video(PART, HD, danmaku=True)
    assert result.send_video_directly
    assert "1080P" in result.send_groups[1].label
    assert merge.await_args.args == ("hd", "audio")
    parser.danmaku.render.assert_awaited_once_with(video, PART.cid, path, parser.cfg.max_size)
    merge.side_effect = SizeLimitException()
    with pytest.raises(SizeLimitException):
        await parser.requested_video(PART, HD, danmaku=False)
    assert merge.await_count == 2


def test_danmaku_lanes_color_timing_and_literal_text():
    timeline = _Timeline(1280, 720)
    item = SimpleNamespace(
        dm_time=360.25, mode=1, color="ff0000", font_size=25, text="测试{\\pos(0,0)}\n下一行"
    )
    line = timeline.line(item, 400)
    assert "0:06:00.25" in line and r"\move(1280,4," in line
    assert r"\1c&H0000ff&" in line and r"\pos" not in line and line.count("\n") == 1
    item.mode = 5
    assert r"\an8\pos(640,52)" in timeline.line(item, 400)
    item.mode = 4
    assert r"\an8\pos(640,676)" in timeline.line(item, 400)
    item.mode = 6
    assert r"\move(-" in timeline.line(item, 400)
    assert not timeline.line(item, 300)


@pytest.mark.asyncio
async def test_rejected_video_node_keeps_quotable_chat_record(setup_chat, tmp_path):
    plugin, _, event = setup_chat
    event.send = AsyncMock()
    event.chain_result.side_effect = MessageChain
    event.should_call_llm = Mock()
    event.message_obj = SimpleNamespace(raw_message={})
    event.bot.call_action.side_effect = [
        delivery.ActionFailed(
            {"retcode": 1400, "message": "video segment is not supported inside a forward node"}
        ),
        {"message_id": -25},
    ]
    path = tmp_path / "video.mp4"
    path.write_bytes(b"video")
    video = Video.fromFileSystem(str(path))
    result = ParseResult(
        Platform("bilibili", "B站"),
        bilibili=BilibiliDetails(PART.bvid, 1, 1, 1, 0, 0, 0, 0, 0, video=PART),
    )
    chains = [[Plain("解析卡片")], [video], [Plain(delivery.VIDEO_PROMPT)]]
    assert await plugin.sender._send_merged_result(event, result, chains)
    assert event.bot.call_action.await_count == 2
    retry = event.bot.call_action.await_args_list[1].kwargs["messages"]
    assert all("video" not in node["data"]["content"][0]["type"] for node in retry)
    assert any(
        delivery.VIDEO_PROMPT in node["data"]["content"][0]["data"].get("text", "")
        for node in retry
    )
    assert plugin.sender.previews[(event.unified_msg_origin, "-25")][1] == PART
    assert event.send.await_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(("retries", "failures", "attempts"), [(None, 3, 4), (1, 3, 2), (0, 1, 1)])
async def test_requested_video_retry_only_resends_native_video(
    setup_chat, monkeypatch, tmp_path, retries, failures, attempts
):
    plugin, parser, event = setup_chat
    plugin.cfg.send.always_forward = True
    plugin.cfg.send.video_retry_times = retries
    path = tmp_path / "download.mp4"
    path.write_bytes(b"video")
    monkeypatch.setattr(delivery, "sleep", AsyncMock())
    monkeypatch.setattr(delivery, "transcode_video_audio_to_lc", AsyncMock(return_value=path))
    monkeypatch.setattr(parser, "_get_video", AsyncMock())
    download = AsyncMock(return_value=path)
    monkeypatch.setattr(parser, "_download_selected", download)
    monkeypatch.setattr(parser, "download_options", AsyncMock(return_value=(HD,)))
    monkeypatch.setattr(parser, "estimate_download", AsyncMock(return_value=1024))
    sent = []

    async def send_video(action, **params):
        assert action == "send_group_msg"
        video, = params["message"]
        assert video["type"] == "video"
        sent.append(video)
        if len(sent) <= failures:
            raise ActionFailed({"retcode": 1400, "wording": "invalid source"})
        return {"message_id": -10}

    event.bot.call_action.side_effect = send_video
    plugin.sender.previews[(event.unified_msg_origin, "5")] = (float("inf"), PART)
    await reply(plugin, event, "1", quote=5)
    await reply(plugin, event, "1")
    await reply(plugin, event, "确认下载")
    await gather(*(request.task for request in plugin.video_requests.values()))
    download.assert_awaited_once()
    assert len(sent) == attempts
    failure = any("发送失败" in str(call.args[0]) for call in event.send.await_args_list)
    assert failure is (failures >= attempts)


@pytest.mark.asyncio
@pytest.mark.parametrize("private, outcome, elapsed, duration", [
    (False, "delayed", 192, "3 分钟 12 秒"),
    (True, "delayed", 4560, "1 小时 16 分钟"),
    (False, "receipt", 12, "12 秒"),
    (False, "empty_receipt", 192, "3 分钟 12 秒"),
    (False, "adapter_timeout", 192, "3 分钟 12 秒"),
    (False, "uncertain", 192, ""),
    (False, "notice_error", 12, "12 秒"),
])
async def test_download_receipt_uses_confirmation_and_final_artifact(
    setup_chat, monkeypatch, tmp_path, private, outcome, elapsed, duration,
):
    plugin, parser, event = setup_chat
    event.is_private_chat.return_value = private
    event.message_obj = SimpleNamespace(message_id=-90)
    original = tmp_path / "input.mp4"
    original.write_bytes(b"video")
    final = tmp_path / "finished.mp4"
    final.write_bytes(b"final" * 256_000)
    monkeypatch.setattr(delivery, "transcode_video_audio_to_lc", AsyncMock(return_value=final))
    monkeypatch.setattr(parser, "_download_selected", AsyncMock(return_value=original))
    monkeypatch.setattr(parser, "download_options", AsyncMock(return_value=(HD,)))
    monkeypatch.setattr(parser, "estimate_download", AsyncMock(return_value=1024))
    monkeypatch.setattr(delivery, "time", lambda: 1000)
    monkeypatch.setattr(video_delivery, "CONFIRM_SECONDS", 0.01 if outcome == "uncertain" else 5)
    monkeypatch.setattr(video_delivery, "POLL_INTERVAL", 0)
    url = "https://multimedia.nt.qq.com.cn/download?fileid=example"
    history_calls = 0
    target = {"user_id": "102"} if private else {"group_id": "100"}
    event_fields = {"message_type": "private", "target_id": 102} if private else {"group_id": 100}
    video_source = final.resolve().as_uri()

    def message(mid, *, sender=101, time=1001, file=video_source):
        return {"message_id": mid, "user_id": sender, "time": time, **event_fields,
                "message": [{"type": "video", "data": {"file": file}}]}

    async def match_sample(_session, candidate, size, samples):
        assert size == final.stat().st_size
        assert all(final.read_bytes()[offset:offset+len(sample)] == sample for offset, sample in samples.items())
        return True if candidate == url else None

    async def action(name, **params):
        nonlocal history_calls
        if name == "get_msg":
            assert params == {"self_id": "101", "message_id": -14}
            return {"message": [{"type": "video", "data": {"file": "nya.mp4", "url": url}}]}
        assert params["self_id"] == "101"
        assert all(params[key] == value for key, value in target.items())
        if name.startswith("send_"):
            assert name == ("send_private_msg" if private else "send_group_msg")
            assert params["message"] == [{"type": "video", "data": {"file": video_source}}]
            current_download.get().started_at = 500 - elapsed
            if outcome in {"receipt", "notice_error"}:
                return {"message_id": -12}
            if outcome == "empty_receipt":
                return None
            if outcome == "adapter_timeout":
                raise ActionFailed({"retcode": 100, "wording": "发送消息超时"})
            raise NetworkError("WebSocket API call timeout")
        assert name == ("get_friend_msg_history" if private else "get_group_msg_history")
        assert current_download.get().stage == "正在确认 QQ 投递"
        history_calls += 1
        messages = [message(-11, time=900), message(-12, sender=103), message(-13)]
        if history_calls >= 2 and outcome != "uncertain":
            messages.append(message(-14, file="nya.mp4"))
        return {"messages": messages}

    async def send_notice(message):
        if outcome == "notice_error" and isinstance(message, MessageChain):
            raise RuntimeError("lost notice")

    date = Mock(return_value=500)
    monkeypatch.setattr("data.plugins.astrbot_plugin_parser.main.monotonic", date)
    monkeypatch.setattr(video_delivery, "_matches_qq_video", match_sample)
    event.bot.call_action.side_effect = action
    event.send.side_effect = send_notice
    route = video_delivery.OneBotVideoTarget.from_event(event)
    plugin.sender._video_receipts[(event.unified_msg_origin, route)] = {"-13": delivery.monotonic()}
    plugin.sender.previews[(event.unified_msg_origin, "5")] = (float("inf"), PART)
    await reply(plugin, event, "1", quote=5)
    await reply(plugin, event, "1")
    await reply(plugin, event, "确认下载")
    await gather(*(request.task for request in plugin.video_requests.values()))
    sends = [call for call in event.bot.call_action.await_args_list if call.args[0].startswith("send_")]
    assert len(sends) == 1
    if outcome == "uncertain":
        assert "暂未确认 QQ 投递" in event.send.await_args.args[0]
    else:
        reference, summary = event.send.await_args.args[0].chain
        assert isinstance(reference, Reply) and reference.id == "-90"
        assert summary.text == f"视频下载成功，大小 1.28 MB，耗时 {duration}"
    assert not any("发送失败" in str(call.args[0]) or "处理失败" in str(call.args[0]) for call in event.send.await_args_list)
    if outcome in {"delayed", "empty_receipt", "adapter_timeout"}:
        assert history_calls >= 2


@pytest.mark.asyncio
@pytest.mark.parametrize(("start", "total", "body", "status", "expected"), [
    (12, 24, b"abc", 206, True),
    (12, 24, b"xyz", 206, False),
    (12, 25, b"abc", 206, False),
    (12, 24, b"abc", 200, None),
    (11, 24, b"abc", 206, None),
])
async def test_qq_video_range_sample_comparison(start, total, body, status, expected):
    url = "https://multimedia.nt.qq.com.cn/download?fileid=example"
    response = Mock(
        headers={"Content-Range": f"bytes {start}-{start + 2}/{total}"},
        status=status,
        content=Mock(readexactly=AsyncMock(return_value=body)),
    )
    session = MagicMock()
    session.get.return_value.__aenter__.return_value = response
    assert await video_delivery._matches_qq_video(session, url, 24, {12: b"abc"}) is expected
    session.get.assert_called_once_with(
        url, headers={"Range": "bytes=12-14", "Accept-Encoding": "identity"}, allow_redirects=False,
    )
    session.get.reset_mock()
    assert await video_delivery._matches_qq_video(session, "https://example.net/a", 24, {12: b"abc"}) is None
    session.get.assert_not_called()


@pytest.mark.asyncio
async def test_encoding_progress_is_scoped_to_requester(setup_chat, monkeypatch):
    plugin, parser, event = setup_chat
    started, finish = Event(), Event()

    async def encode(*args, **kwargs):
        progress = current_download.get()
        progress.stage = "正在压制弹幕"
        progress.encoding_duration = 200
        progress.encoded_seconds = 85
        started.set()
        await finish.wait()

    monkeypatch.setattr(parser, "requested_video", encode)
    plugin.sender.send_parse_result = AsyncMock(return_value=True)
    plugin.sender.previews[(event.unified_msg_origin, "5")] = (float("inf"), PART)
    monkeypatch.setattr(parser, "download_options", AsyncMock(return_value=(HD, SD)))
    monkeypatch.setattr(parser, "estimate_download", AsyncMock(return_value=1024))
    await reply(plugin, event, "2", quote=5)
    await reply(plugin, event, "2")
    await reply(plugin, event, "确认下载")
    try:
        await wait_for(started.wait(), 3)
        assert "-下载进度" in event.send.await_args.args[0]
        assert "42.5%" in await anext(plugin.bangumi_download_progress(event))
        event.get_sender_id.return_value = "103"
        assert "42.5%" not in await anext(plugin.bangumi_download_progress(event))
    finally:
        finish.set()
        await gather(*(request.task for request in plugin.video_requests.values()))
    assert not plugin.video_requests


@pytest.mark.asyncio
async def test_group_switch_checks_role_and_applies_to_whole_group(setup_chat):
    plugin, _, event = setup_chat
    plugin.cfg.set_parser_enabled = MethodType(PluginConfig.set_parser_enabled, plugin.cfg)
    event.unified_msg_origin = "onebot:Group:102_100"
    sender = {"role": "member"}
    event.message_obj = SimpleNamespace(raw_message={"sender": sender})
    assert "仅群主" in await anext(plugin.close_parser(event))
    plugin.cfg.save_config.assert_not_called()
    sender["role"] = "admin"
    assert "-开启解析" in await anext(plugin.close_parser(event))
    event.unified_msg_origin = "onebot:Group:103_100"
    assert not plugin._parser_allowed(event)
    event.get_group_id.return_value = "200"
    event.unified_msg_origin = "onebot:Group:103_200"
    assert plugin._parser_allowed(event)
    event.get_group_id.return_value = "100"
    event.unified_msg_origin = "onebot:Group:103_100"
    sender["role"] = "owner"
    assert "已开启" in await anext(plugin.open_parser(event))
    assert plugin._parser_allowed(event)
    sender["role"] = "member"
    event.is_admin.return_value = True
    assert "已关闭" in await anext(plugin.close_parser(event))
    assert plugin.cfg.save_config.call_count == 3


@pytest.mark.asyncio
async def test_help_and_download_command_registration(setup_chat, plugin_dir):
    plugin, _, event = setup_chat
    plugin.cfg.font_path = plugin_dir / "resources" / "HYSongYunLangHeiW-1.ttf"
    handlers = star_handlers_registry.get_handlers_by_module_name(ParserPlugin.__module__)
    commands = {h.handler_name: h.event_filters[0] for h in handlers if h.handler_name in {"parser_help", "bilidown"}}
    assert commands["parser_help"].equals("解析帮助")
    assert commands["parser_help"].equals("parserhelp")
    assert commands["bilidown"].equals("下载b站")
    event.is_at_or_wake_command = True
    for raw, expected in (("bilidown", ""), ("下载b站 ss1 720p 是 3", "ss1 720p 是 3")):
        event.get_message_str.return_value = raw
        assert commands["bilidown"].filter(event, {})
        event.set_extra.assert_called_with("parsed_params", {"args": expected})
    help_message = await anext(plugin.parser_help(event))
    data = b64decode(help_message.chain[0].file.removeprefix("base64://"))
    with PillowImage.open(BytesIO(data)) as image:
        assert image.format == "PNG" and image.height > image.width >= 1000
        image.verify()


@pytest.mark.asyncio
async def test_bilidown_default_and_explicit_part_wait_for_confirmation(setup_chat, monkeypatch):
    plugin, parser, event = setup_chat
    video = SimpleNamespace(get_info=AsyncMock(return_value={
        "bvid": PART.bvid, "title": "标题", "pages": [
            {"cid": 12, "duration": 12, "part": "前篇"},
            {"cid": PART.cid, "duration": PART.duration, "part": "后篇"},
        ],
    }))
    monkeypatch.setattr(parser, "_get_video", AsyncMock(return_value=video))
    monkeypatch.setattr(parser, "video_options", AsyncMock(return_value=(HD, SD)))
    monkeypatch.setattr(parser, "estimate_download", AsyncMock(return_value=1024 * 1024))
    monkeypatch.setattr(parser, "requested_video", AsyncMock())
    plugin.sender.send_parse_result = AsyncMock(return_value=True)
    await plugin.bilidown(event, "av2")
    parser._get_video.assert_awaited_once_with(avid=2)
    summary = event.send.await_args.args[0]
    assert all(label in summary for label in ("前篇", "P1", "720P", "无弹幕", "1.0 MiB", "确认下载"))
    await reply(plugin, event, "取消下载")
    assert not plugin.bilibili_menus and not plugin.video_requests
    await plugin.bilidown(event, f"https://www.bilibili.com/video/{PART.bvid}/?p=2 1080p 是")
    summary = event.send.await_args.args[0]
    assert all(label in summary for label in ("后篇", "P2", "1080P", "压制弹幕", "0:45"))
    parser.requested_video.assert_not_awaited()
    assert not plugin.video_requests
    await reply(plugin, event, "确认下载")
    assert "1080P" in await anext(plugin.bangumi_download_progress(event))
    await gather(*(job.task for job in plugin.video_requests.values()))
    parser.requested_video.assert_awaited_once_with(PART, HD, danmaku=True)
    assert not plugin.bilibili_menus
    await plugin.bilidown(event, f"{PART.bvid} 720P 否 3")
    assert "共 2 个分 P" in event.send.await_args.args[0]
    assert not plugin.bilibili_menus


@pytest.mark.asyncio
async def test_bilidown_guided_md_episode_and_quality_reselection(setup_chat, monkeypatch):
    plugin, parser, event = setup_chat
    season = {"code": 0, "result": {"title": "测试番剧", "episodes": [
        {"id": 11, "title": "1", "long_title": "开篇", "cid": 1},
        {"id": 22, "title": "2", "long_title": "续篇", "cid": 2},
    ]}}
    api = AsyncMock(side_effect=[{"code": 0, "result": {"media": {"season_id": 12}}}, season, season])
    monkeypatch.setattr(parser.bangumi, "_get", api)
    monkeypatch.setattr(parser.bangumi, "download_options", AsyncMock(return_value=(HD, SD)))
    monkeypatch.setattr(parser.bangumi, "estimate_download", AsyncMock(return_value=1024))
    monkeypatch.setattr(parser.bangumi, "download", AsyncMock())
    plugin.sender.send_parse_result = AsyncMock(return_value=True)
    await plugin.bilidown(event, "")
    assert "md" in event.send.await_args.args[0]
    event.get_sender_id.return_value = "999"
    await reply(plugin, event, "md444")
    assert event.send.await_count == 1
    event.get_sender_id.return_value = "102"
    await reply(plugin, event, "https://www.bilibili.com/bangumi/media/md444/")
    assert "清晰度" in event.send.await_args.args[0]
    await reply(plugin, event, "540p")
    assert "清晰度可填" in event.send.await_args.args[0]
    await reply(plugin, event, "4K")
    await reply(plugin, event, "是")
    assert "集数" in event.send.await_args.args[0]
    await reply(plugin, event, "第2集")
    assert api.await_args_list[0].kwargs["params"] == {"media_id": 444}
    assert api.await_args_list[1].kwargs["params"] == {"season_id": 12}
    assert "画质暂不可用" in event.send.await_args.args[0]
    await reply(plugin, event, "确认下载")
    assert "请先回复画质编号" in event.send.await_args.args[0]
    await reply(plugin, event, "2")
    assert all(s in event.send.await_args.args[0] for s in ("第2话", "ep22", "720P", "压制弹幕"))
    assert not plugin.bangumi_downloads
    await reply(plugin, event, "确认下载")
    await plugin.bangumi_downloads[plugin._bilibili_key(event)][1]
    episode = parser.bangumi.download_options.await_args.args[0]
    parser.bangumi.download.assert_awaited_once_with(episode, SD, danmaku=True)
    await plugin.bilidown(event, "ep22")
    assert "第2话" in event.send.await_args.args[0]
    await reply(plugin, event, "取消下载")
    assert not plugin.bilibili_menus


@pytest.mark.asyncio
async def test_bilidown_short_link_and_group_scope(setup_chat, monkeypatch):
    plugin, parser, event = setup_chat
    redirect = AsyncMock(return_value="https://www.bilibili.com/bangumi/play/ss123?from=share")
    monkeypatch.setattr("data.plugins.astrbot_plugin_parser.core.parsers.bilibili.download.resolve_redirect", redirect)
    episode = BangumiEpisode(1, "1", "标题", "", "", 42, 43, "", 45, None, False)
    selection = BangumiSelection("番剧", episode, (episode,))
    monkeypatch.setattr(parser.bangumi, "select_episode", AsyncMock(return_value=selection))
    monkeypatch.setattr(parser.bangumi, "download_options", AsyncMock(return_value=(SD,)))
    monkeypatch.setattr(parser.bangumi, "estimate_download", AsyncMock(return_value=None))
    try:
        await plugin.bilidown(event, "https://b23.tv/example 默认 否")
        parser.bangumi.select_episode.assert_awaited_once_with("ss", 123, None)
        assert "确认下载" in event.send.await_args.args[0]
        await plugin.bilidown(event, "")
        await reply(plugin, event, "取消下载")
        assert not plugin.bilibili_menus
        plugin.cfg.rules.blacklist = [event.unified_msg_origin]
        await plugin.bilidown(event, "https://b23.tv/example")
        assert "未开启解析" in event.send.await_args.args[0]
        redirect.assert_awaited_once()
    finally:
        await parser.close_session()


@pytest.mark.parametrize(("params", "quality", "danmaku", "number"), [
    ("ss1", VideoQuality._720P, False, None),
    ("av170001 1080P60 1 P2", VideoQuality._1080P_60, True, 2),
    ("md99 默认 是 3", VideoQuality._720P, True, 3),
    ("ss1 是 3", VideoQuality._720P, True, 3),
    ("ep22 第2集", VideoQuality._720P, False, 2),
])
def test_bilidown_parameters(params, quality, danmaku, number):
    args = parse_download_args(params.split())
    assert (args.quality, args.danmaku, args.episode) == (quality, danmaku, number)
