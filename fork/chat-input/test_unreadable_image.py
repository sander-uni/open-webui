"""fork (draft review): an image of this server that cannot be read is replaced by a note, never sent as a raw file id.
Run: PYTHONPATH=backend <open webui venv python> -m pytest -q fork/chat-input"""

import asyncio

from open_webui.utils import middleware as mw


def test_unreadable_server_image_becomes_a_note_and_remote_images_stay(monkeypatch):
    async def unreadable(url, user=None):
        return None

    async def videos(form_data, user=None):
        return form_data

    monkeypatch.setattr(mw, 'get_image_base64_from_url', unreadable)
    monkeypatch.setattr(mw.video_input, 'make_videos_inline', videos)
    form = {
        'messages': [
            {
                'role': 'user',
                'content': [
                    {'type': 'text', 'text': 'look'},
                    {'type': 'image_url', 'image_url': {'url': 'deleted-file-id'}},
                    {'type': 'input_image', 'image_url': 'another-id'},
                    {'type': 'image_url', 'image_url': {'url': 'https://example.invalid/a.png'}},
                ],
            }
        ]
    }
    out = asyncio.run(mw.convert_url_images_to_base64(form))
    content = out['messages'][0]['content']
    note = '[An attached image is no longer available.]'
    assert content[0] == {'type': 'text', 'text': 'look'}
    assert content[1] == {'type': 'text', 'text': note}
    assert content[2] == {'type': 'input_text', 'text': note}
    assert content[3] == {'type': 'image_url', 'image_url': {'url': 'https://example.invalid/a.png'}}
