"""Unit tests for sentinel.astmap."""

from pathlib import Path

from sentinel import astmap

DEMO_API_DIR = Path(__file__).resolve().parents[2] / "demo-app" / "api"


def test_build_demo_app_graph():
    """build() extracts api functions, docstrings, call edges, and service nodes."""
    graph = astmap.build(str(DEMO_API_DIR))
    nodes_by_id = {n["id"]: n for n in graph["nodes"]}

    assert "service:api" in nodes_by_id
    assert "service:postgres" in nodes_by_id
    assert nodes_by_id["service:api"]["kind"] == "service"
    assert nodes_by_id["service:postgres"]["kind"] == "service"
    assert ["service:api", "service:postgres"] in graph["edges"]

    expected_funcs = {
        "get_api_version",
        "is_v2",
        "get_db_conn",
        "check_db",
        "run_work_query",
        "process_report_batch",
        "verify_internal_token",
        "record_metrics",
        "health",
        "work",
        "metrics",
        "fault_cpu",
    }
    for fn in expected_funcs:
        node_id = f"func:{fn}"
        assert node_id in nodes_by_id
        assert nodes_by_id[node_id]["kind"] == "function"
        assert nodes_by_id[node_id]["name"] == fn
        assert nodes_by_id[node_id]["doc"]

    assert ["func:work", "func:run_work_query"] in graph["edges"]
    assert ["func:run_work_query", "func:get_db_conn"] in graph["edges"]
    assert ["func:health", "func:check_db"] in graph["edges"]
    assert ["func:fault_cpu", "func:process_report_batch"] in graph["edges"]
    assert ["service:api", "func:work"] in graph["edges"]


def test_locate_fault_innermost_api_function_in_traceback():
    """locate_fault() picks the innermost api function, ignoring external library frames."""
    graph = astmap.build(str(DEMO_API_DIR))
    logs = [
        "2026-12-05 10:00:00 ERROR demo_api Work request failed:",
        "Traceback (most recent call last):",
        '  File "/app/main.py", line 148, in work',
        "    value = run_work_query()",
        '  File "/app/main.py", line 79, in run_work_query',
        "    conn = get_db_conn()",
        '  File "/usr/local/lib/python3.12/site-packages/psycopg2/__init__.py", line 122, in connect',
        "    conn = _connect(dsn, connection_factory=connection_factory, **kwasync)",
        "psycopg2.OperationalError: connection refused",
    ]
    assert astmap.locate_fault(graph, logs) == "func:run_work_query"


def test_locate_fault_node_marker():
    """locate_fault() maps `node=<function>` log markers to the corresponding node id."""
    graph = astmap.build(str(DEMO_API_DIR))
    logs = [
        "2026-12-05 10:01:00 WARNING demo_api report batch still processing node=process_report_batch acc=12345",
    ]
    assert astmap.locate_fault(graph, logs) == "func:process_report_batch"


def test_locate_fault_fallback_to_service_api():
    """locate_fault() falls back to 'service:api' when no function matches."""
    graph = astmap.build(str(DEMO_API_DIR))
    assert astmap.locate_fault(graph, []) == "service:api"
    assert astmap.locate_fault(graph, ["INFO api started", "node=unknown_fn"]) == "service:api"


def test_locate_fault_uses_latest_traceback():
    """locate_fault() selects the innermost function from the latest traceback."""
    graph = astmap.build(str(DEMO_API_DIR))
    logs = [
        "Traceback (most recent call last):",
        '  File "/app/main.py", line 137, in health',
        "    check_db()",
        "RuntimeError: old error",
        "Traceback (most recent call last):",
        '  File "/app/main.py", line 148, in work',
        "    value = run_work_query()",
        '  File "/app/main.py", line 78, in run_work_query',
        '    raise RuntimeError("Simulated v2 failure")',
        "RuntimeError: Simulated v2 failure",
    ]
    assert astmap.locate_fault(graph, logs) == "func:run_work_query"


def test_locate_fault_ignores_external_matching_name_and_stale_traceback():
    """External frames with matching names do not match, and a newer non-API traceback falls back to service:api."""
    graph = astmap.build(str(DEMO_API_DIR))

    external_only = [
        "Traceback (most recent call last):",
        '  File "/usr/local/lib/python3.12/site-packages/uvicorn/main.py", line 42, in metrics',
        "    return app()",
        "RuntimeError: uvicorn failure",
    ]
    assert astmap.locate_fault(graph, external_only) == "service:api"

    older_then_external = [
        "Traceback (most recent call last):",
        '  File "/app/main.py", line 137, in health',
        "    check_db()",
        "RuntimeError: old api error",
        "Traceback (most recent call last):",
        '  File "/opt/thirdparty/helper.py", line 12, in work',
        "    do_stuff()",
        "RuntimeError: newer external error",
    ]
    assert astmap.locate_fault(graph, older_then_external) == "service:api"


def test_locate_faults_returns_every_failing_node():
    """locate_faults() reports both nodes of a multi-node failure (CPU marker + error traceback)."""
    graph = astmap.build(str(DEMO_API_DIR))
    logs = [
        "WARNING demo_api report batch still processing node=process_report_batch acc=1",
        "ERROR demo_api Work request failed:",
        "Traceback (most recent call last):",
        '  File "/app/main.py", line 172, in work',
        "    value = run_work_query()",
        '  File "/app/main.py", line 81, in run_work_query',
        '    raise RuntimeError("Injected error fault during database work")',
        "RuntimeError: Injected error fault during database work",
        "WARNING demo_api report batch still processing node=process_report_batch acc=2",
    ]
    assert astmap.locate_faults(graph, logs) == ["func:process_report_batch", "func:run_work_query"]
    assert astmap.locate_faults(graph, ["INFO api started"]) == ["service:api"]


def test_build_svg_model_include_faults_toggle():
    """_build_svg_model(include_faults=False) omits fault highlighting while preserving graph structure."""
    from sentinel import db
    from sentinel.app import SentinelEngine

    conn = db.connect(":memory:")
    engine = SentinelEngine(
        conn,
        api_source_dir=str(DEMO_API_DIR),
        deps_fn=lambda: {"api": ["postgres"], "postgres": []},
        spawn_workers=False,
    )
    try:
        inc_id = db.insert(
            conn,
            "incidents",
            state="OPEN",
            severity="critical",
            service="api",
            opened_at=1000.0,
            ai_available=1,
        )
        db.insert(
            conn,
            "evidence",
            incident_id=inc_id,
            kind="log",
            content="WARNING demo_api node=process_report_batch acc=1",
            ts=1001.0,
        )
        faulty_svg = engine._build_svg_model(include_faults=True)
        clean_svg = engine._build_svg_model(include_faults=False)

        assert len(faulty_svg["nodes"]) == len(clean_svg["nodes"])
        assert len(faulty_svg["edges"]) == len(clean_svg["edges"])
        assert any(n["failed"] for n in faulty_svg["nodes"])
        assert any(e["failed"] for e in faulty_svg["edges"])
        assert not any(n["failed"] for n in clean_svg["nodes"])
        assert not any(e["failed"] for e in clean_svg["edges"])
    finally:
        engine.stop()
        conn.close()
