"""
FastAPI 应用入口（扫码报工应用后端）。

启动（开发机）：uvicorn backend.main:app --host 0.0.0.0 --port 8767
"""

import os
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles

from backend.database import init_db
from backend.runtime_config import get_config
from backend.access_boundary import AccessBoundary
from backend.routers import admin_routes, auth_routes, scan_routes
from backend.services import sync as sync_service

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FRONTEND_DIR = os.path.join(BASE_DIR, "frontend")
_authority_lease = None


def start_background():
    from backend.services import publication, backup, task_catalog
    publication.start()
    backup.start_daily()
    from backend.services import automatic_tasks
    automatic_tasks.start()


def stop_background():
    from backend.services import publication, backup, task_catalog
    failures=[]
    from backend.services import automatic_tasks
    for stop in (automatic_tasks.stop,task_catalog.stop_collection,publication.stop,backup.stop_daily):
        try:stop()
        except BaseException as exc:failures.append(exc)
    if failures:raise failures[0]


def _stop_service():
    global _authority_lease
    stop_background()
    # A worker timeout must retain the lease until a successful retry or process
    # exit, even after the HTTP listener has stopped accepting requests.
    if _authority_lease:
        _authority_lease.__exit__(None,None,None)
        _authority_lease=None


@asynccontextmanager
async def lifespan(app):
    global _authority_lease
    from backend.maintenance import authority_lease
    lease=authority_lease();lease.__enter__();_authority_lease=lease
    try:
        runtime = get_config()
        if runtime['env'] != 'production':
            app.title = '扫码报工应用（测试环境）'
            print('测试环境：%s' % runtime['isolation_root'])
        init_db()
        start_background()
        yield
    finally:
        _stop_service()


app = FastAPI(title="扫码报工应用", version="1.0.0", lifespan=lifespan)

# CORS — 车间局域网工位浏览器访问
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)
app.add_middleware(AccessBoundary,mode='report')

# ── 路由注册 ───────────────────────────────────────

app.include_router(auth_routes.router)
app.include_router(scan_routes.router)
app.include_router(admin_routes.router)


@app.get("/api/health")
def health():
    return {"status": "ok", "environment": get_config()['env']}


# ── 前端静态页（挂根路径，html=True 让 / 直接出 index.html）──
# 必须注册在所有 /api 路由之后（含 /api/health），否则会拦截 API 请求。
if os.path.isdir(FRONTEND_DIR):
    app.mount("/", StaticFiles(directory=FRONTEND_DIR, html=True), name="frontend")
