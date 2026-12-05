# Module contracts (frozen after S0). implementation_plan.md governs; PDR.md/requirements.md describe a larger, older design.

All Python lives in package `sentinel` (run as `python -m ...` from repo root). Tests: `sentinel/tests/`, no network, no Docker, no Ollama (inject/mock them).

## sentinel/db.py (S0, stdlib sqlite3)
- `connect(path: str) -> sqlite3.Connection` : creates the schema of plan §2, row_factory=sqlite3.Row, WAL, check_same_thread=False.
- `insert(conn, table, **cols) -> int`, `update(conn, table, id, **cols)`, `query(conn, sql, params=()) -> list[sqlite3.Row]`; writes commit.
- Every table has integer `id` primary key; JSON columns are TEXT; timestamps are unix floats. Evidence ids are shown as f"E{id}".
- `actions` also has `incident_id, type, target, risk, status, approved_by, result, ts, expires_at`.
- Incident states: OPEN, INVESTIGATING, AWAITING_APPROVAL, REMEDIATING, VERIFYING, RESOLVED, ESCALATED.
- Action status: PROPOSED, AWAITING_APPROVAL, APPROVED, REJECTED, EXECUTED, FAILED, VERIFIED, EXPIRED.

## Allowlisted action IDs
`restart_container` (target "api", low), `rollback_deployment` (target "api", high). Anything targeting postgres is high.

## sentinel/monitor.py (S1)
- `sample(prom_url, docker_client) -> list[dict]` : {service, p95, error_rate, rps, cpu, mem, state, health}
- `logs(docker_client, service, tail=100) -> list[str]`, `events(docker_client, since: float) -> list[dict]` {service, type, ts}
- `dependencies(docker_client) -> dict[str, list[str]]` from `sentinel.depends_on` labels.
## sentinel/detector.py (S1)
- `Detector(conn, deps)`; `observe(samples, events, now) -> list[int]` ids of NEW incidents; writes alerts, incidents, timeline, metric/event evidence.
## sentinel/astmap.py (S1)
- `build(source_dir) -> {"nodes":[{id,name,doc,kind}], "edges":[[from,to]]}` (kind: function|service; postgres and api service nodes included)
- `locate_fault(graph, log_lines) -> node_id` : innermost api function in a traceback, or `node=<function>` marker, else "service:api".
## sentinel/rca.py (S2)
- `redact(text) -> str`
- `diagnose(conn, incident_id, evidence: list[dict{id,kind,content}], llm=None) -> dict{root_cause,confidence,consensus,claims,citations_valid,recommended_action,ai_available}`
  `llm(system, prompt, schema, num_predict, timeout) -> str` defaults to Ollama HTTP (env OLLAMA_URL, OLLAMA_MODEL). Writes `diagnosis` and `debate` rows (turn written as soon as it completes).
## sentinel/governance.py, executor.py, verifier.py, policy.yaml (S3)
- `governance.propose(conn, incident_id, action_type, target, diagnosis, execute) -> action_id|None` ; `execute(action_type, target)` is a callable.
- `governance.decide(conn, action_id, approve: bool, token: str, execute) -> bool` ; `governance.expire(conn, now)`
- `executor.execute(action_type, target) -> str`, label `sentinel.managed=true` required.
- `verifier.verify(conn, action_id, get_sample, baseline, sleep=time.sleep) -> bool` ; `verifier.next_action(conn, incident_id) -> str|None` ; sets incident RESOLVED/ESCALATED, mttr_s.

## sentinel/app.py (S4) wires the above; env: SENTINEL_DB, SENTINEL_TOKEN, PROM_URL, OLLAMA_URL, OLLAMA_MODEL, AUTONOMY, API_SOURCE_DIR, COMPOSE_FILE.
