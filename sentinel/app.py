"""FastAPI dashboard, API endpoints, and 5s self-healing loop for Project Sentinel."""

from __future__ import annotations

import asyncio
import hmac
from collections import defaultdict, deque
from contextlib import asynccontextmanager
from datetime import datetime, timezone
import json
import logging
import math
import os
from pathlib import Path
import queue
import re
import sqlite3
import textwrap
import threading
import time
from typing import Any, Callable

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from sentinel import adaption_client, astmap, db, detector, executor, governance, monitor, rca, verifier

logger = logging.getLogger("sentinel.app")

TEMPLATES_DIR = Path(__file__).with_name("templates")
DEFAULT_POLL_INTERVAL_S = 5.0
DEFAULT_DEPLOY_WAIT_S = 30.0
DEFAULT_VERIFY_READY_S = 30.0
DEFAULT_VERIFY_SETTLE_S = 15.0
OWN_ACTION_SUPPRESS_S = 30.0
METRIC_WINDOW_LEN = 24

_TERMINAL_STATES = frozenset({"RESOLVED", "ESCALATED"})
_EXECUTED_ACTION_STATUSES = ("APPROVED", "EXECUTED", "FAILED", "VERIFIED")
_FRAC_SEC_RE = re.compile(r"\.(\d{6})\d+")
_ERR_RATE_IN_TEXT_RE = re.compile(r"\berror_rate\s*=\s*(\d+(?:\.\d+)?)", re.IGNORECASE)


def _default_api_source_dir() -> str:
    env_dir = os.environ.get("API_SOURCE_DIR", "").strip()
    if env_dir:
        return env_dir
    local_dir = Path(__file__).resolve().parents[1] / "demo-app" / "api"
    if local_dir.exists():
        return str(local_dir)
    return "/workspace/demo-app/api"


def _fmt_ts(ts: Any) -> str:
    if ts is None:
        return "-"
    try:
        dt = datetime.fromtimestamp(float(ts), tz=timezone.utc)
        return dt.strftime("%H:%M:%S UTC")
    except (TypeError, ValueError, OSError):
        return "-"


def _fmt_num(val: Any, suffix: str = "", scale: float = 1.0, digits: int = 2) -> str:
    if val is None or isinstance(val, bool):
        return "-"
    try:
        num = float(val) * scale
        if not math.isfinite(num):
            return "-"
        return f"{num:.{digits}f}{suffix}"
    except (TypeError, ValueError, OverflowError):
        return "-"


def _finite_float(val: Any) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        num = float(val)
    except (TypeError, ValueError, OverflowError):
        return None
    return num if math.isfinite(num) else None


def _env_nonneg_float(name: str, default: float) -> float:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        val = float(raw)
    except ValueError:
        return default
    if not math.isfinite(val) or val < 0:
        return default
    return val


def _finite_int(val: Any) -> int | None:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, int):
        return val
    if isinstance(val, float):
        return int(val) if math.isfinite(val) else None
    if isinstance(val, str):
        s = val.strip()
        if not s:
            return None
        try:
            return int(s)
        except ValueError:
            pass
    num = _finite_float(val)
    if num is None or not num.is_integer():
        return None
    return int(num)


def _redact_value(val: Any) -> Any:
    if isinstance(val, str):
        return rca.redact(val)
    if isinstance(val, list):
        return [_redact_value(item) for item in val]
    if isinstance(val, tuple):
        return tuple(_redact_value(item) for item in val)
    if isinstance(val, dict):
        return {_redact_value(k): _redact_value(v) for k, v in val.items()}
    return val


def _format_provider_name(provider: Any) -> str:
    p = str(provider or "").strip()
    low = p.lower()
    if low == "adaption":
        return "Adaption"
    if low == "adaption-stack":
        return "Adaption Stack"
    if low == "adaption-chat":
        return "Adaption Chat"
    if low == "ollama":
        return "Ollama"
    if low == "rules":
        return "Rules"
    return p or "Unknown"


def _format_turn_meta(meta: Any) -> str | None:
    if not isinstance(meta, dict) or not meta:
        return None
    parts: list[str] = []
    provider = meta.get("provider")
    if provider:
        parts.append(_format_provider_name(provider))
    model = meta.get("model")
    if model:
        parts.append(str(model))
    tokens = meta.get("tokens")
    if tokens is not None:
        try:
            parts.append(f"{int(tokens)} tokens")
        except (TypeError, ValueError):
            pass
    latency_s = meta.get("latency_s")
    if latency_s is not None:
        try:
            parts.append(f"{float(latency_s):.1f} s")
        except (TypeError, ValueError):
            pass
    if meta.get("memory") is True:
        parts.append("memory on")
    if not parts:
        return None
    return "via " + " · ".join(parts)


def _normalize_kb_citations(raw_cites: Any) -> list[dict[str, str]]:
    if not isinstance(raw_cites, list):
        return []
    out: list[dict[str, str]] = []
    for item in raw_cites:
        if isinstance(item, str):
            text = rca.redact(item.strip())
            if text:
                out.append({"label": text, "snippet": ""})
        elif isinstance(item, dict):
            label = rca.redact(
                str(
                    item.get("filename")
                    or item.get("title")
                    or item.get("id")
                    or item.get("file_id")
                    or item.get("document_id")
                    or "Runbook"
                ).strip()
            )
            snippet = rca.redact(
                str(
                    item.get("snippet")
                    or item.get("text")
                    or item.get("quote")
                    or item.get("content")
                    or ""
                ).strip()
            )
            out.append({"label": label or "Runbook", "snippet": snippet})
    return out


def _container_image_tag(container: Any) -> str | None:
    attrs = getattr(container, "attrs", None) or {}
    cfg = attrs.get("Config") or {}
    image_name = cfg.get("Image")
    if image_name:
        return str(image_name)
    image = getattr(container, "image", None)
    tags = getattr(image, "tags", None) or []
    if tags:
        return str(tags[0])
    return None


def _parse_docker_ts(raw: Any) -> float | None:
    """Parse a Docker RFC3339Nano timestamp into a Unix float, or None."""
    if not raw:
        return None
    s = str(raw).strip()
    if s.startswith("0001-01-01"):
        return None
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    s = _FRAC_SEC_RE.sub(r".\1", s)
    try:
        return datetime.fromisoformat(s).timestamp()
    except ValueError:
        return None


def _evidence_has_error(item: Mapping[str, Any] | sqlite3.Row) -> bool:
    """Return True when an evidence item records an elevated error rate or 500/traceback error."""
    kind = str(item["kind"]).lower()
    content = str(item["content"]).lower()
    if kind in ("metric", "metric_window"):
        for match in _ERR_RATE_IN_TEXT_RE.findall(content):
            if float(match) >= 0.02:
                return True
    if kind == "log":
        if any(
            kw in content
            for kw in ("traceback", "runtimeerror", "simulated v2 failure", "status=500", " 500 ")
        ):
            return True
    return False


def _select_log_snippets(raw_logs: list[str], max_items: int) -> list[str]:
    """Select compact, redacted log snippets preserving tracebacks and node markers."""
    if max_items <= 0 or not raw_logs:
        return []

    blocks: list[str] = []
    i = 0
    n = len(raw_logs)
    while i < n:
        line = raw_logs[i]
        if "Traceback (most recent call last):" in line:
            tb_lines = [line]
            pod_prefix = line.partition("] ")[0] + "] " if line.startswith("[") and "] " in line else ""
            i += 1
            while i < n:
                if pod_prefix and raw_logs[i].startswith("[") and not raw_logs[i].startswith(pod_prefix):
                    break
                frame = raw_logs[i].removeprefix(pod_prefix)
                if not (frame.startswith((" ", "\t")) or "Error:" in frame or "Exception:" in frame):
                    break
                tb_lines.append(frame)
                if not frame.startswith((" ", "\t")):
                    i += 1
                    break
                i += 1
            blocks.append("\n".join(tb_lines))
        else:
            blocks.append(line)
            i += 1

    priority = [
        b
        for b in blocks
        if any(
            kw in b
            for kw in ("Traceback", "ERROR", "WARNING", "CRITICAL", "node=", "500", "Exception")
        )
    ]
    selected = priority[-max_items:] if priority else blocks[-max_items:]
    return [rca.redact(item) for item in selected]


