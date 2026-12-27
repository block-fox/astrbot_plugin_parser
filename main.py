import re
from asyncio import Task, create_task, gather, to_thread
from contextlib import aclosing
from dataclasses import dataclass, field, replace
from functools import partial
from sys import maxsize
from time import monotonic

from aiocqhttp.exceptions import Error as OneBotError
from astrbot.api import logger
from astrbot.api.event import filter
from astrbot.api.star import Context, Star
from astrbot.core import AstrBotConfig
from astrbot.core.message.components import At, Image, Json, Plain, Reply
from astrbot.core.platform.astr_message_event import AstrMessageEvent
from astrbot.core.platform.message_type import MessageType
from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_message_event import (
    AiocqhttpMessageEvent,
)
from astrbot.core.platform.sources.qqofficial.qqofficial_message_event import (
    QQOfficialMessageEvent,
)
from astrbot.core.star.filter.command import GreedyStr
from astrbot.core.utils.session_waiter import SessionController, session_waiter

from .core.config import PluginConfig, command_prefix
from .core.downloaders.progress import DownloadProgress, current_download
from .core.exception import ParseException
from .core.models import LoginStatus
from .core.models.bilibili import BangumiSelection, BilibiliVideo
from .core.parsers.bilibili.bangumi import MIB
from .core.parsers.bilibili.download import DownloadArgs, parse_download_args
from .core.parsers.bilibili.parser import VideoDownloadOption
from .core.renderer import SearchCandidateRenderer
from .core.renderer.help import render_help
from .core.sender import PREVIEW_SECONDS, MessageSender
from .core.service import ParserService
from .core.utils.arbiter import ArbiterContext, EmojiLikeArbiter
from .core.utils.selection import SearchSelectionFilter
from .core.utils.share import (
    extract_json_url,
    extract_qq_card_url,
    extract_qqchannel_card,
)
from .core.web_controller import WebController


DOWNLOAD_QUESTIONS = (
    "请发送 AV、BV、ep、ss、md 号或 B 站链接。随时回复「取消下载」退出。",
    "要下载什么清晰度？例如 720P、1080P、1080P60、4K。回复「默认」选 720P。",
    "是否压制弹幕？回复「是」或「否」，默认不压制。",
    "请输入集数或分 P 序号。回复「默认」使用链接指定的剧集或分 P，未指定时选第 1 集或 P1。",
)


@dataclass(slots=True)
class DownloadGuide:
    expires_at: float
    answers: list[str] = field(default_factory=list)
    busy: bool = False


@dataclass(slots=True)
class BilibiliMenu:
    selection: BangumiSelection | BilibiliVideo
    expires_at: float
    select_episode: bool = False
    danmaku: bool = False
    busy: bool = False
    download_options: tuple[VideoDownloadOption, ...] = ()
    download_option: VideoDownloadOption | None = None
    direct_title: str = ""


VideoRequestKey = tuple[str, BilibiliVideo, bool, str]


@dataclass(slots=True)
class VideoRequest:
    sender: str
    progress: DownloadProgress
    task: Task


