"""Instance-owned, bounded upload staging. Client names never address files."""
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import threading
import time
import uuid
import zipfile

from backup import plain_backup_path, hash_file
from runtime_config import require_isolated_path


class UploadError(ValueError):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


class Uploads:
    MAX_FILE_BYTES = 64 * 1024 * 1024
    MAX_BATCH_BYTES = 256 * 1024 * 1024
    MAX_FILES = 256  # resource bound only; the parser still counts actual cards
    MAX_STAGED_BYTES = 512 * 1024 * 1024
    TTL = 24 * 60 * 60
    CARDS = ('.xls', '.pdf')
    LEDGER = ('.xlsx', '.xlsm', '.xltx', '.xltm')  # openpyxl's existing reader

    def __init__(self, store):
        self.store = store
        identity = hashlib.sha256((store.config['publisher_instance_id']+'\0'+os.path.realpath(store.path)).encode()).hexdigest()
        base = require_isolated_path(store.config['upload_dir'], store.config)
        self.identity=identity
        self.instance_root=plain_backup_path(Path(base)/'cardparser'/identity)
        self.root = plain_backup_path(self.instance_root/uuid.uuid4().hex)
        self.batches = {}
        self.finished = set()
        self.lock = threading.RLock()
        self.root.mkdir(parents=True)
        self._json_file(self.root/'session.json',dict(version=1,identity=identity,pid=os.getpid(),process_key=self.process_key(os.getpid())))

    @staticmethod
    def process_key(pid):
        """Read process identity. Unknown is conservative; never send a signal on Windows."""
        if os.name!='nt':
            try:return Path('/proc/%d/stat'%pid).read_text().split()[21]
            except (OSError,IndexError):return None
        import ctypes
        from ctypes import wintypes
        kernel=ctypes.WinDLL('kernel32',use_last_error=True)
        kernel.OpenProcess.argtypes=[wintypes.DWORD,wintypes.BOOL,wintypes.DWORD];kernel.OpenProcess.restype=wintypes.HANDLE
        kernel.CloseHandle.argtypes=[wintypes.HANDLE]
        kernel.GetProcessTimes.argtypes=[wintypes.HANDLE]+[ctypes.POINTER(wintypes.FILETIME)]*4
        handle=kernel.OpenProcess(0x1000,False,pid)
        if not handle:return 'absent' if ctypes.get_last_error()==87 else None
        try:
            creation,exit_,system,user=(wintypes.FILETIME() for _ in range(4))
            if not kernel.GetProcessTimes(handle,ctypes.byref(creation),ctypes.byref(exit_),ctypes.byref(system),ctypes.byref(user)):return None
            if exit_.dwHighDateTime or exit_.dwLowDateTime:return 'absent'
            return str((creation.dwHighDateTime<<32)|creation.dwLowDateTime)
        finally:kernel.CloseHandle(handle)

    @staticmethod
    def _json_file(path,value):
        temporary=plain_backup_path(str(path)+'.tmp')
        temporary.write_text(json.dumps(value,ensure_ascii=False),encoding='utf8')
        os.replace(temporary,plain_backup_path(path))

    def _manifest(self,batch,pending=None):
        value=self._get(batch)
        files=[dict(file_id=i['file_id'],ext=Path(i['path']).suffix,size=i['size'],sha256=i['sha256']) for i in value['files']]
        self._json_file(self.root/batch/'manifest.json',dict(version=1,files=files,pending=pending))

    def _referenced(self,paths):
        targets={os.path.normcase(os.path.abspath(p)) for p in paths}
        def referenced(node):
            if isinstance(node,dict):return any(referenced(v) for v in node.values())
            if isinstance(node,list):return any(referenced(v) for v in node)
            return isinstance(node,str) and os.path.normcase(node) in targets
        with self.store.transaction() as con:
            for table in ('batches','cards','previews'):
                column='body_json'
                for row in con.execute('SELECT '+column+' FROM '+table):
                    if referenced(json.loads(row[0])):return True
        return False

    def reap_abandoned(self):
        """Only manifests of this instance's proven-dead processes can be reclaimed."""
        for session in self.instance_root.iterdir():
            if session==self.root or not re.fullmatch('[a-f0-9]{32}',session.name):continue
            try:
                plain_backup_path(session)
                meta=json.loads((session/'session.json').read_text(encoding='utf8'))
                if meta.get('version')!=1 or meta.get('identity')!=self.identity or type(meta.get('pid')) is not int:continue
                key=self.process_key(meta['pid'])
                if key is None or not meta.get('process_key') or key==meta['process_key']:continue
                for directory in session.iterdir():
                    if not directory.is_dir() or not re.fullmatch('[a-f0-9]{32}',directory.name):continue
                    plain_backup_path(directory)
                    manifest=directory/'manifest.json'
                    if manifest.stat().st_size>128*1024:continue
                    info=json.loads(manifest.read_text(encoding='utf8'))
                    if info.get('version')!=1 or not isinstance(info.get('files'),list):continue
                    planned=[]
                    for item in info['files']:
                        if not re.fullmatch('[a-f0-9]{32}',item['file_id']) or item['ext'] not in self.CARDS+self.LEDGER:raise ValueError()
                        path=plain_backup_path(directory/(item['file_id']+item['ext']))
                        if path.exists() and (path.stat().st_size!=item['size'] or hash_file(path)!=item['sha256']):raise ValueError()
                        planned.append(path)
                    pending=info.get('pending')
                    if pending:
                        if not re.fullmatch('[a-f0-9]{32}',pending['file_id']) or pending['ext'] not in self.CARDS+self.LEDGER:raise ValueError()
                        planned.extend(plain_backup_path(directory/(pending['file_id']+pending['ext']+suffix)) for suffix in ('','.part'))
                    if self._referenced([str(p) for p in planned]):continue
                    # Unexpected entries are preserved, including unrecognized manifests.
                    known={p.name for p in planned}|{'manifest.json'}
                    if any(p.name not in known for p in directory.iterdir()):continue
                    for path in planned:path.unlink(missing_ok=True)
                    manifest.unlink();directory.rmdir()
                if set(p.name for p in session.iterdir())=={'session.json'}:
                    (session/'session.json').unlink();session.rmdir()
            except (OSError,ValueError,KeyError,TypeError):continue

    @classmethod
    def limits(cls):
        return dict(max_file_bytes=cls.MAX_FILE_BYTES, max_batch_bytes=cls.MAX_BATCH_BYTES,
                    max_ledger_bytes=cls.MAX_FILE_BYTES, max_files=cls.MAX_FILES,
                    cards_extensions=list(cls.CARDS), ledger_extensions=list(cls.LEDGER))

    def _get(self, batch):
        if not isinstance(batch, str) or not re.fullmatch('[a-f0-9]{32}', batch) or batch not in self.batches:
            raise UploadError('上传批次不存在或已过期，请重新选择文件')
        value = self.batches[batch]
        plain_backup_path(self.root/batch)
        return value

    def _remove(self, batch):
        value = self._get(batch)
        if self._referenced([i['path'] for i in value['files']]):
            raise UploadError('临时原件仍被本地记录引用，不能清理；请先核查来源',409)
        # Only delete identities this manager allocated; never scan originals/data.
        for item in value['files']:
            plain_backup_path(item['path']).unlink(missing_ok=True)
        directory = plain_backup_path(self.root/batch)
        (directory/'manifest.json').unlink(missing_ok=True)
        if directory.exists(): directory.rmdir()
        del self.batches[batch]
        self.finished.add(batch)
        if len(self.finished)>1024:self.finished.pop()

    def sweep(self):
        with self.lock:
            self.reap_abandoned()
            for batch, value in list(self.batches.items()):
                if value['state'] != 'busy' and time.time()-value['touched'] > self.TTL:
                    self._remove(batch)

    def create(self, kind):
        if kind not in ('cards', 'ledger'): raise UploadError('上传用途无效')
        with self.lock:
            self.sweep()
            if len(self.batches) >= 16: raise UploadError('待处理上传过多，请清空不用的文件后重试', 429)
            batch = uuid.uuid4().hex
            self.batches[batch] = dict(kind=kind, state='ready', files=[], touched=time.time())
            plain_backup_path(self.root/batch).mkdir(parents=True)
            self._manifest(batch)
            return dict(batch=batch, limits=self.limits())

    @staticmethod
    def name(value):
        if (not isinstance(value, str) or not value or len(value)>240 or value in ('.','..')
                or any(c in value for c in '/\\:') or any(ord(c)<32 or ord(c)==127 for c in value)):
            raise UploadError('文件名不能包含路径或控制字符，请选择原文件')
        return value

    @staticmethod
    def validate(path, ext, kind):
        """Check actual containers and open them with the existing format reader."""
        try:
            with open(path, 'rb') as stream: magic = stream.read(8)
            if kind == 'ledger':
                if magic[:4] != b'PK\x03\x04': raise ValueError()
                with zipfile.ZipFile(path) as z:
                    entries = z.infolist()
                    if len(entries)>10000 or sum(i.file_size for i in entries)>256*1024*1024:
                        raise UploadError('Excel展开内容超过256 MiB，请拆分文件')
                    if any(i.file_size>64*1024*1024 for i in entries):
                        raise UploadError('Excel单个内部对象过大，请拆分文件')
                    if z.testzip() is not None: raise ValueError()
                    from xml.etree.ElementTree import iterparse
                    from openpyxl.utils.cell import coordinate_from_string,column_index_from_string
                    for member in entries:
                        if member.filename.startswith('xl/worksheets/') and member.filename.endswith('.xml'):
                            cells=0;row_index=0;row_cells=0;column_index=0;stack=[]
                            with z.open(member) as xml:
                                for event,node in iterparse(xml,events=('start','end')):
                                    tag=node.tag.rsplit('}',1)[-1]
                                    if event=='start':
                                        stack.append(node)
                                        if tag=='row':
                                            row_index=int(node.get('r',row_index+1));row_cells=0;column_index=0
                                            if not 1<=row_index<=100000:raise UploadError('Excel实际行号超过100000行，请拆分文件')
                                        elif tag=='c':
                                            cells+=1;row_cells+=1;coordinate=node.get('r')
                                            if coordinate:
                                                column,row=coordinate_from_string(coordinate);column_index=column_index_from_string(column)
                                            else:row=row_index;column_index+=1
                                            if not 1<=row<=100000 or column_index>128 or row_cells>128:raise UploadError('Excel实际单元格超出100000行或128列，请拆分文件')
                                            if cells>5000000:raise UploadError('Excel实际单元格超过500万，请拆分文件')
                                    else:
                                        stack.pop();node.clear()
                                        if stack:stack[-1].remove(node)
                from openpyxl import load_workbook
                book=load_workbook(path, read_only=True, data_only=False)
                try:
                    # Force sheet XML reading, not merely container recognition.
                    for sheet in book:
                        if sheet.max_row is None or sheet.max_column is None:raise UploadError('Excel缺少工作表范围，请用原软件重新保存')
                        if sheet.max_row>100000 or sheet.max_column>128 or sheet.max_row*sheet.max_column>5000000:
                            raise UploadError('Excel工作表超过100000行、128列或500万单元格资源上限，请拆分文件')
                        sheet.reset_dimensions()
                        cells=0
                        for index,row in enumerate(sheet.iter_rows(),1):
                            cells+=len(row)
                            if index>100000 or len(row)>128 or cells>5000000:
                                raise UploadError('Excel实际范围超过工作表资源上限，请拆分文件')
                finally: book.close()
            elif ext == '.xls':
                if magic != b'\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1': raise ValueError()
                import olefile
                import xlrd
                with olefile.OleFileIO(path) as ole:
                    if not (ole.exists('Workbook') or ole.exists('Book')): raise ValueError()
                book=xlrd.open_workbook(path)
                try:
                    if not book.nsheets: raise ValueError()
                    from parser import is_card_sheet
                    if not any(is_card_sheet(s) for s in book.sheets()):
                        raise UploadError('Excel没有可识别的流程卡，请核查卡面工作表')
                finally: book.release_resources()
            else:
                if not magic.startswith(b'%PDF-'): raise ValueError()
                from qr_extract import _pymupdf
                with _pymupdf().open(stream=Path(path).read_bytes(),filetype='pdf') as doc:
                    if doc.needs_pass or not doc.page_count: raise ValueError()
                    for page in doc: page.get_text()
        except UploadError: raise
        except Exception:
            # Reader exceptions can contain cell values; never log their payload.
            raise UploadError('文件格式不符或文件损坏，请用原软件核查后重新选择') from None

    def receive(self, batch, name, length, stream):
        name=self.name(name);ext=Path(name).suffix.lower()
        if type(length) is not int or length<=0: raise UploadError(name+'：空文件或长度无效，请重新选择')
        if length>self.MAX_FILE_BYTES: raise UploadError(name+'：超过单文件64 MiB上限，请拆分文件',413)
        with self.lock:
            value=self._get(batch)
            if value['state']!='ready': raise UploadError('该批次正在处理或已处理，请重新选择',409)
            supported=self.CARDS if value['kind']=='cards' else self.LEDGER
            if ext not in supported: raise UploadError(name+'：不支持此格式，仅支持 '+', '.join(supported))
            limit=self.MAX_BATCH_BYTES if value['kind']=='cards' else self.MAX_FILE_BYTES
            used=sum(i['size'] for i in value['files'])
            if used+length>limit: raise UploadError(name+'：超过批量字节上限，请拆分文件',413)
            if len(value['files'])>=self.MAX_FILES: raise UploadError('输入文件过多，请分批选择',413)
            total=0
            # Count retained/dead/unknown stages too; restart cannot reset quota.
            for session in self.instance_root.iterdir():
                plain_backup_path(session)
                if not session.is_dir():continue
                for directory in session.iterdir():
                    plain_backup_path(directory)
                    if not directory.is_dir():continue
                    for p in directory.iterdir():
                        plain_backup_path(p)
                        if p.is_file():total+=p.stat().st_size
            if total+length>self.MAX_STAGED_BYTES: raise UploadError('暂存空间已达512 MiB，请清空不用的文件',413)
            file_id=uuid.uuid4().hex
            target=plain_backup_path(self.root/batch/(file_id+ext))
            partial=plain_backup_path(str(target)+'.part')
            value['touched']=time.time()
            self._manifest(batch,dict(file_id=file_id,ext=ext))
            try:
                digest=hashlib.sha256();remaining=length
                with partial.open('xb') as dst:
                    while remaining:
                        block=stream.read(min(64*1024,remaining))
                        if not block: raise UploadError(name+'：上传中断，请重新点击处理')
                        dst.write(block);digest.update(block);remaining-=len(block)
                    dst.flush();os.fsync(dst.fileno())
                checksum=digest.hexdigest()
                if any(i['sha256']==checksum for i in value['files']):
                    raise UploadError(name+'：完全相同文件已在清单中，请勿重复选择',409)
                if value['kind']=='ledger' and value['files']:
                    raise UploadError('一次只能导入一份台账，请移除原选择后重试')
                os.replace(partial,target)
                try: self.validate(target,ext,value['kind'])
                except UploadError as exc: raise UploadError(name+'：'+str(exc),exc.status) from None
                item=dict(file_id=file_id,display_name=name,size=length,sha256=checksum,path=str(target))
                value['files'].append(item)
                self._manifest(batch)
                return {k:v for k,v in item.items() if k!='path'}
            except (TimeoutError,ConnectionError,OSError) as exc:
                raise UploadError(name+'：上传未完成，请核查连接和暂存目录权限后重试') from None
            finally:
                partial.unlink(missing_ok=True)
                if not any(i['file_id']==file_id for i in value['files']):target.unlink(missing_ok=True)
                self._manifest(batch)

    @contextmanager
    def consume(self, batch, kind, pending=False):
        with self.lock:
            value=self._get(batch)
            if value['kind']!=kind: raise UploadError('台账和流程卡上传不能混用')
            if value['state']!='ready': raise UploadError('该批次正在处理或已处理，请勿重复提交',409)
            if not value['files']: raise UploadError('没有完整上传文件，请重新选择并上传')
            for item in value['files']:
                plain_backup_path(item['path'])
                if hash_file(item['path'])!=item['sha256']:raise UploadError('暂存文件已变化，请重新选择')
            value['state']='busy';value['touched']=time.time()
            files=[dict(i) for i in value['files']]
        try: yield files
        except BaseException:
            with self.lock:value['state']='ready'
            raise
        else:
            if not pending:
                with self.lock:value['state']='consumed'

    def finish(self,batch):
        with self.lock:
            value=self._get(batch)
            value['state']='consumed';self._remove(batch)

    def discard(self,batch):
        with self.lock:
            if isinstance(batch,str) and batch in self.finished:return dict(ok=True)
            value=self._get(batch)
            if value['state']=='busy':raise UploadError('正在处理，不能清空本批文件',409)
            self._remove(batch)
        return dict(ok=True)


def attach_sources(result, files, store):
    """Move every draft reference to immutable objects before staging is removed."""
    from registry import original_path
    refs={i['path']:dict(file=str(original_path(store.path,i['sha256'])),sha256=i['sha256'],
                        size=i['size'],display_name=i['display_name'],input_format=Path(i['path']).suffix)
          for i in files}
    def walk(node):
        if isinstance(node,dict):
            path=node.get('file')
            if isinstance(path,str) and path in refs:
                node['file']=refs[path]['file'];node['display_name']=refs[path]['display_name']
            for k,v in node.items():
                if k=='card_file':
                    for i in files:
                        if v==os.path.basename(i['path']):node[k]=i['display_name']
                else:walk(v)
        elif isinstance(node,list):
            for v in node:walk(v)
    walk(result)
    result['original_sources']=list(refs.values())
    # The parser log keys are source locations too; keep UI labels meaningful.
    logs=result.get('cleaning_logs',{})
    result['cleaning_logs']={next((i['display_name']+'（第%d份）'%(index+1)+k[len(i['path']):] for index,i in enumerate(files) if k.startswith(i['path']+'::')),k):v for k,v in logs.items()}