class SentinelEngine:
    """Coordinates monitoring, detection, RCA debate, governance, execution, and verification."""

    def __init__(
        self,
        conn: sqlite3.Connection,
        *,
        prom_url: str | None = None,
        docker_client: Any = None,
        compose_file: str | None = None,
        api_source_dir: str | None = None,
        llm: Callable[..., str] | None = None,
        execute_fn: Callable[[str, str], str] | None = None,
        sample_fn: Callable[[], list[dict[str, Any]]] | None = None,
        logs_fn: Callable[[str, int], list[str]] | None = None,
        events_fn: Callable[[float], list[dict[str, Any]]] | None = None,
        deps_fn: Callable[[], dict[str, list[str]]] | None = None,
        images_fn: Callable[[], dict[str, str]] | None = None,
        replay_approved: bool = True,
        verify_sleep: Callable[[float], Any] = time.sleep,
        poll_interval_s: float = DEFAULT_POLL_INTERVAL_S,
        deploy_wait_s: float = DEFAULT_DEPLOY_WAIT_S,
        spawn_workers: bool = True,
        eval_adaption_path: str | Path | None = None,
    ) -> None:
        self.conn = conn
        self.prom_url = (
            prom_url if prom_url is not None else os.environ.get("PROM_URL", "http://prometheus:9090")
        )
        self.docker_client = docker_client
        self.compose_file = (
            compose_file if compose_file is not None else os.environ.get("COMPOSE_FILE")
        )
        self.api_source_dir = api_source_dir or _default_api_source_dir()
        self.llm = llm
        self._custom_execute = execute_fn
        self._custom_sample = sample_fn
        self._custom_logs = logs_fn
        self._custom_events = events_fn
        self._custom_deps = deps_fn
        self._custom_images = images_fn
        self._replay_approved = replay_approved
        self.verify_sleep = verify_sleep
        self.poll_interval_s = float(poll_interval_s)
        self.deploy_wait_s = float(deploy_wait_s)
        self.spawn_workers = spawn_workers

        try:
            self.deps: dict[str, list[str]] = self.deps_fn()
        except Exception as exc:
            logger.warning("Initial dependency fetch failed (%s)", type(exc).__name__)
            self.deps = {}
        self.detector = detector.Detector(self.conn, self.deps)
        self.ast_graph = astmap.build(self.api_source_dir)

        self.latest_samples: dict[str, dict[str, Any]] = {}
        self._metric_windows: dict[str, deque[tuple[float, dict[str, Any]]]] = defaultdict(
            lambda: deque(maxlen=METRIC_WINDOW_LEN)
        )
        self._image_history: dict[str, list[tuple[float, str]]] = defaultdict(list)
        self._recent_events: dict[str, deque[dict[str, Any]]] = defaultdict(
            lambda: deque(maxlen=20)
        )
        self._incident_logs: dict[int, list[str]] = {}
        self._suppressed_until: dict[str, float] = {}
        self._proposed_without_action: set[int] = set()
        self._last_diag_ev_id: dict[int, int] = {}
        self._diag_had_error: dict[int, bool] = {}
        self._autonomy_blocked_actions: set[int] = set()
        self._last_event_ts: float | None = None

        self._workers: dict[int, threading.Thread] = {}
        self._workers_lock = threading.Lock()
        self._stop_event = threading.Event()
        self._loop_thread: threading.Thread | None = None
        self._resumed_on_start = False
        self.eval_adaption_path = (
            Path(eval_adaption_path)
            if eval_adaption_path is not None
            else Path(os.environ.get("EVAL_ADAPTION_PATH", "/data/eval_adaption.json"))
        )
        self._remember_lock = threading.Lock()
        self._remember_queue: queue.Queue[int] = queue.Queue()
        self._remember_thread: threading.Thread | None = None
        self._remembered_incidents: set[int] = set()
        try:
            with governance._DB_LOCK:
                done_rows = db.query(
                    self.conn,
                    "SELECT id FROM incidents WHERE state IN ('RESOLVED', 'ESCALATED')",
                )
            self._remembered_incidents.update(int(r["id"]) for r in done_rows)
        except Exception:
            pass

    def sample_fn(self) -> list[dict[str, Any]]:
        try:
            if self._custom_sample is not None:
                return list(self._custom_sample())
            return monitor.sample(self.prom_url, self.docker_client)
        except Exception as exc:
            logger.warning("Sample fetch failed (%s)", type(exc).__name__)
            return []

    def logs_fn(self, service: str, tail: int = 100) -> list[str]:
        try:
            if self._custom_logs is not None:
                return list(self._custom_logs(service, tail))
            return monitor.logs(self.docker_client, service, tail=tail)
        except Exception as exc:
            logger.warning("Log fetch failed (%s)", type(exc).__name__)
            return []

    def events_fn(self, since: float) -> list[dict[str, Any]]:
        if self._custom_events is not None:
            return list(self._custom_events(since))
        return monitor.events(self.docker_client, since)

    def deps_fn(self) -> dict[str, list[str]]:
        if self._custom_deps is not None:
            return dict(self._custom_deps())
        return monitor.dependencies(self.docker_client)

    def suppress_events(self, service: str, duration: float = OWN_ACTION_SUPPRESS_S) -> None:
        """Ignore container events on `service` caused by Sentinel's own actions."""
        until = time.time() + max(0.0, float(duration))
        prev = self._suppressed_until.get(service, 0.0)
        if until > prev:
            self._suppressed_until[service] = until

    def _guarded_execute(self, action_type: str, target: str) -> str:
        self.suppress_events(target, OWN_ACTION_SUPPRESS_S)
        try:
            if self._custom_execute is not None:
                return str(self._custom_execute(action_type, target))
            return executor.execute(
                action_type,
                target,
                docker_client=self.docker_client,
                compose_file=self.compose_file,
            )
        finally:
            self.suppress_events(target, OWN_ACTION_SUPPRESS_S)

    def _current_images(self) -> list[tuple[str, str | None]]:
        if self._custom_images is not None:
            return list(self._custom_images().items())
        if self.docker_client is None:
            return []
        return [
            (monitor._service_name(c), _container_image_tag(c))
            for c in monitor._managed_containers(self.docker_client)
        ]

    def _update_image_history(self, ts: float) -> None:
        try:
            current = self._current_images()
        except Exception as exc:
            logger.warning("Image history fetch failed (%s)", type(exc).__name__)
            return
        for svc, tag in current:
            if not svc or not tag:
                continue
            hist = self._image_history[svc]
            if not hist or hist[-1][1] != tag:
                hist.append((ts, tag))
                if len(hist) > 10:
                    del hist[0]

    def _stored_baseline_p95(self, incident_id: int, service: str) -> float | None:
        with governance._DB_LOCK:
            inc_rows = db.query(
                self.conn,
                "SELECT service, baseline_p95 FROM incidents WHERE id = ?",
                (incident_id,),
            )
            if inc_rows and inc_rows[0]["service"] == service and inc_rows[0]["baseline_p95"] is not None:
                try:
                    return float(inc_rows[0]["baseline_p95"])
                except (TypeError, ValueError):
                    pass
            rows = db.query(
                self.conn,
                "SELECT baseline FROM alerts "
                "WHERE incident_id = ? AND service = ? AND metric = 'p95' AND baseline IS NOT NULL "
                "ORDER BY id DESC LIMIT 1",
                (incident_id, service),
            )
        if not rows:
            return None
        try:
            return float(rows[0]["baseline"])
        except (TypeError, ValueError):
            return None

    def _persist_incident_baselines(self) -> None:
        """Persist detector p95 baselines onto open incidents lacking baseline_p95."""
        with governance._DB_LOCK:
            rows = db.query(
                self.conn,
                "SELECT id, service FROM incidents "
                "WHERE state NOT IN ('RESOLVED', 'ESCALATED') AND baseline_p95 IS NULL",
            )
            for row in rows:
                base = self.detector.baseline_p95(str(row["service"]))
                if base is not None:
                    db.update(self.conn, "incidents", int(row["id"]), baseline_p95=base)

    def _should_wait_for_deploy(self, incident_id: int, opened_at: float, now: float) -> bool:
        """Defer diagnosis after a redeploy `die` event until error evidence arrives or ~20s pass."""
        if (now - opened_at) >= self.deploy_wait_s:
            return False
        with governance._DB_LOCK:
            rows = db.query(
                self.conn,
                "SELECT metric FROM alerts WHERE incident_id = ?",
                (incident_id,),
            )
        if not rows:
            return False
        metrics = {str(r["metric"]) for r in rows}
        return metrics == {"event:die"}

    def _build_evidence_pack(
        self,
        incident_id: int,
        service: str,
        now: float,
        *,
        refresh: bool = False,
    ) -> list[dict[str, Any]]:
        """Build and persist evidence rows (metrics, logs, events, image history, deps)."""
        with governance._DB_LOCK:
            existing = db.query(
                self.conn,
                "SELECT id, kind, content, ts FROM evidence WHERE incident_id = ? ORDER BY id ASC",
                (incident_id,),
            )

        existing_kinds = {str(r["kind"]) for r in existing}
        raw_logs = self.logs_fn(service, 50)
        if raw_logs:
            self._incident_logs[incident_id] = raw_logs

        has_pack = any(
            k in existing_kinds
            for k in ("metric_window", "pods", "image_history", "dependency_status", "log")
        )
        if refresh or not has_pack:
            new_items: list[tuple[str, str]] = []

            win = list(self._metric_windows.get(service, ()))
            if win:
                p95_vals = [s["p95"] for _, s in win if s.get("p95") is not None]
                err_vals = [s["error_rate"] for _, s in win if s.get("error_rate") is not None]
                cpu_vals = [s["cpu"] for _, s in win if s.get("cpu") is not None]
                latest = win[-1][1]
                base_p95 = self.detector.baseline_p95(service)
                if base_p95 is None:
                    base_p95 = self._stored_baseline_p95(incident_id, service)
                p95_part = (
                    f"p95={_fmt_num(latest.get('p95'))} (baseline={_fmt_num(base_p95)}, max={_fmt_num(max(p95_vals))})"
                    if p95_vals
                    else "p95=n/a"
                )
                err_part = (
                    f"error_rate={_fmt_num(latest.get('error_rate'), digits=3)} (max={_fmt_num(max(err_vals), digits=3)})"
                    if err_vals
                    else "err=n/a"
                )
                cpu_part = (
                    f"cpu={_fmt_num(latest.get('cpu'), '%')} (max={_fmt_num(max(cpu_vals), '%')})"
                    if cpu_vals
                    else "cpu=n/a"
                )
                metric_summary = (
                    f"{service} window(n={len(win)}): "
                    f"{p95_part}, {err_part}, {cpu_part}, "
                    f"state={latest.get('state')}, health={latest.get('health')}"
                )
            else:
                metric_summary = f"{service} window: no recent metric samples"
            new_items.append(("metric_window", metric_summary))

            sample = self.latest_samples.get(service) or {}
            pods = sample.get("pods")
            if pods is not None:
                if len(pods) > 6:
                    pods = sorted(pods, key=lambda p: (not p.get("ready"), (p.get("cpu") or 0) >= 90,
                                                       p.get("error_rate") or 0, p.get("cpu") or 0), reverse=True)
                pod_parts = [
                    f"{p.get('name')}(node={p.get('node')}{' (NotReady)' if p.get('node_ready') is False else ''}, "
                    f"ready={p.get('ready')}, restarts={p.get('restarts')}, "
                    f"cpu={_fmt_num(p.get('cpu'), '%')}, p95={_fmt_num(p.get('p95'))}, "
                    f"error_rate={_fmt_num(p.get('error_rate'), digits=3)})"
                    for p in pods[:6]
                ]
                replicas = sample.get("replicas")
                not_ready_nodes = sample.get("nodes_not_ready") or []
                not_ready_suffix = f" NotReady nodes: {', '.join(not_ready_nodes)}" if not_ready_nodes else ""
                new_items.append((
                    "pods",
                    f"{service} pods (ready {replicas}): " + ("; ".join(pod_parts) or "none") + not_ready_suffix,
                ))

            hist = self._image_history.get(service, [])
            if hist:
                tags_str = " -> ".join(f"{tag} ({_fmt_ts(t)})" for t, tag in hist)
                changed = " (image tag changed)" if len(hist) > 1 else ""
                img_summary = f"{service} image tag history: {tags_str}{changed}"
            else:
                img_summary = f"{service} image tag history: unavailable"
            new_items.append(("image_history", img_summary))

            dep_names = self.deps.get(service, [])
            if dep_names:
                parts = []
                for dep in dep_names:
                    ds = self.latest_samples.get(dep)
                    if ds:
                        parts.append(
                            f"{dep}(state={ds.get('state')}, health={ds.get('health')}, cpu={_fmt_num(ds.get('cpu'), '%')})"
                        )
                    else:
                        parts.append(f"{dep}(unknown)")
                dep_summary = f"{service} dependencies: {', '.join(parts)}"
            else:
                dep_summary = f"{service} dependencies: none"
            new_items.append(("dependency_status", dep_summary))

            recent_evs = list(self._recent_events.get(service, ()))
            if recent_evs and (refresh or "event" not in existing_kinds):
                source = "k8s" if any(e.get("pod") for e in recent_evs) else "docker"
                ev_str = "; ".join(
                    f"{e.get('pod', '')} {e['type']}@{_fmt_ts(e['ts'])}".strip() for e in recent_evs[-4:]
                )
                new_items.append((f"{source}_event", f"{service} {source} events: {ev_str}"))

            if refresh:
                remaining_slots = max(0, rca.MAX_EVIDENCE_ITEMS - len(new_items) - 2)
            else:
                remaining_slots = max(
                    0, rca.MAX_EVIDENCE_ITEMS - len(existing) - len(new_items)
                )
            for snippet in _select_log_snippets(raw_logs, remaining_slots):
                new_items.append(("log", snippet))

            with governance._DB_LOCK:
                for kind, content in new_items:
                    if not refresh and len(existing) >= rca.MAX_EVIDENCE_ITEMS:
                        break
                    db.insert(
                        self.conn,
                        "evidence",
                        incident_id=incident_id,
                        kind=kind,
                        content=rca.redact(content),
                        ts=now,
                    )
                    if not refresh:
                        existing = db.query(
                            self.conn,
                            "SELECT id, kind, content, ts FROM evidence WHERE incident_id = ? ORDER BY id ASC",
                            (incident_id,),
                        )

        with governance._DB_LOCK:
            rows = db.query(
                self.conn,
                "SELECT id, kind, content FROM evidence WHERE incident_id = ? ORDER BY id DESC LIMIT ?",
                (incident_id, rca.MAX_EVIDENCE_ITEMS),
            )
        rows.reverse()
        return [{"id": int(r["id"]), "kind": str(r["kind"]), "content": str(r["content"])} for r in rows]

    def _spawn_or_run(self, incident_id: int, fn: Callable[[], None], name: str) -> None:
        if not self.spawn_workers:
            fn()
            return
        with self._workers_lock:
            existing = self._workers.get(incident_id)
            if existing is not None and existing.is_alive():
                return
            thread = threading.Thread(target=fn, name=name, daemon=True)
            self._workers[incident_id] = thread
            thread.start()

    def wait_workers(self, timeout: float | None = 10.0, *, include_remember: bool = True) -> None:
        """Wait for active incident worker threads to finish (used in shutdown and tests)."""
        with self._workers_lock:
            threads = list(self._workers.values())
        for thread in threads:
            if thread.is_alive():
                thread.join(timeout=timeout)
        if include_remember:
            with self._remember_lock:
                rem_thread = self._remember_thread
            if rem_thread is not None and rem_thread.is_alive():
                rem_thread.join(timeout=timeout)

    def _build_outcome_summary(self, incident_id: int) -> str | None:
        with governance._DB_LOCK:
            inc_rows = db.query(
                self.conn,
                "SELECT id, service, state, mttr_s FROM incidents WHERE id = ?",
                (incident_id,),
            )
            if not inc_rows or inc_rows[0]["state"] not in _TERMINAL_STATES:
                return None
            inc = inc_rows[0]
            diag_rows = db.query(
                self.conn,
                "SELECT root_cause FROM diagnosis WHERE incident_id = ? ORDER BY id DESC LIMIT 1",
                (incident_id,),
            )
            act_rows = db.query(
                self.conn,
                "SELECT id, type, target, status FROM actions WHERE incident_id = ? ORDER BY id DESC LIMIT 1",
                (incident_id,),
            )
            ver_rows = []
            if act_rows:
                ver_rows = db.query(
                    self.conn,
                    "SELECT passed FROM verifications WHERE action_id = ? ORDER BY id DESC LIMIT 1",
                    (int(act_rows[0]["id"]),),
                )

        root_cause = str(diag_rows[0]["root_cause"]) if diag_rows else "unknown"
        if act_rows:
            a = act_rows[0]
            action_str = f"{a['type']}({a['target']})={a['status']}"
        else:
            action_str = "none"
        if ver_rows:
            verif_str = "passed" if ver_rows[0]["passed"] else "failed"
        else:
            verif_str = "none"
        mttr_str = f"{float(inc['mttr_s']):.1f}s" if inc["mttr_s"] is not None else "n/a"
        raw = (
            f"Incident #{inc['id']} ({inc['service']}) {inc['state']}: "
            f"root_cause={root_cause}; action={action_str}; "
            f"verification={verif_str}; MTTR={mttr_str}"
        )
        return rca.redact(raw)[:400]

    def _enqueue_remember_incidents(self, incident_ids: list[int]) -> None:
        if not incident_ids or self._stop_event.is_set():
            return
        with self._remember_lock:
            if self._stop_event.is_set():
                return
            for iid in incident_ids:
                self._remember_queue.put(int(iid))
            if self._remember_thread is None or not self._remember_thread.is_alive():
                thread = threading.Thread(
                    target=self._remember_worker_loop,
                    name="sentinel-remember",
                    daemon=True,
                )
                self._remember_thread = thread
                thread.start()

    def _process_remember_incident(self, incident_id: int) -> None:
        if self._stop_event.is_set():
            return
        with self._remember_lock:
            if self._stop_event.is_set() or incident_id in self._remembered_incidents:
                return
        summary = self._build_outcome_summary(incident_id)
        if not summary or self._stop_event.is_set():
            return
        with self._remember_lock:
            if self._stop_event.is_set() or incident_id in self._remembered_incidents:
                return
            self._remembered_incidents.add(incident_id)
        try:
            fn = getattr(rca, "remember_outcome", None)
            if callable(fn):
                fn(summary)
        except Exception as exc:
            logger.warning(
                "remember_outcome failed for incident %s (%s)",
                incident_id,
                type(exc).__name__,
            )

    def _remember_worker_loop(self) -> None:
        while True:
            with self._remember_lock:
                if self._stop_event.is_set():
                    return
                try:
                    iid = self._remember_queue.get_nowait()
                except queue.Empty:
                    self._remember_thread = None
                    return
            try:
                self._process_remember_incident(iid)
            finally:
                self._remember_queue.task_done()

    def _remember_terminal_incidents(self, incident_ids: list[int] | None = None) -> None:
        if incident_ids is not None:
            self._enqueue_remember_incidents(incident_ids)
            return
        try:
            with governance._DB_LOCK:
                rows = db.query(
                    self.conn,
                    "SELECT id FROM incidents WHERE state IN ('RESOLVED', 'ESCALATED')",
                )
        except Exception:
            return

        with self._remember_lock:
            to_remember = [
                int(r["id"]) for r in rows if int(r["id"]) not in self._remembered_incidents
            ]
        self._enqueue_remember_incidents(to_remember)

    def _verify_and_fallback_loop(self, incident_id: int, action_id: int) -> None:
        """Verify an EXECUTED action and propose next allowlisted action if verification fails."""
        try:
            while not self._stop_event.is_set():
                with governance._DB_LOCK:
                    act_rows = db.query(self.conn, "SELECT * FROM actions WHERE id = ?", (action_id,))
                if not act_rows or act_rows[0]["status"] != "EXECUTED":
                    return
                target = str(act_rows[0]["target"])
                baseline = self.detector.baseline_p95(target)
                if baseline is None:
                    baseline = self._stored_baseline_p95(incident_id, target)

                def get_sample(svc: str) -> dict[str, Any] | None:
                    for item in self.sample_fn():
                        if item.get("service") == svc:
                            self.latest_samples[svc] = item
                            return item
                    return None

                passed = verifier.verify(
                    self.conn,
                    action_id,
                    get_sample,
                    baseline,
                    sleep=self.verify_sleep,
                    readiness_timeout_s=_env_nonneg_float(
                        "SENTINEL_VERIFY_READY_S", DEFAULT_VERIFY_READY_S
                    ),
                    settle_s=_env_nonneg_float(
                        "SENTINEL_VERIFY_SETTLE_S", DEFAULT_VERIFY_SETTLE_S
                    ),
                )
                if passed:
                    return

                with governance._DB_LOCK:
                    inc_rows = db.query(
                        self.conn, "SELECT state FROM incidents WHERE id = ?", (incident_id,)
                    )
                if not inc_rows or inc_rows[0]["state"] in _TERMINAL_STATES:
                    return

                nxt = verifier.next_action(self.conn, incident_id)
                if nxt is None:
                    return

                with governance._DB_LOCK:
                    diag_rows = db.query(
                        self.conn,
                        "SELECT * FROM diagnosis WHERE incident_id = ? ORDER BY id DESC LIMIT 1",
                        (incident_id,),
                    )
                diag: dict[str, Any] = (
                    dict(diag_rows[0])
                    if diag_rows
                    else {"confidence": 0.9, "consensus": True, "citations_valid": True}
                )
                next_action_id = governance.propose(
                    self.conn,
                    incident_id,
                    nxt,
                    target,
                    diag,
                    self._guarded_execute,
                )
                if next_action_id is None:
                    self._proposed_without_action.add(incident_id)
                    return

                with governance._DB_LOCK:
                    next_rows = db.query(
                        self.conn, "SELECT status FROM actions WHERE id = ?", (next_action_id,)
                    )
                if not next_rows or next_rows[0]["status"] != "EXECUTED":
                    return
                action_id = next_action_id
        finally:
            self._remember_terminal_incidents([incident_id])

    def _has_executed_action(self, incident_id: int) -> bool:
        placeholders = ", ".join("?" for _ in _EXECUTED_ACTION_STATUSES)
        rows = db.query(
            self.conn,
            f"SELECT 1 FROM actions WHERE incident_id = ? AND status IN ({placeholders}) LIMIT 1",
            (incident_id, *_EXECUTED_ACTION_STATUSES),
        )
        return bool(rows)

    def _should_rediagnose(self, incident_id: int, service: str) -> bool:
        """Return True if new error evidence arrived before any action executed."""
        with governance._DB_LOCK:
            if self._has_executed_action(incident_id):
                return False
            diag_rows = db.query(
                self.conn,
                "SELECT id FROM diagnosis WHERE incident_id = ? ORDER BY id DESC LIMIT 1",
                (incident_id,),
            )
            if not diag_rows:
                return False
            ev_rows = db.query(
                self.conn,
                "SELECT id, kind, content FROM evidence WHERE incident_id = ? ORDER BY id ASC",
                (incident_id,),
            )

        if incident_id in self._last_diag_ev_id:
            last_ev_id = self._last_diag_ev_id[incident_id]
        else:
            pack_ids = [
                int(r["id"])
                for r in ev_rows
                if r["kind"] in ("metric_window", "pods", "image_history", "dependency_status", "log")
            ]
            last_ev_id = max(pack_ids) if pack_ids else 0

        if incident_id in self._diag_had_error:
            had_error = self._diag_had_error[incident_id]
        else:
            had_error = any(_evidence_has_error(r) for r in ev_rows if int(r["id"]) <= last_ev_id)

        if had_error:
            return False

        if any(int(r["id"]) > last_ev_id and _evidence_has_error(r) for r in ev_rows):
            return True

        sample = self.latest_samples.get(service)
        if sample is not None:
            err = sample.get("error_rate")
            try:
                if err is not None and float(err) >= 0.02:
                    return True
            except (TypeError, ValueError):
                pass
        return False

    def _reconcile_approved_action(self, act: sqlite3.Row) -> str | None:
        """Check Docker state to see if an APPROVED action already ran before a crash."""
        if self.docker_client is None:
            return None
        action_type = str(act["type"])
        target = str(act["target"])
        try:
            containers = executor._find_containers(self.docker_client, target)
        except Exception:
            return None
        managed = [c for c in containers if executor._has_managed_label(c)]
        if not managed:
            return None

        if action_type == "rollback_deployment":
            for c in managed:
                attrs = getattr(c, "attrs", None) or {}
                state_info = attrs.get("State") or {}
                status = str(getattr(c, "status", None) or state_info.get("Status") or "").lower()
                tag = (_container_image_tag(c) or "").lower()
                if status == "running" and (tag == "api:v1" or tag.endswith(":v1")):
                    return f"reconciled {target} already running {tag}"
            return None

        if action_type == "restart_container":
            act_ts = float(act["ts"])
            for c in managed:
                attrs = getattr(c, "attrs", None) or {}
                state_info = attrs.get("State") or {}
                status = str(getattr(c, "status", None) or state_info.get("Status") or "").lower()
                started_ts = _parse_docker_ts(state_info.get("StartedAt"))
                if status == "running" and started_ts is not None and started_ts >= act_ts:
                    return f"reconciled {target} already restarted after approval"
            return None

        return None

    def _investigate_worker(
        self,
        incident_id: int,
        service: str,
        started_at: float,
        *,
        force_rediagnose: bool = False,
    ) -> None:
        """Build evidence pack, run rca.diagnose, propose governance action, and verify."""
        try:
            evidence = self._build_evidence_pack(
                incident_id,
                service,
                started_at,
                refresh=force_rediagnose,
            )
            with governance._DB_LOCK:
                diag_rows = db.query(
                    self.conn,
                    "SELECT * FROM diagnosis WHERE incident_id = ? ORDER BY id DESC LIMIT 1",
                    (incident_id,),
                )
            if not force_rediagnose and diag_rows:
                diag = dict(diag_rows[0])
            else:
                diag = rca.diagnose(self.conn, incident_id, evidence, llm=self.llm)
                self._last_diag_ev_id[incident_id] = max((int(it["id"]) for it in evidence), default=0)
                self._diag_had_error[incident_id] = any(_evidence_has_error(it) for it in evidence)

            action_id = governance.propose(
                self.conn,
                incident_id,
                diag["recommended_action"],
                service,
                diag,
                self._guarded_execute,
            )
            if action_id is None:
                self._proposed_without_action.add(incident_id)
                return

            with governance._DB_LOCK:
                act_rows = db.query(
                    self.conn, "SELECT status FROM actions WHERE id = ?", (action_id,)
                )
            if act_rows and act_rows[0]["status"] == "EXECUTED":
                self._verify_and_fallback_loop(incident_id, action_id)
        except Exception as exc:
            logger.error("Worker failed for incident %s (%s)", incident_id, type(exc).__name__)
        finally:
            self._remember_terminal_incidents([incident_id])

    def _resume_incident(self, inc: sqlite3.Row, now: float, *, startup: bool = False) -> None:
        inc_id = int(inc["id"])
        state = str(inc["state"])
        service = str(inc["service"])
        opened_at = float(inc["opened_at"])

        with self._workers_lock:
            existing = self._workers.get(inc_id)
            if existing is not None and existing.is_alive():
                return

        if state in ("INVESTIGATING", "AWAITING_APPROVAL") and self._should_rediagnose(inc_id, service):
            with governance._transaction(self.conn):
                if not self._has_executed_action(inc_id):
                    pending = db.query(
                        self.conn,
                        "SELECT id, type, target FROM actions WHERE incident_id = ? AND status = 'AWAITING_APPROVAL'",
                        (inc_id,),
                    )
                    for pa in pending:
                        cur = self.conn.execute(
                            "UPDATE actions SET status = 'REJECTED', approved_by = 'sentinel', "
                            "result = 'superseded by new error evidence' "
                            "WHERE id = ? AND status = 'AWAITING_APPROVAL'",
                            (int(pa["id"]),),
                        )
                        if cur.rowcount == 1:
                            governance._record_audit(
                                self.conn,
                                actor="sentinel",
                                action=str(pa["type"]),
                                target=str(pa["target"]),
                                reason="superseded by new error evidence before execution",
                                outcome="superseded",
                                ts=now,
                                in_tx=True,
                            )
                    governance._tx_update(self.conn, "incidents", inc_id, state="INVESTIGATING")
                    governance._record_timeline(
                        self.conn,
                        inc_id,
                        "New error evidence arrived; re-diagnosing incident",
                        now,
                        in_tx=True,
                    )
                    self._proposed_without_action.discard(inc_id)
            self._spawn_or_run(
                inc_id,
                lambda iid=inc_id, svc=service, ts=now: self._investigate_worker(
                    iid, svc, ts, force_rediagnose=True
                ),
                f"sentinel-rediag-{inc_id}",
            )
            return

        if state == "OPEN":
            if self._should_wait_for_deploy(inc_id, opened_at, now):
                return
            with governance._DB_LOCK:
                db.update(self.conn, "incidents", inc_id, state="INVESTIGATING")
                db.insert(
                    self.conn,
                    "timeline",
                    incident_id=inc_id,
                    event="Started RCA investigation",
                    ts=now,
                )
            self._spawn_or_run(
                inc_id,
                lambda iid=inc_id, svc=service, ts=now: self._investigate_worker(iid, svc, ts),
                f"sentinel-rca-{inc_id}",
            )
            return

        if state == "INVESTIGATING":
            with governance._DB_LOCK:
                diag_rows = db.query(
                    self.conn,
                    "SELECT * FROM diagnosis WHERE incident_id = ? ORDER BY id DESC LIMIT 1",
                    (inc_id,),
                )
                act_rows = db.query(
                    self.conn,
                    "SELECT * FROM actions WHERE incident_id = ? ORDER BY id DESC",
                    (inc_id,),
                )
            if not diag_rows:
                self._spawn_or_run(
                    inc_id,
                    lambda iid=inc_id, svc=service, ts=now: self._investigate_worker(iid, svc, ts),
                    f"sentinel-rca-{inc_id}",
                )
                return

            executed = [a for a in act_rows if a["status"] == "EXECUTED"]
            if executed:
                act_id = int(executed[0]["id"])
                with governance._DB_LOCK:
                    db.update(self.conn, "incidents", inc_id, state="VERIFYING")
                self._spawn_or_run(
                    inc_id,
                    lambda iid=inc_id, aid=act_id: self._verify_and_fallback_loop(iid, aid),
                    f"sentinel-verify-{inc_id}",
                )
                return

            awaiting = [a for a in act_rows if a["status"] == "AWAITING_APPROVAL"]
            if awaiting:
                with governance._DB_LOCK:
                    db.update(self.conn, "incidents", inc_id, state="AWAITING_APPROVAL")
                return

            if any(a["status"] == "FAILED" for a in act_rows):
                def _continue_fallback(iid: int = inc_id, svc: str = service, drow: sqlite3.Row = diag_rows[0]) -> None:
                    try:
                        nxt = verifier.next_action(self.conn, iid)
                        if nxt is None:
                            return
                        aid = governance.propose(
                            self.conn,
                            iid,
                            nxt,
                            svc,
                            dict(drow),
                            self._guarded_execute,
                        )
                        if aid is None:
                            self._proposed_without_action.add(iid)
                            return
                        with governance._DB_LOCK:
                            rows = db.query(self.conn, "SELECT status FROM actions WHERE id = ?", (aid,))
                        if rows and rows[0]["status"] == "EXECUTED":
                            self._verify_and_fallback_loop(iid, aid)
                    finally:
                        self._remember_terminal_incidents([iid])

                self._spawn_or_run(inc_id, _continue_fallback, f"sentinel-fallback-{inc_id}")
                return

            if not act_rows and inc_id not in self._proposed_without_action:
                self._spawn_or_run(
                    inc_id,
                    lambda iid=inc_id, svc=service, ts=now: self._investigate_worker(iid, svc, ts),
                    f"sentinel-propose-{inc_id}",
                )
            return

        if state == "REMEDIATING":
            with governance._DB_LOCK:
                act_rows = db.query(
                    self.conn,
                    "SELECT * FROM actions WHERE incident_id = ? ORDER BY id DESC",
                    (inc_id,),
                )
            executed = [a for a in act_rows if a["status"] == "EXECUTED"]
            if executed:
                act_id = int(executed[0]["id"])
                with governance._DB_LOCK:
                    db.update(self.conn, "incidents", inc_id, state="VERIFYING")
                self._spawn_or_run(
                    inc_id,
                    lambda iid=inc_id, aid=act_id: self._verify_and_fallback_loop(iid, aid),
                    f"sentinel-verify-{inc_id}",
                )
                return
            approved = [a for a in act_rows if a["status"] == "APPROVED"]
            if approved:
                act = approved[0]
                act_id = int(act["id"])
                if not self._replay_approved:
                    if startup:
                        # Deleting another pod or rolling back twice can undo the approved remediation.
                        reason = "Interrupted Kubernetes action has an unknown outcome. Inspect the workload before retrying."
                        with governance._transaction(self.conn):
                            changed = self.conn.execute(
                                "UPDATE actions SET status = 'FAILED', result = ? WHERE id = ? AND status = 'APPROVED'",
                                (reason, act_id),
                            )
                            if changed.rowcount:
                                governance._escalate_incident(self.conn, inc_id, now, in_tx=True)
                                governance._record_timeline(self.conn, inc_id, reason, now, in_tx=True)
                                governance._record_audit(
                                    self.conn, actor="sentinel", action=act["type"], target=act["target"],
                                    reason=reason, outcome="escalated", ts=now, in_tx=True,
                                )
                    return
                reconciled = self._reconcile_approved_action(act)
                if reconciled is not None:
                    with governance._transaction(self.conn):
                        cur = self.conn.execute(
                            "UPDATE actions SET status = 'EXECUTED', result = ? "
                            "WHERE id = ? AND status = 'APPROVED'",
                            (reconciled, act_id),
                        )
                        if cur.rowcount == 1:
                            governance._tx_update(self.conn, "incidents", inc_id, state="VERIFYING")
                            governance._record_timeline(
                                self.conn,
                                inc_id,
                                f"Reconciled {act['type']} on {act['target']}: {reconciled}",
                                now,
                                in_tx=True,
                            )
                            governance._record_audit(
                                self.conn,
                                actor=str(act["approved_by"] or "sentinel"),
                                action=str(act["type"]),
                                target=str(act["target"]),
                                reason="reconciled approved action after restart",
                                outcome="executed",
                                ts=now,
                                in_tx=True,
                            )
                    self._spawn_or_run(
                        inc_id,
                        lambda iid=inc_id, aid=act_id: self._verify_and_fallback_loop(iid, aid),
                        f"sentinel-verify-{inc_id}",
                    )
                    return

                if not governance._is_autonomy_on(governance.load_policy()):
                    if act_id not in self._autonomy_blocked_actions:
                        self._autonomy_blocked_actions.add(act_id)
                        with governance._transaction(self.conn):
                            governance._record_timeline(
                                self.conn,
                                inc_id,
                                f"Resume of approved {act['type']} on {act['target']} blocked: autonomy=off",
                                now,
                                in_tx=True,
                            )
                            governance._record_audit(
                                self.conn,
                                actor="sentinel",
                                action=str(act["type"]),
                                target=str(act["target"]),
                                reason="autonomy kill switch is off on restart recovery",
                                outcome="blocked",
                                ts=now,
                                in_tx=True,
                            )
                    return

                def _finish_approved() -> None:
                    try:
                        governance._execute_action(
                            self.conn,
                            action_id=act_id,
                            incident_id=inc_id,
                            action_type=str(act["type"]),
                            target=str(act["target"]),
                            execute=self._guarded_execute,
                            actor=str(act["approved_by"] or "sentinel"),
                            reason="resumed approved action",
                            ts=time.time(),
                        )
                        with governance._DB_LOCK:
                            rows = db.query(self.conn, "SELECT status FROM actions WHERE id = ?", (act_id,))
                        if rows and rows[0]["status"] == "EXECUTED":
                            self._verify_and_fallback_loop(inc_id, act_id)
                    finally:
                        self._remember_terminal_incidents([inc_id])

                self._spawn_or_run(inc_id, _finish_approved, f"sentinel-remediate-{inc_id}")
            return

        if state == "VERIFYING":
            with governance._DB_LOCK:
                act_rows = db.query(
                    self.conn,
                    "SELECT * FROM actions WHERE incident_id = ? ORDER BY id DESC",
                    (inc_id,),
                )
            executed = [a for a in act_rows if a["status"] == "EXECUTED"]
            if executed:
                act_id = int(executed[0]["id"])
                self._spawn_or_run(
                    inc_id,
                    lambda iid=inc_id, aid=act_id: self._verify_and_fallback_loop(iid, aid),
                    f"sentinel-verify-{inc_id}",
                )
            elif any(a["status"] == "VERIFIED" for a in act_rows):
                with governance._DB_LOCK:
                    mttr = max(0.0, now - opened_at)
                    db.update(
                        self.conn,
                        "incidents",
                        inc_id,
                        state="RESOLVED",
                        resolved_at=now,
                        mttr_s=mttr,
                    )
                self._remember_terminal_incidents([inc_id])
            elif any(a["status"] == "FAILED" for a in act_rows):
                with governance._DB_LOCK:
                    db.update(self.conn, "incidents", inc_id, state="INVESTIGATING")

    def resume_unfinished_incidents(self, now: float | None = None) -> None:
        """Resume any non-terminal incidents persisted in SQLite after a restart."""
        ts = time.time() if now is None else float(now)
        with governance._DB_LOCK:
            unfinished = db.query(
                self.conn,
                "SELECT * FROM incidents WHERE state NOT IN ('RESOLVED', 'ESCALATED') ORDER BY id ASC",
            )
        for inc in unfinished:
            self._resume_incident(inc, ts, startup=True)

    def step(self, now: float | None = None) -> list[int]:
        """Run one 5s monitor -> detect -> diagnose -> govern -> execute -> verify tick."""
        ts = time.time() if now is None else float(now)
        if not self._resumed_on_start:
            self._resumed_on_start = True
            self.resume_unfinished_incidents(now=ts)

        governance.expire(self.conn, ts)
        self._remember_terminal_incidents()

        if not self.deps or self._custom_deps is not None:
            try:
                fetched_deps = self.deps_fn()
            except Exception as exc:
                logger.warning("Dependency refresh failed (%s)", type(exc).__name__)
            else:
                self.deps = fetched_deps
                self.detector.deps = fetched_deps

        samples = self.sample_fn()
        self.latest_samples = {s["service"]: s for s in samples if s.get("service")}
        for sample in samples:
            svc = str(sample.get("service") or "").strip()
            if svc:
                self._metric_windows[svc].append((ts, sample))

        self._update_image_history(ts)

        if self._last_event_ts is None:
            self._last_event_ts = ts - self.poll_interval_s
        try:
            raw_events = self.events_fn(self._last_event_ts)
            self._last_event_ts = ts
        except Exception as exc:
            logger.warning("Events fetch failed (%s)", type(exc).__name__)
            raw_events = []

        filtered_events: list[dict[str, Any]] = []
        for ev in raw_events:
            svc = str(ev.get("service") or "").strip()
            ev_ts = float(ev.get("ts") if ev.get("ts") is not None else ts)
            if svc and not ev.get("pod") and ev_ts <= self._suppressed_until.get(svc, 0.0):
                continue
            filtered_events.append(ev)
            if svc:
                self._recent_events[svc].append({"ts": ev_ts, "type": str(ev.get("type") or ""), "pod": ev.get("pod") or ""})

        with governance._DB_LOCK:
            new_incidents = self.detector.observe(samples, filtered_events, now=ts)
            self._persist_incident_baselines()
            unfinished = db.query(
                self.conn,
                "SELECT * FROM incidents WHERE state NOT IN ('RESOLVED', 'ESCALATED') ORDER BY id ASC",
            )

        for inc in unfinished:
            self._resume_incident(inc, ts)
        return new_incidents

    def _run_loop(self) -> None:
        self.resume_unfinished_incidents(now=time.time())
        self._resumed_on_start = True
        while not self._stop_event.is_set():
            try:
                self.step()
            except Exception as exc:
                logger.error("Error in Sentinel background loop (%s)", type(exc).__name__)
            self._stop_event.wait(self.poll_interval_s)

    def start(self) -> None:
        if self._loop_thread is not None and self._loop_thread.is_alive():
            return
        self._stop_event.clear()
        self._loop_thread = threading.Thread(
            target=self._run_loop, name="sentinel-loop", daemon=True
        )
        self._loop_thread.start()

    def stop(self) -> None:
        """Stop background work and wait until callers can safely close the connection."""
        self._stop_event.set()
        if self._loop_thread is not None and self._loop_thread.is_alive():
            self._loop_thread.join()
        self.wait_workers(timeout=None)

    def decide_action(self, action_id: int, approve: bool, token: str) -> tuple[bool, int | None]:
        """Apply token-protected approval/rejection and trigger verification on execution."""
        with governance._DB_LOCK:
            rows = db.query(self.conn, "SELECT incident_id FROM actions WHERE id = ?", (action_id,))
        incident_id = int(rows[0]["incident_id"]) if rows else None

        ok = governance.decide(
            self.conn,
            action_id,
            approve,
            token,
            self._guarded_execute,
        )
        if ok and approve and incident_id is not None:
            with governance._DB_LOCK:
                act_rows = db.query(
                    self.conn, "SELECT status FROM actions WHERE id = ?", (action_id,)
                )
            if act_rows and act_rows[0]["status"] == "EXECUTED":
                self._spawn_or_run(
                    incident_id,
                    lambda iid=incident_id, aid=action_id: self._verify_and_fallback_loop(iid, aid),
                    f"sentinel-verify-{incident_id}",
                )
        if ok and incident_id is not None:
            self._enqueue_remember_incidents([incident_id])
        return ok, incident_id

    def _active_faults_by_node(self) -> dict[str, dict[str, str]]:
        """Map unresolved incident faults deterministically to AST node IDs."""
        with governance._DB_LOCK:
            services_rows = db.query(
                self.conn,
                "SELECT DISTINCT service FROM incidents",
            )
        services = {str(r["service"]) for r in services_rows}
        services.update(self.latest_samples.keys())
        services.update({"api", "postgres"})

        faults: dict[str, dict[str, str]] = {}
        for svc in sorted(services):
            with governance._DB_LOCK:
                latest_inc = db.query(
                    self.conn,
                    "SELECT * FROM incidents WHERE service = ? ORDER BY id DESC LIMIT 1",
                    (svc,),
                )
                if not latest_inc:
                    continue
                inc = latest_inc[0]
                if inc["state"] in _TERMINAL_STATES:
                    continue
                inc_id = int(inc["id"])
                alert_rows = db.query(
                    self.conn,
                    "SELECT * FROM alerts WHERE incident_id = ? ORDER BY id DESC LIMIT 1",
                    (inc_id,),
                )
                ev_rows = db.query(
                    self.conn,
                    "SELECT id, kind, content FROM evidence WHERE incident_id = ? ORDER BY id ASC",
                    (inc_id,),
                )

            sample = self.latest_samples.get(svc)
            if svc != "api":
                node_ids = [f"service:{svc}"]
            elif sample and (
                str(sample.get("state") or "running").lower() != "running"
                or str(sample.get("health") or "none").lower() == "unhealthy"
            ):
                node_ids = ["service:api"]
            else:
                log_lines: list[str] = []
                for ev in ev_rows:
                    if ev["kind"] == "log":
                        log_lines.extend(str(ev["content"]).splitlines())
                if not log_lines and inc_id in self._incident_logs:
                    log_lines = list(self._incident_logs[inc_id])
                node_ids = astmap.locate_faults(self.ast_graph, log_lines)

            if alert_rows:
                alert = alert_rows[0]
                fault_type = str(alert["metric"])
                val_txt = _fmt_num(alert["value"], digits=3)
                base_txt = _fmt_num(alert["baseline"], digits=3)
                metric_text = f"{val_txt} vs {base_txt}" if alert["baseline"] is not None else val_txt
                time_text = _fmt_ts(alert["ts"])
            else:
                fault_type = str(inc["severity"])
                metric_text = "-"
                time_text = _fmt_ts(inc["opened_at"])

            ev_id = f"E{ev_rows[0]['id']}" if ev_rows else ""
            for ev in ev_rows:
                if ev["kind"] in ("log", "metric", "event"):
                    ev_id = f"E{ev['id']}"
                    if "node=" in str(ev["content"]) or "Traceback" in str(ev["content"]):
                        break

            for node_id in node_ids:
                faults[node_id] = {
                    "incident_id": str(inc_id),
                    "fault_type": fault_type,
                    "metric_text": metric_text,
                    "time_text": time_text,
                    "evidence_id": ev_id,
                }
        return faults

    def _build_svg_model(self, *, include_faults: bool = True) -> dict[str, Any]:
        """Compute coordinates and labels for the server-rendered AST SVG tree."""
        raw_nodes = list(self.ast_graph.get("nodes") or [])
        raw_edges = list(self.ast_graph.get("edges") or [])
        node_map = {n["id"]: n for n in raw_nodes}
        faults = self._active_faults_by_node() if include_faults else {}

        adj: dict[str, list[str]] = defaultdict(list)
        for src, dst in raw_edges:
            if src in node_map and dst in node_map:
                adj[src].append(dst)

        depth: dict[str, int] = {}
        root_id = "service:api" if "service:api" in node_map else (raw_nodes[0]["id"] if raw_nodes else "")
        if root_id:
            depth[root_id] = 0
            queue: deque[str] = deque([root_id])
            while queue:
                cur = queue.popleft()
                for nxt in adj.get(cur, []):
                    if nxt not in depth:
                        depth[nxt] = depth[cur] + 1
                        queue.append(nxt)

        max_d = max(depth.values(), default=0)
        for n in raw_nodes:
            if n["id"] not in depth:
                depth[n["id"]] = max_d + 1

        layers: dict[int, list[dict[str, Any]]] = defaultdict(list)
        for n in raw_nodes:
            layers[depth[n["id"]]].append(n)

        node_w = 200
        base_h = 84
        fail_h = 130
        h_gap = 20
        v_gap = 46
        pad_x = 24
        pad_y = 20

        max_cols = max((len(v) for v in layers.values()), default=1)
        svg_w = max(700, pad_x * 2 + max_cols * node_w + max(0, max_cols - 1) * h_gap)

        positioned: dict[str, dict[str, Any]] = {}
        cur_y = pad_y
        for layer_idx in sorted(layers.keys()):
            layer_nodes = layers[layer_idx]
            row_w = len(layer_nodes) * node_w + max(0, len(layer_nodes) - 1) * h_gap
            start_x = (svg_w - row_w) // 2
            row_h = base_h
            for col_idx, node in enumerate(layer_nodes):
                nid = node["id"]
                fault = faults.get(nid)
                h = fail_h if fault else base_h
                row_h = max(row_h, h)
                x = start_x + col_idx * (node_w + h_gap)
                y = cur_y
                doc_full = str(node.get("doc") or "No docstring")
                doc_lines = textwrap.wrap(doc_full, width=28)[:2]
                if len(doc_full) > sum(len(l) for l in doc_lines) + 2 and doc_lines:
                    doc_lines[-1] = doc_lines[-1][:25].rstrip() + "..."
                positioned[nid] = {
                    "id": nid,
                    "name": str(node.get("name") or nid),
                    "kind": str(node.get("kind") or "function"),
                    "doc": doc_full,
                    "doc_lines": doc_lines,
                    "failed": fault is not None,
                    "status_label": "FAILED" if fault else "HEALTHY",
                    "fault": fault,
                    "x": x,
                    "y": y,
                    "w": node_w,
                    "h": h,
                }
            cur_y += row_h + v_gap

        svg_h = max(240, cur_y - v_gap + pad_y)
        svg_edges: list[dict[str, Any]] = []
        for src, dst in raw_edges:
            if src in positioned and dst in positioned:
                s = positioned[src]
                d = positioned[dst]
                svg_edges.append(
                    {
                        "from_id": src,
                        "to_id": dst,
                        "failed": bool(s["failed"] or d["failed"]),
                        "x1": s["x"] + s["w"] // 2,
                        "y1": s["y"] + s["h"],
                        "x2": d["x"] + d["w"] // 2,
                        "y2": d["y"],
                    }
                )

        return {
            "width": svg_w,
            "height": svg_h,
            "nodes": list(positioned.values()),
            "edges": svg_edges,
        }

    def build_dashboard_context(self, selected_incident_id: int | None = None) -> dict[str, Any]:
        """Build complete view-model context for the dashboard and HTMX partials."""
        with governance._DB_LOCK:
            incidents_raw = db.query(
                self.conn, "SELECT * FROM incidents ORDER BY id DESC LIMIT 25"
            )
            alerts_raw = db.query(self.conn, "SELECT * FROM alerts ORDER BY id DESC LIMIT 25")
            all_debate_rows = db.query(self.conn, "SELECT content_json FROM debate")
            # Every pending approval, whichever incident is selected, so the operator sees it at once.
            pending_raw = db.query(
                self.conn,
                "SELECT a.id, a.incident_id, a.type, a.target, a.risk, a.expires_at, i.service "
                "FROM actions a JOIN incidents i ON i.id = a.incident_id "
                "WHERE a.status = 'AWAITING_APPROVAL' ORDER BY a.id",
            )

            selected_inc = None
            if selected_incident_id is not None:
                sel_rows = db.query(
                    self.conn, "SELECT * FROM incidents WHERE id = ?", (selected_incident_id,)
                )
                if sel_rows:
                    selected_inc = sel_rows[0]
            if selected_inc is None and incidents_raw:
                open_incs = [r for r in incidents_raw if r["state"] not in _TERMINAL_STATES]
                selected_inc = open_incs[0] if open_incs else incidents_raw[0]

            detail: dict[str, Any] | None = None
            if selected_inc is not None:
                inc_id = int(selected_inc["id"])
                timeline_rows = db.query(
                    self.conn,
                    "SELECT * FROM timeline WHERE incident_id = ? ORDER BY id ASC",
                    (inc_id,),
                )
                evidence_rows = db.query(
                    self.conn,
                    "SELECT * FROM evidence WHERE incident_id = ? ORDER BY id ASC",
                    (inc_id,),
                )
                diag_rows = db.query(
                    self.conn,
                    "SELECT * FROM diagnosis WHERE incident_id = ? ORDER BY id DESC LIMIT 1",
                    (inc_id,),
                )
                debate_rows = db.query(
                    self.conn,
                    "SELECT * FROM debate WHERE incident_id = ? ORDER BY id ASC",
                    (inc_id,),
                )
                action_rows = db.query(
                    self.conn,
                    "SELECT * FROM actions WHERE incident_id = ? ORDER BY id ASC",
                    (inc_id,),
                )
                action_ids = [int(a["id"]) for a in action_rows]
                verifications: list[dict[str, Any]] = []
                if action_ids:
                    placeholders = ", ".join("?" for _ in action_ids)
                    ver_rows = db.query(
                        self.conn,
                        f"SELECT * FROM verifications WHERE action_id IN ({placeholders}) ORDER BY id ASC",
                        tuple(action_ids),
                    )
                    for vr in ver_rows:
                        verifications.append(
                            {
                                "id": int(vr["id"]),
                                "action_id": int(vr["action_id"]),
                                "passed": bool(vr["passed"]),
                                "before_json": vr["before_json"],
                                "after_json": vr["after_json"],
                            }
                        )

                diag_view = None
                if diag_rows:
                    dr = diag_rows[0]
                    try:
                        claims = json.loads(dr["claims_json"] or "[]")
                    except json.JSONDecodeError:
                        claims = []
                    redacted_claims = _redact_value(claims) if isinstance(claims, list) else []
                    diag_view = {
                        "root_cause": rca.redact(str(dr["root_cause"])),
                        "confidence_pct": f"{float(dr['confidence']) * 100:.0f}%",
                        "consensus": bool(dr["consensus"]),
                        "citations_valid": bool(dr["citations_valid"]),
                        "recommended_action": rca.redact(str(dr["recommended_action"])),
                        "claims": redacted_claims,
                    }

                debate_turns: list[dict[str, Any]] = []
                for tr in debate_rows:
                    try:
                        content = json.loads(tr["content_json"] or "{}")
                    except json.JSONDecodeError:
                        content = {}
                    agent = str(tr["agent"])
                    turn_num = int(tr["turn"])
                    label = f"{agent} (Revision)" if (agent == "Detective" and turn_num >= 3) else agent
                    content_dict = _redact_value(content) if isinstance(content, dict) else {}
                    turn_meta = content_dict.get("meta")
                    kb_citations = (
                        _normalize_kb_citations(turn_meta.get("kb_citations"))
                        if (agent == "Detective" and isinstance(turn_meta, dict))
                        else []
                    )
                    meta_line = _format_turn_meta(turn_meta)
                    debate_turns.append(
                        {
                            "turn": turn_num,
                            "agent": label,
                            "raw_agent": agent,
                            "ts": _fmt_ts(tr["ts"]),
                            "content": content_dict,
                            "meta_line": rca.redact(meta_line) if meta_line else None,
                            "kb_citations": kb_citations,
                        }
                    )

                thinking_label: str | None = None
                if selected_inc["state"] == "INVESTIGATING" and diag_view is None:
                    if len(debate_turns) == 0:
                        thinking_label = "Detective is thinking…"
                    elif len(debate_turns) == 1:
                        thinking_label = "Critic is thinking…"
                    elif len(debate_turns) == 2 and debate_turns[-1]["content"].get("verdict") == "object":
                        thinking_label = "Detective is revising (thinking…)…"
                    else:
                        thinking_label = "Agents are thinking…"

                actions_view = [
                    {
                        "id": int(a["id"]),
                        "type": rca.redact(str(a["type"])),
                        "target": rca.redact(str(a["target"])),
                        "risk": str(a["risk"]),
                        "status": str(a["status"]),
                        "approved_by": rca.redact(str(a["approved_by"])) if a["approved_by"] else "-",
                        "result": rca.redact(str(a["result"])) if a["result"] else "-",
                        "ts": _fmt_ts(a["ts"]),
                        "expires_at": _fmt_ts(a["expires_at"]) if a["expires_at"] else "-",
                    }
                    for a in action_rows
                ]

                detail = {
                    "id": inc_id,
                    "service": str(selected_inc["service"]),
                    "state": str(selected_inc["state"]),
                    "severity": str(selected_inc["severity"]),
                    "opened_at": _fmt_ts(selected_inc["opened_at"]),
                    "resolved_at": _fmt_ts(selected_inc["resolved_at"]),
                    "mttr": (
                        f"{float(selected_inc['mttr_s']):.1f}s"
                        if selected_inc["mttr_s"] is not None
                        else "-"
                    ),
                    "ai_available": bool(selected_inc["ai_available"]),
                    "timeline": [
                        {"event": rca.redact(str(t["event"])), "ts": _fmt_ts(t["ts"])}
                        for t in timeline_rows
                    ],
                    "evidence": [
                        {
                            "id": f"E{e['id']}",
                            "kind": rca.redact(str(e["kind"])),
                            "content": rca.redact(str(e["content"])),
                            "ts": _fmt_ts(e["ts"]),
                        }
                        for e in evidence_rows
                    ],
                    "diagnosis": diag_view,
                    "debate": debate_turns,
                    "thinking_label": thinking_label,
                    "actions": actions_view,
                    "verifications": verifications,
                }

        all_services = sorted(
            set(self.latest_samples.keys())
            | set(self.deps.keys())
            | {"api", "postgres"}
        )
        services_view: list[dict[str, Any]] = []
        for svc in all_services:
            s = self.latest_samples.get(svc)
            open_for_svc = [
                r
                for r in incidents_raw
                if r["service"] == svc and r["state"] not in _TERMINAL_STATES
            ]
            if not s:
                status_label = "CRITICAL" if open_for_svc else "UNKNOWN"
            else:
                state = str(s.get("state") or "unknown").lower()
                health = str(s.get("health") or "none").lower()
                err = s.get("error_rate")
                if state != "running" or health == "unhealthy":
                    status_label = "DOWN"
                elif open_for_svc:
                    sevs = {str(r["severity"]) for r in open_for_svc}
                    status_label = "CRITICAL" if "critical" in sevs else "DEGRADED"
                elif health == "starting" or (err is not None and float(err) >= 0.05):
                    status_label = "DEGRADED"
                else:
                    status_label = "HEALTHY"

            pods_view: list[dict[str, Any]] = []
            for p in (s.get("pods") if s else None) or []:
                cpu_val = _finite_float(p.get("cpu"))
                err_val = _finite_float(p.get("error_rate"))
                node_label = str(p.get("node") or "-")
                if p.get("node_ready") is False:
                    node_label += " (NotReady)"
                pods_view.append(
                    {
                        "name": str(p.get("name") or "-"),
                        "node": node_label,
                        "ready": bool(p.get("ready")),
                        "restarts": int(p.get("restarts") or 0),
                        # Lifetime restart counts never reset; only a recent restart is a live warning.
                        "recently_restarted": bool(p.get("recently_restarted", int(p.get("restarts") or 0) > 0)),
                        "image": str(p.get("image") or "-"),
                        "cpu_pct": _fmt_num(p.get("cpu"), "%", digits=1),
                        "p95": _fmt_num(p.get("p95"), "s", digits=3),
                        "error_pct": _fmt_num(p.get("error_rate"), "%", scale=100.0, digits=1),
                        "hot": (
                            not bool(p.get("ready"))
                            or (cpu_val is not None and cpu_val >= 90.0)
                            or (err_val is not None and err_val >= 0.05)
                        ),
                    }
                )

            services_view.append(
                {
                    "service": svc,
                    "status_label": status_label,
                    "state": s.get("state", "-") if s else "-",
                    "health": s.get("health", "-") if s else "-",
                    "replicas": s.get("replicas") if s else None,
                    "pods": pods_view,
                    "p95": _fmt_num(s.get("p95"), "s", digits=3) if s else "-",
                    "error_pct": _fmt_num(s.get("error_rate"), "%", scale=100.0, digits=1) if s else "-",
                    "cpu_pct": _fmt_num(s.get("cpu"), "%", digits=1) if s else "-",
                    "mem_mb": _fmt_num(s.get("mem"), " MB", digits=1) if s else "-",
                    "deps": ", ".join(self.deps.get(svc, [])) or "none",
                }
            )

        incidents_view = [
            {
                "id": int(r["id"]),
                "service": str(r["service"]),
                "severity": str(r["severity"]),
                "state": str(r["state"]),
                "opened_at": _fmt_ts(r["opened_at"]),
                "mttr": f"{float(r['mttr_s']):.1f}s" if r["mttr_s"] is not None else "-",
                "ai_available": bool(r["ai_available"]),
            }
            for r in incidents_raw
        ]
        alerts_view = [
            {
                "id": int(a["id"]),
                "incident_id": int(a["incident_id"]) if a["incident_id"] is not None else None,
                "service": str(a["service"]),
                "metric": str(a["metric"]),
                "value": _fmt_num(a["value"], digits=3),
                "baseline": _fmt_num(a["baseline"], digits=3),
                "z": _fmt_num(a["z"], digits=2),
                "ts": _fmt_ts(a["ts"]),
            }
            for a in alerts_raw
        ]

        total_tokens = 0
        provider_stats: dict[str, dict[str, int]] = {}
        for dr in all_debate_rows:
            try:
                c = json.loads(dr["content_json"] or "{}")
            except json.JSONDecodeError:
                continue
            if isinstance(c, dict):
                m = c.get("meta")
                if isinstance(m, dict):
                    prov_raw = str(m.get("provider") or "unknown").strip() or "unknown"
                    prov_label = _format_provider_name(prov_raw)
                    bucket = provider_stats.setdefault(prov_label, {"calls": 0, "tokens": 0})
                    bucket["calls"] += 1
                    if m.get("tokens") is not None:
                        try:
                            tok = int(m["tokens"])
                            total_tokens += tok
                            bucket["tokens"] += tok
                        except (TypeError, ValueError):
                            pass

        provider_breakdown = [
            {"provider": rca.redact(prov), "calls": st["calls"], "tokens": st["tokens"]}
            for prov, st in sorted(provider_stats.items())
        ]

        provider_info = rca.active_provider_info()
        ai_provider = {
            "provider": rca.redact(_format_provider_name(provider_info["provider"])),
            "model": rca.redact(str(provider_info["model"])),
            "calls": len(all_debate_rows),
            "total_tokens": total_tokens,
        }

        raw_platform_status = adaption_client.get_platform_status()
        platform_status = (
            _redact_value(raw_platform_status)
            if isinstance(raw_platform_status, dict)
            else adaption_client._unavailable_platform("Platform status unavailable")
        )
        ai_evaluation = self._build_ai_evaluation_view(platform_status)

        pol = governance.load_policy()
        active_faults = self._active_faults_by_node()
        fault_node_ids = sorted(active_faults.keys())
        svc_has_fault: dict[str, bool] = {}
        for svc in all_services:
            if svc == "api":
                svc_has_fault[svc] = any(
                    nid == "service:api" or nid.startswith("func:") for nid in active_faults
                )
            else:
                svc_has_fault[svc] = f"service:{svc}" in active_faults

        cluster_pods: list[dict[str, Any]] = []
        for svc_view in services_view:
            svc_name = svc_view["service"]
            svc_status = svc_view["status_label"]
            raw_pods = svc_view["pods"]
            has_svc_fault = svc_has_fault.get(svc_name, False)
            if raw_pods:
                own_signals = [
                    (
                        p,
                        bool(p["hot"]) or not bool(p["ready"]),
                        not (bool(p["hot"]) or not bool(p["ready"])) and bool(p["recently_restarted"]),
                    )
                    for p in raw_pods
                ]
                any_own = any(own_err or own_warn for _, own_err, own_warn in own_signals)
                svc_wide_fault = (
                    not any_own
                    and (svc_status in ("CRITICAL", "DOWN", "DEGRADED") or has_svc_fault)
                )
                for p, own_err, own_warn in own_signals:
                    if any_own:
                        pod_state = "error" if own_err else ("warning" if own_warn else "ok")
                    elif svc_wide_fault:
                        pod_state = "warning"
                    else:
                        pod_state = "ok"
                    pod_faulty = pod_state in ("warning", "error")
                    cluster_pods.append(
                        {
                            "name": p["name"],
                            "service": svc_name,
                            "node": p["node"],
                            "ready": bool(p["ready"]),
                            "restarts": int(p["restarts"]),
                            "cpu_pct": p["cpu_pct"],
                            "p95": p["p95"],
                            "error_pct": p["error_pct"],
                            "hot": bool(p["hot"]),
                            "state": pod_state,
                            "status_label": (
                                "ERROR" if pod_state == "error"
                                else ("WARNING" if pod_state == "warning" else "HEALTHY")
                            ),
                            "is_pseudo": False,
                            "fault_nodes": fault_node_ids if pod_faulty else [],
                        }
                    )
            else:
                s = self.latest_samples.get(svc_name)
                cpu_val = _finite_float(s.get("cpu")) if s else None
                err_val = _finite_float(s.get("error_rate")) if s else None
                is_running = (
                    s is not None
                    and str(s.get("state") or "unknown").lower() == "running"
                    and str(s.get("health") or "none").lower() != "unhealthy"
                )
                is_hot = (
                    not is_running
                    or (cpu_val is not None and cpu_val >= 90.0)
                    or (err_val is not None and err_val >= 0.05)
                )
                is_err = is_hot or not is_running or svc_status in ("CRITICAL", "DOWN")
                is_warn = not is_err and (svc_status == "DEGRADED" or has_svc_fault)
                pod_state = "error" if is_err else ("warning" if is_warn else "ok")
                pod_faulty = pod_state in ("warning", "error")
                cluster_pods.append(
                    {
                        "name": svc_name,
                        "service": svc_name,
                        "node": "docker",
                        "ready": is_running,
                        "restarts": 0,
                        "cpu_pct": svc_view["cpu_pct"],
                        "p95": svc_view["p95"],
                        "error_pct": svc_view["error_pct"],
                        "hot": is_hot,
                        "state": pod_state,
                        "status_label": (
                            "ERROR" if pod_state == "error"
                            else ("WARNING" if pod_state == "warning" else "HEALTHY")
                        ),
                        "is_pseudo": True,
                        "fault_nodes": fault_node_ids if pod_faulty else [],
                    }
                )

        total_pods = len(cluster_pods)
        working_pods = sum(1 for p in cluster_pods if p["ready"])
        if any(s["status_label"] in ("CRITICAL", "DOWN") for s in services_view) or any(
            p["state"] == "error" for p in cluster_pods
        ):
            cluster_health = "CRITICAL"
        elif any(s["status_label"] == "DEGRADED" for s in services_view) or any(
            p["state"] == "warning" for p in cluster_pods
        ):
            cluster_health = "DEGRADED"
        else:
            cluster_health = "HEALTHY"

        active_incidents_count = sum(
            1 for r in incidents_raw if r["state"] not in _TERMINAL_STATES
        )
        active_alerts_count = len(alerts_view)

        return {
            "autonomy_on": governance._is_autonomy_on(pol),
            "ai_provider": ai_provider,
            "adaption_platform": {
                "status": platform_status,
                "providers": provider_breakdown,
            },
            "ai_evaluation": ai_evaluation,
            "services": services_view,
            "alerts": alerts_view,
            "incidents": incidents_view,
            "cluster_pods": cluster_pods,
            "working_pods": working_pods,
            "total_pods": total_pods,
            "cluster_health": cluster_health,
            "active_incidents_count": active_incidents_count,
            "active_alerts_count": active_alerts_count,
            "pending_approvals": [
                {
                    "id": int(r["id"]),
                    "incident_id": int(r["incident_id"]),
                    "type": str(r["type"]),
                    "target": str(r["target"]),
                    "service": str(r["service"]),
                    "risk": str(r["risk"]),
                    "expires_in_s": max(0, int(float(r["expires_at"]) - time.time())) if r["expires_at"] is not None else None,
                }
                for r in pending_raw
            ],
            "selected_incident_id": detail["id"] if detail else None,
            "detail": detail,
            "svg": self._build_svg_model(include_faults=True),
            "svg_clean": self._build_svg_model(include_faults=False),
        }

    def _eval_unavailable(
        self,
        quality: dict[str, str] | None = None,
        error: str | None = None,
    ) -> dict[str, Any]:
        return {
            "available": False,
            "path": rca.redact(str(self.eval_adaption_path)),
            "quality": quality,
            "error": error,
        }

    def _build_ai_evaluation_view(self, platform_status: dict[str, Any]) -> dict[str, Any]:
        """Load /data/eval_adaption.json and build server-side SVG chart + confusion table models."""
        quality: dict[str, str] | None = None
        try:
            file_exists = self.eval_adaption_path.is_file()
            eval_data: dict[str, Any] | None = None
            malformed = False
            if file_exists:
                try:
                    loaded = json.loads(self.eval_adaption_path.read_text(encoding="utf-8"))
                    if isinstance(loaded, dict):
                        eval_data = loaded
                    else:
                        malformed = True
                except (OSError, ValueError):
                    malformed = True

            live_eval = platform_status.get("eval") if isinstance(platform_status, dict) else None
            raw_quality = None
            if (
                isinstance(live_eval, dict)
                and live_eval.get("available")
                and isinstance(live_eval.get("evaluation"), dict)
            ):
                raw_quality = live_eval["evaluation"]
            elif eval_data and isinstance(eval_data.get("dataset_quality"), dict):
                raw_quality = eval_data["dataset_quality"]

            if isinstance(raw_quality, dict):
                imp_f = _finite_float(raw_quality.get("improvement_percent"))
                if imp_f is not None:
                    imp_str = f"{imp_f:+.1f}%"
                elif raw_quality.get("improvement_percent") is not None:
                    imp_str = rca.redact(str(raw_quality.get("improvement_percent")))
                else:
                    imp_str = "-"
                quality = {
                    "status": rca.redact(str(raw_quality.get("status") or "-")),
                    "grade_before": rca.redact(str(raw_quality.get("grade_before") or "-")),
                    "grade_after": rca.redact(str(raw_quality.get("grade_after") or "-")),
                    "score_before": rca.redact(
                        str(raw_quality.get("score_before"))
                        if raw_quality.get("score_before") is not None
                        else "-"
                    ),
                    "score_after": rca.redact(
                        str(raw_quality.get("score_after"))
                        if raw_quality.get("score_after") is not None
                        else "-"
                    ),
                    "improvement": imp_str,
                }

            if malformed:
                return self._eval_unavailable(quality, "Evaluation data is malformed.")
            if not eval_data:
                return self._eval_unavailable(quality, None)

            for count_key in ("sample_size", "correct", "total"):
                if count_key in eval_data and eval_data[count_key] is not None:
                    cnt = _finite_int(eval_data[count_key])
                    if cnt is None or cnt < 0:
                        return self._eval_unavailable(quality, "Evaluation data has invalid counts.")

            overall_acc = 0.0
            if "overall_accuracy" in eval_data and eval_data["overall_accuracy"] is not None:
                parsed_acc = _finite_float(eval_data["overall_accuracy"])
                if parsed_acc is None:
                    return self._eval_unavailable(quality, "Evaluation data has invalid accuracy.")
                overall_acc = parsed_acc

            # 1. Accuracy per expected action SVG bar chart
            per_action_raw = eval_data.get("per_action")
            if "per_action" in eval_data and per_action_raw is not None:
                if not isinstance(per_action_raw, dict):
                    return self._eval_unavailable(quality, "Evaluation data has invalid per_action.")
                per_action = per_action_raw
            else:
                per_action = {}

            max_bar_w = 190
            acc_bars: list[dict[str, Any]] = []
            for idx, (action_name, stats) in enumerate(per_action.items()):
                if not isinstance(stats, dict):
                    return self._eval_unavailable(quality, "Evaluation data has invalid per_action row.")
                correct_n = _finite_int(stats.get("correct", 0))
                total_n = _finite_int(stats.get("total", 0))
                if correct_n is None or correct_n < 0 or total_n is None or total_n < 0:
                    return self._eval_unavailable(quality, "Evaluation data has invalid action counts.")
                if "accuracy" in stats and stats["accuracy"] is not None:
                    acc = _finite_float(stats["accuracy"])
                    if acc is None:
                        return self._eval_unavailable(quality, "Evaluation data has invalid action accuracy.")
                else:
                    acc = (correct_n / total_n) if total_n else 0.0
                acc = max(0.0, min(1.0, acc))
                pct = acc * 100.0
                color = "#22c55e" if acc >= 0.8 else ("#f59e0b" if acc >= 0.5 else "#ef4444")
                acc_bars.append(
                    {
                        "label": rca.redact(str(action_name)),
                        "y": 14 + idx * 36,
                        "bar_w": max(2, int(round(acc * max_bar_w))) if acc > 0 else 0,
                        "max_w": max_bar_w,
                        "color": color,
                        "pct_text": f"{pct:.1f}% ({correct_n}/{total_n})",
                    }
                )
            accuracy_svg = {
                "width": 490,
                "height": max(64, 14 + len(acc_bars) * 36 + 10),
                "bars": acc_bars,
            }

            # 2. Latency histogram SVG bar chart
            latencies: list[float] = []
            if "latencies_s" in eval_data:
                raw_latencies = eval_data.get("latencies_s")
                if not isinstance(raw_latencies, list):
                    return self._eval_unavailable(quality, "Evaluation data has invalid latencies_s.")
                for val in raw_latencies:
                    f = _finite_float(val)
                    if f is None or f < 0.0:
                        return self._eval_unavailable(quality, "Evaluation data has invalid latency sample.")
                    latencies.append(f)

            bins = [
                ("0-1s", 0.0, 1.0),
                ("1-2s", 1.0, 2.0),
                ("2-5s", 2.0, 5.0),
                ("5-10s", 5.0, 10.0),
                ("10s+", 10.0, float("inf")),
            ]
            counts = [sum(1 for x in latencies if lo <= x < hi) for _, lo, hi in bins]
            max_cnt = max(counts, default=0) or 1
            hist_bars: list[dict[str, Any]] = []
            chart_h = 96
            y_base = 126
            bar_w = 54
            gap = 18
            start_x = 28
            for idx, ((label, _, _), cnt) in enumerate(zip(bins, counts)):
                h = int(round((cnt / max_cnt) * chart_h)) if cnt > 0 else 0
                x = start_x + idx * (bar_w + gap)
                hist_bars.append(
                    {
                        "label": label,
                        "count": cnt,
                        "x": x,
                        "y": y_base - h,
                        "w": bar_w,
                        "h": h,
                        "label_x": x + bar_w // 2,
                    }
                )
            latency_svg = {
                "width": start_x * 2 + len(bins) * bar_w + (len(bins) - 1) * gap,
                "height": 162,
                "y_base": y_base,
                "bars": hist_bars,
            }

            # 3. Confusion table
            conf_raw = eval_data.get("confusion")
            if "confusion" in eval_data and conf_raw is not None:
                if not isinstance(conf_raw, dict):
                    return self._eval_unavailable(quality, "Evaluation data has invalid confusion table.")
                conf_dict = conf_raw
            else:
                conf_dict = {}

            preferred_cols = [
                "restart_container",
                "restart_container (<0.6)",
                "rollback_deployment",
                "escalate_to_human",
                "error",
            ]
            seen_cols: list[str] = []
            for c in preferred_cols:
                if any(isinstance(r, dict) and c in r for r in conf_dict.values()):
                    seen_cols.append(c)
            for r in conf_dict.values():
                if not isinstance(r, dict):
                    return self._eval_unavailable(quality, "Evaluation data has invalid confusion row.")
                for c in r:
                    cs = rca.redact(str(c))
                    if cs not in seen_cols:
                        seen_cols.append(cs)
            if not seen_cols:
                seen_cols = ["restart_container", "rollback_deployment", "error"]
            conf_rows: list[dict[str, Any]] = []
            for expected_act, row_map in conf_dict.items():
                cells: list[int] = []
                for col in seen_cols:
                    cell_val = row_map.get(col, 0)
                    cell_n = _finite_int(cell_val)
                    if cell_n is None or cell_n < 0:
                        return self._eval_unavailable(quality, "Evaluation data has invalid confusion count.")
                    cells.append(cell_n)
                conf_rows.append({"expected": rca.redact(str(expected_act)), "cells": cells})

            lat_sum = eval_data.get("latency_summary")
            if "latency_summary" in eval_data and lat_sum is not None:
                if not isinstance(lat_sum, dict):
                    return self._eval_unavailable(quality, "Evaluation data has invalid latency_summary.")
                lat_summary = lat_sum
                for lkey in ("mean_s", "p50_s", "p95_s", "max_s"):
                    if lkey in lat_summary and lat_summary[lkey] is not None:
                        lv = _finite_float(lat_summary[lkey])
                        if lv is None or lv < 0.0:
                            return self._eval_unavailable(quality, "Evaluation data has invalid latency summary.")
            else:
                lat_summary = {}

            return {
                "available": True,
                "path": rca.redact(str(self.eval_adaption_path)),
                "generated_at": rca.redact(str(eval_data.get("generated_at") or "-")),
                "model": rca.redact(str(eval_data.get("model") or "-")),
                "dataset_id": rca.redact(str(eval_data.get("dataset_id") or "-")),
                "sample_size": str(eval_data.get("sample_size") if eval_data.get("sample_size") is not None else "-"),
                "correct": str(eval_data.get("correct") if eval_data.get("correct") is not None else "-"),
                "total": str(eval_data.get("total") if eval_data.get("total") is not None else "-"),
                "overall_accuracy_pct": f"{max(0.0, min(1.0, overall_acc)) * 100.0:.1f}%",
                "mean_latency_s": _fmt_num(lat_summary.get("mean_s"), "s", digits=2),
                "p95_latency_s": _fmt_num(lat_summary.get("p95_s"), "s", digits=2),
                "accuracy_svg": accuracy_svg,
                "latency_svg": latency_svg,
                "confusion": {"columns": seen_cols, "rows": conf_rows},
                "quality": quality,
            }
        except Exception:
            return self._eval_unavailable(quality, "Evaluation data is unavailable.")

    def build_markdown_report(self, incident_id: int) -> str | None:
        """Render a Markdown incident report covering summary, RCA, evidence, actions, verification, MTTR."""
        with governance._DB_LOCK:
            inc_rows = db.query(self.conn, "SELECT * FROM incidents WHERE id = ?", (incident_id,))
            if not inc_rows:
                return None
            inc = inc_rows[0]
            ev_rows = db.query(
                self.conn, "SELECT * FROM evidence WHERE incident_id = ? ORDER BY id ASC", (incident_id,)
            )
            diag_rows = db.query(
                self.conn,
                "SELECT * FROM diagnosis WHERE incident_id = ? ORDER BY id DESC LIMIT 1",
                (incident_id,),
            )
            act_rows = db.query(
                self.conn, "SELECT * FROM actions WHERE incident_id = ? ORDER BY id ASC", (incident_id,)
            )
            tl_rows = db.query(
                self.conn, "SELECT * FROM timeline WHERE incident_id = ? ORDER BY id ASC", (incident_id,)
            )
            action_ids = [int(a["id"]) for a in act_rows]
            ver_rows = []
            if action_ids:
                placeholders = ", ".join("?" for _ in action_ids)
                ver_rows = db.query(
                    self.conn,
                    f"SELECT * FROM verifications WHERE action_id IN ({placeholders}) ORDER BY id ASC",
                    tuple(action_ids),
                )

        mttr_str = f"{float(inc['mttr_s']):.2f}s" if inc["mttr_s"] is not None else "open"
        lines = [
            f"# Incident #{inc['id']} Report",
            "",
            "## Summary",
            f"- **Service:** {inc['service']}",
            f"- **State:** {inc['state']}",
            f"- **Severity:** {inc['severity']}",
            f"- **Opened At:** {_fmt_ts(inc['opened_at'])}",
            f"- **Resolved At:** {_fmt_ts(inc['resolved_at'])}",
            f"- **MTTR:** {mttr_str}",
            f"- **AI Available:** {'yes' if inc['ai_available'] else 'no (rule fallback)'}",
            "",
            "## Root Cause",
        ]
        if diag_rows:
            dr = diag_rows[0]
            lines.extend(
                [
                    f"- **Diagnosis:** {rca.redact(str(dr['root_cause']))}",
                    f"- **Confidence:** {float(dr['confidence']):.2f}",
                    f"- **Consensus:** {'yes' if dr['consensus'] else 'no'}",
                    f"- **Citations Valid:** {'yes' if dr['citations_valid'] else 'no'}",
                    f"- **Recommended Action:** `{rca.redact(str(dr['recommended_action']))}`",
                ]
            )
            try:
                claims = json.loads(dr["claims_json"] or "[]")
            except json.JSONDecodeError:
                claims = []
            for c in claims if isinstance(claims, list) else []:
                if isinstance(c, dict):
                    eids = ", ".join(rca.redact(str(eid)) for eid in (c.get("evidence_ids") or []))
                    lines.append(f"  - Claim: {rca.redact(str(c.get('text', '')))} [{eids}]")
        else:
            lines.append("- No diagnosis recorded.")

        lines.extend(["", "## Evidence"])
        if ev_rows:
            for ev in ev_rows:
                lines.append(
                    f"- **[E{ev['id']}]** (`{rca.redact(str(ev['kind']))}`): {rca.redact(str(ev['content']))}"
                )
        else:
            lines.append("- None")

        lines.extend(["", "## Actions"])
        if act_rows:
            for a in act_rows:
                lines.append(
                    f"- Action #{a['id']}: `{rca.redact(str(a['type']))}` on `{rca.redact(str(a['target']))}` "
                    f"(risk={a['risk']}, status={a['status']}, approved_by={rca.redact(str(a['approved_by'])) if a['approved_by'] else '-'}, result={rca.redact(str(a['result'])) if a['result'] else '-'})"
                )
        else:
            lines.append("- None")

        lines.extend(["", "## Verification"])
        if ver_rows:
            for v in ver_rows:
                outcome = "PASSED" if v["passed"] else "FAILED"
                lines.append(
                    f"- Verification #{v['id']} (action #{v['action_id']}): **{outcome}**\n"
                    f"  - Before: `{rca.redact(str(v['before_json']))}`\n"
                    f"  - After: `{rca.redact(str(v['after_json']))}`"
                )
        else:
            lines.append("- None")

        lines.extend(["", "## Timeline"])
        for tl in tl_rows:
            lines.append(f"- {_fmt_ts(tl['ts'])}: {rca.redact(str(tl['event']))}")

        return "\n".join(lines) + "\n"

    def list_incidents_api(self) -> list[dict[str, Any]]:
        """Return JSON-serializable incident summaries for CLI scripts and evaluators."""
        with governance._DB_LOCK:
            inc_rows = db.query(self.conn, "SELECT * FROM incidents ORDER BY id DESC")
            pending_rows = db.query(
                self.conn,
                "SELECT id, incident_id FROM actions WHERE status = 'AWAITING_APPROVAL' ORDER BY id DESC",
            )
        pending_by_inc: dict[int, int] = {}
        for row in pending_rows:
            iid = int(row["incident_id"])
            pending_by_inc.setdefault(iid, int(row["id"]))

        out: list[dict[str, Any]] = []
        for r in inc_rows:
            item = dict(r)
            item["ai_available"] = bool(r["ai_available"])
            item["pending_action_id"] = pending_by_inc.get(int(r["id"]))
            out.append(item)
        return out

    def get_incident_api(self, incident_id: int) -> dict[str, Any] | None:
        """Return full JSON-serializable incident detail for API consumers."""
        with governance._DB_LOCK:
            inc_rows = db.query(self.conn, "SELECT * FROM incidents WHERE id = ?", (incident_id,))
            if not inc_rows:
                return None
            diag_rows = db.query(
                self.conn,
                "SELECT * FROM diagnosis WHERE incident_id = ? ORDER BY id DESC LIMIT 1",
                (incident_id,),
            )
            debate_rows = db.query(
                self.conn,
                "SELECT turn, agent, content_json, ts FROM debate WHERE incident_id = ? ORDER BY id ASC",
                (incident_id,),
            )
            act_rows = db.query(
                self.conn,
                "SELECT id, type, target, risk, status, approved_by, result, ts, expires_at "
                "FROM actions WHERE incident_id = ? ORDER BY id ASC",
                (incident_id,),
            )
            ver_rows = db.query(
                self.conn,
                "SELECT v.id, v.action_id, v.passed, v.before_json, v.after_json "
                "FROM verifications v "
                "JOIN actions a ON a.id = v.action_id "
                "WHERE a.incident_id = ? ORDER BY v.id DESC",
                (incident_id,),
            )
            ev_rows = db.query(
                self.conn,
                "SELECT id, kind, content, ts FROM evidence WHERE incident_id = ? ORDER BY id ASC",
                (incident_id,),
            )
            tl_rows = db.query(
                self.conn,
                "SELECT event, ts FROM timeline WHERE incident_id = ? ORDER BY id ASC",
                (incident_id,),
            )

        inc_dict = dict(inc_rows[0])
        inc_dict["ai_available"] = bool(inc_dict["ai_available"])
        diag_dict = dict(diag_rows[0]) if diag_rows else None
        if diag_dict is not None:
            diag_dict["consensus"] = bool(diag_dict["consensus"])
            diag_dict["citations_valid"] = bool(diag_dict["citations_valid"])
        verifs = [{**dict(v), "passed": bool(v["passed"])} for v in ver_rows]
        return {
            "incident": inc_dict,
            "diagnosis": _redact_value(diag_dict),
            "debate": _redact_value([dict(d) for d in debate_rows]),
            "actions": _redact_value([dict(a) for a in act_rows]),
            "verifications": _redact_value(verifs),
            "evidence": _redact_value([{**dict(e), "code": f"E{e['id']}"} for e in ev_rows]),
            "timeline": _redact_value([dict(t) for t in tl_rows]),
        }


