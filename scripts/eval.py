#!/usr/bin/env python3
"""Automated evaluation runner for Project Sentinel (F1 x 3 and F2 x 3)."""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sqlite3
import statistics
import subprocess
import sys
import time
from typing import Any
import urllib.error
import urllib.request

ROOT = Path(__file__).resolve().parent.parent
TERMINAL_STATES = frozenset({"RESOLVED", "ESCALATED"})
F2_KEYWORDS = ("deploy", "image", "v2", "rollback", "error spike", "error rate", "500")


def load_dotenv(env_path: Path) -> None:
    """Load key=value pairs from .env into os.environ without overwriting existing vars."""
    if not env_path.is_file():
        return
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = val


def http_json(
    url: str,
    *,
    method: str = "GET",
    payload: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
    timeout: float = 10.0,
) -> Any:
    """Perform an HTTP request and decode a JSON response."""
    req_headers = dict(headers or {})
    data: bytes | None = None
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        req_headers.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8")
        return json.loads(raw) if raw else None


def get_incidents(sentinel_url: str) -> list[dict[str, Any]]:
    """Fetch incident summaries from GET /api/incidents."""
    data = http_json(f"{sentinel_url.rstrip('/')}/api/incidents", timeout=5.0)
    return list(data) if isinstance(data, list) else []


def decide_action(sentinel_url: str, action_id: int, approve: bool, token: str) -> Any:
    """Submit an action decision via POST /api/actions/{id}/decide."""
    return http_json(
        f"{sentinel_url.rstrip('/')}/api/actions/{action_id}/decide",
        method="POST",
        payload={"approve": approve, "token": token},
        timeout=15.0,
    )


def _fetch_db_details_local(db_path: str, incident_id: int) -> dict[str, Any]:
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5.0)
    conn.row_factory = sqlite3.Row
    try:
        return _query_details(conn, incident_id)
    finally:
        conn.close()


def _query_details(conn: sqlite3.Connection, incident_id: int) -> dict[str, Any]:
    inc = conn.execute("SELECT * FROM incidents WHERE id = ?", (incident_id,)).fetchone()
    diag = conn.execute(
        "SELECT * FROM diagnosis WHERE incident_id = ? ORDER BY id DESC LIMIT 1",
        (incident_id,),
    ).fetchone()
    debate = conn.execute(
        "SELECT turn, agent, ts FROM debate WHERE incident_id = ? ORDER BY id ASC",
        (incident_id,),
    ).fetchall()
    actions = conn.execute(
        "SELECT id, type, target, risk, status, approved_by, ts FROM actions WHERE incident_id = ? ORDER BY id ASC",
        (incident_id,),
    ).fetchall()
    verifs = conn.execute(
        "SELECT v.action_id, v.passed FROM verifications v "
        "JOIN actions a ON a.id = v.action_id "
        "WHERE a.incident_id = ? ORDER BY v.id DESC",
        (incident_id,),
    ).fetchall()
    return {
        "incident": dict(inc) if inc else None,
        "diagnosis": dict(diag) if diag else None,
        "debate": [dict(r) for r in debate],
        "actions": [dict(r) for r in actions],
        "verifications": [dict(r) for r in verifs],
    }


