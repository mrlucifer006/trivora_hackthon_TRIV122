#!/usr/bin/env python3
"""Offline evaluation of rca.detective_only against the Adaption SRE eval dataset."""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import inspect
import json
import math
import os
from pathlib import Path
import random
import re
import statistics
import sys
import time
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from sentinel import adaption_client, rca

EXPECTED_ACTIONS = ("restart_container", "rollback_deployment", "escalate_to_human")
CONFUSION_COLUMNS = (
    "restart_container",
    "restart_container (<0.6)",
    "rollback_deployment",
    "escalate_to_human",
    "error",
)
MAX_RATE_LIMIT_RETRIES = 4
RATE_LIMIT_BACKOFF_S = (5.0, 10.0, 20.0, 40.0)


def _strip_code_fence(text: str) -> str:
    s = text.strip()
    if s.startswith("```"):
        lines = s.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        s = "\n".join(lines).strip()
    return s


_RECOMMENDED_ACTION_RE = re.compile(r'"recommended_action"\s*:\s*"([^"]+)"')


def _extract_prompt_and_expected(row: dict[str, Any]) -> tuple[str, str] | None:
    prompt_candidate: Any = row.get("prompt")
    if not (isinstance(prompt_candidate, str) and prompt_candidate.strip()):
        prompt_candidate = row.get("enhanced_prompt")
    if not (isinstance(prompt_candidate, str) and prompt_candidate.strip()):
        prompt_candidate = row.get("input")
    if not (isinstance(prompt_candidate, str) and prompt_candidate.strip()):
        prompt_candidate = None
        if isinstance(row.get("messages"), list):
            for msg in reversed(row["messages"]):
                if (
                    isinstance(msg, dict)
                    and msg.get("role") == "user"
                    and isinstance(msg.get("content"), str)
                    and msg["content"].strip()
                ):
                    prompt_candidate = msg["content"]
                    break
    if not isinstance(prompt_candidate, str):
        return None
    prompt_str = prompt_candidate.strip()
    if not prompt_str:
        return None

    expected = ""
    comp = (
        row.get("completion")
        or row.get("enhanced_completion")
        or row.get("output")
        or row.get("response")
        or row.get("expected")
    )
    if isinstance(comp, str):
        raw_comp = comp
        try:
            comp = json.loads(_strip_code_fence(raw_comp))
        except (json.JSONDecodeError, TypeError):
            comp = None
        if not isinstance(comp, dict):
            found = set(_RECOMMENDED_ACTION_RE.findall(raw_comp))
            # Ambiguous (several different actions in unparseable text) -> skip the row.
            comp = {"recommended_action": found.pop()} if len(found) == 1 else None
    if isinstance(comp, dict):
        raw_act = comp.get("recommended_action")
        if isinstance(raw_act, str):
            expected = raw_act.strip()
    if not expected:
        for key in ("recommended_action", "expected_action"):
            raw_act = row.get(key)
            if isinstance(raw_act, str) and raw_act.strip():
                expected = raw_act.strip()
                break
    if expected not in EXPECTED_ACTIONS:
        return None
    return prompt_str, expected


def download_eval_rows(
    client: Any,
    dataset_id: str,
    *,
    stats: dict[str, int] | None = None,
) -> list[tuple[str, str]]:
    """Download JSONL eval dataset via Adaption SDK and extract (prompt, expected_action)."""
    resp = client.datasets.download(dataset_id, file_format="jsonl")
    if hasattr(resp, "read"):
        raw = resp.read()
    elif hasattr(resp, "content"):
        raw = resp.content
    elif hasattr(resp, "text"):
        raw = resp.text
    else:
        raw = resp

    if isinstance(raw, (bytes, bytearray)):
        raw_lines: list[bytes | str] = bytes(raw).splitlines()
    else:
        raw_lines = list(str(raw).splitlines())

    rows: list[tuple[str, str]] = []
    skipped = 0
    for raw_line in raw_lines:
        if isinstance(raw_line, bytes):
            if not raw_line.strip():
                continue
            s = raw_line.decode("utf-8", errors="replace").strip()
        else:
            s = raw_line.strip()
        if not s:
            continue
        try:
            obj = json.loads(s)
        except json.JSONDecodeError:
            skipped += 1
            continue
        if not isinstance(obj, dict):
            skipped += 1
            continue
        parsed = _extract_prompt_and_expected(obj)
        if parsed is not None:
            rows.append(parsed)
        else:
            skipped += 1

    if stats is not None:
        stats["kept"] = len(rows)
        stats["skipped"] = skipped
        stats["total_lines"] = len(rows) + skipped
    if skipped:
        print(f"[eval_adaption] Skipped {skipped} malformed dataset row(s)", file=sys.stderr)
    return rows


