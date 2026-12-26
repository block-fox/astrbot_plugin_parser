import asyncio
import re
from contextlib import aclosing
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from astrbot.core.config.astrbot_config import AstrBotConfig
from data.plugins.astrbot_plugin_parser.core.config import (
    ConfigNode,
    ParserConfig,
    PluginConfig,
)
from data.plugins.astrbot_plugin_parser.core.exception import UnsupportedLinkError
from data.plugins.astrbot_plugin_parser.core.models import (
    LoginEvent,
    LoginStatus,
    ParseResult,
    Platform,
    SearchResult,
)
from data.plugins.astrbot_plugin_parser.core.models.login import LoginCredential
from data.plugins.astrbot_plugin_parser.core.parsers import BaseParser
from data.plugins.astrbot_plugin_parser.core.service import ParserService
from data.plugins.astrbot_plugin_parser.core.utils import debounce


@pytest.mark.asyncio
async def test_parse_limit_is_shared_by_link_messages_and_explicit_requests(make_parser_config):
    config = make_parser_config("example")
    config.rules.parse_concurrency = 1
    service = ParserService(config)
    service._key_patterns = [("example", re.compile(r"example/\d+"))]
    result = ParseResult(Platform("example", "Example"), title="Example")
    parse = AsyncMock(return_value=result)
    service._parser_map["example"] = Mock(parse=parse)
    sending = asyncio.Event()

    async def hold_preview(result):
        sending.set()
        await asyncio.Event().wait()

    first = asyncio.create_task(service.parse_message("example/1", "room", send_result=hold_preview))
    await asyncio.wait_for(sending.wait(), 3)
    next_parse = asyncio.create_task(service.parse_url("example/2"))
    await asyncio.sleep(0)
    assert parse.await_count == 1
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    assert await asyncio.wait_for(next_parse, 3) is result


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [TimeoutError, asyncio.CancelledError])
async def test_link_debounce_only_records_success(
    make_parser_config, monkeypatch, failure
):
    now = 0
    monkeypatch.setattr(debounce, "time", SimpleNamespace(monotonic=lambda: now))
    config = make_parser_config("example")
    config.rules.debounce_interval = 10
    service = ParserService(config)
    service._key_patterns = [("example", re.compile(r"https://example\.com/\w+"))]
    result = ParseResult(Platform("example", "Example"), title="Example")
    started = asyncio.Event()
    finish = asyncio.Event()

    async def fail_parse(*args):
        started.set()
        await finish.wait()
        raise failure()

    parse = AsyncMock(side_effect=fail_parse)
    service._parser_map["example"] = Mock(parse=parse)
    url = "https://example.com/post"
    first = asyncio.create_task(service.parse_message(url, "session"))
    await started.wait()
    try:
        now = 20
        assert await service.parse_message(url, "session") is None
        assert parse.await_count == 1
    finally:
        finish.set()
        with pytest.raises(failure):
            await first

    parse.side_effect = None
    parse.return_value = result
    assert await service.parse_message(url, "session") is result
    assert await service.parse_message(url, "session") is None
    assert parse.await_count == 2
    assert await service.parse_message("https://example.com/alias", "session") is None
    assert parse.await_count == 3


@pytest.mark.asyncio
async def test_login_persists_cookie_in_astrbot_config(make_parser_config, tmp_path):
    defaults = {
        "parsers_template": [{"__template_key": "bilibili", "cookies": "SESSDATA=old"}]
    }
    path = str(tmp_path / "parser_config.json")
    config = make_parser_config("bilibili")
    stored = AstrBotConfig(path, default_config=defaults)
    config.parser = ParserConfig(stored["parsers_template"])
    config.save_config = stored.save_config
    service = ParserService(config)

    async def flow():
        yield LoginCredential("SESSDATA=new")

    service._login_flows["bilibili"] = (Platform("bilibili", "Bilibili"), flow)
    assert [event.status async for event in service.login("bilibili")] == [
        LoginStatus.SUCCESS
    ]
    assert config.get_cookies("bilibili") == "SESSDATA=new"
    assert service.credential_status("bilibili") == "valid"

    reopened = PluginConfig.__new__(PluginConfig)
    ConfigNode.__init__(reopened, AstrBotConfig(path, default_config=defaults))
    reopened.parser = ParserConfig(reopened.parsers_template)
    assert reopened.get_cookies("bilibili") == "SESSDATA=new"


