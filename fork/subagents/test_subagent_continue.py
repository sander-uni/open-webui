"""fork: continue a sub-agent by id (opencode-style): a follow-up joins a run still at work, or starts a new run that
waits for a slot and reports like a new sub-agent; a follow-up that lands after the last reply is answered too.
Run: PYTHONPATH=backend <open webui venv python> -m pytest -q fork/subagents"""

import asyncio
import json
import re
import sys
from types import SimpleNamespace

import pytest

from open_webui.utils import subagents as sa

LEAD = '11111111-1111-1111-1111-111111111111'
CHILD = '22222222-2222-2222-2222-222222222222'
USER = {'id': 'u1', 'name': 'Owner', 'email': 'o@example.invalid', 'role': 'admin', 'last_active_at': 0,
        'updated_at': 0, 'created_at': 0}


OWNER = SimpleNamespace(id='u1')


def request():
    return SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(MODELS={}, redis=None)))


class World:
    """The chats, tasks and calls one scenario sees."""

    def __init__(self):
        self.child_meta = {'type': 'subagent', 'parent_chat_id': LEAD, 'delegation_id': 'deleg_first'}
        self.messages = {'r1': {'id': 'r1', 'role': 'assistant', 'done': True, 'content': 'first answer'}}
        self.current = 'r1'
        self.pending = {}  # reply id -> pending metas
        self.tasks = {}  # chat id -> task ids
        self.inserted = []  # (chat id, content, meta)
        self.processed = []  # (chat id, reply id)
        self.created = []  # (item id, task id)
        self.capacity = None
        self.approval = False


@pytest.fixture
def world(monkeypatch):
    w = World()
    sa._background_active.clear()
    sa._background_queue.clear()
    sa._queued_chat_ids.clear()
    sa._child_waiters.clear()
    monkeypatch.setattr(sa, '_background_lock', asyncio.Condition())

    class Chats:
        @staticmethod
        async def get_chat_by_id_and_user_id(chat_id, user_id):
            return Chats._chat(chat_id)

        @staticmethod
        async def get_chat_by_id(chat_id):
            return Chats._chat(chat_id)

        @staticmethod
        def _chat(chat_id):
            if chat_id != CHILD:
                return None
            return SimpleNamespace(id=CHILD, title='Child work', meta=w.child_meta, current_message_id=w.current,
                                   chat={})

        @staticmethod
        async def get_message_by_id_and_message_id(chat_id, message_id):
            return w.messages.get(message_id)

    class ChatMessages:
        @staticmethod
        async def get_chat_ids_with_pending_approval(ids):
            return list(ids) if w.approval else []

        @staticmethod
        async def get_pending_message_metas(chat_id, reply_id):
            return w.pending.get(reply_id, [])

    class Config:
        @staticmethod
        async def get_many(*keys):
            return {'subagents.max_async': 64, 'subagents.max_output': 30000}

    async def run_settings(_request, _user, chat):
        return {'model_id': 'm'}

    async def lead_run(*_args):
        return {'model_id': 'm'}

    async def capacity(*_args):
        return w.capacity

    async def task_ids(_redis, chat_id):
        return list(w.tasks.get(chat_id, []))

    async def insert(_request, _user, chat_id, parent_id, content, meta, _run):
        w.inserted.append((chat_id, content, meta))
        if chat_id == CHILD:
            w.pending.setdefault(w.current, []).append({'internal': True, **meta, 'status': 'pending'})
            return w.current
        return None

    async def process(_request, chat_id, _user_id, _run, reply_id=None):
        w.processed.append((chat_id, reply_id))
        w.pending.pop(reply_id, None)
        # the follow-up turn: a new reply that finishes at once
        w.messages['r2'] = {'id': 'r2', 'role': 'assistant', 'done': True, 'content': 'follow-up answer'}
        w.current = 'r2'

    async def create(_redis, coroutine, id=None, task_id=None):
        w.created.append((id, task_id))
        w.tasks.setdefault(id, []).append(task_id)
        task = asyncio.ensure_future(coroutine)
        task.add_done_callback(lambda _t: w.tasks[id].remove(task_id))
        return task_id, task

    async def emit(*_args, **_kwargs):
        return None

    monkeypatch.setattr(sa, 'Chats', Chats)
    monkeypatch.setattr(sa, 'ChatMessages', ChatMessages)
    monkeypatch.setattr(sa, 'Config', Config)
    monkeypatch.setattr(sa, 'chat_run_settings', run_settings)
    monkeypatch.setattr(sa, '_lead_run', lead_run)
    monkeypatch.setattr(sa, 'get_subagent_capacity', capacity)
    monkeypatch.setattr(sa, 'list_task_ids_by_item_id', task_ids)
    monkeypatch.setattr(sa, 'insert_internal_message', insert)
    monkeypatch.setattr(sa, 'process_pending_internal_messages', process)
    monkeypatch.setattr(sa, 'create_task', create)
    monkeypatch.setitem(sys.modules, 'open_webui.socket.main', SimpleNamespace(sio=SimpleNamespace(emit=emit)))

    real_sleep = asyncio.sleep

    async def no_sleep(_seconds):
        await real_sleep(0)

    monkeypatch.setattr(sa.asyncio, 'sleep', no_sleep)
    return w


def call(task='Check the second file too', subagent_id=CHILD, parent=LEAD, **metadata):
    return sa.continue_subagent(
        subagent_id,
        task,
        '',
        request=request(),
        user_data=USER,
        metadata=metadata,
        parent_chat_id=parent,
        parent_message_id='lead-reply',
    )


async def settle(world):
    for _ in range(200):
        if not any(world.tasks.values()):
            return
        await asyncio.sleep(0)