def _make_engine(conn: sqlite3.Connection) -> "SentinelEngine":
    """Docker Compose backend by default; SENTINEL_BACKEND=k8s monitors a Kubernetes namespace."""
    if os.environ.get("SENTINEL_BACKEND", "docker").strip().lower() == "k8s":
        from sentinel import k8s

        cluster = k8s.Cluster.from_env()
        return SentinelEngine(
            conn,
            sample_fn=cluster.sample,
            logs_fn=cluster.logs,
            events_fn=cluster.events,
            deps_fn=cluster.dependencies,
            images_fn=cluster.image_tags,
            execute_fn=cluster.execute,
            replay_approved=False,
        )
    return SentinelEngine(conn, docker_client=_make_docker_client())


def _make_docker_client() -> Any:
    try:
        import docker

        return docker.from_env()
    except Exception as exc:
        logger.warning("Docker client unavailable (%s)", type(exc).__name__)
        return None


def create_app(
    *,
    conn: sqlite3.Connection | None = None,
    engine: SentinelEngine | None = None,
    enable_loop: bool = True,
) -> FastAPI:
    """Create and configure the FastAPI application for Project Sentinel."""
    templates = Jinja2Templates(directory=str(TEMPLATES_DIR))

    @asynccontextmanager
    async def lifespan(app_instance: FastAPI):
        owns_conn = False
        eng = getattr(app_instance.state, "engine", None)
        if eng is None:
            db_conn = conn
            if db_conn is None:
                db_path = os.environ.get("SENTINEL_DB", "sentinel.db")
                db_conn = db.connect(db_path)
                owns_conn = True
            eng = _make_engine(db_conn)
            app_instance.state.engine = eng
        if enable_loop:
            eng.start()
        try:
            yield
        finally:
            await asyncio.to_thread(eng.stop)
            if owns_conn:
                await asyncio.to_thread(eng.conn.close)

    fastapi_app = FastAPI(title="Project Sentinel", lifespan=lifespan)
    static_dir = Path(__file__).with_name("static")
    if static_dir.is_dir():
        fastapi_app.mount("/static", StaticFiles(directory=str(static_dir)), name="static")
    if engine is not None:
        fastapi_app.state.engine = engine
    elif conn is not None:
        fastapi_app.state.engine = SentinelEngine(conn)

    def _get_engine() -> SentinelEngine:
        eng = getattr(fastapi_app.state, "engine", None)
        if eng is None:
            db_path = os.environ.get("SENTINEL_DB", "sentinel.db")
            eng = _make_engine(db.connect(db_path))
            fastapi_app.state.engine = eng
        return eng

    @fastapi_app.get("/health")
    def health():
        return {"status": "ok"}

    @fastapi_app.get("/", response_class=HTMLResponse)
    def dashboard(request: Request, incident_id: int | None = Query(default=None)):
        eng = _get_engine()
        ctx = eng.build_dashboard_context(selected_incident_id=incident_id)
        ctx["pinned_incident_id"] = incident_id
        return templates.TemplateResponse(request, "index.html", ctx)

    @fastapi_app.get("/partials/dashboard", response_class=HTMLResponse)
    def dashboard_partial(request: Request, incident_id: int | None = Query(default=None)):
        eng = _get_engine()
        ctx = eng.build_dashboard_context(selected_incident_id=incident_id)
        ctx["is_partial"] = True
        return templates.TemplateResponse(request, "partials/dashboard.html", ctx)

    @fastapi_app.get("/api/incidents")
    def api_list_incidents():
        eng = _get_engine()
        return eng.list_incidents_api()

    @fastapi_app.get("/api/incidents/{incident_id}")
    def api_get_incident(incident_id: int):
        eng = _get_engine()
        data = eng.get_incident_api(incident_id)
        if data is None:
            raise HTTPException(status_code=404, detail="Incident not found")
        return data

    async def _handle_decide(request: Request, action_id: int, *, force_json: bool = False):
        eng = _get_engine()
        ctype = request.headers.get("content-type", "")
        raw_approve: Any = None
        token = request.headers.get("x-sentinel-token", "")

        if "application/json" in ctype:
            body = await request.json()
            if isinstance(body, dict):
                raw_approve = body.get("approve")
                token = str(body.get("token") or token)
        else:
            form = await request.form()
            raw_approve = form.get("approve")
            token = str(form.get("token") or token)

        if isinstance(raw_approve, bool):
            approve = raw_approve
        else:
            approve = str(raw_approve).strip().lower() in {"true", "1", "yes", "approve"}

        ok, inc_id = eng.decide_action(action_id, approve, token)
        if not ok:
            return JSONResponse(
                status_code=403,
                content={"ok": False, "detail": "Invalid token or action cannot be decided"},
            )

        if (
            force_json
            or "application/json" in request.headers.get("accept", "")
            or "application/json" in ctype
        ):
            return JSONResponse({"ok": True, "action_id": action_id, "approved": approve})

        target_url = f"/?incident_id={inc_id}" if inc_id is not None else "/"
        return RedirectResponse(url=target_url, status_code=303)

    @fastapi_app.post("/actions/{action_id}/decide")
    async def decide_action(request: Request, action_id: int):
        return await _handle_decide(request, action_id, force_json=False)

    @fastapi_app.post("/api/actions/{action_id}/decide")
    async def api_decide_action(request: Request, action_id: int):
        return await _handle_decide(request, action_id, force_json=True)

    async def _handle_reset_memory(request: Request, force_json: bool):
        ctype = request.headers.get("content-type", "")
        token = request.headers.get("x-sentinel-token", "")
        if "application/json" in ctype:
            body = await request.json()
            if isinstance(body, dict):
                token = str(body.get("token") or token)
        else:
            token = str((await request.form()).get("token") or token)
        expected = os.environ.get("SENTINEL_TOKEN", "")
        eng = _get_engine()
        authorised = bool(expected) and bool(token) and hmac.compare_digest(token, expected)
        result = (
            await asyncio.to_thread(adaption_client.reset_stack_memory)
            if authorised
            else {"ok": False, "error": "invalid token"}
        )
        with governance._DB_LOCK:
            governance._record_audit(
                eng.conn,
                actor="operator",
                action="reset_agentic_memory",
                target=rca.redact(os.environ.get("ADAPTION_STACK", "stack/sentinel-sre")),
                reason="live demo reset",
                outcome="ok" if result.get("ok") else str(result.get("error"))[:80],
                ts=time.time(),
            )
        status = 200 if result.get("ok") else (403 if not authorised else 502)
        if force_json or "application/json" in request.headers.get("accept", "") or "application/json" in ctype:
            return JSONResponse(status_code=status, content=result)
        if not result.get("ok"):
            return JSONResponse(status_code=status, content=result)
        return RedirectResponse(url="/?page=analytics", status_code=303)

    @fastapi_app.post("/adaption/reset-memory")
    async def reset_memory(request: Request):
        return await _handle_reset_memory(request, force_json=False)

    @fastapi_app.post("/api/adaption/reset-memory")
    async def api_reset_memory(request: Request):
        return await _handle_reset_memory(request, force_json=True)

    @fastapi_app.get("/incidents/{incident_id}/report")
    def download_report(incident_id: int):
        eng = _get_engine()
        md = eng.build_markdown_report(incident_id)
        if md is None:
            raise HTTPException(status_code=404, detail="Incident not found")
        return PlainTextResponse(
            content=md,
            media_type="text/markdown; charset=utf-8",
            headers={
                "Content-Disposition": f'attachment; filename="incident-{incident_id}-report.md"'
            },
        )

    return fastapi_app


app = create_app(
    enable_loop=os.environ.get("SENTINEL_DISABLE_LOOP", "").lower() not in {"1", "true", "yes"}
)
