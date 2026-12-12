"""Fork (owner 2026-12-12: video vision for the Qwen models): videos reach a model as OpenAI video_url parts.

A model reads video when its capabilities include "video" (set per model; off for every model by default). Then:
- a video the user attaches to a message becomes a video_url part of that message (like an attached picture);
- a tool that returns a video as a data: URL (watch_video in the ComfyUI tool) has it stored as a chat file and shown
  to the model in the follow-up user message the tool pictures already use (Basalt refuses a video in a tool result).
Right before a model request every video_url part is made inline (data:video/...;base64), because the engine takes
no URLs or paths (modelmgr refuses them and checks the bytes). The whole request must stay under the engine's
request size: the newest videos are kept, older ones become a one-line note, within VIDEO_INPUT_MAX_MIB of video.

Step 1 of the owner's plan: only videos from the user's attachments and from Python workspace tools (installed by
the admin, e.g. the ComfyUI tool) reach the model; videos from built-in, terminal, MCP and tool-server tools (Open
Terminal files are attacker-controlled) wait for step 2 (Basalt decodes video in a sandbox): VIDEO_INPUT_ALL_TOOLS.
"""

from __future__ import annotations

import asyncio
import base64
import logging
import mimetypes
import os
import re

log = logging.getLogger(__name__)

VIDEO_TYPES = ('video/mp4', 'video/quicktime', 'video/webm', 'video/x-matroska')
DATA_VIDEO_RE = re.compile(r'^data:video/(mp4|quicktime|webm|x-matroska);base64,')
FILE_URL_RE = re.compile(r'^/api/v1/files/([A-Za-z0-9-]+)(?:/content)?/?$')
FILE_ID_RE = re.compile(r'^[A-Za-z0-9-]{8,64}$')  # review r1 (Sol #2): 0.13.5 uploads keep the bare file id as url
# tools that only show a video to the model (the ComfyUI tool's watch_video): offered only to models that read video
VIDEO_TOOL_NAMES = {n.strip() for n in os.environ.get('VIDEO_INPUT_TOOL_NAMES', 'watch_video').split(',') if n.strip()}

# modelmgr and Basalt take a request of at most 256 MiB; base64 makes a video a third larger, and the rest of the
# chat (pictures, text) needs room too
MAX_BYTES = int(os.environ.get('VIDEO_INPUT_MAX_MIB', '180')) << 20


def all_tools_allowed() -> bool:
    return os.environ.get('VIDEO_INPUT_ALL_TOOLS', '').strip().lower() in ('1', 'true', 'yes', 'on')


def model_reads_video(model: dict | None) -> bool:
    caps = (((model or {}).get('info') or {}).get('meta') or {}).get('capabilities') or {}
    return bool(caps.get('video'))


def file_content_type(f: dict) -> str:
    return str(
        f.get('content_type') or (((f.get('file') or {}).get('meta') or {}).get('content_type')) or ''
    ).lower()


def is_video_file(f) -> bool:
    return isinstance(f, dict) and file_content_type(f).startswith('video/')


def _attached_file_id(f: dict) -> str | None:
    """The Open WebUI file id of an attachment: its url is the bare id (0.13.5 uploads) or /api/v1/files/<id>[/content]
    (older messages); anything else (a link, a machine file) is not an Open WebUI file."""
    url = f.get('url')
    if not isinstance(url, str):
        return None
    m = FILE_URL_RE.match(url)
    if m:
        return m.group(1)
    return url if FILE_ID_RE.match(url) else None


def attachment_parts(files) -> list[dict]:
    """video_url parts for a user message's attached videos (their Open WebUI file URLs; made inline later)."""
    parts = []
    for f in files or []:
        file_id = _attached_file_id(f) if is_video_file(f) and f.get('type') != 'filesystem' else None
        if file_id:
            parts.append({'type': 'video_url', 'video_url': {'url': f'/api/v1/files/{file_id}/content'}})
    return parts


def drop_video_tools(tools: dict, model: dict | None) -> list[str]:
    """review r1 (Sol #4): a model that does not read video is not offered the video-showing tools (its prompt stays
    as before); returns the names taken out."""
    if model_reads_video(model):
        return []
    removed = [name for name in tools if name in VIDEO_TOOL_NAMES]
    for name in removed:
        tools.pop(name, None)
    return removed


def tool_video_allowed(tool_type: str) -> bool:
    """A tool's video result reaches the model: Python workspace tools (no type) always, others only after step 2."""
    return not tool_type or all_tools_allowed()


