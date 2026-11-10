"""Reversible ledger audit; every write belongs to the caller's transaction."""
import json
from datetime import datetime
from uuid import uuid4


def begin_batch(db, kind, source):
    batch_id = uuid4().hex
    db.execute('INSERT INTO work_hours_change_batches(batch_id,kind,source_json,created_at,added,modified,deleted) VALUES (?,?,?,?,0,0,0)',
               (batch_id,kind,json.dumps(source,ensure_ascii=False),datetime.now().astimezone().isoformat()))
    return batch_id


def record_rows(db, batch_id, before, after):
    from backend.services.hours_import_service import FIELDS, _key
    old, new = ({_key(r):dict(r) for r in rows} for rows in (before,after))
    counts = dict(added=0,modified=0,deleted=0)
    def put(action,key,field=None,a=None,b=None):
        db.execute('INSERT INTO work_hours_changes(batch_id,action,part_no,op_no,work_type,field,old_value,new_value) VALUES (?,?,?,?,?,?,?,?)',
                   (batch_id,action,*key,field,a,b))
    def snapshot(row):
        return json.dumps({f:row[f] for f in FIELDS},ensure_ascii=False,sort_keys=True)
    for key in sorted(new.keys()-old.keys()):
        counts['added'] += 1
        put('add',key,b=snapshot(new[key]))
    for key in sorted(old.keys()-new.keys()):
        counts['deleted'] += 1
        put('delete',key,a=snapshot(old[key]))
    for key in sorted(old.keys() & new.keys()):
        diffs = [f for f in FIELDS if old[key][f]!=new[key][f]]
        if diffs:
            counts['modified'] += 1
            for f in diffs:
                put('modify',key,f,json.dumps(old[key][f],ensure_ascii=False),json.dumps(new[key][f],ensure_ascii=False))
    return counts


def finish_batch(db,batch_id,counts):
    if not any(counts.values()):
        db.execute('DELETE FROM work_hours_change_batches WHERE batch_id=?',(batch_id,))
    else:
        db.execute('UPDATE work_hours_change_batches SET added=?,modified=?,deleted=? WHERE batch_id=?',
                   (counts['added'],counts['modified'],counts['deleted'],batch_id))


def record_batch(db,kind,source,before,after):
    batch_id = begin_batch(db,kind,source)
    counts = record_rows(db,batch_id,before,after)
    finish_batch(db,batch_id,counts)
    return counts
