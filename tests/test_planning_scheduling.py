"""FIELD-20261109-01: persisted arrangements must have positive duration."""
from card_test_utils import CardDatabaseCase


SETUP = '''
from datetime import datetime
from unittest.mock import patch
from backend.routers import tasks
from backend.schemas import AssignIn, BatchAssignIn, RestDayIn, FreezeIn, PlanHoursIn, ExtraTimeIn
from backend.services import scheduling
hours(kind='CNC',prep=0,proc=0,setup=0,ppf=1)
import_card_tasks(publish([card(names=('铣削','铣削'))]))
first,second=rows()
'''


class FieldSchedulingTests(CardDatabaseCase):
    def test_single_zero_and_half_minute_are_one_minute(self):
        self.run_code(SETUP+'''
for total in (0,0.5):
    with db.get_db() as con:con.execute('UPDATE operations SET total_time=? WHERE id=?',(total,first['id']))
    result=tasks.assign_operation(first['id'],AssignIn(machine_no='CNC-01',start_time='2026-10-02 08:00'))
    assert result['start_time']=='2026-10-02 08:00'
    assert result['end_time']=='2026-10-02 08:01',result
''')

    def test_batch_zero_and_half_minute_are_one_minute(self):
        self.run_code(SETUP+'''
with db.get_db() as con:con.execute('UPDATE operations SET total_time=0.5 WHERE id=?',(second['id'],))
with patch.object(tasks,'auto_calc_start',return_value=datetime(2026,10,2,8)):
    result=tasks.batch_assign_operations(BatchAssignIn(op_ids=[first['id'],second['id']],machine_no='CNC-01'))
assert result['updated']==2
assert [r['end_time'] for r in result['operations']]==['2026-10-02 08:01','2026-10-02 08:01'],result
''')

    def test_zero_hours_edit_and_zero_append_keep_positive_duration(self):
        self.run_code(SETUP+'''
with db.get_db() as con:con.execute('UPDATE operations SET process_time=0.1,total_time=10 WHERE id=?',(first['id'],))
tasks.assign_operation(first['id'],AssignIn(machine_no='CNC-01',start_time='2026-10-02 08:00'))
assert rows()[0]['end_time']=='2026-10-02 08:10'
changed=tasks.edit_plan_hours(first['plan_item_id'],PlanHoursIn(hours=dict(process_time=0),override_conflicts=True))
assert changed['after']['end_time']=='2026-10-02 08:01',changed
appended=tasks.add_extra_time(first['id'],ExtraTimeIn(extra_minutes=0,override_conflicts=True))
assert appended['end_time']=='2026-10-02 08:01',appended
''')

    def test_reschedule_zero_and_half_minute_keep_positive_duration(self):
        self.run_code(SETUP+'''
with db.get_db() as con:
    con.execute("UPDATE operations SET machine_no='CNC-01',start_time='2026-10-02 08:00',end_time='2026-10-02 08:00'")
    con.execute('UPDATE operations SET total_time=0.5 WHERE id=?',(second['id'],))
    with patch.object(scheduling,'auto_calc_start',return_value=datetime(2026,10,2,8)):
        scheduling.reschedule_all(con)
assert all(r['end_time']=='2026-10-02 08:01' for r in rows()),rows()
''')

    def test_frozen_restday_unfreeze_cancel_does_not_invert(self):
        self.run_code(SETUP+'''
from backend.routers.restdays import upsert_rest_day,delete_rest_day
with db.get_db() as con:con.execute('UPDATE operations SET total_time=2 WHERE id=?',(first['id'],))
tasks.assign_operation(first['id'],AssignIn(machine_no='CNC-01',start_time='2026-10-02 20:59'))
tasks.freeze_operation(first['id'],FreezeIn(frozen=True))
upsert_rest_day(RestDayIn(date='2026-10-03'))
tasks.freeze_operation(first['id'],FreezeIn(frozen=False))
delete_rest_day('2026-10-03')
result=rows()[0]
assert result['start_time']=='2026-10-02 20:59'
assert result['end_time']=='2026-10-03 00:01',result
''')

    def test_end_only_shift_equal_boundary_recomputes_using_updated_calendar(self):
        self.run_code(SETUP+'''
from backend.routers.restdays import delete_rest_day
with db.get_db() as con:
    con.execute("INSERT INTO rest_days VALUES ('2026-10-03','fixture')")
    con.execute("UPDATE operations SET machine_no='CNC-01',start_time='2026-10-02 08:00',end_time='2026-10-03 08:00',total_time=0 WHERE id=?",(first['id'],))
scheduling.invalidate_rest_days_cache();scheduling._get_rest_days()
delete_rest_day('2026-10-03')
assert rows()[0]['end_time']=='2026-10-02 08:01',rows()
''')

    def test_single_and_batch_reject_computed_inversion_atomically(self):
        self.run_code(SETUP+'''
for batch in (False,True):
    before=rows()
    def invalid_end(start,minutes):return start
    with patch.object(tasks,'add_working_minutes',side_effect=invalid_end):
        try:
            if batch:tasks.batch_assign_operations(BatchAssignIn(op_ids=[first['id'],second['id']],machine_no='CNC-01'))
            else:tasks.assign_operation(first['id'],AssignIn(machine_no='CNC-01',start_time='2026-10-02 08:00'))
        except Exception as exc:
            assert getattr(exc,'status_code',None)==400,repr(exc)
            assert exc.detail=='该工序计算后结束时间不晚于开始（工时 0 分钟），请检查工时',exc.detail
        else:raise AssertionError('inverted arrangement saved')
    assert rows()==before
''')

    def test_hours_and_append_reject_inversion_before_save(self):
        self.run_code(SETUP+'''
tasks.assign_operation(first['id'],AssignIn(machine_no='CNC-01',start_time='2026-10-02 08:00'))
for append in (False,True):
    before=rows()
    with patch.object(scheduling,'add_working_minutes',side_effect=lambda start,minutes:start):
        try:
            if append:tasks.add_extra_time(first['id'],ExtraTimeIn(extra_minutes=0,override_conflicts=True))
            else:tasks.edit_plan_hours(first['plan_item_id'],PlanHoursIn(hours=dict(process_time=0),override_conflicts=True))
        except Exception as exc:
            assert getattr(exc,'status_code',None)==400,repr(exc)
            assert exc.detail=='该工序计算后结束时间不晚于开始（工时 0 分钟），请检查工时',exc.detail
        else:raise AssertionError('inverted hours change saved')
    assert rows()==before
''')

    def test_upgrade_repairs_current_bad_rows_including_frozen_once_with_audit(self):
        self.run_code(SETUP+'''
from backend.services import migrations
from contextlib import closing
source=root/'v13.db'
migrations.backup_database(db.DB_PATH,source)
with closing(sqlite3.connect(str(source))) as con:
    con.execute('DROP TABLE work_hours_changes');con.execute('DROP TABLE work_hours_change_batches')
    con.execute('DELETE FROM schema_migrations WHERE version>13');con.execute('PRAGMA user_version=13')
    con.execute("INSERT INTO rest_days VALUES ('2026-10-03','source-calendar')")
    con.execute("UPDATE operations SET machine_no='CNC-01',start_time='2026-10-03 08:00',end_time='2026-10-03 08:00',total_time=0,frozen=1 WHERE id=?",(first['id'],))
    con.execute("UPDATE operations SET machine_no='CNC-02',start_time='2026-10-02 08:00',end_time='2026-10-01 08:00',total_time=0.5 WHERE id=?",(second['id'],))
    con.commit()
target=root/'v14.db';report=migrations.migrate_copy(source,target)
assert report['schema_version']==15,report
with closing(sqlite3.connect(str(target))) as con:
    repaired=con.execute('SELECT start_time,end_time,frozen FROM operations ORDER BY id').fetchall()
    assert repaired==[('2026-10-03 08:00','2026-10-04 00:01',1),('2026-10-02 08:00','2026-10-02 08:01',0)],repaired
    events=con.execute('SELECT plan_item_id,action,before_json,after_json,actor FROM plan_events ORDER BY id').fetchall()
    assert len(events)==2,events
    for identifier,action,before,after,actor in events:
        assert action=='repair_plan_duration' and actor=='test-planning'
        old,new=json.loads(before),json.loads(after)
        assert old['plan_item_id']==identifier==new['plan_item_id']
        assert new['end_time']>new['start_time']
        assert {k:v for k,v in old.items() if k!='end_time'}=={k:v for k,v in new.items() if k!='end_time'}
again=root/'again.db';second_report=migrations.migrate_copy(target,again)
assert second_report['migrations']==[],second_report
with closing(sqlite3.connect(str(again))) as con:
    assert con.execute('SELECT plan_item_id,action,before_json,after_json,actor FROM plan_events ORDER BY id').fetchall()==events
    assert con.execute('SELECT start_time,end_time,frozen FROM operations ORDER BY id').fetchall()==repaired
with closing(sqlite3.connect(str(source))) as con:
    assert con.execute('PRAGMA user_version').fetchone()[0]==13
    assert con.execute('SELECT COUNT(*) FROM plan_events').fetchone()[0]==0
''')

    def test_upgrade_leaves_hold_incomplete_valid_and_historical_rows_untouched(self):
        self.run_code(SETUP+'''
from backend.services import migrations
from contextlib import closing
source=root/'v13.db';migrations.backup_database(db.DB_PATH,source)
with closing(sqlite3.connect(str(source))) as con:
    con.row_factory=sqlite3.Row
    con.execute('DROP TABLE work_hours_changes');con.execute('DROP TABLE work_hours_change_batches')
    con.execute('DELETE FROM schema_migrations WHERE version>13');con.execute('PRAGMA user_version=13')
    con.execute("UPDATE operations SET plan_status='hold' WHERE id=?",(first['id'],))
    con.execute("UPDATE operations SET machine_no=NULL,start_time='2026-10-02 08:00',end_time='2026-10-02 08:00' WHERE id=?",(second['id'],))
    for state in ('current','completed','deleted'):
        con.execute("INSERT INTO operations(task_id,op_no,plan_item_id,lifecycle_state,machine_no,start_time,end_time) VALUES (?,'99',?,?,?,?,?)",(first['task_id'],str(uuid4()),state,'CNC-01' if state=='current' else None,'2026-10-02 08:00' if state=='current' else None,'2026-10-02 08:01' if state=='current' else None))
    con.commit();before=[dict(r) for r in con.execute('SELECT * FROM operations ORDER BY id')]
target=root/'v14.db';migrations.migrate_copy(source,target)
with closing(sqlite3.connect(str(target))) as con:
    con.row_factory=sqlite3.Row
    assert [dict(r) for r in con.execute('SELECT * FROM operations ORDER BY id')]==before
    assert con.execute('SELECT COUNT(*) FROM plan_events').fetchone()[0]==0
''')
