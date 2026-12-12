"""fork (multi-chat slots, 2026-12-12): who a model request is for, sent to the model manager as `X-Slot-Kind`.
The manager runs at most the loaded model's slot count at once and lets the owner's chats (no header) go before
sub-agents (`subagent`) and Open WebUI's small background tasks such as titles and tags (`task`)."""

from __future__ import annotations

from open_webui.models.chats import Chats
from open_webui.utils.chat_id import is_saved_chat_id

SLOT_KIND_HEADER = 'X-Slot-Kind'
# chat id -> is a sub-agent chat. A chat's type is set when it is made and never changes.
_subagent_chats: dict[str, bool] = {}
_CACHE_LIMIT = 4096


async def is_subagent_chat(chat_id: str | None) -> bool:
    if not chat_id or not is_saved_chat_id(chat_id):
        return False
    known = _subagent_chats.get(chat_id)
    if known is None:
        try:
            chat = await Chats.get_chat_by_id(chat_id)
        except Exception:
            return False  # not cached: asked again next time
        known = bool(chat and (chat.meta or {}).get('type') == 'subagent')
        if len(_subagent_chats) >= _CACHE_LIMIT:
            _subagent_chats.clear()
        _subagent_chats[chat_id] = known
    return known


async def request_slot_kind(metadata: dict | None) -> str | None:
    """'task', 'subagent', or None for the owner's own chat (the manager's default)."""
    if not metadata:
        return None
    if metadata.get('task'):
        return 'task'
    return 'subagent' if await is_subagent_chat(metadata.get('chat_id')) else None
