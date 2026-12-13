"""fork (mixed sub-agents): a ChatGPT (codex/*) lead orchestrates sub-agents on local models only; a sub-agent never
switches the local model; a local lead never gets another local model or a cloud one."""

import asyncio
from types import SimpleNamespace

from open_webui.utils import subagent_mixed as mx
from open_webui.utils import subagents as sa


def preset(mid, base=None, cloud_safe=None, ablate=False, model_ids=None):
    meta = {}
    if cloud_safe is not None or model_ids is not None:
        meta['subagents'] = {
            **({'cloud_safe': cloud_safe} if cloud_safe is not None else {}),
            **({'model_ids': model_ids} if model_ids is not None else {}),
        }
    params = {'custom_params': {'ablate': True}} if ablate else {}
    return {'id': mid, 'name': mid, 'info': {'base_model_id': base, 'meta': meta, 'params': params}}


MODELS = {
    'codex/gpt-6.2-sol': {'id': 'codex/gpt-6.2-sol', 'name': 'Sol'},
    'sol-preset': preset('sol-preset', 'codex/gpt-6.2-sol'),
    'qwen4-35b-a3b-basalt': {'id': 'qwen4-35b-a3b-basalt', 'name': 'Qwen4 bare'},
    'qwen4-35b': preset('qwen4-35b', 'qwen4-35b-a3b-basalt', cloud_safe=True),
    'deepseek-v4.1-flash-basalt': preset('deepseek-v4.1-flash-basalt', None, cloud_safe=True),
    'devious-deepseek-v2': preset('devious-deepseek-v2', 'deepseek-v4.1-flash-basalt', cloud_safe=True, ablate=True),
    'flash-abl': preset('flash-abl', 'qwen3.8-flash-next-ud-q4_k_xl-abl-basalt'),
    'toolbox-35b': preset('toolbox-35b', None, cloud_safe=True),
}
MANAGED = ['qwen4-35b-a3b-basalt', 'deepseek-v4.1-flash-basalt', 'qwen3.8-flash-next-ud-q4_k_xl-abl-basalt', 'comfyui']


def request():
    return SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(MODELS=MODELS)))


def state(**kw):
    return {'phase': 'idle', 'model': None, 'target': None, 'switch_to': None, 'managed': MANAGED, **kw}


def test_cloud_lead_ids():
    assert mx.is_cloud_lead_id(MODELS, 'codex/gpt-6.2-sol') and mx.is_cloud_lead_id(MODELS, 'sol-preset')
    assert mx.is_cloud_lead_id(MODELS, 'codex/a-model-openai-adds-later')  # by prefix: new models need nothing
    assert not mx.is_cloud_lead_id(MODELS, 'qwen4-35b') and not mx.is_cloud_lead_id(MODELS, None)


def test_cloud_safe_needs_the_flag_and_no_ablation():
    managed = set(MANAGED)
    assert mx.is_cloud_safe(MODELS, MODELS['qwen4-35b'], managed)
    assert not mx.is_cloud_safe(MODELS, MODELS['devious-deepseek-v2'], managed)  # ablate wins over the flag
    assert not mx.is_cloud_safe(MODELS, MODELS['flash-abl'], managed)  # not marked
    assert not mx.is_cloud_safe(MODELS, MODELS['qwen4-35b-a3b-basalt'], managed)
    assert not mx.is_cloud_safe(MODELS, MODELS['toolbox-35b'], managed)  # not a model on this PC's GPU
    assert mx.is_ablated(MODELS['qwen4-35b'], {'custom_params': {'ablate': True}})
    marked_cloud = preset('codex-x', 'codex/gpt-6.2-sol', cloud_safe=True)
    assert not mx.is_cloud_safe({**MODELS, 'codex-x': marked_cloud}, marked_cloud, None)


