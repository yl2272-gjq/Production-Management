"""Backend regressions for the third planning patch."""
from card_test_utils import CardDatabaseCase


SETUP = '''
from backend.services import card_import as ci, workhours_service as wh

HOURS = dict(prep_time=0, process_time=4, setup_time=0, parts_per_fixture=2)

def count(sql, *args):
    with db.get_db() as con:
        return con.execute(sql, args).fetchone()[0]

def table(name):
    with db.get_db() as con:
        return [tuple(row) for row in con.execute('SELECT * FROM ' + name + ' ORDER BY rowid')]

def revision():
    return count("SELECT coalesce(max(CAST(value AS INTEGER)),0) FROM config WHERE key='auto_receive_hours_revision'")

def snapshot():
    names = ('work_hours', 'work_hours_change_batches', 'work_hours_changes',
             'tasks', 'operations', 'card_import_operations', 'card_import_cards', 'config')
    return {name: table(name) for name in names}
'''


class InsertLedgerRowTests(CardDatabaseCase):
    def test_shared_insert_runs_in_caller_transaction(self):
        self.run_code(SETUP + '''
data = dict(HOURS, part_no='P1', part_name='零件', op_no='1', op_content='铣削', work_type='铣床')
with db.get_db() as con:
    con.execute('BEGIN IMMEDIATE')
    row = wh.insert_ledger_row(con, data, {'page': 'test'})
    assert row['id'] and row['product_no'] == ''
    assert json.loads(con.execute('SELECT source_json FROM work_hours_change_batches').fetchone()[0]) == {'page': 'test'}
    assert con.execute("SELECT value FROM config WHERE key='auto_receive_hours_revision'").fetchone()[0] == '1'
    con.execute('ROLLBACK')
assert count('SELECT count(*) FROM work_hours') == 0
assert count('SELECT count(*) FROM work_hours_change_batches') == 0
assert revision() == 0
row = wh.create_work_hour(dict(data, work_type='CNC'))
assert row['id'] and row['work_type'] == 'CNC'
assert count("SELECT count(*) FROM work_hours_change_batches WHERE kind='manual_create'") == 1
with db.get_db() as con:
    src = con.execute('SELECT source_json FROM work_hours_change_batches').fetchone()[0]
assert json.loads(src) == {'page': 'workhours'}
''')


