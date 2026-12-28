"""Versioned SQLite copy migrations and full source-value preservation (Python 3.8)."""
import base64
import json
import os
import re
import sqlite3
from contextlib import closing
from datetime import datetime, timezone, timedelta
from decimal import Decimal
from pathlib import Path
from uuid import UUID, uuid4
from backend.runtime_config import get_config as get_runtime_config, require_isolated_path

SCHEMA_VERSION = 15


class MigrationError(ValueError):
    pass


def quote(name):
    return '"' + name.replace('"', '""') + '"'


def readonly_connection(path):
    path = Path(path).resolve()
    if not path.is_file():
        raise MigrationError('数据库不存在: %s' % path)
    wal = Path(str(path) + '-wal')
    uri = path.as_uri() + '?mode=ro'
    if not wal.exists() or wal.stat().st_size == 0:
        uri += '&immutable=1'
    return sqlite3.connect(uri, uri=True, timeout=5)


def backup_database(source, target, *, live_source=False):
    """Acquire a committed consistent copy including WAL; refuse to replace any file."""
    source, target = Path(source).resolve(), Path(target).resolve()
    if 'CNC_CONFIG' in os.environ:
        require_isolated_path(str(target), get_runtime_config())
    if source == target:
        raise MigrationError('源库和目标库不能相同')
    if any(Path(str(target)+suffix).exists() for suffix in ('-wal','-shm','-journal')):
        raise MigrationError('目标副本存在侧文件，拒绝覆盖')
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open('xb'):
        pass
    try:
        # Active WAL sources must honor SQLite locks even before a WAL exists.
        connection=sqlite3.connect(source.as_uri()+'?mode=ro',uri=True,timeout=5) if live_source else readonly_connection(source)
        with closing(connection) as src, closing(sqlite3.connect(str(target))) as dst:
            src.backup(dst)
            dst.execute('PRAGMA journal_mode=DELETE')
    except Exception:
        remove_copy(target)
        raise


def remove_copy(path):
    """Remove only files owned by an unsuccessful newly-created copy."""
    for suffix in ('-wal', '-shm', '-journal', ''):
        candidate = Path(str(path) + suffix)
        if candidate.exists():
            candidate.unlink()


def _columns(conn, table):
    return {row[1]: row for row in conn.execute('PRAGMA table_info(%s)' % quote(table))}


REQUIRED = {
    'tasks': ('id','task_no','drawing_no','part_name','quantity','deadline','frozen','created_at'),
    'operations': ('id','task_id','op_no','op_content','prep_time','process_time','setup_time',
                   'extra_time','total_time','start_time','end_time','split_group','sort_order'),
    'work_hours': ('id','product_no','part_no','part_name','op_no','op_content','prep_time',
                   'process_time','setup_time','created_at','updated_at'),
}


def _check_schema(conn, current=False):
    if conn.execute('PRAGMA integrity_check').fetchall() != [('ok',)]:
        raise MigrationError('数据库完整性校验失败')
    version = conn.execute('PRAGMA user_version').fetchone()[0]
    if version > SCHEMA_VERSION:
        raise MigrationError('不支持的数据结构版本: %s' % version)
    for table, required in REQUIRED.items():
        columns = _columns(conn, table)
        missing = set(required) - set(columns)
        if missing:
            raise MigrationError('%s 缺少必要字段: %s' % (table, ', '.join(sorted(missing))))
        if columns['id'][5] != 1:
            raise MigrationError('%s 主键结构无效' % table)
    ops = _columns(conn, 'operations')
    if ('cnc_no' in ops) == ('machine_no' in ops):
        raise MigrationError('operations 必须有唯一的设备编号字段')
    # A split cannot be reconstructed from the parent task's full quantity.
    if 'quantity' not in ops:
        ambiguous = conn.execute('SELECT 1 FROM operations WHERE split_group IS NOT NULL LIMIT 1').fetchone()
    else:
        ambiguous = conn.execute('SELECT 1 FROM operations WHERE split_group IS NOT NULL AND quantity IS NULL LIMIT 1').fetchone()
    if ambiguous:
        raise MigrationError('拆分记录缺少数量，无法可靠恢复；请使用丢失字段之前的完整备份')
    for table, required in [('config',('key','value')), ('machines',('machine_no','machine_type','display_order')),
                            ('rest_days',('date','label'))]:
        columns = _columns(conn, table)
        if columns and not set(required).issubset(columns):
            raise MigrationError('%s 缺少必要字段' % table)
    history = _columns(conn, 'schema_migrations')
    if history:
        if not {'version','name','applied_at'}.issubset(history):
            raise MigrationError('迁移记录结构无效')
        records = conn.execute('SELECT version FROM schema_migrations ORDER BY version').fetchall()
        expected = {v:[(n,) for n in range(8,v+1)] for v in range(8,SCHEMA_VERSION+1)}
        if version not in expected or records != expected[version]:
            raise MigrationError('不支持或不一致的迁移记录')
    elif version != 0:
        raise MigrationError('数据结构版本与迁移记录不一致')
    if current:
        if not history:
            raise MigrationError('缺少持久迁移记录')
        if not {'quantity','frozen','parts_per_fixture','machine_no','work_type'}.issubset(ops):
            raise MigrationError('operations 未完成结构升级')
        for table in ('operations','work_hours'):
            columns = _columns(conn, table)
            if not {'parts_per_fixture','work_type'}.issubset(columns):
                raise MigrationError('%s 未完成基础字段升级' % table)
            if columns['op_no'][2].upper() != 'TEXT':
                raise MigrationError('%s.op_no 未完成文本转换' % table)
        if not _columns(conn,'rest_days') or not _columns(conn,'machines') or not _columns(conn,'config'):
            raise MigrationError('缺少基础资料表')
    if conn.execute('PRAGMA foreign_key_check').fetchall():
        raise MigrationError('外键关联校验失败')
    if version >= 9:
        _check_identity(conn)
    if version >= 10:
        for table, columns in CARD_IMPORT_COLUMNS.items():
            if not set(columns).issubset(_columns(conn, table)):
                raise MigrationError('缺少卡导入登记结构: '+table)
        _check_card_import(conn)
    if version >= 11:
        if 'plan_status' not in ops or not {'id','plan_item_id','action','before_json','after_json','recorded_at','actor'}.issubset(_columns(conn,'plan_events')):
            raise MigrationError('缺少计划状态/留痕结构')
        if conn.execute("SELECT 1 FROM operations WHERE plan_status NOT IN ('active','hold') OR plan_status IS NULL OR (plan_status='hold' AND (machine_no IS NOT NULL OR start_time IS NOT NULL OR end_time IS NOT NULL)) LIMIT 1").fetchone():
            raise MigrationError('无效暂不排产状态或未撤下安排')
        try:
            for before,after in conn.execute('SELECT before_json,after_json FROM plan_events'):
                if not isinstance(json.loads(before),dict) or not isinstance(json.loads(after),dict): raise ValueError('无效留痕')
        except (ValueError,TypeError): raise MigrationError('计划留痕JSON损坏')
        _check_plan_metadata(conn)
    if version >= 12:
        try:
            revisions=conn.execute('SELECT singleton,revision,epoch,plan_revision FROM query_revision').fetchall()
            if len(revisions)!=1 or revisions[0][0]!=1 or any(type(revisions[0][i]) is not int or revisions[0][i]<0 for i in (1,3)) or str(UUID(revisions[0][2]))!=revisions[0][2]:
                raise ValueError('修订无效')
            for table in ('tasks','operations','card_import_cards','card_import_operations','work_hours','config'):
                for action in ('INSERT','UPDATE','DELETE'):
                    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='trigger' AND name=?",('r42_'+table+'_'+action,)).fetchone():raise ValueError('缺少修订保护')
        except (sqlite3.Error,ValueError,TypeError) as exc:raise MigrationError('查询修订结构/保护无效: '+str(exc))
    if version >= 13:
        _check_lifecycle(conn)


