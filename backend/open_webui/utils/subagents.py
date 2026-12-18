from __future__ import annotations

import asyncio
import copy
import logging
import time
import weakref
from datetime import timedelta
from uuid import uuid4

from fastapi import Request
from fastapi.security import HTTPAuthorizationCredentials
from open_webui.utils.machines import machine_id_of
from open_webui.models.chat_messages import ChatMessages
from open_webui.models.chats import ChatForm, Chats
from open_webui.models.config import Config
from open_webui.models.auths import Auths
from open_webui.models.users import UserModel, Users
from open_webui.tasks import cleanup_task, create_task, has_active_tasks, list_task_ids_by_item_id
from open_webui.utils.auth import VERIFIED_USER_ROLES, create_token
from open_webui.utils.chat_id import is_saved_chat_id
from open_webui.utils.json_codec import JSONCodec
from open_webui.utils.misc import (
    add_or_update_system_message,
    get_content_from_message,
    get_message_list,
    is_raster_image_content_type,
)
from open_webui.utils.models import get_filtered_models
from open_webui.utils.session_records import has_pending_tool_approval
from open_webui.utils.tool_calling import strip_tool_approval_prompt
from open_webui.utils.tool_search import strip_deferred_tools_manifest
from starlette.datastructures import Headers

DEFAULT_SUBAGENT_SYSTEM_PROMPT = """You are a sub-agent working on a specific task assigned by the lead agent.

You have full access to the workspace — you can read, write, edit files, and run commands.
Focus exclusively on your assigned task. Do NOT work on anything outside your scope.

When done, end with a clear summary:
- What you did
- What files you changed (if any)
- Any issues or open questions
"""

MUTATING_MEMORY_TOOLS = {
    'add_memory',
    'delete_memory',
    'replace_memory_content',
    'update_memory',
}

# fork: running background sub-agents, delegation id -> model id. A Condition, so a finished one wakes the queue.
_background_active: dict[str, str] = {}
_background_lock = asyncio.Condition()
# fork: dispatched sub-agents waiting for a free slot, oldest first (delegation id, model id), and their chats.
_background_queue: list[tuple[str, str]] = []
_queued_chat_ids: set[str] = set()
_slots_cache: dict[str, tuple[float, int | None, int]] = {}
# fork: dispatched in the last seconds but not yet in the queue (delegation id -> (engine model, when)), so a burst of
# delegate_task calls in one reply reports 'queued' right; an entry its task never removes expires by itself.
_recent_dispatch: dict[str, tuple[str, float]] = {}
_RECENT_DISPATCH_SECONDS = 10.0


def _count_dispatching(key: str) -> int:
    now = time.monotonic()
    for delegation_id, (_, when) in list(_recent_dispatch.items()):
        if now - when > _RECENT_DISPATCH_SECONDS:
            _recent_dispatch.pop(delegation_id, None)
    return sum(1 for model, _ in _recent_dispatch.values() if model == key)
_foreground_semaphore: asyncio.Semaphore | None = None
_parent_locks: weakref.WeakValueDictionary[str, asyncio.Lock] = weakref.WeakValueDictionary()
# fork: sub-agent chats whose run still waits for their newest reply to report it (chat id -> that run's task id).
# A follow-up for one of them joins that run; otherwise continuing it starts a new run. Changed under _follow_lock.
_child_waiters: dict[str, str] = {}
_follow_locks: weakref.WeakValueDictionary[str, asyncio.Lock] = weakref.WeakValueDictionary()
log = logging.getLogger(__name__)
# fork (stop the whole tree): lead chats whose Stop button is stopping their sub-agents right now. A report for one of
# them is dropped (the owner stopped the work); it exists only while that Stop runs.
_tree_stops: dict[str, int] = {}


def _follow_lock(chat_id: str) -> asyncio.Lock:
    return _follow_locks.setdefault(chat_id, asyncio.Lock())


async def _release_waiter(chat_id: str, task_id: str) -> None:
    async with _follow_lock(chat_id):
        if _child_waiters.get(chat_id) == task_id:
            _child_waiters.pop(chat_id)


def engine_key(request: Request, model_id: str) -> str:
    """fork: the model an engine serves: a preset counts as its base model (they share the engine's slots)."""
    model = request.app.state.MODELS.get(model_id) or {}
    return (model.get('info') or {}).get('base_model_id') or model_id


async def get_model_slots(request: Request, model_id: str) -> int | None:
    """fork: how many requests the loaded model runs at once, from the model manager (Basalt's max-running), or None
    when it does not say (another model is loaded, a cloud model, no manager)."""
    return (await get_engine_load(request, model_id))[0]


async def get_engine_load(request: Request, model_id: str) -> tuple[int | None, int]:
    """fork (multi-chat slots): (slots, others): the loaded model's slot count as above, and how many requests that
    are not sub-agents (the owner's chats, background tasks) run or wait for a slot there now (model manager 0.25+;
    0 from an older one). Sub-agents leave those slots to them."""
    base_id = engine_key(request, model_id)
    now = time.monotonic()
    cached = _slots_cache.get(base_id)
    if cached and now - cached[0] < 2:
        return cached[1], cached[2]
    slots, others = None, 0
    try:
        import aiohttp
        from open_webui.routers.model_manager import MODEL_MANAGER_URL

        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=3), trust_env=False) as session:
            async with session.get(f'{MODEL_MANAGER_URL}/mm/state') as resp:
                state = await resp.json(content_type=None) if resp.status == 200 else {}
        value = state.get('slots') if isinstance(state, dict) and state.get('model') == base_id else None
        slots = value if isinstance(value, int) and not isinstance(value, bool) and value >= 1 else None
        if slots is not None:
            running = state.get('running') if isinstance(state.get('running'), dict) else {}
            others = sum(n for kind, n in running.items() if kind != 'subagent' and isinstance(n, int))
            waiting = state.get('slot_wait') if isinstance(state.get('slot_wait'), list) else []
            others += sum(1 for entry in waiting if isinstance(entry, dict) and entry.get('kind') != 'subagent')
    except Exception:
        slots, others = None, 0
    _slots_cache[base_id] = (now, slots, max(0, others))
    return slots, max(0, others)


async def get_subagent_capacity(request: Request, model_id: str, max_async: int | None) -> int | None:
    """fork: how many background sub-agents of this model run at once: the admin limit and the engine's slots,
    whichever is lower; None = no limit known."""
    limits = [value for value in (max_async, await get_model_slots(request, model_id)) if value]
    return min(limits) if limits else None


async def get_subagent_room(request: Request, model_id: str, max_async: int | None) -> int | None:
    """fork (multi-chat slots): how many background sub-agents of this model may run now: the admin limit, and the
    engine's slots minus the owner's chats and tasks running or waiting there, each on its own (r1 Sol #2 / Gemini #1:
    chats do not use up the admin limit); None = no limit known."""
    slots, others = await get_engine_load(request, model_id)
    limits = [value for value in (max_async or None, max(0, slots - others) if slots else None) if value is not None]
    return min(limits) if limits else None


def _background_running(model_id: str) -> int:
    return sum(1 for value in _background_active.values() if value == model_id)


async def _take_slot(request: Request, delegation_id: str, model_id: str, max_async: int | None) -> None:
    """fork: queue this sub-agent and wait until it is the oldest of its engine's model and a slot is free, then hold
    the slot. Only the sub-agent's own task queues it, and its cleanup (_leave_background) always runs."""
    key = engine_key(request, model_id)
    async with _background_lock:
        if (delegation_id, key) not in _background_queue:
            _background_queue.append((delegation_id, key))
    while True:
        # fork (multi-chat slots): the owner's chats running or waiting on the engine hold slots first; sub-agents
        # take what is left (the model manager is the final gate and puts chats first all the same)
        room = await get_subagent_room(request, model_id, max_async)
        async with _background_lock:
            oldest = next((queued for queued, model in _background_queue if model == key), None)
            if oldest == delegation_id and (room is None or _background_running(key) < room):
                _background_queue.remove((delegation_id, key))
                _background_active[delegation_id] = key
                _background_lock.notify_all()
                return
            try:
                # Wakes when one finishes; the timeout re-reads the slots (the model changed, a chat finished).
                await asyncio.wait_for(_background_lock.wait(), 3)
            except TimeoutError:
                pass


async def _leave_background(delegation_id: str, chat_id: str | None = None) -> None:
    async with _background_lock:
        _background_active.pop(delegation_id, None)
        _recent_dispatch.pop(delegation_id, None)
        for entry in [entry for entry in _background_queue if entry[0] == delegation_id]:
            _background_queue.remove(entry)
        if chat_id:
            _queued_chat_ids.discard(chat_id)
        _background_lock.notify_all()


async def apply_subagent_type(request: Request, meta: dict) -> None:
    """fork: every turn of a sub-agent chat uses its type's tools and step limit (opencode-style agent types). A type
    whose file was removed since falls back to 'explore' (read only), never to more tools than it had."""
    from open_webui.utils.subagent_agents import get_agent

    agent = get_agent(meta.get('agent'))
    # fork: a type from a file that is gone or broken now, even one that shadowed a built-in name: read only
    if agent is None or (meta.get('agent_source') == 'file' and agent.source == 'built-in'):
        agent = get_agent('explore')
    request.state.subagent_type = agent
    if agent is not None and agent.steps:
        request.state.max_tool_call_iterations = agent.steps
    elif getattr(request.state, 'max_tool_call_iterations', None) is None:
        limit = await Config.get('subagents.max_iterations')
        if limit:
            request.state.max_tool_call_iterations = int(limit)


