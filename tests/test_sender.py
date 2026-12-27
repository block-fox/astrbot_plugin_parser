"""Test how chat delivery handles individual attachment failures."""

from asyncio import CancelledError, Event, create_task, gather, wait_for
from base64 import b64decode
from hashlib import sha256
from typing import cast
from unittest.mock import AsyncMock, Mock

import pytest
from aiocqhttp.exceptions import ActionFailed

from astrbot.api.event import MessageChain
from astrbot.core.message.components import Image, Nodes, Plain, Video
from astrbot.core.platform.astr_message_event import AstrMessageEvent
from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_message_event import (
    AiocqhttpMessageEvent,
)
from data.plugins.astrbot_plugin_parser.core import sender as sender_module
from data.plugins.astrbot_plugin_parser.core.downloaders.progress import DownloadProgress, current_download
from data.plugins.astrbot_plugin_parser.core.exception import ParseException
from data.plugins.astrbot_plugin_parser.core.models import (
    Author,
    ImageContent,
    MediaSource,
    ParseResult,
    Platform,
    SendGroup,
    TextContent,
    VideoContent,
)
from data.plugins.astrbot_plugin_parser.core.models.bilibili import BilibiliComment, BilibiliDetails
from data.plugins.astrbot_plugin_parser.core.service import ParserService
from data.plugins.astrbot_plugin_parser.core.utils import onebot_video


@pytest.mark.asyncio
@pytest.mark.parametrize("show_tip", [True, False])
async def test_send_keeps_remaining_attachments_after_failures(
    make_parser_config, monkeypatch, tmp_path, show_tip
):
    config = make_parser_config("bilibili")
    config.send.forward_threshold = 10
    config.send.show_download_fail_tip = show_tip
    sender = sender_module.MessageSender(config, ParserService(config))

    bad_image, good_image, bad_video, good_video = (
        tmp_path / name for name in ("bad.jpg", "good.jpg", "bad.mp4", "good.mp4")
    )
    for path in (bad_image, good_image, bad_video, good_video):
        path.write_bytes(b"media")

    def build_image(path):
        if path == bad_image:
            raise OSError("image conversion failed")
        return Image.fromFileSystem(str(path))

    async def transcode(path):
        if path == bad_video:
            raise OSError("video conversion failed")
        return path

    monkeypatch.setattr(sender, "_image_from_path", build_image)
    monkeypatch.setattr(sender_module, "transcode_video_audio_to_lc", transcode)
    load = AsyncMock(side_effect=ParseException("download failed"))
    event = Mock(send=AsyncMock(), chain_result=lambda segments: segments)
    result = ParseResult(
        Platform("test", "Test"),
        contents=[
            ImageContent(MediaSource(load)),
            ImageContent(MediaSource.from_path(bad_image)),
            ImageContent(MediaSource.from_path(good_image)),
            VideoContent(MediaSource.from_path(bad_video)),
            VideoContent(MediaSource.from_path(good_video)),
        ],
    )

    assert await sender.send_parse_result(event, result)

    assert event.send.await_count == 2
    chains = [call.args[0] for call in event.send.call_args_list]
    expected = (
        [[Plain, Plain, Image, Plain], [Video]] if show_tip else [[Image], [Video]]
    )
    assert [[type(segment) for segment in chain] for chain in chains] == expected
    assert all(
        sum(isinstance(segment, (Image, Video)) for segment in chain) <= 1
        for chain in chains
    )
    assert [
        segment.file
        for chain in chains
        for segment in chain
        if isinstance(segment, (Image, Video))
    ] == [good_image.as_uri(), good_video.as_uri()]


