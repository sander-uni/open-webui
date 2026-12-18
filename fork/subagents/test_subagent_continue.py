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


def reply(message_id, parent_id, done=True, content='x'):
    return {'id': message_id, 'parentId': parent_id, 'role': 'assistant', 'done': done, 'content': content}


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
        self.drained = []  # chats whose waiting messages a run's end answered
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

        @staticmethod
        async def get_messages_map_by_chat_id(chat_id):
            messages = {key: dict(value) for key, value in w.messages.items()}
            for reply_id, metas in w.pending.items():
                for index, meta in enumerate(metas):
                    message_id = f'pending-{reply_id}-{index}'
                    messages[message_id] = {
                        'id': message_id, 'role': 'user', 'parentId': reply_id, 'childrenIds': [], 'meta': meta
                    }
            return messages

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

    async def insert(_request, _user, chat_id, parent_id, content, meta, _run, held=False):
        w.inserted.append((chat_id, content, meta))
        if chat_id == CHILD:
            w.pending.setdefault(w.current, []).append({'internal': True, **meta, 'status': 'pending'})
            return w.current
        return None

    async def process(_request, chat_id, _user_id, _run, reply_id=None):
        if reply_id is None:  # a run's end answers what came in meanwhile (nothing here)
            w.drained.append(chat_id)
            return
        w.processed.append((chat_id, reply_id))
        w.pending.pop(reply_id, None)
        # the follow-up turn: a new reply that finishes at once
        w.messages['r2'] = reply('r2', 'r1', done=True, content='follow-up answer')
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
    monkeypatch.setattr(sa, 'get_subagent_room', capacity)  # multi-chat slots: the room sub-agents may use now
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
    assert world.inserted == [
        (
            CHILD,
            'Follow-up from the lead agent:\nCheck the second file too',
            {'type': 'message', 'delegation_id': 'deleg_first'},
        )
    ]  # the run that answers it, for its thread card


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
    assert child_insert[0] == CHILD and child_insert[2] == {'type': 'message', 'delegation_id': result['delegation_id']}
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
        world.messages['r2'] = reply('r2', 'r1', done=True, content='x')
        world.current = 'r2'
        return await waiter

    assert asyncio.run(scenario())['id'] == 'r2'
    assert world.processed == []


def test_wait_does_not_take_another_runs_waiter_entry(world):
    sa._child_waiters[CHILD] = 'deleg_new'
    asyncio.run(sa._wait_for_child(request(), OWNER, CHILD, 'r1', {}, 'deleg_first'))
    assert sa._child_waiters[CHILD] == 'deleg_new'


def test_wait_does_not_report_an_old_reply_when_the_next_one_started_meanwhile(world):
    """Sol r2: the reply that just ended took the follow-up and started the next reply between the waiter's reads."""
    sa._child_waiters[CHILD] = 'deleg_first'
    calls = {'n': 0}
    original = sa.Chats.get_messages_map_by_chat_id

    async def messages_map(chat_id):
        calls['n'] += 1
        result = await original(chat_id)  # read before the next reply exists: nothing pending
        if calls['n'] == 1:  # taken meanwhile: the next reply exists, running, then done
            world.messages['r2'] = reply('r2', 'r1', done=False)
            world.current = 'r2'

            async def finish():
                await asyncio.sleep(0)
                world.messages['r2'] = reply('r2', 'r1', content='answer 2')

            asyncio.ensure_future(finish())
        return result

    async def scenario():
        sa.Chats.get_messages_map_by_chat_id = messages_map
        try:
            return await sa._wait_for_child(request(), OWNER, CHILD, 'r1', {}, 'deleg_first')
        finally:
            sa.Chats.get_messages_map_by_chat_id = original

    assert asyncio.run(scenario())['id'] == 'r2'


def test_wait_answers_a_follow_up_left_under_an_earlier_reply(world):
    """Gemini r2: the user's own queued message was answered first; the follow-up still waits under the older reply."""
    world.messages['r2'] = reply('r2', 'r1', done=True, content='answer to the user')
    world.current = 'r2'
    world.pending['r1'] = [{'internal': True, 'type': 'message', 'status': 'pending'}]
    sa._child_waiters[CHILD] = 'deleg_c'

    async def process(_request, chat_id, _user_id, _run, reply_id=None):
        world.processed.append((chat_id, reply_id))
        world.pending.pop(reply_id, None)
        world.messages['r3'] = reply('r3', 'r2', done=True, content='follow-up answer')
        world.current = 'r3'

    sa.process_pending_internal_messages = process
    message = asyncio.run(sa._wait_for_child(request(), OWNER, CHILD, 'r1', {}, 'deleg_c'))
    assert world.processed == [(CHILD, 'r1')] and message['id'] == 'r3'


