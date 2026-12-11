"""fork: opencode-style sub-agent types (built-in general/explore, <DATA_DIR>/agents/*.md)."""
import asyncio
from types import SimpleNamespace

import pytest

from open_webui.utils import subagent_agents as ag
from open_webui.utils import subagents as sa
from open_webui.utils.tool_calling import SUBAGENT_FINAL_PROMPT, final_answer_payload


def test_explore_reads_only():
    explore = ag.BUILT_IN['explore']
    tools = {n: {} for n in ('read_file', 'grep_search', 'run_command', 'write_file', 'make_image',
                             'blender_get_objects_summary', 'blender_execute_blender_code', 'search_web')}
    removed = ag.filter_tools(tools, explore)
    assert set(tools) == {'read_file', 'grep_search', 'blender_get_objects_summary', 'search_web'}
    assert 'run_command' in removed and 'blender_execute_blender_code' in removed
    general = {n: {} for n in ('run_command', 'write_file')}
    assert ag.filter_tools(general, ag.BUILT_IN['general']) == [] and len(general) == 2


def test_agent_file_parsing_and_deny():
    agent = ag.parse_agent_file('reviewer', '---\ndescription: Reviews\ntools: [read_*, grep_search]\n'
                                'deny: [read_skill_file]\nsteps: 12\n---\nCheck the code.\n')
    assert agent.description == 'Reviews' and agent.steps == 12 and agent.prompt == 'Check the code.'
    assert agent.allows('read_file') and not agent.allows('read_skill_file') and not agent.allows('run_command')
    with pytest.raises(ValueError):
        ag.parse_agent_file('bad', '---\nsteps: 0\n---\n')
    assert ag.parse_agent_file('plain', 'Just instructions').tools is None


def test_files_add_and_replace_types(tmp_path, monkeypatch):
    monkeypatch.setattr(ag, 'agents_dir', lambda: str(tmp_path))
    (tmp_path / 'reviewer.md').write_text('---\ndescription: R\ntools: [read_file]\n---\nx')
    (tmp_path / 'explore.md').write_text('---\ndescription: mine\n---\n')
    (tmp_path / 'broken.md').write_text('---\nsteps: lots\n---\n')
    (tmp_path / 'Bad Name.md').write_text('x')
    agents = ag.load_agents()
    assert set(agents) == {'general', 'explore', 'reviewer'}
    assert agents['explore'].description == 'mine' and agents['explore'].tools is None


def test_removed_type_falls_back_to_explore(monkeypatch):
    monkeypatch.setattr(ag, 'agents_dir', lambda: '/nonexistent-agents-dir')

    async def no_limit(key, default=None):
        return None

    monkeypatch.setattr(sa.Config, 'get', no_limit)
    state = SimpleNamespace()
    asyncio.run(sa.apply_subagent_type(SimpleNamespace(state=state), {'agent': 'gone'}))
    assert state.subagent_type.name == 'explore'
    state = SimpleNamespace()
    asyncio.run(sa.apply_subagent_type(SimpleNamespace(state=state), {}))
    assert state.subagent_type.name == 'general'


def test_subagent_final_prompt():
    payload = final_answer_payload({'messages': []}, SUBAGENT_FINAL_PROMPT)
    assert payload['tool_choice'] == 'none' and payload['messages'][-1]['content'] == SUBAGENT_FINAL_PROMPT
    assert 'answer the user' in final_answer_payload({'messages': []})['messages'][-1]['content']
