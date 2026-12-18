"""fork (stop the whole tree): the Stop button in a chat (stop endpoint with subagents=true) drops the reports waiting in
it, stops its own tasks as before, then every sub-agent below it at once (their waiting follow-ups dropped first, none
can be joined); reports sent while it runs are dropped. Other stops (Send now, a sub-agent's own Stop) are unchanged.
Run: PYTHONPATH=backend <open webui venv python> -m pytest -q fork/subagents"""

import asyncio
import contextlib
from types import SimpleNamespace

import open_webui.tasks as T
from open_webui.utils import subagents as sa

LEAD, A, B, GRAND, OLD = 'lead', 'child-a', 'child-b', 'grandchild', 'old-child'


def tree_world(monkeypatch, tasks, fail=()):
    tree = {LEAD: [A, B, OLD], A: [GRAND], B: [], GRAND: [], OLD: []}
    log = []

    async def children(chat_id, user_id):
        assert user_id == 'u1'
        return [(c, 'title', {}, None, 0) for c in tree.get(chat_id, [])]

    async def task_ids(redis, item_id):
        return list(tasks.get(item_id, []))

    async def stop(redis, task_id):
        log.append(('marks', task_id, set(sa._tree_stops)))
        await asyncio.sleep(0.05)                       # (cancelling takes a moment: they run together)
        log.append(('stop', task_id))
        for ids in tasks.values():                      # (its cleanup takes it off its chat)
            if task_id in ids:
                ids.remove(task_id)
        if task_id in fail:
            raise RuntimeError('teardown failed')
        return {'status': True}

    async def drop(chat_id, user_id):
        log.append(('drop', chat_id))
        return chat_id != B                             # (B had nothing waiting)

    async def reload(chat_ids, user_id):
        log.append(('reload', sorted(chat_ids)))

    monkeypatch.setattr(sa.Chats, 'get_children_by_parent_id', children)
    monkeypatch.setattr(sa, 'list_task_ids_by_item_id', task_ids)
    monkeypatch.setattr(T, 'stop_task', stop)
    monkeypatch.setattr(sa, '_drop_waiting', drop)
    monkeypatch.setattr(sa, '_reload_pages', reload)
    sa._tree_stops.clear()
    return log


def test_stop_button_drops_waiting_stops_own_then_every_sub_agent_together(monkeypatch):
    tasks = {A: ['deleg_a'], B: ['deleg_b1', 'deleg_b2'], GRAND: ['deleg_g']}
    log = tree_world(monkeypatch, tasks)
    sa._child_waiters.update({A: 'deleg_a', B: 'deleg_b1'})
    own = []

    async def stop_own():
        own.append(len(log))
        return {'status': True, 'message': 'own stopped'}

    async def run():
        t0 = asyncio.get_running_loop().time()
        result = await sa.stop_tree(None, LEAD, 'u1', stop_own)
        return result, asyncio.get_running_loop().time() - t0
    result, took = asyncio.run(run())
    assert result['message'] == 'own stopped'
    assert log[:2] == [('drop', LEAD), ('reload', [LEAD])] and own == [2]   # dropped + page reloaded, then own tasks
    stops = [e[1] for e in log if e[0] == 'stop']
    assert sorted(stops) == ['deleg_a', 'deleg_b1', 'deleg_b2', 'deleg_g']
    drops = [e[1] for e in log if e[0] == 'drop']
    assert set(drops) == {LEAD, A, B, GRAND}                        # OLD (no task) untouched
    first_stop = next(i for i, e in enumerate(log) if e[0] == 'marks')
    assert all(e[0] != 'drop' for e in log[first_stop:])            # every drop before any cancel
    marks = next(e[2] for e in log if e[0] == 'marks')
    assert {LEAD, A, B, GRAND, OLD} <= marks                        # every chat below: reports meanwhile dropped
    reloads = [e[1][0] for e in log if e[0] == 'reload']
    assert sorted(reloads) == sorted([LEAD, A, GRAND])              # each right after its drop (B had nothing)
    assert all(log.index(('reload', [c])) == log.index(('drop', c)) + 1 for c in reloads)
    assert A not in sa._child_waiters and B not in sa._child_waiters   # no follow-up joins a dying run
    assert took < 0.15 and sa._tree_stops == {}                     # together; nothing outlives the Stop


def test_one_failing_stop_keeps_no_other_running(monkeypatch):
    log = tree_world(monkeypatch, {A: ['deleg_a'], B: ['deleg_b'], GRAND: ['deleg_g']}, fail={'deleg_a'})

    async def stop_own():
        return {'status': True}
    asyncio.run(sa.stop_tree(None, LEAD, 'u1', stop_own))
    assert sorted(e[1] for e in log if e[0] == 'stop') == ['deleg_a', 'deleg_b', 'deleg_g'] and sa._tree_stops == {}