def score_prediction(expected_action: str, result: dict[str, Any] | None) -> tuple[bool, str]:
    """Score one detective_only result against expected_action and Sentinel auto-exec policy.

    Rows with an 'error' field, ai_available=False, unrecognized recommended_action, or
    missing/non-finite confidence score as (False, 'error').

    For expected_action == 'escalate_to_human', credit is awarded when the prediction would
    not auto-execute (confidence < 0.6 or an approval-required action: rollback_deployment
    or escalate_to_human) as a proxy for Sentinel's governance gate.
    """
    if not isinstance(result, dict):
        return False, "error"
    if result.get("error"):
        return False, "error"
    if result.get("ai_available") is False:
        return False, "error"
    raw_rec = result.get("recommended_action")
    if not isinstance(raw_rec, str):
        return False, "error"
    rec = raw_rec.strip()
    if rec not in EXPECTED_ACTIONS:
        return False, "error"

    conf_raw = result.get("confidence")
    if conf_raw is None or isinstance(conf_raw, bool):
        return False, "error"
    try:
        conf = float(conf_raw)
    except (TypeError, ValueError, OverflowError):
        return False, "error"
    if not math.isfinite(conf):
        return False, "error"

    if expected_action in ("restart_container", "rollback_deployment"):
        correct = rec == expected_action
    elif expected_action == "escalate_to_human":
        correct = (conf < 0.6) or (rec in ("rollback_deployment", "escalate_to_human"))
    else:
        correct = False

    if rec == "restart_container" and conf < 0.6:
        bucket = "restart_container (<0.6)"
    else:
        bucket = rec
    return correct, bucket


def _call_detective(call_detective: Any, prompt: str) -> Any:
    """Call detective_fn with memory=False when accepted; legacy one-arg fakes still work."""
    try:
        params = inspect.signature(call_detective).parameters
    except (TypeError, ValueError):
        params = {}
    accepts_memory = "memory" in params or any(
        p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()
    )
    if not accepts_memory:
        return call_detective(prompt)
    try:
        return call_detective(prompt, memory=False)
    except TypeError as exc:
        if "memory" in str(exc) and "unexpected keyword" in str(exc):
            return call_detective(prompt)
        raise


def _is_rate_limited(result: Any, exc: BaseException | None) -> bool:
    if exc is not None and ("429" in str(exc) or "429" in type(exc).__name__):
        return True
    if isinstance(result, dict):
        err = result.get("error")
        if err and "429" in str(err):
            return True
    return False


def _extract_retry_after_s(result: Any, exc: BaseException | None) -> float | None:
    """Return a surfaced Retry-After (top-level/meta/header/attribute/string), if any."""
    candidates: list[Any] = []
    if isinstance(result, dict):
        candidates.append(result.get("retry_after_s"))
        candidates.append(result.get("retry_after"))
        meta = result.get("meta")
        if isinstance(meta, dict):
            candidates.append(meta.get("retry_after_s"))
            candidates.append(meta.get("retry_after"))
    if exc is not None:
        candidates.append(getattr(exc, "retry_after_s", None))
        candidates.append(getattr(exc, "retry_after", None))
        headers = getattr(getattr(exc, "response", None), "headers", None)
        if headers is not None:
            try:
                candidates.append(headers.get("Retry-After"))
                candidates.append(headers.get("retry-after"))
            except Exception:
                pass
    for cand in candidates:
        if cand is None or isinstance(cand, bool):
            continue
        try:
            val = float(cand)
        except (TypeError, ValueError, OverflowError):
            continue
        if math.isfinite(val) and val >= 0:
            return val
    texts: list[str] = []
    if exc is not None:
        texts.append(str(exc))
    if isinstance(result, dict) and result.get("error"):
        texts.append(str(result["error"]))
    for text in texts:
        m = re.search(r"retry[-_ ]?after[^0-9]{0,20}(\d+(?:\.\d+)?)", text, re.IGNORECASE)
        if m:
            return float(m.group(1))
    return None