def test_stopping_a_follow_up_run_marks_its_reply_stopped(world, monkeypatch):
    """Gemini r2: Stop on a running follow-up shows Stopped, not Done."""
    marked = []

    async def upsert(chat_id, message_id, data):
        marked.append((chat_id, message_id, data))

    world.messages['r2'] = reply('r2', 'r1', done=False, content='')
    monkeypatch.setattr(sa.Chats, 'upsert_message_to_chat_by_id_and_message_id', staticmethod(upsert), raising=False)

    async def process(_request, chat_id, _user_id, _run, reply_id=None):
        world.pending.pop(reply_id, None)
        world.current = 'r2'  # the follow-up turn runs ...

    monkeypatch.setattr(sa, 'process_pending_internal_messages', process)

    async def scenario():
        result = json.loads(await call())
        for _ in range(30):
            await asyncio.sleep(0)
        task = next(t for t in asyncio.all_tasks() if t is not asyncio.current_task())
        task.cancel()  # ... and the owner presses Stop
        with pytest.raises(asyncio.CancelledError):
            await task
        return result

    result = asyncio.run(scenario())
    assert (CHILD, 'r2', {'done': True, 'error': {'content': 'Sub-agent cancelled.'}}) in marked
    assert world.inserted[-1][0] == LEAD and 'Status: interrupted' in world.inserted[-1][1]
    assert CHILD not in sa._child_waiters and result['delegation_id'] not in sa._background_active
    assert world.drained == []  # a stopped run answers nothing more


def test_a_burst_of_dispatches_reports_queued_past_the_free_slots(world):
    """Gemini r2: several delegate_task calls in one reply see each other before their tasks queue."""
    world.capacity = 1
    sa._recent_dispatch.clear()
    sa._recent_dispatch['deleg_other'] = ('m', __import__('time').monotonic())  # dispatched a moment ago
    result = json.loads(asyncio.run(call()))
    assert result['status'] == 'queued'
    sa._recent_dispatch.clear()


def test_a_type_from_a_removed_file_falls_back_to_explore(monkeypatch):
    """Sol r2: agents/general.md overrode the built-in; once it is gone the sub-agent gets explore, not general."""
    from open_webui.utils import subagent_agents as types

    state = SimpleNamespace(max_tool_call_iterations=None)
    req = SimpleNamespace(state=state)
    asyncio.run(sa.apply_subagent_type(req, {'agent': 'general', 'agent_source': 'file'}))
    assert state.subagent_type.name == 'explore'
    asyncio.run(sa.apply_subagent_type(req, {'agent': 'general', 'agent_source': 'built-in'}))
    assert state.subagent_type.name == 'general'


def test_a_follow_up_run_gets_the_leads_tools_and_features(world, monkeypatch):
    """Gemini r2: its replies keep no tools/features; the follow-up takes the lead's, like a new sub-agent."""
    seen = []

    async def lead_run(*_args):
        return {'model_id': 'm', 'tool_ids': ['comfyui'], 'skill_ids': ['s1'], 'filter_ids': [],
                'features': {'web_search': True}, 'variables': {'x': 1}, 'files': [{'id': 'lead-file'}]}

    async def process(_request, chat_id, _user_id, run, reply_id=None):
        seen.append(run)
        world.pending.pop(reply_id, None)
        world.messages['r2'] = reply('r2', 'r1', done=True, content='ok')
        world.current = 'r2'

    monkeypatch.setattr(sa, '_lead_run', lead_run)
    monkeypatch.setattr(sa, 'process_pending_internal_messages', process)

    async def scenario():
        await call()
        await settle(world)

    asyncio.run(scenario())
    run = seen[0]
    assert run['tool_ids'] == ['comfyui'] and run['skill_ids'] == ['s1'] and run['features'] == {'web_search': True}
    assert run['variables'] == {'x': 1} and run['files'] == [] and run['model_id'] == 'm'



def test_wait_finds_a_follow_up_under_a_reply_it_never_saw(world):
    """Sol r3: a reply started and ended between two polls; the follow-up waits under it, not under a reply seen."""
    world.messages['r2'] = reply('r2', 'r1', done=True, content='quick')
    world.messages['r3'] = reply('r3', 'r2', done=True, content='newest')
    world.current = 'r3'
    world.pending['r2'] = [{'internal': True, 'type': 'message', 'status': 'pending'}]
    sa._child_waiters[CHILD] = 'deleg_first'

    async def process(_request, chat_id, _user_id, _run, reply_id=None):
        world.processed.append((chat_id, reply_id))
        world.pending.pop(reply_id, None)
        world.messages['r4'] = reply('r4', 'r3', done=True, content='answer')
        world.current = 'r4'

    sa.process_pending_internal_messages = process
    message = asyncio.run(sa._wait_for_child(request(), OWNER, CHILD, 'r1', {}, 'deleg_first'))
    assert world.processed == [(CHILD, 'r2')] and message['id'] == 'r4'


