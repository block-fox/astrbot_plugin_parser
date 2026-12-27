"""Load and expose the plugin's configuration."""

from __future__ import annotations

import json
import zoneinfo
from collections.abc import Mapping, MutableMapping
from pathlib import Path
from types import MappingProxyType
from typing import Any, get_type_hints

from astrbot.api import logger
from astrbot.core.config.astrbot_config import AstrBotConfig
from astrbot.core.star.context import Context
from astrbot.core.utils.astrbot_path import (
    get_astrbot_plugin_data_path,
    get_astrbot_plugin_path,
    get_astrbot_temp_path,
)


class ConfigNode:
    _SCHEMA_CACHE: dict[type, dict[str, type]] = {}
    _FIELDS_CACHE: dict[type, set[str]] = {}

    @classmethod
    def _schema(cls) -> dict[str, type]:
        return cls._SCHEMA_CACHE.setdefault(cls, get_type_hints(cls))

    @classmethod
    def _fields(cls) -> set[str]:
        return cls._FIELDS_CACHE.setdefault(
            cls,
            {key for key in cls._schema() if not key.startswith("_")},
        )

    def __init__(self, data: MutableMapping[str, Any]):
        object.__setattr__(self, "_data", data)
        object.__setattr__(self, "_children", {})

    def __getattr__(self, key: str) -> Any:
        if key not in self._fields():
            raise AttributeError(key)

        value = self._data.get(key)
        field_type = self._schema()[key]
        if isinstance(field_type, type) and issubclass(field_type, ConfigNode):
            children: dict[str, ConfigNode] = self.__dict__["_children"]
            if key not in children:
                if not isinstance(value, MutableMapping):
                    raise TypeError(
                        f"[{self.__class__.__name__}] "
                        f"key {key} requires a mapping, got {type(value).__name__}"
                    )
                children[key] = field_type(value)
            return children[key]
        return value

    def __setattr__(self, key: str, value: Any) -> None:
        if key in self._fields():
            self._data[key] = value
            return
        object.__setattr__(self, key, value)

    def raw_data(self) -> Mapping[str, Any]:
        return MappingProxyType(self._data)

    def save_config(self) -> None:
        if not isinstance(self._data, AstrBotConfig):
            raise RuntimeError(
                f"{self.__class__.__name__}.save_config() requires AstrBotConfig"
            )
        self._data.save_config()


class ConfigNodeContainer:
    def __init__(
        self,
        nodes: list[dict[str, Any]],
        item_cls: type[ConfigNode],
        key_name="__template_key",
    ):
        self._nodes: dict[str, ConfigNode] = {}
        for node in nodes:
            key = node.get(key_name)
            if not key:
                logger.warning(f"[node] miss {key_name},skipped")
                continue
            if key in self._nodes:
                logger.warning(f"[node] {key} duplicated, covered")
            self._nodes[key] = item_cls(node)

    def __getattr__(self, name: str) -> ConfigNode:
        if name in self._nodes:
            return self._nodes[name]
        raise AttributeError(name)

    def __iter__(self):
        return iter(self._nodes.values())

    def keys(self):
        return self._nodes.keys()

    def items(self):
        return self._nodes.items()


class ParserItem(ConfigNode):
    __template_key: str
    enable: bool
    use_proxy: bool
    cookies: str | None
    show_body_text: bool | None
    show_cover: bool | None
    use_original_image: bool | None
    mixed_layout: bool | None
    show_work_content: bool | None
    text_max_length: int | None
    video_send_mode: str | None
    video_codec_list: list | None
    video_quality: str | None
    video_low_quality: str | None
    merge_video_messages: bool | None
    video_codec: str | None
    video_format: str | None
    block_pcdn: bool | None
    card_text_limit: int | None
    metube_url: str | None
    wait_timeout: int | None
    delete_after_fetch: bool | None
    nsfw: str | None
    max_page: int | None
    image_send_mode: str | None
    send_blue_links: bool | None

    @property
    def name(self) -> str:
        return self._data.get("__template_key")


class ParserConfig(ConfigNodeContainer):
    acfun: ParserItem
    allcpp: ParserItem
    bilibili: ParserItem
    douyin: ParserItem
    fanqie: ParserItem
    github: ParserItem
    instagram: ParserItem
    kuaishou: ParserItem
    metube: ParserItem
    miyoushe: ParserItem
    nga: ParserItem
    pixiv: ParserItem
    tiktok: ParserItem
    weibo: ParserItem
    weishi: ParserItem
    x: ParserItem
    xiaoheihe: ParserItem
    zhihu: ParserItem
    xiaohongshu: ParserItem
    youtube: ParserItem
    shipinhao: ParserItem
    qzone: ParserItem
    qqchannel: ParserItem
    tieba: ParserItem
    wechat_article: ParserItem
    steam: ParserItem
    v2ex: ParserItem
    hupu: ParserItem
    cnblogs: ParserItem
    toutiao: ParserItem
    douban: ParserItem
    csdn: ParserItem
    gitee: ParserItem
    gitlab: ParserItem
    linuxdo: ParserItem
    taptap: ParserItem

    def __init__(self, nodes: list[dict[str, Any]]):
        super().__init__(nodes, item_cls=ParserItem)

    def platforms(self) -> list[str]:
        return list(self._nodes.keys())

    def enabled_platforms(self) -> list[str]:
        return [k for k, v in self._nodes.items() if getattr(v, "enable", True)]