def _check_lifecycle(conn):
    try:
        if not {'lifecycle_state','lifecycle_revision','last_plan_snapshot_json'}.issubset(_columns(conn,'operations')):
            raise ValueError('缺少计划生命周期字段')
        if not {'management_state','management_revision'}.issubset(_columns(conn,'card_import_operations')):
            raise ValueError('缺少未生成工序抑制字段')
        if not {'task_no','material_code','drawing_no'}.issubset(_columns(conn,'card_import_cards')):
            raise ValueError('缺少管理查询投影')
        for task,material,drawing,raw in conn.execute('SELECT task_no,material_code,drawing_no,card_json FROM card_import_cards'):
            card=json.loads(raw)
            if (task,material,drawing)!=(card['task_no'],card['material_code'],card['drawing_no']):raise ValueError('管理查询投影与卡正文不符')
        for table,columns in [('plan_action_previews',('preview_id','owner','expires_at','preview_json','consumed_request_id','created_at')),
                              ('plan_action_receipts',('request_id','preview_id','owner','request_fingerprint','result_json','audit_refs_json','recorded_at'))]:
            if not set(columns).issubset(_columns(conn,table)): raise ValueError('缺少'+table)
        for row in conn.execute('SELECT lifecycle_state,lifecycle_revision,last_plan_snapshot_json,machine_no,start_time,end_time,frozen FROM operations'):
            if row[0] not in ('current','completed','deleted') or type(row[1]) is not int or row[1]<1: raise ValueError('无效计划生命周期')
            if row[0]!='current' and (any(x is not None for x in row[3:6]) or row[6]): raise ValueError('历史项仍占资源或被冻结')
            if row[2] is not None:
                snapshot=json.loads(row[2])
                if set(snapshot)!= {'machine_no','start_time','end_time'} or not isinstance(snapshot['machine_no'],str) or not snapshot['machine_no']: raise ValueError('历史安排无效')
                if datetime.fromisoformat(snapshot['end_time'])<=datetime.fromisoformat(snapshot['start_time']): raise ValueError('历史时间无效')
        for state,revision in conn.execute('SELECT management_state,management_revision FROM card_import_operations'):
            if state not in ('current','completed','deleted') or type(revision) is not int or revision<1: raise ValueError('无效工序管理状态')
        for action in ('INSERT','UPDATE'):
            if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='trigger' AND name=?",('r52_lifecycle_'+action,)).fetchone(): raise ValueError('缺少历史资源保护')
        for identifier,owner,expires,raw,consumed,created in conn.execute('SELECT * FROM plan_action_previews'):
            p=json.loads(raw)
            if str(UUID(identifier))!=identifier or not owner or p['preview_id']!=identifier or p['action'] not in ('complete','delete','restore'):raise ValueError('预览身份无效')
            if datetime.fromisoformat(expires).tzinfo is None or datetime.fromisoformat(created).tzinfo is None:raise ValueError('预览时间无效')
            from backend.services.plan_state import _selection,fingerprint
            s=_selection(p['selection'])
            if p['selection_fingerprint']!=fingerprint(dict(action=p['action'],selection=s)):raise ValueError('预览指纹无效')
            if not isinstance(p['eligible'],list) or not isinstance(p['skipped'],list):raise ValueError('预览内容无效')
            if consumed is not None and str(UUID(consumed))!=consumed:raise ValueError('预览消费身份无效')
        for request,preview,owner,digest,raw,refs,recorded in conn.execute('SELECT * FROM plan_action_receipts'):
            r=json.loads(raw);audit=json.loads(refs)
            if str(UUID(request))!=request or str(UUID(preview))!=preview or not owner or not re.fullmatch('[0-9a-f]{64}',digest):raise ValueError('回执身份无效')
            if r['request_id']!=request or r['preview_id']!=preview or r['action'] not in ('complete','delete','restore') or r['local_state']!='saved' or r['audit_refs']!=audit:raise ValueError('回执内容无效')
            if datetime.fromisoformat(recorded).tzinfo is None:raise ValueError('回执时间无效')
            if not audit or any(type(i) is not int or not conn.execute('SELECT 1 FROM plan_events WHERE id=?',(i,)).fetchone() for i in audit):raise ValueError('回执审计缺失')
    except (ValueError,TypeError,KeyError,sqlite3.Error) as exc: raise MigrationError('计划生命周期/预览/回执校验失败: '+str(exc))