def test_wait_ignores_follow_ups_from_before_its_run(world):
    world.messages['r0'] = {'id': 'r0', 'role': 'assistant', 'done': True, 'content': 'older run'}
    world.messages['r1']['parentId'] = 'r0'
    world.pending['r0'] = [{'internal': True, 'type': 'message', 'status': 'pending'}]
    message = asyncio.run(sa._wait_for_child(request(), OWNER, CHILD, 'r1', {}, 'deleg_first'))
    assert message['id'] == 'r1' and world.processed == []


def test_a_follow_up_stopped_while_queued_is_recorded_for_its_card(world, monkeypatch):
    """Sol r3: no message exists for a run stopped before its turn; the chat keeps its outcome."""
    outcomes = []

    async def record(chat_id, run_id, outcome):
        outcomes.append((chat_id, run_id, outcome))

    monkeypatch.setattr(sa, '_set_run_outcome', record)
    world.capacity = 1
    sa._background_active['deleg_other'] = 'm'

    async def scenario(steps):
        result = json.loads(await call())
        for _ in range(steps):
            await asyncio.sleep(0)
        task = next(t for t in asyncio.all_tasks() if t is not asyncio.current_task())
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        for _ in range(5):
            await asyncio.sleep(0)
        return result

    result = asyncio.run(scenario(10))  # waiting for its slot
    assert outcomes == [(CHILD, result['delegation_id'], {'state': 'stopped'})]
    assert world.processed == [] and 'Status: interrupted' in world.inserted[-1][1]
    assert CHILD not in sa._queued_chat_ids and CHILD not in sa._child_waiters

    outcomes.clear()
    result = asyncio.run(scenario(0))  # stopped before its first step: its own cleanup never runs
    assert outcomes == [(CHILD, result['delegation_id'], {'state': 'stopped'})]
    assert CHILD not in sa._child_waiters  # a later follow-up starts a new run instead of joining a gone one


def _record_emits(monkeypatch, world=None):
    emitted = []

    async def emit(_event, data, **_kwargs):
        emitted.append((data, len(world.inserted) if world else None))

    monkeypatch.setitem(sys.modules, 'open_webui.socket.main', SimpleNamespace(sio=SimpleNamespace(emit=emit)))
    return emitted


def _idle(emitted, chat_id=CHILD):
    return [(d, n) for d, n in emitted if d.get('chat_id') == chat_id and d['data'] == {'type': 'chat:active', 'data': {'active': False}}]


async def _spin(times=30):
    for _ in range(times):
        await asyncio.sleep(0)


def _run_task():
    return next(t for t in asyncio.all_tasks() if t is not asyncio.current_task())


# fork audit redesign A: one end-of-run owner (_end_run_when_done)

def test_a_follow_up_run_says_idle_once_after_its_report(world, monkeypatch):
    emitted = _record_emits(monkeypatch, world)

    async def scenario():
        await call()
        await settle(world)
        await _spin()

    asyncio.run(scenario())
    idle = _idle(emitted)
    assert len(idle) == 1
    data, inserted_before = idle[0]
    assert data.get('message_id') == 'r2'
    assert inserted_before == 2  # the follow-up and the report to the lead were in first: the run was still a task
    assert world.drained == []  # the run's end starts nothing (r4: a turn from there could outlive a Stop)


def test_a_run_ending_beside_other_work_stays_quiet(world, monkeypatch):
    emitted = _record_emits(monkeypatch, world)

    async def active(_redis, chat_id):
        return True  # its follow-up turn is still ending (title, filters), or the owner's own reply runs

    monkeypatch.setattr(sa, 'has_active_tasks', active)

    async def scenario():
        await call()
        await settle(world)
        await _spin()

    asyncio.run(scenario())
    assert not _idle(emitted) and world.drained == []


def test_a_stopped_follow_up_says_idle_and_answers_nothing(world, monkeypatch):
    emitted = _record_emits(monkeypatch, world)
    world.messages['r2'] = reply('r2', 'r1', done=False, content='')

    async def upsert(chat_id, message_id, data):
        world.messages[message_id] = {**world.messages[message_id], **data}

    monkeypatch.setattr(sa.Chats, 'upsert_message_to_chat_by_id_and_message_id', staticmethod(upsert), raising=False)

    async def process(_request, chat_id, _user_id, _run, reply_id=None):
        if reply_id is None:
            world.drained.append(chat_id)
            return
        world.pending.pop(reply_id, None)
        world.current = 'r2'

    monkeypatch.setattr(sa, 'process_pending_internal_messages', process)

    async def scenario():
        await call()
        await _spin()
        task = _run_task()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await _spin()

    asyncio.run(scenario())
    assert _idle(emitted) and world.drained == []