class ParserPlugin(Star):
    def __init__(self, context: Context, config: AstrBotConfig):
        super().__init__(context)
        self.cfg = PluginConfig(config, context=context)
        self.service = ParserService(self.cfg)
        self.sender = MessageSender(self.cfg, self.service)
        self.search_renderer = SearchCandidateRenderer(self.cfg)
        self.bilibili_menus: dict[tuple[str, str], BilibiliMenu | DownloadGuide] = {}
        self.bangumi_downloads: dict[tuple[str, str], tuple[DownloadProgress, Task]] = {}
        self.video_requests: dict[VideoRequestKey, VideoRequest] = {}
        self.arbiter = EmojiLikeArbiter()
        self.web_controller = WebController(context, self.cfg, self.service)

    async def initialize(self) -> None:
        """Start the parser service when AstrBot loads the plugin."""
        await self.service.initialize()
        registry = getattr(self.context, "service", None)
        if registry is not None:
            from .core.public_api import MediaParserImpl
            from .service_protocol import MediaParser

            registry.provide((MediaParser, MediaParserImpl(self.service)))

    async def terminate(self) -> None:
        """Stop the parser service when AstrBot unloads the plugin."""
        tasks = [task for _, task in self.bangumi_downloads.values()]
        tasks.extend(request.task for request in self.video_requests.values())
        for task in tasks:
            task.cancel()
        await gather(*tasks, return_exceptions=True)
        await self.web_controller.close()
        await self.service.terminate()

    async def _compete(self, event: AiocqhttpMessageEvent) -> bool:
        """Run OneBot arbitration for a message with a supported link"""
        raw = event.message_obj.raw_message
        if not isinstance(raw, dict):
            logger.warning(f"Unexpected raw_message type: {type(raw)}")
            return False
        return await self.arbiter.compete(
            bot=event.bot,
            ctx=ArbiterContext(
                message_id=int(raw["message_id"]),
                msg_time=int(raw["time"]),
                self_id=int(raw["self_id"]),
            ),
        )

    @staticmethod
    def _parser_scope(event: AstrMessageEvent) -> str:
        origin = event.unified_msg_origin
        if isinstance(event, AiocqhttpMessageEvent) and not event.is_private_chat():
            # AstrBot can isolate sessions by sender within the same QQ group.
            group = event.get_group_id()
            if group and ":" in origin:
                return f"{origin.rsplit(':', 1)[0]}:{group}"
        return origin

    @staticmethod
    async def _can_toggle(event: AstrMessageEvent) -> bool:
        if event.is_admin() is True:
            return True
        if not isinstance(event, AiocqhttpMessageEvent) or event.is_private_chat():
            return False
        group_id = event.get_group_id()
        if not group_id:
            return False
        raw = getattr(event.message_obj, "raw_message", None)
        sender = raw.get("sender") if isinstance(raw, dict) else None
        role = sender.get("role") if isinstance(sender, dict) else None
        if not role:
            try:
                member = await event.bot.call_action(
                    "get_group_member_info", group_id=group_id,
                    user_id=event.get_sender_id(), no_cache=True,
                )
            except (OneBotError, OSError, ValueError):
                logger.warning("Unable to verify the sender's QQ group role")
                return False
            role = member.get("role") if isinstance(member, dict) else None
        return role in ("owner", "admin")

    async def _toggle_parser(self, event: AstrMessageEvent, enabled: bool) -> str:
        if not await self._can_toggle(event):
            return "仅群主、群管理员和机器人管理员可以切换解析。"
        scope = self._parser_scope(event)
        self.cfg.set_parser_enabled(scope, enabled)
        if enabled and not self._parser_allowed(event):
            return "当前会话仍受解析名单限制，请联系机器人管理员。"
        target = "当前会话" if event.is_private_chat() else "本群"
        if enabled:
            return f"已开启{target}解析。"
        prefix = command_prefix(self.cfg, event)
        return f"已关闭{target}解析。发送 {prefix}开启解析 可恢复。"

    @filter.command("开启解析", alias={"开启本群解析"})
    async def open_parser(self, event: AstrMessageEvent):
        """开启当前会话的解析"""
        yield event.plain_result(await self._toggle_parser(event, True))

    @filter.command("关闭解析", alias={"关闭本群解析"})
    async def close_parser(self, event: AstrMessageEvent):
        """关闭当前会话的解析"""
        yield event.plain_result(await self._toggle_parser(event, False))

    @filter.command("parserhelp", alias={"解析帮助"})
    async def parser_help(self, event: AstrMessageEvent):
        """显示万能解析的指令与使用方法。"""
        image = await to_thread(
            render_help, self.cfg.font_path, command_prefix(self.cfg, event),
            tuple(p.display_name for p in self.service.searchable_platforms()),
            tuple(p.display_name for p in self.service.find_login_platforms()),
        )
        yield event.chain_result([Image.fromBytes(image)])

    @filter.command("bilidown", alias={"下载b站", "下载B站"}, priority=maxsize)
    async def bilidown(self, event: AstrMessageEvent, args: GreedyStr) -> None:
        """bilidown [ID 或链接] [清晰度] [是否压制弹幕] [集数或分 P]，留空进入引导。"""
        event.stop_event()
        if not self._parser_allowed(event):
            await event.send(event.plain_result("当前会话未开启解析。"))
            return
        try:
            self.service.bilibili()
        except ParseException as exc:
            await event.send(event.plain_result(exc.message))
            return
        await self.sender.search_selections.cancel(event)
        self._prune_menus()
        key = self._bilibili_key(event)
        guide = DownloadGuide(monotonic() + PREVIEW_SECONDS)
        self.bilibili_menus[key] = guide
        if not args.strip():
            await event.send(event.plain_result(DOWNLOAD_QUESTIONS[0]))
            return
        try:
            request = parse_download_args(args.split())
        except ParseException as exc:
            self.bilibili_menus.pop(key)
            prefix = command_prefix(self.cfg, event)
            await event.send(event.plain_result(f"{exc.message}\n发送 {prefix}bilidown 可逐步填写。"))
            return
        await self._prepare_download(event, guide, request)

    async def _prepare_download(
        self, event: AstrMessageEvent, guide: DownloadGuide, args: DownloadArgs,
    ) -> None:
        key = self._bilibili_key(event)
        guide.busy = True
        menu = None
        try:
            details = await self.service.prepare_bili_download(args)
            if self.bilibili_menus.get(key) is not guide:
                return
            menu = BilibiliMenu(
                details.selection, monotonic() + PREVIEW_SECONDS, danmaku=args.danmaku,
                busy=True, download_options=details.options, direct_title=details.title,
            )
            self.bilibili_menus[key] = menu
            for number, option in enumerate(details.options, 1):
                if option.streams.quality == args.quality:
                    await self._select_quality(event, menu, number)
                    return
            await event.send(event.plain_result(
                f"{details.title}\n所选画质暂不可用，请回复其他画质编号或「取消下载」。\n"
                + self._quality_list(menu.download_options)
            ))
        except Exception as exc:
            if self.bilibili_menus.get(key) is not (menu or guide):
                return
            self.bilibili_menus.pop(key)
            if isinstance(exc, ParseException):
                message = exc.message
            else:
                logger.warning("Failed to prepare Bilibili download: %s", type(exc).__name__)
                message = "未能获取视频信息，请核对编号或链接后重试。"
            prefix = command_prefix(self.cfg, event)
            await event.send(event.plain_result(f"{message}\n发送 {prefix}bilidown 可重新选择。"))
        finally:
            if menu:
                menu.busy = False
                menu.expires_at = monotonic() + PREVIEW_SECONDS
            elif self.bilibili_menus.get(key) is guide:
                self.bilibili_menus.pop(key)

    async def _answer_download_guide(
        self, event: AstrMessageEvent, guide: DownloadGuide, text: str,
    ) -> None:
        # Let other commands (including prefix-free private chat commands) through.
        if not text or event.get_extra("_consumed_wake_prefix") or event.get_extra("handlers_parsed_params"):
            return
        key = self._bilibili_key(event)
        if monotonic() >= guide.expires_at:
            self.bilibili_menus.pop(key, None)
            prefix = command_prefix(self.cfg, event)
            await event.send(event.plain_result(f"下载引导已过期，发送 {prefix}bilidown 可重新开始。"))
            return
        event.stop_event()
        if text in {"取消下载", "取消"}:
            self.bilibili_menus.pop(key, None)
            await event.send(event.plain_result("已取消下载。"))
            return
        if guide.busy:
            return
        values = [*guide.answers, text]
        try:
            args = parse_download_args(values, guided=True)
        except ParseException as exc:
            await event.send(event.plain_result(f"{exc.message} 回复「取消下载」退出。"))
            return
        if len(values) == len(DOWNLOAD_QUESTIONS):
            await self._prepare_download(event, guide, args)
            return
        guide.answers = values
        guide.expires_at = monotonic() + PREVIEW_SECONDS
        await event.send(event.plain_result(DOWNLOAD_QUESTIONS[len(values)]))

    @filter.command("找片")
    async def search_items(self, event: AstrMessageEvent):
        """找片 <搜索词>，也可用 B站找片、抖音找片、A站找片..."""
        # 此处仅用于显式注册命令
        pass

    @filter.command("找番", alias={"番剧搜索"})
    async def search_bangumi(self, event: AstrMessageEvent):
        """找番 <关键词>，搜索 B 站番剧与影视。"""
        pass

    @filter.event_message_type(filter.EventMessageType.ALL)
    async def on_search_command(self, event: AstrMessageEvent):
        """监听 XX找片 命令，并对候选列表进行选择"""
        if not event.is_at_or_wake_command:
            return
        initial_command = event.message_str.partition(" ")[0].casefold()
        platforms = self.service.searchable_platforms()
        platform_routes = {
            f"{platform.display_name}找片".casefold(): platform
            for platform in platforms
        }
        if initial_command not in {"找片", "找番", "番剧搜索"} and initial_command not in platform_routes:
            return
        if not self._parser_allowed(event):
            return
        self.bilibili_menus.pop(self._bilibili_key(event), None)
        selection_id, selection_filter = await self.sender.search_selections.begin(
            event
        )
        while self.sender.search_selections.is_current(event, selection_id):
            if not event.is_at_or_wake_command:
                return
            command, _, search_term = event.message_str.partition(" ")
            command = command.casefold()
            search_term = search_term.strip()
            is_bangumi_search = command in {"找番", "番剧搜索"}
            if is_bangumi_search:
                selected_platforms = [platform for platform in platforms if platform.name == "bilibili"]
                is_generic_search = False
            elif command == "找片":
                selected_platforms = platforms
                is_generic_search = True
            elif command in platform_routes:
                selected_platforms = [platform_routes[command]]
                is_generic_search = False
            else:
                return

            if not search_term:
                yield event.plain_result("请输入搜索关键词")
                await self.sender.search_selections.clear(event, selection_id)
                return
            if not selected_platforms:
                yield event.plain_result("B 站解析器未启用" if is_bangumi_search else "当前没有启用的视频搜索平台")
                await self.sender.search_selections.clear(event, selection_id)
                return

            if is_bangumi_search:
                results = await self.service.search_bangumi(search_term, count=self.cfg.search.result_limit)
                attempted = "B站"
            else:
                batch = await self.service.search_batch(
                    search_term,
                    platform_name="" if is_generic_search else selected_platforms[0].name,
                    count=self.cfg.search.result_limit,
                )
                results = batch.results
                attempted = ", ".join(batch.attempted_platforms) or "none"

            if not self.sender.search_selections.is_current(event, selection_id):
                return
            if not results:
                yield event.plain_result(
                    f"搜索失败或没有找到相关内容，已尝试平台：{attempted}"
                )
                await self.sender.search_selections.clear(event, selection_id)
                return

            if is_generic_search:
                platform_names = {
                    platform.name: platform.display_name
                    for platform in self.service.searchable_platforms()
                }
                results = [
                    replace(
                        result,
                        author=(
                            f"{platform_names.get(result.platform, result.platform)}  {result.author}"
                            if result.author
                            else platform_names.get(result.platform, result.platform)
                        ),
                    )
                    for result in results
                ]

            try:
                image = await self.search_renderer.render(
                    results, thumbnail_loader=self.service.search_thumbnail
                )
                if not self.sender.search_selections.is_current(event, selection_id):
                    return
                message_id = await self.sender.send_search_candidates(event, image)
                self.sender.search_selections.set_message(
                    event, selection_id, message_id
                )
            except Exception:
                logger.exception("Failed to render parser search candidates")
                lines = ["搜索结果"]
                lines.extend(
                    f"{index}. {item.title}\n   {item.author} {item.subtitle}".rstrip()
                    for index, item in enumerate(results, start=1)
                )
                yield event.plain_result("\n".join(lines))

            replacement = await self._wait_for_search_selection(
                event, selection_id, selection_filter, results, command
            )
            event.stop_event()
            if replacement is not None:
                await self.sender.search_selections.clear(
                    event, selection_id, recall=True
                )
            else:
                await self.sender.search_selections.cancel_pending(event, selection_id)
            if replacement is None:
                return
            event = replacement
            selection_id, selection_filter = await self.sender.search_selections.begin(
                event
            )

    async def _wait_for_search_selection(
        self,
        event: AstrMessageEvent,
        selection_id: str,
        selection_filter: SearchSelectionFilter,
        results,
        command: str,
    ) -> AstrMessageEvent | None:
        """Wait for a candidate number or return a replacement search request.

        Args:
            event: The event that sent the candidate menu.
            selection_id: ID of the active menu.
            selection_filter: Filter restricting replies to its requester.
            results: Candidates in the order shown to the user.
            command: Command used for the current search.

        Returns:
            A new search command event, or None when selection ends.
        """
        replacement = None

        @session_waiter(timeout=self.cfg.search.timeout)
        async def wait_selection(
            controller: SessionController,
            selection_event: AstrMessageEvent,
        ) -> None:
            nonlocal replacement
            if not self.sender.search_selections.is_current(event, selection_id):
                controller.stop()
                return
            if not self._parser_allowed(selection_event):
                controller.stop()
                return

            next_command, separator, _ = selection_event.message_str.partition(" ")
            available_search_commands = {
                f"{platform.display_name}找片".casefold()
                for platform in self.service.searchable_platforms()
            }
            if separator and (
                next_command.casefold() in {"找片", "找番", "番剧搜索"}
                or next_command.casefold() in available_search_commands
            ):
                replacement = selection_event
                controller.stop()
                return

            value = selection_event.message_str.strip()
            if isinstance(selection_event, AiocqhttpMessageEvent):
                reply = next(
                    (s for s in selection_event.get_messages() if isinstance(s, Reply)), None
                )
                if reply and (
                    selection_event.unified_msg_origin, str(reply.id)
                ) in self.sender.previews:
                    # AstrBot's session waiter consumes the event before ordinary handlers.
                    await self.on_bangumi_reply(selection_event)
                    return
            if not re.fullmatch(r"[0-9]{1,6}", value):
                return
            index = int(value) - 1
            if not 0 <= index < len(results):
                return
            if not self.sender.search_selections.claim(event, selection_id):
                controller.stop()
                return
            controller.stop()
            try:
                result = await self.service.parse_url(results[index].url)
                if not self.sender.search_selections.is_current(event, selection_id):
                    return
                sent = await self._send_chat_result(selection_event, result)
                if sent:
                    await self.sender.search_selections.clear(
                        event, selection_id, recall=True
                    )
            except Exception as exc:
                logger.warning("Failed to parse selected search item: %s", exc)
                await selection_event.send(
                    selection_event.plain_result(
                        "The selected media could not be parsed."
                    )
                )
            finally:
                await self.sender.search_selections.clear(
                    event, selection_id, recall=False
                )

        try:
            await wait_selection(event, selection_filter)
        except TimeoutError:
            logger.info("Search result selection timed out for %s", command)
        return replacement

    @staticmethod
    def _bilibili_key(event: AstrMessageEvent) -> tuple[str, str]:
        return event.unified_msg_origin, event.get_sender_id()

    def _prune_menus(self) -> None:
        now = monotonic()
        for key, menu in list(self.bilibili_menus.items()):
            if menu.expires_at + PREVIEW_SECONDS <= now and not menu.busy:
                self.bilibili_menus.pop(key)

    async def _send_chat_result(self, event: AstrMessageEvent, result) -> bool:
        sent = await self.sender.send_parse_result(event, result)
        if sent and (selection := getattr(result, "bangumi", None)):
            await self.sender.search_selections.cancel(event)
            self._prune_menus()
            key = self._bilibili_key(event)
            if isinstance(event, AiocqhttpMessageEvent):
                # The first selection must quote the preview. Only subsequent steps
                # (quality, confirmation, episode number) consume unquoted replies.
                self.bilibili_menus.pop(key, None)
                return True
            menu = BilibiliMenu(selection, monotonic() + PREVIEW_SECONDS)
            self.bilibili_menus[key] = menu
            try:
                await event.send(event.plain_result("若要下载本集请回 1，查看其他剧集请回 2"))
            except Exception:
                if self.bilibili_menus.get(key) is menu:
                    self.bilibili_menus.pop(key)
                raise
        return sent

    @staticmethod
    def _quality_list(options: tuple[VideoDownloadOption, ...]) -> str:
        return "\n".join(f"{index}. {option.label}" for index, option in enumerate(options, 1))

    async def _show_quality_menu(self, event: AstrMessageEvent, menu: BilibiliMenu) -> None:
        key = self._bilibili_key(event)
        selection = menu.selection
        if isinstance(selection, BilibiliVideo):
            options = await self.service.bilibili().download_options(selection, danmaku=menu.danmaku)
            title = f"{selection.bvid} P{selection.page_index + 1}"
        else:
            if job := self.bangumi_downloads.get(key):
                await event.send(event.plain_result(job[0].summary()))
                return
            options = await self.service.bangumi().download_options(selection.episode)
            title = f"《{selection.title}》{selection.episode.label}"
        if self.bilibili_menus.get(key) is not menu:
            return
        heading = "请选择弹幕版画质" if menu.danmaku else "请选择下载画质"
        lines = [title, f"{heading}，直接回复编号，或回复「取消下载」。"]
        lines.append(self._quality_list(options))
        await event.send(event.plain_result("\n".join(lines)))
        menu.download_options = options

    async def _select_quality(self, event: AstrMessageEvent, menu: BilibiliMenu, number: int) -> None:
        menu.download_option = None
        if not 1 <= number <= len(menu.download_options):
            await event.send(event.plain_result("画质编号无效，请重新选择或回复「取消下载」。"))
            return
        option = menu.download_options[number - 1]
        if isinstance(menu.selection, BilibiliVideo):
            size = await self.service.bilibili().estimate_download(option)
            limit = self.cfg.max_size
        else:
            bangumi = self.service.bangumi()
            size = await bangumi.estimate_download(option)
            limit = bangumi.max_size
        if self.bilibili_menus.get(self._bilibili_key(event)) is not menu:
            return
        estimate = f"预计 {size / MIB:,.1f} MiB（含音频）" if size is not None else "B 站暂未提供媒体大小"
        if menu.danmaku:
            estimate += "，压制弹幕后大小会变化"
        exceeds_limit = size is not None and size > limit
        if exceeds_limit:
            prompt = f"超过 {limit / MIB:,.0f} MiB 上限，请回复其他画质编号或「取消下载」。"
        else:
            prompt = "回复「确认下载」开始，或回复「取消下载」。"
        summary = f"{option.label}  {estimate}"
        if menu.direct_title:
            selection = menu.selection
            if isinstance(selection, BilibiliVideo):
                reference = f"{selection.bvid}  P{selection.page_index + 1}"
                duration = selection.duration
            else:
                reference = f"ep{selection.episode.id}"
                duration = selection.episode.duration
            if duration:
                reference += f"  时长 {duration // 60}:{duration % 60:02d}"
            mode = "压制弹幕" if menu.danmaku else "无弹幕"
            summary = f"{menu.direct_title}\n{reference}\n{option.label}  {mode}\n{estimate}"
            if exceeds_limit:
                prompt += "\n" + self._quality_list(menu.download_options)
        await event.send(event.plain_result(f"{summary}\n{prompt}"))
        if not exceeds_limit:
            menu.download_option = option

    async def _confirm_download(self, event: AstrMessageEvent, menu: BilibiliMenu) -> None:
        option = menu.download_option
        if option is None:
            await event.send(event.plain_result("请先回复画质编号。"))
            return
        selection = menu.selection
        if isinstance(selection, BilibiliVideo):
            job = (event.unified_msg_origin, selection, menu.danmaku, option.label)
            if job in self.video_requests:
                await event.send(event.plain_result("这个版本正在处理，请稍候。"))
                return
            label = "弹幕版" if menu.danmaku else "普通版"
            progress = DownloadProgress(f"{selection.bvid} P{selection.page_index + 1} {label} {option.label}")
            progress.stage = "正在准备视频"
            task = create_task(self._send_requested_video(event, job, option, progress))
            self.video_requests[job] = VideoRequest(event.get_sender_id(), progress, task)
        else:
            key = self._bilibili_key(event)
            if active := self.bangumi_downloads.get(key):
                await event.send(event.plain_result(active[0].summary()))
                return
            progress = DownloadProgress(f"《{selection.title}》{selection.episode.label}")
            task = create_task(self._download_bangumi(
                event, selection, option, progress, danmaku=menu.danmaku,
            ))
            self.bangumi_downloads[key] = (progress, task)
        menu.download_option = None
        menu.download_options = ()

    async def _handle_bilibili_reply(
        self, event: AstrMessageEvent, text: str, *, quoted: BangumiSelection | BilibiliVideo | None = None,
    ) -> bool:
        text = text.strip()
        key = self._bilibili_key(event)
        menu = self.bilibili_menus.get(key)
        if not quoted and isinstance(menu, DownloadGuide):
            await self._answer_download_guide(event, menu, text)
            return True
        is_number = re.fullmatch(r"[0-9]{1,6}", text) is not None
        if not is_number and text not in {"确认下载", "取消下载"}:
            return False
        if quoted and menu and menu.busy:
            event.stop_event()
            await event.send(event.plain_result("上一条请求正在处理，请稍候。"))
            return True
        if quoted:
            self._prune_menus()
            menu = BilibiliMenu(quoted, monotonic() + PREVIEW_SECONDS, danmaku=text == "2")
            self.bilibili_menus[key] = menu
        if not isinstance(menu, BilibiliMenu):
            return False
        number = int(text) if is_number else 0
        selection = menu.selection
        if not quoted and not menu.download_options:
            if not is_number or not isinstance(selection, BangumiSelection):
                return False
            maximum = len(selection.episodes) if menu.select_episode else 2
            if not 1 <= number <= maximum:
                return False
        now = monotonic()
        if not menu.busy and menu.expires_at <= now:
            self.bilibili_menus.pop(key)
            if now >= menu.expires_at + PREVIEW_SECONDS:
                return False
            event.stop_event()
            if menu.direct_title:
                prefix = command_prefix(self.cfg, event)
                await event.send(event.plain_result(f"下载确认已过期，请重新发送 {prefix}bilidown。"))
                return True
            kind = "番剧" if isinstance(selection, BangumiSelection) else "视频"
            await event.send(event.plain_result(f"{kind}选单已过期，请重新发送{kind}链接"))
            return True
        event.stop_event()
        if menu.busy:
            if menu.direct_title and text == "取消下载":
                self.bilibili_menus.pop(key)
                await event.send(event.plain_result("已取消下载。"))
            return True
        menu.busy = True
        try:
            if text == "取消下载":
                menu.download_options = ()
                menu.download_option = None
                if menu.direct_title:
                    await event.send(event.plain_result("已取消下载。"))
                elif isinstance(event, AiocqhttpMessageEvent):
                    await event.send(event.plain_result("已取消下载。可重新引用解析聊天记录选择。"))
                else:
                    await event.send(event.plain_result("已取消下载。回 1 可重新选择画质，回 2 查看其他剧集。"))
            elif text == "确认下载":
                await self._confirm_download(event, menu)
            elif menu.download_options:
                await self._select_quality(event, menu, number)
            elif isinstance(selection, BangumiSelection) and menu.select_episode:
                result = await self.service.parse_url(selection.episodes[number - 1].url)
                if self.bilibili_menus.get(key) is menu:
                    await self._send_chat_result(event, result)
            elif isinstance(selection, BangumiSelection) and number == (3 if quoted else 2):
                try:
                    image = await self.search_renderer.render_bangumi_episodes(
                        selection, thumbnail_loader=self.service.search_thumbnail,
                    )
                    response = event.chain_result([Image.fromBytes(image)])
                except Exception:
                    logger.exception("Failed to render Bilibili episode selection")
                    lines = [
                        f"{index}. {episode.label} {episode.title}".rstrip()
                        for index, episode in enumerate(selection.episodes, 1)
                    ]
                    response = event.plain_result("\n".join([selection.title, *lines]))
                if self.bilibili_menus.get(key) is menu:
                    await event.send(response)
                    menu.select_episode = True
            else:
                await self._show_quality_menu(event, menu)
        except ParseException as exc:
            if self.bilibili_menus.get(key) is menu:
                await event.send(event.plain_result(exc.message))
        except Exception as exc:
            logger.warning("Failed to handle Bilibili menu: %s", type(exc).__name__)
            if self.bilibili_menus.get(key) is menu:
                await event.send(event.plain_result("视频处理失败，请稍后重试"))
        finally:
            menu.busy = False
            menu.expires_at = monotonic() + PREVIEW_SECONDS
            if (
                (menu.direct_title or isinstance(event, AiocqhttpMessageEvent))
                and self.bilibili_menus.get(key) is menu
                and not menu.select_episode and not menu.download_options
            ):
                self.bilibili_menus.pop(key)
        return True

    async def _download_bangumi(
        self, event: AstrMessageEvent, selection: BangumiSelection,
        option: VideoDownloadOption, progress: DownloadProgress,
        *, danmaku: bool = False,
    ) -> None:
        key = self._bilibili_key(event)
        scope = current_download.set(progress)
        try:
            prefix = command_prefix(self.cfg, event)
            await event.send(event.plain_result(
                f"正在开始下载{progress.title}（{option.label}）。"
                f"发送 {prefix}下载进度 查看进度，{prefix}暂停下载 暂停。"
            ))
            await progress.wait()
            bangumi = self.service.bangumi()
            if danmaku:
                result = await bangumi.download(selection.episode, option, danmaku=True)
            else:
                result = await bangumi.download(selection.episode, option)
            sent = await self.sender.send_parse_result(event, result)
            await self._report_video_delivery(
                event, progress, sent, "本集视频发送失败，请重新选择本集重试",
            )
        except ParseException as exc:
            await event.send(event.plain_result(exc.message))
        except Exception as exc:
            logger.warning("Bilibili episode download failed (ep%s): %s", selection.episode.id, type(exc).__name__)
            await event.send(event.plain_result("剧集下载失败，请稍后重试"))
        finally:
            current_download.reset(scope)
            self.bangumi_downloads.pop(key, None)

    @filter.command("下载进度")
    async def bangumi_download_progress(self, event: AstrMessageEvent):
        """Show this sender's downloads and FFmpeg progress in the current chat."""
        key = self._bilibili_key(event)
        summaries = []
        if job := self.bangumi_downloads.get(key):
            summaries.append(job[0].summary())
        summaries.extend(
            request.progress.summary()
            for (origin, _, _, _), request in self.video_requests.items()
            if (origin, request.sender) == key
        )
        yield event.plain_result("\n\n".join(summaries) or "当前没有进行中的下载或弹幕压制任务。")

    @filter.command("暂停下载")
    async def pause_bangumi_download(self, event: AstrMessageEvent):
        """Pause the caller's episode download in this conversation."""
        job = self.bangumi_downloads.get(self._bilibili_key(event))
        if not job:
            yield event.plain_result("当前没有进行中的番剧下载")
            return
        progress = job[0]
        if progress.sending:
            yield event.plain_result(progress.summary())
            return
        if progress.encoding_duration:
            yield event.plain_result(f"{progress.summary()}\n弹幕压制阶段无法暂停。")
            return
        await progress.pause()
        prefix = command_prefix(self.cfg, event)
        yield event.plain_result(f"{progress.summary()}\n发送 {prefix}继续下载 恢复。")

    @filter.command("继续下载")
    async def resume_bangumi_download(self, event: AstrMessageEvent):
        """Resume the caller's paused episode download."""
        job = self.bangumi_downloads.get(self._bilibili_key(event))
        if not job:
            yield event.plain_result("当前没有进行中的番剧下载")
            return
        progress = job[0]
        if not progress.paused:
            yield event.plain_result(progress.summary())
            return
        progress.resume()
        yield event.plain_result(f"已继续下载{progress.title}")

    async def _send_requested_video(
        self, event: AstrMessageEvent, job: VideoRequestKey, option: VideoDownloadOption,
        progress: DownloadProgress,
    ) -> None:
        _, part, danmaku, _ = job
        scope = current_download.set(progress)
        try:
            prefix = command_prefix(self.cfg, event)
            await event.send(event.plain_result(
                f"正在准备 {progress.title}，发送 {prefix}下载进度 查看进度。"
            ))
            result = await self.service.bilibili().requested_video(part, option, danmaku=danmaku)
            sent = await self.sender.send_parse_result(event, result)
            await self._report_video_delivery(event, progress, sent, "视频发送失败，请稍后重试。")
        except ParseException as exc:
            await event.send(event.plain_result(exc.message))
        except Exception as exc:  # noqa: BLE001 - report background task failures without signed URLs
            logger.warning(
                "Bilibili video request failed for %s: %s", part.bvid, type(exc).__name__
            )
            await event.send(event.plain_result("视频处理失败，请稍后重试。"))
        finally:
            current_download.reset(scope)
            self.video_requests.pop(job, None)

    async def _report_video_delivery(
        self, event: AstrMessageEvent, progress: DownloadProgress, sent: bool, failure: str,
    ) -> None:
        try:
            if sent and progress.sent_video_bytes:
                elapsed = max(0, round(monotonic() - progress.started_at))
                hours, remainder = divmod(elapsed, 3600)
                minutes, seconds = divmod(remainder, 60)
                if hours:
                    duration = f"{hours} 小时 {minutes} 分钟"
                elif minutes:
                    duration = f"{minutes} 分钟 {seconds} 秒"
                else:
                    duration = f"{seconds} 秒"
                text = f"视频下载成功，大小 {progress.sent_video_bytes / 1_000_000:.2f} MB，耗时 {duration}"
                confirmation_id = getattr(getattr(event, "message_obj", None), "message_id", None)
                if isinstance(event, AiocqhttpMessageEvent) and confirmation_id:
                    await event.send(event.chain_result([Reply(id=confirmation_id), Plain(text)]))
                else:
                    await event.send(event.plain_result(text))
            elif progress.delivery_unconfirmed:
                await event.send(event.plain_result("视频已下载，暂未确认 QQ 投递，请留意聊天记录。"))
            elif not sent:
                await event.send(event.plain_result(failure))
        except Exception as exc:  # noqa: BLE001 - the delivery result is already known
            logger.warning("Could not send the Bilibili delivery notice: %s", type(exc).__name__)

    async def _handle_preview_reply(
        self, event: AiocqhttpMessageEvent, reply: Reply, text: str
    ) -> bool:
        key = (event.unified_msg_origin, str(reply.id))
        preview = self.sender.previews.get(key)
        if not preview:
            return False
        expires, target = preview
        choices = ("1", "2", "3") if isinstance(target, BangumiSelection) else ("1", "2")
        if text not in choices:
            # A reply to this card cannot also be an answer to an older menu.
            return True
        if monotonic() >= expires:
            event.stop_event()
            self.sender.previews.pop(key, None)
            await event.send(event.plain_result("这条解析记录已过期，请重新发送链接。"))
            return True
        await self.sender.search_selections.cancel(event)
        return await self._handle_bilibili_reply(event, text, quoted=target)

    @filter.event_message_type(filter.EventMessageType.ALL, priority=maxsize)
    async def on_bangumi_reply(self, event: AstrMessageEvent) -> None:
        """Route quoted previews independently of group mention and link parsing rules."""
        if not self._parser_allowed(event):
            return
        text = ""
        if isinstance(event, AiocqhttpMessageEvent):
            chain = event.get_messages()
            reply = next((seg for seg in chain if isinstance(seg, Reply)), None)
            if reply:
                plain = "".join(seg.text for seg in chain if isinstance(seg, Plain)).strip()
                text = plain or event.message_str.strip()
                if await self._handle_preview_reply(event, reply, text):
                    return
                if str(reply.sender_id) != event.get_self_id():
                    return
        await self._handle_bilibili_reply(event, text or event.message_str)

    def _parser_allowed(self, event: AstrMessageEvent) -> bool:
        rules = self.cfg.rules
        scopes = {event.unified_msg_origin, self._parser_scope(event)}
        if rules.whitelist and scopes.isdisjoint(rules.whitelist):
            return False
        return scopes.isdisjoint(rules.blacklist)

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("扫码登录")
    async def login(self, event: AstrMessageEvent, search_term: GreedyStr):
        """扫码登录 <平台搜索词>"""
        matches = self.service.find_login_platforms(search_term.strip() or "bili")
        if len(matches) != 1:
            candidates = matches or self.service.find_login_platforms()
            options = "、".join(
                f"{platform.display_name}（{platform.name}）" for platform in candidates
            )
            if not candidates:
                message = "当前没有已启用且支持登录的解析平台"
            elif matches:
                message = f"匹配到多个平台，请缩小搜索范围：{options}"
            else:
                message = f"未匹配到可登录的平台。可登录平台：{options}"
            yield event.plain_result(message)
            return

        status_messages = {
            LoginStatus.SCANNED: "二维码已扫描，请确认登录",
            LoginStatus.SUCCESS: "登录成功",
            LoginStatus.EXPIRED: "二维码过期，请重新生成",
            LoginStatus.TIMEOUT: "二维码登录超时，请重新生成",
            LoginStatus.FAILED: "登录失败，请重新发起登录",
            LoginStatus.CREDENTIALS_REJECTED: "已确认扫码，但平台未接受这次登录的凭证",
            LoginStatus.VERIFICATION_REQUIRED: "平台要求额外验证，请在官方应用或网页完成验证后重新登录",
            LoginStatus.BROWSER_COOKIE_REQUIRED: "平台要求官网浏览器签发的标识。请在插件设置中补充 Cookie 后重试，小红书需要 a1，知乎需要 x-du-bid",
            LoginStatus.SAVE_FAILED: "平台已确认登录，但保存凭据失败",
            LoginStatus.BUSY: "此平台已有登录流程",
        }
        async with aclosing(self.service.login(matches[0].name)) as updates:
            async for update in updates:
                if update.status == LoginStatus.QR_READY and update.qr_code is not None:
                    yield event.chain_result([Image.fromBytes(update.qr_code)])
                elif message := status_messages.get(update.status):
                    yield event.plain_result(message)

    @filter.event_message_type(filter.EventMessageType.ALL)
    async def on_message(self, event: AstrMessageEvent) -> None:
        """监听消息，检测链接"""
        session_id = event.unified_msg_origin
        if not self._parser_allowed(event):
            return
        rules = self.cfg.rules

        chain = event.get_messages()
        if not chain:
            return

        text = event.message_str
        self_id = event.get_self_id()
        mentioned_ids: set[str] = set()
        for seg in chain:
            if isinstance(seg, At):
                mentioned_ids.add(str(seg.qq))
            elif isinstance(seg, Plain):
                mentioned_ids.update(re.findall(r"<@!?([^>\s]+)>", seg.text))
        if (
            rules.require_at_in_group
            and event.get_message_type() == MessageType.GROUP_MESSAGE
            and self_id not in mentioned_ids
            and "qq_official" not in mentioned_ids
        ):
            return
        if (
            mentioned_ids
            and self_id not in mentioned_ids
            and "qq_official" not in mentioned_ids
        ):
            return

        is_qq_official = isinstance(event, QQOfficialMessageEvent)
        raw_data = None
        if is_qq_official:
            raw_data = getattr(event.message_obj.raw_message, "raw_data", None)
        channel_card = None
        for seg in chain:
            if isinstance(seg, Json):
                channel_card = extract_qqchannel_card(seg.data)
                if (
                    url := channel_card.url
                    if channel_card
                    else extract_json_url(seg.data)
                ):
                    text = url
                    break
        else:
            if is_qq_official:
                channel_card = extract_qqchannel_card(raw_data)
                text = (
                    channel_card.url
                    if channel_card
                    else extract_qq_card_url(text, raw_data) or text
                )

        reply_seg = next((seg for seg in chain if isinstance(seg, Reply)), None)
        if rules.enable_reply_parse and reply_seg:
            reply_texts = []
            reply_card = None
            for seg in reply_seg.chain or []:
                if isinstance(seg, Plain):
                    reply_texts.append(seg.text)
                elif isinstance(seg, Json):
                    card = extract_qqchannel_card(seg.data)
                    reply_card = reply_card or card
                    reply_texts.append(card.url if card else extract_json_url(seg.data))
            reply_text = "".join(value for value in reply_texts if value)
            if is_qq_official:
                quoted_data = None
                if (
                    isinstance(raw_data, dict)
                    and str(raw_data.get("message_type")) == "103"
                ):
                    elements = raw_data.get("msg_elements")
                    if isinstance(elements, list) and elements:
                        quoted_data = elements[0]
                reply_card = reply_card or extract_qqchannel_card(quoted_data)
                reply_text = (
                    reply_card.url
                    if reply_card
                    else extract_qq_card_url(reply_text, quoted_data) or reply_text
                )
            if reply_text:
                text = reply_text
                channel_card = reply_card

        before_parse = (
            partial(self._compete, event)
            if isinstance(event, AiocqhttpMessageEvent) and not event.is_private_chat()
            else None
        )
        await self.service.parse_message(
            text,
            session_id,
            before_parse=before_parse,
            channel_card=channel_card,
            send_result=partial(self._send_chat_result, event),
        )

    @filter.llm_tool(name="search_media")
    async def llm_search_media(
        self,
        event: AstrMessageEvent,
        keyword: str,
        platform: str = "",
    ) -> str:
        """Search supported platforms and return media candidates with parseable URLs.

        Args:
            keyword(string): Search phrase for the media.
            platform(string): Optional platform identifier such as bilibili, douyin,
                or acfun. When omitted, searches platforms in configured order and
                uses the first non-empty batch.

        Returns:
            Numbered media candidates with URLs that can be passed to
            parse_media_url.
        """
        if not self._parser_allowed(event):
            return "Media parsing is disabled for this conversation."
        keyword = keyword.strip()
        if not keyword:
            return "Please provide a search keyword."

        platforms = self.service.searchable_platforms()
        requested_platform = platform.strip().casefold()
        platform_name = ""
        if requested_platform:
            selected_platform = next(
                (
                    item
                    for item in platforms
                    if requested_platform
                    in (item.name.casefold(), item.display_name.casefold())
                ),
                None,
            )
            if selected_platform is None:
                options = ", ".join(
                    f"{item.display_name} ({item.name})" for item in platforms
                )
                return f"Unsupported search platform. Available platforms: {options or 'none'}"
            platform_name = selected_platform.name

        try:
            batch = await self.service.search_batch(
                keyword,
                platform_name=platform_name,
                count=self.cfg.search.result_limit,
            )
        except Exception:
            logger.exception("Media search failed")
            return "Media search failed."

        results = batch.results
        if not results:
            attempted = ", ".join(batch.attempted_platforms) or "none"
            return f"No matching media found. Platforms tried: {attempted}."

        platform_names = {item.name: item.display_name for item in platforms}
        lines = [
            f"Search platform: {platform_names.get(batch.platform, batch.platform)}",
            f"Platforms tried: {', '.join(batch.attempted_platforms)}",
            "Choose the candidate that best matches the user's request, then call parse_media_url with its URL to send the parsed media.",
        ]
        for index, result in enumerate(results, start=1):
            details = [result.title]
            if result.author:
                details.append(f"Author: {result.author}")
            if result.duration:
                details.append(f"Duration: {result.duration}")
            if result.subtitle:
                details.append(result.subtitle)
            details.append(f"URL: {result.url}")
            lines.append(f"{index}. " + "\n   ".join(details))
        return "\n".join(lines)

    @filter.llm_tool(name="parse_media_url")
    async def llm_parse_media_url(self, event: AstrMessageEvent, url: str) -> str:
        """Parse and send media from a video, image collection, or audio URL.

        Args:
            url(string): URL of the media to parse.

        Returns:
            A status message describing the parse and send result.
        """
        if not self._parser_allowed(event):
            return "Media parsing is disabled for this conversation."
        try:
            result = await self.service.parse_url(url)
            sent = await self._send_chat_result(event, result)
            if not sent:
                return "Media parsing completed, but sending failed."
            return "Media parsed and sent successfully."
        except Exception as exc:
            logger.error("[LLM Tool] Failed to parse URL %s: %s", url, exc)
            return f"Failed to parse media URL: {exc}"