def _check_plan_metadata(conn):
    try:
        for key,raw in conn.execute("SELECT key,value FROM config WHERE key LIKE 'plan_hours:%' OR key='plan_publication'"):
            data=json.loads(raw)
            if key.startswith('plan_hours:'):
                if str(UUID(key.split(':',1)[1]))!=key.split(':',1)[1] or data['source']!='manual': raise ValueError('工时来源身份无效')
                hours=data['hours']
                if type(hours['parts_per_fixture']) is not int or hours['parts_per_fixture']<1 or hours['work_type'] not in ('CNC','铣床','钻床'):raise ValueError('工时快照无效')
                for field in ('prep_time','process_time','setup_time'):
                    value=Decimal(str(hours[field]))
                    if not value.is_finite() or value<0:raise ValueError('工时快照无效')
            else:
                if data['shared_state'] not in ('pending','published','failed') or type(data['generation']) is not int or data['generation']<0:raise ValueError('发布状态无效')
                if data['generation']:
                    if str(UUID(data['publication_id']))!=data['publication_id'] or not data['publisher_instance_id']:raise ValueError('发布身份无效')
                    snapshot=data['snapshot'];seen=set()
                    if not isinstance(snapshot['covered'],list) or not isinstance(snapshot['items'],list):raise ValueError('发布快照无效')
                    if snapshot.get('schema_version',1)==2:
                        from backend.services.plan_validation import validate_v2_snapshot
                        validate_v2_snapshot(snapshot)
                    for row in snapshot['items']:
                        identifier=row['plan_item_id'];qty=Decimal(row['quantity'])
                        schema=snapshot.get('schema_version',1)
                        allowed=('pending','assigned','hold') if schema==1 else ('pending','assigned','hold','completed','deleted') if schema==2 else ()
                        if str(UUID(identifier))!=identifier or identifier in seen or not qty.is_finite() or qty<0 or row['state'] not in allowed:raise ValueError('发布计划行无效')
                        seen.add(identifier)
                        if row['source_kind'] not in ('card','legacy') or (row['source_kind']=='legacy')!=(row['card_op_id'] is None):raise ValueError('发布关联无效')
    except (ValueError,TypeError,KeyError,ArithmeticError) as exc:
        raise MigrationError('计划状态/工时来源/发布元数据校验失败: '+str(exc))


def _check_card_import(conn):
    """Validate saved business JSON before allowing a restored copy to become live."""
    from backend.exchange_v1 import make_card_op_id
    try:
        cards={}
        task_ids=set()
        for sfc,task_id,raw in conn.execute('SELECT sfc,task_id,card_json FROM card_import_cards'):
            card=json.loads(raw)
            if card['sfc']!=sfc or not isinstance(card['operations'],list):
                raise ValueError('卡登记身份/路线错误')
            qty=Decimal(card['quantity'])
            if not qty.is_finite() or qty<=0: raise ValueError('无效登记卡数量')
            cards[sfc]=card
            if task_id is not None:
                if task_id in task_ids: raise ValueError('不同SFC共用了排产任务')
                task_ids.add(task_id)
                task=conn.execute('SELECT task_no,drawing_no,part_name,quantity FROM tasks WHERE id=?',(task_id,)).fetchone()
                if task is None or tuple(task)!=(card['task_no'],card['drawing_no'],card['material_name'],int(qty)):
                    raise ValueError('卡登记与任务快照不一致')
        for identifier,sfc,raw,status,source,hours,ledger_id,pub,generation in conn.execute('SELECT card_op_id,sfc,operation_json,status,hours_source,hours_json,ledger_id,publication_id,generation FROM card_import_operations'):
            card=cards[sfc];op=json.loads(raw)
            if op not in card['operations'] or op['unit_code']!='JJ' or identifier!=op['card_op_id'] or identifier!=make_card_op_id(sfc,op['seq'],op['procedure_code']):
                raise ValueError('卡工序登记关联不一致')
            if status not in ('pending_hours','ambiguous','imported','blocked_quantity') or generation<1 or str(UUID(pub))!=pub:
                raise ValueError('无效登记状态/版本')
            if status=='imported':
                values=json.loads(hours)
                if source not in ('ledger','estimate','manual') or values['work_type'] not in ('CNC','铣床','钻床'):
                    raise ValueError('无效本批工时来源/类型')
                if type(values['parts_per_fixture']) is not int or values['parts_per_fixture']<1:
                    raise ValueError('无效本批一板几件')
                for field in ('prep_time','process_time','setup_time'):
                    number=Decimal(str(values[field]))
                    if not number.is_finite() or number<0: raise ValueError('无效本批工时')
            elif source is not None or hours is not None or ledger_id is not None:
                raise ValueError('待补充工序不应有已采用工时')
        saved=conn.execute("SELECT value FROM config WHERE key='card_import_source'").fetchone()
        if saved:
            state=json.loads(saved[0])
            if state['state'] not in ('ok','never_connected','refresh_failed','unsupported'):
                raise ValueError('无效采集状态')
            version=state['version']
            if version and (type(version['generation']) is not int or version['generation']<1 or str(UUID(version['publication_id']))!=version['publication_id']):
                raise ValueError('无效采集版本')
    except (ValueError,TypeError,KeyError,ArithmeticError) as exc:
        raise MigrationError('卡导入登记/本批工时校验失败: '+str(exc))


def _check_identity(conn):
    if not {'source_kind','card_op_id','plan_item_id'}.issubset(_columns(conn,'operations')):
        raise MigrationError('operations 缺少历史来源/计划身份字段')
    seen = set()
    for kind, card, item in conn.execute('SELECT source_kind,card_op_id,plan_item_id FROM operations'):
        if kind not in ('legacy','card') or (kind == 'legacy' and card is not None) or (
                kind == 'card' and (not isinstance(card,str) or not re.fullmatch('[0-9a-f]{64}',card))):
            raise MigrationError('排产来源与卡工序关联不一致，拒绝猜测或重置关联')
        try:
            valid = isinstance(item,str) and str(UUID(item)) == item
        except ValueError:
            valid = False
        if not valid or item in seen:
            raise MigrationError('计划项身份缺失、无效或重复')
        seen.add(item)
    indexes = conn.execute('PRAGMA index_list(operations)').fetchall()
    if not any(row[1]=='idx_operations_plan_item_id' and row[2]==1 for row in indexes):
        raise MigrationError('缺少计划项唯一约束')
    for action in ('insert','update'):
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='trigger' AND name=?",
                            ('guard_operations_identity_'+action,)).fetchone():
            raise MigrationError('缺少计划项身份保护')


