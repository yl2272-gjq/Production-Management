"""Local copy of tools/auto_receive/core.py. Python 3.8; no cross-module runtime dependency."""
import copy
import hashlib
import json
import math
import os
import threading
import time
from uuid import uuid4

MODULE_UNITS = {'PlanningPanel': ('JJ',), 'ReportPanel': ('JJ','HGX','PQ','CG','ZL')}


def safe_path(root, relative):
    base = os.path.realpath(os.path.abspath(root))
    path = os.path.realpath(os.path.join(base, relative))
    if os.path.commonpath((os.path.join(base, '.'), path)) != os.path.normpath(os.path.join(base, '.')):
        raise ValueError('接收状态路径越界')
    return path


def read_json(root, relative):
    with open(safe_path(root, relative), 'rb') as stream:
        raw = stream.read(131073)
    if len(raw) > 131072: raise ValueError('版本或接收状态文件过大')
    value = json.loads(raw.decode('utf-8'))
    if not isinstance(value, dict): raise ValueError('版本或接收状态格式错误')
    return value, hashlib.sha256(raw).hexdigest()


def pointer(root):
    value, digest = read_json(root, 'current.json')
    if (type(value.get('generation')) is not int or value['generation'] < 1 or
            not isinstance(value.get('publication_id'), str) or not value['publication_id']):
        raise ValueError('发布指针身份缺失')
    return value, digest


def write_receipt(root, module, body):
    if module not in MODULE_UNITS: raise ValueError('未知接收模块')
    # Do not recreate a disconnected/missing exchange root.
    with os.scandir(root): pass
    directory = safe_path(root, '接收状态')
    os.makedirs(directory, exist_ok=True)
    target = safe_path(root, '接收状态/'+module+'.json')
    temp = safe_path(root, '接收状态/.'+module+'-'+uuid4().hex+'.tmp')
    try:
        with open(temp, 'xb') as stream:
            stream.write(json.dumps(body, ensure_ascii=False, allow_nan=False).encode('utf-8'))
            stream.flush(); os.fsync(stream.fileno())
        os.replace(temp, target)
    finally:
        if os.path.exists(temp): os.remove(temp)


def read_receipt(root, module, instance, expected, now=None):
    """Display-only evidence; never grants permission to submit or changes a database."""
    now = time.time() if now is None else now
    if not instance: return dict(state='unconfigured', units={})
    try:
        body, _ = read_json(root, '接收状态/'+module+'.json')
        if body.get('format') != 1 or body.get('module') != module or body.get('receiver_instance_id') != instance:
            return dict(state='mismatch', units={})
        stamp = body['updated_at']
        if type(stamp) not in (int,float) or not math.isfinite(stamp) or stamp > now+30:
            raise ValueError('接收端时钟异常')
        units = body['units']
        if not isinstance(units,dict): raise ValueError('接收明细无效')
        selected = {}
        for unit in MODULE_UNITS[module]:
            result = units.get(unit, {})
            if not isinstance(result,dict): raise ValueError('单位接收状态无效')
            version = result.get('version') or {}
            if not isinstance(version,dict):raise ValueError('接收版本无效')
            matches = all(version.get(k)==expected.get(k) and expected.get(k) is not None
                          for k in ('publisher_instance_id','publication_id','generation'))
            selected[unit] = dict(result, reception='received' if matches and result.get('state')=='ok' else 'waiting')
        target=body.get('target') or {}
        if not isinstance(target,dict):raise ValueError('接收目标无效')
        matching_target = all(target.get(k)==expected.get(k) and expected.get(k) is not None
                              for k in ('publication_id','generation'))
        failed = bool(body.get('error')) and (matching_target or body.get('target') is None)
        state = 'failed' if failed else 'received' if all(v['reception']=='received' for v in selected.values()) else 'waiting'
        if now-stamp > 90: state='stale'
        return dict(state=state, units=selected, updated_at=stamp, error=body.get('error') if failed else None,
                    receipt_error=body.get('receipt_error'), duration_ms=body.get('duration_ms'))
    except FileNotFoundError:
        return dict(state='waiting', units={})
    except (OSError,ValueError,TypeError,KeyError) as exc:
        return dict(state='unavailable',units={},error=str(exc)[:400])


