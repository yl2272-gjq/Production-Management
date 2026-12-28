"""Read-only JJ completion hints; no local revision or publication writes."""
import hashlib
import json
import re
from decimal import Decimal,InvalidOperation,localcontext
from datetime import datetime
from pathlib import Path
import threading
import time
from backend import database
from backend.runtime_config import get_config
from backend.exchange_v2 import read_publication


# Dashboard/backend/catalog_data.quantity, unchanged numeric validation.
def quantity(value,positive=False):
    if not isinstance(value,str) or not re.fullmatch(r'(?:0|[1-9][0-9]*)(?:\.[0-9]*[1-9])?',value):
        raise ValueError('数量必须是规范十进制字符串')
    try:result=Decimal(value)
    except InvalidOperation:raise ValueError('数量无效')
    if not result.is_finite() or result<0 or (positive and result==0):raise ValueError('数量必须是非负有限值，卡量必须大于零')
    return result


# Dashboard/backend/catalog_data.py::total, SHA256
# B7976BA9A9D5370DFDCC4315BBF8F476A6E84011CE01CF4B727CC18D8C8B70C0
def _total(values):
    values=list(values)
    with localcontext() as ctx:
        ctx.prec=32+sum(len(v.as_tuple().digits)+abs(v.as_tuple().exponent) for v in values)
        return sum(values,Decimal(0))


def _read_sqlite(*args):
    from backend.services.jj_package_reader import _read_sqlite as read
    return read(*args)


_ids=frozenset();_digest=None;_binding=None;_data=None
# The actual:JJ successful watermark survives read failures and local DB restores.
# Memory only: never dirty plan_revision or trigger publication.
_watermark=None
_state=dict(state='never',read_at=None,version=None,error=None)
_lock=threading.RLock();_refresh_lock=threading.Lock();_worker_lock=threading.Lock();_wake=threading.Event();_stop=threading.Event();_worker_thread=None


def _satisfied(rows,coverage,quantities):
    covered=set();qualified={}
    for c in coverage:
        if c['channel']=='quality' and c['available']==1 and c['status'] in ('ok','refresh_failed'):
            covered.update(json.loads(c['covered_card_op_ids_json']))
    for r in rows:
        if r['unit_code']=='JJ' and r['channel']=='quality' and not r['voided']:
            qualified.setdefault(r['card_op_id'],[]).append(Decimal(str(r['qualified_qty'] or 0)))
    return frozenset(i for i,values in qualified.items() if i in covered and i in quantities and _total(values)>=Decimal(str(quantities[i])))


def refresh(now=None):
    global _ids,_digest,_binding,_state,_data,_watermark
    with _refresh_lock:
        try:
            cfg=get_config();root=Path(cfg['share_root'])
            with database.read_db() as db:
                epoch=db.execute('SELECT epoch FROM query_revision WHERE singleton=1').fetchone()[0]
                cards=[dict(r) for r in db.execute('SELECT o.card_op_id,c.card_json FROM card_import_operations o JOIN card_import_cards c ON c.sfc=o.sfc')]
            quantities={r['card_op_id']:json.loads(r['card_json'])['quantity'] for r in cards}
            binding=(database.DB_PATH,epoch,str(root))
            pointer=root/'报工数据/JJ/current.json'
            digest=hashlib.sha256(pointer.read_bytes()).hexdigest()
            with _lock:
                if _binding==binding and digest==_digest and _state['state']=='ok':
                    _ids=_satisfied(_data['rows'],_data['coverage'],quantities)
                    return dict(_state,unchanged=True)
            package=read_publication(str(root),'报工数据/JJ/current.json')
            manifest=package['manifest']
            # Dashboard/source_cache.py::_version and _refresh (actual:JJ).
            version={k:manifest.get(k) for k in ('publisher','publisher_instance_id','publication_id','generation','published_at')}
            old=_watermark
            if old:
                previous=old['version']
                if (previous['publisher'],previous['publisher_instance_id']) != (version['publisher'],version['publisher_instance_id']):
                    raise ValueError('来源实例变化、代次倒退或同代次换发布号；请核查来源绑定')
                if version['generation']<previous['generation']:
                    raise ValueError('来源实例变化、代次倒退或同代次换发布号；请核查来源绑定')
                if version['generation']==previous['generation'] and version['publication_id']!=previous['publication_id']:
                    raise ValueError('来源实例变化、代次倒退或同代次换发布号；请核查来源绑定')
            temp=Path(cfg.get('temp_dir') or cfg['data_dir']);temp.mkdir(parents=True,exist_ok=True)
            data=_read_sqlite(package,'actual','JJ',str(temp))
            checksums={entry['path']:entry['sha256'] for entry in manifest.get('files',[])}
            if old and version['generation']==old['version']['generation']:
                if old['checksums'] not in (None,checksums):
                    raise ValueError('同一不可变发布号的文件内容改变')
                if version!=old['version'] or data!=old['data']:
                    raise ValueError('同一不可变发布号的内容或元数据改变')
            if digest!=hashlib.sha256(pointer.read_bytes()).hexdigest():
                raise ValueError('采集期间来源更新，下一轮重试')
            ids=_satisfied(data['rows'],data['coverage'],quantities)
            _watermark=dict(version=version,checksums=checksums,data=data)
            with _lock:
                _ids=ids;_data=data
                _state=dict(state='ok',read_at=datetime.now().astimezone().isoformat(),version=package['manifest']['generation'],error=None)
                _digest=digest;_binding=binding
        except Exception as exc:
            from backend.services.backup_service import _safe_error
            with _lock:
                _ids=frozenset();_digest=None;_data=None
                _state=dict(state='failed',read_at=None,version=None,error='报工读取失败：'+_safe_error(exc))
        return status()


def satisfied_ids():
    with _lock:return _ids


def status():
    with _lock:return dict(_state,satisfied_card_op_ids=sorted(_ids))


def register_satisfied_filter(db, ids=None):
    ids = satisfied_ids() if ids is None else ids
    db.create_function('p2_jj_satisfied',1,lambda value:int(value in ids))


def _worker():
    while not _stop.is_set():
        refresh(time.time());_wake.wait(60);_wake.clear()


def start():
    global _worker_thread
    with _worker_lock:
        if _worker_thread and _worker_thread.is_alive():return
        _stop.clear();_wake.clear();_worker_thread=threading.Thread(target=_worker,name='jj-actuals',daemon=True);_worker_thread.start()


def stop(timeout=10):
    global _worker_thread
    with _worker_lock:
        _stop.set();_wake.set()
        if _worker_thread:_worker_thread.join(timeout=timeout)
        if _worker_thread and _worker_thread.is_alive():raise RuntimeError('报工读取任务尚未停止')
        _worker_thread=None
