"""Generate and exercise a fictional, loopback-only production instance.

SPDX-License-Identifier: AGPL-3.0-only
"""

import argparse
from getpass import getpass
import json
import os
from pathlib import Path
import subprocess
import sys
from uuid import UUID, uuid4

ROOT = Path(__file__).resolve().parents[1]
MODULES = ('CardParser', 'PlanningPanel', 'ReportPanel', 'Dashboard')
DATE = '2030-06-03'
HOURS = dict(prep_time=3, process_time=4, setup_time=1, parts_per_fixture=1)


def write_json(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')


def make_card(number):
    from exchange_v1 import make_card_op_id
    from identity import card_fingerprint

    sfc = f'DEMO-SFC-{number:02}'
    code = 'DEMO.CNC.10'
    name = '演示精铣'
    op = dict(seq=10, name=name, name_raw=name, procedure_code=code,
              card_op_id=make_card_op_id(sfc, 10, code), unit_code='JJ',
              assignment_source='manual', ledger_revision=0, quantity='4',
              qr_business_payload=dict(productionOrderCode=sfc, workingProcedureCode=code))
    drawing = 'DEMO-PART-A' if number < 3 else 'DEMO-PART-B'
    task = f'DEMO-WORK-{number:02}'
    card = dict(sfc=sfc, task_no_raw=task, task_no=task, material_code=drawing,
                drawing_no=drawing, material_name='演示零件', quantity='4', operations=[op])
    card['content_hash'] = card_fingerprint(card)
    return card


def cardparser(output):
    from matching import match_operation
    from publication import Publisher
    from runtime_config import get_config

    cards = [make_card(number) for number in (1, 2, 3)]
    operation = cards[0]['operations'][0]
    candidate = dict(id=1, op_no='1', op_content=operation['name'], work_type='CNC')
    match = match_operation(operation, operation['procedure_code'], [candidate])
    absent = match_operation(operation, operation['procedure_code'], [])
    ambiguous = match_operation(operation, operation['procedure_code'],
                                [candidate, dict(candidate, id=2)])
    assert match['operation_id'] == 1
    assert all(r['operation_id'] is None and r['warning'] for r in (absent, ambiguous))
    write_json(output / 'fictional-cards.json', cards)
    write_json(output / 'operation-matching.json', dict(match=match, missing=absent, ambiguous=ambiguous))

    # Run the real exchange writer against constructed, already-confirmed card data.
    # The demo starts after PDF extraction and operator confirmation.
    cfg = get_config()
    Publisher()._publish(
        dict(schema_version=1, cards=cards, generation=1,
             publisher_instance_id=cfg['publisher_instance_id'],
             publication_id=str(UUID(int=1)), published_at=DATE + 'T08:00:00+08:00'),
        expected_pointer=None,
    )
    print('CardParser: fictional catalog published; match, missing and ambiguous cases checked.')


def read_cards(output):
    return json.loads((output / 'fictional-cards.json').read_text(encoding='utf-8'))


def planningpanel(output):
    from backend.database import get_db, init_db
    from backend.routers.tasks import assign_operation, confirm_card_hours
    from backend.runtime_config import get_config
    from backend.schemas import AssignIn, BatchHoursIn
    from backend.services.card_import import import_card_tasks, list_card_imports
    from backend.services.hours_import_service import _snapshot, preview_work_hours_import
    from backend.services.ledger_export import export_ledger_xlsx
    from backend.services.ledger_reconcile import build_reconcile_xlsx
    from backend.services.plan_publication import publish_plan
    from openpyxl import load_workbook

    init_db()
    result = import_card_tasks(get_config()['share_root'])
    assert result['state'] == 'ok' and result['pending_hours'] == 3, result
    cards = read_cards(output)
    op_id = cards[0]['operations'][0]['card_op_id']
    fill = confirm_card_hours(op_id, BatchHoursIn(hours=HOURS, work_type='CNC',
                                                  source='estimate', save_to_ledger=True))
    assert fill['saved_to_ledger'] and fill['also_applied'] == 1, fill
    assert list_card_imports(search=cards[2]['sfc'])['total'] == 1

    with get_db() as db:
        # Give the fictional instance its own machine identity.
        db.execute("INSERT INTO machines(machine_no,machine_type) VALUES ('DEMO-CNC','CNC')")
        ids = [r['id'] for r in db.execute('SELECT id FROM operations ORDER BY id')]
    assignment = AssignIn(machine_no='DEMO-CNC', start_time=DATE + ' 08:00')
    assert len(ids) == 2
    assign_operation(ids[0], assignment)
    conflict = assign_operation(ids[1], assignment)
    assert conflict['conflicts'], conflict
    write_json(output / 'scheduling-conflict.json', conflict['conflicts'])
    assign_operation(ids[1], AssignIn(machine_no='DEMO-CNC', start_time=DATE + ' 10:00'))
    publication = publish_plan()
    assert publication.get('shared_state') == 'published', publication

    with get_db() as db:
        before = _snapshot(db)
        export_ledger_xlsx(db, output / 'ledger-export.xlsx')
    fixture = output / 'fictional-hours.xlsx'
    existing = dict(HOURS, id=1, product_no='DEMO-PRODUCT', part_no='DEMO-PART-A',
                    part_name='演示零件', op_no='10', op_content='演示精铣', work_type='CNC',
                    process_time=6)
    new = dict(existing, id=2, part_no='DEMO-PART-C')
    export_ledger_xlsx([existing, new], fixture)
    preview = preview_work_hours_import(fixture)
    report = output / 'ledger-reconciliation.xlsx'
    with get_db() as db:
        build_reconcile_xlsx(preview, db, report)
        assert _snapshot(db) == before
    workbook = load_workbook(report, read_only=True)
    try:
        assert len(workbook.sheetnames) == 7
    finally:
        workbook.close()
    print('PlanningPanel: hours reused, machine conflict detected, plan published and seven sheets checked.')


def reportpanel(output):
    from backend import auth, database
    from backend.routers.scan_routes import submit
    from backend.services import publication, reporting, task_catalog

    password = os.environ.pop('CNC_DEMO_REPORT_PASSWORD')
    database.init_db()
    scopes = [dict(unit_code='JJ', mode='production', team_id='DEMO-TEAM', correction_scope='none')]
    temporary = uuid4().hex
    auth.save_account(dict(username='demo-operator', password=temporary, scopes=scopes))
    # The real first-login flow requires the new operator to change the temporary password.
    auth.change_password('demo-operator', temporary, password)
    session = auth.login('demo-operator', password)
    assert session
    try:
        status = task_catalog.refresh_unit_tasks('JJ', 'manual', session)
        assert status['ok'], status
        operation = read_cards(output)[0]['operations'][0]
        payload = operation['qr_business_payload']
        matched = reporting.do_scan(session, json.dumps(payload))
        assert matched['ok'] and matched['card']['card_op_id'] == operation['card_op_id'], matched
        missing = reporting.do_scan(session, json.dumps(dict(payload, workingProcedureCode='DEMO.MISSING')))
        assert missing['code'] == 'UNMAPPED', missing
        report = submit(dict(session_id=session, request_id=str(uuid4()),
                             card_op_id=operation['card_op_id'], values=dict(production_qty=2),
                             unit_code='JJ', mode='production', team_id='DEMO-TEAM'))
        assert report['ok'], report
        result = publication.publish_now('JJ')
        assert result['ok'], result
    finally:
        auth.logout(session)
    print('ReportPanel: one QR matched, one requires review, two fictional pieces reported and published.')


def dashboard(output):
    from backend.source_cache import default_cache

    cache = default_cache()
    cache.refresh_sources(['card', 'plan', 'actual:JJ'])
    states = cache.states()
    assert states['card']['available'] and states['plan']['available'] and states['actual']['JJ']['available']
    summary = cache.summary(unit='JJ', search='DEMO-WORK-01')
    rows = summary['rows']
    assert len(rows) == 1 and rows[0]['known_production_qty'] == '2', summary['totals']
    assert rows[0]['sfc_details'][0]['plan_items'], rows[0]['plan_state']
    write_json(output / 'dashboard-summary.json', rows)
    print('Dashboard: card, plan and report publications collected into the same local summary.')


def check_destination(output):
    if str(output).startswith(('/', '\\')) and os.name == 'nt':
        raise ValueError('Use an absolute local drive path for the demo.')
    if output == ROOT or ROOT.is_relative_to(output) or output.is_relative_to(ROOT):
        raise ValueError('Choose a new directory outside this checkout.')
    output.mkdir(exist_ok=False)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True, help='New local directory outside the checkout')
    parser.add_argument('--runtime-root', type=Path, default=ROOT,
                        help='Directory containing the four modules and their python/python.exe runtimes')
    args = parser.parse_args()
    runtimes = {m: (args.runtime_root / m / 'python' / 'python.exe').resolve() for m in MODULES}
    for m, executable in runtimes.items():
        if not executable.is_file():
            parser.error(f'Missing controlled Windows runtime for {m}')
    output = args.output.resolve()
    password = os.environ.get('CNC_DEMO_REPORT_PASSWORD') or getpass('Temporary local demo operator password: ')
    if len(password) < 8:
        parser.error('Use at least eight characters for the temporary demo password.')
    check_destination(output)
    config_dir = output / 'config'
    config_dir.mkdir()
    share = output / 'share'
    share.mkdir()
    for module in MODULES:
        cfg = json.loads((ROOT / 'config-samples' / (module + '.json')).read_text(encoding='utf-8'))
        cfg.update(env='test', isolation_root=str(output), share_root=str(share),
                   publisher_instance_id=str(uuid4()))
        for field in ('data_dir', 'backup_dir', 'upload_dir', 'output_dir', 'card_dir', 'temp_dir'):
            path = output / module / field.removesuffix('_dir')
            path.mkdir(parents=True)
            cfg[field] = str(path)
        cfg['originals_dir'] = str(Path(cfg['data_dir']) / 'originals')
        config_file = config_dir / (module + '.json')
        write_json(config_file, cfg)
        env = dict(os.environ, CNC_CONFIG=str(config_file), PYTHONUTF8='1', PYTHONIOENCODING='utf-8',
                   TEMP=cfg['temp_dir'], TMP=cfg['temp_dir'], TMPDIR=cfg['temp_dir'])
        for name in ('CNC_DEMO_REPORT_PASSWORD', 'CNC_BOOTSTRAP_ADMIN_PASSWORD'):
            env.pop(name, None)
        if module == 'ReportPanel':
            env['CNC_DEMO_REPORT_PASSWORD'] = password
            env['CNC_BOOTSTRAP_ADMIN_PASSWORD'] = password
        entry = ('import os, runpy, sys; from pathlib import Path; sys.path.insert(0, os.getcwd()); '
                 'runpy.run_path(sys.argv[1])[sys.argv[2]](Path(sys.argv[3]))')
        subprocess.run([str(runtimes[module]), '-B', '-s', '-c', entry, str(Path(__file__).resolve()),
                        module.lower(), str(output)], cwd=ROOT / module, env=env, check=True)
    print(f'Fictional workflow and Excel files generated in {output}')


if __name__ == '__main__':
    main()
