import time
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse
from sqlalchemy.exc import TimeoutError as PoolTimeoutError

from app import auth
from app.logging_config import setup_logging
from app.routers import admin, events, ops

logger = setup_logging()
app = FastAPI(title="CouponRush")
app.include_router(auth.router)
app.include_router(events.router)
app.include_router(admin.router)
app.include_router(ops.ops)
app.include_router(ops.coupons)

INDEX_HTML = Path(__file__).parent / "static" / "index.html"


@app.middleware("http")
async def log_requests(request: Request, call_next):
    started = time.perf_counter()
    status = 500
    error = None
    try:
        response = await call_next(request)
        status = response.status_code
        return response
    except Exception as exc:
        error = type(exc).__name__
        raise
    finally:
        fields = {
            "method": request.method,
            "path": request.url.path,
            "status": status,
            "duration_ms": round((time.perf_counter() - started) * 1000, 2),
        }
        if error:
            fields["error"] = error
        logger.info("request", extra={"fields": fields})


@app.exception_handler(PoolTimeoutError)
async def pool_exhausted(request: Request, exc: PoolTimeoutError):
    logger.error("db pool exhausted", extra={"fields": {"path": request.url.path}})
    return JSONResponse({"detail": "DB_POOL_EXHAUSTED"}, status_code=503)


@app.get("/health")
def health():
    return {"status": "ok"}


@app.get("/", include_in_schema=False)
def index():
    return FileResponse(INDEX_HTML)
