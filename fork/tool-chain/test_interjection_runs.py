"""Interjection run life cycle on 0.13.5 (merge review r1): the early run main.py starts before the
engine answers, the reply's own run taking it over, the cleanup when it never does, and delivery to a
reply resumed after a tool approval pause (take_for)."""

import importlib.util
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location(
    'interjections_under_test', ROOT / 'backend' / 'open_webui' / 'utils' / 'interjections.py'
)
ij = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = ij  # dataclasses look their module up
spec.loader.exec_module(ij)


def fresh():
    for store in (ij._runs, ij._returned, ij._known, ij._delivered, ij._client_ids):
        store.clear()


def test_early_run_is_taken_over_by_the_reply():
    fresh()
    early = ij.start('c1', 'm1', 'u1')
    assert ij.add('c1', 'm1', 'u1', 'sent while the prompt is read', []) not in (None, ij.FULL)
    reply = ij.start('c1', 'm1', 'u1')  # the reply's handler, once the engine answers
    assert [i.text for i in reply.pending] == ['sent while the prompt is read']
    ij.finish(early)  # main.py's finally: nothing to give back, the reply's run stays
    assert ij.state('c1', 'm1', 'u1')['accepting'] is True
    assert ij.state('c1', 'm1', 'u1')['returned'] == []
    assert [i.text for i in ij.take(reply)] == ['sent while the prompt is read']
    ij.finish(reply)
    assert ij.state('c1', 'm1', 'u1')['accepting'] is False


def test_early_run_without_a_reply_gives_messages_back():
    fresh()
    early = ij.start('c1', 'm1', 'u1')
    ij.add('c1', 'm1', 'u1', 'lost?', [])
    ij.finish(early)  # the request failed before the engine answered
    state = ij.state('c1', 'm1', 'u1')
    assert state['accepting'] is False
    assert [i['text'] for i in state['returned']] == ['lost?']
    assert ij.add('c1', 'm1', 'u1', 'too late', []) is None


def test_resumed_reply_takes_what_waited_during_the_pause():
    fresh()
    run = ij.start('c1', 'm1', 'u1')
    ij.pause(run)  # tool approval
    ij.add('c1', 'm1', 'u1', 'steer', [])
    assert ij.take_for('c1', 'm1', 'other-user') == []
    assert [i.text for i in ij.take_for('c1', 'm1', 'u1')] == ['steer']
    assert ij.take_for('c1', 'm1', 'u1') == []
    assert ij.take_for(None, 'm1', 'u1') == []


def test_stop_ends_every_reply_of_the_chat_and_gives_messages_back():
    fresh()
    paused = ij.start('c1', 'm1', 'u1')
    ij.pause(paused)
    ij.add('c1', 'm1', 'u1', 'during the pause', [])
    running = ij.start('c1', 'm2', 'u1')
    ij.add('c1', 'm2', 'u1', 'while it runs', [])
    other = ij.start('c2', 'm9', 'u1')
    ij.end_chat('c1', 'other-user')  # someone else's stop changes nothing
    assert ij.state('c1', 'm1', 'u1')['accepting'] is True
    ij.end_chat('c1', 'u1')
    for mid, text in (('m1', 'during the pause'), ('m2', 'while it runs')):
        state = ij.state('c1', mid, 'u1')
        assert state['accepting'] is False
        assert [i['text'] for i in state['returned']] == [text]
    assert ij.state('c2', 'm9', 'u1')['accepting'] is True  # other chats keep theirs
    ij.finish(running)  # the cancelled handler's own finish afterwards changes nothing
    assert [i['text'] for i in ij.state('c1', 'm2', 'u1')['returned']] == ['while it runs']


def test_end_message_ends_a_paused_run():
    fresh()
    run = ij.start('c1', 'm1', 'u1')
    ij.pause(run)
    ij.add('c1', 'm1', 'u1', 'waiting', [])
    ij.finish(run)  # a paused run survives finish()
    assert ij.state('c1', 'm1', 'u1')['accepting'] is True
    ij.end_message('c1', 'm1', 'u1')
    state = ij.state('c1', 'm1', 'u1')
    assert state['accepting'] is False and [i['text'] for i in state['returned']] == ['waiting']


def test_put_back_waits_again_or_comes_back():
    fresh()
    run = ij.start('c1', 'm1', 'u1')
    ij.add('c1', 'm1', 'u1', 'one', [])
    taken = ij.take(run)
    ij.add('c1', 'm1', 'u1', 'two', [])
    ij.put_back('c1', 'm1', 'u1', taken)  # build failed: it waits again, before the newer one
    assert [i.text for i in run.pending] == ['one', 'two']
    taken = ij.take(run)
    ij.finish(run)
    ij.put_back('c1', 'm1', 'u1', taken)  # the reply ended meanwhile: back to the browser, once
    ij.put_back('c1', 'm1', 'u1', taken)
    assert [i['text'] for i in ij.state('c1', 'm1', 'u1')['returned']] == ['one', 'two']


def test_chat_state_covers_every_reply_of_the_chat():
    fresh()
    a = ij.start('c1', 'replyA', 'u1')
    ij.add('c1', 'replyA', 'u1', 'for A', [])
    ij.finish(a)
    b = ij.start('c1', 'replyB', 'u1')
    ij.add('c1', 'replyB', 'u1', 'for B', [])
    ij.start('c2', 'other', 'u1')
    state = ij.chat_state('c1', 'u1')
    assert [(i['text'], i['message_id']) for i in state['returned']] == [('for A', 'replyA')]
    assert [(i['text'], i['message_id']) for i in state['pending']] == [('for B', 'replyB')]
    assert ij.chat_state('c1', 'someone-else') == {'pending': [], 'returned': []}


