"""JJ first_article_v1 PackageMeta extension: display-only first article state for the Dashboard.

Gated by an explicit deployment approval because current V2 consumers reject unknown metadata keys;
the Dashboard must be upgraded first. Never a quantity, never personal fields.
"""
import hashlib
import json
import re
from datetime import datetime, timezone, timedelta
from uuid import UUID

from backend.protocol_time import protocol_time, parse_time
from backend.runtime_config import get_config

KEY = 'first_article_v1'
UNIT = 'JJ'
RULE = 'active_pass_else_latest_active_fail'
_APPROVAL_TEXT = ('confirmed_version', 'confirmed_by', 'confirmed_at', 'evidence')

# Mirror the Dashboard contract locally; no cross-module runtime import.
_FIELDS = {'version', 'unit_code', 'rule', 'covered_card_op_ids', 'records', 'states'}
_RECORD = {'record_id', 'card_op_id', 'result', 'checked_at', 'revision', 'voided'}
_STATE = {'card_op_id', 'state', 'record_id'}
_OP = re.compile('[0-9a-f]{64}')
_RECORD_ID = re.compile('first_article:[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}')


def capability():
    cfg = get_config()
    if cfg.get('first_article_exchange_enabled') is not True:
        return dict(enabled=False, message='首件交换未启用')
    try:
        approval = cfg['first_article_v1_approval']
        target = approval.get('target_instance_id')
        if (not isinstance(approval, dict) or approval.get('feature') != KEY
                or approval.get('source_instance_id') != cfg['publisher_instance_id']
                or str(UUID(target)) != target):
            raise ValueError('能力实例未绑定')
        if any(not isinstance(approval.get(k), str) or not approval[k].strip() for k in _APPROVAL_TEXT):
            raise ValueError('部署确认缺失')
        stamp = datetime.fromisoformat(approval['confirmed_at'])
        if stamp.tzinfo is None or stamp.utcoffset() is None:
            raise ValueError('确认时间缺时区')
    except (ValueError, KeyError, TypeError, AttributeError):
        return dict(enabled=False, message='首件交换已请求但确认清单不完整：须先升级看板并保存实例、版本、人员、时间与证据')
    return dict(enabled=True, message='')


def extensions(unit):
    return [KEY] if unit == UNIT and capability()['enabled'] else []


def _time(value):
    stamp = datetime.fromisoformat(value)
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone(timedelta(hours=8)))
    return protocol_time(stamp.isoformat())


def content_fingerprint(qc_conn, unit):
    """Private freshness marker, including disabled-period edits; not package metadata."""
    rows = [tuple(row) for row in qc_conn.execute(
        'SELECT record_uid,card_op_id,result,checked_at,revision,voided FROM first_article_checks '
        'WHERE unit_code=? ORDER BY record_uid', (unit,))]
    body = json.dumps(rows, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
    return hashlib.sha256(body).hexdigest()


def build(qc_conn, unit, mapped_ids):
    """From the same frozen QC snapshot as ActualRow; state comes from first_article.status_many."""
    from backend.services.first_article import status_many
    covered = sorted(mapped_ids)
    known = set(covered)
    records = []
    for row in qc_conn.execute('SELECT record_uid,card_op_id,result,checked_at,revision,voided FROM first_article_checks '
                               'WHERE unit_code=? ORDER BY record_uid', (unit,)):
        if row['card_op_id'] not in known:
            raise ValueError('首件记录与卡目录/单位不一致')
        records.append(dict(record_id='first_article:' + row['record_uid'], card_op_id=row['card_op_id'],
                            result=row['result'], checked_at=_time(row['checked_at']),
                            revision=row['revision'], voided=row['voided']))
    states = []
    for oid, value in sorted(status_many(qc_conn, covered, unit).items()):
        if value['state'] in ('passed', 'failed'):
            states.append(dict(card_op_id=oid, state=value['state'], record_id='first_article:' + value['record_uid']))
    return dict(version=1, unit_code=unit, rule=RULE, covered_card_op_ids=covered, records=records, states=states)


def _invalid(reason):
    raise ValueError('首件扩展无效：' + reason)


def validate_extension(ext):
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
