from datetime import timedelta

from fastapi import HTTPException
from open_webui.utils.auth import create_token, decode_token, get_verified_user_by_id


BROWSER_TOKEN_LIFETIME = timedelta(days=7)  # a view also dies with its Open Terminal session
FILE_TOKEN_LIFETIME = timedelta(hours=1)  # minted for each preview the user opens


def create_browser_token(
    server_id, user_id, instance_user_id, chat_id, session, headers=None, cookies=None, *, resource='browser'
):
    from open_webui.utils.oauth import encrypt_data

    relay = encrypt_data(
        {
            'authorization': (headers or {}).get('Authorization'),
            'cookies': cookies or {},
        }
    )
    return create_token(
        {
            'typ': 'browser_view',
            'server': server_id,
            'user': user_id,
            'instance_user': instance_user_id,
            'chat': chat_id,
            'session': session['id'],
            'resource': resource,
            'model': (headers or {}).get('X-Terminal-Model-Id'),
            'capability': session['token'],
            'relay': relay,
        },
        # fork: these tokens sit in page URLs the machine's pages can read: a leaked one expires
        # (a browser view's also dies with its Open Terminal session).
        expires_delta=FILE_TOKEN_LIFETIME if resource == 'files' else BROWSER_TOKEN_LIFETIME,
    )


async def browser_access(server_id, sid, browser_token):
    data = decode_token(browser_token)
    if (
        not data
        or data.get('typ') != 'browser_view'
        or data.get('server') != server_id
        or data.get('session') != sid
        or not isinstance(data.get('exp'), (int, float))  # fork: no token without an expiry
    ):
        raise HTTPException(401, 'Browser session expired')
    user = await get_verified_user_by_id(data.get('user'))
    if user is None:
        raise HTTPException(401, 'Browser session expired')
    from open_webui.utils.oauth import decrypt_data

    data['relay'] = decrypt_data(data['relay'])
    return user, data