@pytest.mark.asyncio
async def test_failed_login_save_keeps_existing_cookie(make_parser_config):
    config = make_parser_config("bilibili", cookies="SESSDATA=old")
    config.save_config.side_effect = OSError("Could not write configuration")
    service = ParserService(config)

    async def flow():
        yield LoginCredential("SESSDATA=new")

    service._login_flows["bilibili"] = (Platform("bilibili", "Bilibili"), flow)
    assert [event.status async for event in service.login("bilibili")] == [
        LoginStatus.SAVE_FAILED
    ]
    assert config.get_cookies("bilibili") == "SESSDATA=old"


@pytest.mark.asyncio
async def test_parallel_login_is_busy_and_shutdown_closes_stream(make_parser_config):
    service = ParserService(make_parser_config("bilibili"))
    closed = asyncio.Event()

    async def flow():
        try:
            yield LoginEvent(LoginStatus.QR_READY, qr_code=b"test")
        finally:
            closed.set()

    service._login_flows["bilibili"] = (Platform("bilibili", "Bilibili"), flow)
    async with aclosing(service.login("bilibili")) as first:
        assert (await anext(first)).status == LoginStatus.QR_READY
        assert [event.status async for event in service.login("bilibili")] == [
            LoginStatus.BUSY
        ]
        await service.terminate()
        assert closed.is_set()


@pytest.mark.asyncio
async def test_credential_check_tracks_only_the_current_cookies(make_parser_config):
    config = make_parser_config("bilibili")
    service = ParserService(config)
    check = AsyncMock(side_effect=[True, None, False])
    service._parsers["bilibili"] = Mock(spec=BaseParser, check_login=check)
    assert service.credential_status("bilibili") == "missing"

    config.set_cookies("bilibili", "SESSDATA=first")
    assert await service.check_login("bilibili") == "valid"
    assert service.credential_status("bilibili") == "valid"
    assert await service.check_login("bilibili") == "unavailable"
    assert service.credential_status("bilibili") == "valid"

    config.set_cookies("bilibili", "SESSDATA=second")
    assert service.credential_status("bilibili") == "unverified"
    assert await service.check_login("bilibili") == "invalid"
    assert service.credential_status("bilibili") == "invalid"


@pytest.mark.asyncio
async def test_enabled_platforms_follow_config_order(make_parser_config, monkeypatch):
    class TestParser:
        _key_patterns = []
        login_flow = None

        def __init__(self, config):
            pass

        async def close_session(self):
            return None

    class FirstParser(TestParser):
        platform = Platform("first", "First")

    class SecondParser(TestParser):
        platform = Platform("second", "Second")

    monkeypatch.setattr(
        BaseParser,
        "get_all_subclass",
        classmethod(lambda cls: [FirstParser, SecondParser]),
    )
    config = make_parser_config("first")
    config.parser = SimpleNamespace(enabled_platforms=lambda: ["second", "first"])
    service = ParserService(config)
    monkeypatch.setattr(service.renderer, "load_resources", lambda: None)

    await service.initialize()
    try:
        assert [platform.name for platform in service.enabled_platforms()] == [
            "second",
            "first",
        ]
    finally:
        await service.terminate()


@pytest.mark.asyncio
async def test_search_dispatches_to_enabled_search_parser(make_parser_config):
    result = SearchResult(
        platform="bilibili",
        item_id="BV1xx411c7mD",
        title="Example",
        url="https://www.bilibili.com/video/BV1xx411c7mD",
    )
    parser = Mock(
        spec=BaseParser,
        platform=Platform("bilibili", "Bilibili"),
        supports_search=True,
        search=AsyncMock(return_value=[result]),
    )
    service = ParserService(make_parser_config("bilibili"))
    service._parsers["bilibili"] = parser

    assert service.searchable_platforms() == [parser.platform]
    assert await service.search("bilibili", "example", page=2, count=5) == [result]
    parser.search.assert_awaited_once_with("example", page=2, count=5)

    with pytest.raises(UnsupportedLinkError):
        await service.search("disabled", "example")