def _inventory(conn):
    tables = {}
    for name, in conn.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"):
        columns = _columns(conn,name)
        names = list(columns)
        tables[name] = {'columns': columns, 'rows': [dict(zip(names,row)) for row in
                        conn.execute('SELECT * FROM %s' % quote(name))],
                        'foreign_keys': conn.execute('PRAGMA foreign_key_list(%s)' % quote(name)).fetchall()}
    objects = conn.execute("SELECT type,name,tbl_name,sql FROM sqlite_master WHERE type IN ('index','trigger','view') AND sql IS NOT NULL").fetchall()
    return {'tables': tables, 'objects': objects}


def _row_key(row):
    def encoded(value):
        if isinstance(value,bytes):
            return {'blob': base64.b64encode(value).decode('ascii')}
        return value
    return json.dumps({key:encoded(value) for key,value in row.items()},sort_keys=True,ensure_ascii=False)


def _validate_values(before, after, legacy_backfill=False):
    report, normalizations = [], []
    task_quantities = {row['id']:row['quantity'] for row in before['tables'].get('tasks',{}).get('rows',[])}
    for name, old in before['tables'].items():
        new = after['tables'].get(name)
        if new is None:
            raise MigrationError('迁移丢失表: %s' % name)
        rename = {'cnc_no':'machine_no'} if name == 'operations' else {}
        columns = [rename.get(column,column) for column in old['columns']]
        for column, definition in old['columns'].items():
            expected = list(definition[1:])
            expected[0] = rename.get(column,column)
            if column == 'op_no' and name in ('operations','work_hours'):
                expected[1] = 'TEXT'
            actual = new['columns'].get(expected[0])
            if actual is None or list(actual[1:]) != expected:
                raise MigrationError('迁移改变列定义: %s.%s' % (name,column))
        if old['foreign_keys'] != new['foreign_keys']:
            raise MigrationError('迁移改变外键: %s' % name)
        expected_rows = []
        for row in old['rows']:
            expected = {rename.get(key,key):value for key,value in row.items()}
            if name in ('operations','work_hours'):
                expected['op_no'] = str(expected['op_no'])
            if legacy_backfill and name == 'operations' and 'quantity' in expected and expected['quantity'] is None:
                expected['quantity'] = task_quantities[row['task_id']]
                normalizations.append({'table':name,'id':row['id'],'field':'quantity','reason':'legacy NULL inherits task quantity'})
            expected_rows.append(_row_key(expected))
        actual_rows = [_row_key({key:row[key] for key in columns}) for row in new['rows']]
        if name == 'config':
            old_keys = {row['key'] for row in old['rows']}
            actual_rows = [_row_key({key:row[key] for key in columns}) for row in new['rows']
                           if row['key'] in old_keys or row['key'] not in ('backup_dir','max_keep','plan_publication_status','card_import_status','card_import_plan_version')]
        if name == 'schema_migrations':
            old_versions = {row['version'] for row in old['rows']}
            actual_rows = [_row_key({key:row[key] for key in columns}) for row in new['rows']
                           if row['version'] in old_versions or row['version'] not in range(9,SCHEMA_VERSION+1)]
        if sorted(expected_rows) != sorted(actual_rows):
            raise MigrationError('迁移业务值不一致: %s (%s → %s 行)' % (name,len(expected_rows),len(actual_rows)))
        report.append({'table':name,'source_rows':len(old['rows']),'target_rows':len(new['rows']),
                       'compared_columns':columns})
    actual_objects = {row[1]:row for row in after['objects']}
    replaced = {'idx_operations_task_cnc','idx_operations_cnc_endtime'}
    for item in before['objects']:
        if item[1] in replaced:
            continue
        actual = actual_objects.get(item[1])
        # SQLite rewrites identifiers during the intentional cnc_no rename.
        expected_sql = re.sub(r'\bcnc_no\b','machine_no',item[3])
        if actual is None or actual[0:3] != item[0:3] or actual[3] != expected_sql:
            raise MigrationError('迁移丢失或改变数据库对象: %s' % item[1])
    return {'ok':True,'tables':report,'normalizations':normalizations,
            'business':_business_report(before,after)}


def _business_report(before, after):
    def rows(snapshot, name):
        return snapshot['tables'].get(name,{}).get('rows',[])
    def groups(snapshot):
        result = {}
        for row in sorted(rows(snapshot,'operations'),key=lambda row:row['id']):
            if row['split_group'] is not None:
                key = (row['task_id'],str(row['op_no']),row['split_group'])
                result.setdefault(key,[]).append(row['quantity'])
        return result
    def total(quantities):
        value = sum((Decimal(str(qty)) for qty in quantities),Decimal(0))
        return format(value.normalize(),'f')
    old_groups,new_groups = groups(before),groups(after)
    splits = [{'task_id':key[0],'op_no':key[1],'split_group':key[2],
               'source_quantities':values,'target_quantities':new_groups[key],
               'source_total':total(values),'target_total':total(new_groups[key])}
              for key,values in sorted(old_groups.items())]
    operations = rows(after,'operations')
    old_ops = rows(before,'operations')
    return {'original_values_preserved':True,
            'record_counts':{name:{'source':len(rows(before,name)),'target':len(rows(after,name))}
                             for name in sorted(set(before['tables']) | set(after['tables']))
                             if name not in ('sqlite_sequence','schema_migrations')},
            'split_groups':splits,
            'frozen':{'source_nonzero':sum(bool(row.get('frozen')) for row in old_ops),
                      'target_nonzero':sum(bool(row.get('frozen')) for row in operations),
                      'source_field_present':'frozen' in before['tables'].get('operations',{}).get('columns',{})},
            'associations':{'legacy_rows':sum(row['source_kind']=='legacy' for row in operations),
                            'card_rows':sum(row['source_kind']=='card' for row in operations),
                            'unlinked_legacy_rows':sum(row['source_kind']=='legacy' and row['card_op_id'] is None for row in operations),
                            'unique_plan_items':len({row['plan_item_id'] for row in operations})}}


