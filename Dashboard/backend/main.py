"""
机加车间排产看板 — FastAPI 入口
兼容 Python 3.8 / 3.14
"""

import os
from typing import Optional

from fastapi import FastAPI, Request
from backend.access_boundary import AccessBoundary, can_manage
from fastapi.responses import FileResponse, HTMLResponse
import re
from fastapi.staticfiles import StaticFiles
from backend.runtime_config import get_config as get_runtime_config

# ── 路径推导 ──────────────────────────────────────────────
PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_RUNTIME = get_runtime_config() if 'CNC_CONFIG' in os.environ else None
DATA_DIR = _RUNTIME['data_dir'] if _RUNTIME else os.path.join(PROJECT_ROOT, "data")
DB_PATH = os.path.join(DATA_DIR, "scheduler.db")

# ── 应用实例 ──────────────────────────────────────────────
app = FastAPI(title="生产进度看板")

# ── CORS ──────────────────────────────────────────────────
app.add_middleware(AccessBoundary,mode='dashboard')

# ── 静态文件 ──────────────────────────────────────────────
_frontend_dir = os.path.join(PROJECT_ROOT, "frontend")
app.mount("/css", StaticFiles(directory=os.path.join(_frontend_dir, "css")), name="css")
app.mount("/js", StaticFiles(directory=os.path.join(_frontend_dir, "js")), name="js")


# ── 路由 ──────────────────────────────────────────────────
def display_page(filename,request):
    path=os.path.join(_frontend_dir,filename)
    if can_manage(request.scope):return FileResponse(path)
    with open(path,encoding='utf-8') as f:body=f.read()
    body=body.replace('<body ', '<body data-read-only="true" ',1)
    if filename=='index.html':
        body=re.sub(r'<button id="refreshSources".*?</button>','<span>只读展示 · 配置与采集请在本机操作</span>',body,flags=re.S)
        body=re.sub(r'<details class="settings">.*?</details>','',body,flags=re.S)
    else:
        body=re.sub(r'<section class="settings" id="settingsPanel">.*?</section>','',body,flags=re.S)
    return HTMLResponse(body)

@app.get("/")
def root(request:Request):
    """返回看板页面"""
    return display_page('index.html',request)

@app.get('/legacy')
def legacy_page(request:Request):
    return display_page('legacy.html',request)


@app.get("/api/health")
def health():
    """健康检查"""
    return {"status": "ok", "environment": get_runtime_config()['env']}


# ── 注册子路由 ────────────────────────────────────────────
from backend.routers.config import router as config_router  # noqa: E402
from backend.routers.config import set_scheduler  # noqa: E402
from backend.routers.dashboard import router as dashboard_router  # noqa: E402
from backend.routers.report import router as report_router  # noqa: E402

app.include_router(config_router)
app.include_router(dashboard_router)
app.include_router(report_router)
from backend.routers.sources import router as sources_router
app.include_router(sources_router)

# Old scheduler hooks remain inert for callers from older local tooling.
_scheduler = None


def _setup_scheduler():
    return None


def _shutdown_scheduler():
    return None


# ── 启动事件 ──────────────────────────────────────────────
@app.on_event("startup")
def on_startup() -> None:
    """启动时打印关键路径，初始化调度器"""
    print(f"[看板] 项目根目录: {PROJECT_ROOT}")
    if _RUNTIME and _RUNTIME['env'] != 'production':
        app.title = '生产进度看板（测试环境）'
        print('测试环境：%s' % _RUNTIME['isolation_root'])
    print(f"[看板] 数据库路径: {DB_PATH}")
    if not os.path.isdir(DATA_DIR):
        os.makedirs(DATA_DIR, exist_ok=True)
        print(f"[看板] 已创建数据目录: {DATA_DIR}")
    from backend import auto_collect
    from backend.source_cache import default_cache
    config = get_runtime_config()
    if config.get('auto_collect_seconds', 0) > 0:
        auto_collect.start(default_cache, config['auto_collect_seconds'], config.get('full_verify_at', '03:00'))


@app.on_event("shutdown")
def on_shutdown() -> None:
    """关闭时清理调度器"""
    from backend import auto_collect
    auto_collect.stop()
    _shutdown_scheduler()

