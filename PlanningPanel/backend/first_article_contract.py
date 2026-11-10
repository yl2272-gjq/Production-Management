# Ported from Dashboard/backend/first_article_contract.py SHA256 5443c0916c755a4cf88ac80839632d69dab19067396f86f18459182434c672bc
"""Optional first_article_v1 on the JJ actual package. Mirrored by ReportPanel; no shared runtime.

Display-only first article state per card_op_id; never a quantity. The producer owns the rule
(active pass wins, else latest active fail); the consumer only checks internal consistency.
"""
import re
from backend.protocol_time import parse_time

KEY = 'first_article_v1'
RULE = 'active_pass_else_latest_active_fail'
_FIELDS = {'version', 'unit_code', 'rule', 'covered_card_op_ids', 'records', 'states'}
_RECORD = {'record_id', 'card_op_id', 'result', 'checked_at', 'revision', 'voided'}
_STATE = {'card_op_id', 'state', 'record_id'}
_OP = re.compile('[0-9a-f]{64}')
_RECORD_ID = re.compile('first_article:[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}')


def _invalid(reason):
    raise ValueError('首件扩展无效：' + reason)


def index(ext):
    if not isinstance(ext, dict) or set(ext) != _FIELDS:
        _invalid('结构不符')
    if type(ext['version']) is not int or ext['version'] != 1:
        _invalid('版本不支持')
    if ext['unit_code'] != 'JJ' or ext['rule'] != RULE:
        _invalid('单位或判定规则不符')
    covered = ext['covered_card_op_ids']
    if (not isinstance(covered, list)
            or any(not isinstance(i, str) or not _OP.fullmatch(i) for i in covered)
            or len(set(covered)) != len(covered)):
        _invalid('覆盖工序无效')
    covered = set(covered)
    if not isinstance(ext['records'], list) or not isinstance(ext['states'], list):
        _invalid('集合不符')
    records = {}
    for r in ext['records']:
        if not isinstance(r, dict) or set(r) != _RECORD:
            _invalid('记录字段不符')
        if not isinstance(r['record_id'], str) or not _RECORD_ID.fullmatch(r['record_id']) or r['record_id'] in records:
            _invalid('记录身份重复或无效')
        if not isinstance(r['card_op_id'], str) or r['card_op_id'] not in covered:
            _invalid('记录工序不在覆盖内')
        if r['result'] not in ('pass', 'fail'):
            _invalid('结果无效')
        if (type(r['revision']) is not int or r['revision'] < 1
                or type(r['voided']) is not int or r['voided'] not in (0, 1)):
            _invalid('修订或作废标志无效')
        try:
            parse_time(r['checked_at'])
        except (ValueError, TypeError, OverflowError):
            _invalid('首件时间无效')
        records[r['record_id']] = r
    active = {}
    for r in records.values():
        if not r['voided']:
            active.setdefault(r['card_op_id'], set()).add(r['result'])
    states = {}
    for s in ext['states']:
        if not isinstance(s, dict) or set(s) != _STATE or not isinstance(s['card_op_id'], str) or s['card_op_id'] in states:
            _invalid('状态字段不符或重复')
        rec = records.get(s['record_id']) if isinstance(s['record_id'], str) else None
        if s['card_op_id'] not in covered or rec is None or rec['card_op_id'] != s['card_op_id'] or rec['voided']:
            _invalid('状态所指记录无效')
        if s['state'] == 'passed':
            if rec['result'] != 'pass':
                _invalid('合格状态与记录不符')
        elif s['state'] == 'failed':
            if rec['result'] != 'fail' or 'pass' in active.get(s['card_op_id'], set()):
                _invalid('不合格状态与记录不符')
        else:
            _invalid('状态值无效')
        states[s['card_op_id']] = dict(state=s['state'], record_id=s['record_id'], checked_at=rec['checked_at'])
    if set(states) != set(active):
        _invalid('状态与未作废记录不一致')
    return dict(covered=covered, states=states,
                records={k: (v['revision'], v['voided']) for k, v in records.items()})


def validate(meta, unit, task_version):
    if any(k.startswith('first_article_') and k != KEY for k in meta):
        raise ValueError('首件扩展版本不支持')
    if KEY not in meta:
        return None
    if unit != 'JJ':
        _invalid('只允许机加车间')
    result = index(meta[KEY])
    if result['covered'] and task_version is None:
        _invalid('覆盖工序缺采用任务版本')
    return result
