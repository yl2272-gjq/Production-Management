"""Small, read-only helpers for the version 1 snapshot wire format (Python 3.8+)."""
import hashlib
import json
import os
import re
import uuid
from datetime import datetime
from backend.protocol_time import parse_time, protocol_time
from typing import Any, Dict


class PublicationError(ValueError):
    """A package is incomplete, unsafe, or uses an unsupported contract."""

    def __init__(self, code, detail):
        self.code = code
        super().__init__("%s: %s" % (code, detail))


def normalize_key(value: str) -> str:
    if not isinstance(value, str):
        raise TypeError('key must be a string')
    return ''.join(chr(ord(c) - 0xFEE0) if 0xFF01 <= ord(c) <= 0xFF5E else c
                   for c in value if not c.isspace())


def make_card_op_id(sfc: str, seq: int, code: str) -> str:
    if isinstance(seq, bool) or not isinstance(seq, int) or seq < 1:
        raise ValueError('seq must be a positive integer')
    parts = [normalize_key(sfc), seq, normalize_key(code)]
    if not parts[0] or not parts[2]:
        raise ValueError('sfc and code must not be empty')
    raw = json.dumps(parts, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
    return hashlib.sha256(raw).hexdigest()


def _safe_file(root, relative):
    if (not isinstance(relative, str) or not relative or '\\' in relative
            or ':' in relative or relative.startswith('/')
            or any(part in ('', '.', '..') for part in relative.split('/'))):
        raise PublicationError('unsafe_path', str(relative))
    try:
        base = os.path.realpath(os.path.abspath(root))
        path = os.path.realpath(os.path.join(base, *relative.split('/')))
    except OSError as exc:
        raise PublicationError('incomplete', '共享不可用，读取失败：%s' % exc) from exc
    try:
        inside = os.path.commonpath((base, path)) == base
    except ValueError:
        inside = False
    if not inside:
        raise PublicationError('unsafe_path', relative)
    return path


def _json_file(root, relative):
    path = _safe_file(root, relative)
    try:
        with open(path, 'rb') as f:
            return json.load(f)
    except (OSError, ValueError, UnicodeError) as exc:
        detail = '%s: %s' % (relative, exc)
        if isinstance(exc, OSError):
            detail = '共享不可用，读取失败：' + detail
        raise PublicationError('incomplete', detail)


def _manifest(root, name, schema_version=1):
    item = _json_file(root, name)
    if (not isinstance(item, dict) or type(item.get('schema_version')) is not int
            or item.get('schema_version') != schema_version):
        raise PublicationError('unsupported_version', name)
    required = ('publisher', 'publisher_instance_id', 'publication_id',
                'generation', 'published_at', 'files')
    if any(k not in item for k in required):
        raise PublicationError('invalid_manifest', name)
    if not all(isinstance(item[k], str) and item[k] for k in required[:3]):
        raise PublicationError('invalid_manifest', name)
    try:
        uuid.UUID(item['publication_id'])
        timestamp = parse_time(item['published_at'])
        if timestamp.tzinfo is None or timestamp.utcoffset() is None:
            raise ValueError('timezone missing')
    except (ValueError, TypeError):
        raise PublicationError('invalid_manifest', name)
    if (isinstance(item['generation'], bool) or not isinstance(item['generation'], int)
            or item['generation'] < 1 or not isinstance(item['files'], list)
            or not item['files']):
        raise PublicationError('invalid_manifest', name)
    contents = {}
    for entry in item['files']:
        if not isinstance(entry, dict):
            raise PublicationError('invalid_manifest', name)
        relative, size, checksum = (entry.get('path'), entry.get('size'), entry.get('sha256'))
        if (isinstance(size, bool) or not isinstance(size, int) or size < 0
                or not isinstance(checksum, str)
                or not re.fullmatch(r'[0-9a-f]{64}', checksum)):
            raise PublicationError('invalid_manifest', name)
        path = _safe_file(root, relative)
        if relative in contents:
            raise PublicationError('invalid_manifest', 'duplicate file')
        try:
            with open(path, 'rb') as f:
                payload = f.read()
        except OSError as exc:
            raise PublicationError('incomplete', '共享不可用，读取失败：%s: %s' % (relative, exc))
        if len(payload) != size or hashlib.sha256(payload).hexdigest() != checksum:
            raise PublicationError('checksum_mismatch', relative)
        contents[relative] = payload
    return item, contents


def _read_publication_once(root: str, pointer: str, schema_version=1) -> Dict[str, Any]:
    """Validate a pointer and every referenced file before returning any data."""
    index = _json_file(root, pointer)
    if (not isinstance(index, dict) or type(index.get('schema_version')) is not int
            or index.get('schema_version') != schema_version):
        raise PublicationError('unsupported_version', pointer)
    names = index.get('packages')
    total_pointer = names is not None
    if total_pointer:
        if (not isinstance(names, list) or len(names) != 6
                or not all(isinstance(name, str) for name in names)
                or len(set(names)) != 6
                or 'generation' not in index or 'publication_id' not in index):
            raise PublicationError('invalid_pointer', 'total pointer requires six distinct packages')
    if names is None:
        names = [index.get('manifest')]
    if not isinstance(names, list) or not names:
        raise PublicationError('invalid_pointer', pointer)
    if 'generation' in index and (type(index['generation']) is not int or index['generation'] < 1):
        raise PublicationError('invalid_pointer', 'generation must be a positive integer')
    results = []
    for name in names:
        results.append(_manifest(root, name, schema_version))
    generations = {manifest['generation'] for manifest, _ in results}
    publications = {manifest['publication_id'] for manifest, _ in results}
    if len(generations) != 1 or len(publications) != 1:
        raise PublicationError('mixed_generation', pointer)
    if total_pointer and (any(manifest['publisher'] != 'CardParser' for manifest, _ in results)
                          or len({manifest['publisher_instance_id'] for manifest, _ in results}) != 1):
        raise PublicationError('mixed_source', pointer)
    if 'generation' in index and index['generation'] not in generations:
        raise PublicationError('mixed_generation', pointer)
    if 'publication_id' in index and index['publication_id'] not in publications:
        raise PublicationError('mixed_generation', pointer)
    if len(results) == 1:
        return {'manifest': results[0][0], 'files': results[0][1]}
    return {'pointer': index, 'packages': [dict(manifest=m, files=f) for m, f in results]}


def read_publication(root: str, pointer: str) -> Dict[str, Any]:
    """A slow reader retries the entire current package once; never merges halves."""
    try:
        return _read_publication_once(root,pointer)
    except PublicationError:
        # Fixed candidate validation is not a live reader and must not hide errors.
        if pointer != 'current.json' and not pointer.endswith('/current.json'):raise
        return _read_publication_once(root,pointer)


_CARD_FIELDS = ('sfc', 'task_no', 'material_code', 'drawing_no', 'material_name',
                'quantity', 'material_spec', 'plan_start_at', 'plan_end_at')
_OP_FIELDS = ('seq', 'procedure_code', 'name', 'quantity', 'plan_start_at',
              'plan_end_at', 'craft_note', 'qr_business_payload')


def _card_name(value):
    if not isinstance(value, str):
        raise ValueError('卡名称/规格必须是字符串')
    return ''.join(c for c in value if not c.isspace()).replace('（', '(').replace('）', ')')


def _card_quantity(value):
    from decimal import Decimal
    if (not isinstance(value, str)
            or not re.fullmatch(r'(?:0|[1-9][0-9]*)(?:\.[0-9]*[1-9])?', value)
            or Decimal(value) <= 0):
        raise ValueError('卡数量必须是规范正十进制字符串')
    return value


def _card_time(value):
    from datetime import timezone, timedelta
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError('卡面时间必须为带时区ISO字符串或null')
    try:
        canonical = protocol_time(value)  # Strict original card validation, never normalization in place.
        if canonical != value:
            raise ValueError('未规范化')
    except (ValueError, OverflowError):
        raise ValueError('卡面时间无效或未规范化')
    return value


def validate_card_projection(card):
    """Validate V1 business, route, departments and evidence; return a fresh whitelist.

    Source locations, confirmation/assignment clocks and archival raw fields are
    not comparison inputs. Callers retain original authority/archive objects.
    """
    if not isinstance(card, dict):
        raise ValueError('卡格式错误')
    result = {}
    for key in ('sfc', 'task_no_raw', 'task_no', 'material_code', 'drawing_no', 'material_name', 'content_hash'):
        value = card.get(key)
        if not isinstance(value, str) or not value:
            raise ValueError('卡字段缺失: '+key)
        result[key] = value
    for key in ('sfc', 'task_no', 'material_code', 'drawing_no'):
        if normalize_key(result[key]) != result[key]:
            raise ValueError('卡身份未规范化: '+key)
    if normalize_key(result['task_no_raw']) != result['task_no']:
        raise ValueError('完整任务号不一致')
    result['quantity'] = _card_quantity(card.get('quantity'))
    for key in ('material_name', 'material_spec'):
        value = card.get(key, '')
        if _card_name(value) != value:
            raise ValueError('卡名称/规格未规范化: '+key)
        result[key] = value
    for key in ('plan_start_at', 'plan_end_at'):
        result[key] = _card_time(card.get(key))
    ops = card.get('operations')
    if not isinstance(ops, list) or not ops:
        raise ValueError('卡路线为空')
    result['operations'] = []
    seqs, codes = set(), set()
    for op in ops:
        if not isinstance(op, dict):
            raise ValueError('工序格式错误')
        seq, code = op.get('seq'), op.get('procedure_code')
        if (type(seq) is not int or seq < 1 or seq in seqs
                or not isinstance(code, str) or not code or code in codes
                or normalize_key(code) != code):
            raise ValueError('工序序号/完整代码无效或重复')
        seqs.add(seq); codes.add(code)
        oid = make_card_op_id(result['sfc'], seq, code)
        if op.get('card_op_id') != oid:
            raise ValueError('卡工序稳定身份不一致')
        name, raw = op.get('name'), op.get('name_raw')
        if not isinstance(name, str) or not name or _card_name(raw) != name:
            raise ValueError('工序名称不一致')
        unit, source, revision = op.get('unit_code'), op.get('assignment_source'), op.get('ledger_revision')
        if (unit not in ('JJ', 'HGX', 'PQ', 'CG', 'ZL') or source not in ('ledger', 'manual')
                or type(revision) is not int or revision < 0):
            raise ValueError('工序确认归属/证据不完整')
        qty = op.get('quantity')
        if qty is not None and _card_quantity(qty) != result['quantity']:
            raise ValueError('卡头与工序数量不一致，须核查')
        note = op.get('craft_note', '')
        if not isinstance(note, str) or '\r' in note:
            raise ValueError('工艺备注类型或换行未规范化')
        payload = dict(productionOrderCode=result['sfc'], workingProcedureCode=code)
        if op.get('qr_business_payload') != payload:
            raise ValueError('二维码业务载荷与卡面不一致')
        item = dict(seq=seq, procedure_code=code, card_op_id=oid, name=name, name_raw=raw,
                    unit_code=unit, assignment_source=source, ledger_revision=revision,
                    quantity=qty, craft_note=note, qr_business_payload=payload)
        for key in ('plan_start_at', 'plan_end_at'):
            item[key] = _card_time(op.get(key))
        result['operations'].append(item)
    result['operations'].sort(key=lambda o: o['seq'])
    values = [result[k] for k in _CARD_FIELDS]
    values.append([[o[k] for k in _OP_FIELDS] for o in result['operations']])
    digest = hashlib.sha256(json.dumps(values, ensure_ascii=False, sort_keys=True,
                                      separators=(',', ':'), allow_nan=False).encode('utf-8')).hexdigest()
    if digest != result['content_hash']:
        raise PublicationError('content_hash_mismatch','卡内容指纹不符')
    return result


def immutable_card_projection(card):
    """Verified business plus confirmed departments; exclude assignment evidence."""
    card = validate_card_projection(card)
    result = {k: card[k] for k in _CARD_FIELDS}
    result['operations'] = [{k: o[k] for k in _OP_FIELDS+('card_op_id', 'unit_code')}
                            for o in card['operations']]
    return result


def card_assignment_evidence(card):
    """Separate strict V1 assignment source/revision comparison, keyed by stable ID."""
    card = validate_card_projection(card)
    return {o['card_op_id']: dict(assignment_source=o['assignment_source'], ledger_revision=o['ledger_revision'])
            for o in card['operations']}
