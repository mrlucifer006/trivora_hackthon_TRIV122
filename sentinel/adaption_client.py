"""Cached Adaption SDK client for KB dataset, eval dataset, and stack status."""

from __future__ import annotations

import hashlib
import math
import os
import re
import threading
import time
import uuid
from typing import Any
from urllib.parse import urlsplit

from sentinel import rca

try:
    from adaption import Adaption
except ImportError:  # pragma: no cover
    Adaption = None  # type: ignore[assignment,misc]

DEFAULT_BASE_URL = "https://api.prod.adaptionlabs.ai"
DEFAULT_MODEL = "glm-5.3-flash"
DEFAULT_CRITIC_MODEL = "deepseek-v4-flash"
DEFAULT_STACK = "stack/sentinel-sre"
DEFAULT_KB_DATASET_ID = "a21e754b-a02a-4285-9f93-39f06da1e41c"
DEFAULT_EVAL_DATASET_ID = "9f413652-e1d3-4912-bdbe-6efbca811be5"
CACHE_TTL_S = 60.0

_CACHE_LOCK = threading.Lock()
_CACHE: dict[tuple[str, str], tuple[float, dict[str, Any]]] = {}


def _get_api_key() -> str:
    return (
        os.environ.get("ADAPTION_API_KEY") or os.environ.get("ADOPTION_KEY") or ""
    ).strip()


def _config() -> dict[str, str]:
    return {
        "api_key": _get_api_key(),
        "base_url": (
            os.environ.get("ADAPTION_BASE_URL") or DEFAULT_BASE_URL
        ).strip().rstrip("/"),
        "model": (os.environ.get("ADAPTION_MODEL") or DEFAULT_MODEL).strip() or DEFAULT_MODEL,
        "critic_model": (
            os.environ.get("ADAPTION_CRITIC_MODEL") or DEFAULT_CRITIC_MODEL
        ).strip()
        or DEFAULT_CRITIC_MODEL,
        "stack": (os.environ.get("ADAPTION_STACK") or DEFAULT_STACK).strip() or DEFAULT_STACK,
        "stack_id": (os.environ.get("ADAPTION_STACK_ID") or "").strip(),
        "kb_dataset_id": (
            os.environ.get("ADAPTION_KB_DATASET_ID") or DEFAULT_KB_DATASET_ID
        ).strip()
        or DEFAULT_KB_DATASET_ID,
        "eval_dataset_id": (
            os.environ.get("ADAPTION_EVAL_DATASET_ID") or DEFAULT_EVAL_DATASET_ID
        ).strip()
        or DEFAULT_EVAL_DATASET_ID,
    }


def _validate_https_base_url(raw_url: str) -> str:
    url = raw_url.strip().rstrip("/")
    parsed = urlsplit(url)
    if parsed.scheme.lower() != "https" or not parsed.netloc or not parsed.hostname:
        raise ValueError("ADAPTION_BASE_URL must be a valid https:// URL")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("ADAPTION_BASE_URL must not contain credentials")
    if parsed.query or parsed.fragment:
        raise ValueError("ADAPTION_BASE_URL must not contain query or fragment")
    netloc = parsed.netloc.lower()
    path = parsed.path.rstrip("/")
    return f"https://{netloc}{path}"


def _redact_str(val: Any, fallback: str = "") -> str:
    text = fallback if val is None else str(val)
    return rca.redact(text)


def _redact_opt(val: Any) -> Any:
    if isinstance(val, str):
        return rca.redact(val)
    return val


def _cfg_fingerprint(cfg: dict[str, str]) -> str:
    key_hash = (
        hashlib.sha256(cfg["api_key"].encode("utf-8", errors="surrogateescape")).hexdigest()[:12]
        if cfg["api_key"]
        else "nokey"
    )
    raw = "|".join(
        [
            key_hash,
            cfg["base_url"],
            cfg["model"],
            cfg["critic_model"],
            cfg["stack"],
            cfg.get("stack_id", ""),
            cfg["kb_dataset_id"],
            cfg["eval_dataset_id"],
        ]
    )
    return hashlib.sha256(raw.encode("utf-8", errors="surrogateescape")).hexdigest()[:16]