def test_stop_while_a_step_holds_messages_leaves_them_to_that_step():
    fresh()
    run = ij.start('c1', 'm1', 'u1')
    ij.add('c1', 'm1', 'u1', 'held', [])
    taken = ij.take(run)  # the step is building / saving them
    ij.add('c1', 'm1', 'u1', 'later', [])
    ij.end_chat('c1', 'u1')  # Stop
    state = ij.state('c1', 'm1', 'u1')
    assert state['accepting'] is False  # merge review r8: takes nothing new (a file pick routes normally)
    assert [i['text'] for i in state['pending']] == ['held']  # still in flight: the browser asks again
    assert [i['text'] for i in state['returned']] == ['later']
    assert ij.add('c1', 'm1', 'u1', 'too late', []) is None  # nothing new is taken
    ij.put_back('c1', 'm1', 'u1', taken)  # the cancelled step gives it back
    ij.finish(run)
    state = ij.state('c1', 'm1', 'u1')
    assert state['accepting'] is False
    assert [i['text'] for i in state['returned']] == ['held', 'later']  # in their order


def test_the_server_record_knows_delivered_and_taken_back_messages():
    fresh()
    run = ij.start('c1', 'm1', 'u1')
    a = ij.add('c1', 'm1', 'u1', 'a', [])
    b = ij.add('c1', 'm1', 'u1', 'b', [])
    taken = ij.take(run)
    ij.delivered('c1', 'm1', 'u1', taken[:1])
    ij.put_back('c1', 'm1', 'u1', taken[1:])
    ij.finish(run)
    state = ij.state('c1', 'm1', 'u1')
    assert state['known'] is True and state['delivered'] == [a]
    assert [i['id'] for i in state['returned']] == [b]
    ij.ack_returned('c1', 'm1', 'u1', [b])  # taken back into the input box
    state = ij.state('c1', 'm1', 'u1')
    assert state['known'] is True and state['returned'] == []  # known, listed nowhere: nothing to restore
    assert ij.state('c1', 'm1', 'someone-else')['known'] is False
    assert ij.state('c1', 'unknown-reply', 'u1')['known'] is False


def test_the_record_lasts_a_day_from_the_run_end_not_the_first_message():
    """merge review r8 (Gemini 015): a reply paused for days still knows its messages when it ends."""
    fresh()
    run = ij.start('c1', 'm1', 'u1')
    a = ij.add('c1', 'm1', 'u1', 'a', [])
    taken = ij.take(run)
    ij.delivered('c1', 'm1', 'u1', taken)
    ij.pause(run)
    old = ij._known[('c1', 'm1')]
    ij._known[('c1', 'm1')] = (old[0], old[1], old[2] - 3 * 24 * 3600)  # the message came three days ago
    ij.end_message('c1', 'm1', 'u1')  # resumed and ended now
    state = ij.state('c1', 'm1', 'u1')
    assert state['known'] is True and state['delivered'] == [a]


def test_the_record_is_bounded():
    fresh()
    for n in range(ij.MAX_KNOWN + 5):
        run = ij.start('c1', f'm{n}', 'u1')
        ij.add('c1', f'm{n}', 'u1', 'x', [])
        ij.finish(run)
    ij.state('c1', 'm0', 'u1')
    assert len(ij._known) <= ij.MAX_KNOWN
    assert ij.state('c1', f'm{ij.MAX_KNOWN + 4}', 'u1')['known'] is True


def test_a_repeated_send_gets_the_same_interjection():
    """merge review r11: the browser lost the answer and sends again with the same id."""
    fresh()
    run = ij.start('c1', 'm1', 'u1')
    first = ij.add('c1', 'm1', 'u1', 'hi', [], 'q-1')
    assert ij.add('c1', 'm1', 'u1', 'hi', [], 'q-1') == first
    assert len(run.pending) == 1
    assert ij.add('c1', 'm1', 'u2', 'hi', [], 'q-1') is None  # another user: not theirs
    taken = ij.take(run)
    ij.delivered('c1', 'm1', 'u1', taken)
    assert ij.add('c1', 'm1', 'u1', 'hi', [], 'q-1') == ij.REPEAT_DONE  # delivered: nothing more to do
    ij.finish(run)
    assert ij.add('c1', 'm1', 'u1', 'new', [], 'q-2') is None  # a new message to an ended reply


def test_a_repeat_of_one_that_came_back_is_sent_the_normal_way():
    """merge review r12: the reply ended before delivering it: the repeat gets 'not taken' and the server
    forgets its returned copy (no second copy comes back to the input box)."""
    fresh()
    run = ij.start('c1', 'm1', 'u1')
    ij.add('c1', 'm1', 'u1', 'hi', [], 'q-1')
    ij.finish(run)
    assert [i['text'] for i in ij.state('c1', 'm1', 'u1')['returned']] == ['hi']
    assert ij.add('c1', 'm1', 'u1', 'hi', [], 'q-1') is None
    assert ij.state('c1', 'm1', 'u1')['returned'] == []
    # merge review r13: that answer was lost too: the next repeat must still say 'not taken', never 'done'
    assert ij.add('c1', 'm1', 'u1', 'hi', [], 'q-1') is None


def test_a_repeat_of_one_taken_back_is_done():
    fresh()
    run = ij.start('c1', 'm1', 'u1')
    first = ij.add('c1', 'm1', 'u1', 'hi', [], 'q-1')
    assert ij.remove('c1', 'm1', 'u1', first)
    assert ij.add('c1', 'm1', 'u1', 'hi', [], 'q-1') == ij.REPEAT_DONE
    assert run.pending == []
