"""Manage numbered media search selections for chat conversations."""

import uuid
from collections.abc import Awaitable, Callable

from astrbot.core.platform.astr_message_event import AstrMessageEvent
from astrbot.core.utils.session_waiter import USER_SESSIONS, SessionFilter

_MANAGEMENT_COMMANDS = {
    "开启解析", "关闭解析", "开启本群解析", "关闭本群解析",
    "下载进度", "暂停下载", "继续下载",
    "parserhelp", "解析帮助", "bilidown", "下载b站", "下载B站",
}


class SearchSelectionFilter(SessionFilter):
    """Route replies to the sender and conversation that requested a search."""

    def __init__(self, event: AstrMessageEvent, selection_id: str):
        self.session_id = event.unified_msg_origin
        self.sender_id = event.get_sender_id()
        self.selection_id = selection_id
        self.active = True

    def filter(self, event: AstrMessageEvent) -> str:
        if (
            self.active
            and event.unified_msg_origin == self.session_id
            and event.get_sender_id() == self.sender_id
        ):
            parts = str(event.message_str).split(maxsplit=1)
            if not parts or parts[0] not in _MANAGEMENT_COMMANDS:
                return f"parser-search:{self.session_id}:{self.selection_id}"
        return f"parser-search-inactive:{self.selection_id}"


class SearchSelectionManager:
    """Track one active candidate list for each conversation and sender."""

    def __init__(
        self,
        recall_candidates: Callable[
            [AstrMessageEvent, str | int | None], Awaitable[None]
        ],
    ):
        self._recall_candidates = recall_candidates
        self._selections: dict[str, dict] = {}

    @staticmethod
    def _key(event: AstrMessageEvent) -> str:
        return f"{event.unified_msg_origin}:{event.get_sender_id()}"

    async def begin(self, event: AstrMessageEvent) -> tuple[str, SearchSelectionFilter]:
        """Start a selection and invalidate any older menu from this sender.

        Args:
            event: The new search request.

        Returns:
            The selection ID and its reply filter.
        """
        key = self._key(event)
        previous = self._selections.get(key)
        selection_id = uuid.uuid4().hex
        selection_filter = SearchSelectionFilter(event, selection_id)
        self._selections[key] = {
            "id": selection_id,
            "filter": selection_filter,
            "message_id": None,
            "handled": False,
        }
        if previous is not None:
            previous_filter = previous["filter"]
            previous_filter.active = False
            waiter = USER_SESSIONS.get(
                f"parser-search:{previous_filter.session_id}:{previous_filter.selection_id}"
            )
            if waiter is not None:
                waiter.session_controller.stop()
            await self._recall_candidates(event, previous["message_id"])
        return selection_id, selection_filter

    async def cancel(self, event: AstrMessageEvent) -> None:
        selection = self._selections.get(self._key(event))
        if selection is not None:
            selection_filter = selection["filter"]
            waiter = USER_SESSIONS.get(
                f"parser-search:{selection_filter.session_id}:{selection_filter.selection_id}"
            )
            if waiter is not None:
                waiter.session_controller.stop()
            await self.clear(event, selection["id"], recall=True)

    def is_current(self, event: AstrMessageEvent, selection_id: str) -> bool:
        """Return whether the selection remains active for this sender."""
        selection = self._selections.get(self._key(event))
        return selection is not None and selection["id"] == selection_id

    def claim(self, event: AstrMessageEvent, selection_id: str) -> bool:
        """Claim one numbered selection so it cannot be handled twice."""
        selection = self._selections.get(self._key(event))
        if selection is None or selection["id"] != selection_id or selection["handled"]:
            return False
        selection["handled"] = True
        return True

    def set_message(
        self,
        event: AstrMessageEvent,
        selection_id: str,
        message_id: str | int | None,
    ) -> None:
        """Store the candidate message identifier for the active selection."""
        selection = self._selections.get(self._key(event))
        if selection is not None and selection["id"] == selection_id:
            selection["message_id"] = message_id

    async def clear(
        self,
        event: AstrMessageEvent,
        selection_id: str,
        *,
        recall: bool = False,
    ) -> None:
        """Clear a selection and optionally recall its candidate message."""
        key = self._key(event)
        selection = self._selections.get(key)
        if selection is None or selection["id"] != selection_id:
            return
        selection["filter"].active = False
        self._selections.pop(key, None)
        if recall:
            await self._recall_candidates(event, selection["message_id"])

    async def cancel_pending(self, event: AstrMessageEvent, selection_id: str) -> None:
        """Clear a selection unless its numbered result is being handled."""
        selection = self._selections.get(self._key(event))
        if (
            selection is not None
            and selection["id"] == selection_id
            and not selection["handled"]
        ):
            await self.clear(event, selection_id)
