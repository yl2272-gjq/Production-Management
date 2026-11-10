"""Module-local HTTP boundary and credential-free rotating access log."""
import ipaddress
import json
import logging
import os
from logging.handlers import RotatingFileHandler
from backend.runtime_config import get_config
from contextlib import contextmanager


@contextmanager
def suspend_access_log(directory):
    """Release only this module's log handles while its authority directory moves."""
    root=os.path.normcase(os.path.realpath(directory));handlers=[]
    for name,logger in list(logging.Logger.manager.loggerDict.items()):
        if not name.startswith('cnc.access.report.') or not isinstance(logger,logging.Logger):continue
        for handler in logger.handlers:
            if isinstance(handler,RotatingFileHandler) and os.path.commonpath([root,os.path.normcase(os.path.realpath(handler.baseFilename))])==root:
                handlers.append(handler)
    handlers=sorted(set(handlers),key=lambda h:h.baseFilename)
    try:
        for handler in handlers:
            handler.acquire()
            if handler.stream:
                handler.flush();handler.stream.close();handler.stream=None
        yield
    finally:
        for handler in reversed(handlers):
            try:os.makedirs(os.path.dirname(handler.baseFilename),exist_ok=True)
            finally:handler.release()

def is_local(scope):
    try: return ipaddress.ip_address((scope.get('client') or ('',0))[0]).is_loopback
    except ValueError: return False

def can_manage(scope):
    headers=dict(scope.get('headers',[]))
    host=headers.get(b'host',b'').decode('latin-1').lower()
    port=(scope.get('server') or ('',get_config()['port']))[1]
    allowed=['127.0.0.1:'+str(port),'localhost:'+str(port)]
    if port==80: allowed+=['127.0.0.1','localhost']
    return is_local(scope) and host in allowed

class AccessBoundary:
    def __init__(self,app,mode):
        self.app=app;self.mode=mode;self.logger=None
        # Uvicorn's raw access record contains URL credentials.
        logging.getLogger('uvicorn.access').disabled=True

    def log(self,scope,status):
        if self.logger is None:
            cfg=get_config();directory=os.path.join(cfg['data_dir'],'logs')
            os.makedirs(directory,exist_ok=True)
            logger=logging.getLogger('cnc.access.'+self.mode+'.'+directory)
            if not logger.handlers:
                handler=RotatingFileHandler(os.path.join(directory,'access.log'),maxBytes=1024*1024,backupCount=3,encoding='utf-8')
                handler.setFormatter(logging.Formatter('%(asctime)s %(message)s'))
                logger.addHandler(handler)
            logger.setLevel(logging.INFO);logger.propagate=False;self.logger=logger
        path=scope['path'].replace('\n','').replace('\r','')
        self.logger.info('%s %s %s',scope['method'],path,status)

    async def __call__(self,scope,receive,send):
        if scope['type']!='http':return await self.app(scope,receive,send)
        status=500
        async def tracked(message):
            nonlocal status
            if message['type']=='http.response.start':
                status=message['status']
                if self.mode == 'report':
                    message['headers'] = list(message.get('headers',[])) + [(b'cache-control',b'no-store')]
            await send(message)
        try:
            refusal=self.refusal(scope)
            if refusal:
                status,error=refusal
                body=json.dumps({'detail':error},ensure_ascii=False).encode('utf-8')
                await tracked({'type':'http.response.start','status':status,'headers':[(b'content-type',b'application/json; charset=utf-8'),(b'content-length',str(len(body)).encode())]})
                return await send({'type':'http.response.body','body':body})
            return await self.app(scope,receive,tracked)
        finally:self.log(scope,status)

    def refusal(self,scope):
        if self.mode=='report':
            from urllib.parse import parse_qs
            params = parse_qs(scope.get('query_string',b'').decode('latin-1'),keep_blank_values=True)
            if any(k.lower() in ('session_id','admin_pwd','pwd','token','password','old_pwd','new_pwd','new_password') for k in params):
                return 400,'旧页面凭据传输已停用，请刷新页面后重新登录'
            return None
        cfg=get_config();headers=dict(scope['headers'])
        host=headers.get(b'host',b'').decode('latin-1').lower()
        port=scope['server'][1];local=can_manage(scope)
        if not local:
            display=cfg.get('remote_readonly',False) and self.mode=='dashboard'
            allowed=[h.lower()+':'+str(port) for h in cfg.get('display_hosts',[])]
            if port==80:allowed+=cfg.get('display_hosts',[])
            if not display or host not in allowed:return 403,'仅允许本机管理或配置的只读展示地址'
        origin=headers.get(b'origin')
        if (origin is not None and origin.decode('latin-1').lower()!=scope['scheme']+'://'+host) or headers.get(b'sec-fetch-site')==b'cross-site':
            return 403,'仅允许同源访问'
        method=scope['method'];path=scope['path']
        if not local and (method not in ('GET','HEAD') or path.startswith('/api/config') or path.startswith('/api/report/config') or path.endswith('/backups')):
            return 403,'远程展示无管理权限'
        if method=='OPTIONS':return 405,'不支持跨源预检'
        if method in ('POST','PUT','PATCH','DELETE'):
            content_type=headers.get(b'content-type',b'').split(b';',1)[0].strip().lower()
            if (method in ('PUT','PATCH') or headers.get(b'content-length',b'0')!=b'0' or content_type) and content_type!=b'application/json':
                return 415,'有正文的写请求必须使用application/json'
        return None

