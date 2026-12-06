"""Fork on 0.13.5 (merge review r12, Sol): the summary viewer trusts only keys the server marked for that chat."""

from open_webui.routers.model_manager import _compaction_key
from open_webui.utils import compaction_steps as cs

KEY = 'ab12' * 8


def step(chat_id, n=1, conv=KEY, sig=True):
    item = {'type': cs.ITEM_TYPE, 'n': n, 'conv': conv}
    if sig:
        item['sig'] = cs.sign(chat_id, conv)
    return item


def test_a_signed_step_opens_its_summary():
    assert _compaction_key([step('chat-a')], 1, 'chat-a') == KEY


def test_an_unsigned_or_forged_step_does_not():
    assert _compaction_key([step('chat-a', sig=False)], 1, 'chat-a') is None
    forged = step('chat-a', sig=False)
    forged['sig'] = '0' * 32
    assert _compaction_key([forged], 1, 'chat-a') is None


def test_a_step_copied_from_another_chat_does_not():
    assert _compaction_key([step('victim-chat')], 1, 'attacker-chat') is None


def test_a_key_recorded_for_a_running_reply_is_allowed_for_its_user_only():
    cs.remember_temporary_key('u1', 'chat-a', KEY)
    assert cs.temporary_key_allowed('u1', 'chat-a', KEY)
    assert not cs.temporary_key_allowed('u2', 'chat-a', KEY)
    assert not cs.temporary_key_allowed('u1', 'chat-b', KEY)
