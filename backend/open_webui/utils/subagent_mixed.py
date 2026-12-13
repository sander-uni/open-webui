"""fork (mixed sub-agents, 2026-12-13): a ChatGPT (codex/*) lead orchestrates sub-agents on LOCAL models.

Owner's rules: only that direction (no cloud sub-agents, ever: a local lead keeps its own model, a cloud lead gets local
models only); only local models marked "may work for cloud leads" (model editor, meta.subagents.cloud_safe), never an
ablated one (custom param `ablate`); a sub-agent never switches the GPU away from another local model (the model
manager refuses it: X-Model-Swap); nothing explicit goes to the cloud lead (text rule; structural part above).
"""

from __future__ import annotations

import json
import os
import time

from fastapi import Request

# Model ids (or a preset's base model id) that count as cloud leads. ChatGPT through the model manager's codex route only.
CLOUD_LEAD_PREFIXES = tuple(
    prefix.strip() for prefix in os.getenv('SUBAGENT_CLOUD_LEAD_PREFIXES', 'codex/').split(',') if prefix.strip()
)
SWAP_HEADER = 'X-Model-Swap'  # never: refused; wait: waits for its model or a free GPU (model manager 0.29.0)
COMFYUI_ID = 'comfyui'

CLOUD_LEAD_RULE = (
    'You are a cloud model: sub-agents run on LOCAL models on the owner\'s PC, and their reports come back to you. '
    'Never delegate explicit sexual (NSFW) work; that stays with the owner\'s local chats. '
    'A sub-agent never switches the local model: if another local model is loaded, delegate_task says so; then use '
    'that model, or tell the owner.'
)
SUBAGENT_UNDER_CLOUD_RULE = (
    '## Your lead is a cloud model\n'
    'Your final reply goes to a cloud model (ChatGPT). Never include explicit sexual material in it, even when a file '
    'you read contains some; describe such content in neutral words or leave it out, and say that you did.'
)


def swap_policy(kind: str | None, automatic: str | None, internal: bool, later_step: bool = False) -> str | None:
    """X-Model-Swap for a model request. kind: X-Slot-Kind (subagent, task or None); automatic: request.state.model_swap
    ('wait' on a turn nobody typed); internal: a sub-agent's own run. Background tasks and sub-agents' automatic turns:
    'never' (refused); the owner's chats' automatic turns (reports, messages, timers): 'wait'; the first request of a
    turn the owner typed, also inside a sub-agent's thread or held while a reply ran (r1 Sol #4): None, so it may
    switch as always; that turn's later steps (later_step, mark_later_step): 'wait'."""
    if kind == 'task' or internal:  # r2 Gemini #4: only a sub-agent's own run is internal (kind lookup may fail)
        return 'never'
    if automatic in ('wait', 'never'):
        return 'never' if kind == 'subagent' else automatic
    if later_step:  # a later step of a turn the owner typed, also in a sub-agent's thread (r4 Gemini #1): it waits
        return 'wait'
    return None


def mark_later_step(form_data: dict) -> dict:
    """A turn's later model requests (its tool loop): only the first request of a turn the owner typed may switch the
    local model; the later ones wait for their model or a free GPU (owner 2026-12-13: his latest choice, a hand load
    or a message in another chat, wins over a turn still at work). The mark goes on this model's own metadata dict, in
    place (r4 Gemini #2: a multi-model turn shares the request object between its models, but each model has its own
    metadata; in place keeps the identity the rest of the turn relies on)."""
    metadata = form_data.get('metadata')
    if isinstance(metadata, dict):
        metadata['later_step'] = True
    else:
        form_data['metadata'] = {'later_step': True}
    return form_data


def _info(model: dict | None) -> dict:
    return (model or {}).get('info') or {}


def base_id(models: dict, model_id: str) -> str:
    """The model an engine or provider serves: a preset counts as its base model."""
    return _info(models.get(model_id)).get('base_model_id') or model_id


def is_cloud_lead_id(models: dict, model_id: str | None) -> bool:
    if not model_id:
        return False
    return any(model_id.startswith(p) or base_id(models, model_id).startswith(p) for p in CLOUD_LEAD_PREFIXES)


def is_ablated(model: dict | None, params: dict | None = None) -> bool:
    """A refusal-ablated model or request (Devious presets, `ablate` in the preset's or the chat's params), read the
    way the payload code reads custom params (r2 Sol #3 / Gemini #3: JSON text, "false" is false)."""
    return params_ablate(_info(model).get('params')) or params_ablate(params)


def _truthy(value) -> bool:
    if isinstance(value, str):
        return value.strip().lower() in ('true', '1', 'yes', 'on')
    return bool(value)


def params_ablate(params: dict | None) -> bool:
    """Full (database) params: `ablate` directly, in custom_params (a dict or JSON text, as the payload code accepts),
    or in ANY option of a model control (a chat can pick it). Fail closed on anything unreadable."""
    if not isinstance(params, dict):
        return False
    if _truthy(params.get('ablate')):
        return True
    custom = params.get('custom_params')
    if isinstance(custom, str):
        try:
            custom = json.loads(custom)
        except ValueError:
            return 'ablate' in custom
    if isinstance(custom, dict):
        value = custom.get('ablate')
        if isinstance(value, str):
            try:
                value = json.loads(value)
            except ValueError:
                pass
        if _truthy(value):
            return True
    for control in (params.get('model_controls') or {}).values():
        for option in ((control or {}).get('options') or {}).values():
            if params_ablate((option or {}).get('params')):
                return True
    return False


