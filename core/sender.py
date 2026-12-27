"""Deliver parsed results to chat."""

import base64
from asyncio import Lock, create_task, gather, sleep
from contextlib import aclosing
from itertools import groupby
from pathlib import Path
from re import sub
from time import monotonic, time
from weakref import WeakValueDictionary

import botpy.message
from aiocqhttp.exceptions import ActionFailed, ApiNotAvailable, HttpFailed
from botpy.http import Route
from pydantic.v1 import PrivateAttr

from astrbot.api import logger
from astrbot.core import file_token_service
from astrbot.core.message.components import (
    BaseMessageComponent,
    File,
    Image,
    Node,
    Nodes,
    Plain,
    Record,
    Video,
)
from astrbot.core.platform.astr_message_event import AstrMessageEvent
from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_message_event import (
    AiocqhttpMessageEvent,
)
from astrbot.core.platform.sources.qqofficial.qqofficial_message_event import (
    QQOfficialMessageEvent,
)

from .config import PluginConfig, command_prefix
from .downloaders.progress import current_download
from .exception import (
    DownloadLimitException,
    DurationLimitException,
    SizeLimitException,
    ZeroSizeException,
)
from .models import (
    AudioContent,
    DynamicContent,
    FileContent,
    GraphicsContent,
    ImageContent,
    MediaSource,
    ParseResult,
    SendGroup,
    TextContent,
    VideoContent,
)
from .models.bilibili import BangumiSelection, BilibiliVideo
from .service import ParserService
from .utils.onebot_video import OneBotVideoUploader, StagedVideo
from .utils.selection import SearchSelectionManager
from .utils.transcode import transcode_video_audio_to_lc
from .utils.video_delivery import CONFIRM_SECONDS, OneBotVideoTarget, message_id

VIDEO_PROMPT = "需要更高清的视频，引用这条消息回复1，需要有弹幕的回复2（不需要@机器人）"
BANGUMI_PROMPT = "需要下载本集，引用这条消息回复1，需要有弹幕的回复2，查看其他剧集回复3（不需要@机器人）"
PREVIEW_SECONDS = 10 * 60


async def _file_source(path: Path, media_base_url: str) -> str:
    if not media_base_url:
        return path.resolve().as_uri()
    # Leave the token usable for range requests and download retries.
    token = await file_token_service.register_file(str(path), single_use=False)
    return f"{media_base_url}/api/file/{token}"


class _RemoteOneBotVideo(Video):
    _media_base_url: str = PrivateAttr()
    _staged: StagedVideo | None = PrivateAttr()

    def __init__(self, path: Path, media_base_url: str, staged: StagedVideo | None = None):
        path = path.resolve()
        super().__init__(file=path.as_uri(), path=str(path))
        self._media_base_url = media_base_url
        self._staged = staged

    def use_original_source(self, uploader: OneBotVideoUploader) -> bool:
        if self._staged is None:
            return False
        uploader.discard(self._staged)
        self._staged = None
        return True

    async def to_dict(self) -> dict:
        if self._staged and self._staged.expires > monotonic():
            # A Windows path belongs to the protocol host. AstrBot's normal
            # serializer would register it as a file on the Linux backend.
            return {"type": "video", "data": {"file": self._staged.uri}}
        if not self._media_base_url:
            return await super().to_dict()
        # A quality variant can finish well before the rest of the forward.
        # Issue its download token when AstrBot serializes the outgoing action.
        source = await _file_source(Path(self.path or self.file), self._media_base_url)
        return await Video.fromURL(source).to_dict()


class _VideoForwardNode(Node):
    async def to_dict(self) -> dict:
        # AstrBot's generic Node calls the legacy synchronous video serializer.
        (video,) = self.content
        return {
            "type": "node",
            "data": {
                "user_id": str(self.uin),
                "nickname": self.name,
                "content": [await video.to_dict()],
            },
        }


