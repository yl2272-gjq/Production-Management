"""Local snapshot consumer with explicit full collection and pointer checks. Independent durable states; no shared DB access."""
import json
import hashlib
import os
import sqlite3
import tempfile
import threading
from collections import OrderedDict
from copy import deepcopy
from datetime import datetime, timezone, timedelta
from pathlib import Path
from uuid import uuid4
from backend.first_article_contract import KEY as FIRST_ARTICLE_KEY
from backend.catalog_data import UNITS, quantity, validate_catalog, build_card_summary
from backend.exchange_v1 import _safe_file, read_publication, PublicationError, immutable_card_projection, card_assignment_evidence, validate_card_projection
from backend.exchange_v2 import read_publication,compare_lifecycle,INITIAL
from backend.control_store import ControlStore
from backend.capacity_contract import validate as validate_capacity
from backend import auto_collect

_LOCK = threading.RLock()
_REFRESH_LOCK = threading.Lock()
_PARSED_LOCK = threading.RLock()
_PARSED = OrderedDict()
_PARSED_LIMIT = 128
STATES = ('ok', 'never_connected', 'refresh_failed', 'unsupported')
_COVERAGE_COLUMNS = ('source_kind','unit_code','channel','status','last_success_publication_id',
                     'last_success_at','covered_card_op_ids_json','available')
_PLAN_COLUMNS = ('plan_item_id','card_op_id','source_kind','quantity','work_type','machine_id','machine_name',
                 'start_at','end_at','state','frozen','hours_source','task_publication_id','task_generation')
_ACTUAL_COLUMNS = ('record_id','card_op_id','unit_code','channel','production_qty','qualified_qty','scrap_qty',
                   'recorded_at','revision','voided','task_publication_id','task_generation')

class CacheError(RuntimeError):
    """Local cache failure; never silently forget source bindings."""

def timestamp():
    return datetime.now(timezone(timedelta(hours=8))).isoformat(timespec='microseconds')

def _empty():
    return dict(state='never_connected', version=None, last_success_at=None, last_attempt_at=None,
                snapshot_collected_at=None, last_refresh_changed=False,
                error=None, available=False, data={})

def _version(manifest):
    return {k:manifest[k] for k in ('publisher','publisher_instance_id','publication_id','generation','published_at')}

def _read_sqlite(package, kind, unit, data_dir):
    expected = 'PlanningPanel' if kind == 'plan' else 'ReportPanel'
    m = package['manifest']
    if m['publisher'] != expected or m.get('unit_code',unit) != unit or len(package['files']) != 1:
        raise ValueError('来源发布者/单位/文件数不符')
    name, raw = next(iter(package['files'].items()))
    prefix = ('计划/' if kind == 'plan' else '报工数据/') + unit + '/versions/'
    if not name.startswith(prefix) or not name.endswith('.db'):
        raise ValueError('交换库路径角色不符')
    fd, path = tempfile.mkstemp(prefix='validate-', suffix='.db', dir=data_dir)
    try:
        with os.fdopen(fd, 'wb') as f:
            f.write(raw)
        con = sqlite3.connect(Path(path).as_uri() + '?mode=ro', uri=True)
        con.row_factory = sqlite3.Row
        try:
            con.execute('PRAGMA query_only=ON')
            if con.execute('PRAGMA quick_check').fetchone()[0] != 'ok':
                raise ValueError('SQLite完整性检查失败')
            table = 'PlanRow' if kind == 'plan' else 'ActualRow'
            schema=m['schema_version']
            tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if tables != {table, 'Coverage', 'PackageMeta'} | ({'PlanOperationState' if kind=='plan' else 'ChannelState'} if schema==2 else set()):
                raise PublicationError('invalid_schema','必须是仅含白名单交换表的库')
            columns = _PLAN_COLUMNS if kind == 'plan' else _ACTUAL_COLUMNS
            if schema==2 and kind=='plan':columns+=('lifecycle_revision','last_planned_machine_id','last_planned_machine_name','last_planned_start_at','last_planned_end_at')
            required_tables=[(table,columns),('Coverage',_COVERAGE_COLUMNS),('PackageMeta',('key','value'))]
            if schema==2:required_tables.append(('PlanOperationState',('card_op_id','management_state','revision','task_publication_id','task_generation')) if kind=='plan' else ('ChannelState',('unit_code','channel','enabled','changed_at')))
            for t, required in required_tables:
                if {r[1] for r in con.execute('PRAGMA table_info(%s)' % t)} != set(required):
                    raise PublicationError('invalid_schema','交换表字段不符: ' + t)
            rows = [dict(r) for r in con.execute('SELECT * FROM ' + table)]
            coverage = [dict(r) for r in con.execute('SELECT * FROM Coverage')]
            meta = {r['key']:json.loads(r['value']) for r in con.execute('SELECT * FROM PackageMeta')}
            if type(meta.get('schema_version')) is not int or meta['schema_version'] != schema or meta.get('unit_code') != unit:
                raise PublicationError('invalid_schema','交换库元数据版本/单位不符')
            if kind=='plan':
                from backend.calendar_contract import validate as validate_calendar
                validate_calendar(meta)
            else:
                from backend.first_article_contract import validate as validate_first_article
                validate_first_article(meta,unit,meta.get('task_version'))
            channels = ('plan',) if kind == 'plan' else (('production','quality') if unit in UNITS[:3] else ('direct',))
            seen = set()
            for c in coverage:
                if (c['source_kind'] != kind or c['unit_code'] != unit or c['channel'] not in channels
                        or c['channel'] in seen or c['status'] not in STATES or c['available'] not in (0,1)):
                    raise ValueError('覆盖声明无效')
                seen.add(c['channel'])
                ids = json.loads(c['covered_card_op_ids_json'])
                if not isinstance(ids,list) or any(not isinstance(i,str) or len(i)!=64 for i in ids) or len(set(ids)) != len(ids):
                    raise ValueError('覆盖身份无效')
                c['covered_card_op_ids'] = ids
                if not c['available'] and ids:
                    raise PublicationError('coverage_invalid','不可用通道不能声明覆盖')
            unique = set()
            for r in rows:
                identity = r['plan_item_id'] if kind == 'plan' else r['record_id']
                if not isinstance(identity,str) or not identity or identity in unique:
                    raise ValueError('记录身份重复或无效')
                unique.add(identity)
                if kind == 'plan':
                    quantity(r['quantity'], True)
                    if (r['source_kind'] not in ('card','legacy') or r['state'] not in (('pending','assigned','hold','completed','deleted') if schema==2 else ('pending','assigned','hold'))
                            or (r['source_kind']=='legacy') != (r['card_op_id'] is None) or r['frozen'] not in (0,1)):
                        raise ValueError('计划状态或来源身份无效')
                    if r['state'] == 'assigned' and not all(r[k] for k in ('machine_id','start_at','end_at')):
                        raise ValueError('已安排计划缺设备或时间')
                else:
                    for k in ('production_qty','qualified_qty','scrap_qty'):
                        quantity(r[k])
                    if (r['unit_code'] != unit or r['channel'] not in channels or type(r['revision']) is not int
                            or r['revision'] < 1 or r['voided'] not in (0,1)):
                        raise ValueError('实际通道/版本/单位无效')
                    if r['channel']=='production' and (r['qualified_qty']!='0' or r['scrap_qty']!='0'):
                        raise ValueError('生产通道不能代替检验')
                    if r['channel']=='quality' and r['production_qty']!='0':
                        raise ValueError('检验通道不能累计生产')
                if r['card_op_id'] is not None and (not isinstance(r['card_op_id'],str) or len(r['card_op_id']) != 64):
                    raise ValueError('卡工序引用无效')
            result=dict(rows=rows, coverage=coverage, meta=meta)
            if kind=='plan':validate_capacity(meta,rows)
            if schema==2:
                result['operation_states' if kind=='plan' else 'channel_states']=[dict(r) for r in con.execute('SELECT * FROM '+('PlanOperationState' if kind=='plan' else 'ChannelState'))]
                from backend.exchange_rows import validate_v2
                validate_v2(result,kind,unit,m)
            return result
        finally:
            con.close()
    finally:
        os.unlink(path)

