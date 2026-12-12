"""fork (multi-chat slots): who a model request is for (X-Slot-Kind for the model manager's slot queue)."""

import asyncio
from types import SimpleNamespace

from open_webui.utils import slot_kind as sk


def test_kinds(monkeypatch):
    calls = []

    async def get_chat_by_id(chat_id):
        calls.append(chat_id)
        meta = {'type': 'subagent'} if chat_id.startswith('sub') else {}
        return SimpleNamespace(meta=meta)

    monkeypatch.setattr(sk.Chats, 'get_chat_by_id', get_chat_by_id)
    monkeypatch.setattr(sk, 'is_saved_chat_id', lambda chat_id: not chat_id.startswith('local:'))
    sk._subagent_chats.clear()
    run = lambda meta: asyncio.run(sk.request_slot_kind(meta))
    assert run({'chat_id': 'sub-1'}) == 'subagent'
    assert run({'chat_id': 'sub-1', 'task': 'title_generation'}) == 'task'
    assert run({'chat_id': 'owner-1'}) is None
    assert run({'chat_id': 'local:x'}) is None and run({}) is None and run(None) is None
    run({'chat_id': 'sub-1'})
    assert calls == ['sub-1', 'owner-1']  # cached: a chat's type never changes


def test_lookup_error_is_not_cached(monkeypatch):
    async def broken(chat_id):
        raise RuntimeError('db busy')

    monkeypatch.setattr(sk.Chats, 'get_chat_by_id', broken)
    monkeypatch.setattr(sk, 'is_saved_chat_id', lambda chat_id: True)
    sk._subagent_chats.clear()
    assert asyncio.run(sk.request_slot_kind({'chat_id': 'c'})) is None
    assert 'c' not in sk._subagent_chats
