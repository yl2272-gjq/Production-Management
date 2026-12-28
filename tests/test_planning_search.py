"""Search real SQLite card rows and the loopback-only /api/tasks/cards route."""

from card_test_utils import CardDatabaseCase


THREE_CARDS = r'''
seed = (
    ('SFC-alpha', 'TASK-A%1', 'DWG-Bear_01', '试验%底座', 'pending_hours'),
    ('SFC-beta', 'TASK-AX1', 'DWG-BearX01', r'联轴\Housing', 'imported'),
    ('SFC-gamma', 'JOB-Nominal', 'PART-final', '联轴housing', 'pending_hours'),
)
with db.get_db() as con:
    for sfc, task, drawing, name, status in seed:
        entry = card(sfc=sfc, names=('铣削',), task=task, drawing=drawing, material=sfc)
        entry['material_name'] = name
        operation = entry['operations'][0]
        source = 'estimate' if status == 'imported' else None
        used_hours = json.dumps(dict(work_type='CNC', prep_time=0, process_time=2, setup_time=0,
                                     parts_per_fixture=1)) if source else None
        con.execute('INSERT INTO card_import_cards(sfc, card_json, task_no, material_code, drawing_no) '
                    'VALUES (?, ?, ?, ?, ?)', (sfc, json.dumps(entry), task, sfc, drawing))
        con.execute('INSERT INTO card_import_operations '
                    '(card_op_id, sfc, operation_json, status, hours_source, hours_json, publication_id, generation) '
                    'VALUES (?, ?, ?, ?, ?, ?, ?, ?)',
                    (operation['card_op_id'], sfc, json.dumps(operation), status, source, used_hours,
                     '2f6501fc-eab4-4f9d-b4f5-0a48ef35ab8a', 1))
'''


