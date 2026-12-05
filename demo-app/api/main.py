"""Demo FastAPI application for Project Sentinel."""

import hmac
import logging
import os
import random
import threading
import time
import traceback

from fastapi import FastAPI, Header, HTTPException
from fastapi.responses import JSONResponse, Response
from prometheus_client import CONTENT_TYPE_LATEST, Counter, Histogram, generate_latest
import psycopg2
from starlette.requests import Request

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)
logger = logging.getLogger("demo_api")

app = FastAPI(title="Sentinel Demo API")

REQUEST_COUNT = Counter(
    "http_requests_total",
    "Total HTTP requests",
    ["method", "path", "status"],
)
ERROR_COUNT = Counter(
    "http_errors_total",
    "Total HTTP 5xx errors",
    ["method", "path"],
)
REQUEST_LATENCY = Histogram(
    "http_request_duration_seconds",
    "HTTP request latency in seconds",
    ["method", "path"],
)

_cpu_fault_lock = threading.Lock()
_cpu_fault_running = False


def get_api_version() -> str:
    """Return the active API version tag from environment variables."""
    return (os.environ.get("API_TAG") or os.environ.get("API_VERSION") or "v1").strip()


def is_v2() -> bool:
    """Return True when the API is configured as version v2."""
    return get_api_version().lower() == "v2"


def get_db_conn():
    """Open and return a short-lived PostgreSQL connection."""
    dsn = os.environ.get(
        "DATABASE_URL",
        "postgresql://postgres:postgres@postgres:5432/sentinel",
    )
    return psycopg2.connect(dsn, connect_timeout=3)


def check_db() -> None:
    """Verify PostgreSQL connectivity by executing a lightweight query."""
    conn = get_db_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT 1")
            cur.fetchone()
    finally:
        conn.close()


def run_work_query() -> int:
    """Execute the primary /work database query or simulate a v2 failure."""
    if is_v2() and random.random() < 0.5:
        raise RuntimeError("Simulated v2 failure during database work")
    conn = get_db_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT 1")
            row = cur.fetchone()
            return int(row[0])
    finally:
        conn.close()


def process_report_batch() -> None:
    """Process queued analytics report batches in the background."""
    last_log = 0.0
    acc = 1
    while True:
        for i in range(1, 5000):
            acc = (acc * i + 7) % 1000003
        now = time.monotonic()
        if now - last_log >= 1.0:
            logger.warning("report batch still processing node=process_report_batch acc=%d", acc)
            last_log = now


def verify_internal_token(token: str | None) -> None:
    """Validate the internal Sentinel token for protected fault endpoints."""
    expected = os.environ.get("SENTINEL_TOKEN", "")
    if not expected or not token or not hmac.compare_digest(token, expected):
        raise HTTPException(status_code=403, detail="Forbidden")


@app.middleware("http")
async def record_metrics(request: Request, call_next):
    """Record request count, error count, and latency histogram for HTTP requests."""
    if request.url.path == "/metrics":
        return await call_next(request)
    start = time.perf_counter()
    status_code = 500
    try:
        response = await call_next(request)
        status_code = response.status_code
        return response
    finally:
        elapsed = time.perf_counter() - start
        route = request.scope.get("route")
        path = getattr(route, "path", None) or "unmatched"
        REQUEST_COUNT.labels(
            method=request.method,
            path=path,
            status=str(status_code),
        ).inc()
        REQUEST_LATENCY.labels(method=request.method, path=path).observe(elapsed)
        if status_code >= 500:
            ERROR_COUNT.labels(method=request.method, path=path).inc()


@app.get("/health")
def health():
    """Return service health after checking the PostgreSQL database."""
    try:
        check_db()
        return {"status": "ok", "version": get_api_version()}
    except Exception:
        logger.error("Health check failed:\n%s", traceback.format_exc())
        return JSONResponse(status_code=503, content={"status": "unhealthy"})


@app.get("/work")
def work():
    """Handle a work request by querying PostgreSQL."""
    try:
        value = run_work_query()
        return {"status": "ok", "result": value, "version": get_api_version()}
    except Exception:
        logger.error("Work request failed:\n%s", traceback.format_exc())
        return JSONResponse(status_code=500, content={"detail": "internal server error"})


@app.get("/metrics")
def metrics():
    """Expose Prometheus metrics in the standard text exposition format."""
    return Response(content=generate_latest(), media_type=CONTENT_TYPE_LATEST)


@app.post("/fault/cpu")
def fault_cpu(x_sentinel_token: str | None = Header(default=None)):
    """Start a background report batch worker when authorized by the internal token."""
    global _cpu_fault_running
    verify_internal_token(x_sentinel_token)
    with _cpu_fault_lock:
        if not _cpu_fault_running:
            _cpu_fault_running = True
            threading.Thread(target=process_report_batch, daemon=True).start()
    return {"status": "cpu_fault_started", "node": "process_report_batch"}
