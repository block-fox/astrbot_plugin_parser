"""Shared fixtures for parser plugin tests."""

from collections.abc import Callable
from datetime import UTC
from pathlib import Path
from types import MethodType, SimpleNamespace
from typing import cast
from unittest.mock import Mock

import pytest

from data.plugins.astrbot_plugin_parser.core.config import PluginConfig


@pytest.fixture
def plugin_dir() -> Path:
    return Path(__file__).resolve().parents[1]


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption(
        "--live-parser",
        action="store_true",
        help="Run opt-in parser smoke tests against public platform URLs.",
    )


@pytest.fixture
def make_parser_config(tmp_path: Path) -> Callable[..., PluginConfig]:
    def create(name: str, **options: object) -> PluginConfig:
        settings = {"name": name, "use_proxy": False, "cookies": None, **options}
        config = SimpleNamespace(
            data_dir=tmp_path,
            cookie_dir=tmp_path,
            temp_dir=tmp_path,
            timezone=UTC,
            emoji_cdn="https://example.invalid/emoji",
            emoji_style="FACEBOOK",
            max_duration=60,
            max_size=10 * 1024 * 1024,
            result_ttl=900,
            network=SimpleNamespace(
                common_timeout=1, download_retry_times=1, download_timeout=60, proxy=""
            ),
            rules=SimpleNamespace(source_max_size=10, debounce_interval=0),
            search=SimpleNamespace(
                result_limit=10,
                cards_per_row=3,
                timeout=60,
                recall_results=True,
            ),
            send=SimpleNamespace(
                render_card=False,
                forward_threshold=4,
                always_forward=False,
                onebot_media_base_url="",
            ),
            parser=SimpleNamespace(**{name: SimpleNamespace(**settings)}),
        )
        config.get_cookies = MethodType(PluginConfig.get_cookies, config)
        config.set_cookies = MethodType(PluginConfig.set_cookies, config)
        config.save_config = Mock()
        getattr(config.parser, name).raw_data = lambda: settings
        return cast(PluginConfig, config)

    return create
