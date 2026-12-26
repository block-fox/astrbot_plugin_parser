"""Test how the plugin handles a numbered search reply."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from astrbot.core.utils.session_waiter import SessionController
from data.plugins.astrbot_plugin_parser import main as parser_main
from data.plugins.astrbot_plugin_parser.core.utils.selection import (
    SearchSelectionFilter,
)


@pytest.mark.asyncio
async def test_numbered_selection_claims_before_stopping_waiter(monkeypatch):
    plugin = parser_main.ParserPlugin.__new__(parser_main.ParserPlugin)
    parsed_result = object()
    event = Mock(
        unified_msg_origin="session",
        get_sender_id=Mock(return_value="sender"),
        plain_result=Mock(),
    )
    reply = Mock(
        unified_msg_origin="session",
        get_sender_id=Mock(return_value="sender"),
        message_str="1",
        plain_result=Mock(),
        send=AsyncMock(),
    )
    controller = SessionController()
    stop = Mock(wraps=controller.stop)
    controller.stop = stop
    service = Mock(
        spec=parser_main.ParserService,
        searchable_platforms=Mock(return_value=[]),
        parse_url=AsyncMock(return_value=parsed_result),
    )
    plugin.service = service

    async def send_result(selection_event, result):
        assert result is parsed_result
        assert controller.future.done()
        return True

    sender = Mock(
        spec=parser_main.MessageSender,
        search_selections=SimpleNamespace(
            is_current=Mock(return_value=True),
            claim=Mock(return_value=True),
            clear=AsyncMock(),
        ),
        send_parse_result=AsyncMock(side_effect=send_result),
    )
    plugin.sender = sender
    plugin.cfg = Mock(
        spec=parser_main.PluginConfig, search=SimpleNamespace(timeout=60),
        rules=SimpleNamespace(whitelist=[], blacklist=[]),
    )

    def session_waiter(timeout):
        def decorate(handler):
            async def wait(selection_event, session_filter):
                await handler(controller, reply)

            return wait

        return decorate

    monkeypatch.setattr(parser_main, "session_waiter", session_waiter)

    assert (
        await plugin._wait_for_search_selection(
            event,
            "selection",
            SearchSelectionFilter(event, "selection"),
            [SimpleNamespace(url="https://example.invalid/video/1")],
            "找片",
        )
        is None
    )

    service.parse_url.assert_awaited_once_with("https://example.invalid/video/1")
    sender.search_selections.claim.assert_called_once_with(event, "selection")
    sender.send_parse_result.assert_awaited_once_with(reply, parsed_result)
    stop.assert_called_once_with()