class MessageSender:
    """
    消息发送器

    Convert parsed media into message components and send them.

    Parsing and content selection are handled by the parser service.
    """

    def __init__(self, config: PluginConfig, service: ParserService):
        self.cfg = config
        self.service = service
        self.renderer = service.renderer
        self.video_uploader = OneBotVideoUploader()
        self._video_send_locks: WeakValueDictionary[tuple[str, OneBotVideoTarget], Lock] = WeakValueDictionary()
        self._video_receipts: dict[tuple[str, OneBotVideoTarget], dict[str, float]] = {}
        self.search_selections = SearchSelectionManager(self.recall_search_candidates)
        self.previews: dict[
            tuple[str, str], tuple[float, BilibiliVideo | BangumiSelection]
        ] = {}

    async def _send_interactive_forward(
        self,
        event: AiocqhttpMessageEvent,
        nodes: Nodes,
        target: BilibiliVideo | BangumiSelection,
    ) -> None:
        # AstrBot's event.send discards the ID needed to distinguish quoted forwards.
        payload = await nodes.to_dict()
        if event.is_private_chat():
            payload["user_id"] = event.get_sender_id()
            action = "send_private_forward_msg"
        else:
            payload["group_id"] = event.get_group_id()
            action = "send_group_forward_msg"
        raw = getattr(getattr(event, "message_obj", None), "raw_message", None)
        if isinstance(raw, dict) and raw.get("self_id"):
            payload["self_id"] = raw["self_id"]
        event.should_call_llm(False)
        response = await event.bot.call_action(action, **payload)
        message_id = response.get("message_id") if isinstance(response, dict) else None
        if not message_id or str(message_id) == "0":
            logger.warning(
                "OneBot did not return a message ID for the Bilibili preview"
            )
            return
        now = monotonic()
        for key, (expires, _) in list(self.previews.items()):
            if expires + PREVIEW_SECONDS <= now:
                self.previews.pop(key)
        key = (event.unified_msg_origin, str(message_id))
        self.previews[key] = (now + PREVIEW_SECONDS, target)

    async def send_search_candidates(
        self, event: AstrMessageEvent, image_bytes: bytes
    ) -> str | int | None:
        """Send a search candidate image and return its message ID when available"""
        if isinstance(event, AiocqhttpMessageEvent):
            payload: dict = {
                "message": [
                    {
                        "type": "image",
                        "data": {
                            "file": f"base64://{base64.b64encode(image_bytes).decode()}"
                        },
                    }
                ]
            }
            if event.is_private_chat():
                payload["user_id"] = event.get_sender_id()
                action = "send_private_msg"
            else:
                payload["group_id"] = event.get_group_id()
                action = "send_group_msg"
            response = await event.bot.api.call_action(action, **payload)
            message_id = (
                response.get("message_id") if isinstance(response, dict) else None
            )
            return message_id if isinstance(message_id, (str, int)) else None

        if isinstance(event, QQOfficialMessageEvent):
            platform = getattr(event.bot, "platform", None)
            if platform is None:
                await event.send(event.chain_result([Image.fromBytes(image_bytes)]))
                return None
            await platform.send_by_session(
                event.session,
                event.chain_result([Image.fromBytes(image_bytes)]),
            )
            message_ids = getattr(platform, "_session_last_message_id", {})
            message_id = message_ids.get(event.session_id)
            return message_id if isinstance(message_id, (str, int)) else None

        await event.send(event.chain_result([Image.fromBytes(image_bytes)]))
        return None

    async def recall_search_candidates(
        self, event: AstrMessageEvent, message_id: str | int | None
    ) -> None:
        """Recall a selected candidate message on supported adapters."""
        if not self.cfg.search.recall_results or message_id is None:
            return
        try:
            if isinstance(event, AiocqhttpMessageEvent):
                await event.bot.delete_msg(message_id=int(message_id))
            elif isinstance(event, QQOfficialMessageEvent):
                source = getattr(event.message_obj, "raw_message", None)
                route_path = None
                route_params = {}
                if isinstance(source, botpy.message.GroupMessage):
                    route_path = "/v2/groups/{group_openid}/messages/{message_id}"
                    route_params["group_openid"] = source.group_openid
                elif isinstance(source, botpy.message.C2CMessage):
                    route_path = "/v2/users/{openid}/messages/{message_id}"
                    route_params["openid"] = source.author.user_openid
                elif isinstance(source, botpy.message.DirectMessage):
                    route_path = "/dms/{guild_id}/messages/{message_id}"
                    route_params["guild_id"] = source.guild_id
                elif isinstance(source, botpy.message.Message):
                    await event.bot.api.recall_message(
                        channel_id=source.channel_id,
                        message_id=str(message_id),
                    )
                    return

                if route_path:
                    await event.bot.api._http.request(
                        Route(
                            "DELETE",
                            route_path,
                            message_id=str(message_id),
                            **route_params,
                        )
                    )
        except Exception as exc:
            logger.warning("Failed to recall parser search candidates: %s", exc)

    @staticmethod
    def _image_from_path(path: Path) -> Image:
        return Image.fromFileSystem(str(path))

    @staticmethod
    def _record_from_path(path: Path) -> Record:
        return Record.fromFileSystem(str(path))

    @staticmethod
    def _iter_contents(result: ParseResult):
        if result.send_groups:
            for group in result.send_groups:
                yield from group.contents
        else:
            yield from result.contents
        if result.repost and not result.send_groups:
            yield from MessageSender._iter_contents(result.repost)

    async def _build_segments(
        self,
        result: ParseResult,
        contents,
        *,
        render_card: bool,
        media_base_url: str,
        event: AstrMessageEvent | None = None,
    ) -> list[BaseMessageComponent]:
        """Build chat segments in send order, skipping failed attachments.

        Args:
            result: Parsed content containing the media sources.
            contents: The parser's ordered content.
            render_card: Whether to prepend the result preview card.
            media_base_url: AstrBot download base URL for a remote OneBot client.
            event: The destination for protocol-side video staging.

        Returns:
            The prepared chat segments, including optional failure notices.
        """
        segs: list[BaseMessageComponent] = []

        if render_card:
            try:
                for image_path in await self.renderer.render_cards(result):
                    segs.append(self._image_from_path(image_path))
            except Exception:
                logger.exception("Failed to prepare parser preview card")

        sources = (content for content in contents if isinstance(content, MediaSource))
        async with aclosing(
            self.service.load_media(result, sources=sources)
        ) as updates:
            loaded = {update.source: update async for update in updates}

        for cont in contents:
            if isinstance(cont, TextContent):
                if cont.text:
                    segs.append(Plain(cont.text))
                continue
            if not isinstance(cont, MediaSource):
                continue

            update = loaded[cont.origin]
            if (path := update.path) is None:
                if not self.cfg.send.show_download_fail_tip:
                    continue
                if isinstance(cont, (ImageContent, GraphicsContent)) and isinstance(
                    update.error, (DownloadLimitException, ZeroSizeException)
                ):
                    continue
                match update.error:
                    case DurationLimitException():
                        segs.append(Plain("此项媒体超过时长限制"))
                    case SizeLimitException():
                        segs.append(Plain("此项媒体超过大小限制"))
                    case _:
                        segs.append(Plain("此项媒体下载失败"))
                continue

            try:
                # A file may have been cleaned up while other attachments loaded.
                if not path.is_file():
                    raise FileNotFoundError(path)
                match cont:
                    case ImageContent():
                        segs.append(self._image_from_path(path))
                    case GraphicsContent():
                        segs.append(self._image_from_path(path))
                        if cont.text:
                            segs.append(Plain(cont.text))
                        if cont.alt:
                            segs.append(Plain(cont.alt))
                    case VideoContent() | DynamicContent():
                        path = await transcode_video_audio_to_lc(path)
                        staged = None
                        if isinstance(event, AiocqhttpMessageEvent) and getattr(
                            self.cfg.send, "onebot_video_upload", False
                        ):
                            staged = await self.video_uploader.stage(
                                event.bot, event.get_platform_id(), event.get_self_id(), path,
                            )
                        if media_base_url or staged:
                            segs.append(_RemoteOneBotVideo(path, media_base_url, staged))
                        else:
                            segs.append(Video.fromFileSystem(str(path)))
                    case AudioContent() if not self.cfg.send.audio_to_file:
                        segs.append(self._record_from_path(path))
                    case AudioContent() | FileContent():
                        url = (
                            await _file_source(path, media_base_url)
                            if media_base_url else ""
                        )
                        segs.append(File(name=path.name, file=str(path), url=url))
            except Exception:
                logger.exception("Failed to prepare parser media segment for %s", path)
                if self.cfg.send.show_download_fail_tip:
                    segs.append(Plain("此项媒体处理失败"))

        return segs

    def _append_group_hint(self, event: AiocqhttpMessageEvent, nodes: list[Node]) -> None:
        if not getattr(event, "unified_msg_origin", None) or event.is_private_chat():
            return
        prefix = command_prefix(self.cfg, event)
        hint = f"群主、群管理员或机器人管理员可发送 {prefix}关闭解析 或 {prefix}开启解析，切换本群解析。"
        nodes.append(Node(uin=event.get_self_id(), name="本群解析", content=[Plain(hint)]))

    def _merge_chains_if_needed(
        self,
        event: AstrMessageEvent,
        chains: list[list[BaseMessageComponent]],
        forward: bool | None = None,
        *,
        node_name: str,
        send_video_separately: bool = False,
    ) -> list[list[BaseMessageComponent]]:
        """Apply the forward override or configured threshold on aiocqhttp.

        Args:
            event: Chat event used to identify the adapter and sender.
            chains: Ordered message chains eligible to be sent together.
            forward: Explicit choice, or None to use the configured threshold.
            node_name: Display name of the source platform.
            send_video_separately: Keep video chains out of forward nodes.

        Returns:
            The chains to send, with one node per chain when merged.
        """
        if not isinstance(event, AiocqhttpMessageEvent) or forward is False:
            return chains

        def is_standalone_video(chain: list[BaseMessageComponent]) -> bool:
            return send_video_separately and any(isinstance(seg, Video) for seg in chain)

        merged: list[list[BaseMessageComponent]] = []
        for standalone, batch in groupby(chains, key=is_standalone_video):
            run = list(batch)
            if standalone or (
                forward is None and len(run) < self.cfg.send.forward_threshold
            ):
                merged.extend(run)
                continue

            self_id = event.get_self_id()
            nodes = [Node(uin=self_id, name=node_name, content=chain) for chain in run]
            self._append_group_hint(event, nodes)
            merged.append([Nodes(nodes)])
        return merged

    @staticmethod
    def _build_text_fallback(result: ParseResult) -> list[BaseMessageComponent]:
        lines: list[str] = []
        if result.header:
            lines.append(result.header)
        if result.text:
            lines.append(result.text)
        elif result.extra.get("info"):
            lines.append(str(result.extra["info"]))

        text = "\n".join(line for line in lines if line).strip()
        return [Plain(text)] if text else []

    @staticmethod
    def _collect_seg_meta(segs: list[BaseMessageComponent]) -> list[dict[str, str]]:
        """Extract message segment meta-information for failure log localization."""
        meta: list[dict[str, str]] = []

        for seg in segs:
            item = {"type": seg.__class__.__name__}
            for attr in ("file", "path", "url"):
                value = getattr(seg, attr, None)
                if value:
                    item["media"] = str(value)
                    break
            meta.append(item)

        return meta

    def _copyable_sections(self, result: ParseResult) -> list[tuple[str, str]]:
        if details := result.bilibili:
            return details.text_sections(result, self.cfg.timezone)
        author = result.author.name if result.author else ""
        timestamp = result.formatted_datetime()
        byline = "  ".join(filter(None, (author, timestamp)))
        text = "\n\n".join(
            filter(None, (result.title, byline, result.text, result.extra_info))
        )
        return [("解析文本", text)] if text else []

    async def _send_preview_and_videos(
        self,
        event: AstrMessageEvent,
        result: ParseResult,
        groups: list[SendGroup],
        media_base_url: str,
    ) -> bool:
        preview, *videos = groups
        started = monotonic()

        async def prepare(group: SendGroup) -> list[list[BaseMessageComponent]]:
            segments = await self._build_segments(
                result, group.contents, render_card=False, media_base_url=media_base_url, event=event,
            )
            logger.debug(
                "Bilibili video preparation took %.2fs (%s)",
                monotonic() - started, group.label or "video",
            )
            if result.send_video_directly:
                return [[segment] for segment in segments if isinstance(segment, Video)]
            return self._video_chains(group, segments)

        video_tasks = [create_task(prepare(group)) for group in videos]
        try:
            if result.send_video_directly:
                batches = await gather(*video_tasks)
                if not batches or not all(batches):
                    return False
                if progress := current_download.get():
                    await progress.wait()
                    progress.sending = True
                    progress.stage = "已下载，正在发送到 QQ"
                all_sent = True
                for chain in (chain for batch in batches for chain in batch):
                    (video,) = chain
                    try:
                        size = Path(video.path).stat().st_size if video.path else 0
                    except OSError:
                        logger.warning("Requested video is missing before sending")
                        return False
                    if isinstance(event, AiocqhttpMessageEvent):
                        sent = await self._send_requested_onebot_video(event, video, size)
                    else:
                        sent = await self._send_chains(event, [chain])
                    if sent and progress:
                        progress.sent_video_bytes += size
                    all_sent = all_sent and sent
                return all_sent
            preview_segments = await self._build_segments(
                result,
                preview.contents,
                render_card=self.cfg.send.render_card if preview.render_card is None else preview.render_card,
                media_base_url=media_base_url,
                event=event,
            )
            chains = [[segment] for segment in preview_segments]
            if preview.copy_card_text and (sections := self._copyable_sections(result)):
                if isinstance(event, AiocqhttpMessageEvent):
                    # A single chain of sibling nodes forms one nested chat record.
                    chains.append([
                        Node(uin=event.get_self_id(), name=label, content=[Plain(text)])
                        for label, text in sections
                    ])
                else:
                    for label, text in sections:
                        chains.append([Plain(text if label == "解析文本" else f"【{label}】\n{text}")])
            part = result.bilibili.video if result.bilibili else None
            if isinstance(event, AiocqhttpMessageEvent) and (
                part or result.bangumi or result.merge_video_messages or self.cfg.send.always_forward
            ):
                video_chains = [chain for batch in await gather(*video_tasks) for chain in batch]
                if result.bangumi:
                    video_chains.append([Plain(BANGUMI_PROMPT)])
                elif part:
                    video_chains.append([Plain(VIDEO_PROMPT)])
                if video_chains:
                    return await self._send_merged_result(
                        event, result, chains + video_chains
                    )
            preview_chains = self._merge_chains_if_needed(
                event, chains, True, node_name=result.platform.display_name
            )
            all_sent = await self._send_chains(event, preview_chains)

            for group, task in zip(videos, video_tasks, strict=True):
                chains = await task
                if not chains:
                    continue
                prepared = monotonic()
                sent = await self._send_chains(event, chains)
                logger.debug(
                    "Bilibili video delivery took %.2fs (%s)",
                    monotonic() - prepared, group.label or "video",
                )
                all_sent = all_sent and sent
            return all_sent
        finally:
            for task in video_tasks:
                if not task.done():
                    task.cancel()
            await gather(*video_tasks, return_exceptions=True)

    @staticmethod
    def _video_chains(group: SendGroup, segments: list[BaseMessageComponent]):
        chains = [[segment] for segment in segments]
        if chains and group.label:
            chains.insert(0, [Plain(group.label + "：")])
        return chains

    async def _send_onebot_forward(
        self,
        event: AiocqhttpMessageEvent,
        result: ParseResult,
        chains: list[list[BaseMessageComponent]],
    ) -> bool | None:
        # SnowLuma requires standalone video nodes. Keep accompanying text separate.
        nodes: list[Node] = []
        self_id = event.get_self_id()
        for chain in chains:
            for isolated, segments in groupby(
                chain, key=lambda segment: isinstance(segment, (Video, File))
            ):
                if isolated:
                    for segment in segments:
                        node_type = (
                            _VideoForwardNode if isinstance(segment, Video) else Node
                        )
                        nodes.append(
                            node_type(
                                uin=self_id,
                                name=result.platform.display_name,
                                content=[segment],
                            )
                        )
                else:
                    nodes.append(
                        Node(
                            uin=self_id,
                            name=result.platform.display_name,
                            content=list(segments),
                        )
                    )
        self._append_group_hint(event, nodes)
        started = monotonic()
        try:
            target = result.bangumi or (result.bilibili.video if result.bilibili else None)
            if target:
                await self._send_interactive_forward(event, Nodes(nodes), target)
            else:
                await event.send(event.chain_result([Nodes(nodes)]))
            logger.debug(
                "%s merged delivery took %.2fs",
                result.platform.name,
                monotonic() - started,
            )
            return True
        except ActionFailed as exc:
            detail = str(exc.result.get("message") or exc.result.get("wording") or "")
            detail = sub(r"(?:https?|file|base64)://\S+", "<media source>", detail)
            logger.info(
                "OneBot rejected %s forward after %.2fs (retcode %s): %s",
                result.platform.name,
                monotonic() - started,
                exc.result.get("retcode"),
                detail[:300],
            )
            return False
        except Exception:
            # A timeout or lost response may occur after a successful send.
            logger.exception(
                "%s merged delivery could not be confirmed", result.platform.name
            )
            return None

    async def _send_merged_result(
        self,
        event: AiocqhttpMessageEvent,
        result: ParseResult,
        chains: list[list[BaseMessageComponent]],
    ) -> bool:
        forwarded = await self._send_onebot_forward(event, result, chains)
        if forwarded is False and self._restore_video_sources(chains):
            # Retry the intact forward first to retain the quotable preview.
            forwarded = await self._send_onebot_forward(event, result, chains)
        if forwarded is not False:
            return bool(forwarded)

        # Retry only after an explicit rejection. Keep the preview in a single
        # forward if the client rejects a media attachment.
        attachment_types = (Video, Record, File)
        preview = []
        standalone = []
        for chain in chains:
            preview_segments = [
                segment for segment in chain
                if not isinstance(segment, attachment_types)
            ]
            if preview_segments:
                preview.append(preview_segments)
            standalone.extend(
                [segment] for segment in chain
                if isinstance(segment, attachment_types)
            )
        if not standalone:
            # An adapter that rejects text/image forwards can still send one
            # normal message when there is only one short chain.
            return len(chains) == 1 and await self._send_chains(event, chains)
        preview_sent = not preview or (
            await self._send_onebot_forward(event, result, preview)
        ) is True
        return await self._send_chains(event, standalone) and preview_sent

    def _restore_video_sources(self, chains: list[list[BaseMessageComponent]]) -> bool:
        changed = False
        for chain in chains:
            for segment in chain:
                if isinstance(segment, _RemoteOneBotVideo) and segment.use_original_source(self.video_uploader):
                    changed = True
        return changed

    def _video_retries(self) -> int:
        setting = getattr(self.cfg.send, "video_retry_times", None)
        return max(0, 3 if setting is None else setting)

    async def _send_requested_onebot_video(
        self,
        event: AiocqhttpMessageEvent,
        video: Video,
        size: int,
    ) -> bool:
        target = OneBotVideoTarget.from_event(event)
        key = (event.unified_msg_origin, target)
        lock = self._video_send_locks.setdefault(key, Lock())
        if lock.locked() and (progress := current_download.get()):
            progress.stage = "等待本会话的上一条视频完成投递"
        async with lock:
            return await self._deliver_onebot_video(event, target, video, size)

    async def _deliver_onebot_video(
        self, event: AiocqhttpMessageEvent, target: OneBotVideoTarget, video: Video, size: int,
    ) -> bool:
        action = "send_group_msg" if target.group else "send_private_msg"
        # Keep receipts scoped to this platform, account and conversation.
        expired = monotonic() - CONFIRM_SECONDS - 180
        for key, receipts in list(self._video_receipts.items()):
            for mid, observed in list(receipts.items()):
                if observed < expired:
                    receipts.pop(mid)
            if not receipts and key not in self._video_send_locks:
                self._video_receipts.pop(key)
        known = self._video_receipts.setdefault((event.unified_msg_origin, target), {})
        progress = current_download.get()
        if progress:
            progress.stage = "已下载，正在发送到 QQ"
        retries = self._video_retries()
        event.should_call_llm(False)
        for attempt in range(retries + 1):
            segment = await video.to_dict()
            since = int(time())
            started = monotonic()
            try:
                response = await event.bot.call_action(action, **target.params(), message=[segment])
            except (OSError, HttpFailed):
                # The protocol host may still be processing the original send.
                pass
            except (ActionFailed, ApiNotAvailable) as exc:
                wording = ""
                if isinstance(exc, ActionFailed):
                    wording = " ".join(str(exc.result.get(field, "")) for field in ("wording", "message"))
                if not any(word in wording.lower() for word in ("timeout", "timed out", "超时")):
                    self._restore_video_sources([[video]])
                    logger.warning("OneBot rejected requested video send (%s/%s)", attempt + 1, retries + 1)
                    if attempt == retries:
                        return False
                    if progress:
                        progress.stage = f"正在重试发送视频（{attempt + 1}/{retries}）"
                    await sleep(min(2 ** attempt, 8))
                    continue
            else:
                if mid := message_id(response):
                    known[mid] = monotonic()
                    logger.info("OneBot video delivery took %.2fs", monotonic() - started)
                    return True
            if progress:
                progress.stage = "正在确认 QQ 投递"
            if video.path and size:
                mid = await target.confirm(
                    event, Path(video.path), size, segment["data"].get("file", ""), since, known,
                )
                if mid:
                    known[mid] = monotonic()
                    return True
            if progress:
                progress.delivery_unconfirmed = True
            return False
        return False

    async def _send_chains(
        self, event: AstrMessageEvent, chains: list[list[BaseMessageComponent]]
    ) -> bool:
        all_sent = True
        for chain in chains:
            retries = 0
            if len(chain) == 1 and isinstance(chain[0], Video):
                retries = self._video_retries()
            for attempt in range(retries + 1):
                try:
                    # Serialize on every attempt to renew the OneBot media URL.
                    started = monotonic()
                    await event.send(event.chain_result(chain))
                    if len(chain) == 1 and isinstance(chain[0], _RemoteOneBotVideo):
                        logger.info("OneBot video delivery took %.2fs", monotonic() - started)
                    break
                except Exception as exc:
                    logger.warning(
                        "Parser send attempt %s/%s failed (%s), segments=%s",
                        attempt + 1, retries + 1, type(exc).__name__, self._collect_seg_meta(chain),
                    )
                    if isinstance(exc, ActionFailed):
                        self._restore_video_sources([chain])
                    if attempt == retries:
                        all_sent = False
                        break
                    if progress := current_download.get():
                        progress.stage = f"正在重试发送视频（{attempt + 1}/{retries}）"
                    await sleep(min(2 ** attempt, 8))
        return all_sent

    async def send_parse_result(
        self,
        event: AstrMessageEvent,
        result: ParseResult,
    ) -> bool:
        if (
            isinstance(event, AiocqhttpMessageEvent)
            and result.bilibili
            and result.bilibili.video
        ):
            result = await self.service.bilibili().chat_preview(
                result, result.bilibili.video
            )
        groups = result.send_groups or [
            SendGroup(contents=list(self._iter_contents(result)))
        ]
        media_base_url = ""
        if isinstance(event, AiocqhttpMessageEvent):
            media_base_url = (self.cfg.send.onebot_media_base_url or "").strip().rstrip(
                "/"
            )
        if result.send_video_directly or groups[0].copy_card_text or result.merge_video_messages:
            return await self._send_preview_and_videos(
                event, result, groups, media_base_url
            )
        delivery_chains: list[tuple[bool | None, list[list[BaseMessageComponent]]]] = []
        for index, group in enumerate(groups):
            render_card = (
                group.render_card
                if group.render_card is not None
                else index == 0 and self.cfg.send.render_card
            )
            segs = await self._build_segments(
                result,
                group.contents,
                render_card=render_card,
                media_base_url=media_base_url,
                event=event,
            )
            chains: list[list[BaseMessageComponent]] = []
            chain: list[BaseMessageComponent] = []
            has_media = False
            for seg in segs:
                is_media = isinstance(seg, (Image, Video, Record, File))
                if is_media and has_media:
                    chains.append(chain)
                    chain = []
                    has_media = False
                chain.append(seg)
                has_media = has_media or is_media
            if chain:
                chains.append(chain)
            if chains:
                # Adjacent default groups share a threshold without crossing an override.
                if (
                    group.forward is None
                    and delivery_chains
                    and delivery_chains[-1][0] is None
                ):
                    delivery_chains[-1][1].extend(chains)
                else:
                    delivery_chains.append((group.forward, chains))

        if not delivery_chains:
            if fallback := self._build_text_fallback(result):
                delivery_chains.append((groups[0].forward, [fallback]))
        if not delivery_chains:
            logger.warning("Parser result is empty. Skipping send.")
            return False

        if self.cfg.send.always_forward and isinstance(event, AiocqhttpMessageEvent):
            all_chains = [chain for _, chains in delivery_chains for chain in chains]
            return await self._send_merged_result(event, result, all_chains)

        all_sent = True
        for forward, chains in delivery_chains:
            chains = self._merge_chains_if_needed(
                event,
                chains,
                forward,
                node_name=result.platform.display_name,
                # Some remote OneBot clients reject video nodes.
                send_video_separately=bool(media_base_url or getattr(self.cfg.send, "onebot_video_upload", False)),
            )
            sent = await self._send_chains(event, chains)
            all_sent = all_sent and sent
        return all_sent