CARD_IMPORT_COLUMNS = {
    'card_import_cards': ('sfc','task_id','card_json'),
    'card_import_operations': ('card_op_id','sfc','operation_json','status','hours_source',
                               'hours_json','ledger_id','publication_id','generation'),
}

CARD_IMPORT_SQL = """
CREATE TABLE card_import_cards (
 sfc TEXT PRIMARY KEY, task_id INTEGER, card_json TEXT NOT NULL,
 FOREIGN KEY(task_id) REFERENCES tasks(id) ON DELETE SET NULL);
CREATE TABLE card_import_operations (
 card_op_id TEXT PRIMARY KEY, sfc TEXT NOT NULL, operation_json TEXT NOT NULL,
 status TEXT NOT NULL CHECK(status IN ('pending_hours','ambiguous','imported','blocked_quantity')),
 hours_source TEXT CHECK(hours_source IN ('ledger','estimate','manual')),
 hours_json TEXT, ledger_id INTEGER, publication_id TEXT NOT NULL, generation INTEGER NOT NULL,
 FOREIGN KEY(sfc) REFERENCES card_import_cards(sfc));
CREATE INDEX idx_operations_card_op_id ON operations(card_op_id);
"""

BASE_SQL = """
CREATE TABLE IF NOT EXISTS tasks (
 id INTEGER PRIMARY KEY AUTOINCREMENT,task_no TEXT NOT NULL,drawing_no TEXT NOT NULL,
 part_name TEXT NOT NULL,quantity INTEGER NOT NULL DEFAULT 0,deadline TEXT,
 frozen INTEGER DEFAULT 0,created_at TEXT DEFAULT (datetime('now','localtime')));
CREATE TABLE IF NOT EXISTS operations (
 id INTEGER PRIMARY KEY AUTOINCREMENT,task_id INTEGER NOT NULL,op_no TEXT NOT NULL,op_content TEXT,
 prep_time REAL DEFAULT 0,process_time REAL DEFAULT 0,setup_time REAL DEFAULT 0,
 parts_per_fixture INTEGER DEFAULT 1,extra_time REAL DEFAULT 0,total_time REAL DEFAULT 0,
 machine_no TEXT,work_type TEXT DEFAULT 'CNC',start_time TEXT,end_time TEXT,split_group INTEGER,
 sort_order INTEGER DEFAULT 0,quantity INTEGER,frozen INTEGER DEFAULT 0,
 FOREIGN KEY(task_id) REFERENCES tasks(id) ON DELETE CASCADE);
CREATE TABLE IF NOT EXISTS work_hours (
 id INTEGER PRIMARY KEY AUTOINCREMENT,product_no TEXT,part_no TEXT NOT NULL,part_name TEXT,
 op_no TEXT NOT NULL,op_content TEXT,prep_time REAL DEFAULT 0,process_time REAL DEFAULT 0,
 setup_time REAL DEFAULT 0,parts_per_fixture INTEGER DEFAULT 1,work_type TEXT DEFAULT 'CNC',
 created_at TEXT DEFAULT (datetime('now','localtime')),updated_at TEXT DEFAULT (datetime('now','localtime')));
CREATE TABLE IF NOT EXISTS machines (
 machine_no TEXT PRIMARY KEY,machine_type TEXT NOT NULL,display_order INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS config (key TEXT PRIMARY KEY,value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS rest_days (date TEXT PRIMARY KEY,label TEXT DEFAULT '');
"""


def _add_column(conn, table, name, declaration):
    if name in _columns(conn,table):
        return False
    conn.execute('ALTER TABLE %s ADD COLUMN %s %s' % (quote(table),quote(name),declaration))
    return True


def _text_op_no(conn, table):
    columns = _columns(conn,table)
    declared = columns['op_no'][2]
    if declared.upper() == 'TEXT':
        return
    if 'INT' not in declared.upper():
        raise MigrationError('不支持的工序号类型: %s.%s' % (table,declared))
    sql = conn.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name=?",(table,)).fetchone()[0]
    objects = conn.execute("SELECT sql FROM sqlite_master WHERE tbl_name=? AND type IN ('index','trigger') AND sql IS NOT NULL",(table,)).fetchall()
    sequence = conn.execute('SELECT seq FROM sqlite_sequence WHERE name=?',(table,)).fetchone()
    temporary = '_migration_' + uuid4().hex
    sql = re.sub(r'^CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?(?:"[^"]+"|`[^`]+`|\[[^\]]+\]|\w+)',
                 'CREATE TABLE '+quote(temporary),sql,count=1,flags=re.I)
    sql, replacements = re.subn(r'((?:"op_no"|`op_no`|\[op_no\]|\bop_no)\s+)'+re.escape(declared)+r'\b',
                               r'\1TEXT',sql,count=1,flags=re.I)
    if replacements != 1:
        raise MigrationError('无法可靠转换工序号列: %s' % table)
    conn.execute(sql)
    names = ','.join(quote(name) for name in columns)
    select = ','.join('CAST(%s AS TEXT)' % quote(name) if name == 'op_no' else quote(name) for name in columns)
    conn.execute('INSERT INTO %s (%s) SELECT %s FROM %s' % (quote(temporary),names,select,quote(table)))
    conn.execute('DROP TABLE %s' % quote(table))
    conn.execute('ALTER TABLE %s RENAME TO %s' % (quote(temporary),quote(table)))
    for sql, in objects:
        conn.execute(sql)
    if sequence:
        conn.execute('UPDATE sqlite_sequence SET seq=MAX(seq,?) WHERE name=?',(sequence[0],table))


