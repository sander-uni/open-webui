"""fork: a lead's media job pauses its sub-agents at their next model request (utils/subagent_media.py)."""
import asyncio

import pytest

from open_webui.utils import subagent_media as sm

COMFY = {'tool_id': 'comfyui'}
LEAD = {'chat_id': 'lead-1', 'subagent': False}


def run(coro):
    return asyncio.run(coro)


def test_media_tools_only_for_the_lead():
    tools = {'make_video': COMFY, 'list_chat_media': COMFY, 'run_command': {'tool_id': 'machine:x'},
             'search_web': {'tool_id': 'builtin:search_web'}}
    assert sm.drop_media_tools(tools) == ['make_video']
    assert set(tools) == {'list_chat_media', 'run_command', 'search_web'}


def test_no_pause_for_other_tools_or_sub_agents():
    async def main():
        for metadata, tool, name in ((LEAD, {'tool_id': 'machine:x'}, 'run_command'), (LEAD, COMFY, 'list_chat_media'),
                                     ({'chat_id': 'sub-1', 'subagent': True}, COMFY, 'make_image'),
                                     ({'chat_id': '', 'subagent': False}, COMFY, 'make_image')):
            async with sm.media_job(metadata, tool, name):
                assert not sm._jobs
    run(main())


def test_sub_agent_waits_until_the_job_ends_and_lead_is_told():
    async def main():
        notes, order = [], []

        async def notify():
            notes.append(dict(sm.paused_chat_ids))

        async def sub_agent():
            await sm.wait_while_paused('sub-1', 'lead-1', notify)
            order.append('sub-agent goes on')

        async with sm.media_job(LEAD, COMFY, 'make_video') as job:
            task = asyncio.create_task(sub_agent())
            await asyncio.sleep(0.05)
            assert sm.paused_chat_ids == {'sub-1': 'lead-1'} and not task.done()
            order.append('job ends')
        await asyncio.wait_for(task, 1)
        assert order == ['job ends', 'sub-agent goes on']
        assert job.paused == 1 and 'paused' in sm.paused_note(job.paused) and sm.paused_note(0) == ''
        assert notes == [{'sub-1': 'lead-1'}, {}]  # paused, then going on
        assert not sm._jobs and not sm._resume and not sm._waited and not sm.paused_chat_ids
    run(main())


def test_no_wait_without_a_job_and_other_leads_are_not_paused():
    async def main():
        async def notify():
            raise AssertionError('no pause, no notify')

        await asyncio.wait_for(sm.wait_while_paused('sub-1', 'lead-1', notify), 1)
        async with sm.media_job(LEAD, COMFY, 'make_video'):
            await asyncio.wait_for(sm.wait_while_paused('sub-2', 'lead-2', notify), 1)
    run(main())


def test_failed_job_still_resumes():
    async def main():
        async def notify():
            pass

        waiter = None
        with pytest.raises(RuntimeError):
            async with sm.media_job(LEAD, COMFY, 'make_video'):
                waiter = asyncio.create_task(sm.wait_while_paused('sub-1', 'lead-1', notify))
                await asyncio.sleep(0.05)
                raise RuntimeError('ComfyUI failed')
        await asyncio.wait_for(waiter, 1)
        assert not sm._jobs and not sm.paused_chat_ids
    run(main())


def test_two_jobs_resume_after_the_last_and_notify_errors_are_ignored():
    async def main():
        async def notify():
            raise OSError('socket gone')

        first = sm.media_job(LEAD, COMFY, 'make_image')
        second = sm.media_job(LEAD, COMFY, 'make_music')
        await first.__aenter__()
        await second.__aenter__()
        waiter = asyncio.create_task(sm.wait_while_paused('sub-1', 'lead-1', notify))
        await first.__aexit__(None, None, None)
        await asyncio.sleep(0.05)
        assert not waiter.done()  # the second job still runs
        await second.__aexit__(None, None, None)
        await asyncio.wait_for(waiter, 1)
    run(main())


def test_stopped_sub_agent_leaves_no_paused_entry():
    async def main():
        async def notify():
            pass

        async with sm.media_job(LEAD, COMFY, 'make_video'):
            waiter = asyncio.create_task(sm.wait_while_paused('sub-1', 'lead-1', notify))
            await asyncio.sleep(0.05)
            waiter.cancel()
            with pytest.raises(asyncio.CancelledError):
                await waiter
            assert not sm.paused_chat_ids
    run(main())


def test_stop_during_the_first_notify_leaves_no_paused_entry():
    async def main():
        started = asyncio.Event()

        async def slow_notify():  # slow the first time (paused), quick for the cleanup
            if not started.is_set():
                started.set()
                await asyncio.sleep(10)

        async with sm.media_job(LEAD, COMFY, 'make_video'):
            waiter = asyncio.create_task(sm.wait_while_paused('sub-1', 'lead-1', slow_notify))
            await started.wait()
            waiter.cancel()
            with pytest.raises(asyncio.CancelledError):
                await waiter
            assert not sm.paused_chat_ids
    run(main())


def test_note_keeps_json_results_valid():
    import json

    assert sm.with_paused_note('Done: picture saved.', 0) == 'Done: picture saved.'
    assert sm.with_paused_note('Done: picture saved.', 2).startswith('Done: picture saved.\n\n(Note: 2 of your')
    failed = sm.with_paused_note('{"error": "generation failed"}', 1)
    assert json.loads(failed)['error'] == 'generation failed' and 'subagents_paused' in json.loads(failed)
    assert sm.with_paused_note('[1, 2]', 1) == '[1, 2]' and sm.with_paused_note({'error': 'x'}, 1) == {'error': 'x'}