async def store_tool_result_video(request, data_url: str, metadata: dict, user) -> str | None:
    """A tool's data:video URL as a chat file; its file URL, or None when it cannot be stored."""
    from fastapi import UploadFile
    import io

    from open_webui.routers.files import upload_file_handler

    m = DATA_VIDEO_RE.match(data_url)
    if m is None:
        return None
    try:
        data = await asyncio.to_thread(base64.b64decode, data_url[m.end() :], validate=True)
    except Exception:
        return None
    content_type = f'video/{m.group(1)}'
    try:
        file_item = await upload_file_handler(
            request,
            file=UploadFile(
                file=io.BytesIO(data),
                filename=f'watched{mimetypes.guess_extension(content_type) or ".mp4"}',
                headers={'content-type': content_type},
            ),
            metadata={
                'chat_id': metadata.get('chat_id'),
                'message_id': metadata.get('message_id'),
                'session_id': metadata.get('session_id'),
            },
            process=False,
            user=user,
        )
    except Exception:
        log.exception('could not store a tool video')
        return None
    return f'/api/v1/files/{file_item.id}/content' if file_item else None


async def _file_video(file_id: str, user) -> tuple[str | None, int, str, str]:
    """(path, size, content type, name) of an Open WebUI file the user may read and that is a video; path None if not."""
    from open_webui.models.files import Files
    from open_webui.storage.provider import Storage
    from open_webui.utils.access_control.files import has_access_to_file

    f = await Files.get_file_by_id(file_id)
    if f is None or user is None:
        return None, 0, '', ''
    if f.user_id != user.id and user.role != 'admin' and not await has_access_to_file(f.id, 'read', user):
        return None, 0, '', ''
    meta = f.meta or {}
    ct = str(meta.get('content_type') or mimetypes.guess_type(f.filename or '')[0] or '').lower()
    if not ct.startswith('video/'):
        return None, 0, '', ''
    try:
        path = await asyncio.to_thread(Storage.get_file, f.path)
        size = os.path.getsize(path)
    except Exception:
        return None, 0, '', ''
    return path, size, (ct if ct in VIDEO_TYPES else 'video/mp4'), (f.filename or file_id)


def _note(text: str) -> dict:
    return {'type': 'text', 'text': f'\n[{text}]'}


async def make_videos_inline(form_data: dict, user) -> dict:
    """Every video_url part as an inline data: URL, newest first within MAX_BYTES; a video that cannot be sent (too
    large for the request, gone, not a video, a URL or path, in a message that cannot hold one) becomes a note."""
    messages = form_data.get('messages') or []
    found = []  # (message index, part index, part)
    for i, message in enumerate(messages):
        content = message.get('content') if isinstance(message, dict) else None
        if isinstance(content, list):
            for k, part in enumerate(content):
                if isinstance(part, dict) and part.get('type') == 'video_url':
                    found.append((i, k, part))
    if not found:
        return form_data
    budget = MAX_BYTES
    for i, k, part in reversed(found):
        message = messages[i]
        vu = part.get('video_url')
        url = vu.get('url') if isinstance(vu, dict) else vu
        url = url if isinstance(url, str) else ''
        if message.get('role') != 'user':
            message['content'][k] = _note('a video was here; only user messages can hold one')
            continue
        if DATA_VIDEO_RE.match(url):
            size = len(url)
            if size > budget:
                message['content'][k] = _note(
                    f'an earlier video is not shown again: all videos together may take {MAX_BYTES >> 20} MiB'
                )
                continue
            budget -= size
            continue
        m = FILE_URL_RE.match(url)
        if m is None:
            message['content'][k] = _note('a video link was left out: only attached videos can be shown')
            continue
        path, size, ct, name = await _file_video(m.group(1), user)
        if path is None:
            message['content'][k] = _note('a video was left out: the file is gone or is not a video')
            continue
        inline_size = len(f'data:{ct};base64,') + (size + 2) // 3 * 4
        if inline_size > budget:
            message['content'][k] = _note(
                f'video {name} ({size / 1048576:.0f} MiB) is not shown: all videos together may take '
                f'{MAX_BYTES >> 20} MiB'
            )
            continue
        try:
            data = await asyncio.to_thread(lambda p=path: open(p, 'rb').read())
        except Exception:
            message['content'][k] = _note(f'video {name} could not be read')
            continue
        encoded = await asyncio.to_thread(lambda d=data: base64.b64encode(d).decode('ascii'))
        budget -= inline_size
        new_vu = {**(vu if isinstance(vu, dict) else {}), 'url': f'data:{ct};base64,{encoded}'}
        message['content'][k] = {**part, 'video_url': new_vu}
    return form_data
