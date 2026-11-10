"""
FastAPI application entry point.
"""

import os
import logging

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from backend.access_boundary import AccessBoundary
from fastapi.responses import FileResponse

from backend.database import init_db
from backend.database import get_db_path
from backend.runtime_config import get_config
from backend.routers import tasks, workhours, backup, machines, restdays

# ── App factory ───────────────────────────────────────

app = FastAPI(title="机加车间排产工具", version="2.0.0")

# CORS — allow local dev
app.add_middleware(AccessBoundary,mode='planning')

# ── Routers (registered BEFORE static mounts) ─────────

app.include_router(tasks.router)
app.include_router(workhours.router)
app.include_router(backup.router)
app.include_router(machines.router)
app.include_router(restdays.router)

# ── Static assets (sub-paths so they don't shadow /api) ─

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FRONTEND_DIR = os.path.join(BASE_DIR, "frontend")
CSS_DIR = os.path.join(FRONTEND_DIR, "css")
JS_DIR = os.path.join(FRONTEND_DIR, "js")

if os.path.isdir(CSS_DIR):
    app.mount("/css", StaticFiles(directory=CSS_DIR), name="css")
if os.path.isdir(JS_DIR):
    app.mount("/js", StaticFiles(directory=JS_DIR), name="js")


# ── HTML page routes ──────────────────────────────────

@app.get("/")
async def index_page():
    return FileResponse(os.path.join(FRONTEND_DIR, "index.html"))


@app.get("/workhours.html")
async def workhours_page():
    return FileResponse(os.path.join(FRONTEND_DIR, "workhours.html"))


# ── Startup ───────────────────────────────────────────

scheduler = None
_authority_lease = None


@app.on_event("startup")
def on_startup():
    global _authority_lease
    from backend.maintenance import authority_lease
    lease=authority_lease()
    lease.__enter__()
    _authority_lease=lease
    try:
        _start_service()
    except BaseException:
        # Startup may have already launched the scheduler. Keep the lease if
        # stopping it fails; process exit is then the only safe release.
        on_shutdown()
        raise


def _start_service():
    global scheduler

    init_db()
    print(f"Database initialized at: {get_db_path()}")
    runtime = get_config()
    if runtime['env'] != 'production':
        app.title = '机加车间排产工具（测试环境）'
        print('测试环境：%s' % runtime['isolation_root'])

    # ── APScheduler for daily backup ──────────────────
    from apscheduler.schedulers.background import BackgroundScheduler
    from backend.services.backup_service import daily_backup, get_backup_dir

    scheduler = BackgroundScheduler()
    from backend.services.plan_publication import cleanup_versions
    scheduler.add_job(cleanup_versions,trigger='interval',seconds=30,id='version_retention',replace_existing=True,max_instances=1)
    scheduler.add_job(
        daily_backup,
        trigger="interval",
        hours=24,
        id="daily_backup",
        replace_existing=True,
    )
    scheduler.start()
    from backend.services import automatic_tasks
    automatic_tasks.start()
    from backend.services import plan_publication
    plan_publication.start()
    from backend.services import ledger_mirror
    ledger_mirror.start()
    from backend.services import jj_actuals
    jj_actuals.start()

    # Run backup immediately on startup (silently skip if backup_dir is empty)
    backup_dir = get_backup_dir()
    if backup_dir:
        try:
            daily_backup()
        except Exception:
            pass


@app.on_event("shutdown")
def on_shutdown():
    global scheduler, _authority_lease
    from backend.services import automatic_tasks
    from backend.services import plan_publication
    from backend.services import ledger_mirror
    from backend.services import jj_actuals
    logger = logging.getLogger(__name__)
    for name, stop in (('automatic_tasks', automatic_tasks.stop), ('plan_publication', plan_publication.stop), ('ledger_mirror', ledger_mirror.stop), ('jj_actuals', jj_actuals.stop)):
        try:
            stop()
        except Exception:
            logger.exception('Service shutdown failed: %s', name)
    try:
        if scheduler:
            scheduler.shutdown(wait=True)
    except Exception:
        logger.exception('Scheduler shutdown failed')
    finally:
        scheduler = None
        try:
            if _authority_lease:
                _authority_lease.__exit__(None, None, None)
        except Exception:
            logger.exception('Authority lease release failed')
        finally:
            _authority_lease = None


# ── Health check ──────────────────────────────────────

@app.get("/api/health")
def health():
    return {"status": "ok", "environment": get_config()['env']}
