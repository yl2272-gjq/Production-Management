"""Ported verbatim from Dashboard/backend/source_cache.py SHA256 6cc3fc42d5cf437c24aac3ff24207ba746131bb76ec9cea24e108f26daa23225."""
import os,json,sqlite3,tempfile
from pathlib import Path
from backend.exchange_v1 import PublicationError
from backend.services.jj_actuals import quantity
UNITS=("JJ","HGX","PQ","CG","ZL")
STATES = ('ok', 'never_connected', 'refresh_failed', 'unsupported')

_COVERAGE_COLUMNS = ('source_kind','unit_code','channel','status','last_success_publication_id',
                     'last_success_at','covered_card_op_ids_json','available')

_PLAN_COLUMNS = ('plan_item_id','card_op_id','source_kind','quantity','work_type','machine_id','machine_name',
                 'start_at','end_at','state','frozen','hours_source','task_publication_id','task_generation')

_ACTUAL_COLUMNS = ('record_id','card_op_id','unit_code','channel','production_qty','qualified_qty','scrap_qty',
                   'recorded_at','revision','voided','task_publication_id','task_generation')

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
                from backend.services.jj_exchange_rows import validate_v2
                validate_v2(result,kind,unit,m)
            return result
        finally:
            con.close()
    finally:
        os.unlink(path)