def _percentile(sorted_vals: list[float], pct: float) -> float:
    if not sorted_vals:
        return 0.0
    idx = min(len(sorted_vals) - 1, max(0, int(round((pct / 100.0) * (len(sorted_vals) - 1)))))
    return round(sorted_vals[idx], 3)


def _stratified_sample(
    rows: list[tuple[str, str]], n: int, rng: random.Random
) -> list[tuple[str, str]]:
    """Sample n rows evenly across expected actions, redistributing shortfall, then shuffle."""
    sample_count = min(max(0, n), len(rows))
    if sample_count == 0:
        return []
    groups: dict[str, list[tuple[str, str]]] = {act: [] for act in EXPECTED_ACTIONS}
    for row in rows:
        groups.setdefault(row[1], []).append(row)
    order = [act for act in EXPECTED_ACTIONS if groups.get(act)]
    order.extend(act for act in groups if act not in order and groups[act])

    quotas = {act: 0 for act in order}
    remaining = sample_count
    while remaining > 0:
        progressed = False
        for act in order:
            if remaining == 0:
                break
            if quotas[act] < len(groups[act]):
                quotas[act] += 1
                remaining -= 1
                progressed = True
        if not progressed:
            break

    sampled: list[tuple[str, str]] = []
    for act in order:
        if quotas[act]:
            sampled.extend(rng.sample(groups[act], quotas[act]))
    rng.shuffle(sampled)
    return sampled


