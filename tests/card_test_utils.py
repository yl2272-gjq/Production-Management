"""Isolated subprocesses and complete version-one publication fixtures."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

BOOT = '''
import hashlib, json, sqlite3
from pathlib import Path
from uuid import uuid4
from backend import database as db
from backend.exchange_v1 import make_card_op_id
from backend.runtime_config import get_config
root=Path(get_config()['isolation_root'])
db.init_db()
import importlib.util
assert importlib.util.find_spec('backend.services.card_import') is not None, 'missing actual JJ card import behavior'
from backend.services.card_import import import_card_tasks

def card(sfc='SFC-A', names=('铣削','钻孔'), units=None, quantity='100', drawing='PA.1', material='MAT-1', task='DEMO-WORK-001'):
    units=units or ['JJ']*len(names)
    operations=[]
    for seq,(name,unit) in enumerate(zip(names,units),1):
        code='FULL.%02d'%seq
        operations.append(dict(card_op_id=make_card_op_id(sfc,seq,code),seq=seq,procedure_code=code,
            name_raw=name,name=name,unit_code=unit,assignment_source='ledger',ledger_revision=1,quantity=quantity,
            qr_business_payload=dict(productionOrderCode=sfc,workingProcedureCode=code)))
    c=dict(sfc=sfc,task_no_raw=task,task_no=task,material_code=material,drawing_no=drawing,
        material_name='零件',quantity=quantity,content_hash=hashlib.sha256(sfc.encode()).hexdigest(),operations=operations)
    values=[c.get(k,'' if k=='material_spec' else None) for k in ('sfc','task_no','material_code','drawing_no','material_name','quantity','material_spec','plan_start_at','plan_end_at')]
    values.append([[o.get(k,'' if k=='craft_note' else None) for k in ('seq','procedure_code','name','quantity','plan_start_at','plan_end_at','craft_note','qr_business_payload')] for o in operations])
    c['content_hash']=hashlib.sha256(json.dumps(values,ensure_ascii=False,sort_keys=True,separators=(',',':')).encode()).hexdigest()
    return c

def publish(cards, generation=1):
    shared=root/'share';shared.mkdir(exist_ok=True)
    pub=str(uuid4()); packages=[]
    roles=[('流程卡目录',dict(schema_version=1,cards=cards))]
    for unit in ('JJ','HGX','PQ','CG','ZL'):
        roles.append(('生产任务/'+unit,dict(schema_version=1,unit_code=unit,task_publication_id=pub,task_generation=generation,
            cards=[dict(sfc=c['sfc'],card_op_ids=[o['card_op_id'] for o in c['operations'] if o['unit_code']==unit])
                   for c in cards if any(o['unit_code']==unit for o in c['operations'])])))
    for role,data in roles:
        base=role+'/versions/'+str(generation)+'-'+pub
        name=base+'.json';raw=json.dumps(data,ensure_ascii=False).encode()
        path=shared/name;path.parent.mkdir(parents=True,exist_ok=True);path.write_bytes(raw)
        manifest=dict(schema_version=1,publisher='CardParser',publisher_instance_id='test-parser',publication_id=pub,
            generation=generation,published_at='2026-10-02T12:00:00+08:00',
            files=[dict(path=name,size=len(raw),sha256=hashlib.sha256(raw).hexdigest())])
        m=base+'.manifest.json';(shared/m).write_text(json.dumps(manifest),encoding='utf-8');packages.append(m)
    (shared/'current.json').write_text(json.dumps(dict(schema_version=1,publication_id=pub,generation=generation,packages=packages)),encoding='utf-8')
    return str(shared)

def hours(name='铣削', drawing='PA.1', kind='铣床', seq='99', prep=10, proc=2, setup=1, ppf=2):
    with db.get_db() as con:
        return con.execute('INSERT INTO work_hours(part_no,part_name,op_no,op_content,prep_time,process_time,setup_time,parts_per_fixture,work_type) VALUES (?,?,?,?,?,?,?,?,?)',
            (drawing,'零件',seq,name,prep,proc,setup,ppf,kind)).lastrowid

def rows():
    with db.get_db() as con:
        return [dict(r) for r in con.execute('SELECT * FROM operations ORDER BY id')]

import asyncio

def request(url, method='GET', body=b'', request_headers=()):
    """Observe the response and wait for its Starlette background tasks."""
    messages = []
    path, _, query = url.partition('?')

    delivered = False

    async def receive():
        nonlocal delivered
        if delivered:
            await asyncio.Future()
        delivered = True
        return {'type': 'http.request', 'body': body, 'more_body': False}

    async def send(event):
        messages.append(event)

    scope = {
        'type': 'http', 'asgi': {'version': '3.0', 'spec_version': '2.1'},
        'http_version': '1.1', 'method': method, 'scheme': 'http',
        'path': path, 'raw_path': path.encode('ascii'), 'root_path': '',
        'query_string': query.encode('ascii'), 'headers': [(b'host', b'127.0.0.1:18062'), *request_headers],
        'client': ('127.0.0.1', 55000),
        'server': ('127.0.0.1', 18062),
    }
    asyncio.run(app(scope, receive, send))
    start = messages[0]
    assert start['type'] == 'http.response.start', start
    headers = {key.decode('ascii'): value.decode('latin-1') for key, value in start['headers']}
    raw = b''.join(event.get('body', b'') for event in messages[1:])
    return start['status'], headers, raw


'''

class CardDatabaseCase(unittest.TestCase):
    def run_code(self, code):
        with tempfile.TemporaryDirectory(prefix='cnc-card-') as folder:
            root=Path(folder)
            cfg=dict(env='test',host='127.0.0.1',port=18062,isolation_root=str(root),publisher_instance_id='test-planning')
            for key in ('data_dir','share_root','backup_dir','upload_dir','output_dir','card_dir'):
                path=root/key;path.mkdir();cfg[key]=str(path)
            config=root/'config.json';config.write_text(json.dumps(cfg),encoding='utf-8')
            env=dict(os.environ,CNC_CONFIG=str(config),PYTHONIOENCODING='utf-8',PYTHONUTF8='1')
            module=str(Path(__file__).resolve().parents[1] / 'PlanningPanel')
            prelude='import sys;sys.path.insert(0,%r)\n' % module
            python=os.environ.get('CNC_PLANNING_PYTHON', sys.executable)
            run=subprocess.run([python,'-c',prelude+BOOT+code],cwd=module,env=env,capture_output=True,text=True,encoding='utf-8',timeout=120)
            self.assertEqual(run.returncode,0,run.stdout+run.stderr)
