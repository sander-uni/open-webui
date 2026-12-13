"""fork (stop the whole tree): the owner's Stop of a chat also stops every sub-agent below it (each runs as a task of
its own chat); the reports waiting in the chat are kept as 'stopped' first; a stopped sub-agent's own report is kept as
'stopped' and wakes nobody.
Run: PYTHONPATH=backend <open webui venv python> -m pytest -q fork/subagents"""

import asyncio
import contextlib
from types import SimpleNamespace

import open_webui.tasks as T
from open_webui.utils import subagents as sa

LEAD, A, B, GRAND, OLD = 'lead', 'child-a', 'child-b', 'grandchild', 'old-child'


def tree_world(monkeypatch, tasks, fail=()):
    tree = {LEAD: [A, B, OLD], A: [GRAND], B: [], GRAND: [], OLD: []}
    stopped = []

    async def children(chat_id, user_id):
        assert user_id == 'u1'
        return [(c, 'title', {}, None, 0) for c in tree.get(chat_id, [])]

    async def task_ids(redis, item_id):
        return list(tasks.get(item_id, []))

    async def stop(redis, task_id):
        await asyncio.sleep(0.05)                       # (cancelling takes a moment: they run together)
        stopped.append(task_id)
        if task_id in fail:
            raise RuntimeError('teardown failed')
        return {'status': True}

    monkeypatch.setattr(sa.Chats, 'get_children_by_parent_id', children)
    monkeypatch.setattr(sa, 'list_task_ids_by_item_id', task_ids)
    monkeypatch.setattr(T, 'stop_task', stop)
    return stopped


def test_every_sub_agent_below_is_stopped_together(monkeypatch):
    tasks = {LEAD: ['lead_task'], A: ['deleg_a'], B: ['deleg_b1', 'deleg_b2'], GRAND: ['deleg_g']}
    stopped = tree_world(monkeypatch, tasks)

    async def run():
        t0 = asyncio.get_running_loop().time()
        n = await sa.stop_subagents_of(None, LEAD, 'u1')
        return n, asyncio.get_running_loop().time() - t0
    n, took = asyncio.run(run())
    assert n == 4 and sorted(stopped) == ['deleg_a', 'deleg_b1', 'deleg_b2', 'deleg_g']
    assert 'lead_task' not in stopped                   # the chat's own tasks are the endpoint's (stopped before)
    assert took < 0.15                                  # together, not one after another


def test_one_failing_stop_keeps_no_other_running(monkeypatch):
    stopped = tree_world(monkeypatch, {A: ['deleg_a'], B: ['deleg_b'], GRAND: ['deleg_g']}, fail={'deleg_a'})
    asyncio.run(sa.stop_subagents_of(None, LEAD, 'u1'))
    assert sorted(stopped) == ['deleg_a', 'deleg_b', 'deleg_g']


def test_no_sub_agents_nothing_to_stop(monkeypatch):
    stopped = tree_world(monkeypatch, {})
    assert asyncio.run(sa.stop_subagents_of(None, B, 'u1')) == 0 and stopped == []


def fake_store(monkeypatch, msgs, saved, active=False):
    @contextlib.asynccontextmanager
    async def tx(chat_id):
        yield None, SimpleNamespace(user_id='u1', updated_at=0)

    async def get_map(chat_id, db=None):
        return msgs

    async def upsert(message_id, chat_id, user_id, message, db=None):
        saved[message_id] = dict(message)

    async def has_active(redis, chat_id):
        return active

    monkeypatch.setattr(sa.Chats, '_chat_transaction', tx)
    monkeypatch.setattr(sa.ChatMessages, 'get_messages_map_by_chat_id', get_map)
    monkeypatch.setattr(sa.ChatMessages, 'upsert_message', upsert)
    monkeypatch.setattr(sa, 'has_active_tasks', has_active)


def test_hold_keeps_only_waiting_internal_reports(monkeypatch):
    msgs = {
        'rep': {'role': 'user', 'childrenIds': [], 'meta': {'internal': True, 'type': 'subagent'}},
        'pend': {'role': 'user', 'childrenIds': [], 'meta': {'internal': True, 'type': 'message', 'status': 'pending'}},
        'answered': {'role': 'user', 'childrenIds': ['x'], 'meta': {'internal': True, 'type': 'subagent'}},
        'timer': {'role': 'user', 'childrenIds': [], 'meta': {'internal': True, 'type': 'timer'}},
        'owner': {'role': 'user', 'childrenIds': [], 'meta': {'status': 'pending'}},   # Send now: still goes
        'reply': {'role': 'assistant', 'childrenIds': [], 'meta': {}},
    }
    saved = {}
    fake_store(monkeypatch, msgs, saved)
    asyncio.run(sa.hold_reports(LEAD, 'u1'))
    assert {k: v['meta']['status'] for k, v in saved.items()} == {'rep': 'stopped', 'pend': 'stopped'}


def test_a_stopped_sub_agents_report_wakes_nobody(monkeypatch):
    msgs = {'r1': {'id': 'r1', 'role': 'assistant', 'done': True, 'childrenIds': [], 'timestamp': 1}}
    saved, woken = {}, []
    fake_store(monkeypatch, msgs, saved)

    async def pending(*a, **k):
        woken.append(a)
    monkeypatch.setattr(sa, 'process_pending_internal_messages', pending)
    req = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(redis=None)))
    user = SimpleNamespace(id='u1')
    meta = {'type': 'subagent', 'delegation_id': 'deleg_a'}
    asyncio.run(sa.insert_internal_message(req, user, LEAD, 'r1', 'report', dict(meta), {'model_id': 'm'}, held=True))
    report = next(v for k, v in saved.items() if k != 'r1')
    assert report['meta']['status'] == 'stopped' and report['parentId'] == 'r1' and woken == []
    saved.clear()
    asyncio.run(sa.insert_internal_message(req, user, LEAD, 'r1', 'report', dict(meta), {'model_id': 'm'}))
    report = next(v for k, v in saved.items() if k != 'r1')
    assert report['meta'].get('status') is None and len(woken) == 1     # a normal report still starts the reply