class Receiver:
    """One serial worker; explicit requests join an already-running collection."""
    def __init__(self, module, instance, root, probe, adopt, snapshot, guard,
                 clock=time.time):
        self.module=module; self.instance=instance; self.root=root; self.probe=probe
        self.adopt=adopt; self.snapshot=snapshot; self.guard=guard; self.clock=clock
        self.lock=threading.RLock(); self.event=threading.Event(); self.halt=threading.Event()
        self.thread=None; self.signature=None; self.target=None; self.sequence=0
        self.next_try=0; self.failures=0; self.last_receipt=0
        self.error=None; self.receipt_error=None; self.duration_ms=0; self.units={}
        self.result=None

    def status(self):
        return dict(enabled=True, error=self.error, receipt_error=self.receipt_error,
                    duration_ms=self.duration_ms, next_retry_at=self.next_try, units=copy.deepcopy(self.units),result=copy.deepcopy(self.result))

    def run(self, force=False):
        observed=self.sequence
        with self.lock, self.guard:
            if force and observed!=self.sequence: return self.status()
            now=self.clock()
            probing=True
            try:
                if not force and now<self.next_try:
                    signature,target=self.signature,self.target
                else:
                    signature, target=self.probe()
                probing=False
                # Local epoch is part of the signature; a restore cannot reuse success.
                changed=signature!=self.signature
                if force or (now>=self.next_try and (changed or self.error)):
                    self.target=target
                    started=time.monotonic()
                    self.result=self.adopt()
                    self.units=self.snapshot()
                    errors=[v.get('error') or '任务采集失败' for v in self.units.values() if v.get('state')!='ok']
                    if errors: raise ValueError('；'.join(errors))
                    self.signature=signature; self.error=None; self.failures=0; self.next_try=0
                    self.duration_ms=round((time.monotonic()-started)*1000,1)
                    self.sequence+=1; self.last_receipt=0
                else:
                    self.units=self.snapshot()
            except Exception as exc:
                if probing:self.target=None
                if force or now>=self.next_try:
                    prefix = '共享不可用，任务读取失败：' if isinstance(exc, OSError) else '任务读取失败：'
                    self.error = (prefix + str(exc))[:500]
                    self.failures += 1
                    self.next_try=now+(10,30,60)[min(self.failures-1,2)]
                    self.sequence+=1; self.last_receipt=0
                try: self.units=self.snapshot()
                except Exception: self.units={}
            if now-self.last_receipt>=30 or self.receipt_error:
                body=dict(format=1,module=self.module,receiver_instance_id=self.instance,
                          updated_at=now,target=self.target,units=self.units,error=self.error,
                          duration_ms=self.duration_ms,receipt_error=None)
                try:
                    write_receipt(self.root(), self.module, body)
                    self.receipt_error=None; self.last_receipt=now
                except Exception as exc:
                    prefix = '共享不可用，接收状态写入失败：' if isinstance(exc, OSError) else '接收状态写入失败：'
                    self.receipt_error = (prefix + str(exc))[:500]
            return self.status()

    def start(self):
        if self.thread and self.thread.is_alive(): return
        self.halt.clear()
        self.thread=threading.Thread(target=self._loop,name=self.module+'-task-receiver',daemon=True)
        self.thread.start()

    def wake(self): self.event.set()

    def _loop(self):
        while not self.halt.is_set():
            self.run()
            self.event.wait(10); self.event.clear()

    def stop(self):
        self.halt.set(); self.event.set()
        if self.thread: self.thread.join(10)
        if self.thread and self.thread.is_alive(): raise RuntimeError('自动任务采集尚未停止')
        self.thread=None