def _http_status_code(exc: BaseException | str, text: str) -> int | None:
    candidates: list[Any] = []
    response = None
    if not isinstance(exc, str):
        try:
            response = getattr(exc, "response", None)
        except Exception:
            response = None
    for obj in (exc, response):
        if obj is None:
            continue
        for name in ("status_code", "status", "code"):
            try:
                candidates.append(getattr(obj, name, None))
            except Exception:
                pass
    for val in candidates:
        if isinstance(val, bool):
            continue
        if isinstance(val, int) and 100 <= val <= 599:
            return val
        if isinstance(val, str) and val.strip().isdigit():
            num = int(val.strip())
            if 100 <= num <= 599:
                return num
    for pattern in (
        r"error code:\s*(\d{3})",
        r"statuscode\D{0,6}?(\d{3})",
        r"\bhttp(?:/\d+(?:\.\d+)?)?\s*(\d{3})\b",
        r"^\s*(\d{3})\b",
        r"\b(\d{3})\s+(?:bad request|unauthorized|forbidden|not found|method not allowed|conflict|unprocessable(?: entity)?|too many requests|internal server error|bad gateway|service unavailable|gateway timeout)\b",
        r"\b([45]\d{2})\b",
    ):
        match = re.search(pattern, text, re.IGNORECASE)
        if match:
            return int(match.group(1))
    return None


def _short_error(exc: BaseException | str, api_key: str = "") -> str:
    """Return fixed short error text for the dashboard; never raw exception text."""
    try:
        text = str(exc).strip() or type(exc).__name__
    except Exception:
        text = type(exc).__name__
    code = _http_status_code(exc, text)
    if code is not None:
        msg = f"unavailable (HTTP {code})"
    elif text == "ADAPTION_API_KEY is not set":
        msg = "unavailable (ADAPTION_API_KEY is not set)"
    elif text == "adaption SDK is not installed":
        msg = "unavailable (SDK not installed)"
    else:
        ename = "" if isinstance(exc, str) else type(exc).__name__.lower()
        if "timeout" in ename or "timedout" in ename:
            msg = "unavailable (timeout)"
        elif "connect" in ename:
            msg = "unavailable (connection)"
        else:
            msg = "unavailable"
    secrets = (
        api_key,
        os.environ.get("ADAPTION_API_KEY", "").strip(),
        os.environ.get("ADOPTION_KEY", "").strip(),
    )
    if any(secret and len(secret) >= 4 and secret in text for secret in secrets):
        msg += " [REDACTED]"
    return msg


def _fail(exc: BaseException | str, api_key: str = "") -> dict[str, Any]:
    return {"available": False, "error": _short_error(exc, api_key)}


def _attr(obj: Any, *names: str) -> Any:
    if obj is None:
        return None
    for name in names:
        if isinstance(obj, dict):
            if name in obj and obj[name] is not None:
                return obj[name]
        elif hasattr(obj, name):
            val = getattr(obj, name)
            if val is not None:
                return val
    return None


def clear_cache() -> None:
    """Clear cached Adaption platform status entries."""
    with _CACHE_LOCK:
        _CACHE.clear()


