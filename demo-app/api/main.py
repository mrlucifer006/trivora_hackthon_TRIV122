"""Demo FastAPI application for Project Sentinel."""

import hmac
import logging
import os
import random
import threading
import time
import traceback

from fastapi import FastAPI, Header, HTTPException
from fastapi.responses import HTMLResponse, JSONResponse, Response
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

"""ERROR COUNT"""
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
_error_fault_on = False  # in-memory: a container restart clears it
_db_fault_lock = threading.Lock()
_db_fault_running = False  # set while the runaway rollup queries run inside postgres
_crash_fault_lock = threading.Lock()
_crash_fault_running = False
_oom_fault_lock = threading.Lock()
_oom_fault_running = False
_leaked_report_cache: list[bytearray] = []
_unready_fault_lock = threading.Lock()
_unready_fault_on = False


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
    if _error_fault_on and random.random() < 0.5:
        raise RuntimeError("Injected error fault during database work")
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


def run_analytics_rollup() -> None:
    """Run the analytics rollup aggregation inside PostgreSQL until the database connection is lost."""
    global _db_fault_running
    try:
        conn = get_db_conn()
        conn.autocommit = True
        with conn.cursor() as cur:
            while True:
                logger.warning("analytics rollup query running in postgres node=run_analytics_rollup")
                cur.execute("SELECT sum(i) FROM generate_series(1, 200000000) AS s(i)")
    except Exception:
        # A postgres restart kills the backend; the rollup stops instead of reconnecting.
        logger.warning("analytics rollup stopped: database connection lost node=run_analytics_rollup")
    finally:
        with _db_fault_lock:
            _db_fault_running = False


def crash_process_delayed() -> None:
    """Sleep briefly so the HTTP response flushes, then terminate the process."""
    time.sleep(0.5)
    os._exit(1)


def leak_report_cache() -> None:
    """Simulate a cache leak by appending 16 MiB chunks to memory without bound."""
    chunk_size = 16 * 1024 * 1024
    while True:
        buf = bytearray(chunk_size)
        for offset in range(0, chunk_size, 4096):
            buf[offset] = 1
        _leaked_report_cache.append(buf)
        time.sleep(0.2)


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
    if _unready_fault_on:
        logger.error("readiness fault active")
        return JSONResponse(status_code=503, content={"status": "unhealthy"})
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


@app.post("/fault/errors")
def fault_errors(x_sentinel_token: str | None = Header(default=None)):
    """Make half of /work requests fail when authorized by the internal token."""
    global _error_fault_on
    verify_internal_token(x_sentinel_token)
    _error_fault_on = True
    return {"status": "error_fault_started", "node": "run_work_query"}


@app.post("/fault/multi")
def fault_multi(x_sentinel_token: str | None = Header(default=None)):
    """Fail two code nodes at once: CPU burn in process_report_batch and errors in run_work_query."""
    global _cpu_fault_running, _error_fault_on
    verify_internal_token(x_sentinel_token)
    _error_fault_on = True
    with _cpu_fault_lock:
        if not _cpu_fault_running:
            _cpu_fault_running = True
            threading.Thread(target=process_report_batch, daemon=True).start()
    return {"status": "multi_node_fault_started", "nodes": ["process_report_batch", "run_work_query"]}


@app.post("/fault/db")
def fault_db(x_sentinel_token: str | None = Header(default=None)):
    """Pin postgres CPU with runaway rollup queries; the fix (restart postgres) is high risk and needs approval."""
    global _db_fault_running
    verify_internal_token(x_sentinel_token)
    with _db_fault_lock:
        if not _db_fault_running:
            _db_fault_running = True
            for _ in range(2):
                threading.Thread(target=run_analytics_rollup, daemon=True).start()
    return {"status": "db_fault_started", "node": "run_analytics_rollup", "service": "postgres"}


@app.post("/fault/crash")
def fault_crash(x_sentinel_token: str | None = Header(default=None)):
    """Log an error and terminate the process shortly after responding when authorized."""
    global _crash_fault_running
    verify_internal_token(x_sentinel_token)
    with _crash_fault_lock:
        if not _crash_fault_running:
            _crash_fault_running = True
            logger.error("simulated crash in process_report_batch")
            threading.Thread(target=crash_process_delayed, daemon=True).start()
    return {"status": "crash_fault_started", "node": "process_report_batch"}


@app.post("/fault/oom")
def fault_oom(x_sentinel_token: str | None = Header(default=None)):
    """Simulate a cache leak in leak_report_cache when authorized by the internal token."""
    global _oom_fault_running
    verify_internal_token(x_sentinel_token)
    with _oom_fault_lock:
        if not _oom_fault_running:
            _oom_fault_running = True
            logger.error("starting memory leak in leak_report_cache node=leak_report_cache")
            threading.Thread(target=leak_report_cache, daemon=True).start()
    return {"status": "oom_fault_started", "node": "leak_report_cache"}