async def get_subagent_models(request: Request, user: UserModel, model: dict) -> list[dict]:
    """The models delegate_task offers besides the lead's own. fork (mixed sub-agents): a cloud (codex/*) lead gets
    the local models marked for cloud leads (narrowed by meta.subagents.model_ids when set) and never its own model; a
    local lead only presets of its own engine's model (never another local model, never a cloud one)."""
    from open_webui.utils.subagent_mixed import ablated_in_db, base_id, is_cloud_lead_id, is_cloud_safe, manager_state

    subagents = (model.get('info', {}).get('meta') or {}).get('subagents') or {}
    model_ids = subagents.get('model_ids') or []
    models = request.app.state.MODELS
    lead_id = model.get('id') or ''
    lead_base = (model.get('info') or {}).get('base_model_id') or base_id(models, lead_id)
    if is_cloud_lead_id(models, lead_id) or is_cloud_lead_id(models, lead_base):
        state = await manager_state()
        managed = set(state.get('managed') or []) if state else None
        candidates = [
            candidate
            for candidate_id, candidate in models.items()
            if is_cloud_safe(models, candidate, managed)
            and (not model_ids or candidate_id in model_ids)
            and not await ablated_in_db(models, candidate_id)  # r1: the model list has no params
        ]
    else:
        if not model_ids:
            return []
        candidates = [
            candidate
            for candidate_id, candidate in models.items()
            if candidate_id in model_ids
            and base_id(models, candidate_id) == lead_base
            and not is_cloud_lead_id(models, candidate_id)
        ]
    return [
        {
            'id': model['id'],
            'name': model.get('name', model['id']),
            'description': (model.get('info', {}).get('meta') or {}).get('description') or '',
        }
        for model in await get_filtered_models(candidates, user)
    ]


async def _build_request(source: Request, user_id: str, *, internal: bool) -> Request:
    scope = {
        'type': 'http',
        'asgi': {'version': '3.0', 'spec_version': '2.0'},
        'method': 'POST',
        'path': '/api/v1/subagents/internal',
        'query_string': b'',
        'headers': Headers({}).raw,
        'client': ('', 0),
        'server': ('127.0.0.1', 80),
        'scheme': 'http',
        'app': source.app,
    }
    request = Request(scope)
    auth = await Auths.get_auth_by_id(user_id)
    if auth is None or not auth.active:
        raise ValueError('Subagent owner is no longer active')
    token = create_token(
        data={'id': user_id, 'typ': 'subagent', 'session_stamp': auth.session_stamp},
        expires_delta=timedelta(hours=1),
    )
    request.state.token = HTTPAuthorizationCredentials(scheme='Bearer', credentials=token)
    request.state.enable_api_keys = False
    if internal:
        request.state.internal = True
    return request


async def queue_user_message(
    request: Request, chat_id: str, user: UserModel, user_message: dict, parent_id: str
) -> bool:
    """Queue a message at the end of the chat, which may have moved on since the browser loaded it. It is answered
    after the running reply there, with the messages already queued."""
    if not user_message.get('id'):
        return False
    async with _parent_locks.setdefault(chat_id, asyncio.Lock()):
        async with Chats._chat_transaction(chat_id) as (session, chat):
            if not chat or chat.user_id != user.id:
                return False
            messages = await ChatMessages.get_messages_map_by_chat_id(chat_id, db=session) or {}
            last_id = Chats._last_descendant_id(messages, parent_id)
            if (messages.get(last_id) or {}).get('role') == 'assistant':
                parent_id = user_message['parentId'] = last_id
            reply = messages.get(parent_id)
            # Checked under the lock the reply's own cleanup takes, so the message can't be left unanswered.
            if not reply or not (
                await ChatMessages.has_queued_message(chat_id, parent_id)
                or (reply.get('done') is False and await has_active_tasks(request.app.state.redis, chat_id))
            ):
                return False
            message = {
                'id': user_message['id'],
                'parentId': parent_id,
                'childrenIds': [],
                'role': 'user',
                'content': user_message.get('content', ''),
                **({'files': user_message['files']} if user_message.get('files') else {}),
                'model': reply.get('model'),
                'user_id': user.id,
                'user': {'id': user.id, 'name': user.name},
                'meta': {'status': 'pending'},
                'timestamp': int(time.time()),
            }
            reply.setdefault('childrenIds', []).append(message['id'])
            chat.updated_at = int(time.time())
            await ChatMessages.upsert_message(message['id'], chat_id, user.id, message, db=session)
            await ChatMessages.upsert_message(
                parent_id, chat_id, reply.get('user_id') or chat.user_id, reply, db=session
            )
    return True


def is_read_while_working(meta: dict) -> bool:
    return meta.get('internal') is not True or meta.get('type') == 'message'


async def get_queued_messages(chat_id: str, user_id: str, reply_id: str) -> list[dict]:
    """The messages added under a running reply for it to read, oldest first."""
    if not await ChatMessages.has_queued_message(chat_id, reply_id):
        return []
    chat = await Chats.get_chat_by_id(chat_id)
    if not chat or chat.user_id != user_id:
        return []
    messages = ((chat.chat or {}).get('history') or {}).get('messages') or {}
    queued = [
        message
        for message in messages.values()
        if message.get('role') == 'user'
        and message.get('parentId') == reply_id
        and (message.get('meta') or {}).get('status') == 'pending'
        and is_read_while_working(message['meta'])
    ]
    # What the user wrote stays apart from what another chat sent.
    return [message for message in queued if message['meta'].get('type') == queued[0]['meta'].get('type')]


async def has_upcoming_reply(request: Request, user_id: str, chat_id: str, message_id: str) -> bool:
    """Whether this reply is followed by another without the user writing: a sub-agent has yet to report, or a
    message is waiting."""
    # A sub-agent's task lasts until its report is added, so checking the tasks first can't miss one in between.
    # Replies after its report run as other tasks.
    for child in await Chats.get_children_by_parent_id(chat_id, user_id):
        meta = child.meta or {}
        if meta.get('type') == 'subagent' and (
            child.id in _child_waiters  # fork: a continued sub-agent's run has its own task id
            or meta.get('delegation_id') in await list_task_ids_by_item_id(request.app.state.redis, child.id)
        ):
            return True
    return bool(await ChatMessages.get_pending_message_metas(chat_id, message_id))


async def insert_queued_turn(
    chat_id: str, user: UserModel, reply_id: str, queued: list[dict], assistant_meta: dict
) -> dict | None:
    """Replace queued messages the running agent has been given with one message, and start the reply after it."""
    queued_ids = {message['id'] for message in queued}
    async with _parent_locks.setdefault(chat_id, asyncio.Lock()):
        async with Chats._chat_transaction(chat_id) as (session, chat):
            messages = await ChatMessages.get_messages_map_by_chat_id(chat_id, db=session) or {}
            reply = messages.get(reply_id)
            if not reply:
                return None
            for message_id in queued_ids:
                messages.pop(message_id, None)
            now = int(time.time())
            user_message = {
                'id': str(uuid4()),
                'parentId': reply_id,
                'role': 'user',
                'content': '\n\n'.join(message.get('content', '') for message in queued),
                'model': reply.get('model'),
                'user_id': user.id,
                'user': {'id': user.id, 'name': user.name},
                'meta': {key: value for key, value in (queued[0].get('meta') or {}).items() if key != 'status'},
                'timestamp': now,
            }
            assistant_message = {
                **{key: reply[key] for key in ('model', 'modelName', 'modelIdx', 'user_id') if key in reply},
                'id': str(uuid4()),
                'parentId': user_message['id'],
                'childrenIds': [],
                'role': 'assistant',
                'content': '',
                'done': False,
                'meta': assistant_meta,
                'timestamp': now,
            }
            user_message['childrenIds'] = [assistant_message['id']]
            reply['childrenIds'] = [
                *(child_id for child_id in reply.get('childrenIds', []) if child_id not in queued_ids),
                user_message['id'],
            ]
            chat.current_message_id = assistant_message['id']
            chat.updated_at = now
            await ChatMessages.delete_message_ids_by_chat_id(chat_id, queued_ids, db=session)
            await ChatMessages.upsert_message(reply_id, chat_id, user.id, reply, db=session)
            for message in (user_message, assistant_message):
                await ChatMessages.upsert_message(message['id'], chat_id, user.id, message, db=session)
    return {
        'user_message': user_message,
        'assistant_message': assistant_message,
        'children_ids': reply['childrenIds'],
    }


def get_pending_run(metadata: dict, model_id: str | None = None) -> dict:
    """The settings a turn started for pending messages takes from the turn before it."""
    return {
        'model_id': metadata.get('model_id') or model_id,
        'session_id': metadata.get('session_id'),
        'tool_ids': metadata.get('tool_ids') or [],
        'skill_ids': metadata.get('skill_ids') or [],
        'chat_context': metadata.get('chat_context'),
        'filter_ids': metadata.get('filter_ids') or [],
        'machine_id': metadata.get('machine_id'),
        'features': metadata.get('features') or {},
        'variables': metadata.get('variables') or {},
        # fork (msg-between-steps): a turn that goes on with the work keeps its files and folder
        'files': copy.deepcopy(metadata.get('files') or []),
        'folder_id': metadata.get('folder_id'),
    }


