"""确认二号机只读影子事件，模拟一号机已接收并提交事件。"""
from __future__ import annotations
import argparse, json
from pathlib import Path
from outbox import Outbox

p=argparse.ArgumentParser();p.add_argument('--batch',required=True);a=p.parse_args()
path=Path.home()/'Documents/Codex/SPD-batches'/a.batch/'p0-browser-readonly/outbox.sqlite3'
out=Outbox(path)
try:
    pending=out.pending()
    for item in pending:
        out.mark_committed(item['event_id'],'event_committed')
    print(json.dumps({'before':len(pending),'after':out.uncommitted_count(),'event_ids':[x['event_id'] for x in pending]},ensure_ascii=False))
finally: out.close()