def test_other_text_model():
    assert mx.other_text_model(state(), 'qwen4-35b-a3b-basalt') == (None, '')
    ready = state(phase='ready', model='deepseek-v4.1-flash-basalt')
    assert mx.other_text_model(ready, 'qwen4-35b-a3b-basalt') == ('deepseek-v4.1-flash-basalt', 'loaded')
    assert mx.other_text_model(ready, 'deepseek-v4.1-flash-basalt') == (None, '')
    assert mx.other_text_model(state(phase='ready', model='comfyui'), 'qwen4-35b-a3b-basalt') == (None, '')
    unloading = state(phase='unloading', target='deepseek-v4.1-flash-basalt')
    assert mx.other_text_model(unloading, 'qwen4-35b-a3b-basalt') == (None, '')  # going away
    loading = state(phase='loading', target='deepseek-v4.1-flash-basalt')
    assert mx.other_text_model(loading, 'qwen4-35b-a3b-basalt')[1] == 'loading'
    switching = state(phase='ready', model='qwen4-35b-a3b-basalt', switch_to='deepseek-v4.1-flash-basalt')
    assert mx.other_text_model(switching, 'qwen4-35b-a3b-basalt')[0] == 'deepseek-v4.1-flash-basalt'
    job = state(phase='ready', model='qwen4-35b-a3b-basalt', switch_to='comfyui')
    assert mx.other_text_model(job, 'qwen4-35b-a3b-basalt') == (None, '')


def test_pick_loaded_prefers_the_loaded_model():
    choices = ['qwen4-35b', 'deepseek-v4.1-flash-basalt']
    assert mx.pick_loaded(MODELS, choices, state(phase='ready', model='qwen4-35b-a3b-basalt')) == 'qwen4-35b'
    assert mx.pick_loaded(MODELS, choices, state(phase='loading', target='deepseek-v4.1-flash-basalt')) == (
        'deepseek-v4.1-flash-basalt'
    )
    assert mx.pick_loaded(MODELS, choices, state()) is None
    assert mx.pick_loaded(MODELS, choices, state(phase='ready', model='comfyui')) is None


def offered(monkeypatch, lead, mm_state=None):
    async def fake_state(fresh=False):
        return mm_state or state()

    async def filtered(candidates, user):
        return candidates

    async def ablated(models, model_id):
        return model_id in DB_ABLATED

    monkeypatch.setattr(mx, 'manager_state', fake_state)
    monkeypatch.setattr(mx, 'ablated_in_db', ablated)
    monkeypatch.setattr(sa, 'get_filtered_models', filtered)
    return [m['id'] for m in asyncio.run(sa.get_subagent_models(request(), None, lead))]


DB_ABLATED: set = set()


def test_cloud_lead_gets_the_marked_local_models_only(monkeypatch):
    assert sorted(offered(monkeypatch, MODELS['codex/gpt-6.2-sol'])) == ['deepseek-v4.1-flash-basalt', 'qwen4-35b']
    assert sorted(offered(monkeypatch, MODELS['sol-preset'])) == ['deepseek-v4.1-flash-basalt', 'qwen4-35b']
    narrowed = preset('sol-narrow', 'codex/gpt-6.2-sol', model_ids=['qwen4-35b', 'devious-deepseek-v2'])
    assert offered(monkeypatch, narrowed) == ['qwen4-35b']  # model_ids narrows, never adds an unmarked model


def test_local_lead_never_gets_another_local_model_or_a_cloud_one(monkeypatch):
    lead = preset('qwen-lead', 'qwen4-35b-a3b-basalt', model_ids=['qwen4-35b', 'deepseek-v4.1-flash-basalt', 'codex/gpt-6.2-sol'])
    assert offered(monkeypatch, lead) == ['qwen4-35b']
    assert offered(monkeypatch, MODELS['qwen4-35b']) == []  # no list: its own model only (as before)


