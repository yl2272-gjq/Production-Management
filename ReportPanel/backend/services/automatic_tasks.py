"""One service collector for all five units. No human session or reporting authority."""
from backend import database
from backend.runtime_config import get_config, require_isolated_path
from backend.task_receive_core import Receiver, pointer

_worker = None


def build(cfg):
    from backend.services import task_catalog as tc
    def root():
        value=database.get_setting('task_publication_root') or cfg['share_root']
        require_isolated_path(value,cfg)
        return value
    def probe():
        path=root();value,digest=pointer(path)
        return (path,digest,database.DATA_EPOCH),value
    def adopt():
        package=tc._read_cards(root())
        for unit in tc.UNITS:
            tc._refresh_unit_tasks(unit,'automatic',tc._SERVICE_COLLECTOR,package)
    def snapshot():
        return {unit:{key:state.get(key) for key in ('state','version','error','last_success_at')}
                for unit in tc.UNITS for state in [tc.task_status(unit)]}
    return Receiver('ReportPanel',cfg['publisher_instance_id'],root,probe,adopt,snapshot,tc.COLLECTION_LOCK)


def start():
    global _worker
    if get_config().get('automatic_task_collection') is not True: return
    if _worker is None: _worker=build(get_config())
    _worker.start()


def stop():
    global _worker
    if _worker: _worker.stop()
    _worker=None


def status(): return _worker.status() if _worker else dict(enabled=False)


def public_status(unit):
    state=status()
    result={k:v for k,v in state.items() if k not in ('units','result')}
    if result.get('error'):
        result['error']=(state.get('units',{}).get(unit) or {}).get('error') or '自动采集存在异常，请管理员检查'
    return result


def manual(unit):
    if _worker:
        outcome=_worker.run(force=True)
        from backend.services.task_catalog import task_status
        state=task_status(unit)
        return dict(state,ok=state['state']=='ok' and not outcome['error'],automatic_collection=public_status(unit))
    return None


def enqueue():
    if _worker:
        _worker.wake(); return True
    return False


def manual_all():
    if _worker:
        outcome=_worker.run(force=True)
        from backend.services.task_catalog import task_status,UNITS
        return {u:dict(task_status(u),ok=outcome['units'].get(u,{}).get('state')=='ok' and not outcome['error']) for u in UNITS}
    return None
