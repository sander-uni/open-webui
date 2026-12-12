"""fork: background sub-agents past the free slots wait their turn (oldest first, per model) instead of failing.
Run: PYTHONPATH=backend <open webui venv python> -m pytest -q fork/subagents"""

import asyncio
from types import SimpleNamespace

import pytest

from open_webui.utils import subagents as sa


def request(models=None):
    return SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(MODELS=models or {})))


@pytest.fixture(autouse=True)
def fresh(monkeypatch):
    sa._background_active.clear()
    sa._background_queue.clear()
    sa._queued_chat_ids.clear()
    sa._slots_cache.clear()
    monkeypatch.setattr(sa, '_background_lock', asyncio.Condition())
    yield


def slots(monkeypatch, value, others=0):
    async def fake(_request, _model_id):
        return value

    async def load(_request, _model_id):
        return value, (others() if callable(others) else others)

    monkeypatch.setattr(sa, 'get_model_slots', fake)
    monkeypatch.setattr(sa, 'get_engine_load', load)


def test_capacity_is_the_lower_limit(monkeypatch):
    slots(monkeypatch, 64)
    assert asyncio.run(sa.get_subagent_capacity(request(), 'm', 20)) == 20
    assert asyncio.run(sa.get_subagent_capacity(request(), 'm', None)) == 64
    slots(monkeypatch, None)
    assert asyncio.run(sa.get_subagent_capacity(request(), 'm', None)) is None
    assert asyncio.run(sa.get_subagent_capacity(request(), 'm', 3)) == 3


def test_queue_starts_oldest_first_when_a_slot_frees(monkeypatch):
    slots(monkeypatch, 2)

    async def scenario():
        sa._background_lock = asyncio.Condition()
        for d in ('d1', 'd2', 'd3', 'd4'):
            sa._background_queue.append((d, 'm'))
        order = []

        async def take(d):
            await sa._take_slot(request(), d, 'm', None)
            order.append(d)

        tasks = [asyncio.create_task(take(d)) for d in ('d4', 'd3', 'd2', 'd1')]  # started in reverse
        await asyncio.sleep(0.05)
        assert order == ['d1', 'd2'] and set(sa._background_active) == {'d1', 'd2'}
        await sa._leave_background('d2')
        await asyncio.sleep(0.05)
        assert order == ['d1', 'd2', 'd3']
        await sa._leave_background('d1')
        await asyncio.gather(*tasks)
        assert order == ['d1', 'd2', 'd3', 'd4'] and not sa._background_queue

    asyncio.run(scenario())


def test_models_have_their_own_slots(monkeypatch):
    slots(monkeypatch, 1)

    async def scenario():
        sa._background_lock = asyncio.Condition()
        sa._background_active['busy'] = 'a'
        sa._background_queue.extend([('qa', 'a'), ('qb', 'b')])
        await asyncio.wait_for(sa._take_slot(request(), 'qb', 'b', None), 1)  # model b has a free slot
        waiter = asyncio.create_task(sa._take_slot(request(), 'qa', 'a', None))
        await asyncio.sleep(0.05)
        assert not waiter.done()
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
        await sa._leave_background('qa', 'chat-qa')
        assert ('qa', 'a') not in sa._background_queue

    asyncio.run(scenario())


def test_leave_clears_queue_and_status():
    async def scenario():
        sa._background_lock = asyncio.Condition()
        sa._background_queue.append(('d1', 'm'))
        sa._queued_chat_ids.add('c1')
        await sa._leave_background('d1', 'c1')
        assert not sa._background_queue and 'c1' not in sa._queued_chat_ids

    asyncio.run(scenario())


def test_model_slots_from_the_manager(monkeypatch):
    class Resp:
        status = 200

        def __init__(self, body):
            self.body = body

        async def json(self, content_type=None):
            return self.body

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

    class Session:
        body = {}

        def __init__(self, *a, **k):
            pass

        def get(self, url):
            return Resp(Session.body)

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

    import aiohttp

    monkeypatch.setattr(aiohttp, 'ClientSession', Session)
    req = request({'preset': {'info': {'base_model_id': 'qwen4'}}, 'qwen4': {}})
    Session.body = {'model': 'qwen4', 'slots': 64}
    assert asyncio.run(sa.get_model_slots(req, 'preset')) == 64  # a preset counts as its base model
    sa._slots_cache.clear()
    Session.body = {'model': 'other', 'slots': 64}
    assert asyncio.run(sa.get_model_slots(req, 'qwen4')) is None  # another model is loaded
    sa._slots_cache.clear()
    Session.body = {'model': 'qwen4', 'slots': True}
    assert asyncio.run(sa.get_model_slots(req, 'qwen4')) is None