async def process_pending_internal_messages(
    source_request: Request,
    parent_chat_id: str,
    user_id: str,
    run: dict,
    reply_id: str | None = None,
    chat_messages_only: bool = False,
) -> None:
    """Answer pending messages once the chat is idle. With reply_id, answer only the messages queued under that
    reply as soon as it is saved, without waiting for its follow-ups, title and other background work.
    fork (msg-between-steps): chat_messages_only = the reply stopped early for a message from another chat: answer
    only those now; everything else waiting under it moves under the new reply and is answered after that one."""
    lock = _parent_locks.setdefault(parent_chat_id, asyncio.Lock())
    if reply_id is None:
        while await has_active_tasks(source_request.app.state.redis, parent_chat_id):
            await asyncio.sleep(0.25)
    else:
        # The turn started below asks whether its parent reply is still running, without taking this lock.
        reply = await Chats.get_message_by_id_and_message_id(parent_chat_id, reply_id)
        if not reply or reply.get('done') is not True:
            return

    async with lock:
        if reply_id is None and await has_active_tasks(source_request.app.state.redis, parent_chat_id):
            return

        user = await Users.get_user_by_id(user_id)
        if not user or user.role not in VERIFIED_USER_ROLES:
            return

        async with Chats._chat_transaction(parent_chat_id) as (session, chat):
            if not chat or chat.user_id != user_id:
                return

            messages = await ChatMessages.get_messages_map_by_chat_id(parent_chat_id, db=session) or {}
            pending = [
                message
                for message in messages.values()
                for meta in [message.get('meta') or {}]
                if message.get('role') == 'user'
                and not message.get('childrenIds')
                and (
                    (
                        meta.get('internal') is True
                        and meta.get('type') in ('subagent', 'message')
                        and meta.get('status') in (None, 'pending')
                    )
                    or (meta.get('internal') is True and meta.get('type') == 'timer')
                    # The user's own message, held while its reply was running.
                    or (meta.get('internal') is not True and meta.get('status') == 'pending')
                )
            ]
            if reply_id is not None:
                pending = [
                    message
                    for message in pending
                    if message.get('parentId') == reply_id and is_read_while_working(message.get('meta') or {})
                ]
            waiting = pending
            if chat_messages_only:
                pending = [
                    message
                    for message in pending
                    for meta in [message.get('meta') or {}]
                    if meta.get('internal') is True and meta.get('type') == 'message'
                ]
            if not pending:
                return

            first = pending[0]
            first_meta = first.get('meta') or {}
            kind = first_meta['type'] if first_meta.get('internal') is True else 'queued'
            parent_id = first.get('parentId')
            if kind == 'timer' and first_meta.get('timer_id'):
                timer = await Chats.get_chat_by_id(first_meta['timer_id'])
                timer_run = ((timer.meta or {}).get('run') if timer else None) or {}
                if timer_run:
                    run = {**run, **timer_run, 'chat_context': timer_run.get('chat_context')}
            model_id = first.get('model') or run['model_id']
            if kind == 'timer':
                batch = [first]
            elif kind == 'queued':
                batch = [
                    message
                    for message in pending
                    if message.get('parentId') == parent_id and (message.get('meta') or {}).get('internal') is not True
                ]
            else:
                batch = [
                    message
                    for message in pending
                    for meta in [message.get('meta') or {}]
                    if message.get('parentId') == parent_id
                    and (message.get('model') or model_id) == model_id
                    and (
                        meta.get('internal') is True
                        and meta.get('type') == kind
                        and meta.get('status') in (None, 'pending')
                    )
                ]
            combined_content = '\n\n'.join(message.get('content', '') for message in batch if message.get('content'))
            if kind == 'timer':
                timer_ids = [
                    message['meta']['timer_id'] for message in batch if (message.get('meta') or {}).get('timer_id')
                ]
                combined_meta = {'internal': True, 'type': 'timer'}
                if len(timer_ids) == 1:
                    combined_meta['timer_id'] = timer_ids[0]
                elif timer_ids:
                    combined_meta['timer_ids'] = timer_ids
            elif kind == 'queued':
                # The user's own words, answered as an ordinary message.
                combined_meta = {}
            else:
                delegation_ids = [
                    message['meta']['delegation_id']
                    for message in batch
                    if (message.get('meta') or {}).get('delegation_id')
                ]
                subagent_chat_ids = [
                    message['meta']['subagent_chat_id']
                    for message in batch
                    if (message.get('meta') or {}).get('subagent_chat_id')
                ]
                combined_meta = {'internal': True, 'type': kind}
                if len(delegation_ids) == 1:
                    combined_meta['delegation_id'] = delegation_ids[0]
                elif delegation_ids:
                    combined_meta['delegation_ids'] = delegation_ids
                if len(subagent_chat_ids) == 1:
                    combined_meta['subagent_chat_id'] = subagent_chat_ids[0]
                elif subagent_chat_ids:
                    combined_meta['subagent_chat_ids'] = subagent_chat_ids

            reuse_message = len(batch) == 1 and (first.get('meta') or {}).get('status') != 'pending'
            user_message_id = first['id'] if reuse_message else str(uuid4())
            removed_ids = set()
            if not reuse_message:
                removed_ids = {message['id'] for message in batch}
                for message_id in removed_ids:
                    messages.pop(message_id, None)
            if parent_id and parent_id in messages:
                messages[parent_id]['childrenIds'] = [
                    child_id
                    for child_id in messages[parent_id].get('childrenIds', [])
                    if child_id != user_message_id and child_id not in removed_ids
                ]
            # The chat may have gone on since the message was added.
            current = messages.get(chat.current_message_id) or {}
            if current.get('role') == 'assistant' and any(
                message.get('id') == parent_id for message in get_message_list(messages, current['id'])
            ):
                parent_id = current['id']

            assistant_message_id = str(uuid4())
            message_list = get_message_list(messages, parent_id)
            user_message = {
                'id': user_message_id,
                'parentId': parent_id,
                'childrenIds': [assistant_message_id],
                'role': 'user',
                'content': combined_content,
                'model': model_id,
                'meta': combined_meta,
                'timestamp': int(time.time()),
            }
            if kind == 'queued':
                user_message.update(user_id=user.id, user={'id': user.id, 'name': user.name})
                held_files = [file for message in batch for file in message.get('files') or []]
                if held_files:
                    user_message['files'] = held_files
                # The files the browser sends with a follow-up.
                branch_file_ids = {file.get('id') for message in message_list for file in message.get('files') or []}
                chat_files = [
                    file
                    for file in (chat.chat or {}).get('files') or []
                    if file.get('id') in branch_file_ids and file not in held_files
                ]
                run = {**run, 'files': chat_files}
            assistant_message = {
                'id': assistant_message_id,
                'parentId': user_message_id,
                'childrenIds': [],
                'role': 'assistant',
                'content': '',
                'done': False,
                'model': model_id,
                'timestamp': int(time.time()),
            }
            # fork (msg-between-steps): what still waits under the stopped reply waits under the new one, so the
            # end of that reply answers it (as it would have been at the end of the stopped one)
            moved_ids = []
            if chat_messages_only:
                batch_ids = {message['id'] for message in batch}
                old_parent = first.get('parentId')
                moved_ids = [
                    message['id']
                    for message in waiting
                    if message['id'] not in batch_ids
                    and message.get('parentId') == old_parent
                    and message['id'] in messages
                ]
                for message_id in moved_ids:
                    messages[message_id]['parentId'] = assistant_message_id
                    assistant_message['childrenIds'].append(message_id)
                if moved_ids and old_parent in messages:
                    messages[old_parent]['childrenIds'] = [
                        child_id
                        for child_id in messages[old_parent].get('childrenIds', [])
                        if child_id not in set(moved_ids)
                    ]

            if parent_id and parent_id in messages:
                parent_children = [
                    child_id for child_id in messages[parent_id].get('childrenIds', []) if child_id != user_message_id
                ]
                parent_children.append(user_message_id)
                messages[parent_id]['childrenIds'] = parent_children
            messages[user_message_id] = {**messages.get(user_message_id, {}), **user_message}
            messages[assistant_message_id] = assistant_message
            chat.current_message_id = assistant_message_id
            chat.updated_at = int(time.time())

            if removed_ids:
                await ChatMessages.delete_message_ids_by_chat_id(parent_chat_id, removed_ids, db=session)
            for message_id in dict.fromkeys(
                (first.get('parentId'), parent_id, user_message_id, assistant_message_id, *moved_ids)
            ):
                if message_id in messages:
                    await ChatMessages.upsert_message(
                        message_id, parent_chat_id, user_id, messages[message_id], db=session
                    )

        from open_webui.socket.main import sio

        await sio.emit(
            'events',
            {
                'chat_id': parent_chat_id,
                'message_id': assistant_message_id,
                'data': {'type': 'chat:reload'},
            },
            room=f'user:{user.id}',
        )

        chat_context = copy.deepcopy(run.get('chat_context') or {})
        # Runs saved before chat_context was introduced only have the assembled prompt.
        if run.get('chat_context') is None and run.get('system_prompt'):
            chat_context['messages'] = [
                {
                    'role': 'system',
                    'content': strip_tool_approval_prompt(strip_deferred_tools_manifest(run['system_prompt'])),
                }
            ]
        form_data = {
            'model': model_id,
            'params': chat_context.get('params') or {},
            'messages': [
                *chat_context.get('messages', []),
                *message_list,
                {'role': 'user', 'content': combined_content},
            ],
            'stream': True,
            'chat_id': parent_chat_id,
            'id': assistant_message_id,
            'parent_id': parent_id,
            'user_message': user_message,
            'session_id': run.get('session_id') or f'{kind}-result:{parent_chat_id}',
            'background_tasks': {},
            'tool_ids': run.get('tool_ids') or [],
            'skill_ids': run.get('skill_ids') or [],
            'filter_ids': run.get('filter_ids') or [],
            'features': run.get('features') or {},
            'files': [
                *(run.get('files') or []),
                # Documents attached to held messages; their images reach the model with the message itself.
                *[
                    file
                    for file in user_message.get('files') or []
                    if file.get('type') in ('doc', 'text', 'note', 'chat', 'collection', 'folder')
                    or (file.get('type') == 'file' and not is_raster_image_content_type(file.get('content_type')))
                ],
            ],
            'variables': run.get('variables') or {},
            'chat_variables': chat_context.get('chat_variables'),
        }
        if run.get('folder_id'):
            form_data['folder_id'] = run['folder_id']  # fork (msg-between-steps)
        if machine_id_of(run):
            form_data['machine_id'] = machine_id_of(run)

        request = await _build_request(source_request, user.id, internal=False)
        request.state.chat_context = chat_context
        if kind != 'queued':
            # fork (mixed sub-agents): nobody typed this turn (reports, messages, timers): it never switches the local
            # model; it waits until its model is back or the GPU is free (model manager 0.29.0, X-Model-Swap: wait)
            request.state.model_swap = 'wait'
        await source_request.app.state.CHAT_COMPLETION_HANDLER(request, form_data, user=user)