class Patch4SearchTests(CardDatabaseCase):
    def test_operations_search_preserves_wildcards_for_existing_fields(self):
        self.run_code(r'''
from backend.routers.tasks import list_operations

with db.get_db() as con:
    for task, drawing, name in (
        ('JOB-10', 'D_UNDER', '零件A'),
        ('JOB%11', 'D-X', '零件B'),
        ('JOB-12', 'D-Y', r'零件\C'),
    ):
        task_id = con.execute('INSERT INTO tasks(task_no, drawing_no, part_name, quantity) VALUES (?, ?, ?, 1)',
                              (task, drawing, name)).lastrowid
        con.execute('INSERT INTO operations(task_id, op_no, quantity, plan_item_id) VALUES (?, ?, 1, ?)',
                    (task_id, '1', str(uuid4())))

all_tasks = ['JOB%11', 'JOB-12', 'JOB-10']
for search, expected in (('%', all_tasks), ('_', all_tasks), (chr(92), ['JOB-12'])):
    result = list_operations(task_no=None, drawing_no=None, search=search, paged=True)
    actual = [item['task_no'] for item in result['items']]
    assert actual == expected, (search, actual, expected)
    assert result['total'] == len(expected), (search, result['total'])
''')

    def test_operations_search_matches_linked_card_number_and_counts_before_paging(self):
        self.run_code(r'''
from backend.routers.tasks import list_operations

matching_sfc = r'CARD-Q%_\01'
other_sfc = r'CARD-QAX\01'
with db.get_db() as con:
    for sfc, task, drawing, route, planned_count in (
        (matching_sfc, 'TASK-A', 'DRAW-A', ('铣削', '钻孔', '磨削'), 2),
        (other_sfc, 'TASK-B', 'DRAW-B', ('铣削',), 1),
    ):
        entry = card(sfc=sfc, names=route, task=task, drawing=drawing)
        task_id = con.execute('INSERT INTO tasks(task_no, drawing_no, part_name, quantity) VALUES (?, ?, ?, 100)',
                              (task, drawing, entry['material_name'])).lastrowid
        con.execute('INSERT INTO card_import_cards(sfc, task_id, card_json, task_no, material_code, drawing_no) '
                    'VALUES (?, ?, ?, ?, ?, ?)', (sfc, task_id, json.dumps(entry), task, entry['material_code'], drawing))
        for index, operation in enumerate(entry['operations']):
            op_id = operation['card_op_id']
            planned = index < planned_count
            used_hours = json.dumps(dict(work_type='CNC', prep_time=0, process_time=2, setup_time=0,
                                         parts_per_fixture=1)) if planned else None
            con.execute('INSERT INTO card_import_operations '
                        '(card_op_id, sfc, operation_json, status, hours_source, hours_json, publication_id, generation) '
                        'VALUES (?, ?, ?, ?, ?, ?, ?, 1)', (op_id, sfc, json.dumps(operation),
                        'imported' if planned else 'pending_hours', 'estimate' if planned else None, used_hours, str(uuid4())))
            if planned:
                con.execute("INSERT INTO operations(task_id, op_no, quantity, plan_item_id, card_op_id, source_kind) "
                            "VALUES (?, ?, 100, ?, ?, 'card')", (task_id, str(index + 1), str(uuid4()), op_id))

def search_operations(term, **page):
    return list_operations(task_no=None, drawing_no=None, search=term, paged=True, **page)

for term in ('card-q%', r'q%_\0'):
    matching = search_operations(term)
    assert [item['sfc'] for item in matching['items']] == [matching_sfc, matching_sfc], (term, matching)
    assert matching['total'] == 2, (term, matching['total'])
    assert [row['drawing_no'] for row in matching['delivery_rows']] == ['DRAW-A'], matching['delivery_rows']

second = search_operations('Q%_', limit=1, offset=1)
assert (second['total'], second['offset']) == (2, 1), second
assert [(item['sfc'], item['op_no']) for item in second['items']] == [(matching_sfc, '2')], second
''')

    def test_filters_all_four_fields_and_counts_before_paging(self):
        self.run_code(THREE_CARDS + r'''
from backend.services.card_import import list_card_imports

def expect_cards(expected, *, total=None, expected_offset=0, **query):
    result = list_card_imports(**query)
    actual = [item['sfc'] for item in result['items']]
    assert actual == expected, (query, actual, expected)
    assert result['total'] == (len(expected) if total is None else total), (query, result['total'])
    assert result['offset'] == expected_offset, (query, result['offset'])

expect_cards(['SFC-alpha'], search='  ALPH  ')
expect_cards(['SFC-gamma'], search='nomIN')
expect_cards(['SFC-beta'], search='bEaRx')
expect_cards(['SFC-beta', 'SFC-gamma'], search='HOUSING')
expect_cards(['SFC-beta'], search='联轴', status='imported')
expect_cards(['SFC-gamma'], search='联轴', status='pending_hours')
expect_cards(['SFC-alpha'], search='%')
expect_cards(['SFC-alpha'], search='Task-a%')
expect_cards(['SFC-alpha'], search='_')
expect_cards(['SFC-beta'], search=chr(92))
expect_cards(['SFC-beta'], search='联轴', limit=1, total=2)
expect_cards(['SFC-gamma'], search='联轴', limit=1, offset=1, expected_offset=1, total=2)
expect_cards(['SFC-gamma'], search='联轴', limit=1, offset=90, expected_offset=1, total=2)
expect_cards([], search='不存在', limit=1, offset=90)
assert list_card_imports(search='  ') == list_card_imports(search='') == list_card_imports()

with db.get_db() as con:
    con.execute("UPDATE card_import_operations SET management_state='completed' WHERE sfc='SFC-gamma'")
expect_cards(['SFC-beta'], search='联轴')
expect_cards(['SFC-beta', 'SFC-gamma'], search='联轴', management='all')
''')

    def test_cards_http_passes_search_and_status_to_the_filtered_page(self):
        self.run_code(THREE_CARDS + '''
from urllib.parse import urlencode
from backend.main import app

query = urlencode(dict(search='联轴', status='pending_hours', limit=1, offset=4))
status, _, body = request('/api/tasks/cards?' + query)
assert status == 200, (status, body)
actual = json.loads(body)
assert (actual['total'], actual['offset']) == (1, 0), actual
assert [item['sfc'] for item in actual['items']] == ['SFC-gamma'], actual
''')
