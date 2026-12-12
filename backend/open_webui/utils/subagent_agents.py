"""fork: sub-agent types, after opencode's agents: what a sub-agent may use and how long it may work.

Built in: 'general' (every tool the lead has) and 'explore' (searches and reads, changes nothing). More types, or a
built-in one replaced, come from Markdown files in <DATA_DIR>/agents/<name>.md:

    ---
    description: Reviews code and reports problems, changes nothing
    tools: [read_file, grep_search, glob_search, list_files]   # allowed tool names, * wildcards; omit = all
    deny: [run_command]                                         # removed even when allowed; optional
    steps: 30                                                   # tool rounds before its final report; optional
    ---
    Extra instructions for this type (added to the sub-agent's system prompt).
"""

from __future__ import annotations

import fnmatch
import logging
import os
import re
from dataclasses import dataclass

import yaml

log = logging.getLogger(__name__)

NAME = re.compile(r'^[a-z0-9][a-z0-9_-]{0,39}$')


@dataclass(frozen=True)
class AgentType:
    name: str
    description: str
    tools: tuple[str, ...] | None = None  # allowed tool name patterns; None = every tool
    deny: tuple[str, ...] = ()
    steps: int | None = None  # tool rounds; None = the admin's sub-agent limit
    prompt: str = ''
    source: str = 'built-in'

    def allows(self, tool_name: str) -> bool:
        if any(fnmatch.fnmatchcase(tool_name, pattern) for pattern in self.deny):
            return False
        return self.tools is None or any(fnmatch.fnmatchcase(tool_name, pattern) for pattern in self.tools)


# Tools that only read or look: files, code search, skills, the web, process state, Blender summaries, screenshots.
EXPLORE_TOOLS = (
    'read_file',
    'list_files',
    'glob_search',
    'grep_search',
    'search_files',
    'match_files',
    'view_skill',
    'read_skill_file',
    'grep_skill_files',
    'list_available_skills',
    'search_web',
    'fetch_url',
    'list_chat_media',
    'list_processes',
    'get_process_status',
    'search_chats',
    'view_chat',
    'query_knowledge_files',
    'search_knowledge_bases',
    'search_knowledge_files',
    'view_knowledge_file',
    'list_knowledge_bases',
    'blender_get_*',
    'blender_search_*',
    'browser_snapshot',
    'browser_screenshot',
    'browser_tabs',
    'desktop_screenshot',
    'get_current_timestamp',
    'calculate_timestamp',
)

BUILT_IN = {
    'general': AgentType(
        name='general',
        description='Research and multi-step work with your tools (not: asking the user, starting sub-agents, '
        'timers, changing memory, creating tools or skills, media jobs).',
    ),
    'explore': AgentType(
        name='explore',
        description='Searches and reads files, code and the web, and reports what it found. It changes nothing: '
        'no edits, no commands, no media jobs.',
        tools=EXPLORE_TOOLS,
        prompt='You only search and read: you have no tools that change files or run commands. Report what you '
        'found with file paths, line numbers or links, so the lead can act on it.',
    ),
}

_cache: dict[str, tuple[float, AgentType | None]] = {}


def agents_dir() -> str:
    from open_webui.env import DATA_DIR

    return os.path.join(str(DATA_DIR), 'agents')


def _patterns(value, key: str, path: str) -> tuple[str, ...] | None:
    if value is None:
        return None
    if isinstance(value, str):
        value = [part.strip() for part in value.split(',')]
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise ValueError(f'{key} must be a list of tool names')
    return tuple(item.strip() for item in value if item.strip())


def parse_agent_file(name: str, text: str, path: str = '') -> AgentType:
    """One agent file: YAML front matter between --- lines, then its instructions."""
    meta: dict = {}
    body = text
    match = re.match(r'^---\s*\n(.*?)\n---\s*(?:\n|$)', text, re.S)
    if match:
        meta = yaml.safe_load(match.group(1)) or {}
        if not isinstance(meta, dict):
            raise ValueError('the front matter must be key: value lines')
        body = text[match.end() :]
    steps = meta.get('steps')
    if steps is not None and (isinstance(steps, bool) or not isinstance(steps, int) or steps < 1):
        raise ValueError('steps must be a whole number of 1 or more')
    return AgentType(
        name=name,
        description=str(meta.get('description') or '').strip() or f'Custom sub-agent "{name}".',
        tools=_patterns(meta.get('tools'), 'tools', path),
        deny=_patterns(meta.get('deny'), 'deny', path) or (),
        steps=steps,
        prompt=body.strip(),
        source=path or 'file',
    )


def load_agents() -> dict[str, AgentType]:
    """The built-in types, with <DATA_DIR>/agents/*.md added or replacing them. A file that does not parse is left
    out (logged), so one typo does not take every sub-agent down."""
    agents = dict(BUILT_IN)
    folder = agents_dir()
    try:
        names = sorted(os.listdir(folder))
    except OSError:
        return agents
    for file_name in names:
        name, extension = os.path.splitext(file_name)
        path = os.path.join(folder, file_name)
        if extension != '.md' or not NAME.match(name) or not os.path.isfile(path):
            continue
        try:
            mtime = os.path.getmtime(path)
            cached = _cache.get(path)
            if cached and cached[0] == mtime:
                agent = cached[1]
            else:
                with open(path, encoding='utf-8') as f:
                    agent = parse_agent_file(name, f.read(), path)
                _cache[path] = (mtime, agent)
        except Exception as exc:
            log.warning('sub-agent type %s left out: %s', path, exc)
            _cache[path] = (os.path.getmtime(path) if os.path.exists(path) else 0, None)
            continue
        if agent is not None:
            agents[name] = agent
    return agents


def get_agent(name: str | None) -> AgentType | None:
    return load_agents().get((name or 'general').strip().lower())


def filter_tools(tools: dict, agent: AgentType | None) -> list[str]:
    """Remove the tools this type may not use from a request's tools (every source: tool servers, MCP, the terminal,
    built-ins). Returns the removed names."""
    if agent is None:
        return []
    removed = [name for name in tools if not agent.allows(name)]
    for name in removed:
        tools.pop(name, None)
    return removed