def reset_stack_memory(*, client: Any = None) -> dict[str, Any]:
    """Clear the Detective stack's agentic memory; never raises.

    Adaption has no API to delete memories (only the app UI), but memories belong
    to a stack and a stack's model_id is derived from its name. Deleting the stack
    and recreating it with the same name and settings keeps ADAPTION_STACK valid
    with an empty memory.
    """
    try:
        want = _config()["stack"]
        c = client if client is not None else make_client()
        st = next(
            (s for s in (_stack_entries(c.stacks.list()) or []) if _attr(s, "model_id", "modelId") == want),
            None,
        )
        if st is None:
            return {"ok": False, "error": "stack not found"}
        tools = [t if isinstance(t, str) else _attr(t, "server_label") for t in (_attr(st, "tools") or [])]
        settings = {
            "name": _attr(st, "name"),
            "model": _attr(st, "model"),
            "tools": [t for t in tools if t],
            "agentic_memory": bool(_attr(st, "agentic_memory")),
            "self_improvement": bool(_attr(st, "self_improvement")),
        }
        c.stacks.delete(_attr(st, "id"))
        # shortcut: if create fails after delete the stack is gone; the Detective falls back to Adaption chat until it is recreated.
        new = c.stacks.create(**settings, status="active")
        clear_cache()
        new_model_id = _attr(new, "model_id", "modelId")
        if new_model_id != want:
            return {"ok": False, "error": "stack recreated under a different model_id"}
        return {"ok": True, "model_id": want}
    except Exception as exc:
        return {"ok": False, "error": f"reset failed ({type(exc).__name__})"}


def make_client(*, api_key: str | None = None, base_url: str | None = None) -> Any:
    """Instantiate an official Adaption SDK client."""
    cfg = _config()
    env_key = cfg["api_key"]
    key = (api_key if api_key is not None else env_key).strip()
    env_url = _validate_https_base_url(cfg["base_url"])
    using_env_key = (api_key is None) or (bool(env_key) and key == env_key)
    if base_url is not None:
        url = _validate_https_base_url(base_url)
        if using_env_key and url != env_url:
            raise ValueError(
                "base_url override is not allowed when using ADAPTION_API_KEY from environment"
            )
    else:
        url = env_url
    if not key:
        raise RuntimeError("ADAPTION_API_KEY is not set")
    if Adaption is None:
        raise RuntimeError("adaption SDK is not installed")
    return Adaption(api_key=key, base_url=url)


def _safe_int(val: Any) -> int | None:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, float) and not math.isfinite(val):
        return None
    return int(val)


def _fetch_retrieval_index_status(client: Any, dataset_id: str, ds: Any) -> str:
    ri = _attr(ds, "retrieval_index")
    if ri is not None:
        st = _attr(ri, "status")
        if st is not None:
            return _redact_str(st)
    direct = _attr(ds, "retrieval_index_status", "index_status")
    if direct is not None:
        return _redact_str(direct)

    try:
        get_ri = getattr(getattr(client, "datasets", None), "get_retrieval_index", None)
    except Exception:
        get_ri = None
    if callable(get_ri):
        try:
            res = get_ri(dataset_id)
            st = _attr(res, "status")
            if st is not None:
                return _redact_str(st)
        except Exception:
            pass

    try:
        ri_res = getattr(getattr(client, "datasets", None), "retrieval_index", None)
        ri_get = getattr(ri_res, "get", None) if ri_res is not None else None
    except Exception:
        ri_res, ri_get = None, None
    if ri_res is not None and callable(ri_get):
        try:
            res = ri_get(dataset_id)
            st = _attr(res, "status")
            if st is not None:
                return _redact_str(st)
        except Exception:
            pass

    try:
        raw_get = getattr(client, "get", None)
    except Exception:
        raw_get = None
    if callable(raw_get):
        try:
            res = raw_get(f"/api/v1/datasets/{dataset_id}/retrieval-index", cast_to=dict)
            st = _attr(res, "status")
            if st is not None:
                return _redact_str(st)
        except Exception:
            pass

    return "unknown"


def _fetch_kb_status(client: Any, cfg: dict[str, str]) -> dict[str, Any]:
    kb_id = cfg["kb_dataset_id"]
    try:
        ds = client.datasets.get(kb_id)
        rows = _attr(ds, "row_count", "rows")
        status = _attr(ds, "status") or "unknown"
        index_status = _fetch_retrieval_index_status(client, kb_id, ds)
        return {
            "available": True,
            "dataset_id": _redact_str(kb_id),
            "status": _redact_str(status, "unknown"),
            "rows": _safe_int(rows),
            "index_status": _redact_str(index_status, "unknown"),
        }
    except Exception as exc:
        return _fail(exc, cfg["api_key"])