DERIVED = ('first_article_retained', 'regression_warnings')


def snapshot_id(sources):
    return hashlib.sha256(json.dumps(sources, sort_keys=True, ensure_ascii=False).encode('utf-8')).hexdigest()


def data_version(sources):
    """Adopted data and display state only; collection/check clocks are excluded."""
    def facts(source):
        return dict(version=source.get('version'), state=source.get('state'),
                    available=source.get('available'), code=source.get('code'),
                    regression=source.get('regression_warnings'), retained=source.get('first_article_retained'))
    items = {key: facts(sources[key]) for key in ('card', 'plan')}
    items.update({'actual:' + unit: facts(state) for unit, state in sources['actual'].items()})
    return hashlib.sha256(json.dumps(items, sort_keys=True, ensure_ascii=False).encode('utf-8')).hexdigest()


def refresh_in_progress():
    return _REFRESH_LOCK.locked()


def _derived(key, previous_state, current, same_generation):
    """Display-only facts computed at collection time; never compared as package content."""
    previous = previous_state['data']
    if same_generation:
        return {k: previous[k] for k in DERIVED if k in previous}
    result = {}
    if not key.startswith('actual:') or not previous_state.get('available'):
        return result

    def shrink(old_rows, new_rows):
        old = {r['record_id']: r['revision'] for r in old_rows}
        new = {r['record_id']: r['revision'] for r in new_rows}
        return len(set(old) - set(new)), sum(1 for k, v in old.items() if k in new and new[k] < v)

    warnings = dict(zip(('actual_missing', 'actual_revision_back'), shrink(previous.get('rows', []), current['rows'])))
    old_ext = previous.get('meta', {}).get(FIRST_ARTICLE_KEY)
    if old_ext is None:
        old_ext = (previous.get('first_article_retained') or {}).get('ext')
    new_ext = current['meta'].get(FIRST_ARTICLE_KEY)
    fa = shrink(old_ext['records'], new_ext['records']) if old_ext and new_ext else (0, 0)
    warnings.update(first_article_missing=fa[0], first_article_revision_back=fa[1])
    if any(warnings.values()):
        result['regression_warnings'] = dict(warnings, compared_generation=previous_state['version']['generation'])
    if key == 'actual:JJ' and new_ext is None:
        if FIRST_ARTICLE_KEY in previous.get('meta', {}):
            times = previous.get('meta', {}).get('source_times')
            result['first_article_retained'] = dict(ext=old_ext, as_of=times.get('qc') if isinstance(times, dict) else None,
                                                    collected_at=previous_state.get('snapshot_collected_at'))
        elif previous.get('first_article_retained'):
            result['first_article_retained'] = previous['first_article_retained']
    return result

