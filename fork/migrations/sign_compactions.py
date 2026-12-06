"""Fork on 0.13.5 (merge review r12): sign the compaction steps already stored, once, at go-live.

Since r12 the summary viewer ("View summary") opens a stored compaction only when the step carries the
server's mark for its chat (utils/compaction_steps.sign). Steps written before that have none. Run this
once against the live database with Open WebUI STOPPED and the SAME WEBUI_SECRET_KEY the server uses:

    WEBUI_SECRET_KEY=... PYTHONPATH=backend python fork/migrations/sign_compactions.py <webui.db> [--write]

Without --write it only counts. Steps written by users themselves before go-live would be signed too:
the owner accepted that (a forged step needs a ctxproxy key from someone else's chat)."""

import json
import sqlite3
import sys

from open_webui.utils.compaction_steps import ITEM_TYPE, sign


def main(path: str, write: bool) -> None:
    db = sqlite3.connect(path)
    rows = db.execute(
        "SELECT id, chat_id, output FROM chat_message WHERE output LIKE ?", (f'%{ITEM_TYPE}%',)
    ).fetchall()
    changed = steps = 0
    for row_id, chat_id, raw in rows:
        output = json.loads(raw) if isinstance(raw, str) else raw
        touched = False
        for item in output if isinstance(output, list) else []:
            if isinstance(item, dict) and item.get('type') == ITEM_TYPE and item.get('conv'):
                sig = sign(chat_id, item['conv'])
                if sig and item.get('sig') != sig:
                    item['sig'] = sig
                    touched = True
                    steps += 1
        if touched:
            changed += 1
            if write:
                db.execute('UPDATE chat_message SET output = ? WHERE id = ?', (json.dumps(output), row_id))
    if write:
        db.commit()
    print(f'{len(rows)} replies with compaction steps; {steps} steps in {changed} replies '
          f'{"signed" if write else "would be signed (dry run; --write to apply)"}')


if __name__ == '__main__':
    if len(sys.argv) < 2:
        sys.exit(__doc__)
    main(sys.argv[1], '--write' in sys.argv[2:])
