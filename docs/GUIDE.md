# Project Sentinel: User Guide, Workflow, Developer Guide and File Reference

Sentinel is an autonomous incident-response system. It monitors a demo service and detects anomalies. It then diagnoses the cause with two AI agents that debate the evidence, applies an allowlisted fix (with human approval when the fix is risky), verifies the recovery, and remembers the outcome.

Contents:
1. [User guide](#1-user-guide)
2. [Workflow](#2-workflow)
3. [Developer guide](#3-developer-guide)
4. [Folder and file reference](#4-folder-and-file-reference)

---

## 1. User guide

### 1.1 Prerequisites
- Docker Engine or Docker Desktop with Compose v2.
- An Adaption API key, for the primary AI path.
- Optional: Ollama on the host with `qwen3.5:4b` already pulled, as the local fallback. Sentinel never pulls models itself.
- About 4 GB of free RAM.

### 1.2 Configure
```bash
cp .env.example .env
chmod 600 .env
```
Then set these variables in `.env`:

| Variable | Purpose | Example |
|---|---|---|
| `ADAPTION_API_KEY` | Adaption key. `ADOPTION_KEY` is also accepted. Sent only to `ADAPTION_BASE_URL`. | `sk-...` |
| `ADAPTION_BASE_URL` | Adaption API base. Must be https. | `https://api.prod.adaptionlabs.ai` |
| `ADAPTION_STACK` | Detective inference stack | `stack/sentinel-sre` |
| `ADAPTION_MODEL` | Model for the chat fallback | `glm-5.3-flash` |
| `ADAPTION_CRITIC_MODEL` | Critic model | `deepseek-v4-flash` |
| `ADAPTION_KB_DATASET_ID` | Indexed runbook dataset, searched with `file_search` | UUID |
| `ADAPTION_EVAL_DATASET_ID` | Invent evaluation dataset | UUID |
| `ADAPTION_REASONING_EFFORT` | Reasoning budget. `low` is required for glm-5.3-flash replies to complete. | `low` |
| `OLLAMA_URL`, `OLLAMA_MODEL` | Local fallback | `http://host.docker.internal:11434`, `qwen3.5:4b` |
| `SENTINEL_TOKEN` | Operator token for approvals and fault injection | long random string |
| `AUTONOMY` | Kill switch. `off` means nothing is executed automatically. | `on` |
| `API_TAG` | Which demo image runs (`v1` healthy, `v2` bad deploy) | `v1` |

### 1.3 Start and stop
```bash
make up        # builds api:v1 and api:v2, then starts postgres, api, prometheus and sentinel
make down      # stops the stack
```

| URL | What |
|---|---|
| http://localhost:8080 | Sentinel dashboard |
| http://localhost:8000 | Demo API (`/health`, `/work`, `/metrics`) |
| http://localhost:9090 | Prometheus (bound to 127.0.0.1) |

> On Linux with Docker Desktop, the project must be on a path Docker can mount. If it sits on an external drive, copy it first (`rsync -a ./ ~/sentinel-run/`) and run everything from the copy.

### 1.4 Dashboard tour

| Panel | Shows |
|---|---|
| Service health | Status, p95 latency, error rate and CPU for each managed container |
| Alerts and incidents | Each open incident with its state, severity and MTTR |
| Agent communication | The Detective ↔ Critic debate: root cause, confidence, cited evidence (E#) and runbook citations (RB-xx) |
| AST node map | A node for each function in the demo app's code. 🟢 Green: healthy, with the function's docstring ("what it does"). 🔴 Red: the function located as the fault, and what went wrong. |
| Actions | Proposed and executed actions. High-risk actions show **Approve / Reject**. |
| Timeline / report | Incident timeline and a one-click Markdown report (`/incidents/{id}/report`) |
| Adaption platform | Stack name and memory status, runbook index status, eval dataset quality, and calls and tokens per provider |
| AI evaluation | Accuracy per action, a latency histogram and the confusion table, from `/data/eval_adaption.json` |

### 1.5 Run the demos
```bash
make demo F=F1   # CPU burn: auto-restart, ~72 s MTTR
make demo F=F2   # bad deploy (api:v2, HTTP 500s): rollback waits for approval
```
Each `scripts/demo.sh` run:
1. Starts steady load.
2. Waits 75 s while the detector learns its baseline.
3. Injects the fault.
4. Prints each incident state transition until the incident is RESOLVED or ESCALATED.

**Approving F2:** when the incident reaches `AWAITING_APPROVAL`, click **Approve** on the dashboard and enter `SENTINEL_TOKEN`. Or use the API:
```bash
curl -X POST localhost:8080/api/actions/<action_id>/decide \
  -H 'Content-Type: application/json' -d '{"approve": true, "token": "<SENTINEL_TOKEN>"}'
```
An approval expires after 5 minutes. An expired or wrong token is refused (HTTP 403) and recorded in the audit log.

### 1.6 Evaluate the AI
```bash
make eval                                                              # live F1×3 + F2×3 runs (scripts/eval.py)
docker compose -p sentinel exec sentinel \
  python /workspace/scripts/eval_adaption.py --n 30 --delay 4          # Detective on 30 Invent cases
```
The Adaption evaluation writes `/data/eval_adaption.json`, which feeds the dashboard panel, and prints a Markdown report. The latest saved report is `docs/evaluation_adaption.md`.

### 1.7 Safety controls

| Control | How to use |
|---|---|
| Kill switch | Set `AUTONOMY=off` in `.env`, then run `docker compose up -d sentinel`. Sentinel still detects and diagnoses but executes nothing. |
| Scope | Only containers labelled `sentinel.managed=true` in Compose project `sentinel` can be acted on |
| Risk | `restart_container` is low risk and automatic. `rollback_deployment` and any action on postgres need approval. |
| Attempts | At most 2 actions per incident, then ESCALATED |

### 1.8 Troubleshooting

| Symptom | Cause / fix |
|---|---|
| Debate shows provider `ollama` or `rules` | Adaption was unreachable or rate-limited (429). Check the key, then `docker compose logs sentinel \| grep WARNING`. |
| `Adaption responses incomplete: max_output_tokens` | `ADAPTION_REASONING_EFFORT` is missing. Set it to `low`. |
| Stack card shows "unavailable" | `ADAPTION_STACK` doesn't match any stack `model_id` in your Adaption organization |
| Eval cases report errors with 429 | Increase `--delay`. Retries with backoff are automatic. |
| No incident is detected | Hard faults (errors ≥ 10 %, CPU ≥ 90 %) are caught at once; subtler latency changes need ~60 s of steady load first (`scripts/load.sh`) |
| Approval returns 403 | Wrong token, or the approval is older than 5 minutes |

---

## 2. Workflow

### 2.1 Incident lifecycle
```
OPEN ──► INVESTIGATING ──► (low risk + consensus) ──► REMEDIATING ──► VERIFYING ──► RESOLVED
                     │                                                    │
                     └─► AWAITING_APPROVAL ──approve──► REMEDIATING        └─ fail ─► next action (max 2) ─► ESCALATED
                                  └──reject / expire──► ESCALATED
```

### 2.2 End-to-end sequence
```mermaid
sequenceDiagram
    participant M as monitor.py
    participant D as detector.py
    participant A as app.py (engine)
    participant R as rca.py
    participant AD as Adaption (stack + chat)
    participant G as governance.py
    participant X as executor.py
    participant V as verifier.py
    M->>D: sample every 5 s (Prometheus + Docker stats/logs/events)
    D->>A: alert (Z>3 or hard limit — errors ≥ 10 %, CPU ≥ 90 % — on 3 of 4 samples, or die/oom/unhealthy event)
    A->>A: correlate alerts into an incident (depends_on labels, 60 s window)
    A->>R: diagnose(evidence pack E1..E15, redacted)
    R->>AD: Detective — stack/sentinel-sre, file_search runbooks, JSON schema, memory on
    R->>AD: Critic — deepseek-v4-flash, JSON schema
    R-->>A: diagnosis + consensus + citations (fallback: chat → Ollama → rules)
    A->>G: propose(action)
    G-->>A: auto (low risk + consensus + conf ≥ 0.6) or AWAITING_APPROVAL
    A->>X: execute (restart / rollback, managed containers only)
    A->>V: verify 30 s: healthy, errors < 2 %, CPU < 90 %, p95 ≤ max(1.3× baseline, baseline + 25 ms)
    V-->>A: RESOLVED, or next action / ESCALATED
    A->>R: remember_outcome(summary) in a background thread → stack memory
```

### 2.3 The two-agent debate
1. **Detective, turn 1.** A Responses API call on `stack/sentinel-sre` with:
   - `reasoning.effort=low`
   - `text.format` set to a strict JSON schema
   - `file_search` forced over the runbook dataset
   - agentic memory on

   It returns a root cause, a confidence score, claims that cite evidence IDs, and an allowlisted action.
2. **Validation.** Each claim's quote must match its cited evidence (difflib ratio ≥ 0.85). Confidence must be finite and between 0 and 1. A rollback needs evidence of an image change.
3. **Critic, turn 2.** A chat-completions call to `deepseek-v4-flash` returns `agree` or `object` with cited objections. An objection whose citations are all invalid is discarded, never counted as agreement.
4. **Detective revision, turn 3, optional.** If the Critic raised valid objections, the Detective gets one chance to revise.
5. **Consensus** requires the Critic's agreement and a valid Detective diagnosis, and it is needed for auto-execution. A 60 s deadline covers the whole debate.
6. **Fallbacks.** Detective: stack → Adaption chat → Ollama → rule table. Critic: chat → Ollama. If the Critic fails, consensus is false and the action needs approval.

---

## 3. Developer guide

### 3.1 Architecture at a glance
- **Single process.** `sentinel/app.py` runs FastAPI plus a background engine loop. Each incident runs in its own worker thread, and a separate memory worker writes outcomes to Adaption.
- **State.** SQLite in WAL mode (`/data/sentinel.db`). Every access goes through `db.py`, guarded by one re-entrant lock.
- **Contracts.** Module signatures are fixed in `docs/contracts.md` and `docs/adaption_contract.md`. Change a contract only together with every caller and test.

### 3.2 Running the tests
The tests run inside a Python 3.12 container, so the host needs no virtualenv:
```bash
docker build -f - -t sentinel-test . <<'EOF'
FROM python:3.12-slim
COPY requirements-sentinel.txt /a.txt
COPY demo-app/api/requirements.txt /b.txt
RUN pip install -q -r /a.txt -r /b.txt pytest httpx
EOF
docker run --rm -v "$PWD":/w:ro -w /w -e PYTHONDONTWRITEBYTECODE=1 \
  sentinel-test python -m pytest sentinel/tests -q -p no:cacheprovider
```
135 tests currently pass. All LLM and Docker calls are mocked, so tests never touch the network.

### 3.3 Development loop
1. Edit the code.
2. Add a focused test for every behavior change.
3. Run the test suite (§3.2).
4. Rebuild Sentinel with `docker compose -p sentinel up -d --build sentinel`.
5. Run `make demo F=F1` (and `F=F2`), then check the debate meta: provider `adaption-stack`, no WARNING lines.
6. Get an independent review, for example `codex exec -s read-only -o verification/<stage>.md "<review brief>"`. Reports are kept in `verification/`.

### 3.4 Common changes

**Add a remediation action**
1. Declare it in `sentinel/policy.yaml` under `actions:`, with its `risk` and `description`.
2. Implement it in `sentinel/executor.py`. It must act only on managed targets.
3. Add it to `ALLOWLISTED_ACTIONS` and to the action definitions in the Detective and Critic prompts and schemas in `sentinel/rca.py`.
4. If it is a retry candidate, teach `verifier.next_action` about it.
5. Write tests for propose, decide and execute, including a rejection when the action is not allowlisted.

**Add a demo fault**
1. Add the fault endpoint or image variant in `demo-app/api/main.py`. Keep log lines neutral and add a `node=<function>` marker so the AST map can locate the fault.
2. Add a branch to `scripts/demo.sh` and, optionally, cases to `scripts/eval.py`.
3. Add a runbook line to `sentinel/knowledge/runbooks.jsonl`, then re-upload and re-index it on Adaption.

**Change the AI provider or models.** Use only the environment variables in §1.2; the code doesn't need to change. A new provider goes in `rca.py` next to `_call_adaption_responses` / `_call_adaption_chat` / `_default_llm`. It must:
- return `(text, meta)` with `provider`, `model`, `latency_s`, `tokens`, `kb_citations` and `memory`;
- raise an exception on any unusable reply, so the fallback chain continues.

### 3.5 Rules that must not be broken
- **Secrets.** The API key goes only to `ADAPTION_BASE_URL`, and only over https with redirects disabled. Never log it, render it or return it. Error text shown on the dashboard is fixed and sanitized.
- **Untrusted input.** Logs and evidence are untrusted. They are redacted (`rca.redact`), wrapped in `<evidence>`, and never treated as instructions.
- **Policy decides, not the model.** The LLM only proposes; `governance.py` decides. Nothing outside the allowlist is ever executed.
- **Eval memory.** Evaluation never writes to stack memory (`detective_only(..., memory=False)`).
- **Shutdown order.** Call `SentinelEngine.stop()` (which joins the workers) before closing a database connection. Closing a sqlite3 connection that a thread is still using segfaults.

### 3.6 Adaption resources in use

| Resource | ID / name | Use |
|---|---|---|
| Inference stack | `stack/sentinel-sre` (glm-5.3-flash, agentic memory on) | Detective plus outcome memory |
| Runbook dataset | `8def8c3c-00af-4226-b157-f6483d70bd04` (14 rows, indexed) | `file_search` grounding |
| Invent dataset | `9f413652-e1d3-4912-bdbe-6efbca811be5` (300 rows, quality A) | Offline evaluation |
| Chat model | `deepseek-v4-flash` | Critic |

---

## 4. Folder and file reference

```
.
├── demo-app/api/          the monitored service (target of faults)
├── sentinel/              the autonomous incident-response system
│   ├── knowledge/         runbooks uploaded to Adaption
│   ├── templates/         dashboard (Jinja2 + HTMX)
│   └── tests/             unit, integration and security tests
├── prometheus/            scrape config
├── scripts/               demo, load and evaluation tools
├── docs/                  contracts, guides, evaluation, slides
├── verification/          independent code-review reports per stage
└── *.md / compose / Makefile
```

### Root
| File | Purpose |
|---|---|
| `docker-compose.yml` | Stack (project `sentinel`): `postgres`, `api` (labels `sentinel.managed=true`, `sentinel.depends_on=postgres`), `prometheus`, `sentinel` (mounts the repo read-only at `/workspace`, plus the Docker socket and the `sentinel_data` volume) |
| `Makefile` | `up` (build api:v1/v2 and start), `down`, `demo F=F1\|F2`, `eval`, `test` |
| `.env.example` | Every configuration variable (§1.2). Copy it to `.env`, which git ignores. |
| `.gitignore` | Ignores `.env`, caches and local data |
| `requirements-sentinel.txt` | Sentinel dependencies: FastAPI, uvicorn, Jinja2, httpx, docker, PyYAML, `adaption` SDK, pytest |
| `README.md` | Quick start, the Adaption features used, what data leaves the machine, credits used |
| `implementation_plan.md` | The lean 5–6 h build plan: stages S0–S5, demo faults, descoped list |
| `PDR.md` | Product requirements and design, with an "As-built scope" section |
| `requirements.md` | Requirement IDs traced to the problem statement, plus §10 as-built status |

### `demo-app/api/`
| File | Purpose |
|---|---|
| `main.py` | FastAPI demo service: `/health`, `/work` (Postgres-backed request), `/metrics` (Prometheus), `/fault` page with token-protected faults: `/fault/cpu` (F1, CPU burn in `process_report_batch`), `/fault/errors` (F2, 50% errors in `run_work_query`), `/fault/multi` (F3, both at once: two red AST nodes, one restart fixes both) and `/fault/db` (F4, runaway rollup queries pin postgres CPU; restarting postgres is high risk, so Sentinel shows Approve/Reject at the top of the dashboard). The `v2` image returns HTTP 500 with a traceback (bad deploy). |
| `Dockerfile` | Builds `api:v1` or `api:v2` via the `API_VERSION` build arg |
| `requirements.txt` | Demo app dependencies |
| `test_main.py` | Demo app tests |

### `sentinel/`
| File | Purpose |
|---|---|
| `app.py` | FastAPI app and `SentinelEngine`. It runs the poll loop, alert correlation, incident workers, the debate → governance → execution → verification pipeline, the memory worker, dashboard view building and the routes listed below. |
| `monitor.py` | `sample()` reads metrics from Prometheus and Docker stats; `logs()`, `events()` and `dependencies()` (from `sentinel.depends_on` labels) |
| `detector.py` | `Detector.observe()`: rolling baseline, Z-score, 3-of-4 breach rule, warm-up, hard limits (errors ≥ 10 %, CPU ≥ 90 %) that alert even during warm-up and are never learned, a baseline frozen during incidents, and immediate critical Docker events. A new kind of alert on a service whose incident is already verifying or awaiting approval opens its own incident. `baseline_p95()` is used by the verifier. |
| `rca.py` | AI root cause: `redact()`, the evidence pack, the Detective/Critic prompts and schemas, the Adaption Responses and chat clients, the Ollama and rules fallbacks, the citation validator, `diagnose()`, `remember_outcome()`, `detective_only()` (eval) and `active_provider_info()` |
| `governance.py` | `load_policy()`, `propose()` (allowlist, risk, confidence and consensus gate), `decide()` (token approval with expiry), `expire()`. Holds the shared DB lock. |
| `executor.py` | `execute()`: Docker restart, and rollback via `API_TAG=v1` with compose. Acts only on managed containers. |
| `verifier.py` | `verify()` over a 30 s health window; `next_action()` and `handle_failure()` pick the next allowlisted action (a rollback only if the incident's evidence shows an image change) or escalate |
| `astmap.py` | `build()` turns the demo app's source into function nodes using the stdlib `ast` module and docstrings; `locate_fault()` uses traceback frames or `node=` log markers |
| `db.py` | SQLite schema (incidents, alerts, evidence, diagnosis, debate, actions, verifications, timeline, audit), `connect`, `insert`, `update`, read-only `query`, `transaction` |
| `adaption_client.py` | Cached (60 s) platform status through the Adaption SDK: stack (looked up by `model_id`), runbook dataset and index, eval dataset and quality. Never raises; errors are sanitized. |
| `policy.yaml` | Autonomy flag, managed label and targets, max attempts, `min_confidence`, approval timeout, the action allowlist with risk levels, high-risk targets |
| `Dockerfile` | Sentinel image |
| `knowledge/runbooks.jsonl` | 14 SRE runbooks (RB-01…RB-14): symptoms, diagnosis steps, root cause, action, risk, verification |
| `templates/index.html` | Page shell; HTMX polls `/partials/dashboard` every 2 s |
| `templates/partials/dashboard.html` | Health, alerts, incidents, agent chat, actions, timeline |
| `templates/partials/astmap.html` | Green/red AST node map |
| `templates/partials/ai_provider.html` | Active AI provider and model |
| `templates/partials/adaption_platform.html` | Adaption stack, knowledge base, eval dataset, provider usage |
| `templates/partials/ai_evaluation.html` | Server-side SVG charts and the confusion table |

**Sentinel HTTP routes**
| Route | Purpose |
|---|---|
| `GET /` and `GET /partials/dashboard` | Dashboard page and its live fragment |
| `GET /health` | Liveness |
| `GET /api/incidents`, `GET /api/incidents/{id}` | Incident list and detail as JSON (diagnosis, debate, actions, timeline) |
| `POST /api/actions/{id}/decide` (alias `/actions/{id}/decide`) | Approve or reject with `{approve, token}` |
| `GET /incidents/{id}/report` | Markdown incident report |

### `sentinel/tests/`
| File | Covers |
|---|---|
| `test_db.py` | Schema, read-only query guard, transactions |
| `test_monitor.py` | Metric, log and event collection, with mocks |
| `test_detector.py` | Baseline, Z-score, 3-of-4 rule, freezing, events, duplicate incidents |
| `test_astmap.py` | AST node building and fault location |
| `test_rca.py` | Debate flow, validation, fallbacks, Adaption payloads (reasoning, schema, tool_choice, token floors, truncation), deadline |
| `test_security.py` | Prompt-injection containment, redaction, key never logged, disallowed actions rejected |
| `test_governance.py` | Allowlist, risk, confidence gate, token approval and expiry, kill switch, audit |
| `test_app.py` | Full engine loop (F1/F2), routes, dashboard rendering, memory worker, shutdown ordering |
| `test_adaption_client.py` | Platform status caching and errors; eval parsing, stratified sampling, 429 retry, safety metrics |
| `test_adaption_stack.py` | Stack lookup by `model_id` or UUID, error sanitizing |
| `test_eval.py` | `scripts/eval.py` helpers |

### `scripts/`
| File | Purpose |
|---|---|
| `demo.sh` | `demo.sh F1\|F2`: load, warm-up, fault injection, live state transitions, MTTR |
| `load.sh` | Steady traffic loop against `/work` |
| `eval.py` | Live evaluation: repeated F1 and F2 runs, MTTR and outcome table |
| `eval_adaption.py` | Offline Detective evaluation on the Adaption Invent dataset: stratified sample, 4 s pacing and 429 backoff, accuracy and safety metrics, JSON and Markdown output |

### `prometheus/`
| File | Purpose |
|---|---|
| `prometheus.yml` | Scrapes `api:8000/metrics` |

### `docs/`
| File | Purpose |
|---|---|
| `contracts.md` | Frozen module interfaces (db, monitor, detector, astmap, rca, governance, executor, verifier) |
| `adaption_contract.md` | Adaption integration contract: environment variables, Responses payload, the functions `rca.py` exports |
| `agy_common.txt` | Standard instruction prefix used for the AI coding agents |
| `evaluation_adaption.md` | Latest 30-case evaluation report |
| `presentation.md` | 10-slide deck content |
| `GUIDE.md` | This document |

### `verification/`
Independent review reports, one per build stage. S0–S4 are the core stages, S6 is the Adaption integration and S7 is live Adaption fixes. Each lists PASS/FAIL and numbered findings with file:line; the fixes were applied after each report.