def _fetch_eval_status(client: Any, cfg: dict[str, str]) -> dict[str, Any]:
    eval_id = cfg["eval_dataset_id"]
    try:
        ds = client.datasets.get(eval_id)
        ev = client.datasets.get_evaluation(eval_id)
        quality = _attr(ev, "quality") or ev
        eval_summary = {
            "status": _redact_str(_attr(ev, "status") or "unknown", "unknown"),
            "grade_before": _redact_opt(_attr(quality, "grade_before")),
            "grade_after": _redact_opt(_attr(quality, "grade_after")),
            "score_before": _redact_opt(_attr(quality, "score_before")),
            "score_after": _redact_opt(_attr(quality, "score_after")),
            "improvement_percent": _redact_opt(_attr(quality, "improvement_percent")),
        }
        row_count = _attr(ds, "row_count", "rows")
        return {
            "available": True,
            "dataset_id": _redact_str(eval_id),
            "status": _redact_str(_attr(ds, "status") or "unknown", "unknown"),
            "row_count": _safe_int(row_count),
            "evaluation": eval_summary,
        }
    except Exception as exc:
        return _fail(exc, cfg["api_key"])


def _as_bool(val: Any, default: bool | None = None) -> bool | None:
    if val is None:
        return default
    if isinstance(val, bool):
        return val
    if isinstance(val, str):
        low = val.strip().lower()
        if low in ("true", "1", "yes", "on"):
            return True
        if low in ("false", "0", "no", "off", ""):
            return False
        return default
    return bool(val)


def _stack_entries(result: Any) -> list[Any] | None:
    """Normalize an SDK stacks.list() result to a list, or None if unrecognized."""
    if result is None:
        return None
    if isinstance(result, (list, tuple)):
        return list(result)
    if isinstance(result, dict):
        for key in ("data", "items", "stacks", "results", "entries"):
            val = result.get(key)
            if isinstance(val, (list, tuple)):
                return list(val)
        return None
    if hasattr(result, "__iter__") and not isinstance(result, (str, bytes)):
        try:  # SDK page objects auto-paginate when iterated; .data is only the first page
            return list(iter(result))
        except Exception:
            pass
    for name in ("data", "items", "stacks", "results", "entries"):
        try:
            val = getattr(result, name, None)
        except Exception:
            val = None
        if isinstance(val, (list, tuple)):
            return list(val)
        if isinstance(val, dict):
            for key in ("data", "items", "stacks", "results", "entries"):
                nested = val.get(key)
                if isinstance(nested, (list, tuple)):
                    return list(nested)
    if isinstance(result, (str, bytes)):
        return None
    try:
        return list(iter(result))
    except Exception:
        return None


def _stack_info_from(st: Any, cfg: dict[str, str]) -> dict[str, Any]:
    stack_name = cfg.get("stack") or DEFAULT_STACK
    mem = _as_bool(_attr(st, "agentic_memory", "agenticMemory", "memory"), True)
    self_imp = _as_bool(_attr(st, "self_improvement", "selfImprovement"), None)
    sid = _attr(st, "id", "stack_id", "uuid")
    sid_ok = isinstance(sid, str) or (isinstance(sid, int) and not isinstance(sid, bool))
    model_id = _attr(st, "model_id", "modelId")
    return {
        "available": True,
        "name": _redact_str(_attr(st, "name", "slug", "title") or stack_name, stack_name),
        "id": _redact_opt(sid) if sid_ok else None,
        "stack_id": _redact_opt(sid) if sid_ok else None,
        "model_id": _redact_str(model_id) if isinstance(model_id, str) else None,
        "model": _redact_str(
            _attr(st, "model") or cfg.get("model") or DEFAULT_MODEL,
            cfg.get("model") or DEFAULT_MODEL,
        ),
        "critic_model": _redact_str(
            cfg.get("critic_model") or DEFAULT_CRITIC_MODEL, DEFAULT_CRITIC_MODEL
        ),
        "status": _redact_str(_attr(st, "status", "state"), "unknown"),
        "agentic_memory": mem,
        "memory": mem,
        "self_improvement": self_imp,
    }