def test_queue_entry_belongs_to_the_waiting_task(monkeypatch):
    # r1 #1: only the sub-agent's own task queues it; cancelling it leaves nothing behind
    slots(monkeypatch, 1)

    async def scenario():
        sa._background_lock = asyncio.Condition()
        sa._background_active['busy'] = 'm'
        waiter = asyncio.create_task(sa._take_slot(request(), 'd1', 'm', None))
        await asyncio.sleep(0.05)
        assert sa._background_queue == [('d1', 'm')]
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
        await sa._leave_background('d1', 'c1')
        assert not sa._background_queue
        await sa._leave_background('busy')
        await asyncio.wait_for(sa._take_slot(request(), 'd2', 'm', None), 1)  # the queue is not blocked

    asyncio.run(scenario())


def test_presets_share_their_base_models_slots(monkeypatch):
    # r1 #6: two presets of one engine model count against the same slots
    slots(monkeypatch, 1)
    req = request({'preset-a': {'info': {'base_model_id': 'qwen4'}}, 'preset-b': {'info': {'base_model_id': 'qwen4'}}})

    async def scenario():
        sa._background_lock = asyncio.Condition()
        await asyncio.wait_for(sa._take_slot(req, 'a1', 'preset-a', None), 1)
        waiter = asyncio.create_task(sa._take_slot(req, 'b1', 'preset-b', None))
        await asyncio.sleep(0.05)
        assert not waiter.done() and sa._background_active == {'a1': 'qwen4'}
        await sa._leave_background('a1')
        await asyncio.wait_for(waiter, 1)
        assert sa._background_active == {'b1': 'qwen4'}

    asyncio.run(scenario())


def test_engine_load_counts_chats_and_tasks_not_subagents(monkeypatch):
    # multi-chat slots: the owner's chats and background tasks running or waiting on the engine hold slots first
    class Resp:
        status = 200

        def __init__(self, body):
            self.body = body

        async def json(self, content_type=None):
            return self.body

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

    class Session:
        body = {}

        def __init__(self, *a, **k):
            pass

        def get(self, url):
            return Resp(Session.body)

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

    import aiohttp

    monkeypatch.setattr(aiohttp, 'ClientSession', Session)
    Session.body = {
        'model': 'qwen4',
        'slots': 4,
        'running': {'chat': 1, 'subagent': 2, 'task': 1},
        'slot_wait': [{'kind': 'chat'}, {'kind': 'subagent'}, 'junk'],
    }
    assert asyncio.run(sa.get_engine_load(request(), 'qwen4')) == (4, 3)
    sa._slots_cache.clear()
    Session.body = {'model': 'qwen4', 'slots': 4}  # an older model manager: no counts
    assert asyncio.run(sa.get_engine_load(request(), 'qwen4')) == (4, 0)
    sa._slots_cache.clear()
    Session.body = {'model': 'other', 'slots': 4, 'running': {'chat': 3}}
    assert asyncio.run(sa.get_engine_load(request(), 'qwen4')) == (None, 0)


def test_subagents_leave_slots_to_running_chats(monkeypatch):
    load = {'others': 1}
    slots(monkeypatch, 2, lambda: load['others'])

    async def scenario():
        sa._background_lock = asyncio.Condition()
        order = []

        async def take(d):
            await sa._take_slot(request(), d, 'm', None)
            order.append(d)

        tasks = [asyncio.create_task(take(d)) for d in ('d1', 'd2')]
        await asyncio.sleep(0.05)
        assert order == ['d1']  # one of the two slots is the owner's chat
        load['others'] = 0  # the chat finished
        async with sa._background_lock:
            sa._background_lock.notify_all()
        await asyncio.sleep(0.05)
        assert order == ['d1', 'd2']
        await asyncio.gather(*tasks)

    asyncio.run(scenario())


def test_admin_limit_and_free_engine_slots_are_separate(monkeypatch):
    # r1 Sol #2 / Gemini #1: the owner's chats take engine slots, not the admin's sub-agent limit
    slots(monkeypatch, 8, 2)
    assert asyncio.run(sa.get_subagent_room(request(), 'm', 2)) == 2  # 6 engine slots free, admin limit 2
    assert asyncio.run(sa.get_subagent_room(request(), 'm', None)) == 6
    assert asyncio.run(sa.get_subagent_room(request(), 'm', 0)) == 6  # 0 = no admin limit, as before
    slots(monkeypatch, 4, 5)
    assert asyncio.run(sa.get_subagent_room(request(), 'm', 3)) == 0  # chats hold every slot
    slots(monkeypatch, None, 0)
    assert asyncio.run(sa.get_subagent_room(request(), 'm', 3)) == 3
    assert asyncio.run(sa.get_subagent_room(request(), 'm', None)) is None
