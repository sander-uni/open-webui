"""fork: a reply cut off at its output limit keeps its tools; a sub-agent hears the real reason when tools stop.
Run: PYTHONPATH=backend <open webui venv python> -m pytest -q fork/subagents"""

from open_webui.utils import tool_calling as tc


def test_only_a_length_cut_keeps_the_tools():
    assert tc.incomplete_call_error('length') == tc.CUT_OFF_CALL_ERROR
    for reason in ('content_filter', 'incomplete', 'failed', None):
        assert tc.incomplete_call_error(reason) == tc.INCOMPLETE_CALL_ERROR


def test_step_limit_text_only_for_a_step_limit():
    assert tc.subagent_final_prompt() == tc.SUBAGENT_FINAL_PROMPT
    for reason in (tc.CUT_OFF_STOP_REASON, tc.INCOMPLETE_CALL_ERROR, 'Error: the same tool call failed twice.'):
        text = tc.subagent_final_prompt(reason)
        assert 'reached your step limit' not in text and 'final report' in text and 'Retry' not in text
    assert 'cut off at the output limit' in tc.subagent_final_prompt(tc.CUT_OFF_STOP_REASON)
    assert 'was incomplete' in tc.subagent_final_prompt(tc.INCOMPLETE_CALL_ERROR)


def test_cut_off_calls_are_no_failed_tries():
    call = {'name': 'write_file', 'arguments': '{"path": "/a"}'}
    failed = {**call, 'status': 'failed'}
    assert tc.tool_repetition_error(call, [failed, failed])
    assert tc.tool_repetition_error(call, [{**failed, 'cut_off': True}] * 2) is None
    assert tc.tool_repetition_error(call, [failed, {**failed, 'cut_off': True}, failed])