def fake_store(monkeypatch, msgs, deleted, saved):
    chat = SimpleNamespace(user_id='u1', current_message_id='pend')

    @contextlib.asynccontextmanager
    async def tx(chat_id):
        yield None, chat

    async def get_map(chat_id, db=None):
        return msgs

    async def delete(chat_id, ids, db=None):
        deleted.update(ids)

    async def upsert(message_id, chat_id, user_id, message, db=None):
        saved[message_id] = list(message.get('childrenIds', []))

    monkeypatch.setattr(sa.Chats, '_chat_transaction', tx)
    monkeypatch.setattr(sa.ChatMessages, 'get_messages_map_by_chat_id', get_map)
    monkeypatch.setattr(sa.ChatMessages, 'delete_message_ids_by_chat_id', delete)
    monkeypatch.setattr(sa.ChatMessages, 'upsert_message', upsert)
    return chat


def test_drop_removes_only_waiting_internal_reports(monkeypatch):
    msgs = {
        'r1': {'role': 'assistant', 'childrenIds': ['rep', 'pend', 'timer', 'owner', 'answered'], 'meta': {}},
        'rep': {'role': 'user', 'parentId': 'r1', 'childrenIds': [], 'meta': {'internal': True, 'type': 'subagent'}},
        'pend': {'role': 'user', 'parentId': 'r1', 'childrenIds': [],
                 'meta': {'internal': True, 'type': 'message', 'status': 'pending'}},
        'answered': {'role': 'user', 'parentId': 'r1', 'childrenIds': ['x'],
                     'meta': {'internal': True, 'type': 'subagent'}},
        'timer': {'role': 'user', 'parentId': 'r1', 'childrenIds': [], 'meta': {'internal': True, 'type': 'timer'}},
        'owner': {'role': 'user', 'parentId': 'r1', 'childrenIds': [], 'meta': {'status': 'pending'}},   # Send now
    }
    deleted, saved = set(), {}
    chat = fake_store(monkeypatch, msgs, deleted, saved)
    assert asyncio.run(sa._drop_waiting(LEAD, 'u1')) is True
    assert deleted == {'rep', 'pend'}
    assert saved == {'r1': ['timer', 'owner', 'answered']}          # the parent no longer lists them
    assert chat.current_message_id == 'r1'                          # it pointed at a dropped one: its parent now


def test_the_stop_waits_for_a_sub_agent_still_ending(monkeypatch):
    tasks = {A: ['deleg_a']}
    log = tree_world(monkeypatch, tasks)

    async def not_found(redis, task_id):                            # (its own Stop took it a moment ago)
        log.append(('stop', task_id))
        return {'status': False, 'message': 'not found'}
    monkeypatch.setattr(T, 'stop_task', not_found)

    async def run():
        async def ends_later():
            await asyncio.sleep(0.3)
            log.append(('marks-at-end', set(sa._tree_stops)))
            tasks[A].clear()
        later = asyncio.create_task(ends_later())

        async def stop_own():
            return {'status': True}
        await sa.stop_tree(None, LEAD, 'u1', stop_own)
        await later
    asyncio.run(run())
    assert LEAD in next(e[1] for e in log if e[0] == 'marks-at-end')   # its report still meets the mark


def test_a_sub_agents_own_stop_leaves_the_join_list(monkeypatch):
    tree_world(monkeypatch, {})
    sa._child_waiters[A] = 'deleg_a'

    async def stop_own():
        return {'status': True}
    asyncio.run(sa.stop_tree(None, A, 'u1', stop_own))
    assert A not in sa._child_waiters


def test_a_reply_started_during_the_walk_is_stopped_too(monkeypatch):
    tasks = {A: ['deleg_a']}
    log = tree_world(monkeypatch, tasks)
    real_drop = sa._drop_waiting

    async def drop(chat_id, user_id):
        if chat_id == A:
            tasks[A].append('reply_a')                              # a follow-up turn started under A's lock
        return await real_drop(chat_id, user_id)
    monkeypatch.setattr(sa, '_drop_waiting', drop)

    async def stop_own():
        return {'status': True}
    asyncio.run(sa.stop_tree(None, LEAD, 'u1', stop_own))
    assert sorted(e[1] for e in log if e[0] == 'stop') == ['deleg_a', 'reply_a']



def test_a_sub_agents_own_stop_drops_what_waits_for_it(monkeypatch):
    """Fork audit r2 (Gemini 2): Stop on a sub-agent's card: its waiting follow-ups go first and none joins, else the
    stopped reply's end answered them and it ran on without a slot or report. Its own sub-agents are not stopped."""
    log = tree_world(monkeypatch, {GRAND: ['deleg_g']})
    sa._child_waiters[A] = 'deleg_a'

    async def stop_own():
        log.append(('own', A in sa._child_waiters))
        return {'status': True, 'message': 'stopped'}

    result = asyncio.run(sa.stop_subagent(A, 'u1', stop_own))
    assert result == {'status': True, 'message': 'stopped'}
    assert log == [('drop', A), ('reload', [A]), ('own', False)]
    assert A not in sa._child_waiters and not sa._tree_stops
