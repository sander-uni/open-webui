"""fork (owner 2026-12-12: video vision for the Qwen models): utils/video_input.py and its hooks."""
import asyncio
import base64
from types import SimpleNamespace

import pytest

from open_webui.utils import video_input as vi
from open_webui.utils.misc import convert_output_to_messages

MP4 = b'\x00\x00\x00\x20ftypisom' + b'\x00' * 200
DATA = 'data:video/mp4;base64,' + base64.b64encode(MP4).decode()
VIDEO_MODEL = {'id': 'q', 'info': {'meta': {'capabilities': {'vision': True, 'video': True}}}}
PICTURE_MODEL = {'id': 'd', 'info': {'meta': {'capabilities': {'vision': True}}}}
BLIND_MODEL = {'id': 'b', 'info': {'meta': {'capabilities': {'vision': False, 'video': True}}}}
FID = '0a1b2c3d-1111-2222-3333-444455556666'


def run(coro):
    return asyncio.run(coro)


def test_capability_is_off_unless_set():
    assert vi.model_reads_video(VIDEO_MODEL)
    assert not vi.model_reads_video(PICTURE_MODEL)
    assert not vi.model_reads_video({}) and not vi.model_reads_video(None)


def test_attachment_parts_only_own_video_files():
    files = [
        {'type': 'file', 'url': f'/api/v1/files/{FID}', 'content_type': 'video/mp4'},
        {'type': 'file', 'url': f'/api/v1/files/{FID}/content', 'file': {'meta': {'content_type': 'video/webm'}}},
        {'type': 'file', 'url': f'/api/v1/files/{FID}', 'content_type': 'application/pdf'},
        {'type': 'file', 'url': 'https://example.com/a.mp4', 'content_type': 'video/mp4'},
        {'type': 'image', 'url': f'/api/v1/files/{FID}', 'content_type': 'image/png'},
    ]
    assert [p['video_url']['url'] for p in vi.attachment_parts(files)] == [f'/api/v1/files/{FID}/content'] * 2


def test_attachment_with_a_bare_file_id_url():
    """review r1 (Sol #2): 0.13.5 uploads store the bare file id as url."""
    files = [
        {'type': 'file', 'id': FID, 'url': FID, 'content_type': 'video/mp4'},
        {'type': 'filesystem', 'url': 'clip.mp4', 'content_type': 'video/mp4'},          # a machine file
        {'type': 'file', 'url': '../../etc/passwd', 'content_type': 'video/mp4'},
    ]
    assert [p['video_url']['url'] for p in vi.attachment_parts(files)] == [f'/api/v1/files/{FID}/content']


def test_watch_video_offered_only_to_video_models():
    """review r1 (Sol #4): other models keep their tool list."""
    def tools():
        return {'watch_video': {'tool_id': 'comfyui'}, 'make_video': {'tool_id': 'comfyui'}}
    t = tools()
    assert vi.drop_video_tools(t, PICTURE_MODEL) == ['watch_video'] and set(t) == {'make_video'}
    t = tools()
    assert vi.drop_video_tools(t, VIDEO_MODEL) == [] and set(t) == {'watch_video', 'make_video'}


def test_watch_video_does_not_pause_sub_agents():
    from open_webui.utils import subagent_media as sm
    assert not sm.is_media_tool({'tool_id': 'comfyui'}, 'watch_video')


def test_tool_videos_only_from_python_tools_until_step_2(monkeypatch):
    monkeypatch.delenv('VIDEO_INPUT_ALL_TOOLS', raising=False)
    assert vi.tool_video_allowed('')
    for t in ('builtin', 'terminal', 'mcp', 'external', 'action'):
        assert not vi.tool_video_allowed(t)
    monkeypatch.setenv('VIDEO_INPUT_ALL_TOOLS', 'true')
    assert vi.tool_video_allowed('terminal')


def output_with_tool_video():
    return [
        {'type': 'function_call', 'call_id': 'c1', 'name': 'watch_video', 'arguments': '{}', 'status': 'completed'},
        {
            'type': 'function_call_output',
            'call_id': 'c1',
            'output': [
                {'type': 'input_text', 'text': 'watch_video: the video is shown to you right after the tool results.'},
                {'type': 'input_video', 'video_url': f'/api/v1/files/{FID}/content'},
            ],
            'status': 'completed',
        },
        {'type': 'message', 'content': [{'type': 'output_text', 'text': 'done'}]},
    ]


