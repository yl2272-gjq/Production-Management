"""Public Chinese errors with private diagnostic logs for HTTP and CLI boundaries."""
import logging
import os
from logging.handlers import RotatingFileHandler
import sqlite3
import re
from zipfile import BadZipFile
from openpyxl.utils.exceptions import InvalidFileException


def safe_diagnostic(value):
    """Bounded backup diagnostics; never echo credential-bearing suffixes."""
    text=str(value).replace('\r',' ').replace('\n',' ')
    text=re.sub(r'(?i)([a-z][a-z0-9+.-]*://)[^/\s]*@',r'\1[已隐藏]@',text)
    text=re.sub(r'(?i)\bBearer\s+\S+','Bearer [已隐藏]',text)
    text=re.sub(r'(?i)(?:token|password|passwd|secret|authorization|api[_-]?key|username|account|账号|密码|令牌)[\x22\x27]?\s*[=:：].*','凭据=[已隐藏]',text)
    return text[:2000]


class V2BusinessError(ValueError):
    """Structured new lifecycle boundary; legacy error fields remain compatible."""
    def __init__(self,code,message,details=None):
        super().__init__(message)
        self.code=code
        self.details=details or {}


def classify_error(exc):
    logger=logging.getLogger(__name__)
    if not logger.handlers:
        try:
            from runtime_config import get_config
            cfg=get_config()
            if cfg:
                directory=os.path.join(cfg['data_dir'],'logs');os.makedirs(directory,exist_ok=True)
                handler=RotatingFileHandler(os.path.join(directory,'errors.log'),maxBytes=1024*1024,backupCount=3,encoding='utf-8')
                handler.setFormatter(logging.Formatter('%(asctime)s %(levelname)s %(message)s'))
                logger.addHandler(handler);logger.setLevel(logging.ERROR);logger.propagate=False
        except OSError:
            # A log-directory failure must not disconnect the original request.
            pass
    logger.error('本地操作异常：%s',type(exc).__name__,exc_info=True)
    if isinstance(exc,V2BusinessError):
        return 400,dict(code=exc.code,message=str(exc),details=exc.details,
                        error=str(exc),error_code=exc.code,retryable=False)
    path=getattr(exc,'filename',None) or str(exc)
    if isinstance(exc,FileNotFoundError):
        return 400,dict(error='文件不存在，请重新选择：'+path,error_code='file_missing',retryable=False)
    if isinstance(exc,PermissionError):
        return 403,dict(error='没有文件访问权限，请核查：'+path,error_code='permission_denied',retryable=False)
    if isinstance(exc,FileExistsError):
        return 409,dict(error='目标文件已存在，请重新预览并确认覆盖',error_code='file_exists',retryable=False)
    if isinstance(exc,(BadZipFile,InvalidFileException)):
        return 400,dict(error='所选文件不是有效的xlsx或文件已损坏，请重新选择',error_code='invalid_excel',retryable=False)
    if isinstance(exc,sqlite3.Error):
        locked=isinstance(exc,sqlite3.OperationalError) and any(k in str(exc).lower() for k in ('locked','busy'))
        return 503,dict(error='登记库正被占用，请关闭其他写入程序后重试' if locked else '本地登记库读写失败，请保留数据并核查本地日志后重试',error_code='database_busy' if locked else 'database_failure',retryable=True)
    if isinstance(exc,MemoryError):
        return 503,dict(error='本地内存资源不足，请关闭其他程序后重试',error_code='memory_failure',retryable=True)
    if isinstance(exc,OSError):
        return 503,dict(error='本地文件读写失败，请核查磁盘空间与存储状态后重试',error_code='storage_failure',retryable=True)
    if isinstance(exc,(ValueError,TypeError,KeyError)):
        return 400,dict(error=str(exc),error_code='invalid_input',retryable=False)
    return 500,dict(error='操作失败，请保留输入并核查本地日志后重试',error_code='internal_error',retryable=False)