async def _drop_waiting(chat_id: str, user_id: str) -> bool:
    """fork (stop the whole tree): the sub-agent reports and messages still waiting in a chat (not yet answered) are
    removed, so nothing answers them after the Stop: not the stopped reply's end, not a sub-agent's queued follow-up.
    The owner's own queued messages and timers stay. True when something was removed (open pages then reload it)."""
    async with _parent_locks.setdefault(chat_id, asyncio.Lock()):
        async with Chats._chat_transaction(chat_id) as (session, chat):
            if not chat or chat.user_id != user_id:
                return False
            messages = await ChatMessages.get_messages_map_by_chat_id(chat_id, db=session) or {}
            waiting = [
                message_id
                for message_id, message in messages.items()
                for meta in [message.get('meta') or {}]
                if message.get('role') == 'user'
                and not message.get('childrenIds')
                and meta.get('internal') is True
                and meta.get('type') in ('subagent', 'message')
                and meta.get('status') in (None, 'pending')
            ]
            if waiting:
                for parent_id in {messages[message_id].get('parentId') for message_id in waiting}:
                    parent = messages.get(parent_id)
                    if parent is not None:
                        parent['childrenIds'] = [c for c in parent.get('childrenIds', []) if c not in waiting]
                        await ChatMessages.upsert_message(parent_id, chat_id, user_id, parent, db=session)
                await ChatMessages.delete_message_ids_by_chat_id(chat_id, set(waiting), db=session)
                current = chat.current_message_id
                while current in waiting:  # (the chat's current message was one of them: its nearest survivor)
                    current = messages[current].get('parentId')
                if current != chat.current_message_id:
                    chat.current_message_id = current
            return bool(waiting)


async def _reload_pages(chat_ids, user_id: str) -> None:
    """Open pages of these chats load them again: a page still holding a dropped message would save it back."""
    try:
        from open_webui.socket.main import sio

        for chat_id in chat_ids:
            await sio.emit('events', {'chat_id': chat_id, 'data': {'type': 'chat:reload'}}, room=f'user:{user_id}')
    except Exception:
        log.exception('Failed to tell open pages to reload')


async def _wait_ending(redis, ending: dict, timeout: float = 10.0) -> None:
    """Wait (bounded) for tasks another Stop was already ending ({chat: task ids}; stop_task found them gone from its
    list while they still clean up): their reports must still meet this Stop's mark."""
    loop = asyncio.get_running_loop()
    end = loop.time() + timeout
    while ending and loop.time() < end:
        for chat_id in list(ending):
            if not set(ending[chat_id]) & set(await list_task_ids_by_item_id(redis, chat_id)):
                ending.pop(chat_id)
        if ending:
            await asyncio.sleep(0.1)


async def stop_subagent(chat_id: str, user_id: str, stop_own):
    """fork (audit r2): a sub-agent's own Stop (its thread card, the status list). Its waiting follow-ups and
    messages are dropped and no follow-up joins it any more, else the stopped reply's end answered them and the
    sub-agent ran on with no slot and no report. Its own sub-agents keep running, as before."""
    async with _follow_lock(chat_id):
        _child_waiters.pop(chat_id, None)
    try:
        if await _drop_waiting(chat_id, user_id):
            await _reload_pages([chat_id], user_id)
    except Exception:
        log.exception('Failed to drop the waiting messages of chat %s', chat_id)
    return await stop_own()


async def stop_tree(redis, chat_id: str, user_id: str, stop_own):
    """fork (stop the whole tree): the Stop button in a chat. Its waiting reports are dropped, its own tasks stop
    (stop_own(), as before: the owner's queued messages still go), then every sub-agent below it (each runs as a task
    of its own chat, so stopping the chat alone left them running): their waiting follow-ups dropped, no follow-up can
    join them, and all are stopped at once. Their reports, while this runs, are dropped. Returns stop_own()'s result."""
    from open_webui.tasks import stop_task

    marked = [chat_id]
    _tree_stops[chat_id] = _tree_stops.get(chat_id, 0) + 1
    try:
        async with _follow_lock(chat_id):  # (a sub-agent's own Stop: a joining follow-up lands first, none joins after)
            _child_waiters.pop(chat_id, None)
        try:
            if await _drop_waiting(chat_id, user_id):
                await _reload_pages([chat_id], user_id)  # before anything ends: an open page must not save it back
        except Exception:
            log.exception('Failed to drop the waiting messages of chat %s', chat_id)
        result = await stop_own()
        task_ids, todo, seen = [], [(chat_id, 0)], {chat_id}
        while todo:
            parent, depth = todo.pop(0)
            try:
                children = await Chats.get_children_by_parent_id(parent, user_id)
            except Exception:
                log.exception('Failed to list the sub-agents of chat %s', parent)
                continue
            for child in children:
                child_id = child[0]
                if child_id in seen:
                    continue
                seen.add(child_id)
                marked.append(child_id)  # every sub-agent chat below: a report sent to one is dropped too
                _tree_stops[child_id] = _tree_stops.get(child_id, 0) + 1
                ids = await list_task_ids_by_item_id(redis, child_id)
                if ids:
                    async with _follow_lock(child_id):  # a joining follow-up lands first (then dropped); none joins after
                        _child_waiters.pop(child_id, None)
                    try:
                        if await _drop_waiting(child_id, user_id):
                            await _reload_pages([child_id], user_id)
                    except Exception:
                        log.exception('Failed to drop the waiting messages of chat %s', child_id)
                    task_ids += [(child_id, task_id) for task_id in ids]
                if depth < 4:
                    todo.append((child_id, depth + 1))

        ending: dict[str, list[str]] = {}

        async def stop(child_id: str, task_id: str) -> None:
            try:
                stopped = await stop_task(redis, task_id)
                if stopped and stopped.get('status') is False:  # another Stop is already ending it
                    ending.setdefault(child_id, []).append(task_id)
            except asyncio.CancelledError:
                raise
            except Exception:  # one that fails to stop cleanly keeps no other running
                log.exception('Failed to stop sub-agent task %s', task_id)

        # a fresh list just before the cancel: a reply a sub-agent started during the walk (under its chat lock) too
        task_ids += [(child, task_id) for child in marked[1:] for task_id in await list_task_ids_by_item_id(redis, child)]
        await asyncio.gather(*(stop(child_id, task_id) for child_id, task_id in dict.fromkeys(task_ids)))
        await _wait_ending(redis, ending)
        return result
    finally:
        for stopped in marked:
            left = _tree_stops.get(stopped, 0) - 1
            if left > 0:
                _tree_stops[stopped] = left
            else:
                _tree_stops.pop(stopped, None)


async def insert_internal_message(
    request: Request, user: UserModel, chat_id: str, parent_id: str | None, content: str, meta: dict, run: dict
) -> str | None:
    """Add a message the user did not write after the chat's latest reply, and answer it once the chat is idle.
    fork: returns the reply it was added under."""
    message = {
        'id': str(uuid4()),
        'parentId': parent_id,
        'childrenIds': [],
        'role': 'user',
        'content': content,
        'model': run['model_id'],
        'meta': {'internal': True, **meta},
        'timestamp': int(time.time()),
    }
    async with _parent_locks.setdefault(chat_id, asyncio.Lock()):
        async with Chats._chat_transaction(chat_id) as (session, chat):
            if not chat or chat.user_id != user.id:
                return None
            messages = await ChatMessages.get_messages_map_by_chat_id(chat_id, db=session) or {}
            parent = messages.get(parent_id)
            is_active = await has_active_tasks(request.app.state.redis, chat_id)
            replies = [
                reply
                for reply_id, reply in messages.items()
                if reply.get('role') == 'assistant'
                and (is_active or reply.get('done') is not False)
                and (parent is None or any(entry is parent for entry in get_message_list(messages, reply_id)))
            ]
            if replies:
                # fork: a same-second tie goes to the later reply on the branch
                message['parentId'] = max(
                    replies,
                    key=lambda reply: (reply.get('timestamp', 0), len(get_message_list(messages, reply['id']))),
                )['id']
            if is_active:
                message['meta']['status'] = 'pending'
            if message['parentId'] in messages:
                messages[message['parentId']].setdefault('childrenIds', []).append(message['id'])
                await ChatMessages.upsert_message(
                    message['parentId'], chat_id, user.id, messages[message['parentId']], db=session
                )
            chat.updated_at = int(time.time())
            await ChatMessages.upsert_message(message['id'], chat_id, user.id, message, db=session)

    if is_active:
        from open_webui.socket.main import sio

        await sio.emit(
            'events',
            {'chat_id': chat_id, 'message_id': message['id'], 'data': {'type': 'chat:reload'}},
            room=f'user:{user.id}',
        )
    if not await has_active_tasks(request.app.state.redis, chat_id):
        await process_pending_internal_messages(request, chat_id, user.id, run)
    return message['parentId']


async def chat_run_settings(request: Request, user: UserModel, chat) -> dict:
    """fork: the settings a new turn of another of the user's chats runs with (send_message and continuing a
    sub-agent): that chat's model, system prompt, tools and features, as its latest reply had them."""
    from open_webui.models.users import UserSettings
    from open_webui.utils.automations import _resolve_model_defaults
    from open_webui.utils.tool_approval import build_tool_approval_resume_payload

    settings = await build_tool_approval_resume_payload(chat.id, chat.current_message_id, chat=chat)
    defaults = await _resolve_model_defaults(request.app, settings['model'])
    ui = ((await Users.get_user_by_id(user.id)).settings or UserSettings()).ui or {}
    settings['params'] = {**(ui.get('params') or {}), **(chat.chat.get('params') or {})}
    return {
        **settings,
        **defaults,
        'model_id': settings['model'],
        'machine_id': machine_id_of(chat.chat) or defaults.get('machine_id'),
        'chat_context': {key: settings[key] for key in ('messages', 'params', 'chat_variables')},
    }