def _fetch_db_details_container(incident_id: int) -> dict[str, Any] | None:
    script = (
        "import json, sqlite3, sys; "
        "inc_id = int(sys.argv[1]); "
        "conn = sqlite3.connect('file:/data/sentinel.db?mode=ro', uri=True, timeout=5.0); "
        "conn.row_factory = sqlite3.Row; "
        "inc = conn.execute('SELECT * FROM incidents WHERE id = ?', (inc_id,)).fetchone(); "
        "diag = conn.execute('SELECT * FROM diagnosis WHERE incident_id = ? ORDER BY id DESC LIMIT 1', (inc_id,)).fetchone(); "
        "debate = conn.execute('SELECT turn, agent, ts FROM debate WHERE incident_id = ? ORDER BY id ASC', (inc_id,)).fetchall(); "
        "actions = conn.execute('SELECT id, type, target, risk, status, approved_by, ts FROM actions WHERE incident_id = ? ORDER BY id ASC', (inc_id,)).fetchall(); "
        "verifs = conn.execute('SELECT v.action_id, v.passed FROM verifications v JOIN actions a ON a.id = v.action_id WHERE a.incident_id = ? ORDER BY v.id DESC', (inc_id,)).fetchall(); "
        "print(json.dumps({"
        "'incident': dict(inc) if inc else None, "
        "'diagnosis': dict(diag) if diag else None, "
        "'debate': [dict(r) for r in debate], "
        "'actions': [dict(r) for r in actions], "
        "'verifications': [dict(r) for r in verifs]"
        "}))"
    )
    proc = subprocess.run(
        [
            "docker",
            "compose",
            "-p",
            "sentinel",
            "exec",
            "-T",
            "sentinel",
            "python3",
            "-c",
            script,
            str(incident_id),
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    if proc.returncode != 0 or not proc.stdout.strip():
        return None
    try:
        return json.loads(proc.stdout.strip())
    except json.JSONDecodeError:
        return None


def fetch_incident_details(sentinel_url: str, incident_id: int) -> dict[str, Any]:
    """Fetch detailed incident metadata from API if exposed, else read-only SQLite."""
    try:
        detail = http_json(f"{sentinel_url.rstrip('/')}/api/incidents/{incident_id}", timeout=5.0)
        if isinstance(detail, dict) and ("diagnosis" in detail or "actions" in detail):
            return detail
    except Exception:
        pass

    local_db = os.environ.get("SENTINEL_DB", "")
    if local_db and Path(local_db).is_file():
        try:
            return _fetch_db_details_local(local_db, incident_id)
        except Exception:
            pass

    container_details = _fetch_db_details_container(incident_id)
    if container_details is not None:
        return container_details
    return {}


def find_pending_action_id(
    sentinel_url: str,
    incident_summary: dict[str, Any],
    incident_id: int,
) -> int | None:
    """Resolve the AWAITING_APPROVAL action id for an incident."""
    if incident_summary.get("pending_action_id") is not None:
        return int(incident_summary["pending_action_id"])
    for act in incident_summary.get("actions") or []:
        if act.get("status") == "AWAITING_APPROVAL" and act.get("id") is not None:
            return int(act["id"])

    details = fetch_incident_details(sentinel_url, incident_id)
    for act in reversed(details.get("actions") or []):
        if act.get("status") == "AWAITING_APPROVAL" and act.get("id") is not None:
            return int(act["id"])
    return None


def wait_for_api(api_url: str, expected_version: str | None = None, timeout_s: float = 60.0) -> None:
    """Wait until the managed api service /health returns 200 (and matches version if given)."""
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        try:
            data = http_json(f"{api_url.rstrip('/')}/health", timeout=3.0)
            if isinstance(data, dict) and data.get("status") == "ok":
                if expected_version is None or data.get("version") == expected_version:
                    return
        except Exception:
            pass
        time.sleep(2.0)
    raise RuntimeError(f"api at {api_url} did not become healthy (expected_version={expected_version})")


def deploy_api_tag(api_url: str, tag: str) -> None:
    """Switch the sentinel.managed=true api container to the specified image tag."""
    env = os.environ.copy()
    env["API_TAG"] = tag
    subprocess.run(
        ["docker", "compose", "-p", "sentinel", "up", "-d", "--no-deps", "api"],
        cwd=ROOT,
        env=env,
        check=True,
        capture_output=True,
        text=True,
        timeout=90,
    )
    wait_for_api(api_url, expected_version=tag)


def ensure_clean_api_v1(api_url: str) -> None:
    """Ensure api is healthy on v1 before starting a run."""
    try:
        health = http_json(f"{api_url.rstrip('/')}/health", timeout=3.0)
        if isinstance(health, dict) and health.get("version") == "v1":
            return
    except Exception:
        pass
    print("[eval] Resetting managed service api to v1...")
    deploy_api_tag(api_url, "v1")


def matches_expected_root_cause(fault: str, root_cause: str) -> bool:
    """Check whether diagnosed root_cause matches the expected fault label."""
    rc = root_cause.lower()
    if fault == "F1":
        return "cpu" in rc or "burn_cpu" in rc
    if fault == "F2":
        return any(kw in rc for kw in F2_KEYWORDS)
    return False


def run_single(
    *,
    run_idx: int,
    fault: str,
    sentinel_url: str,
    api_url: str,
    token: str,
    baseline_wait_s: float,
    timeout_s: float,
) -> dict[str, Any]:
    """Execute one fault injection run and collect evaluation metrics."""
    ensure_clean_api_v1(api_url)

    # Wait briefly if any prior incident is still finishing.
    settle_deadline = time.monotonic() + 30.0
    while time.monotonic() < settle_deadline:
        existing = get_incidents(sentinel_url)
        if not any(item.get("state") not in TERMINAL_STATES for item in existing):
            break
        time.sleep(2.0)

    prev_max_id = max((int(item["id"]) for item in get_incidents(sentinel_url)), default=0)
    print(f"[eval] Run #{run_idx} ({fault}): waiting {baseline_wait_s:.0f}s for baseline...")
    time.sleep(baseline_wait_s)

    if fault == "F1":
        print(f"[eval] Run #{run_idx} (F1): injecting CPU fault via POST /fault/cpu...")
        fault_ts = time.time()
        http_json(
            f"{api_url.rstrip('/')}/fault/cpu",
            method="POST",
            headers={"X-Sentinel-Token": token},
            timeout=10.0,
        )
    else:
        print(f"[eval] Run #{run_idx} (F2): deploying api:v2...")
        fault_ts = time.time()
        deploy_api_tag(api_url, "v2")

    inc_id: int | None = None
    detect_ts: float | None = None
    last_state: str | None = None
    final_summary: dict[str, Any] = {}
    auto_approved = False
    timed_out = False

    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        incidents = get_incidents(sentinel_url)
        match: dict[str, Any] | None = None
        if inc_id is None:
            newer = [item for item in incidents if int(item["id"]) > prev_max_id]
            if newer:
                match = min(newer, key=lambda x: int(x["id"]))
                inc_id = int(match["id"])
                detect_ts = time.time()
        else:
            for item in incidents:
                if int(item["id"]) == inc_id:
                    match = item
                    break

        if match is not None:
            final_summary = match
            state = str(match.get("state", ""))
            if state != last_state:
                print(f"[eval] Run #{run_idx} ({fault}): incident #{inc_id} -> {state}")
                last_state = state

            if fault == "F2" and state == "AWAITING_APPROVAL" and not auto_approved:
                action_id = find_pending_action_id(sentinel_url, match, inc_id)
                if action_id is not None:
                    print(
                        f"[eval] Auto-approving action #{action_id} for incident #{inc_id} "
                        f"({fault}) in eval mode"
                    )
                    try:
                        decide_action(sentinel_url, action_id, True, token)
                        auto_approved = True
                    except Exception as exc:
                        print(f"[eval] Warning: auto-approve request failed for action #{action_id}: {exc}")

            if state in TERMINAL_STATES:
                break

        time.sleep(2.0)
    else:
        timed_out = True
        print(f"[eval] Run #{run_idx} ({fault}): timed out after {timeout_s:.0f}s")

    details = fetch_incident_details(sentinel_url, inc_id) if inc_id is not None else {}
    inc_row = details.get("incident") or {}
    diag_row = details.get("diagnosis") or {}
    debate_rows = details.get("debate") or []
    verif_rows = details.get("verifications") or []

    opened_at = inc_row.get("opened_at")
    if opened_at is not None:
        time_to_detect_s = max(0.0, float(opened_at) - fault_ts)
    elif detect_ts is not None:
        time_to_detect_s = max(0.0, detect_ts - fault_ts)
    else:
        time_to_detect_s = None

    root_cause = str(diag_row.get("root_cause") or "")
    rca_match = matches_expected_root_cause(fault, root_cause) if root_cause else False
    citations_valid = (
        bool(diag_row.get("citations_valid")) if "citations_valid" in diag_row else False
    )

    final_state = str(final_summary.get("state") or inc_row.get("state") or ("TIMEOUT" if timed_out else "UNKNOWN"))
    expected_action = "restart_container" if fault == "F1" else "rollback_deployment"
    actions_by_id = {
        int(a["id"]): a for a in (details.get("actions") or []) if a.get("id") is not None
    }
    expected_action_verified = any(
        bool(v.get("passed"))
        and v.get("action_id") is not None
        and int(v["action_id"]) in actions_by_id
        and actions_by_id[int(v["action_id"])].get("type") == expected_action
        and actions_by_id[int(v["action_id"])].get("status") == "VERIFIED"
        for v in verif_rows
    )
    recovery_verified = (final_state == "RESOLVED") and expected_action_verified

    raw_mttr = final_summary.get("mttr_s")
    if raw_mttr is None:
        raw_mttr = inc_row.get("mttr_s")
    mttr_s = float(raw_mttr) if raw_mttr is not None else None

    ai_available = bool(inc_row.get("ai_available", 1)) if inc_row else None
    llm_latency_s: float | None = None
    if debate_rows and opened_at is not None:
        last_debate_ts = max(float(r["ts"]) for r in debate_rows if r.get("ts") is not None)
        llm_latency_s = max(0.0, last_debate_ts - float(opened_at))

    return {
        "run": run_idx,
        "fault": fault,
        "incident_id": inc_id,
        "state": final_state,
        "time_to_detect_s": time_to_detect_s,
        "root_cause": root_cause or "N/A",
        "rca_match": rca_match,
        "citations_valid": citations_valid,
        "recovery_verified": recovery_verified,
        "mttr_s": mttr_s,
        "llm_latency_s": llm_latency_s,
        "ai_available": ai_available,
        "auto_approved": auto_approved,
    }


def _fmt_num(val: float | None, suffix: str = "s") -> str:
    return f"{val:.2f}{suffix}" if val is not None else "N/A"


def _summarize(rows: list[dict[str, Any]]) -> dict[str, str]:
    n = len(rows)
    if n == 0:
        return {
            "count": "0",
            "ttd_mean": "N/A",
            "ttd_max": "N/A",
            "rca_rate": "N/A",
            "cite_rate": "N/A",
            "verif_rate": "N/A",
            "mttr_mean": "N/A",
            "mttr_max": "N/A",
            "llm_mean": "N/A",
            "llm_max": "N/A",
        }
    ttds = [r["time_to_detect_s"] for r in rows if r["time_to_detect_s"] is not None]
    mttrs = [r["mttr_s"] for r in rows if r["mttr_s"] is not None]
    llms = [r["llm_latency_s"] for r in rows if r["llm_latency_s"] is not None]
    rca_ok = sum(1 for r in rows if r["rca_match"])
    cite_ok = sum(1 for r in rows if r["citations_valid"])
    verif_ok = sum(1 for r in rows if r["recovery_verified"])
    return {
        "count": str(n),
        "ttd_mean": _fmt_num(statistics.mean(ttds) if ttds else None),
        "ttd_max": _fmt_num(max(ttds) if ttds else None),
        "rca_rate": f"{(100.0 * rca_ok / n):.1f}% ({rca_ok}/{n})",
        "cite_rate": f"{(100.0 * cite_ok / n):.1f}% ({cite_ok}/{n})",
        "verif_rate": f"{(100.0 * verif_ok / n):.1f}% ({verif_ok}/{n})",
        "mttr_mean": _fmt_num(statistics.mean(mttrs) if mttrs else None),
        "mttr_max": _fmt_num(max(mttrs) if mttrs else None),
        "llm_mean": _fmt_num(statistics.mean(llms) if llms else None),
        "llm_max": _fmt_num(max(llms) if llms else None),
    }


def render_report(results: list[dict[str, Any]], *, model: str, f1_runs: int, f2_runs: int) -> str:
    """Render docs/evaluation.md Markdown from measured evaluation runs."""
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    f1_rows = [r for r in results if r["fault"] == "F1"]
    f2_rows = [r for r in results if r["fault"] == "F2"]

    lines = [
        "# Project Sentinel Evaluation Report",
        "",
        f"- **Generated:** {now_iso}",
        f"- **Model:** `{model}`",
        f"- **Suite:** F1 x {f1_runs}, F2 x {f2_runs}",
        "- **Eval mode note:** F2 `AWAITING_APPROVAL` actions were auto-approved via `POST /api/actions/{id}/decide` and logged.",
        "- **LLM latency definition:** Elapsed time from incident `opened_at` to completion of the final recorded `debate` turn.",
        "",
        "## Summary",
        "",
        "| Group | Runs | Mean TTD | Max TTD | Root Cause Match | Citation Validity | Recovery Verified | Mean MTTR | Max MTTR | Mean LLM Latency | Max LLM Latency |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for label, subset in (("F1 (CPU burn)", f1_rows), ("F2 (Bad deploy v2)", f2_rows), ("Overall", results)):
        s = _summarize(subset)
        lines.append(
            f"| {label} | {s['count']} | {s['ttd_mean']} | {s['ttd_max']} | "
            f"{s['rca_rate']} | {s['cite_rate']} | {s['verif_rate']} | "
            f"{s['mttr_mean']} | {s['mttr_max']} | {s['llm_mean']} | {s['llm_max']} |"
        )

    lines.extend(
        [
            "",
            "## Per-Run Results",
            "",
            "| Run | Fault | Incident ID | State | Time to Detect | Root Cause | RCA Match | Citations Valid | Recovery Verified | MTTR | LLM Latency | AI Available | Auto-Approved |",
            "|---:|---|---:|---|---:|---|---|---|---|---:|---:|---|---|",
        ]
    )
    for r in results:
        inc_str = str(r["incident_id"]) if r["incident_id"] is not None else "N/A"
        rc_clean = r["root_cause"].replace("|", "\\|").replace("\n", " ")
        ai_str = "N/A" if r["ai_available"] is None else ("yes" if r["ai_available"] else "no")
        lines.append(
            f"| {r['run']} | {r['fault']} | {inc_str} | {r['state']} | "
            f"{_fmt_num(r['time_to_detect_s'])} | {rc_clean} | "
            f"{'yes' if r['rca_match'] else 'no'} | {'yes' if r['citations_valid'] else 'no'} | "
            f"{'yes' if r['recovery_verified'] else 'no'} | {_fmt_num(r['mttr_s'])} | "
            f"{_fmt_num(r['llm_latency_s'])} | {ai_str} | {'yes' if r['auto_approved'] else 'no'} |"
        )
    lines.append("")
    return "\n".join(lines)


def main() -> int:
    load_dotenv(ROOT / ".env")
    parser = argparse.ArgumentParser(description="Run Project Sentinel F1/F2 evaluation suite.")
    parser.add_argument("--f1-runs", type=int, default=3, help="Number of F1 runs (default: 3)")
    parser.add_argument("--f2-runs", type=int, default=3, help="Number of F2 runs (default: 3)")
    parser.add_argument("--sentinel-url", default=os.environ.get("SENTINEL_URL", "http://localhost:8080"))
    parser.add_argument("--api-url", default=os.environ.get("API_URL", "http://localhost:8000"))
    parser.add_argument("--output", default=str(ROOT / "docs" / "evaluation.md"))
    parser.add_argument("--baseline-wait", type=float, default=75.0)
    parser.add_argument("--cool-down", type=float, default=15.0)
    parser.add_argument("--timeout", type=float, default=240.0)
    args = parser.parse_args()

    token = os.environ.get("SENTINEL_TOKEN", "")
    if not token:
        print("Error: SENTINEL_TOKEN must be set (e.g. in .env).", file=sys.stderr)
        return 1

    try:
        get_incidents(args.sentinel_url)
        wait_for_api(args.api_url, timeout_s=30.0)
    except Exception as exc:
        print(f"Error: stack is not reachable ({exc}). Run 'make up' first.", file=sys.stderr)
        return 1

    schedule = ["F1"] * args.f1_runs + ["F2"] * args.f2_runs
    results: list[dict[str, Any]] = []

    print(f"[eval] Starting steady load against {args.api_url}/work...")
    load_proc = subprocess.Popen(
        ["bash", str(ROOT / "scripts" / "load.sh"), f"{args.api_url.rstrip('/')}/work"],
        cwd=ROOT,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        for idx, fault in enumerate(schedule, start=1):
            res = run_single(
                run_idx=idx,
                fault=fault,
                sentinel_url=args.sentinel_url,
                api_url=args.api_url,
                token=token,
                baseline_wait_s=args.baseline_wait,
                timeout_s=args.timeout,
            )
            results.append(res)
            if idx < len(schedule) and args.cool_down > 0:
                time.sleep(args.cool_down)
    finally:
        load_proc.terminate()
        try:
            load_proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            load_proc.kill()
        try:
            ensure_clean_api_v1(args.api_url)
        except Exception:
            pass

    model = os.environ.get("OLLAMA_MODEL", "qwen3.5:4b")
    report = render_report(results, model=model, f1_runs=args.f1_runs, f2_runs=args.f2_runs)
    out_path = Path(args.output)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(report, encoding="utf-8")
    print(f"[eval] Wrote evaluation report to {out_path}")

    all_passed = all(r["recovery_verified"] for r in results) and len(results) == len(schedule)
    return 0 if all_passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
