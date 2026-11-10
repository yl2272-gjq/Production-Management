# -*- coding: utf-8 -*-
"""CardParser 本地网页界面后端：静态文件 + JSON API + 后台解析任务。

零外部依赖（标准库 http.server）；单用户，绑定 127.0.0.1。
用法：python web/server.py [--port 8766] [--no-browser]
"""
import argparse
import json
import logging
import sqlite3
from logging.handlers import RotatingFileHandler
import os
import sys
import threading
import uuid
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

if __package__ in (None, ""):  # 直跑 `python web/server.py`：把仓库根加入 sys.path
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from db import latest_backup
from pipeline import run_pipeline, write_outputs
from runtime_config import get_config, require_access_path, require_output_directory
from registry import Registry
from ledger import Ledger
from drafts import Drafts
from errors import classify_error
from uploads import Uploads, UploadError, attach_sources

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
STATIC = os.path.join(HERE, "static")

DEFAULT_CARD_DIR = r"E:\AIProjects\CNC\工艺流程卡"
LIVE_DB = r"E:\AIProjects\CNC\PlanningPanel\data\scheduler.db"
BACKUP_DIR = r"E:\AIProjects\CNC\PlanningPanel\排产数据备份"
DEFAULT_OUT_DIR = os.path.join(ROOT, "output")
DEFAULT_PORT = 8766
CONFIG = get_config()
if CONFIG:
    DEFAULT_CARD_DIR = CONFIG['card_dir']
    LIVE_DB = os.path.join(CONFIG['data_dir'], 'scheduler.db')
    BACKUP_DIR = CONFIG['backup_dir']
    DEFAULT_OUT_DIR = CONFIG['output_dir']
    DEFAULT_PORT = CONFIG['port']

_parser = run_pipeline      # 可注入（测试用 fake）
_tasks = {}                 # task_id -> {phase, progress, done, error, data}（只保留最近一次）
_registry = None
_registry_lock = threading.Lock()
_parse_lock = threading.RLock()


def local_registry():
    global _registry
    with _registry_lock:
        if _registry is None:
            _registry = Registry()
        return _registry


def set_parser(fn):
    """注入解析函数（测试用）：fn(card_paths, db_path, progress=None) -> result。"""
    global _parser
    _parser = fn


def reset_tasks():
    """清空任务状态（测试用）。"""
    _tasks.clear()


def resource_failure(exc):
    return classify_error(exc)[1]


def defaults():
    """表单默认值：卡片目录/排产库三选项/输出目录。"""
    try:
        backup = latest_backup(BACKUP_DIR) or ""
    except OSError:
        backup = None  # 备份目录缺失：交前端提示，不崩溃
    return {"card_dir": DEFAULT_CARD_DIR,
            "db_mode": "none",
            "latest_backup": backup,
            "live_db": LIVE_DB,
            "out_dir": DEFAULT_OUT_DIR,
            "environment": CONFIG['env'] if CONFIG else 'production',
            "upload_limits": Uploads.limits()}


def scan_dir(path):
    """目录浏览：子目录 + .xls/.pdf 文件（均排序）；路径无效返回 {"error": ...}。"""
    if CONFIG:
        try:
            require_access_path(path, CONFIG, 'read')
        except ValueError as e:
            return {'error': str(e)}
    try:
        entries = os.listdir(path)
    except OSError as e:
        return {"error": f"目录无法访问：{path}（{e}）"}
    subdirs = sorted(n for n in entries
                     if os.path.isdir(os.path.join(path, n)))
    files = sorted(n for n in entries
                   if n.lower().endswith((".xls", ".pdf"))
                   and os.path.isfile(os.path.join(path, n)))
    return {"subdirs": subdirs, "files": files}


def resolve_db(db_mode, db_path):
    """排产库三选项 -> 实际路径；无法解析返回 (None, error)。"""
    if db_mode == 'none':
        return None, None
    if db_mode == "latest":
        try:
            p = latest_backup(BACKUP_DIR)
        except OSError:
            return None, (f"找不到排产数据备份（{BACKUP_DIR} 目录不存在），"
                          "请改用 live 库或自定义路径")
        return (p, None) if p else (None, f"未找到排产库备份（{BACKUP_DIR}）")
    if db_mode == "live":
        return ((LIVE_DB, None) if os.path.exists(LIVE_DB)
                else (None, f"live 库不存在：{LIVE_DB}"))
    if not db_path:
        return None, "请填写自定义排产库路径"
    if CONFIG:
        try:
            require_access_path(db_path, CONFIG, 'read')
        except ValueError as e:
            return None, str(e)
    if not os.path.exists(db_path):
        return None, f"排产库不存在：{db_path}"
    if os.path.isdir(db_path):
        # 填的是文件夹：取其中最新 scheduler_*.db（与「最新备份」同语义）
        try:
            p = latest_backup(db_path)
        except OSError:
            return None, f"排产库目录无法访问：{db_path}"
        return (p, None) if p else (None,
                                    f"该目录内未找到排产库（scheduler_*.db）：{db_path}")
    return db_path, None