def _legacy_stack_info(cfg: dict[str, str]) -> dict[str, Any]:
    stack_name = cfg.get("stack") or DEFAULT_STACK
    raw_sid = cfg.get("stack_id") if isinstance(cfg, dict) else None
    stack_id = raw_sid.strip() if isinstance(raw_sid, str) and raw_sid.strip() else None
    if stack_id is not None:
        try:  # never echo a non-UUID (e.g. a pasted secret) back to the dashboard
            stack_id = str(uuid.UUID(stack_id))
        except ValueError:
            stack_id = None
    return {
        "available": True,
        "name": _redact_str(stack_name, DEFAULT_STACK),
        "id": stack_id,
        "stack_id": stack_id,
        "model_id": _redact_str(stack_name, DEFAULT_STACK),
        "model": _redact_str(cfg.get("model") or DEFAULT_MODEL, DEFAULT_MODEL),
        "critic_model": _redact_str(
            cfg.get("critic_model") or DEFAULT_CRITIC_MODEL, DEFAULT_CRITIC_MODEL
        ),
        "status": "unknown",
        "agentic_memory": True,
        "memory": True,
        "self_improvement": None,
    }


def _fetch_stack_info(client: Any, cfg: dict[str, str]) -> dict[str, Any]:
    stack_name = cfg.get("stack") or DEFAULT_STACK
    raw_sid = cfg.get("stack_id") if isinstance(cfg, dict) else None
    stack_id = raw_sid.strip() if isinstance(raw_sid, str) else ""
    try:
        stacks_ns = getattr(client, "stacks", None)
        if stacks_ns is None:
            return _legacy_stack_info(cfg)
        if stack_id:
            # GET /stacks/{id} needs the stack UUID, not the model_id.
            stacks_get = getattr(stacks_ns, "get", None)
            if callable(stacks_get):
                return _stack_info_from(stacks_get(stack_id), cfg)
            return _legacy_stack_info(cfg)
        list_fn = getattr(stacks_ns, "list", None)
        if callable(list_fn):
            entries = _stack_entries(list_fn())
            if entries is not None:
                short = stack_name.split("/", 1)[1] if "/" in stack_name else stack_name
                matched = None
                for entry in entries:
                    model_id = _attr(entry, "model_id", "modelId")
                    name = _attr(entry, "name", "slug", "title")
                    entry_id = _attr(entry, "id", "stack_id", "uuid")
                    if (
                        model_id is not None and str(model_id) in (stack_name, short)
                        or name is not None and str(name) in (short, stack_name)
                        or entry_id is not None and str(entry_id) == stack_name
                    ):
                        matched = entry
                        break
                if matched is None:
                    return {"available": False, "error": "unavailable (not found)"}
                if _attr(
                    matched,
                    "status",
                    "state",
                    "agentic_memory",
                    "memory",
                    "self_improvement",
                    "model",
                ) is None:
                    # Stub entry: fetch full detail by its UUID when possible.
                    entry_id = _attr(matched, "id", "stack_id", "uuid")
                    stacks_get = getattr(stacks_ns, "get", None)
                    if entry_id is not None and callable(stacks_get):
                        try:
                            detailed = stacks_get(entry_id)
                        except Exception:
                            detailed = None
                        if detailed is not None:
                            return _stack_info_from(detailed, cfg)
                return _stack_info_from(matched, cfg)
        stacks_get = getattr(stacks_ns, "get", None)
        if callable(stacks_get):
            # Legacy fallback only when the SDK exposes no stacks.list().
            return _stack_info_from(stacks_get(stack_name), cfg)
        return _legacy_stack_info(cfg)
    except Exception as exc:
        return _fail(exc, cfg.get("api_key", "") if isinstance(cfg, dict) else "")