def test_check_local_model(monkeypatch):
    seen = {}

    def use(mm_state):
        async def fake_state(fresh=False):
            seen['fresh'] = fresh
            return mm_state

        monkeypatch.setattr(mx, 'manager_state', fake_state)
        return asyncio.run(mx.check_local_model(request(), 'qwen4-35b'))

    assert use(state()) is None  # empty GPU: the first sub-agent loads it
    assert use(state(phase='ready', model='qwen4-35b-a3b-basalt')) is None
    assert use(state(phase='ready', model='comfyui')) is None  # a media job: it comes back
    refused = use(state(phase='ready', model='deepseek-v4.1-flash-basalt', pinned=True))
    assert refused.startswith('Error: qwen4-35b (qwen4-35b) is not loaded: deepseek-v4.1-flash-basalt is loaded and pinned')
    assert 'never switches the local model' in refused and seen['fresh'] is True
    assert use(None) is None  # no model manager: nothing to protect


def test_report_tells_the_lead_how_to_go_on_after_a_replaced_model():
    text = sa._report_text(
        'deleg_1', 't', 'task', '', 'chat-9',
        {'status': 'error', 'error': 'qwen4 is not loaded: deepseek is loaded. Sub-agents and automatic turns never switch models; ...'},
        '1m',
    )
    assert 'continue it with delegate_task(subagent_id="chat-9"' in text
    plain = sa._report_text('deleg_1', 't', 'task', '', 'chat-9', {'status': 'error', 'error': 'boom'}, '1m')
    assert 'subagent_id' not in plain


def test_ablate_is_read_from_the_database_params(monkeypatch):
    # r1 Gemini #2 / Sol #1: the model list carries no params, so a marked preset with ablate must still be refused
    DB_ABLATED.add('qwen4-35b')
    try:
        assert offered(monkeypatch, MODELS['codex/gpt-6.2-sol']) == ['deepseek-v4.1-flash-basalt']
    finally:
        DB_ABLATED.clear()
    assert mx.params_ablate({'custom_params': {'ablate': True}})
    assert mx.params_ablate({'custom_params': {'ablate': 'true'}})
    assert mx.params_ablate({'custom_params': '{"ablate": true}'})
    assert mx.params_ablate({'model_controls': {'mode': {'options': {'a': {'params': {}}, 'b': {'params': {'ablate': True}}}}}})
    assert not mx.params_ablate({'custom_params': {'chat_template_kwargs': {'preserve_reasoning': True}}})
    assert not mx.params_ablate({'custom_params': {'ablate': False}}) and not mx.params_ablate(None)


def test_cloud_safe_survives_the_model_schema():
    # r1 Gemini #1: the meta model must keep the flag on save and load
    from open_webui.models.models import ModelMeta

    meta = ModelMeta.model_validate({'subagents': {'cloud_safe': True}})
    assert meta.model_dump()['subagents'] == {'model_ids': [], 'cloud_safe': True}
    assert 'cloud_safe' not in ModelMeta.model_validate({'subagents': {'model_ids': ['x']}}).model_dump()['subagents']


def test_swap_policy():
    assert mx.swap_policy('task', None, False) == 'never'
    assert mx.swap_policy('subagent', None, True) == 'never'  # a sub-agent's own run
    assert mx.swap_policy('subagent', 'wait', False) == 'never'  # a sub-agent's follow-up turn
    assert mx.swap_policy(None, 'wait', False) == 'wait'  # a lead answering reports, a timer
    assert mx.swap_policy('subagent', None, False) is None  # r1 Sol #4: the owner typed in a sub-agent thread
    assert mx.swap_policy(None, None, False) is None  # the owner's own chat


def test_pin_away_and_unloading_states():
    away = state(phase='ready', model='comfyui', pin_away='deepseek-v4.1-flash-basalt')
    assert mx.other_text_model(away, 'qwen4-35b-a3b-basalt')[0] == 'deepseek-v4.1-flash-basalt'
    assert mx.other_text_model(away, 'deepseek-v4.1-flash-basalt') == (None, '')
    unloading = state(phase='unloading', target='qwen4-35b-a3b-basalt')
    assert mx.pick_loaded(MODELS, ['qwen4-35b'], unloading) is None


