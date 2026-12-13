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
    assert [o[1] for o in w.order] == ['lead_task', 'deleg_a', 'deleg_g', 'deleg_b']
    assert w.order[0][2] == [LEAD]                                  # the lead is marked before its task stops
    assert A in w.order[1][2] and GRAND in w.order[2][2]            # each chat marked before its tasks stop
    assert set(w.held) == {LEAD, A, B, GRAND}                       # OLD (no task) needs no hold
    assert sa._stopping == {}                                       # nothing outlives the Stop


def test_one_failing_task_does_not_keep_the_others_running(monkeypatch):
    w = World(monkeypatch, {A: ['deleg_a'], B: ['deleg_b'], GRAND: ['deleg_g']})
    w.fail.add('deleg_a')
    asyncio.run(sa.stop_chat_tree(None, LEAD, 'u1', w.stop_own))
    assert [o[1] for o in w.order] == ['deleg_a', 'deleg_g', 'deleg_b'] and sa._stopping == {}


def test_a_reply_that_was_starting_is_stopped_at_the_end(monkeypatch):
    w = World(monkeypatch, {A: ['deleg_a']})
    real = w.stop_own
    calls = []

    async def stop_own():
        calls.append(1)
        if len(calls) == 2:                                         # a pending-message turn started meanwhile
            w.tasks[LEAD] = ['late_reply']
        return await real()
    asyncio.run(sa.stop_chat_tree(None, LEAD, 'u1', stop_own))
    assert len(calls) == 2 and 'late_reply' in [o[1] for o in w.order]


def test_while_stopping_no_turn_starts_and_no_new_sub_agent(monkeypatch):
    calls = []

    async def active(redis, chat_id):
        calls.append(chat_id)
        return True

    monkeypatch.setattr(sa, 'has_active_tasks', active)
    sa._stopping.clear()
    sa._begin_stopping(LEAD)
    sa._begin_stopping(LEAD)                                        # (a sub-agent's own Stop may overlap)
    req = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(redis=None)))
    asyncio.run(sa.process_pending_internal_messages(req, LEAD, 'u1', {'model_id': 'm'}))
    asyncio.run(sa.process_pending_internal_messages(req, LEAD, 'u1', {'model_id': 'm'}, reply_id='r1'))
    assert calls == []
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