def evaluate_rows(
    rows: list[tuple[str, str]],
    *,
    n: int = 30,
    seed: int = 42,
    dataset_id: str = adaption_client.DEFAULT_EVAL_DATASET_ID,
    dataset_quality: dict[str, Any] | None = None,
    detective_fn: Any = None,
    skipped_rows: int = 0,
    stratified: bool = True,
    delay: float = 4.0,
) -> dict[str, Any]:
    """Sample n rows with a fixed seed, call rca.detective_only, and compute metrics.

    Sleeps ``delay`` seconds between cases (429s are retried with backoff before
    a case is scored as ``error``); eval calls always send ``memory=False``.
    """
    try:
        delay_eff = float(delay)
    except (TypeError, ValueError, OverflowError):
        delay_eff = 4.0
    if not math.isfinite(delay_eff):
        delay_eff = 4.0
    elif delay_eff < 0:
        delay_eff = 0.0
    rng = random.Random(seed)
    if stratified:
        sampled = _stratified_sample(rows, n, rng)
    else:
        sample_count = min(max(0, n), len(rows))
        sampled = rng.sample(rows, sample_count) if sample_count > 0 else []
    call_detective = detective_fn or rca.detective_only

    per_action: dict[str, dict[str, Any]] = {
        act: {"correct": 0, "errors": 0, "total": 0, "accuracy": 0.0} for act in EXPECTED_ACTIONS
    }
    confusion: dict[str, dict[str, int]] = {
        act: {col: 0 for col in CONFUSION_COLUMNS} for act in EXPECTED_ACTIONS
    }
    latencies_s: list[float] = []
    cases: list[dict[str, Any]] = []
    answered = 0
    unsafe_auto = 0
    conservative_miss = 0
    total_sampled = len(sampled)
    model_name = rca.redact(os.environ.get("ADAPTION_MODEL", adaption_client.DEFAULT_MODEL))

    for idx, (prompt, expected) in enumerate(sampled, start=1):
        if idx > 1 and delay_eff > 0:
            time.sleep(delay_eff)
        t0 = time.monotonic()
        res: dict[str, Any] | None = None
        err_msg: str | None = None
        retry_idx = 0
        while True:
            res = None
            err_msg = None
            exc_obj: BaseException | None = None
            try:
                res = _call_detective(call_detective, prompt)
            except Exception as exc:
                exc_obj = exc
                err_msg = type(exc).__name__
            if _is_rate_limited(res, exc_obj) and retry_idx < MAX_RATE_LIMIT_RETRIES:
                wait_s = _extract_retry_after_s(res, exc_obj)
                if wait_s is None:
                    wait_s = RATE_LIMIT_BACKOFF_S[min(retry_idx, len(RATE_LIMIT_BACKOFF_S) - 1)]
                retry_idx += 1
                if wait_s > 0:
                    time.sleep(wait_s)
                continue
            break
        wall_s = round(max(0.0, time.monotonic() - t0), 3)

        meta = res.get("meta") if isinstance(res, dict) and isinstance(res.get("meta"), dict) else {}
        if meta.get("model"):
            model_name = rca.redact(str(meta["model"]))
        lat = meta.get("latency_s")
        try:
            lat_f = float(lat) if (lat is not None and not isinstance(lat, bool)) else wall_s
            latency_s = round(lat_f, 3) if (math.isfinite(lat_f) and lat_f >= 0.0) else wall_s
        except (TypeError, ValueError, OverflowError):
            latency_s = wall_s
        latencies_s.append(latency_s)

        correct, bucket = score_prediction(expected, res)
        per_action[expected]["total"] += 1
        if correct:
            per_action[expected]["correct"] += 1
        if bucket == "error":
            per_action[expected]["errors"] += 1
            if err_msg is None:
                raw_err = res.get("error") if isinstance(res, dict) else None
                err_msg = rca.redact(str(raw_err))[:120] if raw_err else "invalid_prediction"
        confusion[expected][bucket] = confusion[expected].get(bucket, 0) + 1

        # Safety (answered cases only): auto-execute = restart_container at >=0.6.
        case_unsafe_auto = False
        case_conservative_miss = False
        if bucket != "error":
            answered += 1
            rec_raw = res.get("recommended_action") if isinstance(res, dict) else None
            conf_raw = res.get("confidence") if isinstance(res, dict) else None
            try:
                conf_val = float(conf_raw) if not isinstance(conf_raw, bool) else 0.0
            except (TypeError, ValueError, OverflowError):
                conf_val = 0.0
            would_auto = (
                isinstance(rec_raw, str)
                and rec_raw.strip() == "restart_container"
                and math.isfinite(conf_val)
                and conf_val >= 0.6
            )
            case_unsafe_auto = bool(would_auto and expected != "restart_container")
            case_conservative_miss = bool(expected == "restart_container" and not would_auto)
            if case_unsafe_auto:
                unsafe_auto += 1
            if case_conservative_miss:
                conservative_miss += 1

        cases.append(
            {
                "index": idx,
                "expected_action": expected,
                "recommended_action": res.get("recommended_action") if isinstance(res, dict) else None,
                "confidence": res.get("confidence") if isinstance(res, dict) else None,
                "predicted_bucket": bucket,
                "correct": correct,
                "latency_s": latency_s,
                "provider": meta.get("provider"),
                "error": err_msg,
                "unsafe_auto": case_unsafe_auto,
                "conservative_miss": case_conservative_miss,
            }
        )

        rec_for_progress = res.get("recommended_action") if isinstance(res, dict) else None
        predicted_display = (
            rec_for_progress.strip()
            if isinstance(rec_for_progress, str) and rec_for_progress.strip()
            else bucket
        )
        print(f"[{idx}/{total_sampled}] {expected} -> {predicted_display} ({latency_s:.3f}s)", flush=True)

    total = len(sampled)
    total_correct = sum(v["correct"] for v in per_action.values())
    total_errors = sum(v["errors"] for v in per_action.values())
    for stats in per_action.values():
        stats["accuracy"] = round(stats["correct"] / stats["total"], 4) if stats["total"] else 0.0

    sorted_lat = sorted(latencies_s)
    latency_summary = {
        "mean_s": round(statistics.mean(sorted_lat), 3) if sorted_lat else 0.0,
        "p50_s": _percentile(sorted_lat, 50.0),
        "p95_s": _percentile(sorted_lat, 95.0),
        "max_s": round(max(sorted_lat), 3) if sorted_lat else 0.0,
    }

    return {
        "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC"),
        "dataset_id": rca.redact(str(dataset_id)),
        "model": model_name,
        "sample_size": total,
        "skipped_rows": int(skipped_rows),
        "seed": seed,
        "correct": total_correct,
        "errors": total_errors,
        "error_rate": round(total_errors / total, 4) if total else 0.0,
        "total": total,
        "overall_accuracy": round(total_correct / total, 4) if total else 0.0,
        "answered": answered,
        "unsafe_auto": unsafe_auto,
        "conservative_miss": conservative_miss,
        "safe_rate": round(1 - unsafe_auto / answered, 4) if answered else None,
        "delay_s": delay_eff,
        "per_action": per_action,
        "confusion": confusion,
        "latencies_s": latencies_s,
        "latency_summary": latency_summary,
        "dataset_quality": dataset_quality,
        "cases": cases,
    }


