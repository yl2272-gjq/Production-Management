"""
Task and operation API routes.
"""

import math
import json
import os
import shutil
from uuid import uuid4

from fastapi import APIRouter, UploadFile, File, Query, HTTPException
from backend.database import get_db, read_db, serialized
from backend.runtime_config import get_config
from backend.schemas import (
    OperationOut, DeleteResult, AssignIn, BatchAssignIn, SplitIn,
    FreezeIn, BatchFreezeIn, ClearTimeIn, BatchDeleteTasksIn, ExtraTimeIn,
    BatchDeadlineIn, DeadlineResult,
    BatchHoursIn,
    PlanHoursIn, PlanStateIn, PlanSplitIn, PlanMergeIn,
)
from backend.services.importer import import_tasks_from_excel
from backend.services.card_import import import_card_tasks, list_card_imports, resolve_batch_hours
from backend.services.plan_state import change_plan_state, split_plan_item, merge_plan_items, guard_current, preview_plan_action, apply_plan_action, plan_capability, _group, _target, register_source_action_filter
from backend.services.plan_publication import publish_plan, publication_status
from backend.services.scheduling import (
    parse_datetime,
    format_datetime,
    add_working_minutes,
    planned_minutes, validate_planned_times,
    auto_calc_start,
    split_quantities,
    skip_rest_days,
    update_plan_hours, plan_conflicts,
)

router = APIRouter(prefix="/api/tasks", tags=["tasks"])


@router.post('/publication/recovery/preview')
def recovery_publication_preview():
    from backend.services.plan_publication import preview_recovery_publication
    try:return preview_recovery_publication()
    except (ValueError,OSError) as exc:raise HTTPException(status_code=400,detail=str(exc))


@router.post('/publication/recovery/confirm')
def recovery_publication_confirm(data: dict):
    from backend.services.plan_publication import confirm_recovery_publication
    try:return confirm_recovery_publication(data.get('token'),data.get('request_id'),data.get('actor'),data.get('reason'),data.get('acknowledged'))
    except (ValueError,OSError) as exc:raise HTTPException(status_code=400,detail=str(exc))


@router.post('/publication/recovery/cancel')
def recovery_publication_cancel(data: dict):
    from backend.services.plan_recovery import cancel
    try:return cancel(data.get('token'))
    except (ValueError,OSError) as exc:raise HTTPException(status_code=400,detail=str(exc))


def guard_route(db, op, **options):
    try: guard_current(db,op,**options)
    except ValueError as exc:
        detail=dict(code=exc.code,message=str(exc),details=dict(plan_item_id=op['plan_item_id'])) if hasattr(exc,'code') else str(exc)
        raise HTTPException(status_code=400,detail=detail)


@serialized
def legacy_delete(where, parameters, kind):
    """Compatibility adapter: current legacy IDs only, never delete parent tasks."""
    with read_db() as db:
        rows=db.execute('SELECT o.plan_item_id FROM operations o JOIN tasks t ON t.id=o.task_id WHERE o.source_kind=\'legacy\' AND '+where,parameters).fetchall()
        ids=[r[0] for r in rows]
        groups={json.dumps(_group(_target(db,'plan_item',i)),sort_keys=True,ensure_ascii=False) for i in ids}
    if not ids: raise HTTPException(status_code=400,detail='无匹配旧任务计划；流程卡请使用计划管理明确勾选')
    try:
        p=preview_plan_action(dict(plan_item_ids=ids,card_op_ids=[],scope='explicit',confirmed_groups=[json.loads(g) for g in groups]),'delete')
        result=apply_plan_action(p['preview_id'],str(uuid4())) if p['eligible'] else dict(applied=[],skipped=p['skipped'],local_state='saved',shared_state='pending')
    except ValueError as exc: raise HTTPException(status_code=400,detail=str(exc))
    return dict(result,ok=True,deleted=kind,count=len(result['applied']),message='旧任务计划已逻辑删除；历史保留，可主动恢复')


@router.get('/plan-actions/capability')
def plan_action_capability(): return plan_capability()