class CardFillTests(CardDatabaseCase):
    def test_unchecked_keeps_ledger_untouched(self):
        self.run_code(SETUP + '''
import_card_tasks(publish([card(names=('铣削',))]))
op_id = count('SELECT card_op_id FROM card_import_operations')
before = revision()
result = ci.resolve_batch_hours(op_id, HOURS, '铣床', 'estimate')
assert result['saved_to_ledger'] is False and result['ledger_id'] is None and result['also_applied'] == 0
assert count('SELECT count(*) FROM work_hours') == count('SELECT count(*) FROM work_hours_change_batches') == 0
assert revision() == before
assert rows()[0]['process_time'] == 4
assert count('SELECT hours_source FROM card_import_operations') == 'estimate'
''')

    def test_checked_writes_ledger_plan_and_applies_same_key_cards(self):
        self.run_code(SETUP + '''
cards = [card(sfc=sfc, names=(name,), drawing='PA.9')
         for sfc, name in [('SFC-A', '铣削'), ('SFC-B', '铣削'), ('SFC-C', '钻孔')]]
import_card_tasks(publish(cards))
op_ids = {c['sfc']: c['operations'][0]['card_op_id'] for c in cards}
before = revision()
entered_hours = dict(HOURS, prep_time=3, setup_time=1)
result = ci.resolve_batch_hours(op_ids['SFC-A'], entered_hours, '铣床', 'estimate', save_to_ledger=True)
assert result['saved_to_ledger'] is True and result['also_applied'] == 1, result
assert result['hours_source'] == 'ledger' and result['status'] == 'imported'
assert revision() == before + 1
with db.get_db() as con:
    ledger, = map(dict, con.execute('SELECT * FROM work_hours'))
    expected = dict(entered_hours, product_no='', part_no='PA.9', part_name='零件', op_no='1', op_content='铣削', work_type='铣床')
    assert {key: ledger[key] for key in expected} == expected, ledger
    assert ledger['id'] == result['ledger_id']
    batch, = con.execute('SELECT kind,source_json FROM work_hours_change_batches')
    assert batch[0] == 'manual_create'
    assert json.loads(batch[1]) == {'page': 'plan', 'sfc': 'SFC-A', 'card_op_id': op_ids['SFC-A']}
    states = {r[0]: tuple(r)[1:] for r in con.execute('SELECT sfc,status,hours_source,ledger_id FROM card_import_operations')}
    for sfc in ('SFC-A', 'SFC-B'):
        assert states[sfc] == ('imported', 'ledger', ledger['id']), states
        saved = con.execute('SELECT value FROM config WHERE key=?', ('workhours_source:' + op_ids[sfc],)).fetchone()
        assert json.loads(saved[0]) == ledger
    assert states['SFC-C'][0] == 'pending_hours', states
    assert con.execute("SELECT count(*) FROM config WHERE key LIKE 'workhours_source:%'").fetchone()[0] == 2
plans = rows()
assert len(plans) == 2
assert all({key: row[key] for key in entered_hours} == entered_hours for row in plans), plans
wh.update_work_hour(ledger['id'], dict(process_time=99))
assert sorted(row['process_time'] for row in rows()) == [4, 4], 'ledger edit leaked into adopted plans'
''')

    def test_checked_rejections_leave_everything_unchanged(self):
        self.run_code(SETUP + '''
a = card(names=('铣削',), drawing='PA.9')
import_card_tasks(publish([a]))
op_id = a['operations'][0]['card_op_id']
duplicate_id = hours(name='其他名', drawing='PA.9', kind='铣床', seq='1')
duplicate = ('台账里已有相同的记录：零件号 PA.9、工序号 1、加工类型 铣床'
             '（记录号 %s），请直接修改那一条' % duplicate_id)
wrong_source = '只有填写本批工时时才能存入台账'

def refused(values, source, message):
    before = snapshot()
    try:
        ci.resolve_batch_hours(op_id, values, '铣床', source, save_to_ledger=True)
    except ValueError as exc:
        assert str(exc) == message, str(exc)
    else:
        raise AssertionError('accepted ' + message)
    assert snapshot() == before, message

refused(dict(HOURS, process_time=0), 'estimate', '存进台账的工序工时不能为 0')
refused(dict(HOURS, process_time=-1), 'estimate', '存进台账的工序工时不能为 0')
refused(HOURS, 'estimate', duplicate)
for src in ('manual', 'ledger'):
    refused(HOURS, src, wrong_source)
with db.get_db() as con:
    con.execute('UPDATE card_import_cards SET card_json=?', (json.dumps(dict(a, material_name='')),))
refused(HOURS, 'estimate', '零件名不能为空')
''')

    def test_checkbox_refused_when_candidates_exist(self):
        self.run_code(SETUP + '''
hours(name='铣削', drawing='PA.9', kind='铣床', seq='5')
hours(name='铣削', drawing='PA.9', kind='钻床', seq='6')
a = card(names=('铣削',), drawing='PA.9')
import_card_tasks(publish([a]))
op_id = a['operations'][0]['card_op_id']
assert count('SELECT status FROM card_import_operations') == 'ambiguous'
before = snapshot()
try:
    ci.resolve_batch_hours(op_id, HOURS, '铣床', 'estimate', save_to_ledger=True)
except ValueError as exc:
    assert str(exc) == '台账里已有这道工序，要改请到‘工时台账’页面', str(exc)
else:
    raise AssertionError('checkbox accepted with candidates')
assert snapshot() == before
''')

    def test_apply_skips_ineligible_operations(self):
        self.run_code(SETUP + '''
from backend.services.plan_state import source_lifecycle

def publish_v2(cards, generation, revoked=None):
    shared = Path(publish(cards, generation))
    pointer = shared / 'current.json'
    index = json.loads(pointer.read_text())
    index['schema_version'] = 2
    for name in index['packages']:
        path = shared / name
        manifest = json.loads(path.read_text())
        manifest.update(schema_version=2, publisher_instance_id='11111111-1111-4111-8111-111111111111')
        entry = manifest['files'][0]
        payload_path = shared / entry['path']
        payload = json.loads(payload_path.read_text(encoding='utf-8'))
        payload['schema_version'] = 2
        for row in payload.get('cards', ()):
            row['lifecycle'] = (dict(status='revoked', revision=2, changed_at='2026-10-07T10:00:00+08:00')
                                if row['sfc'] == revoked else dict(status='active', revision=1, changed_at=None))
        raw = json.dumps(payload, ensure_ascii=False).encode()
        payload_path.write_bytes(raw)
        entry.update(size=len(raw), sha256=hashlib.sha256(raw).hexdigest())
        path.write_text(json.dumps(manifest))
    pointer.write_text(json.dumps(index))
    return str(shared)

cards = [card(sfc='SFC-' + suffix, names=('铣削',), drawing='PA.9', **kwargs)
         for suffix, kwargs in [('A', {}), ('COMPLETE', {}), ('REVOKED', {}),
                                 ('QTY', {'quantity': '2.5'}), ('AMBIGUOUS', {}),
                                 ('CONFLICT', {'material': 'MAT-3'})]]
cards.append(card(sfc='SFC-OTHER', names=('铣削',), drawing='PB.1', material='MAT-2'))
first_import = import_card_tasks(publish_v2(cards, 1))
assert first_import['state'] == 'ok', first_import
assert import_card_tasks(publish_v2(cards, 2, revoked='SFC-REVOKED'))['state'] == 'ok'
op_ids = {c['sfc']: c['operations'][0]['card_op_id'] for c in cards}
with db.get_db() as con:
    con.execute("UPDATE card_import_operations SET management_state='completed' WHERE sfc='SFC-COMPLETE'")
    con.execute("UPDATE card_import_operations SET status='ambiguous' WHERE sfc='SFC-AMBIGUOUS'")
    conflict = card(sfc='ARCHIVED', drawing='PD.4', material='MAT-3')
    con.execute('INSERT INTO card_import_cards(sfc,card_json,task_no,material_code,drawing_no) VALUES (?,?,?,?,?)',
                (conflict['sfc'], json.dumps(conflict), conflict['task_no'], conflict['material_code'], conflict['drawing_no']))
    assert source_lifecycle(con, op_ids['SFC-REVOKED'])['status'] == 'revoked'
    expected_status = {'SFC-AMBIGUOUS': 'ambiguous', 'SFC-QTY': 'blocked_quantity'}
    untouched = [tuple(r) for r in con.execute("SELECT * FROM card_import_operations WHERE sfc<>'SFC-A' ORDER BY sfc")]
    assert len(untouched) == 6, untouched
    for r in con.execute("SELECT sfc,status FROM card_import_operations WHERE sfc<>'SFC-A'"):
        assert r['status'] == expected_status.get(r['sfc'], 'pending_hours'), tuple(r)
result = ci.resolve_batch_hours(op_ids['SFC-A'], HOURS, '铣床', 'estimate', save_to_ledger=True)
assert result['also_applied'] == 0 and len(rows()) == 1, result
with db.get_db() as con:
    assert [tuple(r) for r in con.execute("SELECT * FROM card_import_operations WHERE sfc<>'SFC-A' ORDER BY sfc")] == untouched
''')

    def test_write_failure_after_plan_creation_rolls_back_whole_transaction(self):
        self.run_code(SETUP + '''
from unittest.mock import patch
a = card(names=('铣削',))
import_card_tasks(publish([a]))
op_id = a['operations'][0]['card_op_id']
before = snapshot()
create = ci._create_plan
def fail_after_create(*args, **kwargs):
    create(*args, **kwargs)
    raise RuntimeError('forced write failure')
with patch.object(ci, '_create_plan', side_effect=fail_after_create):
    try:
        ci.resolve_batch_hours(op_id, HOURS, '铣床', 'estimate', save_to_ledger=True)
    except RuntimeError as exc:
        assert str(exc) == 'forced write failure'
    else:
        raise AssertionError('expected a write failure')
assert snapshot() == before
''')

    def test_route_saves_and_returns_exact_duplicate_detail(self):
        self.run_code(SETUP + '''
from fastapi import HTTPException
from backend.routers.tasks import confirm_card_hours
from backend.schemas import BatchHoursIn
a = card(sfc='SFC-A', names=('铣削',), drawing='PA.9')
b = card(sfc='SFC-B', names=('钻孔',), drawing='PB.1', material='MAT-2')
import_card_tasks(publish([a, b]))
data = BatchHoursIn(hours=HOURS, work_type='铣床', source='estimate', save_to_ledger=True)
result = confirm_card_hours(a['operations'][0]['card_op_id'], data)
assert result['saved_to_ledger'] is True and result['ledger_id'] and result['also_applied'] == 0, result
duplicate_id = hours(name='其他名', drawing='PB.1', kind='铣床', seq='1')
before = snapshot()
try:
    confirm_card_hours(b['operations'][0]['card_op_id'], data)
except HTTPException as exc:
    assert exc.status_code == 400
    assert exc.detail == ('台账里已有相同的记录：零件号 PB.1、工序号 1、加工类型 铣床'
                          '（记录号 %s），请直接修改那一条' % duplicate_id), exc.detail
else:
    raise AssertionError('route accepted a duplicate')
assert snapshot() == before
''')

    def test_saved_row_syncs_to_local_mirror_log_and_latest_ledger(self):
        self.run_code(SETUP + '''
import csv
from unittest.mock import patch
from backend.services import hours_import_service as hi, ledger_mirror as lm
a = card(names=('铣削',), drawing='PA.9')
import_card_tasks(publish([a]))
op_id = a['operations'][0]['card_op_id']
result = ci.resolve_batch_hours(op_id, HOURS, '铣床', 'estimate', save_to_ledger=True)
assert result['saved_to_ledger'] is True
mirror = root / 'mirror'
mirror.mkdir()
cfg = dict(get_config(), backup_mirror_dir=str(mirror))
with patch.object(lm, 'get_config', return_value=cfg):
    lm.sync_once(0)
    lm.sync_once(11)
log, = (mirror / '台账/变化日志').glob('*-manual_create-*.csv')
with log.open(encoding='utf-8-sig', newline='') as stream:
    csv_rows = list(csv.reader(stream))
assert csv_rows[1][2] == '已核验', csv_rows
entries, _, _ = hi._excel_values(mirror / '台账/最新台账.xlsx')
entry, = entries
expected = dict(HOURS, product_no='', part_no='PA.9', part_name='零件', op_no='1', op_content='铣削', work_type='铣床')
assert entry['row'] == expected, entry
''')