@pytest.mark.asyncio
async def test_send_prepends_configured_card(make_parser_config, monkeypatch, tmp_path):
    config = make_parser_config("bilibili")
    config.send.render_card = True
    sender = sender_module.MessageSender(config, ParserService(config))
    card_path = tmp_path / "card.png"
    card_path.write_bytes(b"card")
    monkeypatch.setattr(
        sender.renderer, "render_card", AsyncMock(return_value=card_path)
    )
    event = Mock(send=AsyncMock(), chain_result=lambda segments: segments)
    video_path = tmp_path / "video.mp4"
    video_path.write_bytes(b"video")
    monkeypatch.setattr(
        sender_module,
        "transcode_video_audio_to_lc",
        AsyncMock(side_effect=lambda path: path),
    )
    result = ParseResult(
        Platform("test", "Test"),
        contents=[
            TextContent("post text"),
            VideoContent(MediaSource.from_path(video_path)),
        ],
        send_groups=[
            SendGroup(
                contents=[
                    TextContent("post text"),
                    VideoContent(MediaSource.from_path(video_path)),
                ],
            )
        ],
    )

    assert await sender.send_parse_result(event, result)

    chains = [call.args[0] for call in event.send.call_args_list]
    assert [[type(segment) for segment in chain] for chain in chains] == [
        [Image, Plain],
        [Video],
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("configured_render", [False, True])
async def test_group_render_override_controls_result_card(
    make_parser_config, monkeypatch, tmp_path, configured_render
):
    config = make_parser_config("bilibili")
    config.send.render_card = configured_render
    sender = sender_module.MessageSender(config, ParserService(config))
    card_path = tmp_path / "card.png"
    card_path.write_bytes(b"card")
    render = AsyncMock(return_value=card_path)
    monkeypatch.setattr(sender.renderer, "render_card", render)
    result = ParseResult(
        Platform("test", "Test"),
        send_groups=[
            SendGroup(contents=[TextContent("without card")], render_card=False),
            SendGroup(contents=[TextContent("with card")], render_card=True),
            SendGroup(contents=[TextContent("default after first group")]),
        ],
    )
    event = Mock(send=AsyncMock(), chain_result=lambda segments: segments)

    assert await sender.send_parse_result(event, result)

    chains = [call.args[0] for call in event.send.call_args_list]
    assert [[type(segment) for segment in chain] for chain in chains] == [
        [Plain],
        [Image, Plain],
        [Plain],
    ]
    render.assert_awaited_once_with(result)


def test_merge_threshold_applies_only_to_aiocqhttp(make_parser_config, monkeypatch):
    class AioEvent:
        def get_self_id(self):
            return "bot"

    monkeypatch.setattr(sender_module, "AiocqhttpMessageEvent", AioEvent)
    config = make_parser_config("bilibili")
    config.send.forward_threshold = 2
    sender = sender_module.MessageSender(config, ParserService(config))
    chains: list = [[Plain("one")], [Video(file="video")], [Plain("three")]]

    merged = sender._merge_chains_if_needed(
        cast(AstrMessageEvent, AioEvent()), chains, node_name="Test"
    )
    at_threshold = sender._merge_chains_if_needed(
        cast(AstrMessageEvent, AioEvent()), chains[:2], node_name="Test"
    )
    unchanged = sender._merge_chains_if_needed(
        cast(AstrMessageEvent, object()), chains, True, node_name="Test"
    )
    forced = sender._merge_chains_if_needed(
        cast(AstrMessageEvent, AioEvent()), chains[:1], True, node_name="Test"
    )
    skipped = sender._merge_chains_if_needed(
        cast(AstrMessageEvent, AioEvent()), chains, False, node_name="Test"
    )

    assert len(merged) == 1 and len(merged[0]) == 1
    assert isinstance(merged[0][0], Nodes)
    assert [node.content for node in merged[0][0].nodes] == chains
    assert len(at_threshold) == 1 and isinstance(at_threshold[0][0], Nodes)
    assert unchanged == chains
    assert isinstance(forced[0][0], Nodes)
    assert skipped == chains


@pytest.mark.asyncio
async def test_send_preserves_explicit_message_groups(
    make_parser_config, monkeypatch, tmp_path
):
    config = make_parser_config("bilibili")
    config.send.forward_threshold = 10
    sender = sender_module.MessageSender(config, ParserService(config))
    video_path = tmp_path / "video.mp4"
    image_path = tmp_path / "image.jpg"
    video_path.write_bytes(b"video")
    image_path.write_bytes(b"image")
    monkeypatch.setattr(
        sender_module,
        "transcode_video_audio_to_lc",
        AsyncMock(side_effect=lambda path: path),
    )
    result = ParseResult(
        Platform("test", "Test"),
        contents=[
            TextContent("text group"),
            VideoContent(MediaSource.from_path(video_path)),
            TextContent("between media"),
            ImageContent(MediaSource.from_path(image_path)),
        ],
        send_groups=[
            SendGroup(contents=[TextContent("text group")]),
            SendGroup(
                contents=[
                    VideoContent(MediaSource.from_path(video_path)),
                    TextContent("between media"),
                    ImageContent(MediaSource.from_path(image_path)),
                ]
            ),
        ],
    )
    event = Mock(send=AsyncMock(), chain_result=lambda segments: segments)

    assert await sender.send_parse_result(event, result)

    chains = [call.args[0] for call in event.send.call_args_list]
    assert [[type(segment) for segment in chain] for chain in chains] == [
        [Plain],
        [Video, Plain],
        [Image],
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("overrides", "expected"),
    [
        ((None, None), [["0", "1"]]),
        ((None, False, None), ["0", "1", "2"]),
        ((True, None), [["0"], "1"]),
        ((None, None, False, None, None), [["0", "1"], "2", ["3", "4"]]),
    ],
)
async def test_forward_overrides_and_threshold_across_groups(
    make_parser_config, monkeypatch, overrides, expected
):
    class AioEvent:
        def __init__(self):
            self.send = AsyncMock()

        def chain_result(self, segments):
            return segments

        def get_self_id(self):
            return "bot"

    monkeypatch.setattr(sender_module, "AiocqhttpMessageEvent", AioEvent)
    config = make_parser_config("bilibili")
    config.send.forward_threshold = 2
    sender = sender_module.MessageSender(config, ParserService(config))
    event = AioEvent()
    result = ParseResult(
        Platform("test", "Test"),
        send_groups=[
            SendGroup(contents=[TextContent(str(index))], forward=forward)
            for index, forward in enumerate(overrides)
        ],
    )

    assert await sender.send_parse_result(cast(AstrMessageEvent, event), result)

    sent = []
    for call in event.send.await_args_list:
        [segment] = call.args[0]
        if isinstance(segment, Nodes):
            texts = []
            for node in segment.nodes:
                component = node.content[0]
                assert isinstance(component, Plain)
                texts.append(component.text)
            sent.append(texts)
        else:
            assert isinstance(segment, Plain)
            sent.append(segment.text)
    assert sent == expected


@pytest.mark.asyncio
async def test_card_and_video_at_forward_threshold_use_nodes(
    make_parser_config, monkeypatch, tmp_path
):
    class AioEvent:
        def __init__(self):
            self.send = AsyncMock()

        def chain_result(self, segments):
            return segments

        def get_self_id(self):
            return "bot"

    monkeypatch.setattr(sender_module, "AiocqhttpMessageEvent", AioEvent)
    config = make_parser_config("bilibili")
    config.send.render_card = True
    config.send.forward_threshold = 2
    sender = sender_module.MessageSender(config, ParserService(config))
    card_path = tmp_path / "card.png"
    video_path = tmp_path / "video.mp4"
    card_path.write_bytes(b"card")
    video_path.write_bytes(b"video")
    monkeypatch.setattr(
        sender.renderer,
        "render_card",
        AsyncMock(return_value=card_path),
    )
    monkeypatch.setattr(
        sender_module,
        "transcode_video_audio_to_lc",
        AsyncMock(side_effect=lambda path: path),
    )
    event = AioEvent()
    result = ParseResult(
        Platform("test", "Test"),
        contents=[VideoContent(MediaSource.from_path(video_path))],
    )

    assert await sender.send_parse_result(cast(AstrMessageEvent, event), result)

    event.send.assert_awaited_once()
    [nodes] = event.send.call_args.args[0]
    assert isinstance(nodes, Nodes)
    assert [node.name for node in nodes.nodes] == ["Test", "Test"]
    assert [node.content[0].__class__ for node in nodes.nodes] == [Image, Video]


@pytest.mark.asyncio
@pytest.mark.parametrize("forward", [None, False, True])
async def test_remote_onebot_video_uses_a_standalone_group_message(
    make_parser_config, monkeypatch, tmp_path, forward
):
    config = make_parser_config("bilibili")
    config.send.onebot_media_base_url = "https://astrbot.example/"
    config.send.render_card = True
    config.send.forward_threshold = 2
    sender = sender_module.MessageSender(config, ParserService(config))
    video_path = tmp_path / "video.mp4"
    video_path.write_bytes(b"video")
    card_path = tmp_path / "card.png"
    card_path.write_bytes(b"card")
    monkeypatch.setattr(sender.renderer, "render_card", AsyncMock(return_value=card_path))
    monkeypatch.setattr(
        sender_module, "transcode_video_audio_to_lc", AsyncMock(return_value=video_path)
    )
    register = AsyncMock(return_value="video-token")
    monkeypatch.setattr(sender_module.file_token_service, "register_file", register)

    result = ParseResult(
        Platform("bilibili", "B站"),
        send_groups=[
            SendGroup(
                contents=[VideoContent(MediaSource.from_path(video_path))],
                forward=forward,
            )
        ],
    )
    bot = Mock(send_group_msg=AsyncMock(), call_action=AsyncMock())
    event = Mock(spec=AiocqhttpMessageEvent)
    event.get_self_id.return_value = "12345"
    event.chain_result.side_effect = MessageChain

    async def send(message):
        await AiocqhttpMessageEvent.send_message(
            bot, message, is_group=True, session_id="67890"
        )

    event.send.side_effect = send
    assert await sender.send_parse_result(event, result)

    register.assert_awaited_once_with(str(video_path), single_use=False)
    card_call, video_call = bot.mock_calls
    if forward is True:
        assert card_call.args == ("send_group_forward_msg",)
        [card] = card_call.kwargs["messages"][0]["data"]["content"]
    else:
        assert card_call[0] == "send_group_msg"
        [card] = card_call.kwargs["message"]
    assert card["type"] == "image"
    assert video_call[0] == "send_group_msg"
    assert video_call.kwargs == {
        "group_id": 67890,
        "message": [
            {
                "type": "video",
                "data": {"file": "https://astrbot.example/api/file/video-token"},
            }
        ],
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("rejection", [None, "unsupported", "timeout"])
async def test_all_platform_forward_preserves_order_and_isolates_video(
    make_parser_config, monkeypatch, tmp_path, rejection
):
    config = make_parser_config("douyin")
    config.send.always_forward = True
    config.send.onebot_media_base_url = "https://astrbot.example"
    sender = sender_module.MessageSender(config, ParserService(config))
    image_path = tmp_path / "image.jpg"
    video_path = tmp_path / "video.mp4"
    image_path.write_bytes(b"image")
    video_path.write_bytes(b"video")
    monkeypatch.setattr(
        sender_module, "transcode_video_audio_to_lc", AsyncMock(return_value=video_path)
    )
    monkeypatch.setattr(
        sender_module.file_token_service, "register_file", AsyncMock(return_value="token")
    )

    result = ParseResult(
        Platform("douyin", "抖音"),
        send_groups=[
            SendGroup(contents=[ImageContent(MediaSource.from_path(image_path))]),
            SendGroup(
                contents=[
                    TextContent("原视频"),
                    VideoContent(MediaSource.from_path(video_path)),
                    TextContent("视频说明"),
                ],
                forward=False,
            ),
        ],
    )
    bot = Mock(send_group_msg=AsyncMock(), call_action=AsyncMock())
    if rejection == "unsupported":
        bot.call_action.side_effect = [
            ActionFailed({"status": "failed", "retcode": 1400, "message": "bad video"}),
            None,
        ]
    elif rejection == "timeout":
        bot.call_action.side_effect = TimeoutError()

    event = Mock(spec=AiocqhttpMessageEvent)
    event.get_self_id.return_value = "12345"
    event.chain_result.side_effect = MessageChain

    async def send(message):
        await AiocqhttpMessageEvent.send_message(
            bot, message, is_group=True, session_id="67890"
        )

    event.send.side_effect = send
    assert await sender.send_parse_result(event, result) is (rejection != "timeout")
    first = bot.call_action.await_args_list[0]
    assert first.args == ("send_group_forward_msg",)
    nodes = [node["data"]["content"] for node in first.kwargs["messages"]]
    assert [[item["type"] for item in node] for node in nodes] == [
        ["image"], ["text"], ["video"], ["text"]
    ]
    [video] = nodes[2]
    assert video["data"]["file"] == "https://astrbot.example/api/file/token"
    if rejection == "unsupported":
        fallback = bot.call_action.await_args_list[1].kwargs["messages"]
        assert [[part["type"] for part in node["data"]["content"]] for node in fallback] == [
            ["image"], ["text", "text"]
        ]
        bot.send_group_msg.assert_awaited_once_with(group_id=67890, message=[video])
    else:
        assert bot.call_action.await_count == 1
        bot.send_group_msg.assert_not_awaited()


@pytest.mark.asyncio
async def test_bilibili_sends_preview_while_both_videos_are_loading(
    make_parser_config, monkeypatch, tmp_path
):
    config = make_parser_config("bilibili")
    config.send.render_card = True
    sender = sender_module.MessageSender(config, ParserService(config))
    card = tmp_path / "card.png"
    card.write_bytes(b"card")
    monkeypatch.setattr(sender.renderer, "render_card", AsyncMock(return_value=card))
    monkeypatch.setattr(sender_module, "transcode_video_audio_to_lc", AsyncMock(side_effect=lambda path: path))

    high_started, low_started, preview_sent, release = (Event() for _ in range(4))

    def video(name, started):
        async def load():
            started.set()
            await release.wait()
            path = tmp_path / f"{name}.mp4"
            path.write_bytes(b"video")
            return path

        return VideoContent(MediaSource(load))

    result = ParseResult(
        Platform("bilibili", "B站"), title="视频标题", text="视频简介",
        send_groups=[
            SendGroup(forward=True, copy_card_text=True),
            SendGroup([video("high", high_started)], forward=False, label="高清版视频（4K）"),
            SendGroup([video("low", low_started)], forward=False, label="低清版视频（1080P）"),
        ],
    )
    event = Mock(spec=AiocqhttpMessageEvent)
    event.get_self_id.return_value = "12345"
    event.chain_result.side_effect = lambda chain: chain

    async def send(chain):
        if isinstance(chain[0], Nodes):
            preview_sent.set()

    event.send.side_effect = send
    delivery = create_task(sender.send_parse_result(event, result))
    try:
        for ready in (high_started, low_started, preview_sent):
            await wait_for(ready.wait(), 3)
    finally:
        release.set()
        assert await wait_for(delivery, 3)
    preview, high_label, high, low_label, low = [args[0][0] for args, _ in event.send.call_args_list]
    assert isinstance(preview.nodes[0].content[0], Image)
    [text_node] = preview.nodes[1].content
    assert text_node.name == "解析文本"
    assert text_node.content[0].text == "视频标题\n\n视频简介"
    assert high_label.text == "高清版视频（4K）：" and high.file.endswith("/high.mp4")
    assert low_label.text == "低清版视频（1080P）：" and low.file.endswith("/low.mp4")


@pytest.mark.asyncio
async def test_bilibili_long_text_is_grouped_in_one_nested_forward(make_parser_config, monkeypatch, tmp_path):
    cfg = make_parser_config("bilibili")
    cfg.send.render_card = True
    sender = sender_module.MessageSender(cfg, ParserService(cfg))
    monkeypatch.setattr(sender.renderer, "render_cards", AsyncMock(return_value=[tmp_path / "a.png", tmp_path / "b.png"]))
    comment = BilibiliComment("评论者", "评论原文。" * 600, replies=[BilibiliComment("回复者", "回复内容" * 200)])
    result = ParseResult(
        Platform("bilibili", "B站"), title="标题", text="简介 " + "几千字的简介。" * 400,
        url="https://www.bilibili.com/video/BV1BxCcz4EXR", extra={"info": "多行总结\n" * 200},
        bilibili=BilibiliDetails("BV1BxCcz4EXR", 1, 10, 2, 3, 4, 5, 6, 7, comments=[comment]),
        send_groups=[SendGroup(copy_card_text=True)],
    )
    event = Mock(spec=AiocqhttpMessageEvent)
    event.get_self_id.return_value = "12345"
    event.chain_result.side_effect = lambda chain: chain
    assert await sender.send_parse_result(event, result)
    event.send.assert_awaited_once()
    record = event.send.await_args.args[0][0]
    assert len(record.nodes) == 3
    assert all(isinstance(node.content[0], Image) for node in record.nodes[:2])
    sections = {n.name: n.content[0].text for n in record.nodes[-1].content}
    assert sections["解析文本"].startswith(result.url)
    assert all(len(value) <= 450 for value in sections.values())
    for label in ("视频简介", "评论 1", "评论 1 的回复", "AI 总结"):
        assert "请前往原视频查看全文" in sections[label]
    assert result.text.endswith("几千字的简介。" * 400)
    assert comment.message == "评论原文。" * 600


@pytest.mark.asyncio
@pytest.mark.parametrize("reject_video", [False, True])
async def test_bilibili_sends_native_videos_when_merged_forward_is_rejected(
    make_parser_config, monkeypatch, tmp_path, reject_video,
):
    config = make_parser_config("bilibili")
    config.send.onebot_media_base_url = "https://media.example"
    config.send.render_card = True
    sender = sender_module.MessageSender(config, ParserService(config))
    card = tmp_path / "card.png"
    card.write_bytes(b"card")
    monkeypatch.setattr(sender.renderer, "render_cards", AsyncMock(return_value=[card]))
    monkeypatch.setattr(sender_module, "transcode_video_audio_to_lc", AsyncMock(side_effect=lambda path: path))
    register = AsyncMock(side_effect=["high-token", "low-token", "high-retry", "low-retry"])
    monkeypatch.setattr(sender_module.file_token_service, "register_file", register)

    def group(quality):
        path = tmp_path / f"{quality}.mp4"
        path.write_bytes(b"video")
        return SendGroup([VideoContent(MediaSource.from_path(path))], label=quality)

    result = ParseResult(
        Platform("bilibili", "B站"), title="标题", author=Author("投稿者", description="作者简介"),
        url="https://www.bilibili.com/video/BV1BxCcz4EXR",
        bilibili=BilibiliDetails(
            "BV1BxCcz4EXR", 123, 50, 4, 10, 3, 2, 1, 3, online="7",
            comments=[BilibiliComment("评论者", "回复正文", level=6, location="IP属地：福建")],
        ),
        send_groups=[SendGroup(copy_card_text=True), group("高清"), group("低清")],
        merge_video_messages=True,
    )
    bot = Mock(send_group_msg=AsyncMock(), call_action=AsyncMock())
    event = Mock(spec=AiocqhttpMessageEvent)
    event.get_self_id.return_value = "12345"
    event.chain_result.side_effect = MessageChain

    async def send(message):
        if not bot.mock_calls:
            register.assert_not_awaited()
        await AiocqhttpMessageEvent.send_message(
            bot, message, is_group=True, session_id="67890"
        )

    event.send.side_effect = send
    if reject_video:
        bot.call_action.side_effect = [
            ActionFailed({
                "retcode": 1400,
                "message": "NERONET_SEGMENT_INVALID: segment video is not supported inside a forward node",
            }),
            None,
        ]

    assert await sender.send_parse_result(event, result)
    assert event.send.await_count == (4 if reject_video else 1)
    first_call = bot.call_action.await_args_list[0]
    assert first_call.args == ("send_group_forward_msg",)
    assert first_call.kwargs["group_id"] == "67890"
    payload = first_call.kwargs
    nodes = [node["data"]["content"][0] for node in payload["messages"]]
    assert [node["type"] for node in nodes] == [
        "image", "node", "text", "video", "text", "video",
    ]
    nested = payload["messages"][1]["data"]["content"]
    assert [node["data"]["nickname"] for node in nested] == ["解析文本", "UP 主", "评论 1"]
    assert all(node["type"] == "node" for node in nested)
    texts = [node["data"]["content"][0]["data"]["text"] for node in nested]
    assert texts[0].startswith(result.url + "\n")
    assert "7 人在看" in texts[0]
    assert "作者简介" in texts[1]
    assert "IP属地：福建" in texts[2]
    for label, node, token in (("高清", 3, "high-token"), ("低清", 5, "low-token")):
        assert nodes[node - 1]["data"]["text"] == f"{label}："
        assert payload["messages"][node]["data"]["content"] == [{
            "type": "video", "data": {"file": f"https://media.example/api/file/{token}"},
        }]
    assert all(
        "media.example" not in node["data"]["text"] for node in nodes
        if node["type"] == "text"
    )
    if reject_video:
        fallback = bot.call_action.await_args_list[1].kwargs["messages"]
        assert [node["data"]["content"][0]["type"] for node in fallback] == [
            "image", "node", "text", "text",
        ]
        assert fallback[1]["data"]["content"] == nested
        assert [
            call.kwargs["message"][0]["data"]["file"]
            for call in bot.send_group_msg.await_args_list
        ] == ["https://media.example/api/file/high-retry", "https://media.example/api/file/low-retry"]
    else:
        bot.call_action.assert_awaited_once()
        bot.send_group_msg.assert_not_awaited()


@pytest.mark.asyncio
async def test_search_candidate_send_returns_recallable_onebot_message_id(
    make_parser_config, monkeypatch
):
    class AioEvent:
        def __init__(self):
            self.bot = Mock()
            self.bot.api.call_action = AsyncMock(return_value={"message_id": "42"})
            self.bot.delete_msg = AsyncMock()

        def is_private_chat(self):
            return False

        def get_group_id(self):
            return "123"

        def get_sender_id(self):
            return "456"

    monkeypatch.setattr(sender_module, "AiocqhttpMessageEvent", AioEvent)
    config = make_parser_config("bilibili")
    sender = sender_module.MessageSender(config, ParserService(config))
    event = AioEvent()

    message_event = cast(AstrMessageEvent, event)
    message_id = await sender.send_search_candidates(message_event, b"image-bytes")
    await sender.recall_search_candidates(message_event, message_id)

    action = event.bot.api.call_action.await_args.args[0]
    payload = event.bot.api.call_action.await_args.kwargs
    assert action == "send_group_msg"
    assert payload["group_id"] == "123"
    assert payload["message"][0]["data"]["file"].startswith("base64://")
    event.bot.delete_msg.assert_awaited_once_with(message_id=42)


@pytest.mark.asyncio
async def test_search_candidate_recall_can_be_disabled(make_parser_config, monkeypatch):
    class AioEvent:
        def __init__(self):
            self.bot = Mock()
            self.bot.delete_msg = AsyncMock()

    monkeypatch.setattr(sender_module, "AiocqhttpMessageEvent", AioEvent)
    config = make_parser_config("bilibili")
    config.search.recall_results = False
    sender = sender_module.MessageSender(config, ParserService(config))
    event = AioEvent()

    await sender.recall_search_candidates(cast(AstrMessageEvent, event), "42")

    event.bot.delete_msg.assert_not_awaited()


@pytest.mark.asyncio
async def test_new_search_selection_replaces_previous_sender_selection(
    make_parser_config, monkeypatch
):
    config = make_parser_config("bilibili")
    sender = sender_module.MessageSender(config, ParserService(config))
    recall = AsyncMock()
    sender.search_selections._recall_candidates = recall
    event = Mock(unified_msg_origin="session", get_sender_id=Mock(return_value="user"))

    first_id, first_filter = await sender.search_selections.begin(event)
    sender.search_selections.set_message(event, first_id, "message-1")
    second_id, _ = await sender.search_selections.begin(event)

    assert not first_filter.active
    assert not sender.search_selections.is_current(event, first_id)
    assert sender.search_selections.is_current(event, second_id)
    recall.assert_awaited_once_with(event, "message-1")


@pytest.mark.asyncio
async def test_search_candidate_send_and_recall_support_qq_official_group(
    make_parser_config, monkeypatch
):
    class GroupMessage:
        group_openid = "group-openid"

    class C2CMessage:
        pass

    class DirectMessage:
        pass

    class Message:
        pass

    class QQEvent:
        def __init__(self):
            self.session = object()
            self.session_id = "group-session"
            self.message_obj = Mock(raw_message=GroupMessage())
            self.bot = Mock()
            self.bot.api._http.request = AsyncMock()

        def chain_result(self, segments):
            return segments

    class Platform:
        def __init__(self):
            self._session_last_message_id = {"group-session": "sent-message-id"}
            self.send_by_session = AsyncMock()

    class Route:
        def __init__(self, method, path, **params):
            self.method = method
            self.path = path
            self.params = params

    monkeypatch.setattr(sender_module, "QQOfficialMessageEvent", QQEvent)
    monkeypatch.setattr(sender_module.botpy.message, "GroupMessage", GroupMessage)
    monkeypatch.setattr(sender_module.botpy.message, "C2CMessage", C2CMessage)
    monkeypatch.setattr(sender_module.botpy.message, "DirectMessage", DirectMessage)
    monkeypatch.setattr(sender_module.botpy.message, "Message", Message)
    monkeypatch.setattr(sender_module, "Route", Route)
    config = make_parser_config("bilibili")
    sender = sender_module.MessageSender(config, ParserService(config))
    event = QQEvent()
    event.bot.platform = Platform()

    message_event = cast(AstrMessageEvent, event)
    message_id = await sender.send_search_candidates(message_event, b"image-bytes")
    await sender.recall_search_candidates(message_event, message_id)

    event.bot.platform.send_by_session.assert_awaited_once()
    route = event.bot.api._http.request.await_args.args[0]
    assert route.method == "DELETE"
    assert route.path == "/v2/groups/{group_openid}/messages/{message_id}"
    assert route.params == {
        "group_openid": "group-openid",
        "message_id": "sent-message-id",
    }


@pytest.fixture
def video_delivery(make_parser_config, monkeypatch, tmp_path):
    config = make_parser_config("bilibili")
    config.send.onebot_video_upload = True
    config.send.onebot_media_base_url = "https://astrbot.example"
    config.send.video_retry_times = 1
    config.send.always_forward = True
    sender = sender_module.MessageSender(config, ParserService(config))
    path = tmp_path / "测试.mp4"
    path.write_bytes(b"video-contents")
    result = ParseResult(
        Platform("bilibili", "B站"), send_video_directly=True,
        send_groups=[SendGroup(), SendGroup([VideoContent(MediaSource.from_path(path))])],
    )
    monkeypatch.setattr(sender_module, "transcode_video_audio_to_lc", AsyncMock(return_value=path))
    monkeypatch.setattr(sender_module, "sleep", AsyncMock())
    monkeypatch.setattr(onebot_video, "_CHUNK_SIZE", 3)
    register = AsyncMock(return_value="backup")
    monkeypatch.setattr(sender_module.file_token_service, "register_file", register)
    event = Mock(spec=AiocqhttpMessageEvent)
    event.unified_msg_origin = "onebot:Group:67890"
    event.get_platform_id.return_value = "onebot"
    event.get_self_id.return_value = "12345"
    event.get_group_id.return_value = "67890"
    event.is_private_chat.return_value = False
    event.chain_result.side_effect = MessageChain
    event.bot = Mock(send_group_msg=AsyncMock())
    chunks = {}

    async def upload(action, **params):
        assert action == "upload_file_stream" and params["self_id"] == "12345"
        stream = params["stream_id"]
        if params.get("reset"):
            chunks.pop(stream, None)
            return None
        if params.get("is_complete"):
            content = b"".join(chunks[stream][i] for i in range(params["total_chunks"]))
            assert content == path.read_bytes()
            assert sha256(content).hexdigest() == params["expected_sha256"]
            return {
                "stream_id": stream, "status": "file_complete", "file_size": len(content),
                "sha256": params["expected_sha256"],
                "file_path": r"D:\测试 文件\upload" + "\\" + stream + "__" + params["filename"],
            }
        chunks.setdefault(stream, {})[params["chunk_index"]] = b64decode(params["chunk_data"])
        return {"stream_id": stream, "status": "chunk_received"}

    async def action(name, **params):
        if name == "send_group_msg":
            assert params["group_id"] == "67890"
            return {"message_id": 1}
        return await upload(name, **params)

    async def send(message):
        await AiocqhttpMessageEvent.send_message(event.bot, message, is_group=True, session_id="67890")

    event.bot.call_action = AsyncMock(side_effect=action)
    event.send.side_effect = send
    return sender, result, event, path, register


def _action_calls(event, action):
    return [call for call in event.bot.call_action.await_args_list if call.args[0] == action]


@pytest.mark.asyncio
async def test_video_upload_uses_protocol_path_and_shares_only_unchanged_files(video_delivery):
    sender, result, event, path, register = video_delivery
    assert all(await gather(*(sender.send_parse_result(event, result) for _ in range(2))))
    assert len(_action_calls(event, "upload_file_stream")) == 6
    sends = _action_calls(event, "send_group_msg")
    assert len(sends) == 2
    source = sends[-1].kwargs["message"][0]["data"]["file"]
    assert source.startswith("file:///D:/%E6%B5%8B%E8%AF%95%20%E6%96%87%E4%BB%B6/upload/")
    assert source.endswith(".mp4")
    path.write_bytes(b"new")
    assert await sender.send_parse_result(event, result)
    assert len(_action_calls(event, "upload_file_stream")) == 8
    event.get_platform_id.return_value = "another"
    assert await sender.send_parse_result(event, result)
    assert len(_action_calls(event, "upload_file_stream")) == 10
    register.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["unsupported", "checksum", "wrong_path", "rejected"])
async def test_video_upload_falls_back_to_link(video_delivery, failure):
    sender, result, event, path, register = video_delivery
    action = event.bot.call_action.side_effect
    error = ActionFailed({"status": "failed", "retcode": 1400, "message": "unsupported"})
    rejected = False

    async def fail_delivery(name, **params):
        nonlocal rejected
        if name == "send_group_msg":
            if failure == "rejected" and not rejected:
                rejected = True
                raise error
            return await action(name, **params)
        if failure == "unsupported":
            raise error
        response = await action(name, **params)
        if params.get("is_complete"):
            if failure == "checksum":
                response["sha256"] = "bad"
            elif failure == "wrong_path":
                response["file_path"] = "https://example.invalid/" + params["filename"]
        return response

    event.bot.call_action.side_effect = fail_delivery
    assert await sender.send_parse_result(event, result)
    register.assert_awaited_once_with(str(path), single_use=False)
    sends = _action_calls(event, "send_group_msg")
    assert len(sends) == (2 if failure == "rejected" else 1)
    last = sends[-1].kwargs["message"]
    assert last == [{"type": "video", "data": {"file": "https://astrbot.example/api/file/backup"}}]
    if failure == "unsupported":
        assert await sender.send_parse_result(event, result)
        assert len(_action_calls(event, "upload_file_stream")) == 1


@pytest.mark.asyncio
async def test_staged_forward_keeps_preview_when_local_source_rejected(video_delivery):
    sender, result, event, _, register = video_delivery
    result.send_video_directly = False
    result.merge_video_messages = True
    upload = event.bot.call_action.side_effect
    sent = []

    async def action(name, **params):
        if name == "upload_file_stream":
            return await upload(name, **params)
        assert name == "send_group_forward_msg"
        sent.append(params["messages"][0]["data"]["content"][0]["data"]["file"])
        if len(sent) == 1:
            raise ActionFailed({"status": "failed", "retcode": 1400})
        return {"message_id": 1}

    event.bot.call_action.side_effect = action
    assert await sender.send_parse_result(event, result)
    assert sent[0].startswith("file:///D:/") and sent[1] == "https://astrbot.example/api/file/backup"
    assert len(sent) == 2
    register.assert_awaited_once()
    assert not _action_calls(event, "send_group_msg")


@pytest.mark.asyncio
async def test_upload_progress_and_cancel_reset_only_the_incomplete_stream(video_delivery):
    sender, result, event, _, register = video_delivery
    upload = event.bot.call_action.side_effect
    stalled = Event()
    reset = []

    async def action(name, **params):
        if params.get("reset"):
            reset.append(params["stream_id"])
        if params.get("chunk_index") == 1:
            stalled.set()
            await Event().wait()
        return await upload(name, **params)

    event.bot.call_action.side_effect = action
    progress = DownloadProgress("测试")
    scope = current_download.set(progress)
    try:
        task = create_task(sender.send_parse_result(event, result))
        await wait_for(stalled.wait(), 3)
        assert "正在上传到协议端" in progress.summary() and "\n已上传" in progress.summary()
        task.cancel()
        with pytest.raises(CancelledError):
            await task
    finally:
        current_download.reset(scope)
    assert reset == [event.bot.call_action.await_args_list[0].kwargs["stream_id"]]
    register.assert_not_awaited()
    assert not _action_calls(event, "send_group_msg")