def validate_parse(cards, card_dir, db_mode, db_path, out_dir):
    """校验并组装解析入参；错误返回 (None, None, error)。"""
    if not cards:
        return None, None, "未选择流程卡"
    if not out_dir:
        return None, None, "输出目录不能为空"
    if CONFIG:
        try:
            require_access_path(card_dir, CONFIG, 'read')
            require_output_directory(out_dir, CONFIG)
        except ValueError as e:
            return None, None, str(e)
    if not os.path.isdir(card_dir):
        return None, None, f"卡片目录不存在：{card_dir}"
    if any(os.path.basename(c) != c for c in cards):
        return None, None, "卡文件名不能包含路径"
    missing = [c for c in cards
               if not os.path.isfile(os.path.join(card_dir, c))]
    if missing:
        return None, None, "卡文件不存在：" + "、".join(missing[:3])
    db, err = resolve_db(db_mode, db_path)
    if err:
        return None, None, err
    if not out_dir:
        return None, None, "输出目录不能为空"
    paths=[os.path.join(card_dir,c) for c in cards]
    try:
        for path in paths:require_access_path(path,CONFIG,'read')
        if db:require_access_path(db,CONFIG,'read')
    except ValueError as exc:return None,None,str(exc)
    return paths, db, None


def _run(task_id, card_paths, db, out_dir, registry=None, uploaded=None, uploads=None, upload_batch=None):
    def on_progress(phase, i, n):
        t = _tasks.get(task_id)
        if t is None:
            return
        t.update({"phase": phase, "progress": [i, n]})

    try:
        store = registry
        if _parser is run_pipeline:
            store = store or local_registry()
            original_sources=store.archive_inputs(card_paths,{i['path']:i['display_name'] for i in uploaded} if uploaded else None)
            if uploaded and {r['file']:r['sha256'] for r in original_sources}!={i['path']:i['sha256'] for i in uploaded}:
                raise UploadError('上传原件已变化，请重新选择')
            names = {r['procedure_code']:{'name':r['name']} for r in Ledger(store).search()}
            result = _parser(card_paths, db, progress=on_progress, ledger=names)
            result['original_sources']=original_sources
            if uploaded:
                from backup import hash_file
                if any(hash_file(i['path'])!=i['sha256'] for i in uploaded):raise UploadError('解析期间原件变化，请重新选择并解析')
                attach_sources(result,uploaded,store)
        else:
            result = _parser(card_paths, db, progress=on_progress)
        if _tasks.get(task_id) is None:
            return  # 已被新解析取代：不写输出、不更新内存
        if result.get('draft'):
            saved = Drafts(store or local_registry()).save_batch(result)
            result.update(saved)
        json_path, md_path = write_outputs(result, out_dir)
        result["outputs"] = {"json": json_path, "md": md_path}
        t = _tasks.get(task_id)
        if t is not None:
            t.update({"data": result})
    except Exception as e:
        t = _tasks.get(task_id)
        if t is not None:
            t.update({"error": resource_failure(e)['error'] if isinstance(e,(sqlite3.Error,MemoryError,OSError)) else str(e)})
    finally:
        if uploads and upload_batch:
            try: uploads.finish(upload_batch)
            except (OSError,UploadError):
                t=_tasks.get(task_id)
                if t is not None:t['warning']='解析已结束，临时上传清理未完成；请核查暂存目录权限。归档原件保留。'
        t=_tasks.get(task_id)
        if t is not None:t['done']=True


def parse_task(card_paths, db, out_dir, registry=None, uploaded=None, uploads=None, upload_batch=None):
    """后台启动解析，返回 task_id；每次解析清空旧任务，只保留最近一次（spec §5）。

    被取代的旧任务线程安静结束（状态已清空，更新跳过），不崩溃。
    """
    with _parse_lock:
        if any(not t['done'] for t in _tasks.values()):raise UploadError('正在解析，请等待当前批次完成',409)
        task_id = uuid.uuid4().hex[:8]
        _tasks.clear()
        _tasks[task_id] = {"phase": "提取二维码", "progress": [0, len(card_paths)],
                           "done": False, "error": None, "data": None}
        threading.Thread(target=_run, args=(task_id, card_paths, db, out_dir, registry,uploaded,uploads,upload_batch),
                         daemon=True).start()
    return task_id