class ReceiverErrorTests(CardDatabaseCase):
    def test_read_error_prefix_depends_on_exception_type(self):
        self.run_code("""
from contextlib import nullcontext
from unittest.mock import Mock, patch
from backend import task_receive_core as core

for exception, expected in [(OSError('net'), '共享不可用，任务读取失败：net'),
                            (ValueError('坏包'), '任务读取失败：坏包')]:
    worker = core.Receiver('B', 'test', lambda: str(root), Mock(side_effect=exception),
                           Mock(), dict, nullcontext(), clock=lambda: 100)
    with patch.object(core, 'write_receipt'):
        status = worker.run(force=True)
    assert status['error'] == expected, status
""")

    def test_receipt_error_prefix_depends_on_exception_type(self):
        self.run_code("""
from contextlib import nullcontext
from unittest.mock import patch
from backend import task_receive_core as core

for exception, expected in [(OSError('net'), '共享不可用，接收状态写入失败：net'),
                            (ValueError('坏包'), '接收状态写入失败：坏包')]:
    worker = core.Receiver('B', 'test', lambda: str(root), lambda: ('signature', None),
                           dict, dict, nullcontext(), clock=lambda: 100)
    with patch.object(core, 'write_receipt', side_effect=exception):
        status = worker.run(force=True)
    assert status['error'] is None and status['receipt_error'] == expected, status
""")


