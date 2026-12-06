"""Fork on 0.13.5 (merge review r12): a summary made during a running reply opens by the key the server recorded
for that user and chat (the stored reply has it only once the reply is saved)."""

from open_webui.routers.model_manager import _compaction_key
from open_webui.utils import compaction_steps as cs

KEY = 'ab12' * 8


def test_a_stored_step_opens_its_summary():
    assert _compaction_key([{'type': cs.ITEM_TYPE, 'n': 1, 'conv': KEY}], 1) == KEY
    assert _compaction_key([{'type': cs.ITEM_TYPE, 'n': 1, 'conv': 'not-hex!'}], 1) is None


def test_a_key_recorded_for_a_running_reply_is_allowed_for_its_user_and_chat_only():
    cs.remember_temporary_key('u1', 'chat-a', KEY)
    assert cs.temporary_key_allowed('u1', 'chat-a', KEY)
    assert not cs.temporary_key_allowed('u2', 'chat-a', KEY)
    assert not cs.temporary_key_allowed('u1', 'chat-b', KEY)