def _apply_migrations(conn):
    """Apply the existing V2–V8 rules; all calls operate on private staged files."""
    had_machines = bool(_columns(conn,'machines'))
    conn.executescript(BASE_SQL)
    conn.execute('BEGIN IMMEDIATE')
    _add_column(conn,'operations','quantity','INTEGER')
    conn.execute('UPDATE operations SET quantity=(SELECT quantity FROM tasks WHERE id=operations.task_id) WHERE quantity IS NULL')
    if _add_column(conn,'operations','frozen','INTEGER DEFAULT 0'):
        conn.execute('UPDATE operations SET frozen=(SELECT frozen FROM tasks WHERE id=operations.task_id)')
    for table in ('operations','work_hours'):
        _add_column(conn,table,'parts_per_fixture','INTEGER DEFAULT 1')
        _add_column(conn,table,'work_type',"TEXT DEFAULT 'CNC'")
    if 'cnc_no' in _columns(conn,'operations'):
        conn.execute('ALTER TABLE operations RENAME COLUMN cnc_no TO machine_no')
    conn.execute('PRAGMA legacy_alter_table=ON')
    for table in ('work_hours','operations'):
        _text_op_no(conn,table)
    for name in ('idx_operations_task_cnc','idx_operations_cnc_endtime'):
        conn.execute('DROP INDEX IF EXISTS '+quote(name))
    for name, table, columns in [
        ('idx_work_hours_part_no','work_hours','part_no'),
        ('idx_work_hours_product_no','work_hours','product_no'),
        ('idx_work_hours_type_part','work_hours','work_type,part_no,op_no'),
        ('idx_operations_task_id','operations','task_id'),
        ('idx_operations_task_machine','operations','task_id,machine_no'),
        ('idx_operations_machine_endtime','operations','machine_no,end_time')]:
        conn.execute('CREATE INDEX IF NOT EXISTS %s ON %s (%s)' % (quote(name),quote(table),columns))
    if not had_machines:
        machines = [('CNC-%02d' % i,'CNC',i) for i in range(1,37)]
        machines += [('铣床%03d' % i,'铣床',36+i) for i in range(1,3)]
        machines += [('钻床%03d' % i,'钻床',38+i) for i in range(1,7)]
        conn.executemany('INSERT INTO machines VALUES (?,?,?)',machines)
    conn.execute("INSERT OR IGNORE INTO config VALUES ('backup_dir','')")
    conn.execute("INSERT OR IGNORE INTO config VALUES ('max_keep','30')")