@router.get('/plan-actions/targets')
def action_targets(task_no: str='', material_code: str='', sfc: str='', drawing_no: str='',
                   source_kind: str='card', limit: int=50, offset: int=0, requires_source_action: bool=False, satisfied_only: bool=False):
    """Exact filters with explicit provenance; history is fetched only on request."""
    if source_kind not in ('card','legacy') or not 1<=limit<=100 or offset<0:
        raise HTTPException(status_code=422,detail='无效筛选/分页')
    if not any((task_no,material_code,sfc,drawing_no)) and not requires_source_action and not satisfied_only:
        return dict(items=[],total=0,offset=0,limit=limit)
    if source_kind=='legacy' and (material_code or sfc):
        raise HTTPException(status_code=400,detail='旧任务请使用图号或完整任务号筛选')
    with read_db() as db:
        db.execute('BEGIN')
        if requires_source_action:register_source_action_filter(db)
        from backend.services.jj_actuals import register_satisfied_filter,satisfied_ids
        satisfied = frozenset(satisfied_ids())
        register_satisfied_filter(db, satisfied)
        if source_kind=='legacy':
            where=[];values=[]
            for key,value in [('task_no',task_no),('drawing_no',drawing_no)]:
                if value:where.append('t.'+key+'=?');values.append(value)
            sql="SELECT 'plan_item' AS kind,o.plan_item_id AS id FROM operations o JOIN tasks t ON t.id=o.task_id WHERE o.source_kind='legacy' AND "+('0=1' if requires_source_action or satisfied_only else ' AND '.join(where))
        else:
            where=[];values=[]
            for key,value in [('task_no',task_no),('material_code',material_code),('sfc',sfc),('drawing_no',drawing_no)]:
                if value:where.append('c.'+key+'=?');values.append(value)
            if requires_source_action:where.append('r52_source_revoked(c.sfc)=1')
            if satisfied_only:where.append('p2_jj_satisfied(o.card_op_id)=1')
            filter=' AND '.join(where) or '1=1'
            plan_filter=filter+(" AND p.lifecycle_state='current'" if satisfied_only else '')
            card_filter=filter+(" AND o.management_state='current'" if satisfied_only else '')
            sql="""SELECT 'plan_item' AS kind,p.plan_item_id AS id FROM operations p
                JOIN card_import_operations o ON o.card_op_id=p.card_op_id JOIN card_import_cards c ON c.sfc=o.sfc WHERE """+plan_filter+"""
                UNION ALL SELECT 'card_op' AS kind,o.card_op_id AS id FROM card_import_operations o
                JOIN card_import_cards c ON c.sfc=o.sfc WHERE NOT EXISTS(SELECT 1 FROM operations p WHERE p.card_op_id=o.card_op_id) AND """+card_filter
            values=values+values
        total=db.execute('SELECT count(*) FROM ('+sql+')',values).fetchone()[0]
        offset=min(offset,((total-1)//limit)*limit) if total else 0
        selected=db.execute(sql+' ORDER BY kind,id LIMIT ? OFFSET ?',values+[limit,offset]).fetchall()
        targets=[]
        for row in selected:
            target=_target(db,row['kind'],row['id'])
            # Keep fingerprints internal; UI gets only the business fields it needs.
            public={k:target.get(k) for k in ('kind','target_id','card_op_id','task_no','material_code','drawing_no','sfc','op_no','op_content','procedure_code',
                'source_kind','split_group','plan_quantity','frozen','lifecycle_state','lifecycle_revision','management_state','management_revision',
                'machine_no','start_time','end_time','last_plan_snapshot_json','source_lifecycle')}
            public['group']=_group(target);targets.append(public)
            public['jj_satisfied']=bool(target.get('card_op_id',target.get('target_id') if target['kind']=='card_op' else None) in satisfied and target.get('lifecycle_state',target.get('management_state'))=='current')
    return dict(items=targets,total=total,offset=offset,limit=limit)


@router.get('/jj-actuals/status')
def jj_actuals_status():
    from backend.services.jj_actuals import status
    return status()


@router.post('/plan-actions/preview')
def preview_action(data: dict):
    try: return preview_plan_action(data.get('selection'),data.get('action'))
    except ValueError as exc: raise HTTPException(status_code=400,detail=dict(code=getattr(exc,'code','invalid_action'),message=str(exc)))


@router.post('/plan-actions/apply')
def apply_action(data: dict):
    try: return apply_plan_action(data.get('preview_id'),data.get('request_id'))
    except ValueError as exc: raise HTTPException(status_code=400,detail=dict(code=getattr(exc,'code','invalid_action'),message=str(exc)))


def reject_card_delete(db, where, parameters):
    if db.execute("SELECT 1 FROM operations WHERE source_kind='card' AND ("+where+") LIMIT 1",parameters).fetchone():
        raise HTTPException(status_code=400,detail='流程卡计划不能硬删除，请使用取消安排或暂不排产')


@router.get('/publication/status')
def plan_publication_status():
    return publication_status()


@router.post('/publication/publish')
def publish_current_plan():
    return publish_plan()


@router.post('/plans/{plan_item_id}/hours')
def edit_plan_hours(plan_item_id: str, data: PlanHoursIn):
    try: return update_plan_hours(plan_item_id,data.hours,data.preview,data.override_conflicts)
    except ValueError as exc:
        detail=dict(code=exc.code,message=str(exc),details=dict(plan_item_id=plan_item_id)) if hasattr(exc,'code') else str(exc)
        raise HTTPException(status_code=400,detail=detail)


@router.post('/plans/{plan_item_id}/state')
def edit_plan_state(plan_item_id: str, data: PlanStateIn):
    try: return change_plan_state(plan_item_id,data.action)
    except ValueError as exc: raise HTTPException(status_code=400,detail=str(exc))


@router.post('/plans/{plan_item_id}/split')
def edit_plan_split(plan_item_id: str, data: PlanSplitIn):
    try: return split_plan_item(plan_item_id,data.quantities)
    except ValueError as exc: raise HTTPException(status_code=400,detail=str(exc))


@router.post('/plans/merge')
def edit_plan_merge(data: PlanMergeIn):
    try: return merge_plan_items(data.plan_item_ids)
    except ValueError as exc: raise HTTPException(status_code=400,detail=str(exc))

UPLOAD_DIR = get_config()['upload_dir'] if 'CNC_CONFIG' in os.environ else os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "uploads")


@router.post("/import")
async def import_task_book(file: UploadFile = File(...)):
    """Upload a production task Excel file, match work hours, create tasks + operations."""
    os.makedirs(UPLOAD_DIR, exist_ok=True)

    # Save uploaded file
    file_path = os.path.join(UPLOAD_DIR, "生产任务书_uploaded.xlsx")
    with open(file_path, "wb") as f:
        shutil.copyfileobj(file.file, f)

    result = import_tasks_from_excel(file_path)
    return result


@router.get("/operations")
def list_operations(
    task_no: str = Query(None),
    drawing_no: str = Query(None),
    search: str = Query(None),
    state: str = 'active',
    limit: int = 50,
    offset: int = 0,
    paged: bool = False,
):
    """List all operations, joined with task info. Optional filters."""
    with read_db() as db:
        db.execute('BEGIN')
        from backend.services.plan_publication import _revision
        revision=_revision(db)
        if limit<1 or limit>100 or offset<0:raise HTTPException(status_code=422,detail='分页范围无效')
        where = []
        params = []
        if state not in ('active','hold','all','completed','deleted','source_revoked'):
            raise HTTPException(status_code=400,detail='无效计划列表状态')
        if state in ('active','hold'):
            where.extend(["o.lifecycle_state='current'", 'o.plan_status=?'])
            params.append(state)
        elif state in ('completed','deleted'):
            where.append('o.lifecycle_state=?');params.append(state)
        elif state=='source_revoked':
            register_source_action_filter(db)
            where.extend(["o.lifecycle_state='current'",'o.card_op_id IN (SELECT card_op_id FROM card_import_operations WHERE r52_source_revoked(sfc)=1)'])
        if task_no:
            where.append("t.task_no LIKE ?")
            params.append(f"%{task_no}%")
        if drawing_no:
            where.append("t.drawing_no LIKE ?")
            params.append(f"%{drawing_no}%")
        if search:
            where.append(r"(t.task_no LIKE ? OR t.drawing_no LIKE ? OR t.part_name LIKE ? OR ci.sfc LIKE ? ESCAPE '\')")
            like = f"%{search}%"
            escaped = search.replace('\\', '\\\\').replace('%', r'\%').replace('_', r'\_')
            params.extend([like, like, like, f"%{escaped}%"])

        where_clause = " AND ".join(where) if where else "1=1"
        source_tables = """
            FROM operations o
            JOIN tasks t ON o.task_id = t.id
            LEFT JOIN card_import_operations ciop ON ciop.card_op_id=o.card_op_id
            LEFT JOIN card_import_cards ci ON ci.sfc=ciop.sfc
        """
        sql = f"""
            SELECT o.*, t.task_no, t.drawing_no, t.part_name,
                   COALESCE(o.quantity,t.quantity) AS plan_quantity, t.deadline,
                   ci.sfc, ciop.hours_source,
                   ciop.operation_json, ph.value AS hours_origin
            {source_tables}
            LEFT JOIN config ph ON ph.key='plan_hours:'||o.plan_item_id
            WHERE {where_clause}
            ORDER BY t.drawing_no,
              COALESCE(ci.sfc,''), t.task_no,
              CASE o.work_type WHEN 'CNC' THEN 1 WHEN '铣床' THEN 2 WHEN '钻床' THEN 3 ELSE 4 END,
              o.sort_order,
              CASE WHEN o.work_type = 'CNC' THEN CAST(o.op_no AS INTEGER) ELSE 0 END,
              o.op_no,o.id
        """
        total=db.execute(f'SELECT COUNT(*) {source_tables} WHERE {where_clause}',params).fetchone()[0]
        offset=min(offset,((total-1)//limit)*limit) if total else 0
        rows = db.execute(sql+' LIMIT ? OFFSET ?', params+[limit,offset]).fetchall()
        sfcs=list({r['sfc'] for r in rows if r['sfc']})
        raw_cards=db.execute('SELECT sfc,card_json FROM card_import_cards WHERE sfc IN ('+','.join('?' for _ in sfcs)+')',sfcs).fetchall() if sfcs else []
        drawings=list({r['drawing_no'] for r in rows})
        delivery_rows=[dict(r) for r in db.execute(f'''SELECT drawing_no,deadline,end_time FROM (
            SELECT t.drawing_no,t.deadline,o.end_time,ROW_NUMBER() OVER(PARTITION BY t.drawing_no ORDER BY
            o.sort_order DESC,CASE o.work_type WHEN 'CNC' THEN 1 WHEN '铣床' THEN 2 WHEN '钻床' THEN 3 ELSE 4 END,
            CASE WHEN o.work_type='CNC' THEN CAST(o.op_no AS INTEGER) ELSE 0 END,o.op_no,o.id) AS ranking
            {source_tables} WHERE {where_clause}
            AND t.drawing_no IN ({','.join('?' for _ in drawings)})) WHERE ranking=1''',params+drawings)] if drawings else []
    cards={r['sfc']:json.loads(r['card_json']) for r in raw_cards}
    result=[]
    for row in rows:
            item=dict(row)
            item['quantity']=item.pop('plan_quantity')
            operation=item.pop('operation_json')
            item['material_code']=cards[item['sfc']]['material_code'] if item['sfc'] else None
            item['procedure_code']=json.loads(operation)['procedure_code'] if operation else None
            origin=item.pop('hours_origin')
            if origin: item['hours_source']=json.loads(origin)['source']
            item['source_lifecycle']=cards[item['sfc']].get('lifecycle',dict(status='active',revision=1,changed_at=None)) if item['sfc'] else None
            item['requires_source_action']=bool(item['source_lifecycle'] and item['source_lifecycle']['status']=='revoked')
            from backend.services.jj_actuals import satisfied_ids
            item['jj_satisfied']=bool(item.get('card_op_id') in satisfied_ids() and item['lifecycle_state']=='current')
            item['state']=item['lifecycle_state'] if item['lifecycle_state']!='current' else 'hold' if item['plan_status']=='hold' else ('assigned' if item['machine_no'] and item['start_time'] and item['end_time'] else 'pending')
            result.append(item)
    return dict(items=result,total=total,limit=limit,offset=offset,revision=revision,delivery_rows=delivery_rows) if paged else result


@router.get("/cards")
def card_task_status(limit:int=50,offset:int=0,status:str=None,management:str='current',search:str=Query(None)):
    if limit<1 or limit>100 or offset<0:raise HTTPException(status_code=422,detail='分页范围无效')
    try:return list_card_imports(limit,offset,status,management,search=search)
    except ValueError as exc:raise HTTPException(status_code=422,detail=str(exc))


@router.post("/cards/import")
def collect_card_tasks():
    """Immediate manual check, coalesced with the optional background receiver."""
    return import_card_tasks(get_config()['share_root'])


@router.get('/cards/automatic-status')
def automatic_task_status():
    from backend.services.automatic_tasks import status
    return status()


@router.post("/cards/{card_op_id}/hours")
def confirm_card_hours(card_op_id: str, data: BatchHoursIn):
    try:
        return resolve_batch_hours(card_op_id, data.hours, data.work_type, data.source, data.save_to_ledger)
    except ValueError as exc:
        raise HTTPException(status_code=400,detail=str(exc))


@router.get("/")
def list_tasks():
    """List all imported tasks (without operations)."""
    with get_db() as db:
        rows = db.execute("SELECT * FROM tasks ORDER BY id").fetchall()
        return [dict(r) for r in rows]


@router.get("/{task_id}")
def get_task(task_id: int):
    """Get a single task with all its operations."""
    with get_db() as db:
        task = db.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        if not task:
            raise HTTPException(status_code=404, detail="Task not found")
        ops = db.execute(
            "SELECT * FROM operations WHERE task_id = ? ORDER BY sort_order, op_no",
            (task_id,),
        ).fetchall()
        result = dict(task)
        result["operations"] = [dict(o) for o in ops]
        return result


@router.delete("/{task_id}")
def delete_task(task_id: int):
    return legacy_delete('o.task_id=?', [task_id], 'task')


@router.delete("/operations/{op_id}")
def delete_operation(op_id: int):
    return legacy_delete('o.id=?', [op_id], 'operation')


@router.delete("/drawing/{drawing_no}")
def delete_by_drawing(drawing_no: str):
    return legacy_delete('t.drawing_no=?', [drawing_no], 'part')


# ── CNC Assignment ────────────────────────────────────

@router.put("/operations/{op_id}/assign")
def assign_operation(op_id: int, data: AssignIn):
    """Assign an operation to a CNC, with optional manual start time."""
    with get_db() as db:
        db.execute('BEGIN IMMEDIATE')
        op = db.execute(
            """SELECT o.*
               FROM operations o
               WHERE o.id = ?""",
            (op_id,),
        ).fetchone()
        if not op:
            raise HTTPException(status_code=404, detail="Operation not found")
        guard_route(db,op,allow_revoked=False)
        if op["frozen"]:
            raise HTTPException(status_code=400, detail="Operation is frozen, unfreeze first")

        if op['plan_status']=='hold':
            raise HTTPException(status_code=400,detail='暂不排产项必须先人工恢复')

        # Determine start_time
        if data.start_time:
            start_dt = parse_datetime(data.start_time)
            # Advance past rest days if the manual start date is a rest day
            start_dt = skip_rest_days(start_dt)
        else:
            start_dt = auto_calc_start(op_id, data.machine_no, db)

        # Calculate end_time
        total_mins = planned_minutes(op["total_time"])
        end_dt = add_working_minutes(start_dt, total_mins)

        start_str = format_datetime(start_dt)
        end_str = format_datetime(end_dt)
        try: validate_planned_times(start_str, end_str, op['total_time'])
        except ValueError as exc: raise HTTPException(status_code=400, detail=str(exc))

        # Validate work_type ↔ machine_type match
        work_type = op["work_type"] or "CNC"
        machine = db.execute(
            "SELECT machine_type FROM machines WHERE machine_no = ?", (data.machine_no,)
        ).fetchone()
        if not machine:
            raise HTTPException(status_code=400, detail=f"设备 {data.machine_no} 不存在")
        if machine["machine_type"] != work_type:
            raise HTTPException(
                status_code=400,
                detail=f"工序工种({work_type})与设备类型({machine['machine_type']})不匹配"
            )

        db.execute(
            "UPDATE operations SET machine_no = ?, start_time = ?, end_time = ? WHERE id = ?",
            (data.machine_no, start_str, end_str, op_id),
        )

        # Return updated row with joined task fields
        updated = db.execute(
            """SELECT o.*, t.task_no, t.drawing_no, t.part_name, COALESCE(o.quantity,t.quantity) AS plan_quantity, t.deadline
               FROM operations o JOIN tasks t ON o.task_id = t.id
               WHERE o.id = ?""",
            (op_id,),
        ).fetchone()
        item=dict(updated)
        item['quantity']=item.pop('plan_quantity')
        item['conflicts']=plan_conflicts(db,item)
        return item


@router.post("/operations/batch-assign")
def batch_assign_operations(data: BatchAssignIn):
    """Assign multiple operations to the same CNC in sequence.

    Each operation's start_time is auto-calculated, with later ops
    seeing the end_time of earlier ops in the same batch.
    The entire batch runs in a single transaction.
    """
    if not data.op_ids:
        raise HTTPException(status_code=400, detail="No operation IDs provided")

    with get_db() as db:
        db.execute('BEGIN IMMEDIATE')
        updated = []
        for op_id in data.op_ids:
            op = db.execute(
                """SELECT o.*
                   FROM operations o
                   WHERE o.id = ?""",
                (op_id,),
            ).fetchone()
            if not op:
                raise HTTPException(status_code=404, detail=f"Operation {op_id} not found")
            guard_route(db,op,allow_revoked=False)
            if op["frozen"]:
                raise HTTPException(
                    status_code=400, detail=f"Operation {op_id} is frozen, unfreeze first"
                )
            if op['plan_status']=='hold':
                raise HTTPException(status_code=400,detail='暂不排产项必须先人工恢复')

            start_dt = auto_calc_start(op_id, data.machine_no, db)
            end_dt = add_working_minutes(start_dt, planned_minutes(op["total_time"]))
            try: validate_planned_times(format_datetime(start_dt), format_datetime(end_dt), op['total_time'])
            except ValueError as exc: raise HTTPException(status_code=400, detail=str(exc))

            # Validate work_type ↔ machine_type match
            work_type = op["work_type"] or "CNC"
            machine = db.execute(
                "SELECT machine_type FROM machines WHERE machine_no = ?", (data.machine_no,)
            ).fetchone()
            if not machine:
                raise HTTPException(status_code=400, detail=f"设备 {data.machine_no} 不存在")
            if machine["machine_type"] != work_type:
                raise HTTPException(
                    status_code=400,
                    detail=f"工序工种({work_type})与设备类型({machine['machine_type']})不匹配"
                )

            db.execute(
                "UPDATE operations SET machine_no = ?, start_time = ?, end_time = ? WHERE id = ?",
                (data.machine_no, format_datetime(start_dt), format_datetime(end_dt), op_id),
            )

            # Re-read to get updated state (so next op sees this one's end_time)
            updated_op = db.execute(
                "SELECT * FROM operations WHERE id = ?", (op_id,)
            ).fetchone()
            updated.append(dict(updated_op))

        return {"updated": len(updated), "operations": updated}


@router.post("/operations/{op_id}/split")
def split_operation(op_id: int, data: SplitIn):
    with read_db() as db:
        row=db.execute('SELECT o.*,COALESCE(o.quantity,t.quantity) AS plan_quantity FROM operations o JOIN tasks t ON t.id=o.task_id WHERE o.id=?',(op_id,)).fetchone()
        if row is None: raise HTTPException(status_code=404,detail='计划项不存在')
        identifier=row['plan_item_id'];quantity=row['plan_quantity']
    try: return split_plan_item(identifier,[str(q) for q in split_quantities(quantity,data.num_parts)])
    except ValueError as exc: raise HTTPException(status_code=400,detail=str(exc))


@router.put("/operations/{op_id}/freeze")
def freeze_operation(op_id: int, data: FreezeIn):
    """Freeze or unfreeze a single operation."""
    with get_db() as db:
        db.execute('BEGIN IMMEDIATE')
        op = db.execute("SELECT * FROM operations WHERE id = ?", (op_id,)).fetchone()
        if not op:
            raise HTTPException(status_code=404, detail="Operation not found")

        guard_route(db,op,allow_frozen=True)
        db.execute("UPDATE operations SET frozen = ? WHERE id = ?", (data.frozen, op_id))
        return {"ok": True, "frozen": data.frozen, "op_id": op_id}


@router.post("/operations/batch-freeze")
def batch_freeze_operations(data: BatchFreezeIn):
    """Freeze or unfreeze multiple operations in a single transaction."""
    if not data.op_ids:
        raise HTTPException(status_code=400, detail="No operation IDs provided")

    with get_db() as db:
        db.execute('BEGIN IMMEDIATE')
        for op_id in data.op_ids:
            op = db.execute("SELECT * FROM operations WHERE id = ?", (op_id,)).fetchone()
            if not op:
                raise HTTPException(status_code=404, detail=f"Operation {op_id} not found")

            guard_route(db,op,allow_frozen=True)

        for op_id in data.op_ids:
            db.execute("UPDATE operations SET frozen = ? WHERE id = ?", (data.frozen, op_id))

        return {"ok": True, "frozen": data.frozen, "updated": len(data.op_ids)}


@router.post("/operations/clear-time")
def batch_clear_time(data: ClearTimeIn):
    """Clear CNC assignment and time fields for a batch of operations."""
    if not data.op_ids:
        raise HTTPException(status_code=400, detail="No operation IDs provided")

    with get_db() as db:
        db.execute('BEGIN IMMEDIATE')
        for op_id in data.op_ids:
            op = db.execute(
                "SELECT * FROM operations WHERE id = ?", (op_id,)
            ).fetchone()
            if not op:
                raise HTTPException(status_code=404, detail=f"Operation {op_id} not found")
            guard_route(db,op)
            if op['plan_status']=='hold':
                raise HTTPException(status_code=400,detail='暂不排产项必须先人工恢复')
            if op["frozen"]:
                raise HTTPException(
                    status_code=400, detail=f"Operation {op_id} is frozen, unfreeze first"
                )

        for op_id in data.op_ids:
            before=dict(db.execute('SELECT * FROM operations WHERE id=?',(op_id,)).fetchone())
            db.execute(
                "UPDATE operations SET machine_no = NULL, start_time = NULL, end_time = NULL WHERE id = ?",
                (op_id,),
            )
            from backend.services.plan_state import record_event
            after=dict(db.execute('SELECT * FROM operations WHERE id=?',(op_id,)).fetchone())
            record_event(db,before['plan_item_id'],'cancel_assignment',before,after)

        return {"ok": True, "cleared": len(data.op_ids)}


@router.post("/batch-delete")
def batch_delete_tasks(data: BatchDeleteTasksIn):
    if not data.task_ids: raise HTTPException(status_code=400,detail='请勾选旧任务')
    result=legacy_delete('o.task_id IN ('+','.join('?' for _ in data.task_ids)+')',data.task_ids,'task')
    return dict(result,deleted_tasks=len(data.task_ids),deleted_operations=result['count'])


@router.delete("/by-task-no/{task_no}")
def delete_by_task_no(task_no: str):
    return legacy_delete('t.task_no=?', [task_no], 'task')


@router.put("/operations/{op_id}/extra-time")
def add_extra_time(op_id: int, data: ExtraTimeIn):
    with read_db() as db:
        row=db.execute('SELECT plan_item_id FROM operations WHERE id=?',(op_id,)).fetchone()
        if row is None: raise HTTPException(status_code=404,detail='计划项不存在')
        identifier=row['plan_item_id']
    try: result=update_plan_hours(identifier,{},preview=data.preview,override_conflicts=data.override_conflicts,add_extra_minutes=data.extra_minutes)
    except ValueError as exc: raise HTTPException(status_code=400,detail=str(exc))
    return dict(result['after'],conflicts=result['conflicts'],requires_confirmation=result['requires_confirmation'],applied=result['applied'],before=result['before'],after=result['after'])


@router.post("/batch-deadline")
def batch_update_deadline(data: BatchDeadlineIn):
    """Batch update completion time (deadline) for selected tasks."""
    if not data.task_ids:
        raise HTTPException(status_code=400, detail="task_ids 不能为空")

    with get_db() as db:
        # Validate all task_ids exist
        for tid in data.task_ids:
            task = db.execute("SELECT id FROM tasks WHERE id = ?", (tid,)).fetchone()
            if not task:
                raise HTTPException(status_code=404, detail=f"Task {tid} not found")

        placeholders = ','.join(['?'] * len(data.task_ids))

        # Check frozen operations
        frozen = db.execute(
            f"""SELECT COUNT(*) as cnt FROM operations
                WHERE task_id IN ({placeholders}) AND frozen = 1""",
            data.task_ids,
        ).fetchone()["cnt"]

        # Check frozen tasks
        task_frozen = db.execute(
            f"SELECT COUNT(*) as cnt FROM tasks WHERE id IN ({placeholders}) AND frozen = 1",
            data.task_ids,
        ).fetchone()["cnt"]

        if frozen > 0 or task_frozen > 0:
            raise HTTPException(
                status_code=400,
                detail=f"有 {frozen + task_frozen} 个任务/工序已冻结，请先解冻",
            )

        # Normalize deadline
        new_deadline = data.deadline.strip() if data.deadline and data.deadline.strip() else None

        # Batch update
        for tid in data.task_ids:
            db.execute("UPDATE tasks SET deadline = ? WHERE id = ?", (new_deadline, tid))

        return DeadlineResult(
            ok=True,
            updated_tasks=len(data.task_ids),
            deadline=new_deadline,
            message=f"已更新 {len(data.task_ids)} 个任务的完成时间",
        )