async def _other_tasks(request: Request, chat_id: str, own_task_id: str) -> bool:
    """fork: whether something besides this run works in the chat (a reply, or another run)."""
    return any(
        task_id != own_task_id for task_id in await list_task_ids_by_item_id(request.app.state.redis, chat_id)
    )


async def _wait_for_child(
    request: Request,
    user: UserModel,
    chat_id: str,
    reply_id: str,
    run: dict,
    own_task_id: str,
    *,
    automation: bool = False,
) -> dict | None:
    """Follow a sub-agent's chat to its newest finished reply: messages sent to it meanwhile are answered in a later
    reply, and the user's decision on a tool approval continues a paused one.
    fork: a follow-up that came in after its last reply is answered in this run too (started here when nothing else
    picks it up), and the chat stops counting as waited on in the same step that finds nothing left to answer."""
    first_reply_id = reply_id  # fork: a follow-up may wait under any reply of this run, from here to the newest
    dead_since = None  # fork (audit redesign): when the unfinished reply was first seen with nothing at work
    while True:
        child = await Chats.get_chat_by_id(chat_id)
        reply_id = child.current_message_id if child else reply_id
        message = await Chats.get_message_by_id_and_message_id(chat_id, reply_id)
        if message and message.get('done') is False:
            paused = has_pending_tool_approval(message.get('output'))
            # An automation has no one to approve a paused tool call.
            if automation and paused:
                return message
            if paused or await _other_tasks(request, chat_id, own_task_id):
                dead_since = None
            elif dead_since is None:
                dead_since = time.monotonic()
            elif time.monotonic() - dead_since >= _DEAD_REPLY_SECONDS:
                # a dead reply: marked stopped, so what waits under it is answered below like after any reply
                log.warning('Sub-agent chat %s: reply %s never finished; marked interrupted', chat_id, reply_id)
                await Chats.upsert_message_to_chat_by_id_and_message_id(
                    chat_id, reply_id, {'done': True, 'error': {'content': 'Interrupted: this reply never finished.'}}
                )
                dead_since = None
                continue
            await asyncio.sleep(1)
            continue
        async with _follow_lock(chat_id):
            waiting_under = None
            if message and message.get('done') is True:
                messages = await Chats.get_messages_map_by_chat_id(chat_id) or {}
                branch = [entry.get('id') for entry in get_message_list(messages, reply_id)]
                start = branch.index(first_reply_id) if first_reply_id in branch else len(branch) - 1
                run_replies = {
                    entry_id
                    for entry_id in branch[start:]
                    if (messages.get(entry_id) or {}).get('role') == 'assistant'
                    and (messages.get(entry_id) or {}).get('done') is True
                }
                waiting_under = next(
                    (
                        entry.get('parentId')
                        for entry in messages.values()
                        if entry.get('role') == 'user'
                        and entry.get('parentId') in run_replies
                        and not entry.get('childrenIds')
                        and (entry.get('meta') or {}).get('status') == 'pending'
                        and is_read_while_working(entry.get('meta') or {})
                    ),
                    None,
                )
            # The reply that just ended may have taken a follow-up and started the next one meanwhile.
            latest = await Chats.get_chat_by_id(chat_id)
            moved = latest is not None and latest.current_message_id != reply_id
            if waiting_under is None and not moved:
                if _child_waiters.get(chat_id) == own_task_id:
                    _child_waiters.pop(chat_id)
                return message
        # The reply that ended answers it itself while its task still runs.
        if waiting_under is not None and not await _other_tasks(request, chat_id, own_task_id):
            await process_pending_internal_messages(request, chat_id, user.id, run, reply_id=waiting_under)
        await asyncio.sleep(1)


def _reply_result(message: dict | None, max_output: int | None) -> dict:
    """What a sub-agent's reply reports: its text, and whether it finished, failed or still waits."""
    if not message:
        return {
            'status': 'error',
            'summary': '',
            'error': 'Sub-agent chat or completion message no longer exists.',
        }

    summary = message.get('content') or ''
    if isinstance(summary, list):
        summary = ''.join(
            str(item.get('text', '')) for item in summary if isinstance(item, dict) and item.get('type') == 'text'
        )
    if not summary:
        summary = ''.join(
            str(part.get('text', ''))
            for item in message.get('output') or []
            if item.get('type') == 'message'
            for part in item.get('content') or []
            if part.get('type') == 'output_text'
        )
    if max_output is not None and len(summary) > max_output:
        summary = f'{summary[:max_output]}\n\n[output truncated]'
    error = message.get('error')
    if isinstance(error, dict):
        error = error.get('content') or 'Sub-agent failed.'
    # Still paused: an automation has no one to approve it.
    pending = next(
        (item for item in message.get('output') or [] if item.get('status') == 'pending'),
        None,
    )
    if not error and pending and message.get('done') is False:
        return {
            'status': 'waiting',
            'summary': summary,
            'error': f'Sub-agent has not finished. It is waiting for the user to approve {pending.get("name")}',
        }
    return {
        'status': 'error' if error else 'completed',
        'summary': summary or ('Sub-agent produced no output.' if not error else ''),
        'error': error,
    }


def _report_text(
    delegation_id: str, title: str, task: str, context: str, chat_id: str, result: dict, duration: str
) -> str:
    """The report that starts the lead's next reply (the UI's SubagentResultRow reads this header)."""
    lines = [
        f'[ASYNC SUBAGENT COMPLETE - {delegation_id}]',
        (
            'A background subagent you dispatched earlier has finished. '
            'If other sub-agents are still running, reply with one line. '
            'Otherwise answer in full using every report.'
        ),
        '',
        f'Title: {title}',
        f'Original task: {task}',
    ]
    if context:
        lines.append(f'Context provided: {context}')
    lines.extend(
        [
            f'Subagent chat: {chat_id}',
            f'Status: {result.get("status", "completed")}   Duration: {duration}',
            '--- RESULT ---',
        ]
    )
    if result.get('status') == 'completed':
        lines.append(result.get('summary') or 'Subagent completed without a final summary.')
    elif result.get('status') == 'interrupted':
        lines.append('The subagent was interrupted before completing.')
        if result.get('summary'):
            lines.extend(['Partial output:', result['summary']])
    else:
        detail = f' {result.get("error")}' if result.get('error') else ''
        lines.append(f'The subagent did not complete successfully.{detail}')
        if result.get('summary'):
            lines.extend(['Partial output:', result['summary']])
        if 'never switch' in str(result.get('error') or ''):
            # fork (mixed sub-agents): stopped because the owner put another model on the GPU; its work is kept
            lines.append(
                f'Its model was replaced on the GPU, so it stopped. Its work so far is kept: continue it with '
                f'delegate_task(subagent_id="{chat_id}", ...) once its model is loaded again, or tell the owner.'
            )
    return '\n'.join(lines)


async def _lead_run(request: Request, metadata: dict, user_id: str, parent_chat_id: str, background: bool) -> dict:
    """The settings the lead's own turns run with (its sub-agents start from them; reports wake it with them)."""
    features = copy.deepcopy(metadata.get('features') or {})
    if (
        background
        and features.get('code_interpreter')
        and await Config.get('code_interpreter.engine', 'pyodide') != 'jupyter'
    ):
        features.pop('code_interpreter')
    folder_id = await Chats.get_chat_folder_id(parent_chat_id, user_id) or metadata.get('folder_id')
    return {
        'model_id': metadata.get('model_id') or (metadata.get('model') or {}).get('id'),
        'session_id': metadata.get('session_id'),
        'tool_ids': copy.deepcopy(metadata.get('tool_ids') or []),
        'skill_ids': copy.deepcopy(metadata.get('skill_ids') or []),
        'chat_context': copy.deepcopy(metadata.get('chat_context') or {}),
        'filter_ids': copy.deepcopy(metadata.get('filter_ids') or []),
        'machine_id': metadata.get('machine_id'),
        'features': features,
        'files': copy.deepcopy(metadata.get('files') or []),
        'variables': copy.deepcopy(metadata.get('variables') or {}),
        'folder_id': folder_id,
    }


# fork (audit redesign): a reply still unfinished with nothing at work in its chat for this long is dead (the stack
# stopped mid-turn, a crash, a Stop at an unlucky moment); a live reply's task registers within moments.
_DEAD_REPLY_SECONDS = 30


async def _emit_idle(user_id: str, chat_id: str, message_id: str | None = None) -> None:
    """fork: tell open pages a chat stopped working (sidebar, its page), when the task that ends is not the reply."""
    try:
        from open_webui.socket.main import sio

        event = {'chat_id': chat_id, 'data': {'type': 'chat:active', 'data': {'active': False}}}
        if message_id:
            event['message_id'] = message_id
        await sio.emit('events', event, room=f'user:{user_id}')
    except Exception:
        pass


def _end_run_when_done(task: asyncio.Task, request: Request, user_id: str, chat_id: str, run_id: str, get_run) -> None:
    """fork (audit redesign): the one place a sub-agent run's end is handled, once it fully ended (its report too). It
    leaves its chat's tasks; with nothing else at work there it says the chat is idle and, when it completed and no
    whole-tree Stop is under way, answers what was sent to the chat meanwhile. Leaving and asking have no await between
    them without Redis (as a reply's own end in main.py), so whichever ends last says it."""

    def done(finished: asyncio.Task) -> None:
        result = finished.result() if not finished.cancelled() and finished.exception() is None else None
        # only a run that completed answers more: not a stopped, failed or waiting one
        answer = isinstance(result, dict) and result.get('status') == 'completed' and chat_id not in _tree_stops
        asyncio.ensure_future(_end_run(request, user_id, chat_id, run_id, get_run() if answer else None))

    task.add_done_callback(done)