def _upgrade(path, fresh=False):
    with closing(sqlite3.connect(str(path))) as conn:
        conn.execute('PRAGMA foreign_keys=OFF')
        source_version = conn.execute('PRAGMA user_version').fetchone()[0]
        if not fresh:
            _check_schema(conn,current=source_version in range(8,SCHEMA_VERSION+1))
        before = _inventory(conn)
        history = _columns(conn,'schema_migrations')
        migrations = []
        if not history:
            _apply_migrations(conn)
            conn.execute('CREATE TABLE schema_migrations (version INTEGER PRIMARY KEY,name TEXT NOT NULL,applied_at TEXT NOT NULL)')
            applied_at = datetime.now(timezone(timedelta(hours=8))).isoformat()
            conn.execute('INSERT INTO schema_migrations VALUES (?,?,?)',(8,'legacy_schema_v8',applied_at))
            migrations = [{'version':8,'name':'legacy_schema_v8'}]
        if source_version < 9:
            _apply_identity_migration(conn)
            applied_at = datetime.now(timezone(timedelta(hours=8))).isoformat()
            conn.execute('INSERT INTO schema_migrations VALUES (?,?,?)',(9,'legacy_plan_identity_v9',applied_at))
            conn.execute('PRAGMA user_version=9')
            conn.commit()
            migrations.append({'version':9,'name':'legacy_plan_identity_v9'})
        if source_version < 10:
            conn.executescript(CARD_IMPORT_SQL)
            applied_at = datetime.now(timezone(timedelta(hours=8))).isoformat()
            conn.execute('INSERT INTO schema_migrations VALUES (?,?,?)',(10,'card_import_batch_hours_v10',applied_at))
            conn.execute('PRAGMA user_version=10')
            conn.commit()
            migrations.append({'version':10,'name':'card_import_batch_hours_v10'})
        if source_version < 11:
            conn.execute("ALTER TABLE operations ADD COLUMN plan_status TEXT NOT NULL DEFAULT 'active' CHECK(plan_status IN ('active','hold'))")
            conn.execute('''CREATE TABLE plan_events (id INTEGER PRIMARY KEY AUTOINCREMENT,
                plan_item_id TEXT NOT NULL,action TEXT NOT NULL,before_json TEXT NOT NULL,
                after_json TEXT NOT NULL,recorded_at TEXT NOT NULL,actor TEXT NOT NULL)''')
            conn.execute('INSERT INTO schema_migrations VALUES (?,?,?)',
                         (11,'dynamic_plan_state_v11',datetime.now(timezone(timedelta(hours=8))).isoformat()))
            conn.execute('PRAGMA user_version=11')
            conn.commit()
            migrations.append({'version':11,'name':'dynamic_plan_state_v11'})
        if source_version < 12:
            conn.execute("CREATE TABLE query_revision(singleton INTEGER PRIMARY KEY CHECK(singleton=1), revision INTEGER NOT NULL, epoch TEXT NOT NULL, plan_revision INTEGER NOT NULL DEFAULT 0)")
            conn.execute('INSERT INTO query_revision(singleton,revision,epoch) VALUES (1,0,?)',(str(uuid4()),))
            for table in ('tasks','operations','card_import_cards','card_import_operations','work_hours'):
                for action in ('INSERT','UPDATE','DELETE'):
                    plan=',plan_revision=plan_revision+1' if table in ('tasks','operations','card_import_operations') else ''
                    conn.execute('CREATE TRIGGER r42_'+table+'_'+action+' AFTER '+action+' ON '+table+' BEGIN UPDATE query_revision SET revision=revision+1'+plan+' WHERE singleton=1; END')
            for action in ('INSERT','UPDATE','DELETE'):
                prefix='OLD' if action=='DELETE' else 'NEW'
                conn.execute('CREATE TRIGGER r42_config_'+action+' AFTER '+action+' ON config WHEN '+prefix+".key NOT IN ('plan_publication','plan_publication_status') BEGIN UPDATE query_revision SET revision=revision+1,plan_revision=plan_revision+CASE WHEN "+prefix+".key LIKE 'plan_hours:%' OR "+prefix+".key='card_import_plan_version' THEN 1 ELSE 0 END WHERE singleton=1; END")
            old=conn.execute("SELECT value FROM config WHERE key='plan_publication'").fetchone()
            if old:
                metadata={k:v for k,v in json.loads(old[0]).items() if k!='snapshot'}
                conn.execute("INSERT OR REPLACE INTO config VALUES ('plan_publication_status',?)",(json.dumps(metadata,ensure_ascii=False),))
            old=conn.execute("SELECT value FROM config WHERE key='card_import_source'").fetchone()
            if old:
                metadata={k:v for k,v in json.loads(old[0]).items() if k not in ('checksums','catalog_baseline')}
                conn.execute("INSERT OR REPLACE INTO config VALUES ('card_import_status',?)",(json.dumps(metadata,ensure_ascii=False),))
                conn.execute("INSERT OR REPLACE INTO config VALUES ('card_import_plan_version',?)",(json.dumps(metadata.get('version'),ensure_ascii=False,sort_keys=True),))
            conn.execute('CREATE INDEX idx_card_import_status ON card_import_operations(status,sfc)')
            conn.execute('CREATE INDEX idx_card_import_sfc ON card_import_operations(sfc)')
            conn.execute('CREATE INDEX idx_operations_status ON operations(plan_status,task_id,sort_order)')
            conn.execute('INSERT INTO schema_migrations VALUES (?,?,?)',(12,'query_revision_indexes_v12',datetime.now(timezone(timedelta(hours=8))).isoformat()))
            conn.execute('PRAGMA user_version=12');conn.commit()
            migrations.append({'version':12,'name':'query_revision_indexes_v12'})
        if source_version < 13:
            query_counters=conn.execute('SELECT revision,plan_revision FROM query_revision WHERE singleton=1').fetchone()
            conn.execute("ALTER TABLE operations ADD COLUMN lifecycle_state TEXT NOT NULL DEFAULT 'current' CHECK(lifecycle_state IN ('current','completed','deleted'))")
            conn.execute('ALTER TABLE operations ADD COLUMN lifecycle_revision INTEGER NOT NULL DEFAULT 1 CHECK(lifecycle_revision>=1)')
            conn.execute('ALTER TABLE operations ADD COLUMN last_plan_snapshot_json TEXT')
            conn.execute("ALTER TABLE card_import_operations ADD COLUMN management_state TEXT NOT NULL DEFAULT 'current' CHECK(management_state IN ('current','completed','deleted'))")
            conn.execute('ALTER TABLE card_import_operations ADD COLUMN management_revision INTEGER NOT NULL DEFAULT 1 CHECK(management_revision>=1)')
            for field in ('task_no','material_code','drawing_no'):
                conn.execute('ALTER TABLE card_import_cards ADD COLUMN '+field+' TEXT')
            for sfc,raw in conn.execute('SELECT sfc,card_json FROM card_import_cards').fetchall():
                card=json.loads(raw)
                conn.execute('UPDATE card_import_cards SET task_no=?,material_code=?,drawing_no=? WHERE sfc=?',
                    (card['task_no'],card['material_code'],card['drawing_no'],sfc))
            conn.execute('CREATE INDEX idx_card_import_group ON card_import_cards(task_no,material_code)')
            conn.execute('CREATE INDEX idx_card_import_material ON card_import_cards(material_code)')
            conn.execute('CREATE INDEX idx_card_import_drawing ON card_import_cards(drawing_no)')
            # Projection backfill is migration, not a business edit. Preserve the
            # prior counters; activation gives the migrated copy a new epoch.
            conn.execute('UPDATE query_revision SET revision=?,plan_revision=? WHERE singleton=1',query_counters)
            conn.execute('''CREATE TABLE plan_action_previews (preview_id TEXT PRIMARY KEY,owner TEXT NOT NULL,
                expires_at TEXT NOT NULL,preview_json TEXT NOT NULL,consumed_request_id TEXT,created_at TEXT NOT NULL)''')
            conn.execute('''CREATE TABLE plan_action_receipts (request_id TEXT PRIMARY KEY,preview_id TEXT NOT NULL,
                owner TEXT NOT NULL,request_fingerprint TEXT NOT NULL,result_json TEXT NOT NULL,
                audit_refs_json TEXT NOT NULL,recorded_at TEXT NOT NULL)''')
            conn.execute('CREATE UNIQUE INDEX idx_plan_action_preview_receipt ON plan_action_receipts(preview_id)')
            conn.execute('CREATE INDEX idx_plan_action_expiry ON plan_action_previews(expires_at)')
            conn.execute('CREATE INDEX idx_operations_lifecycle ON operations(lifecycle_state,plan_status,task_id,sort_order)')
            for action in ('INSERT','UPDATE'):
                conn.execute('CREATE TRIGGER r52_lifecycle_'+action+' BEFORE '+action+''' ON operations
                    WHEN NEW.lifecycle_state!='current' AND (NEW.machine_no IS NOT NULL OR NEW.start_time IS NOT NULL
                        OR NEW.end_time IS NOT NULL OR NEW.frozen!=0)
                    BEGIN SELECT RAISE(ABORT,'historical plan cannot occupy resources or be frozen'); END''')
            conn.execute('INSERT INTO schema_migrations VALUES (?,?,?)',(13,'plan_lifecycle_v13',datetime.now(timezone(timedelta(hours=8))).isoformat()))
            conn.execute('PRAGMA user_version=13');conn.commit()
            migrations.append({'version':13,'name':'plan_lifecycle_v13'})
        if source_version < 14:
            conn.execute('INSERT INTO schema_migrations VALUES (?,?,?)',
                         (14,'repair_plan_duration_v14',datetime.now(timezone(timedelta(hours=8))).isoformat()))
            conn.execute('PRAGMA user_version=14');conn.commit()
            migrations.append({'version':14,'name':'repair_plan_duration_v14'})
        if source_version < 15:
            conn.execute('''CREATE TABLE work_hours_change_batches (
                batch_id TEXT PRIMARY KEY,kind TEXT NOT NULL CHECK(kind IN ('initialize','append','manual_create','manual_update','manual_delete')),
                source_json TEXT NOT NULL,created_at TEXT NOT NULL,added INTEGER NOT NULL,modified INTEGER NOT NULL,deleted INTEGER NOT NULL,synced_at TEXT)''')
            conn.execute('''CREATE TABLE work_hours_changes (
                id INTEGER PRIMARY KEY AUTOINCREMENT,batch_id TEXT NOT NULL REFERENCES work_hours_change_batches(batch_id),
                action TEXT NOT NULL CHECK(action IN ('add','modify','delete')),part_no TEXT NOT NULL,op_no TEXT NOT NULL,work_type TEXT NOT NULL,
                field TEXT,old_value TEXT,new_value TEXT)''')
            conn.execute('CREATE INDEX idx_work_hours_changes_batch ON work_hours_changes(batch_id)')
            conn.execute('INSERT INTO schema_migrations VALUES (?,?,?)',
                         (15,'ledger_change_log_v15',datetime.now(timezone(timedelta(hours=8))).isoformat()))
            conn.execute('PRAGMA user_version=15');conn.commit()
            migrations.append({'version':15,'name':'ledger_change_log_v15'})
        _check_schema(conn,current=True)
        validation = _validate_values(before,_inventory(conn),legacy_backfill=not bool(history))
        if source_version < 14:
            # First prove the old schema migration preserved every source value.
            # Only then apply this explicitly authorized, audited business repair.
            repairs = _repair_plan_durations(conn)
            conn.commit()
            _check_schema(conn,current=True)
            validation['normalizations'].extend(repairs)
            validation['business'] = _business_report(before,_inventory(conn))
            if repairs:
                validation['business']['original_values_preserved'] = False
                validation['business']['audited_plan_duration_repairs'] = len(repairs)
        return {'source_schema_version':source_version,'schema_version':SCHEMA_VERSION,
                'migrations':migrations,'validation':validation}