@pytest.mark.parametrize('flatten', [True, False])
def test_tool_video_goes_to_a_follow_up_user_message_never_the_tool_message(flatten):
    msgs = convert_output_to_messages(output_with_tool_video(), flatten_tool_images=flatten)
    tool = next(m for m in msgs if m['role'] == 'tool')
    assert isinstance(tool['content'], str) and 'video' in tool['content']
    follow = next(m for m in msgs if m['role'] == 'user')
    assert follow['content'][0]['text'].startswith('Here are the images from the tool results above')
    assert follow['content'][1] == {'type': 'video_url', 'video_url': {'url': f'/api/v1/files/{FID}/content'}}
    assert msgs.index(follow) == msgs.index(tool) + 1


def test_images_alone_keep_their_old_follow_up_text():
    out = output_with_tool_video()
    out[1]['output'][1] = {'type': 'input_image', 'image_url': 'data:image/png;base64,AAAA'}
    msgs = convert_output_to_messages(out, flatten_tool_images=True)
    follow = next(m for m in msgs if m['role'] == 'user')
    assert follow['content'][0]['text'] == 'Here are the images from the tool results above. Please analyze them.'


def test_strip_tool_images_turns_videos_into_a_note_for_other_models():
    from open_webui.utils.middleware import strip_tool_images

    out = output_with_tool_video()
    assert strip_tool_images(out, VIDEO_MODEL) is out
    for model in (PICTURE_MODEL, BLIND_MODEL):
        parts = strip_tool_images(out, model)[1]['output']
        assert parts[1] == {'type': 'input_text', 'text': '\n[video]'}
    img = [{'type': 'function_call_output', 'call_id': 'c', 'output': [{'type': 'input_image', 'image_url': 'x'}]}]
    assert strip_tool_images(img, PICTURE_MODEL) == img                       # pictures unchanged for a vision model
    assert strip_tool_images(img, BLIND_MODEL)[0]['output'][0]['text'] == '\n[image]'


def form(*contents, role='user'):
    return {'messages': [{'role': role, 'content': [{'type': 'text', 'text': 't'}, *c]} for c in contents]}


def test_inline_data_videos_stay_and_links_are_left_out():
    f = form([{'type': 'video_url', 'video_url': {'url': DATA}}],
             [{'type': 'video_url', 'video_url': {'url': 'https://example.com/a.mp4'}}],
             [{'type': 'video_url', 'video_url': {'url': '/etc/passwd'}}])
    run(vi.make_videos_inline(f, user=None))
    assert f['messages'][0]['content'][1]['video_url']['url'] == DATA
    assert f['messages'][1]['content'][1]['type'] == 'text'
    assert f['messages'][2]['content'][1]['type'] == 'text'


def test_video_outside_a_user_message_becomes_a_note():
    f = form([{'type': 'video_url', 'video_url': {'url': DATA}}], role='assistant')
    run(vi.make_videos_inline(f, user=None))
    assert f['messages'][0]['content'][1]['type'] == 'text'


def test_own_file_becomes_inline_newest_first_within_the_budget(monkeypatch, tmp_path):
    path = tmp_path / 'v.mp4'
    path.write_bytes(MP4)

    async def fake_file_video(file_id, user):
        return (str(path), len(MP4), 'video/mp4', 'v.mp4') if file_id == FID else (None, 0, '', '')

    monkeypatch.setattr(vi, '_file_video', fake_file_video)
    inline = len('data:video/mp4;base64,') + (len(MP4) + 2) // 3 * 4
    monkeypatch.setattr(vi, 'MAX_BYTES', inline + 10)                         # room for one video only
    part = {'type': 'video_url', 'video_url': {'url': f'/api/v1/files/{FID}/content', 'fps': 1}}
    f = form([dict(part)], [dict(part)])
    run(vi.make_videos_inline(f, user=SimpleNamespace(id='u', role='admin')))
    newest = f['messages'][1]['content'][1]
    assert newest['video_url'] == {'url': DATA, 'fps': 1}
    older = f['messages'][0]['content'][1]
    assert older['type'] == 'text' and 'v.mp4' in older['text']


def test_unknown_file_is_left_out(monkeypatch):
    async def none(file_id, user):
        return None, 0, '', ''

    monkeypatch.setattr(vi, '_file_video', none)
    f = form([{'type': 'video_url', 'video_url': {'url': '/api/v1/files/other-id/content'}}])
    run(vi.make_videos_inline(f, user=SimpleNamespace(id='u', role='user')))
    assert f['messages'][0]['content'][1]['type'] == 'text'