async def ablated_in_db(models: dict, model_id: str) -> bool:
    """r1 Gemini #2 / Sol #1: Open WebUI's model list strips params (public_model_params), so `ablate` is read from the
    database: the model's own entry and its base model's. An error counts as ablated (fail closed)."""
    from open_webui.models.models import Models

    from open_webui.models.config import Config

    ids = list(dict.fromkeys([model_id, base_id(models, model_id)]))
    try:
        rows = await Models.get_models_by_ids(ids)
        defaults = await Config.get('models.default_params', {}) or {}
    except Exception:
        return True
    # r2 Gemini #2: get_models_by_ids returns [] on a database error; a model marked cloud_safe always has its own row
    if not any(row.id == model_id for row in rows):
        return True
    if params_ablate(defaults):  # r2 Sol #2: global defaults reach every model's requests
        return True
    return any(params_ablate(row.params.model_dump() if row.params else {}) for row in rows)


def is_cloud_safe(models: dict, model: dict | None, managed: set[str] | None = None) -> bool:
    """A local model the owner marked as one that may work for cloud leads, not ablated. `managed`: the local model
    manager's model ids (a preset counts by its base); None = not checked."""
    if not model or not model.get('id'):
        return False
    meta = _info(model).get('meta') or {}
    subagents = meta.get('subagents') if isinstance(meta.get('subagents'), dict) else {}
    if subagents.get('cloud_safe') is not True or is_ablated(model):
        return False
    if is_cloud_lead_id(models, model['id']):
        return False
    return managed is None or base_id(models, model['id']) in managed


def other_text_model(state: dict | None, wanted_base: str) -> tuple[str | None, str]:
    """From the model manager's /mm/state: the other local text model a sub-agent on `wanted_base` would have to
    switch away (loaded, loading or the next switch), or (None, ''). An empty GPU or ComfyUI is no such model."""
    if not isinstance(state, dict):
        return None, ''
    phase = state.get('phase')
    for key, how, when in (
        ('model', 'loaded', phase == 'ready'),
        ('target', 'loading', phase == 'loading'),  # while unloading, `target` is the model going away
        ('switch_to', 'the next model to load', True),
        ('pin_away', 'pinned (away for a media job)', True),  # r1 Gemini #7: comes back after the job
    ):
        value = state.get(key)
        if when and isinstance(value, str) and value and value != COMFYUI_ID and value != wanted_base:
            return value, how
    return None, ''


_state_cache: tuple[float, dict | None] = (0.0, None)


async def manager_state(fresh: bool = False) -> dict | None:
    """The model manager's /mm/state (cached 1 s), or None when it is not reachable."""
    global _state_cache
    now = time.monotonic()
    if not fresh and now - _state_cache[0] < 1:
        return _state_cache[1]
    state = None
    try:
        import aiohttp
        from open_webui.routers.model_manager import MODEL_MANAGER_URL

        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=3), trust_env=False) as session:
            async with session.get(f'{MODEL_MANAGER_URL}/mm/state') as resp:
                state = await resp.json(content_type=None) if resp.status == 200 else None
    except Exception:
        state = None
    _state_cache = (now, state if isinstance(state, dict) else None)
    return _state_cache[1]


def model_name(models: dict, model_id: str) -> str:
    return (models.get(model_id) or {}).get('name') or model_id


def pick_loaded(models: dict, choices: list[str], state: dict | None) -> str | None:
    """The offered model that runs on the loaded (or loading) local model, if any."""
    if not isinstance(state, dict):
        return None
    phase = state.get('phase')
    # r1 Gemini #8: while unloading, `target` is the model going away
    loaded = state.get('model') if phase == 'ready' else state.get('target') if phase == 'loading' else None
    if not loaded or loaded == COMFYUI_ID:
        return None
    exact = [c for c in choices if c == loaded]
    return (exact or [c for c in choices if base_id(models, c) == loaded] or [None])[0]


async def check_local_model(request: Request, model_id: str) -> str | None:
    """None when a sub-agent on `model_id` may start now (its model is loaded or loading, the GPU is free, or ComfyUI
    has it); otherwise the reason, for the lead. The model manager's gate is final (a race ends there, refused)."""
    models = request.app.state.MODELS
    wanted = base_id(models, model_id)
    state = await manager_state(fresh=True)
    if state is None:
        return None  # no manager: nothing to protect
    managed = set(state.get('managed') or [])
    if wanted not in managed:
        return None  # not a model on this PC's GPU (toolbox, cloud): the gate does not apply
    other, how = other_text_model(state, wanted)
    if other is None:
        return None
    pinned = ' and pinned' if state.get('pinned') and how == 'loaded' else ''
    return (
        f'Error: {model_name(models, model_id)} ({model_id}) is not loaded: {other} is {how}{pinned} on the owner\'s '
        'GPU (chosen in another chat or by a manual load). A sub-agent never switches the local model. '
        f'Pick a model that runs on {other} if one is offered, wait and try later, or tell the owner.'
    )