# fork audit redesign B: dead-reply watchdog in _wait_for_child

def _real_like_process(world):
    async def process(_request, chat_id, _user_id, _run, reply_id=None):
        if reply_id is None:
            world.drained.append(chat_id)
            return
        if (world.messages.get(reply_id) or {}).get('done') is not True:
            world.processed.append((chat_id, reply_id, 'refused'))
            return  # as the real one: no turn under an unfinished reply
        world.processed.append((chat_id, reply_id))
        world.pending.pop(reply_id, None)
        world.messages['r2'] = reply('r2', reply_id, done=True, content='follow-up answer')
        world.current = 'r2'

    return process


def test_a_dead_reply_is_marked_and_the_follow_up_answered(world, monkeypatch):
    """Fork audit r1 (Gemini 2), redesigned: the stack stopped mid-reply; a later follow-up lands under that reply."""
    marked = []
    world.messages['r1'] = reply('r1', None, done=False, content='half')

    async def upsert(chat_id, message_id, data):
        marked.append((chat_id, message_id, data))
        world.messages[message_id] = {**world.messages[message_id], **data}

    monkeypatch.setattr(sa.Chats, 'upsert_message_to_chat_by_id_and_message_id', staticmethod(upsert), raising=False)
    monkeypatch.setattr(sa, 'process_pending_internal_messages', _real_like_process(world))
    monkeypatch.setattr(sa, '_DEAD_REPLY_SECONDS', 0)

    async def scenario():
        await call()
        await settle(world)

    asyncio.run(scenario())
    assert marked == [(CHILD, 'r1', {'done': True, 'error': {'content': 'Interrupted: this reply never finished.'}})]
    assert world.inserted[-1][0] == LEAD and 'Status: completed' in world.inserted[-1][1]
    assert world.inserted[-1][1].endswith('follow-up answer')


@pytest.mark.parametrize('alive', ['tool_approval', 'task_at_work'])
def test_a_live_unfinished_reply_is_never_marked(world, monkeypatch, alive):
    marked = []
    world.messages['r1'] = reply('r1', None, done=False, content='')
    if alive == 'tool_approval':
        world.messages['r1']['output'] = [{'type': 'function_call', 'call_id': 'c1', 'status': 'requires_approval'}]

    async def upsert(chat_id, message_id, data):
        marked.append((chat_id, message_id, data))

    monkeypatch.setattr(sa.Chats, 'upsert_message_to_chat_by_id_and_message_id', staticmethod(upsert), raising=False)
    refusing = _real_like_process(world)

    async def process(*args, **kwargs):
        await refusing(*args, **kwargs)
        if alive == 'task_at_work' and kwargs.get('reply_id'):
            world.tasks[CHILD].append('resumed-approval')  # its task registers just after the follow-up landed

    monkeypatch.setattr(sa, 'process_pending_internal_messages', process)
    monkeypatch.setattr(sa, '_DEAD_REPLY_SECONDS', 0)

    async def scenario():
        await call()
        await _spin(200)
        assert (CHILD, 'r1', 'refused') in world.processed  # it reached the wait
        assert not any(m[1] == 'r1' for m in marked)
        task = next(t for t in asyncio.all_tasks() if t is not asyncio.current_task())
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(scenario())


def test_the_watchdog_gives_a_new_reply_its_own_clock(world, monkeypatch):
    """Fork audit r4 (Sol): an old reply's 30 s must not carry over to a reply the owner just started."""
    clock = [1000.0]
    monkeypatch.setattr(sa.time, 'monotonic', lambda: clock[0])
    marked = []
    world.messages['r1'] = reply('r1', None, done=False, content='half')

    async def upsert(chat_id, message_id, data):
        marked.append((chat_id, message_id, data))

    monkeypatch.setattr(sa.Chats, 'upsert_message_to_chat_by_id_and_message_id', staticmethod(upsert), raising=False)
    monkeypatch.setattr(sa, 'process_pending_internal_messages', _real_like_process(world))

    async def scenario():
        await call()
        await _spin(50)                  # watching r1
        clock[0] += 29.9                 # r1 nearly dead ...
        await _spin(5)
        world.messages['r3'] = reply('r3', 'r1', done=False, content='')
        world.current = 'r3'             # ... the owner starts a turn: saved, its task not yet registered
        await _spin(5)
        clock[0] += 0.5                  # past r1's 30 s
        await _spin(50)
        assert not any(m[1] == 'r3' for m in marked)
        task = next(t for t in asyncio.all_tasks() if t is not asyncio.current_task())
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(scenario())
