"""fork (stop the whole tree): the owner's Stop of a chat stops its own tasks first, then every sub-agent below it (each
runs as a task of its own chat); reports sent while it stops, and those still waiting when it ends, are kept as
'stopped' and start no reply. Nothing outlives the Stop.
Run: PYTHONPATH=backend <open webui venv python> -m pytest -q fork/subagents"""

import asyncio
from types import SimpleNamespace

import open_webui.tasks as T
from open_webui.utils import subagents as sa

LEAD, A, B, GRAND, OLD = 'lead', 'child-a', 'child-b', 'grandchild', 'old-child'


class World:
    def __init__(self, monkeypatch, tasks):
        self.tree = {LEAD: [A, B, OLD], A: [GRAND], B: [], GRAND: [], OLD: []}
        self.tasks = tasks
        self.order = []          # (what, id, chats being stopped at that moment)
        self.held = []
        self.fail = set()
        world = self

        async def children(chat_id, user_id):
            assert user_id == 'u1'
            return [(c, 'title', {}, None, 0) for c in world.tree.get(chat_id, [])]

        async def task_ids(redis, item_id):
            return list(world.tasks.get(item_id, []))

        async def stop(redis, task_id):
            world.order.append(('stop', task_id, sorted(c for c in sa._stopping if sa.is_chat_stopping(c))))
            for ids in world.tasks.values():
                if task_id in ids:
                    ids.remove(task_id)
            if task_id in world.fail:
                raise RuntimeError('teardown failed')
            return {'status': True}

        async def hold(chat_id, user_id):
            world.held.append(chat_id)

        monkeypatch.setattr(sa.Chats, 'get_children_by_parent_id', children)
        monkeypatch.setattr(sa, 'list_task_ids_by_item_id', task_ids)
        monkeypatch.setattr(T, 'stop_task', stop)
        monkeypatch.setattr(sa, '_hold_reports', hold)
        sa._stopping.clear()

    async def stop_own(self):
        ids = list(self.tasks.get(LEAD, []))
        for task_id in ids:
            await T.stop_task(None, task_id)
        return {'status': True, 'message': 'stopped' if ids else 'No tasks found.'}


def test_the_lead_first_then_every_sub_agent_then_nothing_left_marked(monkeypatch):
    w = World(monkeypatch, {LEAD: ['lead_task'], A: ['deleg_a'], B: ['deleg_b'], GRAND: ['deleg_g']})
    result = asyncio.run(sa.stop_chat_tree(None, LEAD, 'u1', w.stop_own))
    assert result['message'] == 'stopped'
    names = [o[1] for o in w.order]
    assert names[0] == 'lead_task' and w.order[0][2] == [LEAD]      # the lead marked, its task stopped first
    assert set(names[1:]) == {'deleg_a', 'deleg_b', 'deleg_g'}
    for o in w.order[1:]:                                           # the whole tree marked before any sub-agent stops
        assert {LEAD, A, B, GRAND, OLD} <= set(o[2])
    assert w.held[0] == LEAD and set(w.held) == {LEAD, A, B, GRAND}  # OLD (no task, no lock) needs no hold
    assert sa._stopping == {}                                       # nothing outlives the Stop


def test_one_failing_task_does_not_keep_the_others_running(monkeypatch):
    w = World(monkeypatch, {A: ['deleg_a'], B: ['deleg_b'], GRAND: ['deleg_g']})
    w.fail.add('deleg_a')
    asyncio.run(sa.stop_chat_tree(None, LEAD, 'u1', w.stop_own))
    assert sorted(o[1] for o in w.order) == ['deleg_a', 'deleg_b', 'deleg_g'] and sa._stopping == {}


def test_a_failing_own_stop_still_stops_the_sub_agents(monkeypatch):
    w = World(monkeypatch, {A: ['deleg_a']})

    async def broken():
        raise RuntimeError('teardown failed')
    result = asyncio.run(sa.stop_chat_tree(None, LEAD, 'u1', broken))
    assert result['status'] is False and [o[1] for o in w.order] == ['deleg_a'] and sa._stopping == {}


def test_the_lead_is_swept_before_the_sub_agents_never_after(monkeypatch):
    w = World(monkeypatch, {A: ['deleg_a']})
    real = w.stop_own
    calls = []

    async def stop_own():
        calls.append(len(w.order))
        if len(calls) == 2:                                         # a pending-message turn started meanwhile
            w.tasks[LEAD] = ['late_reply']
        return await real()
    asyncio.run(sa.stop_chat_tree(None, LEAD, 'u1', stop_own))
    names = [o[1] for o in w.order]
    assert len(calls) == 2 and names.index('late_reply') < names.index('deleg_a')
    w.tasks[LEAD] = ['owner_new_reply']                             # (the owner's next reply is not touched)
    assert 'owner_new_reply' not in names