def status(task_id):
    """任务状态；未知任务返回 {"error": "任务不存在"}。"""
    t = _tasks.get(task_id)
    if t is None:
        return {"error": "任务不存在"}
    return {"task": task_id, "phase": t["phase"],
            "progress": t["progress"], "done": t["done"],
            "error": t["error"],"warning":t.get('warning')}


def _log_dict(log):
    return {"actions": [dict(a) for a in log.actions],
            "yellows": [dict(y) for y in log.yellows]}


def result(task_id):
    """任务结果（JSON 可序列化）；未完成/不存在返回 {"error": ...}。"""
    t = _tasks.get(task_id)
    if t is None:
        return {"error": "任务不存在"}
    if not t["done"]:
        return {"error": "任务未完成"}
    if t["error"]:
        return {"error": t["error"]}
    d = t["data"]
    return {**{k:d[k] for k in ('batch_id','schema_version','draft','generated_at','cards','errors','counts',
                               'duplicates','conflicts','limit_exceeded') if k in d},
            "mapping": d["mapping"],
            "cleaning": {k: _log_dict(v) for k, v in d["cleaning_logs"].items()},
            "no_card_tasks": d["no_card_tasks"],
            "card_errors": d.get("card_errors", []),
            "outputs": d.get("outputs", {}),
            "db_path": d["db_path"]}