async def _end_run(request: Request, user_id: str, chat_id: str, run_id: str, run: dict | None) -> None:
    try:
        chat = await Chats.get_chat_by_id(chat_id)
        await cleanup_task(request.app.state.redis, run_id, chat_id)
        if await has_active_tasks(request.app.state.redis, chat_id):
            return  # what still works there ends later and says it
        await _emit_idle(user_id, chat_id, chat.current_message_id if chat else None)
        if run is not None:
            await process_pending_internal_messages(request, chat_id, user_id, run)
    except Exception:
        log.exception('Failed to end sub-agent run %s of chat %s', run_id, chat_id)


def _release_on_end(task: asyncio.Task, chat_id: str, run_id: str, started: dict, follow_up: bool) -> None:
    """fork: a run stopped before its first step never runs its own cleanup: give its waiter entry back (else a
    later follow-up would join a run that is gone) and, for a follow-up run, let its card know it was stopped."""

    def done(_task: asyncio.Task) -> None:
        if _child_waiters.get(chat_id) == run_id:
            _child_waiters.pop(chat_id)
        if follow_up and not started.get('yes') and _task.cancelled():
            asyncio.ensure_future(_set_run_outcome(chat_id, run_id, {'state': 'stopped'}))

    task.add_done_callback(done)


async def _set_run_outcome(chat_id: str, run_id: str, outcome: dict) -> None:
    """fork: a follow-up run that ended before its turn began leaves no message: the chat's meta keeps its outcome
    for its thread card (stopped or failed instead of 'still to come')."""
    try:
        async with Chats._chat_transaction(chat_id) as (session, chat):
            if chat:
                meta = dict(chat.meta or {})
                meta['runs'] = {**(meta.get('runs') or {}), run_id: outcome}
                chat.meta = meta
    except Exception:  # the report to the lead still goes out
        pass


async def _current_reply_id(chat_id: str, fallback: str) -> str:
    child = await Chats.get_chat_by_id(chat_id)
    return (child.current_message_id if child else None) or fallback


def _int_limit(value) -> int | None:
    """An admin limit: None = none set; -1 = no limit; else at least 1."""
    value = int(value) if value else None
    if value == -1:
        return None
    return max(1, value) if value is not None else None


async def mixed_policy_for_continue(
    request: Request, user: UserModel, metadata: dict, lead_run: dict, run: dict, child_meta: dict
) -> str | None:
    """fork (mixed sub-agents): None when this sub-agent may be continued by this lead now, else the reason."""
    from open_webui.utils.subagent_mixed import (
        base_id,
        check_local_model,
        is_ablated,
        is_cloud_lead_id,
    )

    models = request.app.state.MODELS
    model_id = run.get('model_id') or ''
    lead_id = lead_run.get('model_id') or ''
    if is_cloud_lead_id(models, model_id):
        return 'Error: sub-agents never run on cloud models; start a new sub-agent on a local model instead.'
    if is_cloud_lead_id(models, lead_id):
        if child_meta.get('cloud_lead') is not True:
            return (
                'Error: this sub-agent was started by a local lead (without the rules for a cloud lead), so a cloud '
                'lead cannot continue it. Start a new sub-agent instead.'
            )
        lead_model = models.get(lead_id) or metadata.get('model') or {}  # r2 Gemini #1
        offered = [m['id'] for m in await get_subagent_models(request, user, lead_model)]
        if model_id not in offered:
            return (
                f'Error: {model_id} is no longer available to cloud leads. '
                f'Available models: {", ".join(offered) or "none"}. Start a new sub-agent on one of them.'
            )
        if is_ablated(None, (run.get('chat_context') or {}).get('params')):
            return 'Error: this sub-agent chat is set to an ablated model; a cloud lead cannot continue it.'
    elif base_id(models, model_id) != base_id(models, lead_id):
        return (
            f'Error: this sub-agent runs on {model_id}, another model than this chat\'s ({lead_id}); a sub-agent '
            'never switches the local model. Start a new sub-agent instead.'
        )
    return await check_local_model(request, model_id)


async def continue_subagent(
    subagent_id: str,
    task: str,
    context: str,
    *,
    title: str = '',
    request: Request,
    user_data: dict,
    metadata: dict,
    parent_chat_id: str,
    parent_message_id: str | None,
) -> str:
    """fork (opencode-style): give a sub-agent of this chat a follow-up in its own chat, with its own work and type.
    A sub-agent still at work reads it between its steps and its report answers it; an idle one starts a new run,
    which waits for a slot like a new sub-agent and reports like one."""
    task = (task or '').strip()
    if not task:
        return 'Error: task must not be empty.'
    if not is_saved_chat_id(parent_chat_id) or metadata.get('automation_id') or not user_data.get('id'):
        return 'Error: a sub-agent can only be continued from a saved chat.'
    user = UserModel(**user_data)
    child = await Chats.get_chat_by_id_and_user_id(str(subagent_id), user.id)
    meta = (child.meta or {}) if child else {}
    if not child or meta.get('type') != 'subagent' or meta.get('parent_chat_id') != parent_chat_id:
        return (
            f'Error: this chat has no sub-agent {subagent_id}. Use the subagent_chat_id a delegate_task result '
            'gave, or omit subagent_id to start a new sub-agent.'
        )
    child_id = child.id
    if await ChatMessages.get_chat_ids_with_pending_approval([child_id]):
        return 'Error: that sub-agent is waiting for the user to approve a tool call.'
    try:
        run = await chat_run_settings(request, user, child)
    except Exception as exc:
        return f'Error: the sub-agent cannot be continued: {getattr(exc, "detail", exc)}'
    model_id = run['model_id']
    lead_run = await _lead_run(request, metadata, user.id, parent_chat_id, True)
    # fork (mixed sub-agents, r1 Sol #2 / Gemini #3): the same rules as a new sub-agent, checked against the lead as it
    # is NOW (the chat's model may have changed since), before any path that runs or joins the sub-agent
    refused = await mixed_policy_for_continue(request, user, metadata, lead_run, run, meta)
    if refused:
        return refused
    # The tools, skills, filters, features and variables a new sub-agent of the lead gets now (its own replies do not
    # keep them); the chat keeps its system prompt, model and machine. Its type still limits the tools on every turn.
    for key in ('tool_ids', 'skill_ids', 'filter_ids', 'features', 'variables'):
        run[key] = copy.deepcopy(lead_run.get(key))
    run['files'] = []
    config = await Config.get_many('subagents.max_async', 'subagents.max_output')
    max_async = _int_limit(config.get('subagents.max_async'))
    max_output = config.get('subagents.max_output')
    max_output = int(max_output) if max_output else None
    title = ' '.join((title or '').split())[:60] or child.title
    content = f'Follow-up from the lead agent:\n{task}' + (f'\n\n## Context\n{context}' if context else '')

    started = {}

    async def run_continuation(continuation_id: str, queued: bool) -> dict:
        from open_webui.socket.main import sio

        started['yes'] = True
        started_at = time.time()
        cancelled = False
        reply_id = None
        try:
            async with _background_lock:
                _queued_chat_ids.add(child_id)
                _recent_dispatch.pop(continuation_id, None)
            if queued:
                try:
                    await sio.emit(
                        'events',
                        {'chat_id': parent_chat_id, 'data': {'type': 'chat:children'}},
                        room=f'user:{user.id}',
                    )
                except Exception:
                    pass
            await _take_slot(request, continuation_id, model_id, max_async)
            async with _background_lock:
                _queued_chat_ids.discard(child_id)
            started_at = time.time()
            # A reply the user started in its chat ends first.
            while await _other_tasks(request, child_id, continuation_id):
                await asyncio.sleep(1)
            current = await Chats.get_chat_by_id(child_id)
            reply_id = await insert_internal_message(
                request,
                user,
                child_id,
                current.current_message_id if current else None,
                content,
                {'type': 'message', 'delegation_id': continuation_id},  # the thread card of this run finds its turns
                run,
            )
            if not reply_id:
                raise RuntimeError('The sub-agent chat has no reply to continue.')
            # A message the user queued there first is answered first; the wait answers this one after it.
            await process_pending_internal_messages(request, child_id, user.id, run, reply_id=reply_id)
            message = await _wait_for_child(request, user, child_id, reply_id, run, continuation_id)
            result = _reply_result(message, max_output)
        except asyncio.CancelledError:
            result = {'status': 'interrupted', 'summary': '', 'error': 'cancelled'}
            cancelled = True
            if reply_id:  # stopped mid-turn: its reply shows it was stopped (as a first run's does)
                current_id = await _current_reply_id(child_id, reply_id)
                if current_id != reply_id:
                    await Chats.upsert_message_to_chat_by_id_and_message_id(
                        child_id, current_id, {'done': True, 'error': {'content': 'Sub-agent cancelled.'}}
                    )
            else:  # stopped while it waited for a slot
                await asyncio.shield(_set_run_outcome(child_id, continuation_id, {'state': 'stopped'}))
        except Exception as exc:
            result = {'status': 'error', 'summary': '', 'error': str(exc)}
            if not reply_id:
                await _set_run_outcome(child_id, continuation_id, {'state': 'failed', 'error': str(exc)})
        finally:
            await _leave_background(continuation_id, child_id)
            await _release_waiter(child_id, continuation_id)
            try:
                await sio.emit(
                    'events',
                    {'chat_id': parent_chat_id, 'data': {'type': 'chat:children'}},
                    room=f'user:{user.id}',
                )
            except Exception:
                pass

        if parent_chat_id in _tree_stops:  # fork (stop the whole tree): the owner stopped the work; nobody is told
            if cancelled:
                raise asyncio.CancelledError
            return result
        await insert_internal_message(
            request,
            user,
            parent_chat_id,
            parent_message_id,
            _report_text(
                continuation_id,
                title,
                f'(follow-up) {task}',
                context,
                child_id,
                result,
                f'{time.time() - started_at:.1f}s',
            ),
            {'type': 'subagent', 'delegation_id': continuation_id, 'subagent_chat_id': child_id},
            lead_run,
        )
        if cancelled:
            raise asyncio.CancelledError
        return result

    async with _follow_lock(child_id):
        if child_id in _child_waiters:
            # Still at work (or waiting for its slot): it reads the follow-up between its steps.
            continuation_id = _child_waiters[child_id]
            current = await Chats.get_chat_by_id(child_id)
            await insert_internal_message(
                request,
                user,
                child_id,
                current.current_message_id if current else child.current_message_id,
                content,
                {'type': 'message', 'delegation_id': continuation_id},
                run,
            )
            status = 'joined'
        else:
            room = await get_subagent_room(request, model_id, max_async)  # fork: chats first
            key = engine_key(request, model_id)
            continuation_id = f'deleg_{uuid4().hex[:8]}'
            async with _background_lock:
                waiting = sum(1 for _, model in _background_queue if model == key) + _count_dispatching(key)
                queued = room is not None and _background_running(key) + waiting >= room
                _recent_dispatch[continuation_id] = (key, time.monotonic())
            _child_waiters[child_id] = continuation_id
            try:
                _, run_task = await create_task(
                    request.app.state.redis,
                    run_continuation(continuation_id, queued),
                    id=child_id,
                    task_id=continuation_id,
                )
                _release_on_end(run_task, child_id, continuation_id, started, follow_up=True)
                _end_run_when_done(run_task, request, user.id, child_id, continuation_id, lambda: run)
            except Exception as exc:
                _child_waiters.pop(child_id, None)
                _recent_dispatch.pop(continuation_id, None)
                return f'Error: {exc}'
            status = 'queued' if queued else 'dispatched'

    return JSONCodec.dumps(
        {
            'status': status,  # joined = it was still at work and answers this in the report it sends anyway
            'delegation_id': continuation_id,
            'subagent_chat_id': child_id,
            'mode': 'background',
            'task': task,
            'note': 'Its report starts your next reply. Do only work you did not delegate, then end this reply '
            'with one line on what is running. Answer in full once every report is in. '
            'Do not check on it, ask for it or set a timer.',
        },
        ensure_ascii=False,
    )