@app.post("/fault/unready")
def fault_unready(x_sentinel_token: str | None = Header(default=None)):
    """Mark the service unready so /health returns 503 while /work keeps serving."""
    global _unready_fault_on
    verify_internal_token(x_sentinel_token)
    with _unready_fault_lock:
        if not _unready_fault_on:
            _unready_fault_on = True
            logger.error("readiness fault active")
    return {"status": "unready_fault_started", "node": "health"}


FAULT_PAGE = """<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><title>Demo API - Fault Injection</title>
<style>
body{font:15px system-ui,sans-serif;background:#0f172a;color:#e2e8f0;max-width:560px;margin:40px auto;padding:0 16px}
input,button{font:inherit;padding:8px 12px;border-radius:6px;border:1px solid #475569;background:#1e293b;color:inherit}
input{width:100%;box-sizing:border-box}button{cursor:pointer;margin:6px 6px 0 0}button:hover{border-color:#94a3b8}
.danger{border-color:#ef4444}pre{background:#1e293b;padding:10px;border-radius:6px;white-space:pre-wrap;min-height:1.5em}
</style></head><body>
<h1>Fault injection</h1>
<p>Version: <b id="ver">?</b></p>
<label for="tok">Sentinel token</label>
<input id="tok" type="password" autocomplete="off">
<h2>Traffic</h2>
<p>Sentinel needs steady traffic to learn a baseline and spot errors. Leave it running for about a minute before you inject a fault.</p>
<button id="load">Start traffic</button> <span id="stats"></span>
<h2>Faults</h2>
<button class="danger" onclick="inject('/fault/cpu')">F1: CPU burn</button>
<button class="danger" onclick="inject('/fault/errors')">F2: 50% errors on /work</button>
<p>Restarting the api container clears both faults. A real bad v2 deploy (fixed by rollback) still needs <code>scripts/demo.sh F2</code>.</p>
<h2>Advanced faults</h2>
<button class="danger" onclick="inject('/fault/multi')">F3: Multi-node failure</button>
<p>CPU burn in <code>process_report_batch</code> and errors in <code>run_work_query</code> at the same time: two red nodes on the AST map, one restart fixes both.</p>
<button class="danger" onclick="inject('/fault/db')">F4: Database runaway query (needs approval)</button>
<p>Two runaway rollup queries pin postgres CPU. Restarting postgres is a high-risk action, so Sentinel asks you to <b>Approve</b> or <b>Reject</b> it on the dashboard.</p>
<h2>Cluster faults</h2>
<button class="danger" onclick="inject('/fault/crash')">F5: Crash the process</button>
<p>Logs an error and exits with code 1 so Kubernetes restarts the pod.</p>
<button class="danger" onclick="inject('/fault/oom')">F6: Memory leak (OOMKilled)</button>
<p>Allocates 16 MiB chunks every 0.2 s until the container exceeds its memory limit.</p>
<button class="danger" onclick="inject('/fault/unready')">F7: Fail readiness</button>
<p>Makes /health return 503 so the pod becomes NotReady while /work keeps serving.</p>
<pre id="out" role="status"></pre>
<script>
const out = document.getElementById("out");
const tok = document.getElementById("tok");
tok.value = sessionStorage.getItem("sentinelToken") || "";
tok.oninput = () => sessionStorage.setItem("sentinelToken", tok.value);
fetch("/health").then(r => r.json()).then(j => document.getElementById("ver").textContent = j.version || "?").catch(() => {});
async function inject(path) {
  try {
    const r = await fetch(path, {method: "POST", headers: {"X-Sentinel-Token": tok.value}});
    out.textContent = r.status + " " + await r.text();
  } catch (e) { out.textContent = "Request failed: " + e; }
}
let timer = null, ok = 0, err = 0;
document.getElementById("load").onclick = (ev) => {
  if (timer) { clearInterval(timer); timer = null; ev.target.textContent = "Start traffic"; return; }
  ev.target.textContent = "Stop traffic";
  timer = setInterval(() => fetch("/work").then(r => r.ok ? ok++ : err++).catch(() => err++)
    .finally(() => document.getElementById("stats").textContent = ok + " ok / " + err + " errors"), 200);
};
</script></body></html>"""


@app.get("/fault", response_class=HTMLResponse)
def fault_page():
    """Serve a simple page for manually triggering demo faults."""
    return FAULT_PAGE
