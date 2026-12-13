"""fork (stop the whole tree): the owner's stop of a lead chat also stops its sub-agents (each runs as a task of its own
chat), and their late reports start no new lead reply until the owner writes in the chat again.
Run: PYTHONPATH=backend <open webui venv python> -m pytest -q fork/subagents"""

import asyncio
from types import SimpleNamespace

import open_webui.tasks as T
from open_webui.utils import subagents as sa

LEAD, A, B, GRAND = 'lead', 'child-a', 'child-b', 'grandchild'


def setup(monkeypatch, tasks):
    tree = {LEAD: [A, B], A: [GRAND], B: [], GRAND: []}
    stopped = []

    async def children(chat_id, user_id):
        assert user_id == 'u1'
        return [(c, 'title', {}, None, 0) for c in tree.get(chat_id, [])]

    async def task_ids(redis, item_id):
        return list(tasks.get(item_id, []))

    async def stop(redis, task_id):
        stopped.append(task_id)
        for ids in tasks.values():
            if task_id in ids:
                ids.remove(task_id)
        return {'status': True}

    monkeypatch.setattr(sa.Chats, 'get_children_by_parent_id', children)
    monkeypatch.setattr(sa, 'list_task_ids_by_item_id', task_ids)
    monkeypatch.setattr(T, 'stop_task', stop)
    sa._stopped_chats.clear()
    return stopped


def test_stop_reaches_every_sub_agent_and_theirs(monkeypatch):
    tasks = {A: ['deleg_a'], B: ['deleg_b1', 'deleg_b2'], GRAND: ['deleg_g'], LEAD: ['lead_task']}
    stopped = setup(monkeypatch, tasks)
    n = asyncio.run(sa.stop_subagents_of(None, LEAD, 'u1'))
    assert n == 4 and sorted(stopped) == ['deleg_a', 'deleg_b1', 'deleg_b2', 'deleg_g']
    assert tasks[LEAD] == ['lead_task']                 # the lead's own task is the endpoint's to stop
    # sub-agent chats are not held: the lead may continue one of them later
    assert not any(sa.is_chat_stopped(c) for c in (A, B, GRAND))


def test_a_stopped_chat_starts_no_reply_until_the_owner_writes(monkeypatch):
    calls = []

    async def active(redis, chat_id):
        calls.append(chat_id)
        return True                                     # (would wait; the stopped chat must return before this)

    monkeypatch.setattr(sa, 'has_active_tasks', active)
    sa._stopped_chats.clear()
    sa.mark_chat_stopped(LEAD)
    req = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(redis=None)))
    asyncio.run(sa.process_pending_internal_messages(req, LEAD, 'u1', {'model_id': 'm'}))
    asyncio.run(sa.process_pending_internal_messages(req, LEAD, 'u1', {'model_id': 'm'}, reply_id='r1'))
    assert calls == []                                  # returned at once, both ways in
    sa.clear_chat_stopped(LEAD)
    assert not sa.is_chat_stopped(LEAD)


def test_no_children_no_tasks(monkeypatch):
    stopped = setup(monkeypatch, {})
    assert asyncio.run(sa.stop_subagents_of(None, B, 'u1')) == 0 and stopped == []
