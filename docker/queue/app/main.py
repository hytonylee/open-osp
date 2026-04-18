import logging
import os
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field
from slowapi import Limiter, _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded
from slowapi.util import get_remote_address
from sqlalchemy import func, select
from sqlalchemy.orm import Session as SaSession
from starlette.middleware.sessions import SessionMiddleware

from app.audit import write_audit
from app.db import get_session, init_db
from app.models import QueueEntry
from app.oscar_client import probe_rest

BASE_DIR = Path(__file__).resolve().parent
TEMPLATES_DIR = BASE_DIR / "templates"
STATIC_DIR = BASE_DIR / "static"

limiter = Limiter(key_func=get_remote_address)


def get_staff_password() -> str:
    return os.environ.get("QUEUE_STAFF_PASSWORD", "").strip()


def staff_ok(request: Request) -> bool:
    return bool(request.session.get("staff_authenticated"))


def db_dep():
    with get_session() as session:
        yield session


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    log = logging.getLogger("uvicorn.error")
    if get_staff_password() and not os.environ.get("QUEUE_SESSION_SECRET", "").strip():
        log.warning(
            "QUEUE_SESSION_SECRET is not set; using an embedded default. Set a strong secret in production."
        )
    yield


app = FastAPI(
    title="OpenOSP Walk-In Queue",
    description="Digital check-in queue (EasyQueue-style) for clinics using OSCAR.",
    lifespan=lifespan,
)
app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)

secret = os.environ.get("QUEUE_SESSION_SECRET", "").strip()
if not secret:
    secret = "change-me-set-QUEUE_SESSION_SECRET"
app.add_middleware(
    SessionMiddleware,
    secret_key=secret,
    session_cookie="queue_staff_session",
    same_site="lax",
    https_only=os.environ.get("QUEUE_SESSION_HTTPS_ONLY", "").lower() in ("1", "true", "yes"),
)


@app.middleware("http")
async def url_prefix_middleware(request: Request, call_next):
    p = request.headers.get("x-forwarded-prefix", "").strip().rstrip("/")
    if not p:
        p = os.environ.get("QUEUE_URL_PREFIX", "").strip().rstrip("/")
    request.state.url_prefix = p
    return await call_next(request)


def _pfx(request: Request) -> str:
    return getattr(request.state, "url_prefix", "") or ""


def _url(request: Request, path: str) -> str:
    """Build absolute path including optional URL prefix (e.g. /queue)."""
    if not path.startswith("/"):
        path = "/" + path
    p = _pfx(request)
    return (p + path) if p else path


templates = Jinja2Templates(directory=str(TEMPLATES_DIR))


class CheckInBody(BaseModel):
    patient_name: str = Field(..., min_length=1, max_length=255)
    reason: str = Field("", max_length=500)


class StatusBody(BaseModel):
    entry_id: int
    status: str = Field(..., pattern="^(waiting|called|completed|noshow)$")


@app.get("/health")
async def health():
    return {"status": "ok", "service": "openosp-queue"}


@app.get("/api/oscar/status")
async def oscar_status():
    return await probe_rest()


@app.get("/", response_class=HTMLResponse)
async def patient_home(request: Request):
    clinic = os.environ.get("CLINIC_NAME", "Walk-In Clinic")
    return templates.TemplateResponse(
        "patient.html",
        {"request": request, "clinic_name": clinic, "url_prefix": _pfx(request)},
    )


@app.post("/api/check-in")
@limiter.limit("12/minute")
async def check_in(
    request: Request,
    body: CheckInBody,
    session: SaSession = Depends(db_dep),
):
    entry = QueueEntry(
        patient_name=body.patient_name.strip(),
        reason=body.reason.strip(),
        status="waiting",
    )
    session.add(entry)
    session.flush()
    eid = entry.id

    write_audit(
        session,
        action="check_in",
        detail=f"entry_id={eid}",
        remote_addr=request.client.host if request.client else "",
    )

    position = session.scalar(
        select(func.count())
        .select_from(QueueEntry)
        .where(QueueEntry.status == "waiting", QueueEntry.id <= eid)
    )
    return JSONResponse(
        {
            "ok": True,
            "entry_id": eid,
            "position": int(position or 1),
            "message": "You are checked in.",
        }
    )


@app.get("/staff/login", response_class=HTMLResponse)
async def staff_login_page(request: Request):
    if not get_staff_password():
        return templates.TemplateResponse(
            "staff_disabled.html",
            {
                "request": request,
                "reason": "QUEUE_STAFF_PASSWORD is not set in the environment.",
                "url_prefix": _pfx(request),
            },
        )
    err = request.query_params.get("error")
    return templates.TemplateResponse(
        "staff_login.html",
        {"request": request, "error": err, "url_prefix": _pfx(request)},
    )


@app.post("/staff/login")
async def staff_login(request: Request):
    pwd = get_staff_password()
    if not pwd:
        raise HTTPException(status_code=503, detail="Staff login disabled")
    form = await request.form()
    if form.get("password") != pwd:
        with get_session() as session:
            write_audit(
                session,
                action="staff_login_failed",
                detail="",
                remote_addr=request.client.host if request.client else "",
            )
        return RedirectResponse(_url(request, "/staff/login?error=1"), status_code=303)
    request.session["staff_authenticated"] = True
    with get_session() as session:
        write_audit(
            session,
            action="staff_login_ok",
            detail="",
            remote_addr=request.client.host if request.client else "",
        )
    return RedirectResponse(_url(request, "/staff"), status_code=303)


@app.get("/staff/logout")
async def staff_logout(request: Request):
    request.session.clear()
    return RedirectResponse(_url(request, "/staff/login"), status_code=303)


@app.get("/staff", response_class=HTMLResponse)
async def staff_dashboard(request: Request, session: SaSession = Depends(db_dep)):
    if not get_staff_password():
        raise HTTPException(status_code=503, detail="Staff disabled")
    if not staff_ok(request):
        return RedirectResponse(_url(request, "/staff/login"), status_code=303)
    rows = session.scalars(
        select(QueueEntry).order_by(QueueEntry.created_at.desc()).limit(200)
    ).all()
    return templates.TemplateResponse(
        "staff.html",
        {
            "request": request,
            "entries": rows,
            "clinic_name": os.environ.get("CLINIC_NAME", "Clinic"),
            "url_prefix": _pfx(request),
        },
    )


@app.post("/staff/api/status")
@limiter.limit("120/minute")
async def staff_set_status(
    request: Request,
    body: StatusBody,
    session: SaSession = Depends(db_dep),
):
    if not get_staff_password() or not staff_ok(request):
        raise HTTPException(status_code=401, detail="Unauthorized")
    row = session.get(QueueEntry, body.entry_id)
    if not row:
        raise HTTPException(status_code=404, detail="Not found")
    row.status = body.status
    write_audit(
        session,
        action="status_change",
        detail=f"entry_id={body.entry_id} status={body.status}",
        remote_addr=request.client.host if request.client else "",
    )
    return {"ok": True}


if STATIC_DIR.is_dir():
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")
