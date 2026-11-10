from backend.protocol_time import parse_time
"""Conservative, module-local cleanup of complete immutable exchange versions."""
import hashlib
import json
import os
import re
from datetime import datetime,timezone
from pathlib import Path
from backend.exchange_v1 import _safe_file

_NAME=re.compile(r'^[1-9][0-9]*-[0-9a-f-]{36}\.manifest\.json$')

def _hash(path):
    h=hashlib.sha256()
    with open(path,'rb') as f:
        for block in iter(lambda:f.read(1024*1024),b''):h.update(block)
    return h.hexdigest()

def _pointer(root,pointer):
    raw=Path(_safe_file(root,pointer)).read_bytes();body=json.loads(raw)
    names=body.get('packages') or [body['manifest']]
    if not names or len(set(names))!=len(names):raise ValueError('清理指针不完整')
    return raw,names


def _retire(root,pointer,initial,group,intent,protected,apply,result):
    """Durable intent permits retry only for files verified before first deletion."""
    _,current=_pointer(root,pointer)
    if group['pid'] in protected or set(group['manifests'])&set(current):
        result['protected'].append(group['pid']);return
    if _pointer(root,pointer)[0]!=initial:raise ValueError('清理期间指针已切换，停止清理')
    for entry in group['entries']:
        p=Path(_safe_file(root,entry['path']))
        if p.exists() and (p.is_symlink() or p.stat().st_size!=entry['size'] or _hash(p)!=entry['sha256']):raise ValueError('待重试清理文件变化，保留版本')
    result['candidates'].append(group['pid'])
    if not apply:return
    try:
        if not intent.exists():
            with intent.open('x',encoding='utf8') as f:json.dump(group,f);f.flush();os.fsync(f.fileno())
        for entry in group['entries']:
            if _pointer(root,pointer)[0]!=initial:raise ValueError('清理期间指针已切换，停止清理')
            p=_safe_file(root,entry['path'])
            if os.path.exists(p):os.remove(p)
        os.remove(str(intent));result['deleted'].append(group['pid'])
    except OSError as exc:result['errors'].append(str(exc))

def rotate_versions(root,pointer,*,keep=20,grace_hours=24,protected=(),now=None,apply=False):
    if type(keep) is not int or keep<1 or grace_hours<24:raise ValueError('轮换至少保留1版与24小时宽限')
    result=dict(version_count=0,candidates=[],deleted=[],errors=[],protected=[])
    try:
        initial,current=_pointer(root,pointer);groups={}
        directories={str(Path(n).parent).replace('\\','/') for n in current}
        protected=set(protected);pending=set()
        parent=Path(_safe_file(root,pointer)).parent
        for intent in parent.glob('.retention-*.json'):
            if intent.is_symlink():raise ValueError('清理意图不能是链接')
            group=json.loads(intent.read_text(encoding='utf8'));pid=group['pid']
            if intent.name!='.retention-'+pid+'.json' or not re.fullmatch('[0-9a-f-]{36}',pid):raise ValueError('清理意图身份无效')
            manifests=group['manifests']
            if len(manifests)!=len(directories) or {str(Path(n).parent).replace('\\','/') for n in manifests}!=directories:raise ValueError('清理意图目录范围无效')
            allowed=set(manifests)
            for name in manifests:
                if Path(name).name!=str(group['generation'])+'-'+pid+'.manifest.json':raise ValueError('清理意图版本范围无效')
                allowed.update((name[:-len('.manifest.json')]+'.json',name[:-len('.manifest.json')]+'.db'))
            if len(group['entries'])!=2*len(manifests) or len({e['path'] for e in group['entries']})!=len(group['entries']) or any(e['path'] not in allowed for e in group['entries']):raise ValueError('清理意图文件范围无效')
            pending.add(pid);_retire(root,pointer,initial,group,intent,protected,apply,result)
        for directory in directories:
            folder=Path(_safe_file(root,directory))
            for path in folder.iterdir():
                if not _NAME.fullmatch(path.name) or path.is_symlink() or not path.is_file():continue
                rel=directory+'/'+path.name;manifest=json.loads(path.read_bytes())
                pid=manifest['publication_id'];generation=manifest['generation']
                if pid in pending:continue
                if path.name!=str(generation)+'-'+pid+'.manifest.json':continue
                at=parse_time(manifest['published_at'])
                if at.tzinfo is None:raise ValueError('历史版本无时区')
                files=[]
                for entry in manifest['files']:
                    name=entry['path'];f=Path(_safe_file(root,name))
                    stem=rel[:-len('.manifest.json')]
                    if name not in (stem+'.json',stem+'.db') or f.is_symlink() or not f.is_file():raise ValueError('历史文件超出版本范围')
                    if f.stat().st_size!=entry['size'] or _hash(f)!=entry['sha256']:raise ValueError('历史版本校验失败')
                    files.append(name)
                if len(files)!=1:raise ValueError('历史版本文件清单无效')
                group=groups.setdefault(pid,dict(pid=pid,generation=generation,at=at,manifests=[],files=[],entries=[]))
                if group['generation']!=generation or group['at']!=at:raise ValueError('历史版本混合')
                group['manifests'].append(rel);group['files'].extend(files)
                group['entries'].extend(dict(path=name,size=Path(_safe_file(root,name)).stat().st_size,sha256=_hash(_safe_file(root,name))) for name in files+[rel])
        complete=[g for g in groups.values() if len(g['manifests'])==len(directories)]
        complete.sort(key=lambda g:g['generation'],reverse=True);result['version_count']=len(complete)
        instant=now or datetime.now(timezone.utc)
        for g in complete[keep:]:
            if g['pid'] in protected or set(g['manifests'])&set(current) or (instant-g['at']).total_seconds()<grace_hours*3600:
                result['protected'].append(g['pid']);continue
            intent=parent/('.retention-'+g['pid']+'.json')
            _retire(root,pointer,initial,{k:v for k,v in g.items() if k not in ('at','files')},intent,protected,apply,result)
    except (OSError,ValueError,KeyError,TypeError) as exc:result['errors'].append(str(exc))
    return result


def rotate_backup_files(directory,pattern,*,keep,validate,protected=(),grace_hours=24,apply=False):
    """A caller-supplied single category; never traverses directories or sidecars."""
    result=dict(candidates=[],deleted=[],errors=[])
    if type(keep) is not int or keep<1 or grace_hours<0:raise ValueError('备份轮换参数无效')
    root=Path(directory).resolve();protected={str(Path(p).resolve()) for p in protected};valid=[]
    try:
        for p in root.iterdir():
            if re.fullmatch(pattern,p.name) and p.is_file() and not p.is_symlink() and p.resolve().parent==root and validate(str(p)):valid.append(p)
        valid.sort(key=lambda p:(p.stat().st_mtime,p.name),reverse=True)
        for p in valid[keep:]:
            if str(p.resolve()) in protected or datetime.now(timezone.utc).timestamp()-p.stat().st_mtime<grace_hours*3600:continue
            result['candidates'].append(p.name)
            if apply:
                try:os.remove(str(p));result['deleted'].append(p.name)
                except OSError as exc:result['errors'].append(str(exc))
    except (OSError,ValueError) as exc:result['errors'].append(str(exc))
    return result