class PointerReplaceTests(CardDatabaseCase):
    def test_replace_reported_busy_after_our_bytes_landed_is_success(self):
        self.run_code("""
from unittest.mock import patch
from backend.services import plan_publication as pp

shared = root / 'share_root'
pointer = shared / pp.POINTER
pointer.parent.mkdir(parents=True, exist_ok=True)
pointer.write_bytes(b'old')
raw = b'new'

def replace_busy(source, target):
    assert Path(source).read_bytes() == raw and Path(target) == pointer
    pointer.write_bytes(raw)
    exc = PermissionError(13, 'in use')
    exc.winerror = 32
    raise exc

with patch.object(pp.os, 'replace', side_effect=replace_busy) as replace:
    retries = pp._replace_pointer(shared, raw, b'old')
assert retries == 0 and replace.call_count == 1
assert pointer.read_bytes() == raw
""")

    def test_replace_protects_intervening_third_party_bytes(self):
        self.run_code("""
from unittest.mock import patch
from backend.services import plan_publication as pp

shared = root / 'share_root'
pointer = shared / pp.POINTER
pointer.parent.mkdir(parents=True, exist_ok=True)
pointer.write_bytes(b'old')

def replace_busy(source, target):
    pointer.write_bytes(b'third party')
    exc = PermissionError(13, 'in use')
    exc.winerror = 32
    raise exc

with patch.object(pp.os, 'replace', side_effect=replace_busy) as replace:
    try:
        pp._replace_pointer(shared, b'new', b'old')
    except pp.PublishGuardError as exc:
        assert str(exc) == '共享计划指针在发布期间改变，保留新指针并人工核查', str(exc)
    else:
        raise AssertionError('overwrote a third-party pointer')
assert replace.call_count == 1
assert pointer.read_bytes() == b'third party'
""")