class SourceCache:
    def __init__(self, data_dir, roots):
        self.data_dir = data_dir
        self.path = os.path.join(data_dir, 'source_cache.db')
        self.roots = roots
        self.control=ControlStore(data_dir)

    def backup_recovery(self,target):
        from backend.control_recovery import backup
        return backup(self,target)

    def preview_recovery(self,package):
        from backend.control_recovery import preview
        return preview(self,package)

    def restore_recovery(self,package,token,actor):
        from backend.control_recovery import restore
        return restore(self,package,token,actor)

    def _parsed_state(self, key, raw):
        # Content digest detects writes from other processes as well as _save().
        cache_key = (os.path.realpath(self.path), key)
        digest = hashlib.sha256(raw.encode('utf-8')).digest()
        with _PARSED_LOCK:
            cached = _PARSED.get(cache_key)
            if cached and cached[0] == digest:
                _PARSED.move_to_end(cache_key)
                return cached[1]
            state = json.loads(raw)
            required=('state','version','last_success_at','last_attempt_at','error','available','data')
            if (not isinstance(state,dict) or any(k not in state for k in required)
                    or state['state'] not in STATES or type(state['available']) is not bool
                    or not isinstance(state['data'],dict)):
                raise ValueError('缓存快照结构无效')
            version=state['version']
            if (version is not None and (not isinstance(version,dict) or any(k not in version for k in
                    ('publisher','publisher_instance_id','publication_id','generation','published_at')))) or (state['available'] and version is None):
                raise ValueError('缓存来源版本结构无效')
            data=state['data']
            if not isinstance(data.get('meta',{}),dict):
                raise ValueError('缓存元数据结构无效')
            if not isinstance(data.get('rows',[]),list) or not isinstance(data.get('cards',[]),list):
                raise ValueError('缓存数据集合结构无效')
            if key=='plan':validate_capacity(data.get('meta',{}),data.get('rows',[]))
            covers=data.get('coverage',[])
            if not isinstance(covers,list) or any(not isinstance(c,dict) or any(k not in c for k in _COVERAGE_COLUMNS+('covered_card_op_ids',))
                    or not isinstance(c['covered_card_op_ids'],list) for c in covers):
                raise ValueError('缓存覆盖声明结构无效')
            state.setdefault('snapshot_collected_at',None)
            state.setdefault('last_refresh_changed',False)
            _PARSED[cache_key] = (digest, state)
            _PARSED.move_to_end(cache_key)
            while len(_PARSED) > _PARSED_LIMIT: _PARSED.popitem(last=False)
            return state

    def _states(self, with_tokens=False, keys=None):
        tokens={}
        states = {k:_empty() for k in (keys if keys is not None else ('card','plan') + tuple('actual:'+u for u in UNITS))}
        if os.path.exists(self.path):
            con = None
            try:
                # Only the LOCAL cache may recover a hot rollback journal.
                # mode=rw cannot create a DB if it disappears during the check.
                con = sqlite3.connect(Path(self.path).resolve().as_uri()+'?mode=rw', uri=True, timeout=5)
                raw_rows=con.execute('SELECT source,value FROM SourceSnapshot' + (' WHERE source IN (' + ','.join('?' for _ in states) + ')' if keys is not None else ''), tuple(states) if keys is not None else ()).fetchall()
                con.close();con=None
                tokens=dict(raw_rows)
                states.update({k:self._parsed_state(k,v) for k,v in raw_rows})
            except (sqlite3.Error, ValueError, TypeError) as exc:
                raise CacheError('本地看板缓存无法恢复或读取；已保留缓存及来源绑定。请停止服务、保全缓存和日志后核查，勿删除后直接重新绑定。原因：'+str(exc)) from exc
            finally:
                if con is not None: con.close()
        return (states,tokens) if with_tokens else states

    def _public(self, key, state):
        result={a:b for a,b in state.items() if a not in ('data','checksums')}
        result['channels']={c['channel']:dict(status=c['status'],available=c['available'],
            covered_count=len(c['covered_card_op_ids']),last_success_at=c['last_success_at'])
            for c in state['data'].get('coverage',[])}
        for c in state['data'].get('channel_states',[]):result['channels'][c['channel']].update(enabled=c['enabled'],changed_at=c['changed_at'])
        result['source_times']=state['data'].get('meta',{}).get('source_times')
        result['task_version']=state['data'].get('meta',{}).get('task_version')
        result['regression_warnings']=state['data'].get('regression_warnings')
        kept=state['data'].get('first_article_retained')
        result['first_article_retained']=dict(as_of=kept.get('as_of'),collected_at=kept.get('collected_at')) if kept else None
        result['source_path']=self.roots['actual' if key.startswith('actual:') else key]
        return deepcopy(result)

    def _public_states(self, states):
        return self._decorate(dict(card=self._public('card',states['card']),plan=self._public('plan',states['plan']),
                    actual={u:self._public('actual:'+u,states['actual:'+u]) for u in UNITS}))

    def _decorate(self,public):
        self._merge_checks(dict(card=public['card'],plan=public['plan'],**{'actual:'+u:public['actual'][u] for u in UNITS}))
        try:versions=self.control.versions()
        except (sqlite3.Error,OSError,ValueError) as exc:raise CacheError('控制库读取失败，保全后核查：'+str(exc)) from exc
        for key,value in [('card',public['card']),('plan',public['plan'])]+[('actual:'+u,public['actual'][u]) for u in UNITS]:
            value['cache_lagging']=key in versions and versions[key]!=value['version']
            if value['cache_lagging']:value['cache_warning']='展示缓存落后，需重新采集'
            card=public['card']['version'];task=value.get('task_version')
            comparable=bool(isinstance(task,dict) and task.get('publisher_instance_id') and type(task.get('generation')) is int)
            value['task_catalog_comparison_unknown']=bool(task and not comparable)
            value['task_catalog_lagging']=bool(card and comparable and task['publisher_instance_id']==card['publisher_instance_id'] and task['generation']<card['generation'])
        return public

    def _save(self, key, state, expected=None, check_expected=False):
        raw=json.dumps(state,ensure_ascii=False,allow_nan=False)
        public=self._public(key,state);public.pop('source_path',None)
        metadata=json.dumps(public,ensure_ascii=False,allow_nan=False)
        con=None
        try:
            os.makedirs(self.data_dir, exist_ok=True)
            with _LOCK:
                con=sqlite3.connect(self.path)
                con.execute('BEGIN IMMEDIATE')
                con.execute('CREATE TABLE IF NOT EXISTS SourceSnapshot(source TEXT PRIMARY KEY,value TEXT NOT NULL)')
                con.execute('CREATE TABLE IF NOT EXISTS SourceStatus(source TEXT PRIMARY KEY,value TEXT NOT NULL)')
                for action in ('INSERT','UPDATE','DELETE'):
                    field='OLD' if action=='DELETE' else 'NEW'
                    con.execute('CREATE TRIGGER IF NOT EXISTS r42_status_'+action+' AFTER '+action+' ON SourceSnapshot BEGIN DELETE FROM SourceStatus WHERE source='+field+'.source; END')
                current=con.execute('SELECT value FROM SourceSnapshot WHERE source=?',(key,)).fetchone()
                if check_expected and (current[0] if current else None)!=expected:
                    raise CacheError('本地来源快照在核对期间变化，保留更新结果，请重试采集')
                con.execute('INSERT OR REPLACE INTO SourceSnapshot VALUES (?,?)',(key,raw))
                con.execute('INSERT OR REPLACE INTO SourceStatus VALUES (?,?)',(key,metadata))
                round_info=state.get('round')
                if round_info:
                    self._write_round(con, key, round_info)
                    self._write_check(con, key, round_info, state['last_attempt_at'])
                con.commit()
                with _PARSED_LOCK: _PARSED.pop((os.path.realpath(self.path), key), None)
        except (sqlite3.Error,OSError) as exc:
            raise CacheError('本地看板缓存写入失败；已保留上次已提交快照及来源绑定。请检查本地磁盘、权限及服务日志后重试。原因：'+str(exc)) from exc
        finally:
            if con is not None:con.close()

    def states(self):
        if not os.path.exists(self.path):return self._public_states({k:_empty() for k in ('card','plan')+tuple('actual:'+u for u in UNITS)})
        con=None
        try:
            con=sqlite3.connect(Path(self.path).resolve().as_uri()+'?mode=rw',uri=True,timeout=5)
            if con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='SourceStatus'").fetchone():
                rows=con.execute('SELECT source,value FROM SourceStatus').fetchall()
                count=con.execute('SELECT COUNT(*) FROM SourceSnapshot').fetchone()[0]
                if len(rows)!=count:
                    con.close();con=None
                    states,tokens=self._states(with_tokens=True)
                    for key in tokens:self._save(key,states[key],tokens[key],True)
                    return self._public_states(states)
                con.close();con=None
                public={k:self._public(k,_empty()) for k in ('card','plan')+tuple('actual:'+u for u in UNITS)}
                for key,raw in rows:
                    value=json.loads(raw)
                    if not isinstance(value,dict) or value.get('state') not in STATES or 'channels' not in value or 'version' not in value:
                        raise CacheError('本地缓存摘要损坏，请保全后核查')
                    value['source_path']=self.roots['actual' if key.startswith('actual:') else key];public[key]=value
                return self._decorate(dict(card=public['card'],plan=public['plan'],actual={u:public['actual:'+u] for u in UNITS}))
            con.close();con=None
            # One-time legacy upgrade retains the full original snapshots.
            states,tokens=self._states(with_tokens=True)
            for key in tokens:self._save(key,states[key],tokens[key],True)
            return self._public_states(states)
        except (sqlite3.Error,OSError,ValueError,TypeError,KeyError) as exc:
            raise CacheError('本地看板缓存无法恢复或读取；已保留缓存及来源绑定。请停止服务、保全缓存和日志后核查，勿删除后直接重新绑定。原因：'+str(exc)) from exc
        finally:
            if con is not None:con.close()

    @staticmethod
    def _write_round(con, key, info):
        con.execute('CREATE TABLE IF NOT EXISTS CollectionRound(id TEXT NOT NULL,source TEXT NOT NULL,started_at TEXT NOT NULL,result TEXT NOT NULL,PRIMARY KEY(id,source))')
        if 'trigger' not in {r[1] for r in con.execute('PRAGMA table_info(CollectionRound)')}:
            con.execute("ALTER TABLE CollectionRound ADD COLUMN trigger TEXT NOT NULL DEFAULT 'manual'")
        con.execute('INSERT OR REPLACE INTO CollectionRound(id,source,started_at,result,trigger) VALUES (?,?,?,?,?)',
                    (info['id'], key, info['started_at'], info['result'], info.get('trigger', 'manual')))

    @staticmethod
    def _write_check(con, key, info, checked_at):
        con.execute('CREATE TABLE IF NOT EXISTS SourceCheck(source TEXT PRIMARY KEY,value TEXT NOT NULL)')
        value = dict(checked_at=checked_at, round_id=info['id'], round_started_at=info['started_at'],
                     trigger=info.get('trigger', 'manual'), result=info['result'])
        con.execute('INSERT OR REPLACE INTO SourceCheck VALUES (?,?)', (key, json.dumps(value, ensure_ascii=False)))

    def _save_check(self, key, info):
        con = None
        try:
            with _LOCK:
                con = sqlite3.connect(self.path)
                con.execute('BEGIN IMMEDIATE')
                self._write_round(con, key, info)
                self._write_check(con, key, info, timestamp())
                con.commit()
        except (sqlite3.Error, OSError) as exc:
            raise CacheError('本地版本检查写入失败；已保留上次快照，请核查：' + str(exc)) from exc
        finally:
            if con is not None: con.close()

    def _merge_checks(self, public):
        if not os.path.exists(self.path): return public
        con = None
        try:
            con = sqlite3.connect(Path(self.path).resolve().as_uri() + '?mode=rw', uri=True, timeout=5)
            if con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='SourceCheck'").fetchone():
                for key, raw in con.execute('SELECT source,value FROM SourceCheck'):
                    check = json.loads(raw)
                    state = public.get(key)
                    if state and check['result'] == 'unchanged' and state['state'] == 'ok' and check['checked_at'] > (state.get('last_success_at') or ''):
                        state.update(last_success_at=check['checked_at'], last_refresh_changed=False,
                                     round=dict(id=check['round_id'], started_at=check['round_started_at'],
                                                trigger=check['trigger'], result='unchanged'))
        except (sqlite3.Error, OSError, ValueError, KeyError, TypeError) as exc:
            raise CacheError('本地版本检查读取失败；已保留缓存，请保全后核查：' + str(exc)) from exc
        finally:
            if con is not None: con.close()
        return public

    def _status_metadata(self):
        # Do not use states(): its legacy repair path may parse large snapshots.
        public = {key: self._public(key, _empty()) for key in ('card', 'plan') + tuple('actual:' + u for u in UNITS)}
        if os.path.exists(self.path):
            con = None
            try:
                con = sqlite3.connect(Path(self.path).resolve().as_uri() + '?mode=rw', uri=True, timeout=5)
                if con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='SourceStatus'").fetchone():
                    for key, raw in con.execute('SELECT source,value FROM SourceStatus'):
                        value = json.loads(raw)
                        if key not in public or not isinstance(value, dict) or value.get('state') not in STATES:
                            raise ValueError('本地缓存摘要损坏')
                        public[key] = value
            except (sqlite3.Error, OSError, ValueError, TypeError) as exc:
                raise CacheError('本地看板缓存摘要读取失败；已保留缓存，请保全后核查：' + str(exc)) from exc
            finally:
                if con is not None: con.close()
        return self._merge_checks(public)

    def version_info(self):
        public = self._status_metadata()
        sources = dict(card=public['card'], plan=public['plan'], actual={u: public['actual:' + u] for u in UNITS})
        rounds = [s['round'] for s in public.values() if s.get('round')]
        latest = max(rounds, key=lambda r: r['started_at']) if rounds else None
        return dict(data_version=data_version(sources), round=latest, refresh_in_progress=refresh_in_progress(),
                    auto_collect=auto_collect.status())

    def snapshots(self):
        s=self._states()
        return deepcopy(dict(card=s['card']['data'],plan=s['plan']['data'],actual={u:s['actual:'+u]['data'] for u in UNITS}))

    @staticmethod
    def _pointer(key):
        return 'current.json' if key == 'card' else '计划/JJ/current.json' if key == 'plan' else '报工数据/' + key.split(':')[1] + '/current.json'

    def _pointer_sha256(self, key):
        kind = 'actual' if key.startswith('actual:') else key
        root = self.roots[kind]
        if not root: raise ValueError('未配置来源根目录')
        try:
            with open(_safe_file(root, self._pointer(key)), 'rb') as stream:
                return hashlib.sha256(stream.read()).hexdigest()
        except OSError as exc:
            raise PublicationError('incomplete', self._pointer(key) + ': ' + str(exc)) from exc

    def refresh_sources(self, keys=None, force=False, trigger='manual'):
        # Manual waits; automatic rounds never overlap any existing collection.
        if not _REFRESH_LOCK.acquire(blocking=trigger == 'manual'):
            return dict(skipped=True)
        try:
            keys = list(keys) if keys is not None else ['card', 'plan'] + ['actual:' + u for u in UNITS]
            return self._refresh(keys, dict(id=str(uuid4()), started_at=timestamp(), trigger=trigger), trigger, force)
        finally:
            _REFRESH_LOCK.release()

    def check_sources(self, trigger='scheduled'):
        if not _REFRESH_LOCK.acquire(blocking=False): return dict(skipped=True)
        try:
            public = self._status_metadata()
            info = dict(id=str(uuid4()), started_at=timestamp(), trigger=trigger)
            changed = []
            for key, state in public.items():
                try: digest = self._pointer_sha256(key)
                except (OSError, ValueError, TypeError): digest = None
                if digest and state['state'] == 'ok' and digest == state.get('pointer_sha256'):
                    self._save_check(key, dict(info, result='unchanged'))
                else:
                    changed.append(key)
            if changed: self._refresh(changed, info, trigger, False)
            after = self._status_metadata()
            return dict(changed_keys=changed, round=info,
                        failed_keys=[key for key, state in after.items()
                                     if state['state'] != 'ok' and not state.get('details', {}).get('not_published')])
        finally:
            _REFRESH_LOCK.release()

    def _refresh(self, keys, round_info, trigger, force):
        s,tokens=self._states(with_tokens=True, keys=keys)
        public = self._status_metadata()
        for key, old_state in s.items():
            # A failed full read must retain the latest successful pointer check time.
            checked = public[key].get('last_success_at')
            if checked and checked > (old_state.get('last_success_at') or ''):
                s[key] = dict(old_state, last_success_at=checked)
        try:
            for key,old_state in s.items():
                if old_state['version'] and self.control.get(key) is None:
                    # Validate migrated card memory; damaged evidence cannot initialize control.
                    if key=='card':
                        for card in old_state['data']['cards']:validate_card_projection(card)
                    self.control.adopt(key,old_state['version'],old_state.get('schema_version',1),old_state.get('checksums',{}),old_state['data'],legacy=True)
        except (sqlite3.Error,OSError,ValueError,KeyError) as exc:raise CacheError('旧缓存控制迁移失败，保全核查：'+str(exc)) from exc
        for key in s:
            kind='actual' if key.startswith('actual:') else key
            unit=key.split(':')[1] if kind=='actual' else 'JJ'
            pointer=self._pointer(key)
            state=dict(s[key],last_attempt_at=timestamp(),last_refresh_changed=False,round=dict(round_info,result='failed'))
            try:
                root=self.roots[kind]
                if not root: raise ValueError('未配置来源根目录')
                before = self._pointer_sha256(key)
                part=read_publication(root,pointer)
                manifest=part['packages'][0]['manifest'] if kind=='card' else part['manifest']
                version=_version(manifest)
                old=state['version']
                if old:
                    if (old['publisher'],old['publisher_instance_id']) != (version['publisher'],version['publisher_instance_id']):
                        raise PublicationError('source_mismatch','来源实例变化、代次倒退或同代次换发布号；请核查来源绑定')
                    if version['generation']<old['generation']:
                        raise PublicationError('generation_rollback','来源实例变化、代次倒退或同代次换发布号；请核查来源绑定')
                    if version['generation']==old['generation'] and version['publication_id']!=old['publication_id']:
                        raise PublicationError('publication_conflict','来源实例变化、代次倒退或同代次换发布号；请核查来源绑定')
                os.makedirs(self.data_dir,exist_ok=True)
                data=validate_catalog(part) if kind=='card' else _read_sqlite(part,kind,unit,self.data_dir)
                checksums={name: entry['sha256'] for pkg in (part['packages'] if kind=='card' else [part])
                           for name,entry in ((e['path'],e) for e in pkg['manifest']['files'])}
                if old and version['generation']==old['generation'] and state.get('checksums') not in (None,checksums):
                    raise ValueError('同一不可变发布号的文件内容改变')
                previous_data={k:v for k,v in state['data'].items() if k not in DERIVED}
                if old and kind=='card' and state.get('schema_version',1)==1:
                    # Old successful caches contain full archive objects;
                    # compare their V1 projection without requiring a new source publication.
                    previous_data=dict(cards=[validate_card_projection(c) for c in previous_data['cards']])
                if old and version['generation']==old['generation'] and (version!=old or data!=previous_data):
                    raise ValueError('同一不可变发布号的内容或元数据改变')
                if old and kind=='card':
                    previous={c['sfc']:c for c in state['data']['cards']}
                    current={c['sfc']:c for c in data['cards']}
                    if any(k not in current or immutable_card_projection(current[k])!=immutable_card_projection(v) for k,v in previous.items()):
                        raise PublicationError('card_conflict','累计卡缺失或已发布卡内容/历史归属改变')
                    if any(card_assignment_evidence(current[k])!=card_assignment_evidence(v) for k,v in previous.items()):
                        raise PublicationError('assignment_conflict','已发布卡分配证据变化')
                    for k,v in previous.items():compare_lifecycle(v.get('lifecycle',INITIAL),current[k].get('lifecycle',INITIAL))
                if before != self._pointer_sha256(key):
                    raise PublicationError('source_updated', '采集期间来源更新，下一轮重试')
                # Authority commits first. A later cache write failure must leave this watermark intact.
                self.control.adopt(key,version,manifest['schema_version'],checksums,data)
                collected_at=timestamp()
                changed=version!=old
                same=bool(old and version['generation']==old['generation'])
                data=dict(data,**_derived(key,s[key],data,same))
                state.update(state='ok',pointer_sha256=before,version=version,schema_version=manifest['schema_version'],last_success_at=collected_at,
                             snapshot_collected_at=collected_at if changed else state['snapshot_collected_at'],
                             last_refresh_changed=changed,error=None,code=None,message=None,details={},available=True,data=data,checksums=checksums,
                             round=dict(round_info,result='changed' if changed else 'unchanged'))
            except (PublicationError, ValueError, TypeError, KeyError, AttributeError, OSError, sqlite3.Error) as exc:
                # Reachable root without this source's pointer and no earlier success: the source has simply not published yet.
                # A missing root, a dangling pointer or a vanished pointer after success stay ordinary failures.
                root=self.roots.get(kind)
                not_published=False
                if isinstance(exc,PublicationError) and exc.code=='incomplete' and not state['available'] and root and os.path.isdir(root):
                    try:
                        os.stat(os.path.join(root,*pointer.split('/')))
                    except FileNotFoundError:
                        not_published=True
                    except OSError:
                        # exists() also returns False for access/I/O errors; those are real failures.
                        pass
                state.update(state='unsupported' if isinstance(exc,PublicationError) and exc.code=='unsupported_version' else 'refresh_failed',error=str(exc),code=getattr(exc,'code','persistence_failed' if isinstance(exc,sqlite3.Error) else 'invalid_field'),message=str(exc),details=dict(source=key,not_published=not_published))
                state['round']=dict(round_info,result=state['state'] if state['state']=='unsupported' else 'failed')
            self._save(key,state,tokens.get(key),True)
        return self.states()

    def _summary(self, unit=None, search=None, include_revoked=False):
        s=self._states()
        data=dict(card=s['card']['data'],plan=s['plan']['data'],actual={u:dict(s['actual:'+u]['data']) for u in UNITS})
        sources=self._public_states(s)
        for u in UNITS:
            data['actual'][u]['state']=sources['actual'][u]['state']
        rows=build_card_summary(data['card'],data['plan'].get('rows',[]),data['actual'],
                                unit=unit, search=search, plan_source=data['plan'],include_revoked=include_revoked)
        known={o['card_op_id'] for c in data['card'].get('cards',[]) for o in c['operations']}
        references={r['card_op_id'] for source in [data['plan']]+list(data['actual'].values()) for r in source.get('rows',[]) if r['card_op_id']}
        references.update(i for source in [data['plan']]+list(data['actual'].values()) for c in source.get('coverage',[]) for i in c['covered_card_op_ids'])
        unknown=sorted(references-known)
        for row in rows:
            affected=['card','plan']+['actual:'+u for u in row['unit_codes']]
            def state(key): return sources['actual'][key.split(':')[1]] if key.startswith('actual:') else sources[key]
            row['stale_sources']=[k for k in affected if state(k).get('cache_lagging') or state(k).get('task_catalog_lagging') or state(k)['available'] and state(k)['state']!='ok']
            row['catalog_reference_warning']=bool(unknown)
            if unknown and row['status']=='complete': row['status']='unknown'
        totals=dict(rows=len(rows),tasks=len({r['task_no'] for r in rows}),parts=len({(r['task_no'],r['material_code']) for r in rows}),complete_rows=sum(r['status']=='complete' for r in rows),
                    unknown_rows=sum(r['coverage']!='full' for r in rows),
                    sfc_count=len({d['sfc'] for r in rows for d in r['sfc_details']}))
        snapshot=snapshot_id(sources)
        prefs=self.control.preferences()
        for row in rows:
            key=json.dumps([row['task_no'],row['material_code']],ensure_ascii=False)
            row['hidden']=key in prefs
            row['new_hidden_sfcs']=sorted({d['sfc'] for d in row['sfc_details']}-set(prefs[key])) if key in prefs else []
        return deepcopy(dict(rows=rows,sources=sources,totals=totals,snapshot=snapshot,data_version=data_version(sources),scope='including_revoked_history' if include_revoked else 'current',unknown_card_op_ids=unknown,catalog_outdated=bool(unknown),
                    legacy_plans=[r for r in data['plan'].get('rows',[]) if r['source_kind']=='legacy']))

    def set_hidden(self,task_no,material_code,procedure_code,hidden):
        if type(hidden) is not bool:raise ValueError('隐藏状态必须为布尔值')
        data=self._summary(include_revoked=True)
        group=[r for r in data['rows'] if (r['task_no'],r['material_code'])==(task_no,material_code)]
        if hidden and not group:raise ValueError('汇总组已变化，请重新读取')
        key=json.dumps([task_no,material_code],ensure_ascii=False)
        self.control.set_hidden(key,{d['sfc'] for row in group for d in row['sfc_details']},hidden)
        return dict(ok=True,hidden=hidden)

    def summary(self, unit=None, search=None, limit=50, offset=0, status=None, legacy_offset=0, include_revoked=False, page_by=None):
        data=self._summary(unit,search,include_revoked)
        rows=[r for r in data['rows'] if not status or r['status']==status]
        # page_by='part' pages whole task/material groups so one part's procedures never straddle pages.
        groups=list(dict.fromkeys((r['task_no'],r['material_code']) for r in rows))
        total=len(groups) if page_by=='part' else len(rows);offset=min(max(0,offset),((total-1)//limit)*limit) if total else 0
        if page_by=='part':
            keep=set(groups[offset:offset+limit]);page=[r for r in rows if (r['task_no'],r['material_code']) in keep]
        else:page=rows[offset:offset+limit]
        legacy=data['legacy_plans'];legacy_offset=min(max(0,legacy_offset),((len(legacy)-1)//limit)*limit) if legacy else 0
        data.update(rows=page,total=total,offset=offset,limit=limit,page_by=page_by or 'row',total_groups=len(groups),hidden_count=len({(r['task_no'],r['material_code']) for r in rows if r['hidden']}),filtered_count=len(rows),
                    legacy_total=len(legacy),legacy_offset=legacy_offset,legacy_plans=legacy[legacy_offset:legacy_offset+limit],refresh_in_progress=refresh_in_progress(),auto_collect=auto_collect.status())
        for row in data['rows']:
            row['sfc_total']=len(row['sfc_details']);row['sfc_details']=row['sfc_details'][:50]
        return data

    def details(self,task_no,material_code,procedure_code,offset=0,limit=50,snapshot=None,unit=None,include_revoked=False):
        data=self._summary(unit=unit,include_revoked=include_revoked)
        if snapshot and snapshot not in (data['data_version'], data['snapshot']):raise CacheError('本地快照已更新，请重新读取看板后展开明细')
        row=next((r for r in data['rows'] if (r['task_no'],r['material_code'],r['procedure_code'])==(task_no,material_code,procedure_code)),None)
        items=row['sfc_details'] if row else [];total=len(items)
        offset=min(max(0,offset),((total-1)//limit)*limit) if total else 0
        return dict(items=items[offset:offset+limit],total=total,offset=offset,limit=limit,snapshot=data['snapshot'])

    def _daily(self,unit,day,search=None):
        from backend.daily_report import DAILY_UNITS,build_daily,production_slot
        if unit not in DAILY_UNITS:raise ValueError('该单位不提供加工日报')
        s=self._states();sources=self._public_states(s)
        current=production_slot(datetime.now(timezone(timedelta(hours=8))).isoformat())[0]
        day=day or current
        report=build_daily(s['card']['data'].get('cards',[]),s['actual:'+unit]['data'],unit,day,search,set(self.control.preferences()))
        return report,s,sources,day,current

    def daily_report(self,unit,day=None,search=None,offset=0,limit=20):
        from backend.daily_report import window
        report,s,sources,day,current=self._daily(unit,day,search)
        rows=report['rows'];groups=list(dict.fromkeys((r['task_no'],r['material_code']) for r in rows))
        total=len(groups);offset=min(max(0,offset),((total-1)//limit)*limit) if total else 0
        keep=set(groups[offset:offset+limit]);page=[]
        for row in rows:
            if (row['task_no'],row['material_code']) not in keep:continue
            details=[dict({k:v for k,v in d.items() if k!='records'},record_count=len(d['records'])) for d in row['sfc_details'][:50]]
            page.append(dict(row,sfc_total=len(row['sfc_details']),sfc_details=details))
        meta=s['actual:'+unit]['data'].get('meta',{});times=meta.get('source_times') if isinstance(meta.get('source_times'),dict) else {}
        return dict(unit=unit,date=day.isoformat(),current_date=current.isoformat(),future=day>current,window=window(day),
                    as_of=dict(production=times.get('report'),quality=times.get('qc')),rows=page,total=total,
                    filtered_total=len(rows),procedures=report['procedures'],offset=offset,limit=limit,counts=report['counts'],
                    channels=report['channels'],source=sources['actual'][unit],sources=sources,snapshot=snapshot_id(sources),data_version=data_version(sources),
                    refresh_in_progress=refresh_in_progress(),auto_collect=auto_collect.status())

    def daily_details(self,unit,day,task_no,material_code,procedure_code,snapshot,offset=0,limit=50):
        report,s,sources,day,current=self._daily(unit,day)
        if snapshot not in (data_version(sources), snapshot_id(sources)):raise CacheError('本地快照已更新，请重新读取日报后展开明细')
        row=next((r for r in report['rows'] if (r['task_no'],r['material_code'],r['procedure_code'])==(task_no,material_code,procedure_code)),None)
        items=row['sfc_details'] if row else [];total=len(items)
        offset=min(max(0,offset),((total-1)//limit)*limit) if total else 0
        return dict(items=items[offset:offset+limit],total=total,offset=offset,limit=limit,snapshot=snapshot)

    def machine_plan(self,start=None,days=8):
        from backend.machine_plan import build_machine_plan,first_article_view
        from backend.calendar_contract import KEY as CALENDAR_KEY,index as calendar_index
        s=self._states();sources=self._public_states(s)
        today=datetime.now(timezone(timedelta(hours=8))).date()
        start=start or today-timedelta(days=2)
        meta=s['plan']['data'].get('meta',{})
        calendar=calendar_index(meta[CALENDAR_KEY]) if CALENDAR_KEY in meta else None
        fa=first_article_view(s['actual:JJ'])
        result=build_machine_plan(s['card']['data'].get('cards',[]),s['plan']['data'].get('rows',[]),fa,calendar,start,days,today)
        result.update(first_article={k:fa.get(k) for k in ('available','reason','as_of','stale','retained','collected_at')},
                      plan_available=s['plan']['available'],card_available=s['card']['available'],
                      sources=sources,snapshot=snapshot_id(sources),data_version=data_version(sources),refresh_in_progress=refresh_in_progress(),auto_collect=auto_collect.status())
        return result

def default_cache(validate_sources=True):
    from backend.database import DATA_DIR, _read_config, _RUNTIME
    from backend.runtime_config import require_isolated_path
    # Process paths are validated at startup, just like DATA_DIR. Local source
    # settings remain live and are validated before accessing a shared root.
    runtime=_RUNTIME;cfg=_read_config(validate_paths=validate_sources)
    roots={k:cfg.get(k+'_source') or runtime['share_root'] for k in ('card','plan','actual')}
    if validate_sources:
        for root in roots.values(): require_isolated_path(root,runtime)
    return SourceCache(DATA_DIR, roots)

def refresh_sources():
    return default_cache().refresh_sources()
