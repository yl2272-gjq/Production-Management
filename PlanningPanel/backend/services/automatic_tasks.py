"""Opt-in local receiver. Planning stays manual; no automatic machine assignment."""
import json
import threading
from backend import database
from backend.runtime_config import get_config, require_isolated_path
from backend.task_receive_core import Receiver, pointer

_worker = None


def hours_changed(conn):
    # Same transaction as the ledger edit; failed previews/imports cannot trigger adoption.
    conn.execute("INSERT INTO config(key,value) VALUES ('auto_receive_hours_revision','1') "
                 "ON CONFLICT(key) DO UPDATE SET value=CAST(value AS INTEGER)+1")
    from backend.services.ledger_mirror import wake
    wake('ledger')


class Guard:
    def __enter__(self):
        self.lock=database.activation_lock(); self.lock.__enter__()
    def __exit__(self,*args): return self.lock.__exit__(*args)


def build(cfg):
    from backend.services import card_import as ci
    root=cfg['share_root']
    require_isolated_path(root,cfg)
    def probe():
        value,digest=pointer(root)
        with database.get_db() as conn:
            epoch=conn.execute('SELECT epoch FROM query_revision WHERE singleton=1').fetchone()[0]
            row=conn.execute("SELECT value FROM config WHERE key='auto_receive_hours_revision'").fetchone()
        return (root,digest,epoch,row[0] if row else '0'),value
    def snapshot():
        with database.get_db() as conn:
            state=ci._source(conn)
            counts={row[0]:row[1] for row in conn.execute("SELECT status,COUNT(*) FROM card_import_operations WHERE management_state='current' GROUP BY status")}
        return {'JJ':dict(state=state['state'],version=state.get('version'),error=state.get('error'),
                          last_success_at=state.get('last_success_at'),counts=counts,
                          issues=(state.get('details') or {}).get('errors',[])[:20])}
    worker=Receiver('PlanningPanel',cfg['publisher_instance_id'],lambda:root,probe,
                    lambda:ci._collect_card_tasks(root),snapshot,Guard())
    return worker


def start():
    global _worker
    cfg=get_config()
    if cfg.get('automatic_task_collection') is not True: return
    if _worker is None: _worker=build(cfg)
    _worker.start()


def stop():
    global _worker
    if _worker: _worker.stop()
    _worker=None


def status(): return _worker.status() if _worker else dict(enabled=False)


def manual(root):
    if _worker and root==get_config()['share_root']:
        outcome=_worker.run(force=True)
        result=dict(outcome['result'] or dict(imported=0,already_imported=0,pending_hours=0,ambiguous=0))
        if outcome['error']:result.update(state='refresh_failed',errors=[outcome['error']])
        return dict(result,automatic_collection={k:v for k,v in outcome.items() if k!='result'})
    return None