def _repair_plan_durations(conn):
    """Repair invalid current arrangements using the staged copy's calendar."""
    from backend.services.scheduling import parse_datetime, format_datetime, add_working_minutes, planned_minutes, validate_planned_times
    from backend.services.plan_state import record_event
    days = {row[0] for row in conn.execute('SELECT date FROM rest_days')}
    cursor = conn.execute('''SELECT * FROM operations WHERE lifecycle_state='current'
        AND plan_status<>'hold' AND machine_no IS NOT NULL AND machine_no<>''
        AND start_time IS NOT NULL AND start_time<>'' AND end_time IS NOT NULL AND end_time<>'' ''')
    columns = [column[0] for column in cursor.description]
    repairs = []
    for values in cursor.fetchall():
        before = dict(zip(columns, values))
        start, end = parse_datetime(before['start_time']), parse_datetime(before['end_time'])
        if end > start:
            continue
        after = dict(before, end_time=format_datetime(add_working_minutes(start, planned_minutes(before['total_time']), rest_days=days)))
        validate_planned_times(format_datetime(start), after['end_time'], before['total_time'])
        conn.execute('UPDATE operations SET end_time=? WHERE id=?', (after['end_time'], before['id']))
        audit = record_event(conn, before['plan_item_id'], 'repair_plan_duration', before, after)
        repairs.append(dict(table='operations', id=before['id'], field='end_time', before=before['end_time'],
                            after=after['end_time'], reason='end not later than start', audit_ref=audit))
    return repairs


def _apply_identity_migration(conn):
    fields = {'source_kind','card_op_id','plan_item_id'}
    existing = fields & set(_columns(conn,'operations'))
    if existing and existing != fields:
        raise MigrationError('历史来源/计划身份字段不完整，拒绝猜测补全')
    if not existing:
        _add_column(conn,'operations','source_kind',"TEXT NOT NULL DEFAULT 'legacy' CHECK(source_kind IN ('legacy','card'))")
        _add_column(conn,'operations','card_op_id',"TEXT CHECK((source_kind='legacy' AND card_op_id IS NULL) OR (source_kind='card' AND card_op_id IS NOT NULL AND length(card_op_id)=64 AND card_op_id NOT GLOB '*[^0-9a-f]*'))")
        _add_column(conn,'operations','plan_item_id','TEXT')
        ids = conn.execute('SELECT id FROM operations ORDER BY id').fetchall()
        conn.executemany('UPDATE operations SET plan_item_id=? WHERE id=?',
                         [(str(uuid4()),row[0]) for row in ids])
    conn.execute('CREATE UNIQUE INDEX idx_operations_plan_item_id ON operations(plan_item_id)')
    for action in ('insert','update'):
        conn.execute('''CREATE TRIGGER guard_operations_identity_%s BEFORE %s ON operations
                        WHEN NEW.plan_item_id IS NULL OR length(NEW.plan_item_id)!=36
                          OR NEW.plan_item_id NOT GLOB '????????-????-????-????-????????????'
                          OR length(replace(NEW.plan_item_id,'-',''))!=32
                          OR replace(NEW.plan_item_id,'-','') GLOB '*[^0-9a-f]*'
                          OR NEW.source_kind IS NULL OR NEW.source_kind NOT IN ('legacy','card')
                          OR (NEW.source_kind='legacy' AND NEW.card_op_id IS NOT NULL)
                          OR (NEW.source_kind='card' AND (NEW.card_op_id IS NULL
                              OR length(NEW.card_op_id)!=64 OR NEW.card_op_id GLOB '*[^0-9a-f]*'))
                        BEGIN SELECT RAISE(ABORT,'invalid persistent plan identity or card association'); END''' % (action,action.upper()))
    _check_identity(conn)


def migrate_copy(source_path: str, target_path: str) -> dict:
    """Migrate/validate a new full copy. Source and pre-existing targets remain intact."""
    backup_database(source_path,target_path)
    try:
        return _upgrade(target_path)
    except Exception:
        remove_copy(target_path)
        raise


def create_database(target_path):
    with Path(target_path).open('xb'):
        pass
    try:
        return _upgrade(target_path,fresh=True)
    except Exception:
        remove_copy(target_path)
        raise


def is_current(path):
    with closing(readonly_connection(path)) as conn:
        if not _columns(conn,'schema_migrations'):
            return False
        _check_schema(conn,current=True)
        return conn.execute('PRAGMA user_version').fetchone()[0] == SCHEMA_VERSION