def continue_policy(monkeypatch, lead_id, model_id, child_meta, chat_params=None, mm_state=None):
    async def fake_state(fresh=False):
        return mm_state or state()

    async def filtered(candidates, user):
        return candidates

    async def ablated(models, mid):
        return False

    monkeypatch.setattr(mx, 'manager_state', fake_state)
    monkeypatch.setattr(mx, 'ablated_in_db', ablated)
    monkeypatch.setattr(sa, 'get_filtered_models', filtered)
    run = {'model_id': model_id, 'chat_context': {'params': chat_params or {}}}
    return asyncio.run(
        sa.mixed_policy_for_continue(request(), None, {'model': MODELS[lead_id]}, {'model_id': lead_id}, run, child_meta)
    )


def test_continue_rechecks_the_rules_against_the_lead_now(monkeypatch):
    sol = 'codex/gpt-6.2-sol'
    assert continue_policy(monkeypatch, sol, 'qwen4-35b', {'cloud_lead': True}) is None
    assert 'started by a local lead' in continue_policy(monkeypatch, sol, 'qwen4-35b', {})
    assert 'no longer available' in continue_policy(monkeypatch, sol, 'flash-abl', {'cloud_lead': True})
    assert 'ablated' in continue_policy(monkeypatch, sol, 'qwen4-35b', {'cloud_lead': True}, {'custom_params': {'ablate': True}})
    assert 'never run on cloud' in continue_policy(monkeypatch, 'qwen4-35b', 'codex/gpt-6.2-sol', {})
    # a local lead whose chat moved to another model cannot continue the old model's sub-agent
    assert 'another model' in continue_policy(monkeypatch, 'deepseek-v4.1-flash-basalt', 'qwen4-35b', {})
    assert continue_policy(monkeypatch, 'qwen4-35b', 'qwen4-35b-a3b-basalt', {}) is None


def test_r2_ablate_reading_and_fail_closed(monkeypatch):
    # Sol #3 / Gemini #3: chat params read like the payload code
    assert not mx.is_ablated(None, {'custom_params': {'ablate': 'false'}})
    assert mx.is_ablated(None, {'custom_params': '{"ablate": true}'})
    # Gemini #2: get_models_by_ids gives [] on a database error -> ablated; Sol #2: global defaults count
    from open_webui.models import models as models_module
    from open_webui.models import config as config_module

    rows, defaults = [], {}

    async def by_ids(ids):
        return rows

    async def config_get(key, default=None):
        return defaults

    monkeypatch.setattr(models_module.Models, 'get_models_by_ids', by_ids)
    monkeypatch.setattr(config_module.Config, 'get', config_get)
    assert asyncio.run(mx.ablated_in_db(MODELS, 'qwen4-35b')) is True  # no row
    rows.append(SimpleNamespace(id='qwen4-35b', params=None))
    assert asyncio.run(mx.ablated_in_db(MODELS, 'qwen4-35b')) is False
    defaults['custom_params'] = {'ablate': True}
    assert asyncio.run(mx.ablated_in_db(MODELS, 'qwen4-35b')) is True


def test_r2_internal_runs_never_switch_even_without_a_kind():
    assert mx.swap_policy(None, None, True) == 'never'  # Gemini #4: the chat-type lookup failed


def test_later_steps_of_a_typed_turn_wait():
    form = {'model': 'qwen4-35b', 'metadata': {'chat_id': 'c1'}}
    metadata = form['metadata']
    later = mx.mark_later_step(form)
    assert later['metadata'] is metadata and metadata == {'chat_id': 'c1', 'later_step': True}  # this model's own dict
    assert mx.swap_policy(None, None, False) is None  # the first request of a typed turn may switch
    assert mx.swap_policy(None, None, False, True) == 'wait'  # its tool steps wait
    assert mx.swap_policy('subagent', None, False, True) == 'wait'  # r4 Gemini #1: typed in a sub-agent's thread
    assert mx.swap_policy('subagent', 'wait', False, True) == 'never'  # a sub-agent's automatic turn stays refused
    assert mx.swap_policy('subagent', None, True, True) == 'never'  # a sub-agent's own run stays refused
    assert mx.swap_policy(None, 'wait', False, True) == 'wait'  # an automatic lead turn waits as before