def make_handler(parser=None, registry=None):
    if parser is not None:
        set_parser(parser)
    uploads = Uploads(registry or local_registry())

    class Handler(BaseHTTPRequestHandler):
        def _boundary(self, write=False, upload=False):
            port=self.server.server_address[1]
            hosts=['127.0.0.1:%s'%port,'localhost:%s'%port]
            if port==80:hosts += ['127.0.0.1','localhost']
            host=self.headers.get('Host','').lower()
            if self.client_address[0] not in ('127.0.0.1','::1') or host not in hosts:
                self._json(403,{'error':'仅允许本机访问'});return False
            origin=self.headers.get('Origin')
            if (origin is not None and origin.lower()!='http://'+host) or self.headers.get('Sec-Fetch-Site')=='cross-site':
                self._json(403,{'error':'仅允许同源访问'});return False
            if upload:
                if self.headers.get('X-CNC-Upload')!='1':
                    self._json(403,{'error':'上传须从本机页面发起'});return False
                if self.headers.get('Content-Type','').lower()!='application/octet-stream':
                    self._json(415,{'error':'上传内容类型无效'});return False
            elif write and self.headers.get('Content-Type','').split(';',1)[0].strip().lower()!='application/json':
                self._json(415,{'error':'写请求必须使用application/json'});return False
            return True

        def do_OPTIONS(self):
            if self._boundary():self._json(405,{'error':'不支持跨源预检'})

        def _store(self):
            return registry or local_registry()

        def _business(self, fn):
            try:
                return self._json(200, fn())
            except Exception as exc:
                status,body=classify_error(exc)
                return self._json(status,body)

        def _json(self, code, obj):
            body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _read(self):
            try:
                n = int(self.headers.get("Content-Length") or 0)
                if n < 0 or n > 2 * 1024 * 1024: return None
                return json.loads(self.rfile.read(n) or b"{}")
            except ValueError:
                return None  # 非法 JSON：do_POST 回 400

        def _static(self, name):
            safe = os.path.basename(name)
            path = os.path.join(STATIC, safe)
            if not os.path.isfile(path):
                return self._json(404, {"error": "文件不存在"})
            ctype = {".html": "text/html; charset=utf-8",
                     ".js": "application/javascript; charset=utf-8",
                     ".css": "text/css; charset=utf-8"}.get(
                os.path.splitext(safe)[1].lower(), "application/octet-stream")
            with open(path, "rb") as f:
                body = f.read()
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if not self._boundary():return
            path = urlparse(self.path).path
            q = parse_qs(urlparse(self.path).query)
            if path == '/api/ledger':
                def rows():
                    ledger=Ledger(self._store())
                    # Snapshot and revision must be returned from one transaction.
                    with ledger.store.transaction() as con:
                        revision=Registry.revision(con)
                        data=[dict(json.loads(r['row_json']),revision=r['revision']) for r in con.execute('SELECT * FROM ledger ORDER BY code')]
                    query=q.get('query',[''])[0]
                    from exchange_v1 import normalize_key
                    query=normalize_key(query)
                    data=[r for r in data if not query or query in normalize_key(r['procedure_code']+r['name']+(r['unit_code'] or '')+r['note'])]
                    return {'rows':data,'ledger_revision':revision}
                return self._business(rows)
            if path == '/api/drafts':
                def batches():
                    limit=int(q.get('limit',['50'])[0]);offset=int(q.get('offset',['0'])[0])
                    drafts=Drafts(self._store());rows=drafts.list_batches(limit,offset)
                    return dict(batches=rows,total=drafts.count_batches(),limit=limit,offset=offset)
                return self._business(batches)
            if path == '/api/publication/status':
                from publication import Publisher
                return self._business(lambda:Publisher(self._store()).status())
            if path == '/api/publication/reception':
                from publication import Publisher
                return self._business(lambda:Publisher(self._store()).reception_status())
            if path == '/api/cards/revoke-preview':
                return self._business(lambda:self._store().preview_revoke(q.get('sfc',[''])[0]))
            if path in ('/api/drafts/get','/api/drafts/review'):
                batch_id=q.get('batch_id',[''])[0]
                drafts=Drafts(self._store())
                return self._business(lambda:drafts.get_batch(batch_id) if path.endswith('/get') else drafts.review_batch(batch_id))
            if path == "/":
                return self._static("index.html")
            if path.startswith("/static/"):
                return self._static(path[len("/static/"):])
            if path == "/api/defaults":
                return self._json(200, defaults())
            if path in ("/api/status", "/api/result"):
                q = parse_qs(urlparse(self.path).query)
                task = q.get("task", [""])[0]
                fn = status if path == "/api/status" else result
                return self._json(200, fn(task))
            return self._json(404, {"error": "未知接口"})

        def do_POST(self):
            path = urlparse(self.path).path
            if not self._boundary(write=True,upload=path=='/api/uploads/file'):
                if path=='/api/uploads/file':self._drain_upload()
                return
            if path=='/api/uploads/file':
                self.connection.settimeout(30)
                self.close_connection=True
                try:
                    if self.headers.get('Transfer-Encoding'):raise UploadError('不支持分块传输，请从页面重新上传')
                    lengths=self.headers.get_all('Content-Length') or []
                    if len(lengths)!=1:raise UploadError('上传长度无效')
                    try:length=int(lengths[0])
                    except ValueError:raise UploadError('上传长度无效')
                    q=parse_qs(urlparse(self.path).query)
                    handler=self
                    class CountingStream:
                        def read(self,size):
                            block=handler.rfile.read(size)
                            handler._upload_read=getattr(handler,'_upload_read',0)+len(block)
                            return block
                    data=uploads.receive(q.get('batch',[''])[0],q.get('name',[''])[0],length,CountingStream())
                    return self._json(200,data)
                except UploadError as exc:return self._json(exc.status,{'error':str(exc)})
                except OSError:return self._json(500,{'error':'上传未保存完成，请检查服务端可用空间并重新选择文件'})
                except Exception:return self._json(500,{'error':'上传校验失败，请核查原文件后重新选择'})
                finally:self._drain_upload()
            body = self._read()
            if not isinstance(body, dict):
                return self._json(400, {"error": "请求体不是合法 JSON"})
            if path.startswith('/api/uploads/'):
                try:
                    if path=='/api/uploads/create':return self._json(200,uploads.create(body.get('kind')))
                    if path=='/api/uploads/discard':return self._json(200,uploads.discard(body.get('batch')))
                    if path=='/api/uploads/ledger-preview':
                        with uploads.consume(body.get('batch'),'ledger') as files:
                            item=files[0];store=self._store()
                            archived=store.archive_inputs([item['path']],{item['path']:item['display_name']})[0]
                            if archived['sha256']!=item['sha256']:raise UploadError('上传原件已变化，请重选')
                            from registry import original_path
                            source=dict(display_name=item['display_name'],sha256=item['sha256'],size=item['size'],file=str(original_path(store.path,item['sha256'])))
                            data=Ledger(store).preview_ledger_import(item['path'],source)
                        uploads.finish(body['batch'])
                        return self._json(200,data)
                    if path=='/api/uploads/parse':
                        if body.get('cards') or body.get('card_dir'):raise UploadError('文件上传和目录输入不能混用')
                        out=body.get('out_dir') or DEFAULT_OUT_DIR
                        require_output_directory(out,self._store().config)
                        with uploads.consume(body.get('batch'),'cards',pending=True) as files:
                            task=parse_task([i['path'] for i in files],None,out,self._store(),files,uploads,body['batch'])
                        return self._json(200,{'task':task})
                    raise UploadError('未知上传接口')
                except UploadError as exc:return self._json(exc.status,{'error':str(exc)})
                except Exception as exc:return self._business(lambda:(_ for _ in ()).throw(exc))
            if path.startswith('/api/ledger/') or path.startswith('/api/drafts/') or path.startswith('/api/publication/') or path.startswith('/api/registry/') or path.startswith('/api/cards/'):
                def operation():
                    path_fields={'/api/ledger/preview':('path','read'),'/api/ledger/export':('path','write'),
                                 '/api/registry/backup':('target','write'),'/api/registry/restore':('package','read'),
                                 '/api/registry/restore-preview':('package','read'),'/api/registry/attach-original':('path','read'),
                                 '/api/registry/attach-original-preview':('path','read')}
                    if path in path_fields:
                        field,mode=path_fields[path];require_access_path(body[field],CONFIG,mode)
                    store=self._store(); ledger=Ledger(store); drafts=Drafts(store)
                    actor=body.get('actor','本机操作员')
                    if path=='/api/cards/revoke':
                        from publication import Publisher
                        result=store.revoke_card(body.get('sfc'),body.get('confirmation_sfc'),body.get('reason'),body.get('actor'),body.get('expected_revision'))
                        try:published=Publisher(store).publish_catalog()
                        except Exception as exc:published=dict(shared_state='failed',error=str(exc))
                        result.update(publication=published,shared_state=published['shared_state'])
                        result['message']='源卡撤销本地已保存、共享已发布；请各模块手动刷新并核查处理清单' if published['shared_state']=='published' else '源卡撤销本地已保存、共享未更新；可重试发布：'+published.get('error','待发布')
                        return result
                    if path=='/api/ledger/preview': return ledger.preview_ledger_import(body['path'])
                    if path=='/api/ledger/apply': return ledger.apply_ledger_import(body['preview_id'],body.get('overwrite_codes',[]),actor)
                    if path=='/api/ledger/export': return ledger.export_ledger(body['path'],body.get('overwrite') is True,body.get('expected_sha256'))
                    if path=='/api/ledger/save': return ledger.upsert(body['procedure_code'],body['name'],body.get('unit_code'),body.get('note',''),actor,body['expected_ledger_revision'])
                    if path=='/api/drafts/assign': return drafts.assign_draft_ops(body['batch_id'],body['card_op_ids'],body['unit_code'],body.get('scope','ledger_and_selected'),actor,body['expected_ledger_revision'])
                    if path=='/api/drafts/recheck': return drafts.recheck_batch(body['batch_id'],actor,body['expected_ledger_revision'])
                    if path=='/api/drafts/isolate': return drafts.isolate_errors(body['batch_id'],actor)
                    if path=='/api/drafts/discard': return drafts.discard_batch(body['batch_id'],actor)
                    if path=='/api/drafts/confirm': return store.confirm_batch(body['batch_id'],actor)
                    if path=='/api/publication/publish':
                        from publication import Publisher
                        return Publisher(store).publish_catalog()
                    if path in ('/api/publication/takeover-preview','/api/publication/takeover'):
                        from publication import Publisher
                        service=Publisher(store);hashes=body.get('original_hashes',{})
                        options=dict(unknown_sfcs=body.get('unknown_sfcs',[]))
                        if not path.endswith('-preview'):options.update(reason=body.get('reason'),acknowledged=body.get('acknowledged',False))
                        if 'original_files' in body:
                            files=body['original_files']
                            if not isinstance(files,list):raise ValueError('找回原件路径清单格式错误')
                            for f in files:require_access_path(f,CONFIG,'read')
                            options['original_files']=files
                        return service.preview_takeover(hashes,**options) if path.endswith('-preview') else service.confirm_takeover(body.get('token'),hashes,body.get('actor'),**options)
                    if path in ('/api/registry/backup','/api/registry/restore','/api/registry/restore-preview','/api/registry/attach-original','/api/registry/attach-original-preview'):
                        from backup import RegistryBackup
                        service=RegistryBackup(store)
                        if path.endswith('/attach-original-preview'):return service.preview_attach_original(body.get('sfc'),body['path'])
                        if path.endswith('/attach-original'):return service.attach_original(body.get('sfc'),body['path'],body.get('actor'),expected_token=body.get('token'))
                        if path.endswith('/backup'):return service.backup_registry(body['target'])
                        if path.endswith('-preview'):return service.preview_restore(body['package'])
                        if not isinstance(body.get('token'),str) or not body['token']:raise ValueError('请先预览并确认恢复范围')
                        return service.restore_registry(body['package'],expected_token=body['token'],actor=actor)
                    raise ValueError('未知接口')
                return self._business(operation)
            if path == "/api/scan":
                return self._json(200, scan_dir(body.get("path", "")))
            if path == "/api/parse":
                card_paths, db, err = validate_parse(
                    body.get("cards", []), body.get("card_dir", ""),
                    body.get("db_mode", "none"), body.get("db_path", ""),
                    body.get("out_dir", ""))
                if err:
                    return self._json(400, {"error": err})
                try:task=parse_task(card_paths, db, body["out_dir"], registry)
                except UploadError as exc:return self._json(exc.status,{'error':str(exc)})
                return self._json(200, {"task":task})
            if path == "/api/open_dir":
                p = body.get("path", "")
                try:
                    try:require_access_path(p,CONFIG,'write')
                    except ValueError:require_access_path(p,CONFIG,'read')
                except ValueError as exc:return self._json(400,{'error':str(exc)})
                if not os.path.isdir(p):
                    return self._json(400, {"error": f"目录不存在：{p}"})
                os.startfile(p)
                return self._json(200, {"ok": True})
            return self._json(404, {"error": "未知接口"})

        def _drain_upload(self):
            # Respond first, then discard a bounded unread body so Windows clients
            # can receive the rejection instead of a TCP reset. Never parse it.
            import time
            self.close_connection=True
            try:
                remaining=min(int(self.headers.get('Content-Length','0'))-getattr(self,'_upload_read',0),Uploads.MAX_FILE_BYTES)
                deadline=time.monotonic()+1
                self.wfile.flush();self.connection.settimeout(.2)
                while remaining>0 and time.monotonic()<deadline:
                    block=self.rfile.read1(min(65536,remaining))
                    if not block:break
                    remaining-=len(block)
            except (ValueError,OSError):pass

        def log_request(self, code='-', size='-'):
            # Never log raw request targets, query values, bodies or headers.
            logger=logging.getLogger('cardparser.access.'+CONFIG['data_dir'])
            if not logger.handlers:
                directory=os.path.join(CONFIG['data_dir'],'logs');os.makedirs(directory,exist_ok=True)
                handler=RotatingFileHandler(os.path.join(directory,'access.log'),maxBytes=1024*1024,backupCount=3,encoding='utf-8')
                handler.setFormatter(logging.Formatter('%(asctime)s %(message)s'));logger.addHandler(handler)
                logger.setLevel(logging.INFO);logger.propagate=False
            logger.info('%s %s %s',self.command,urlparse(self.path).path.replace('\n','').replace('\r',''),code)

        def log_message(self, *args):
            pass

    return Handler