class SatisfiedSnapshotTests(CardDatabaseCase):
    def test_targets_use_one_snapshot_for_filter_and_badge(self):
        self.run_code(SETUP + '''
from unittest.mock import patch
from backend.routers.tasks import action_targets
from backend.services import jj_actuals

a = card(sfc='SFC-A', names=('铣削',))
b = card(sfc='SFC-B', names=('铣削',))
hours()
import_card_tasks(publish([a, b]))
op_id = a['operations'][0]['card_op_id']
pointer = Path(get_config()['share_root']) / '报工数据/JJ/current.json'
pointer.parent.mkdir(parents=True)
pointer.write_text('{}', encoding='utf8')
report = dict(
    rows=[dict(card_op_id=op_id, unit_code='JJ', channel='quality', qualified_qty=a['quantity'], voided=0)],
    coverage=[dict(channel='quality', available=1, status='ok', covered_card_op_ids_json=json.dumps([op_id]))],
)
with patch.object(jj_actuals, 'read_publication', return_value={'manifest': {'generation': 1}}), patch.object(jj_actuals, '_read_sqlite', return_value=report):
    assert jj_actuals.refresh(0)['state'] == 'ok'
initial = jj_actuals.satisfied_ids()
assert initial == {op_id}, initial
with patch.object(jj_actuals, 'satisfied_ids', side_effect=[initial, set()]) as marks:
    result = action_targets(satisfied_only=True)
assert result['total'] == len(result['items']) == 1, result
assert result['items'][0]['card_op_id'] == op_id, result
assert all(row['jj_satisfied'] is True for row in result['items']), result
assert marks.call_count == 1
''')