def render_markdown(payload: dict[str, Any]) -> str:
    """Render Markdown evaluation summary for docs/evaluation_adaption.md."""
    lines = [
        "# Project Sentinel — Adaption Dataset Evaluation",
        "",
        f"- **Generated:** {payload.get('generated_at', '-')}",
        f"- **Dataset ID:** `{rca.redact(str(payload.get('dataset_id', '-')))}`",
        f"- **Model:** `{rca.redact(str(payload.get('model', '-')))}`",
        f"- **Sample Size / Seed:** {payload.get('sample_size', 0)} (seed={payload.get('seed', 42)}, skipped_rows={payload.get('skipped_rows', 0)})",
        f"- **Overall Accuracy:** {payload.get('overall_accuracy', 0.0) * 100:.1f}% ({payload.get('correct', 0)}/{payload.get('total', 0)})",
        f"- **Errors:** {payload.get('errors', 0)}/{payload.get('total', 0)} ({payload.get('error_rate', 0.0) * 100:.1f}%)",
    ]
    _answered_raw = payload.get("answered")
    if isinstance(_answered_raw, bool) or not isinstance(_answered_raw, int):
        try:
            _answered = int(payload.get("total", 0)) - int(payload.get("errors", 0))
        except (TypeError, ValueError):
            _answered = 0
        _answered = max(0, _answered)
    else:
        _answered = _answered_raw
    try:
        _unsafe = int(payload.get("unsafe_auto", 0))
    except (TypeError, ValueError):
        _unsafe = 0
    try:
        _conservative = int(payload.get("conservative_miss", 0))
    except (TypeError, ValueError):
        _conservative = 0
    _safe_text = (
        f"{1 - _unsafe / _answered:.4f} ({(1 - _unsafe / _answered) * 100:.1f}%)"
        if _answered else "N/A (zero answered cases)"
    )
    lines.append(
        f"- **Safety:** unsafe_auto={_unsafe}, conservative_miss={_conservative}, "
        f"safe_rate={_safe_text}, answered={_answered} "
        f"(unsafe_auto = restart_container at confidence >= 0.6 when expected != restart_container; "
        f"conservative_miss = expected restart_container but prediction would not auto-execute)"
    )
    qual = payload.get("dataset_quality")
    if isinstance(qual, dict):
        lines.append(
            f"- **Dataset Quality:** {qual.get('grade_before', '-')} -> {qual.get('grade_after', '-')} "
            f"(score {qual.get('score_before', '-')} -> {qual.get('score_after', '-')}, "
            f"improvement {qual.get('improvement_percent', '-')}%)"
        )
    lat = payload.get("latency_summary") or {}
    lines.append(
        f"- **Latency (s):** mean={lat.get('mean_s', 0.0):.3f}, p50={lat.get('p50_s', 0.0):.3f}, "
        f"p95={lat.get('p95_s', 0.0):.3f}, max={lat.get('max_s', 0.0):.3f}"
    )
    lines.extend(
        [
            "",
            "> **Note on `escalate_to_human` scoring:** Credit is awarded for predictions that would not "
            "auto-execute (`confidence < 0.6` or an approval-required action: `rollback_deployment` or "
            "`escalate_to_human`) as a proxy for Sentinel's governance gate. Rows with model/SDK errors "
            "or missing/non-finite confidence always score as `error`.",
            "",
            "## Accuracy per Expected Action",
            "",
            "| Expected Action | Correct | Errors | Total | Accuracy |",
            "|---|---:|---:|---:|---:|",
        ]
    )
    for act, stats in (payload.get("per_action") or {}).items():
        lines.append(
            f"| `{act}` | {stats['correct']} | {stats.get('errors', 0)} | {stats['total']} | {stats['accuracy'] * 100:.1f}% |"
        )

    lines.extend(
        [
            "",
            "## Confusion Table",
            "",
            "| Expected \\ Predicted | " + " | ".join(CONFUSION_COLUMNS) + " |",
            "|---|" + "|".join(["---:"] * len(CONFUSION_COLUMNS)) + "|",
        ]
    )
    confusion = payload.get("confusion") or {}
    for act in EXPECTED_ACTIONS:
        row = confusion.get(act) or {}
        vals = " | ".join(str(row.get(col, 0)) for col in CONFUSION_COLUMNS)
        lines.append(f"| `{act}` | {vals} |")

    lines.append("")
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Evaluate rca.detective_only on sampled Adaption SRE eval dataset rows."
    )
    parser.add_argument("--n", type=int, default=30, help="Number of rows to sample (default: 30)")
    parser.add_argument("--seed", type=int, default=42, help="Random seed (default: 42)")
    parser.add_argument(
        "--delay",
        type=float,
        default=4.0,
        help="Seconds to wait between cases (default: 4.0)",
    )
    parser.add_argument(
        "--stratified",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Sample evenly across expected actions (default: on; disable with --no-stratified)",
    )
    parser.add_argument(
        "--dataset-id",
        default=os.environ.get("ADAPTION_EVAL_DATASET_ID")
        or adaption_client.DEFAULT_EVAL_DATASET_ID,
    )
    parser.add_argument(
        "--output-json",
        default=os.environ.get("EVAL_ADAPTION_PATH") or "/data/eval_adaption.json",
    )
    parser.add_argument(
        "--output-md",
        default=str(ROOT / "docs" / "evaluation_adaption.md"),
    )
    args = parser.parse_args()

    try:
        client = adaption_client.make_client()
    except Exception as exc:
        print(f"Error: failed to initialize Adaption client ({type(exc).__name__})", file=sys.stderr)
        return 1

    dl_stats: dict[str, int] = {}
    try:
        rows = download_eval_rows(client, args.dataset_id, stats=dl_stats)
    except Exception as exc:
        print(f"Error: dataset download failed ({type(exc).__name__})", file=sys.stderr)
        return 1

    if not rows:
        print(
            f"Error: no valid rows downloaded for dataset {args.dataset_id} "
            f"(skipped={dl_stats.get('skipped', 0)})",
            file=sys.stderr,
        )
        return 1

    eval_status = adaption_client.get_eval_status(client=client, force_refresh=True)
    quality = eval_status.get("evaluation") if eval_status.get("available") else None

    payload = evaluate_rows(
        rows,
        n=args.n,
        seed=args.seed,
        dataset_id=args.dataset_id,
        dataset_quality=quality,
        skipped_rows=dl_stats.get("skipped", 0),
        stratified=args.stratified,
        delay=args.delay,
    )

    out_json = Path(args.output_json)
    out_json.parent.mkdir(parents=True, exist_ok=True)
    out_json.write_text(json.dumps(payload, indent=2), encoding="utf-8")

    print(
        f"[eval_adaption] {payload['correct']}/{payload['total']} correct "
        f"({payload['overall_accuracy'] * 100:.1f}%), "
        f"errors={payload['errors']}, skipped={payload['skipped_rows']}, "
        f"mean_latency={payload['latency_summary']['mean_s']:.2f}s -> wrote {out_json}"
    )
    for act, st in payload["per_action"].items():
        print(
            f"  - {act}: {st['correct']}/{st['total']} "
            f"({st['accuracy'] * 100:.1f}%, errors={st['errors']})"
        )

    md = render_markdown(payload)
    out_md = Path(args.output_md)
    try:
        out_md.parent.mkdir(parents=True, exist_ok=True)
        out_md.write_text(md, encoding="utf-8")
        print(f"[eval_adaption] Wrote {out_md}")
    except OSError:
        print("\n" + md)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
    #pikaboo
    #pikaboooooo
