"""Authority for verified source bindings, lifecycle memory and service-wide preferences."""
import hashlib,json,os,sqlite3,threading
from contextlib import closing
from backend.exchange_v1 import immutable_card_projection,card_assignment_evidence,PublicationError
from backend.exchange_v2 import INITIAL,lifecycle,compare_lifecycle

_LOCK=threading.RLock()

def digest(value):
    return hashlib.sha256(json.dumps(value,sort_keys=True,ensure_ascii=False,separators=(',',':'),allow_nan=False).encode('utf8')).hexdigest()

def memory(key,data):
    if key=='card':
        return {c['sfc']:dict(projection=digest(immutable_card_projection(c)),assignment=digest(card_assignment_evidence(c)),
                            lifecycle=lifecycle(c.get('lifecycle',INITIAL))) for c in data['cards']}
    if key=='plan':
        result={}
        for r in data['rows']:
            result['leaf:'+r['plan_item_id']]=dict(revision=r.get('lifecycle_revision',1),status=r['state'] if r['state'] in ('completed','deleted') else 'current')
        for r in data.get('operation_states',[]):result['op:'+r['card_op_id']]=dict(revision=r['revision'],status=r['management_state'])
        return result
    return {}

class ControlStore:
    def __init__(self,data_dir):self.path=os.path.join(data_dir,'control_state.db')

    def _connect(self):
        os.makedirs(os.path.dirname(self.path),exist_ok=True)
        if os.path.exists(self.path+'.recovery-pending'):raise ValueError('控制恢复未完成，保全安全包并核查恢复日志')
        if os.path.exists(self.path+'.required') and not os.path.exists(self.path):raise ValueError('控制库丢失，须保全并受控重绑；不能从展示缓存降低高水位')
        con=sqlite3.connect(self.path,timeout=5)
        con.execute('CREATE TABLE IF NOT EXISTS SourceControl(source TEXT PRIMARY KEY,value TEXT NOT NULL)')
        con.execute('CREATE TABLE IF NOT EXISTS ControlVersion(source TEXT PRIMARY KEY,value TEXT NOT NULL)')
        con.execute('CREATE TABLE IF NOT EXISTS HiddenGroup(group_key TEXT PRIMARY KEY,sfcs_json TEXT NOT NULL)')
        con.commit();return con

    def get(self,key):
        with _LOCK,closing(self._connect()) as con:
            r=con.execute('SELECT value FROM SourceControl WHERE source=?',(key,)).fetchone()
            return json.loads(r[0]) if r else None

    def versions(self):
        with _LOCK,closing(self._connect()) as con:
            return {k:json.loads(v) for k,v in con.execute('SELECT source,value FROM ControlVersion')}

    def adopt(self,key,version,schema,checksums,data,legacy=False):
        incoming=memory(key,data)
        with _LOCK,closing(self._connect()) as con:
            con.execute('BEGIN IMMEDIATE')
            raw=con.execute('SELECT value FROM SourceControl WHERE source=?',(key,)).fetchone()
            old=json.loads(raw[0]) if raw else None
            if old:
                v=old['version']
                if (v['publisher'],v['publisher_instance_id'])!=(version['publisher'],version['publisher_instance_id']):raise PublicationError('source_mismatch','来源实例变化，须受控重绑')
                if schema<old['schema']:raise PublicationError('schema_downgrade','来源schema或代次倒退')
                if version['generation']<v['generation']:raise PublicationError('generation_rollback','来源schema或代次倒退')
                if version['generation']==v['generation']:
                    bootstrap=old.get('legacy_unpinned',False) and not old['checksums'] and (
                        incoming==old['memory'] if key=='card' else digest(data)==old.get('legacy_data_digest'))
                    if version!=v or checksums!=old['checksums'] and not bootstrap:raise PublicationError('publication_conflict','同代次发布号/内容变化')
                for identifier,item in old['memory'].items():
                    current=incoming.get(identifier)
                    if key=='card':
                        if current is None or any(current[k]!=item[k] for k in ('projection','assignment')):raise ValueError('累计卡缺失或内容/分配证据变化')
                        compare_lifecycle(item['lifecycle'],current['lifecycle'])
                    elif current and (current['revision']<item['revision'] or current['revision']==item['revision'] and current['status']!=item['status']):raise PublicationError('lifecycle_conflict','计划修订倒退或同修订生命周期冲突')
                # Disappeared split parents keep their lifecycle memory.
                incoming=dict(old['memory'],**incoming)
            value=dict(version=version,schema=schema,checksums=checksums,memory=incoming)
            if legacy and not checksums:value.update(legacy_unpinned=True,legacy_data_digest=digest(data))
            con.execute('INSERT OR REPLACE INTO SourceControl VALUES (?,?)',(key,json.dumps(value,ensure_ascii=False)))
            con.execute('INSERT OR REPLACE INTO ControlVersion VALUES (?,?)',(key,json.dumps(version,ensure_ascii=False)))
            con.commit()
            with open(self.path+'.required','a',encoding='utf8'):pass

    def preferences(self):
        with _LOCK,closing(self._connect()) as con:
            return {k:json.loads(v) for k,v in con.execute('SELECT group_key,sfcs_json FROM HiddenGroup')}

    def set_hidden(self,key,sfcs,hidden):
        with _LOCK,closing(self._connect()) as con:
            if hidden:con.execute('INSERT OR REPLACE INTO HiddenGroup VALUES (?,?)',(key,json.dumps(sorted(sfcs))))
            else:con.execute('DELETE FROM HiddenGroup WHERE group_key=?',(key,))
            con.commit()

    def backup(self,target):
        if os.path.exists(target):raise ValueError('控制备份须为新文件')
        with _LOCK,closing(self._connect()) as source,closing(sqlite3.connect(target)) as dest:source.backup(dest)