def test_only_a_sub_agent_of_this_chat(world):
    assert asyncio.run(call(subagent_id='33333333-3333-3333-3333-333333333333')).startswith('Error: this chat has no')
    world.child_meta['parent_chat_id'] = 'another-lead'
    assert asyncio.run(call()).startswith('Error: this chat has no')
    assert world.created == [] and world.inserted == []


def test_needs_a_saved_chat_and_a_task(world):
    assert asyncio.run(call(parent='local:abc')).startswith('Error: a sub-agent can only be continued')
    assert asyncio.run(call(automation_id='a1')).startswith('Error: a sub-agent can only be continued')
    assert asyncio.run(call(task='  ')).startswith('Error: task must not be empty')


def test_waiting_for_the_user_is_refused(world):
    world.approval = True
    assert 'waiting for the user' in asyncio.run(call())


def test_a_follow_up_joins_a_run_still_at_work(world):
    sa._child_waiters[CHILD] = 'deleg_first'
    result = json.loads(asyncio.run(call()))
    assert result['status'] == 'joined' and result['delegation_id'] == 'deleg_first'
    assert result['subagent_chat_id'] == CHILD
    assert world.created == []  # no second run, no second slot
    assert world.inserted == [(CHILD, 'Follow-up from the lead agent:\nCheck the second file too', {'type': 'message'})]


def test_an_idle_sub_agent_starts_a_new_run_that_reports(world):
    async def scenario():
        result = json.loads(await call())
        assert result['status'] == 'dispatched' and result['subagent_chat_id'] == CHILD
        assert world.created == [(CHILD, result['delegation_id'])]  # filed under its chat: Stop reaches it
        assert sa._child_waiters.get(CHILD) == result['delegation_id']  # a second follow-up would join it
        await settle(world)
        return result

    result = asyncio.run(scenario())
    child_insert, report = world.inserted
    assert child_insert[0] == CHILD and child_insert[2] == {'type': 'message'}
    assert world.processed == [(CHILD, 'r1')]  # started on the reply it was added under
    lead, text, meta = report
    assert lead == LEAD
    assert meta == {'type': 'subagent', 'delegation_id': result['delegation_id'], 'subagent_chat_id': CHILD}
    assert text.startswith(f'[ASYNC SUBAGENT COMPLETE - {result["delegation_id"]}]')
    assert 'Status: completed' in text and text.endswith('follow-up answer')
    assert CHILD not in sa._child_waiters and not sa._background_active and CHILD not in sa._queued_chat_ids


def test_report_header_is_what_the_result_row_reads(world):
    text = sa._report_text('deleg_x', 'Child work', '(follow-up) more', '', CHILD,
                           {'status': 'completed', 'summary': 'done'}, '1.0s')
    head = text.split('--- RESULT ---')[0]
    assert re.search(r'^Title: (.*)\nOriginal task: ', head, re.M).group(1) == 'Child work'
    assert re.search(r'^Subagent chat: (.*)$', head, re.M).group(1) == CHILD


def test_past_the_free_slots_it_is_queued(world):
    world.capacity = 1
    sa._background_active['deleg_other'] = 'm'

    async def scenario():
        result = json.loads(await call())
        await asyncio.sleep(0)
        assert result['status'] == 'queued'
        assert CHILD in sa._queued_chat_ids and world.processed == []  # waits for the slot
        await sa._leave_background('deleg_other')
        await settle(world)

    asyncio.run(scenario())
    assert world.processed == [(CHILD, 'r1')]


def test_a_reply_the_user_started_ends_first(world):
    world.tasks[CHILD] = ['user-reply-task']

    async def scenario():
        await call()
        for _ in range(20):
            await asyncio.sleep(0)
        assert world.processed == []  # still waits
        world.tasks[CHILD].remove('user-reply-task')
        await settle(world)

    asyncio.run(scenario())
    assert world.processed == [(CHILD, 'r1')]


def test_wait_answers_a_follow_up_that_came_after_the_last_reply(world):
    world.pending['r1'] = [{'internal': True, 'type': 'message', 'status': 'pending'}]
    sa._child_waiters[CHILD] = 'deleg_first'
    world.tasks[CHILD] = ['deleg_first']
    message = asyncio.run(sa._wait_for_child(request(), OWNER, CHILD, 'r1', {}, 'deleg_first'))
    assert world.processed == [(CHILD, 'r1')]
    assert message['id'] == 'r2'  # the newest reply is the one reported
    assert CHILD not in sa._child_waiters


def test_wait_leaves_it_to_the_reply_that_is_still_ending(world):
    world.pending['r1'] = [{'internal': True, 'type': 'message', 'status': 'pending'}]
    world.tasks[CHILD] = ['deleg_first', 'reply-task']

    async def scenario():
        waiter = asyncio.ensure_future(sa._wait_for_child(request(), OWNER, CHILD, 'r1', {}, 'deleg_first'))
        for _ in range(20):
            await asyncio.sleep(0)
        assert world.processed == [] and not waiter.done()
        # the ending reply answers it itself
        world.pending.pop('r1')
        world.messages['r2'] = {'id': 'r2', 'role': 'assistant', 'done': True, 'content': 'x'}
        world.current = 'r2'
        return await waiter

    assert asyncio.run(scenario())['id'] == 'r2'
    assert world.processed == []


def test_wait_does_not_take_another_runs_waiter_entry(world):
    sa._child_waiters[CHILD] = 'deleg_new'
    asyncio.run(sa._wait_for_child(request(), OWNER, CHILD, 'r1', {}, 'deleg_first'))
    assert sa._child_waiters[CHILD] == 'deleg_new'