def _cached(
    kind: str,
    fetcher: Any,
    *,
    client: Any = None,
    force_refresh: bool = False,
) -> dict[str, Any]:
    api_key = ""
    try:
        cfg = _config()
        api_key = cfg["api_key"]
        if not api_key and client is None:
            return _fail("ADAPTION_API_KEY is not set")

        use_cache = client is None and not force_refresh
        fp = _cfg_fingerprint(cfg)
        now = time.monotonic()
        if use_cache:
            with _CACHE_LOCK:
                entry = _CACHE.get((kind, fp))
                if entry is not None and (now - entry[0]) < CACHE_TTL_S:
                    return dict(entry[1])

        sdk_client = client if client is not None else make_client()
        result = fetcher(sdk_client, cfg)
    except Exception as exc:
        return _fail(exc, api_key)

    if use_cache:
        try:
            with _CACHE_LOCK:
                _CACHE[(kind, fp)] = (now, dict(result))
        except Exception:
            pass
    return result


def get_kb_status(*, client: Any = None, force_refresh: bool = False) -> dict[str, Any]:
    """Return cached (60s) KB dataset status (rows, status, retrieval index status)."""
    return _cached("kb", _fetch_kb_status, client=client, force_refresh=force_refresh)


def get_eval_status(*, client: Any = None, force_refresh: bool = False) -> dict[str, Any]:
    """Return cached (60s) eval dataset status, row_count, and quality evaluation."""
    return _cached("eval", _fetch_eval_status, client=client, force_refresh=force_refresh)


def get_stack_info(*, client: Any = None, force_refresh: bool = False) -> dict[str, Any]:
    """Return cached (60s) Adaption stack info (name, model, status, memory, self-improvement)."""
    return _cached("stack", _fetch_stack_info, client=client, force_refresh=force_refresh)


def _unavailable_platform(exc: BaseException | str, api_key: str = "") -> dict[str, Any]:
    err = _fail(exc, api_key)
    return {
        "available": False,
        "error": err["error"],
        "kb": dict(err),
        "eval": dict(err),
        "stack": dict(err),
    }


def get_platform_status(*, client: Any = None, force_refresh: bool = False) -> dict[str, Any]:
    """Return aggregated cached (60s) status for Adaption stack, KB dataset, and eval dataset."""
    api_key = ""
    try:
        cfg = _config()
        api_key = cfg["api_key"]
        if not api_key and client is None:
            return _unavailable_platform("ADAPTION_API_KEY is not set")

        use_cache = client is None and not force_refresh
        fp = _cfg_fingerprint(cfg)
        now = time.monotonic()
        if use_cache:
            with _CACHE_LOCK:
                entry = _CACHE.get(("platform", fp))
                if entry is not None and (now - entry[0]) < CACHE_TTL_S:
                    return dict(entry[1])

        try:
            sdk_client = client if client is not None else make_client()
        except Exception as exc:
            res = _unavailable_platform(exc, api_key)
            if use_cache:
                with _CACHE_LOCK:
                    _CACHE[("platform", fp)] = (now, dict(res))
            return res

        kb = _fetch_kb_status(sdk_client, cfg)
        eval_ds = _fetch_eval_status(sdk_client, cfg)
        stack = _fetch_stack_info(sdk_client, cfg)
        any_ok = bool(kb.get("available") or eval_ds.get("available"))
        res = {
            "available": any_ok,
            "error": None if any_ok else (kb.get("error") or eval_ds.get("error") or stack.get("error")),
            "kb": kb,
            "eval": eval_ds,
            "stack": stack,
        }
        if use_cache:
            with _CACHE_LOCK:
                _CACHE[("platform", fp)] = (now, dict(res))
                _CACHE[("kb", fp)] = (now, dict(kb))
                _CACHE[("eval", fp)] = (now, dict(eval_ds))
                _CACHE[("stack", fp)] = (now, dict(stack))
        return res
    except Exception as exc:
        return _unavailable_platform(exc, api_key)