def test_a_queued_sub_agent_takes_no_slot_while_its_chat_stops(monkeypatch):
    import pytest

    async def room(*a, **k):
        return 4
    monkeypatch.setattr(sa, 'get_subagent_room', room)
    monkeypatch.setattr(sa, 'engine_key', lambda request, model_id: 'k')
    sa._stopping.clear()

    async def run():
        sa._begin_stopping(A)
        with pytest.raises(asyncio.TimeoutError):               # it waits (its stop ends it), it does not take the slot
            await asyncio.wait_for(sa._take_slot(None, 'deleg_x', 'm', None, A), 0.3)
        assert 'deleg_x' not in sa._background_active
        sa._end_stopping(A)
        await asyncio.wait_for(sa._take_slot(None, 'deleg_x', 'm', None, A), 5)   # after the Stop: as before
        assert 'deleg_x' in sa._background_active
        await sa._leave_background('deleg_x', A)
    asyncio.run(run())


def test_a_second_stop_waits_and_does_not_cut_the_cleanup():
    async def run():
        T.tasks.clear()
        done = []

        async def work():
            try:
                await asyncio.sleep(60)
            except asyncio.CancelledError:
                await asyncio.sleep(0.2)                         # cleanup (a report written, a slot given back)
                done.append('cleanup')
                raise
        _, task = await T.create_task(None, work(), id='chat-x', task_id='t-x')
        await asyncio.sleep(0)
        r1, r2 = await asyncio.gather(T.stop_task(None, 't-x'), T.stop_task(None, 't-x'))
        assert done == ['cleanup'] and task.done()
        assert r1['status'] and r2['status']
    asyncio.run(run())


def test_while_stopping_no_new_sub_agent_starts_and_marks_are_counted(monkeypatch):
    calls = []

    async def active(redis, chat_id):
        calls.append(chat_id)
        return True

    monkeypatch.setattr(sa, 'has_active_tasks', active)
    sa._stopping.clear()
    sa._begin_stopping(LEAD)
    sa._begin_stopping(LEAD)                                        # (a sub-agent's own Stop may overlap)
    req = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(redis=None)))
    kw = dict(request=req, user_data={'id': 'u1'}, metadata={}, parent_chat_id=LEAD, parent_message_id='p1')
    assert asyncio.run(sa.delegate('task', '', **kw)) == 'Error: the chat was stopped.'
    monkeypatch.setattr(sa, 'is_saved_chat_id', lambda c: True)
    assert asyncio.run(sa.continue_subagent('child', 'task', '', **kw)) == 'Error: the chat was stopped.'
    sa._end_stopping(LEAD)
    assert sa.is_chat_stopping(LEAD)
    sa._end_stopping(LEAD)
    assert not sa.is_chat_stopping(LEAD) and sa._stopping == {}


def test_hold_keeps_only_waiting_internal_reports(monkeypatch):
    import contextlib
    msgs = {
        'rep': {'role': 'user', 'childrenIds': [], 'meta': {'internal': True, 'type': 'subagent'}},
        'pend': {'role': 'user', 'childrenIds': [], 'meta': {'internal': True, 'type': 'message', 'status': 'pending'}},
        'answered': {'role': 'user', 'childrenIds': ['x'], 'meta': {'internal': True, 'type': 'subagent'}},
        'timer': {'role': 'user', 'childrenIds': [], 'meta': {'internal': True, 'type': 'timer'}},
        'owner': {'role': 'user', 'childrenIds': [], 'meta': {'status': 'pending'}},
        'reply': {'role': 'assistant', 'childrenIds': [], 'meta': {}},
    }
    saved = {}

    @contextlib.asynccontextmanager
    async def tx(chat_id):
        yield None, SimpleNamespace(user_id='u1')

    async def get_map(chat_id, db=None):
        return msgs

    async def upsert(message_id, chat_id, user_id, message, db=None):
        saved[message_id] = message['meta']['status']

    monkeypatch.setattr(sa.Chats, '_chat_transaction', tx)
    monkeypatch.setattr(sa.ChatMessages, 'get_messages_map_by_chat_id', get_map)
    monkeypatch.setattr(sa.ChatMessages, 'upsert_message', upsert)
    asyncio.run(sa._hold_reports(LEAD, 'u1'))
    assert saved == {'rep': 'stopped', 'pend': 'stopped'}           # timers, the owner's own, answered ones untouched