class DrawingConflictTests(CardDatabaseCase):
    def test_skips_waiting_card_conflicted_in_second_catalog(self):
        self.run_code(SETUP + '''
a = card(sfc='CONFLICT-A', task='TASK-A', names=('铣削',))
x = card(sfc='SAVE-X', task='TASK-X', names=('铣削',))
c = card(sfc='CONFLICT-C', task='TASK-A', drawing='OTHER-DRAWING', names=('铣削',))
a_op = a['operations'][0]['card_op_id']
x_op = x['operations'][0]['card_op_id']
first = import_card_tasks(publish([a, x], generation=1))
assert first['state'] == 'ok' and first['pending_hours'] == 2, first
second = import_card_tasks(publish([a, x, c], generation=2))
assert second['state'] == 'ok' and second['version']['generation'] == 2, second
for sfc in (a['sfc'], c['sfc']):
    assert any(msg.startswith(sfc + ':') and '冲突图号' in msg for msg in second['errors']), second
assert count('SELECT count(*) FROM card_import_cards WHERE sfc=?', c['sfc']) == 0
assert rows() == []
sql = 'SELECT * FROM card_import_operations WHERE card_op_id=?'
with db.get_db() as con:
    before = dict(con.execute(sql, (a_op,)).fetchone())
assert before['status'] == 'pending_hours' and before['management_state'] == 'current', before

result = ci.resolve_batch_hours(x_op, HOURS, '铣床', 'estimate', save_to_ledger=True)
assert result['saved_to_ledger'] and result['status'] == 'imported', result
assert result['also_applied'] == 0, result
assert [plan['card_op_id'] for plan in rows()] == [x_op]
with db.get_db() as con:
    assert dict(con.execute(sql, (a_op,)).fetchone()) == before
''')

    def test_clean_catalog_records_empty_conflicts_and_applies_waiting_card(self):
        self.run_code(SETUP + '''
a = card(sfc='WAIT-A', task='TASK-A', names=('铣削',))
x = card(sfc='SAVE-X', task='TASK-X', names=('铣削',))
a_op = a['operations'][0]['card_op_id']
x_op = x['operations'][0]['card_op_id']
imported = import_card_tasks(publish([a, x]))
assert imported['state'] == 'ok' and imported['pending_hours'] == 2 and not imported['errors'], imported
with db.get_db() as con:
    source = ci._source(con)
assert source.get('drawing_conflicts') == [], source
assert count('SELECT count(*) FROM work_hours') == 0

result = ci.resolve_batch_hours(x_op, HOURS, '铣床', 'estimate', save_to_ledger=True)
assert result['saved_to_ledger'] and result['also_applied'] == 1, result
assert {plan['card_op_id'] for plan in rows()} == {a_op, x_op}
assert count('SELECT ledger_id FROM card_import_operations WHERE card_op_id=?', a_op) == result['ledger_id']
''')

    def test_legacy_source_without_conflicts_field_skips_all_waiting_cards(self):
        self.run_code(SETUP + '''
x = card(sfc='SAVE-X', task='TASK-X', names=('铣削',))
waiting = [card(sfc='WAIT-' + task, task=task, names=('铣削',)) for task in ('TASK-A', 'TASK-B')]
x_op = x['operations'][0]['card_op_id']
imported = import_card_tasks(publish([x, *waiting]))
assert imported['state'] == 'ok' and imported['pending_hours'] == 3, imported
with db.get_db() as con:
    source = ci._source(con)
    source.pop('drawing_conflicts', None)
    con.execute("UPDATE config SET value=? WHERE key='card_import_source'", (json.dumps(source),))
sql = 'SELECT * FROM card_import_operations WHERE card_op_id<>? ORDER BY card_op_id'
with db.get_db() as con:
    assert 'drawing_conflicts' not in ci._source(con)
    before = [dict(row) for row in con.execute(sql, (x_op,))]
assert [row['status'] for row in before] == ['pending_hours', 'pending_hours'], before

result = ci.resolve_batch_hours(x_op, HOURS, '铣床', 'estimate', save_to_ledger=True)
assert result['saved_to_ledger'] and result['status'] == 'imported', result
assert result['also_applied'] == 0, result
assert [plan['card_op_id'] for plan in rows()] == [x_op]
with db.get_db() as con:
    assert [dict(row) for row in con.execute(sql, (x_op,))] == before
''')

    def test_failed_catalog_import_preserves_sorted_conflicts(self):
        self.run_code(SETUP + '''
a = card(sfc='A', task='TASK-A', names=('铣削',))
b = card(sfc='B', task='TASK-B', material='MAT-2', names=('铣削',))
c = card(sfc='C', task='TASK-A', drawing='OTHER-DRAWING', names=('铣削',))
d = card(sfc='D', task='TASK-B', material='MAT-2', drawing='THIRD-DRAWING',
         names=('采购',), units=('CG',))
successful = import_card_tasks(publish([b, d, a, c]))
assert successful['state'] == 'ok' and successful['errors'], successful
with db.get_db() as con:
    before = ci._source(con)
failed = import_card_tasks(publish([b, d, a], generation=2))
assert failed['state'] == 'refresh_failed' and failed['code'] == 'card_conflict', failed
assert failed['version'] == successful['version'], failed
with db.get_db() as con:
    after = ci._source(con)
assert after.get('drawing_conflicts') == before.get('drawing_conflicts') == [
    ['TASK-A', 'MAT-1'], ['TASK-B', 'MAT-2']
], (before.get('drawing_conflicts'), after.get('drawing_conflicts'))
''')