class ParseRules(ConfigNode):
    """Configure when parsing runs and which media it accepts."""

    parse_concurrency: int
    danmaku_concurrency: int
    whitelist: list[str]
    blacklist: list[str]

    arbiter: bool
    require_at_in_group: bool
    enable_reply_parse: bool
    debounce_interval: int

    source_max_size: int
    source_max_minute: int


class SearchConfig(ConfigNode):
    """Configure candidate search and selection behavior."""

    result_limit: int
    cards_per_row: int
    timeout: int
    recall_results: bool


class SendConfig(ConfigNode):
    """Configure how parsed media is sent to chat."""

    video_retry_times: int
    render_card: bool
    forward_threshold: int
    always_forward: bool
    onebot_video_upload: bool
    onebot_media_base_url: str | None
    audio_to_file: bool
    show_download_fail_tip: bool


class NetworkConfig(ConfigNode):
    """Configure request timeouts, retries, and the proxy address."""

    common_timeout: int
    download_timeout: int
    download_retry_times: int
    proxy: str


class BangumiDownloadConfig(ConfigNode):
    max_size_mb: int
    max_minutes: int
    high_only_size_mb: int
    high_only_minutes: int
    timeout_seconds: int


class PluginConfig(ConfigNode):
    rules: ParseRules
    search: SearchConfig
    send: SendConfig
    network: NetworkConfig
    bangumi_download: BangumiDownloadConfig

    parsers_template: list[dict[str, Any]]

    _plugin_name = "astrbot_plugin_parser"

    def __init__(self, config: AstrBotConfig, context: Context):
        config.setdefault("bangumi_download", {})
        super().__init__(config)
        self.context = context
        self.admins_id = self.context.get_config().get("admins_id", [])

        self.emoji_cdn = "https://cdn.jsdelivr.net/npm/emoji-datasource-facebook@14.0.0/img/facebook/64/"
        self.emoji_style = "FACEBOOK"

        self.max_duration = self.rules.source_max_minute * 60
        self.max_size = self.rules.source_max_size * 1024 * 1024
        self.result_ttl = 900

        tz = context.get_config().get("timezone")
        self.timezone = (
            zoneinfo.ZoneInfo(tz) if tz else zoneinfo.ZoneInfo("Asia/Shanghai")
        )

        self.data_dir = Path(get_astrbot_plugin_data_path()) / self._plugin_name
        self.plugin_dir = Path(get_astrbot_plugin_path()) / self._plugin_name
        self.temp_dir = Path(get_astrbot_temp_path())
        self.cookie_dir = self.data_dir / "cookies"
        self.cookie_dir.mkdir(parents=True, exist_ok=True)
        self.default_template_file = self.plugin_dir / "default_template.json"
        self.sample_file = self.plugin_dir / "tests" / "parsers" / "cases.toml"
        self.resource_dir = self.plugin_dir / "resources"
        self.logo_dir = self.plugin_dir / "views" / "parser" / "logos"
        self.video_button_path = self.resource_dir / "media_button.png"
        self.font_path = self.resource_dir / "HYSongYunLangHeiW-1.ttf"

        if not self.parsers_template:
            self.parsers_template[:] = self.load_parser_template(
                self.default_template_file
            )
            self.save_config()

        self.parser = ParserConfig(self.parsers_template)

    def get_cookies(self, platform: str) -> str:
        """Read the configured credentials for a platform"""
        return getattr(self.parser, platform).cookies or ""

    def set_cookies(
        self, platform: str, cookies: str, *, expected: str | None = None
    ) -> bool:
        """Persist a complete replacement for a platform's credentials"""
        item = getattr(self.parser, platform)
        previous = item.cookies
        if expected is not None and (previous or "") != expected:
            return False
        item.cookies = cookies
        try:
            self.save_config()
        except OSError:
            item.cookies = previous
            raise
        return True

    @staticmethod
    def load_parser_template(file: Path) -> list[dict[str, Any]]:
        try:
            with file.open(encoding="utf-8-sig") as f:
                template = json.loads(f.read())
                logger.info(f"template loaded: {file}")
                return template
        except Exception as e:
            logger.error(f"template loaded failed: {e}")
            return []

    def set_parser_enabled(self, umo: str, enabled: bool) -> None:
        previous = self.rules.blacklist
        currently_enabled = umo not in previous
        if enabled == currently_enabled:
            return
        self.rules.blacklist = (
            [key for key in previous if key != umo] if enabled else [*previous, umo]
        )
        try:
            self.save_config()
        except Exception:
            self.rules.blacklist = previous
            raise


def command_prefix(config: PluginConfig, event) -> str:
    """Use the active AstrBot profile, including per-conversation overrides."""
    context = getattr(config, "context", None)
    if context is None:
        return "/"
    prefixes = context.get_config(event.unified_msg_origin).get("wake_prefix", ["/"]) or []
    if isinstance(prefixes, str):
        return prefixes
    consumed = event.get_extra("_consumed_wake_prefix")
    if consumed and consumed in prefixes:
        return consumed
    return next((value for value in prefixes if value), "")