async def delegate(
    task: str,
    context: str,
    *,
    title: str = '',
    agent: str = 'general',
    file_ids: list[str] | None = None,
    model_id: str | None = None,
    subagent_id: str | None = None,
    request: Request,
    user_data: dict,
    metadata: dict,
    parent_chat_id: str,
    parent_message_id: str | None,
) -> str:
    global _foreground_semaphore

    if subagent_id:  # fork: continue that sub-agent in its own chat
        return await continue_subagent(
            subagent_id,
            task,
            context,
            title=title,
            request=request,
            user_data=user_data,
            metadata=metadata,
            parent_chat_id=parent_chat_id,
            parent_message_id=parent_message_id,
        )
    task = task.strip()
    if not task:
        return 'Error: task must not be empty.'
    title = ' '.join((title or '').split() or task.split())[:60]
    if not parent_chat_id or not user_data.get('id'):
        return 'Error: chat and user context are required.'
    from open_webui.utils.subagent_agents import get_agent, load_agents

    agent_type = get_agent(agent)  # fork: opencode-style sub-agent types
    if agent_type is None:
        return f'Error: unknown agent "{agent}". Available: {", ".join(load_agents())}.'

    config = await Config.get_many(
        'subagents.max_concurrent',
        'subagents.max_async',
        'subagents.max_iterations',
        'subagents.max_output',
        'subagents.system_prompt',
    )
    max_concurrent = config.get('subagents.max_concurrent')
    max_concurrent = int(max_concurrent) if max_concurrent else None
    max_async = config.get('subagents.max_async')
    max_async = int(max_async) if max_async else None
    max_iterations = config.get('subagents.max_iterations')
    max_iterations = int(max_iterations) if max_iterations else None
    max_iterations = agent_type.steps or max_iterations  # fork: a type's own step limit
    max_output = config.get('subagents.max_output')
    max_output = int(max_output) if max_output else None
    if max_concurrent == -1:
        max_concurrent = None
    elif max_concurrent is not None:
        max_concurrent = max(1, max_concurrent)
    if max_async == -1:
        max_async = None
    elif max_async is not None:
        max_async = max(1, max_async)

    # A channel can't be continued later, and an automation's run ends with its reply.
    background = is_saved_chat_id(parent_chat_id) and not metadata.get('automation_id')

    run = await _lead_run(request, metadata, user_data['id'], parent_chat_id, background)
    if not run.get('model_id'):
        return 'Error: model context is required.'
    # fork (mixed sub-agents): a cloud (codex/*) lead's sub-agents run on local models only
    from open_webui.utils.subagent_mixed import (
        SUBAGENT_UNDER_CLOUD_RULE,
        base_id,
        check_local_model,
        is_cloud_lead_id,
        manager_state,
        pick_loaded,
    )

    all_models = request.app.state.MODELS
    cloud_lead = is_cloud_lead_id(all_models, run['model_id'])
    # r2 Gemini #1: the lead as it runs this turn (a multi-model turn's metadata['model'] is model 0)
    lead_model = all_models.get(run['model_id']) or metadata.get('model') or {}
    if model_id or cloud_lead:
        available_models = await get_subagent_models(request, UserModel(**user_data), lead_model)
        available_ids = [model['id'] for model in available_models]
        if cloud_lead and not model_id:
            model_id = pick_loaded(all_models, available_ids, await manager_state(fresh=True))
            if not model_id:
                return (
                    'Error: name the local model in model_id. '
                    + (
                        f'Available models: {", ".join(available_ids)}.'
                        if available_ids
                        else 'None is available: the owner has marked no local model for cloud leads.'
                    )
                )
        if model_id not in available_ids:
            return (
                f'Error: model {model_id} is not available for sub-agents. '
                f'Available models: {", ".join(available_ids) or "none"}. '
                + ('Sub-agents of a cloud lead run on these local models only.' if cloud_lead else 'Omit model_id to use the current model.')
            )
    model_id = model_id or run['model_id']
    if is_cloud_lead_id(all_models, model_id):
        return 'Error: sub-agents never run on cloud models; the owner allows local sub-agents only.'
    refused = await check_local_model(request, model_id)  # r2 Gemini #6: local leads too (owner switched meanwhile)
    if refused:
        return refused
    # another model than the lead's: its own preset (system prompt, params) applies, not the lead's
    other_model = base_id(all_models, model_id) != base_id(all_models, run['model_id'])
    delegated_files = []
    if file_ids:
        requested_file_ids = {str(file_id) for file_id in file_ids if file_id}
        chat_messages = await Chats.get_messages_map_by_chat_id(parent_chat_id) or {}
        # Photos are left out of the request's files, so also look on the chat's messages.
        attached_files = [
            *(metadata.get('files') or []),
            *(
                file
                for message in chat_messages.values()
                if message.get('role') == 'user'
                for file in message.get('files') or []
                if file.get('type') == 'image' or is_raster_image_content_type(file.get('content_type'))
            ),
        ]
        found_file_ids = set()
        for file in attached_files:
            nested_file = file.get('file') if isinstance(file.get('file'), dict) else {}
            keys = {str(value) for value in (file.get('id'), file.get('url'), nested_file.get('id')) if value}
            if keys & requested_file_ids and not keys & found_file_ids:
                delegated_files.append(copy.deepcopy(file))
                found_file_ids |= keys
        missing_file_ids = sorted(requested_file_ids - found_file_ids)
        if missing_file_ids:
            return f'Error: file_ids not attached or unavailable: {", ".join(missing_file_ids)}'
    run['files'] = [
        file
        for file in delegated_files
        if file.get('type') != 'image' and not is_raster_image_content_type(file.get('content_type'))
    ]

    delegation_id = f'deleg_{uuid4().hex[:8]}'
    foreground_semaphore = None
    queued = False
    if background:
        # fork: past the free slots a sub-agent waits its turn instead of failing (its task queues it).
        room = await get_subagent_room(request, model_id, max_async)  # fork: chats first
        key = engine_key(request, model_id)
        async with _background_lock:
            waiting = sum(1 for _, model in _background_queue if model == key) + _count_dispatching(key)
            queued = room is not None and _background_running(key) + waiting >= room
            _recent_dispatch[delegation_id] = (key, time.monotonic())
    elif max_concurrent is not None:
        if _foreground_semaphore is None:
            _foreground_semaphore = asyncio.Semaphore(max_concurrent)
        foreground_semaphore = _foreground_semaphore
        await foreground_semaphore.acquire()

    mode = 'background' if background else 'foreground'
    try:
        user = UserModel(**user_data)
        chat_id = str(uuid4())
        user_message_id = str(uuid4())
        assistant_message_id = str(uuid4())
        prompt = f'{task}\n\n## Context\n{context}' if context else task
        prompt_files = delegated_files
        chat_context = copy.deepcopy(run.get('chat_context') or {})
        if other_model:  # fork (mixed sub-agents): not the lead's system prompt or chat params (a cloud model's)
            chat_context['messages'], chat_context['params'] = [], {}
        system_messages = add_or_update_system_message(
            f'{str(config.get("subagents.system_prompt") or "").strip() or DEFAULT_SUBAGENT_SYSTEM_PROMPT}\n\n'
            f'The lead agent is chat {parent_chat_id}. The lead gets your final reply, so put all findings there. '
            'Message it only if you are blocked.'
            + (f'\n\n## Your role: {agent_type.name}\n{agent_type.prompt}' if agent_type.prompt else '')
            + (f'\n\n{SUBAGENT_UNDER_CLOUD_RULE}' if cloud_lead else ''),
            [*chat_context.get('messages', [])],
            append=True,
        )
        user_message = {
            'id': user_message_id,
            'parentId': None,
            'childrenIds': [assistant_message_id],
            'role': 'user',
            'content': prompt,
            'timestamp': int(time.time()),
            'models': [model_id],
            **({'files': prompt_files} if prompt_files else {}),
        }
        chat = await Chats.insert_new_chat(
            chat_id,
            user.id,
            ChatForm(
                chat={
                    'id': chat_id,
                    'title': title,
                    'models': [model_id],
                    'machine_id': machine_id_of(run),
                    # Read when the user's answer or message continues this chat.
                    'params': {
                        **(chat_context.get('params') or {}),
                        'system': '\n\n'.join(get_content_from_message(message) or '' for message in system_messages),
                    },
                    'history': {
                        'currentId': assistant_message_id,
                        'messages': {
                            user_message_id: user_message,
                            assistant_message_id: {
                                'id': assistant_message_id,
                                'parentId': user_message_id,
                                'childrenIds': [],
                                'role': 'assistant',
                                'content': '',
                                'done': False,
                                'model': model_id,
                                'timestamp': int(time.time()),
                            },
                        },
                    },
                    'messages': [
                        {
                            'role': 'user',
                            'content': prompt,
                            **({'files': prompt_files} if prompt_files else {}),
                        }
                    ],
                    'files': prompt_files,
                }
            ),
            internal_meta={
                'internal': True,
                'type': 'subagent',
                'parent_chat_id': parent_chat_id,
                'parent_message_id': parent_message_id,
                'delegation_id': delegation_id,
                'mode': mode,
                'agent': agent_type.name,  # fork: its type's tools and step limit on every turn
                'cloud_lead': cloud_lead,  # fork (mixed sub-agents): started for a cloud lead, with its rule
                'agent_source': 'built-in' if agent_type.source == 'built-in' else 'file',
            },
        )
        if not chat:
            raise RuntimeError('Failed to create sub-agent chat')
    except Exception as exc:
        if background:
            await _leave_background(delegation_id)
        elif foreground_semaphore:
            foreground_semaphore.release()
        prefix = 'background ' if background else ''
        return f'Error: failed to create {prefix}sub-agent: {exc}'

    ends: dict = {}  # fork (audit redesign): the run's settings, once it has them

    async def run_reserved() -> dict:
        from open_webui.socket.main import sio

        reply_id = assistant_message_id
        try:
            await sio.emit(
                'events', {'chat_id': parent_chat_id, 'data': {'type': 'chat:children'}}, room=f'user:{user.id}'
            )
            child_request = await _build_request(request, user.id, internal=True)
            child_request.state.max_tool_call_iterations = max_iterations
            child_request.state.chat_context = chat_context
            form_data = {
                'model': model_id,
                'params': chat_context.get('params') or {},
                'messages': [*system_messages, {'role': 'user', 'content': prompt}],
                'stream': True,
                'chat_id': chat_id,
                'id': assistant_message_id,
                'parent_id': None,
                'user_message': user_message,
                'session_id': run.get('session_id') or f'subagent:{chat_id}',
                'background_tasks': {},
                'tool_ids': run.get('tool_ids') or [],
                'skill_ids': run.get('skill_ids') or [],
                'filter_ids': run.get('filter_ids') or [],
                'features': run.get('features') or {},
                'files': run.get('files') or [],
                'variables': run.get('variables') or {},
                'chat_variables': chat_context.get('chat_variables'),
                'folder_id': run.get('folder_id'),
            }
            if machine_id_of(run):
                form_data['machine_id'] = machine_id_of(run)
            # fork: what a follow-up turn runs with (continue-by-id); read first: the handler takes keys out
            keys = ('session_id', 'tool_ids', 'skill_ids', 'filter_ids', 'features', 'files', 'variables')
            child_run = copy.deepcopy({key: form_data[key] for key in keys}) | {
                'model_id': model_id,
                'machine_id': machine_id_of(run),
                'chat_context': {
                    'messages': system_messages,
                    'params': chat_context.get('params') or {},
                    'chat_variables': chat_context.get('chat_variables'),
                },
            }
            ends['run'] = child_run  # what the end of the run answers waiting messages with
            await request.app.state.CHAT_COMPLETION_HANDLER(child_request, form_data, user=user)
            # fork: the newest reply, with every follow-up sent meanwhile answered
            message = await _wait_for_child(
                request,
                user,
                chat_id,
                reply_id,
                child_run,
                delegation_id,
                automation=bool(metadata.get('automation_id')),
            )
            return _reply_result(message, max_output)
        except asyncio.CancelledError:
            reply_id = await _current_reply_id(chat_id, reply_id)
            await Chats.upsert_message_to_chat_by_id_and_message_id(
                chat_id,
                reply_id,
                {'done': True, 'error': {'content': 'Sub-agent cancelled.'}},
            )
            raise
        except Exception as exc:
            reply_id = await _current_reply_id(chat_id, reply_id)
            await Chats.upsert_message_to_chat_by_id_and_message_id(
                chat_id,
                reply_id,
                {'done': True, 'error': {'content': str(exc)}},
            )
            raise
        finally:
            await _release_waiter(chat_id, delegation_id)
            if background:
                await _leave_background(delegation_id, chat_id)
            elif foreground_semaphore:
                foreground_semaphore.release()
            # (the chat's idle is said by the end-of-run owner, _end_run_when_done, once nothing works there)

    async def run_background() -> dict:
        started_at = time.time()
        cancelled = False
        started = False
        try:
            # fork: 'queued' in the chat's status until it holds a slot; past the free slots it waits its turn
            async with _background_lock:
                _queued_chat_ids.add(chat_id)
                _recent_dispatch.pop(delegation_id, None)
            if queued:
                try:
                    from open_webui.socket.main import sio

                    await sio.emit(
                        'events',
                        {'chat_id': parent_chat_id, 'data': {'type': 'chat:children'}},
                        room=f'user:{user.id}',
                    )
                except Exception:
                    pass
            await _take_slot(request, delegation_id, model_id, max_async)
            async with _background_lock:
                _queued_chat_ids.discard(chat_id)
            started, started_at = True, time.time()
            # its clock starts now, not at the dispatch
            await Chats.upsert_message_to_chat_by_id_and_message_id(
                chat_id, assistant_message_id, {'timestamp': int(started_at)}
            )
            result = await run_reserved()
        except asyncio.CancelledError:
            result = {'status': 'interrupted', 'summary': '', 'error': 'cancelled'}
            cancelled = True
            if not started:  # fork: stopped while it waited for a slot
                await _leave_background(delegation_id, chat_id)
                await Chats.upsert_message_to_chat_by_id_and_message_id(
                    chat_id, assistant_message_id, {'done': True, 'error': {'content': 'Sub-agent cancelled.'}}
                )
        except Exception as exc:
            result = {'status': 'error', 'summary': '', 'error': str(exc)}
        finally:
            await _leave_background(delegation_id, chat_id)  # fork: never leaves a slot or queue entry behind
            await _release_waiter(chat_id, delegation_id)

        duration = f'{time.time() - started_at:.1f}s'
        if parent_chat_id in _tree_stops:  # fork (stop the whole tree): the owner stopped the work; nobody is told
            if cancelled:
                raise asyncio.CancelledError
            return result
        await insert_internal_message(
            request,
            user,
            parent_chat_id,
            parent_message_id,
            _report_text(delegation_id, title, task, context, chat_id, result, duration),
            {'type': 'subagent', 'delegation_id': delegation_id, 'subagent_chat_id': chat_id},
            run,
        )
        if cancelled:
            raise asyncio.CancelledError
        return result

    try:
        async with _follow_lock(chat_id):  # fork: a follow-up for it (continue-by-id) joins this run
            _child_waiters[chat_id] = delegation_id
            _, child_task = await create_task(
                request.app.state.redis,
                run_background() if background else run_reserved(),
                id=chat_id,
                task_id=delegation_id,
            )
            _release_on_end(child_task, chat_id, delegation_id, {}, follow_up=False)
            _end_run_when_done(child_task, request, user.id, chat_id, delegation_id, lambda: ends.get('run'))
    except Exception as exc:
        _child_waiters.pop(chat_id, None)
        if background:
            await _leave_background(delegation_id, chat_id)
        elif foreground_semaphore:
            foreground_semaphore.release()
        return f'Error: {exc}'

    if background:
        return JSONCodec.dumps(
            {
                'status': 'queued' if queued else 'dispatched',  # fork: queued = starts when a slot frees
                'delegation_id': delegation_id,
                'subagent_chat_id': chat_id,
                'mode': 'background',
                'task': task,
                'note': 'Its report starts your next reply. Do only work you did not delegate, then end this reply '
                'with one line on what is running. Answer in full once every report is in. '
                'Do not check on it, ask for it or set a timer.',
            },
            ensure_ascii=False,
        )

    try:
        result = await child_task
    except asyncio.CancelledError:
        if asyncio.current_task() and asyncio.current_task().cancelling():
            raise
        return 'Error: sub-agent was cancelled.'
    except Exception as exc:
        return f'Error: {exc}'

    if result.get('status') != 'completed':
        error_text = f'Error: {result.get("error") or "sub-agent failed."}\nSubagent chat: {chat_id}'
        if result.get('summary'):
            return f'{error_text}\nPartial output:\n{result["summary"]}'
        return error_text
    return f'Subagent chat: {chat_id}\n\n{result.get("summary") or "Sub-agent produced no output."}'
