"""Persistent local drafts and whole-batch readiness; no publication side effects."""
from copy import deepcopy
import json
import os
from cleaning import norm_name
from ledger import Ledger, unit_value, row_value
from registry import Registry, actor_value, dumps, now
from identity import card_field_errors, card_fingerprint, quarantine_sfc_conflicts


DISCARD_KEY='batch_discarded:'


class Drafts:
    def __init__(self, registry=None): self.store=registry or Registry()

    @staticmethod
    def _discarded(con,batch_id):
        # A meta marker keeps the batch row and schema unchanged; restore carries it with meta.
        r=con.execute('SELECT value FROM meta WHERE key=?',(DISCARD_KEY+batch_id,)).fetchone()
        return json.loads(r[0]) if r else None

    @staticmethod
    def _load(con,batch_id,editable=False):
        r=con.execute('SELECT * FROM batches WHERE batch_id=?',(batch_id,)).fetchone()
        if not r: raise ValueError('草稿批次不存在')
        if editable and r['state']!='draft': raise ValueError('已确认历史归属不能通过草稿分配修改')
        if editable and Drafts._discarded(con,batch_id): raise ValueError('该批次已作废，不能再修改或确认')
        return json.loads(r['body_json'])

    @staticmethod
    def _save(con,batch):
        con.execute('UPDATE batches SET body_json=? WHERE batch_id=?',(dumps(batch),batch['batch_id']))

    @staticmethod
    def _match(con,op):
        row=Ledger._get(con,op['procedure_code'])
        op.update(unit_code=row['unit_code'] if row else None, assignment_source='ledger' if row else None,
                  ledger_revision=row['revision'] if row else 0)
        op.update(ledger_name=row['name'] if row else '',auto_unit_code=row['unit_code'] if row else None)
        op['assignment_actor']='本地台账'; op['assignment_at']=now()

    @staticmethod
    def _validate_batch(batch):
        # Old drafts may still hold the first conflicting copy as a candidate.
        inputs=batch['cards']+batch.get('conflicts',[])
        for card in inputs:
            issues=card_field_errors(card)
            if not issues and card.get('status')=='candidate':
                try:
                    if card.get('content_hash')!=card_fingerprint(card):
                        raise ValueError('卡面内容指纹不一致，请重新解析')
                except (ValueError,TypeError,KeyError) as exc:
                    issues.append(dict(card.get('source_location') or {},sfc=card.get('sfc'),
                                       seq=None,code='invalid_fingerprint',reason=str(exc)))
            if issues:
                card['content_hash']=None
                for issue in issues:
                    if issue not in card.setdefault('errors',[]): card['errors'].append(issue)
                card['status']='quarantined'
        quarantine_sfc_conflicts(inputs,[c.get('sfc') for c in batch.get('conflicts',[])])
        for card in inputs:
            for issue in card.get('errors',[]):
                if issue not in batch.setdefault('errors',[]): batch['errors'].append(issue)

    def save_batch(self,batch):
        if not batch.get('draft') or batch.get('schema_version')!=1: raise ValueError('只接受V1本地草稿')
        if any(c.get('original_status')=='missing' for c in batch['cards']+batch.get('conflicts',[])):raise ValueError('缺原件接回只能走受控恢复，普通草稿不得声明missing')
        batch=deepcopy({k:v for k,v in batch.items() if k not in ('cleaning_logs','mapping','no_card_tasks','db_path','card_errors')})
        paths=[c.get('source_location',{}).get('file') for c in batch['cards']+batch.get('conflicts',[])]
        paths+=[e.get('file') for e in batch.get('errors',[])]
        archived=self.store.archive_inputs([p for p in paths if p and os.path.isfile(p)])
        previous={r['file']:r['sha256'] for r in batch.get('original_sources',[])}
        if any(previous.get(r['file'],r['sha256'])!=r['sha256'] for r in archived): raise ValueError('解析期间原件变化，请重新解析')
        sources={r['file']:r for r in batch.get('original_sources',[])}
        for r in archived: sources[r['file']]=dict(sources.get(r['file'],{}),**r)
        batch['original_sources']=list(sources.values())
        refs={r['file']:r['sha256'] for r in batch['original_sources']}
        for c in batch['cards']+batch.get('conflicts',[]):
            path=c.get('source_location',{}).get('file')
            if path in refs:c.update(source_archive_sha256=refs[path],original_status='available')
        with self.store.transaction() as con:
            if con.execute('SELECT 1 FROM batches WHERE batch_id=?',(batch['batch_id'],)).fetchone():
                raise ValueError('批次已保存，不允许覆盖已有分配')
            self._validate_batch(batch)
            for card in batch['cards']:
                for op in card['operations']: self._match(con,op)
            Registry.classify(con,batch)
            con.execute("INSERT INTO batches VALUES (?,'draft',?)",(batch['batch_id'],dumps(batch)))
            Registry.record(con,'draft_saved','本机解析',{'batch_id':batch['batch_id'],'card_count':len(batch['cards'])})
        return batch

    def get_batch(self,batch_id):
        with self.store.transaction() as con: return self._load(con,batch_id)

    def list_batches(self,limit=50,offset=0):
        if type(limit) is not int or not 1<=limit<=100 or type(offset) is not int or offset<0:raise ValueError('分页参数无效')
        with self.store.transaction() as con:
            return [dict(r) for r in con.execute("SELECT b.batch_id,b.state,json_extract(m.value,'$.card_count') AS card_count,json_extract(m.value,'$.generated_at') AS generated_at FROM batches b JOIN meta m ON m.key='batch_summary:'||b.batch_id LEFT JOIN meta d ON d.key='"+DISCARD_KEY+"'||b.batch_id WHERE d.key IS NULL ORDER BY b.rowid DESC LIMIT ? OFFSET ?",(limit,offset))]

    def count_batches(self):
        with self.store.transaction() as con:
            return con.execute("SELECT COUNT(*) FROM batches b LEFT JOIN meta d ON d.key='"+DISCARD_KEY+"'||b.batch_id WHERE d.key IS NULL").fetchone()[0]

    def discard_batch(self,batch_id,actor):
        """Hide an unconfirmed draft from the batch list; the row, originals and audit stay."""
        actor=actor_value(actor)
        with self.store.transaction() as con:
            r=con.execute('SELECT state,body_json FROM batches WHERE batch_id=?',(batch_id,)).fetchone()
            if not r: raise ValueError('草稿批次不存在')
            if r['state']!='draft': raise ValueError('已确认批次不能作废')
            if self._discarded(con,batch_id): raise ValueError('该批次已作废')
            batch=json.loads(r['body_json'])
            value=dict(actor=actor,at=now(),card_count=len(batch['cards']))
            con.execute('INSERT INTO meta VALUES (?,?)',(DISCARD_KEY+batch_id,dumps(value)))
            Registry.record(con,'draft_discarded',actor,dict(batch_id=batch_id,generated_at=batch.get('generated_at'),
                card_count=value['card_count'],sfcs=[c.get('sfc') for c in batch['cards']+batch.get('conflicts',[])]))
        return dict(batch_id=batch_id,**value)

    def assign_draft_ops(self,batch_id,card_op_ids,unit_code,scope='ledger_and_selected',actor='本机操作员',expected_ledger_revision=None):
        actor=actor_value(actor); unit=unit_value(unit_code)
        if not unit: raise ValueError('请选择部门')
        if scope not in ('ledger_and_selected','selected_only'): raise ValueError('修改范围无效')
        if not isinstance(card_op_ids,list) or not card_op_ids or len(set(card_op_ids))!=len(card_op_ids): raise ValueError('请选择不重复的工序')
        with self.store.transaction() as con:
            Registry.check_revision(con,expected_ledger_revision)
            batch=self._load(con,batch_id,True)
            index={}
            for card in batch['cards']:
                for op in card['operations']:
                    if op.get('card_op_id') in index: raise ValueError('草稿工序身份重复')
                    index[op.get('card_op_id')]=(card,op)
            if any(k not in index for k in card_op_ids): raise ValueError('所选工序不在本批草稿中')
            selected=[index[k] for k in card_op_ids]
            if any(c.get('status')!='candidate' or c.get('errors') or not o.get('procedure_code') for c,o in selected):
                raise ValueError('解析异常不可通过分配部门解除，请核查原卡后重新解析')
            before=[deepcopy(o) for _,o in selected]
            if scope=='ledger_and_selected':
                names={}
                for _,op in selected:
                    code=op['procedure_code']
                    if code in names and norm_name(names[code])!=norm_name(op['name']): raise ValueError('同代码不同卡面名称，请先核查')
                    names[code]=op['name']
                for code,name in names.items():
                    old=Ledger._get(con,code)
                    # 部门分配不擅自改名；名称不一致要先在台账页核查。
                    if old and norm_name(old['name'])!=norm_name(name): raise ValueError('台账与卡面名称不一致，请先核查并维护台账名称')
                    Ledger._put(con,row_value(code,old['name'] if old else name,unit,old['note'] if old else '',old['columns'] if old else None),actor)
            for _,op in selected:
                row=Ledger._get(con,op['procedure_code'])
                op.update(unit_code=unit,assignment_source='manual' if scope=='selected_only' else 'ledger',
                          ledger_revision=row['revision'] if row else 0,assignment_actor=actor,assignment_at=now())
                op.update(ledger_name=row['name'] if row else '',auto_unit_code=row['unit_code'] if row else None)
            self._save(con,batch)
            Registry.record(con,'draft_assignment',actor,{'batch_id':batch_id,'scope':scope,'before':before,'after':[o for _,o in selected]})
            return {'affected_count':len(selected),'ledger_revision':Registry.revision(con)}

    def recheck_batch(self,batch_id,actor,expected_ledger_revision):
        actor=actor_value(actor)
        with self.store.transaction() as con:
            Registry.check_revision(con,expected_ledger_revision)
            batch=self._load(con,batch_id,True); before=deepcopy(batch)
            for card in batch['cards']:
                for op in card['operations']:
                    if op.get('assignment_source')!='manual': self._match(con,op)
            self._save(con,batch)
            Registry.record(con,'draft_recheck',actor,{'batch_id':batch_id,'before':before,'after':batch})
        return self.review_batch(batch_id)

    def review_batch(self,batch_id):
        with self.store.transaction() as con:
            return self._review(con,batch_id)

    def _review(self,con,batch_id,batch=None):
            batch=batch if batch is not None else self._load(con,batch_id)
            state=con.execute('SELECT state FROM batches WHERE batch_id=?',(batch_id,)).fetchone()[0]
            discarded=self._discarded(con,batch_id)
            if state=='draft' and not discarded:
                self._validate_batch(batch)
                Registry.classify(con,batch)
                self._save(con,batch)
            invalid=(0 if batch.get('isolated_errors') else len(batch.get('errors',[]))+len(batch.get('conflicts',[])))+int(bool(batch.get('limit_exceeded')))
            unassigned=stale=unassigned_cards=0; items=[]
            for card in batch['cards']:
                if card.get('isolated') or card.get('registry_status') in ('duplicate','conflict','revoked'): continue
                card_unassigned=0
                if card.get('status')!='candidate' or not card['operations']: invalid+=1
                for op in card['operations']:
                    row=Ledger._get(con,op['procedure_code'])
                    if state=='confirmed':
                        row=dict(name=op.get('ledger_name',op['name']),unit_code=op.get('auto_unit_code',op.get('unit_code')),revision=op.get('ledger_revision',0))
                    missing=op.get('unit_code') not in ('JJ','HGX','PQ','CG','ZL')
                    changed=op.get('assignment_source')!='manual' and op.get('ledger_revision')!=(row['revision'] if row else 0)
                    mismatch=bool(row and norm_name(row['name'])!=norm_name(op['name']))
                    unassigned+=missing; card_unassigned+=missing; stale+=changed; invalid+=mismatch
                    items.append(dict(
                        card_op_id=op['card_op_id'], sfc=card['sfc'], task_no=card.get('task_no'),
                        material_code=card.get('material_code'), drawing_no=card.get('drawing_no'),
                        quantity=card.get('quantity'), file=card['source_location'].get('file'),
                        display_name=card['source_location'].get('display_name'),
                        sheet=card['source_location'].get('sheet'), seq=op['seq'], procedure_code=op['procedure_code'],
                        name_raw=op.get('name_raw',op['name']), ledger_name=row['name'] if row else '',
                        auto_unit_code=row['unit_code'] if row else None, unit_code=op.get('unit_code'),
                        assignment_source=op.get('assignment_source'), ledger_revision=op.get('ledger_revision'),
                        current_ledger_revision=row['revision'] if row else 0,
                        assignment_actor=op.get('assignment_actor'), assignment_at=op.get('assignment_at'),
                        status='解析异常' if card.get('status')!='candidate' else '名称待核查' if mismatch
                        else '需重新检查' if changed else '待分配' if missing else '本次例外'
                        if op.get('assignment_source')=='manual' else '已匹配'))
                unassigned_cards+=bool(card_unassigned)
            eligible=any(c.get('status')=='candidate' and not c.get('isolated') for c in batch['cards'])
            material_warnings=Registry.material_warnings(con,batch)
            def card_state(card):
                if card.get('isolated'): return 'isolated'
                if card.get('registry_status') in ('duplicate','conflict','revoked'): return card['registry_status']
                if card.get('status')!='candidate': return 'quarantined'
                return 'confirmed' if state=='confirmed' else 'candidate'
            # Read-only per-card listing for the page; it does not feed any readiness decision.
            cards=[dict(sfc=c.get('sfc'),task_no=c.get('task_no'),material_code=c.get('material_code'),drawing_no=c.get('drawing_no'),
                        material_name=c.get('material_name'),quantity=c.get('quantity'),operation_count=len(c.get('operations') or []),
                        display_name=(c.get('source_location') or {}).get('display_name') or os.path.basename((c.get('source_location') or {}).get('file') or ''),
                        sheet=(c.get('source_location') or {}).get('sheet'),state=s)
                   for c,s in [(c,card_state(c)) for c in batch['cards']]+[(c,'conflict_input') for c in batch.get('conflicts',[])]]
            return dict(material_warnings=material_warnings,batch_id=batch_id,card_count=len(batch['cards']),unassigned_cards=unassigned_cards,unassigned_count=unassigned,invalid_count=invalid,stale_review_count=stale,ledger_revision=Registry.revision(con),items=items,cards=cards,discarded=discarded,errors=batch.get('errors',[]),excluded=batch.get('isolated_errors',[]),registry_conflicts=[dict(sfc=c['sfc'],reason='工艺流程卡解析出现极端小概率问题：请联系刘亚邦') for c in batch['cards'] if c.get('registry_status')=='conflict'],can_publish=eligible and state=='draft' and not discarded and not (unassigned or invalid or stale),state=state,draft=True)

    def isolate_errors(self,batch_id,actor):
        actor=actor_value(actor)
        with self.store.transaction() as con:
            batch=self._load(con,batch_id,True)
            self._validate_batch(batch)
            excluded=[]; covered=set()
            for c in batch['cards']+batch.get('conflicts',[]):
                if c.get('status')=='quarantined' and c.get('errors'):
                    if any(e.get('code') in ('unassigned','missing_department') for e in c['errors']):
                        raise ValueError('仅缺部门不能隔离')
                    c['isolated']=True
                    excluded.append(dict(sfc=c.get('sfc'),source_location=c.get('source_location'),reasons=c['errors']))
                    loc=c.get('source_location') or {}
                    covered.add((loc.get('file'),loc.get('sheet'),c.get('sfc')))
            # File-level failures have no card; keep them without counting card errors twice.
            excluded.extend(e for e in batch.get('errors',[]) if
                            (e.get('file'),e.get('sheet'),e.get('sfc')) not in covered)
            if not excluded: raise ValueError('没有可隔离的解析异常，部门缺失必须补齐')
            batch['isolated_errors']=excluded
            self._save(con,batch);Registry.record(con,'parse_errors_isolated',actor,dict(batch_id=batch_id,excluded=excluded))
            return dict(batch_id=batch_id,excluded=excluded)


def assign_draft_ops(batch_id,card_op_ids,unit_code,scope='ledger_and_selected',actor='本机操作员',expected_ledger_revision=None):
    return Drafts().assign_draft_ops(batch_id,card_op_ids,unit_code,scope,actor,expected_ledger_revision)
def review_batch(batch_id): return Drafts().review_batch(batch_id)