def run(port=DEFAULT_PORT, open_browser=True, serve=True):
    """起服务器；serve=False 只建不跑（测试用），open_browser=False 不弹浏览器。"""
    host = CONFIG['host'] if CONFIG else '127.0.0.1'
    try:
        server = ThreadingHTTPServer((host, port), make_handler())
    except OSError as e:
        raise SystemExit('端口 %s:%s 已占用或不可用，请调整 CNC_CONFIG: %s' % (host, port, e))
    if open_browser:
        webbrowser.open(f"http://127.0.0.1:{port}")
    if serve:
        from backup import AutomaticBackup
        worker=AutomaticBackup(local_registry());worker.start()
        try:server.serve_forever()
        finally:worker.stop()
    return server


def main(argv=None):
    ap = argparse.ArgumentParser(description="CardParser 界面")
    ap.add_argument("--port", type=int, default=DEFAULT_PORT)
    ap.add_argument("--no-browser", action="store_true")
    args = ap.parse_args(argv)
    if CONFIG and CONFIG['env'] != 'production':
        print('测试环境：%s' % CONFIG['isolation_root'])
    print(f"CardParser 界面: http://127.0.0.1:{args.port} （Ctrl+C 退出）")
    run(args.port, open_browser=not args.no_browser)


if __name__ == "__main__":
    main()
