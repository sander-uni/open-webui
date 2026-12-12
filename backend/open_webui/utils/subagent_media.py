"""fork: media jobs and sub-agents.

A media job (the ComfyUI tool) makes the model manager unload the model, the same model the lead's sub-agents run on.
So only the lead starts media jobs (sub-agents do not get those tools), and while one runs its sub-agents pause before
their next model request: the job starts once their running requests end (the model manager waits for them), and they
go on when the job ends, also when it fails or is stopped. Their threads show 'paused' meanwhile.

State is per process, like the sub-agent queue (one Open WebUI worker).
"""

import asyncio
import json
import logging
import os
from contextlib import asynccontextmanager

log = logging.getLogger(__name__)

# Workspace tool ids whose functions run media jobs; the read-only functions among them stay available everywhere.
MEDIA_TOOL_IDS = {name.strip() for name in os.getenv('SUBAGENT_MEDIA_TOOL_IDS', 'comfyui').split(',') if name.strip()}
MEDIA_READ_ONLY = {
    name.strip() for name in os.getenv('SUBAGENT_MEDIA_READ_ONLY', 'list_chat_media,watch_video').split(',') if name.strip()
}

_jobs: dict[str, int] = {}  # lead chat id -> its media jobs running now
_resume: dict[str, asyncio.Event] = {}  # lead chat id -> set when its last media job ends
_waited: dict[str, set[str]] = {}  # lead chat id -> sub-agent chats that paused during its current jobs
paused_chat_ids: dict[str, str] = {}  # sub-agent chat id -> lead chat id, while it waits


def is_media_tool(tool: dict | None, name: str) -> bool:
    return bool(tool) and tool.get('tool_id') in MEDIA_TOOL_IDS and name not in MEDIA_READ_ONLY


def drop_media_tools(tools: dict) -> list[str]:
    """A sub-agent's request: take out the media tools (only the lead starts media jobs)."""
    removed = [name for name, tool in tools.items() if is_media_tool(tool, name)]
    for name in removed:
        tools.pop(name, None)
    return removed


class MediaJob:
    paused = 0  # sub-agents that paused for it, known when the job has ended


@asynccontextmanager
async def media_job(metadata: dict, tool: dict | None, name: str):
    """Around a tool call: a lead's media job pauses that lead's sub-agents until it ends. Anything else: no effect."""
    job = MediaJob()
    lead = metadata.get('chat_id') or ''
    if not is_media_tool(tool, name) or metadata.get('subagent') or not lead:
        yield job
        return
    _jobs[lead] = _jobs.get(lead, 0) + 1
    _resume.setdefault(lead, asyncio.Event())
    waited = _waited.setdefault(lead, set())
    try:
        yield job
    finally:
        job.paused = len(waited)
        _jobs[lead] -= 1
        if _jobs[lead] <= 0:
            _jobs.pop(lead, None)
            _waited.pop(lead, None)
            _resume.pop(lead).set()


async def wait_while_paused(chat_id: str, lead: str, notify) -> None:
    """A sub-agent's model request: wait while its lead runs a media job. notify() tells the UI it paused or goes on."""
    while lead in _jobs:
        resume = _resume[lead]
        _waited[lead].add(chat_id)
        try:
            # inside the try: a stop during the notify must not leave it 'paused' (review r7)
            paused_chat_ids[chat_id] = lead
            await _notify(notify)
            await resume.wait()
        finally:
            paused_chat_ids.pop(chat_id, None)
            await _notify(notify)


async def _notify(notify) -> None:
    try:
        await notify()
    except Exception:  # the UI refresh is a courtesy; the pause itself must not fail on it
        log.debug('sub-agent pause notify failed', exc_info=True)


def with_paused_note(result, count: int):
    """The lead's tool result with the note, added after the result was judged failed or not (review r7): a plain
    text result gets it appended, a JSON object result a 'subagents_paused' field; anything else stays as it is."""
    if not count or not isinstance(result, str):
        return result
    try:
        parsed = json.loads(result)
    except ValueError:
        return result + paused_note(count)
    if isinstance(parsed, dict):
        return json.dumps({**parsed, 'subagents_paused': paused_note(count).strip()}, ensure_ascii=False)
    return result


def paused_note(count: int) -> str:
    if not count:
        return ''
    agents = 'sub-agent' if count == 1 else 'sub-agents'
    return (
        f'\n\n(Note: {count} of your {agents} paused at their next step while this media job ran, and went on after '
        'it; their reports may come later.)'
    )
