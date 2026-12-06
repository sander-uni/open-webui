"""A reply resumed after a pause (approval, rejection, ask_user answer) gives the model the messages
that waited, with its newest tool result, saved too (merge review r2). Needs the full backend
(Open WebUI venv, DATA_DIR pointing at a scratch folder); skipped elsewhere."""

import asyncio
from contextlib import asynccontextmanager

import pytest

middleware = pytest.importorskip('open_webui.utils.middleware')
from open_webui.utils import interjections  # noqa: E402


class User:
    id = 'u1'


def fresh():
    for store in (interjections._runs, interjections._returned, interjections._known, interjections._delivered):
        store.clear()


def test_waiting_messages_go_with_the_newest_tool_result(monkeypatch):
    fresh()
    run = interjections.start('chat-1', 'reply-1', 'u1')
    interjections.pause(run)
    interjections.add('chat-1', 'reply-1', 'u1', 'use the blue one', [])

    output = [
        {'type': 'function_call', 'id': 'fc1', 'call_id': 'a'},
        {'type': 'function_call_output', 'id': 'o1', 'call_id': 'a', 'output': [{'type': 'input_text', 'text': 'r1'}]},
        {'type': 'function_call', 'id': 'fc2', 'call_id': 'b'},
        {'type': 'function_call_output', 'id': 'o2', 'call_id': 'b', 'output': 'rejected'},
    ]
    saved = {'output': [dict(item) for item in output]}

    @asynccontextmanager
    async def edit(chat_id, message_id):
        assert (chat_id, message_id) == ('chat-1', 'reply-1')
        yield saved

    async def build(request, items, metadata, user):
        return {'text': 'USER: ' + items[0].text, 'images': [], 'display': [{'id': items[0].id}]}

    events = []

    async def emitter(event):
        events.append(event)

    async def get_emitter(metadata, *args, **kwargs):
        return emitter

    monkeypatch.setattr(middleware.Chats, 'edit_message_output', edit)
    monkeypatch.setattr(interjections, 'build', build)
    monkeypatch.setattr(middleware, 'is_saved_chat_id', lambda chat_id: True)
    monkeypatch.setattr(middleware, 'get_event_emitter', get_emitter)

    asyncio.run(middleware.attach_waiting_interjections(None, {}, User(), 'chat-1', 'reply-1', output))
    assert events and events[0]['data']['output'] is saved['output']  # the browser sees it delivered

    for items in (output, saved['output']):
        last = items[-1]
        assert last['output'][0] == {'type': 'input_text', 'text': 'rejected'}
        assert last['output'][-1]['text'].endswith('USER: use the blue one')
        assert last['interjections'][0]['id']
        assert 'interjections' not in items[1]
    assert interjections.take_for('chat-1', 'reply-1', 'u1') == []  # delivered once


def test_a_failed_delivery_gives_the_messages_back(monkeypatch):
    fresh()
    run = interjections.start('chat-1', 'reply-1', 'u1')
    interjections.pause(run)
    interjections.add('chat-1', 'reply-1', 'u1', 'keep me', [])
    output = [{'type': 'function_call_output', 'id': 'o1', 'call_id': 'a', 'output': []}]

    async def build(request, items, metadata, user):
        raise asyncio.CancelledError()  # the user stopped the resumed reply while attachments loaded

    monkeypatch.setattr(interjections, 'build', build)
    monkeypatch.setattr(middleware, 'is_saved_chat_id', lambda chat_id: True)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(middleware.attach_waiting_interjections(None, {}, User(), 'chat-1', 'reply-1', output))
    assert [i.text for i in interjections.take_for('chat-1', 'reply-1', 'u1')] == ['keep me']
    assert 'interjections' not in output[0]


def test_a_hidden_preload_result_is_never_the_target(monkeypatch):
    fresh()
    run = interjections.start('chat-1', 'reply-1', 'u1')
    interjections.pause(run)
    interjections.add('chat-1', 'reply-1', 'u1', 'hi', [])
    output = [
        {'type': 'function_call', 'id': 'h', 'call_id': 'h', 'hidden': True, 'name': 'list_available_skills'},
        {'type': 'function_call_output', 'id': 'ho', 'call_id': 'h', 'output': []},
    ]
    monkeypatch.setattr(middleware, 'is_saved_chat_id', lambda chat_id: True)
    asyncio.run(middleware.attach_waiting_interjections(None, {}, User(), 'chat-1', 'reply-1', output))
    assert 'interjections' not in output[1]
    assert [i.text for i in interjections.take_for('chat-1', 'reply-1', 'u1')] == ['hi']  # still waiting


def test_a_failed_notice_after_the_save_gives_nothing_back(monkeypatch):
    fresh()
    run = interjections.start('chat-1', 'reply-1', 'u1')
    interjections.pause(run)
    interjections.add('chat-1', 'reply-1', 'u1', 'saved once', [])
    output = [{'type': 'function_call_output', 'id': 'o1', 'call_id': 'a', 'output': []}]
    saved = {'output': [dict(output[0])]}

    @asynccontextmanager
    async def edit(chat_id, message_id):
        yield saved

    async def build(request, items, metadata, user):
        return {'text': 'USER: ' + items[0].text, 'images': [], 'display': [{'id': items[0].id}]}

    async def broken_emitter(metadata, *args, **kwargs):
        raise RuntimeError('socket gone')

    monkeypatch.setattr(middleware.Chats, 'edit_message_output', edit)
    monkeypatch.setattr(interjections, 'build', build)
    monkeypatch.setattr(middleware, 'is_saved_chat_id', lambda chat_id: True)
    monkeypatch.setattr(middleware, 'get_event_emitter', broken_emitter)
    asyncio.run(middleware.attach_waiting_interjections(None, {}, User(), 'chat-1', 'reply-1', output))
    assert saved['output'][0]['interjections']  # in the saved reply
    state = interjections.state('chat-1', 'reply-1', 'u1')
    assert state['pending'] == [] and state['returned'] == []  # not given back as well
    assert len(state['delivered']) == 1


def test_no_matching_saved_result_gives_them_back(monkeypatch):
    fresh()
    run = interjections.start('chat-1', 'reply-1', 'u1')
    interjections.pause(run)
    interjections.add('chat-1', 'reply-1', 'u1', 'keep', [])
    output = [{'type': 'function_call_output', 'id': 'o1', 'call_id': 'a', 'output': []}]

    @asynccontextmanager
    async def edit(chat_id, message_id):
        yield {'output': [{'type': 'function_call_output', 'id': 'other', 'call_id': 'z', 'output': []}]}

    async def build(request, items, metadata, user):
        return {'text': 'x', 'images': [], 'display': [{'id': items[0].id}]}

    monkeypatch.setattr(middleware.Chats, 'edit_message_output', edit)
    monkeypatch.setattr(interjections, 'build', build)
    monkeypatch.setattr(middleware, 'is_saved_chat_id', lambda chat_id: True)
    asyncio.run(middleware.attach_waiting_interjections(None, {}, User(), 'chat-1', 'reply-1', output))
    assert 'interjections' not in output[0]
    assert [i.text for i in interjections.take_for('chat-1', 'reply-1', 'u1')] == ['keep']