@pytest.mark.asyncio
async def test_search_fallback_returns_first_nonempty_platform_batch(
    make_parser_config,
):
    results = [
        SearchResult(
            platform="third",
            item_id=str(index),
            title=f"Result {index}",
            url=f"https://third.example/video/{index}",
        )
        for index in range(2)
    ]
    empty_parser = Mock(
        spec=BaseParser,
        platform=Platform("first", "First"),
        supports_search=True,
        search=AsyncMock(return_value=[]),
    )
    failed_parser = Mock(
        spec=BaseParser,
        platform=Platform("second", "Second"),
        supports_search=True,
        search=AsyncMock(side_effect=RuntimeError("search unavailable")),
    )
    matching_parser = Mock(
        spec=BaseParser,
        platform=Platform("third", "Third"),
        supports_search=True,
        search=AsyncMock(return_value=results),
    )
    later_parser = Mock(
        spec=BaseParser,
        platform=Platform("fourth", "Fourth"),
        supports_search=True,
        search=AsyncMock(return_value=[]),
    )
    disabled_parser = Mock(
        spec=BaseParser,
        platform=Platform("disabled", "Disabled"),
        supports_search=False,
        search=AsyncMock(return_value=[]),
    )
    service = ParserService(make_parser_config("first"))
    service._parsers.update(
        first=empty_parser,
        second=failed_parser,
        third=matching_parser,
        fourth=later_parser,
        disabled=disabled_parser,
    )

    batch = await service.search_batch("keyword", page=2, count=5)
    assert batch.results == results
    assert batch.platform == "third"
    assert batch.attempted_platforms == ["first", "second", "third"]

    empty_parser.search.assert_awaited_once_with("keyword", page=2, count=5)
    failed_parser.search.assert_awaited_once_with("keyword", page=2, count=5)
    matching_parser.search.assert_awaited_once_with("keyword", page=2, count=5)
    later_parser.search.assert_not_awaited()
    disabled_parser.search.assert_not_awaited()


@pytest.mark.asyncio
async def test_search_limits_results_to_requested_count(make_parser_config):
    results = [
        SearchResult(
            platform="bilibili",
            item_id=str(index),
            title=f"Example {index}",
            url=f"https://example.invalid/{index}",
        )
        for index in range(3)
    ]
    parser = Mock(
        spec=BaseParser,
        platform=Platform("bilibili", "Bilibili"),
        supports_search=True,
        search=AsyncMock(return_value=results),
    )
    service = ParserService(make_parser_config("bilibili"))
    service._parsers["bilibili"] = parser

    assert await service.search("bilibili", "keyword", count=2) == results[:2]


@pytest.mark.asyncio
async def test_search_fallback_reports_attempted_platforms_without_results(
    make_parser_config,
):
    first_parser = Mock(
        spec=BaseParser,
        platform=Platform("first", "First"),
        supports_search=True,
        search=AsyncMock(return_value=[]),
    )
    failed_parser = Mock(
        spec=BaseParser,
        platform=Platform("second", "Second"),
        supports_search=True,
        search=AsyncMock(side_effect=RuntimeError("unavailable")),
    )
    service = ParserService(make_parser_config("first"))
    service._parsers.update(first=first_parser, second=failed_parser)

    batch = await service.search_batch("keyword")

    assert batch.results == []
    assert batch.platform == ""
    assert batch.attempted_platforms == ["first", "second"]


@pytest.mark.asyncio
async def test_search_batch_uses_one_requested_platform_without_fallback(
    make_parser_config,
):
    result = SearchResult(
        platform="second",
        item_id="2",
        title="Second result",
        url="https://second.example/video/2",
    )
    first_parser = Mock(
        spec=BaseParser,
        platform=Platform("first", "First"),
        supports_search=True,
        search=AsyncMock(return_value=[]),
    )
    selected_parser = Mock(
        spec=BaseParser,
        platform=Platform("second", "Second"),
        supports_search=True,
        search=AsyncMock(return_value=[result]),
    )
    service = ParserService(make_parser_config("first"))
    service._parsers.update(first=first_parser, second=selected_parser)

    batch = await service.search_batch("keyword", platform_name="second")

    assert batch.results == [result]
    assert batch.platform == "second"
    assert batch.attempted_platforms == ["second"]
    first_parser.search.assert_not_awaited()
    selected_parser.search.assert_awaited_once_with("keyword", page=1, count=10)

    with pytest.raises(UnsupportedLinkError):
        await service.search_batch("keyword", platform_name="disabled")
