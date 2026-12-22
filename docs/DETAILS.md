# Project Sentinel: technical details

The full design notes. For a short overview, see the [main README](../README.md). File paths are relative to the repo root.

Autonomous incident monitoring, root-cause analysis, governed remediation, and recovery verification for containerized services.

## Problem and Solution

**Problem:** Production incidents in microservice stacks require operators to correlate metrics, logs, container events, and code structure under time pressure—often repeating manual triage for common faults like CPU saturation or bad deployments while risking unsafe automated actions.

**Solution:** Project Sentinel runs an end-to-end closed-loop SRE pipeline over a Docker Compose stack (`api` + `postgres` demo services alongside `prometheus` and `sentinel`, sending redacted evidence to Adaption's cloud API with host Ollama as local fallback):

```
monitor (5 s) ─▶ detect (Z-score / events) ─▶ AI RCA (Detective + Critic) ─▶ policy & approval ─▶ execute (label-scoped) ─▶ verify (30 s) ─▶ record (SQLite) & dashboard
```

- **Low-risk autonomous self-healing (`F1`):** CPU saturation on `api` triggers detection, evidence-cited AI diagnosis, automatic `restart_container`, 30 s verification, and `RESOLVED` state recording.
- **High-risk human-in-the-loop (`F2`):** Deploying `api:v2` (50% HTTP 500s on `/work`) triggers diagnosis recommending `rollback_deployment`, which is held at `AWAITING_APPROVAL` until an operator approves via the dashboard or API with `SENTINEL_TOKEN`.
- **Kubernetes mode (`SENTINEL_BACKEND=k8s`):** The same loop monitors a 3-node kind cluster: an `api` Deployment with 3 pods spread over 2 workers, and Postgres, Prometheus and Sentinel on the control-plane. Sentinel runs in-cluster under least-privilege RBAC and works per pod: it names the faulty replica, deletes only that pod (or every pod on a dead node), rolls Deployments back to a previous ReplicaSet, and reads node readiness. Faults **F1–F8** (CPU, bad deploy, multi-node, database, crash, OOM, readiness, worker node down) are scripted. In live runs, six resolved automatically (F1, F3, F5–F8) with MTTR 50–86 s, and F2 was held for approval as designed. F4 has not been run live. See `GUIDE.md` §1.9.
- **Dashboard:** a 3D Cluster → Pod → AST diagnostic tree. Faulty pods glow amber or crimson; click a pod to see its function call-graph with the failing function highlighted, zoom with the wheel or a pinch, and open the cited evidence. There is also a live Detective ↔ Critic debate, approvals and an audit trail.

---

## Architecture and Data Flow

```text
+-------------------+       /metrics        +--------------------+
|   demo-app api    | <-------------------- |     Prometheus     |
|  (api:v1 / v2)    |                       |  (127.0.0.1:9090)  |
| sentinel.managed  |                       +---------+----------+
+----+---------+----+                                 |
     |         |                                      | PromQL (5 s)
     | SQL     | Docker stats / logs / events         v
     v         +---------------------------> +--------+-----------+
+----+--------------+                        |                    |
|     PostgreSQL    |                        |      Sentinel      |
| sentinel.managed  |                        |  (FastAPI :8080)   |
+-------------------+                        +----+-----+----+----+
                                                  |     |    |
       POST /api/v1/responses                     |     |    | SQLite WAL
       (stack/sentinel-sre + KB file_search       |     |    v
        + redacted evidence; /api/v1/chat Critic) |     |   +----------------+
       +------------------------------------------+     |   | sentinel_data  |
       v                                                |   | (/data/        |
+--------------------+     local fallback               |   |  sentinel.db)  |
| Adaption Cloud API | <-- (POST /api/chat) ------------+   +----------------+
| (glm-5.3-flash /   |     +---------------+
|  deepseek-v4-flash)|     |  Host Ollama  |
+--------------------+     |  (:11434)     |
                           +---------------+
```

### Data Flow

1. **Monitoring (`sentinel/monitor.py`):** Polls every 5 s for Prometheus `p95` latency, `error_rate`, and `rps`, plus Docker CPU %, memory, state, health, logs, and `die`/`oom`/`health_status` events for containers in Compose project `sentinel` labelled `sentinel.managed=true`. Builds the service dependency map from `sentinel.depends_on`.
2. **Detection & Correlation (`sentinel/detector.py`):** Maintains a rolling 2-minute baseline (after a 1-minute warm-up, frozen while an incident is open). Raises an alert when `Z > 3` on 3 of the last 4 samples, or immediately on `die`, `oom`, or `unhealthy` events. Correlates alerts within 60 s on the same service or a linked dependency into a single incident.
3. **AST Fault Mapping (`sentinel/astmap.py`):** Parses `demo-app/api` with Python's `ast` module into function/service nodes (populated from function docstrings) and maps tracebacks or `node=<function>` log markers deterministically to the failing node (`service:api` fallback).
4. **Root Cause Analysis (`sentinel/rca.py`):** Builds an evidence pack (up to 15 items `E1..E15`), redacts secrets, and runs a two-agent debate (Detective -> Critic -> optional single Detective revision) using Adaption's cloud API (with host Ollama as local fallback) and strict JSON schemas plus citation verification, falling back to a deterministic rule table if both are unavailable.
5. **Governance & Execution (`sentinel/governance.py`, `sentinel/executor.py`, `sentinel/policy.yaml`):** Validates the recommended action against the allowlist (`restart_container`, `rollback_deployment`), `sentinel.managed=true`, the `AUTONOMY` kill switch, confidence (`>= 0.6`), consensus, and citation validity. Low-risk `restart_container` on `api` runs automatically; high-risk actions (`rollback_deployment`, or any action on `postgres`) require `SENTINEL_TOKEN` approval within 300 s. All decisions are recorded in an append-only `audit` table.
6. **Verification (`sentinel/verifier.py`):** Waits for container readiness and watches for a 30 s window (`p95 <= 1.3x` baseline, `error_rate < 2%`, healthy state). On failure, selects the next untried allowlisted action (up to `max_attempts_per_incident: 2`) or transitions to `ESCALATED`.
7. **Dashboard & API (`sentinel/app.py`, `sentinel/templates/`):** Single-page FastAPI + Jinja2 + HTMX dashboard polling `/partials/dashboard` every 2 s (`GET /api/incidents`, `GET /api/incidents/{id}`, `POST /actions/{id}/decide`, `POST /api/actions/{id}/decide`), showing service health, alerts, incidents, live Detective/Critic debate turns, clickable evidence IDs, SVG AST node map, Approve/Reject controls, and Markdown report export.

---

## Generative AI Design, Safeguards, and Evaluation

- **Model & Provider Fallback Chain:**
  - **Primary (Adaption Cloud API):** When `ADAPTION_API_KEY` (or `ADOPTION_KEY`) is set (and `LLM_PROVIDER` is unset or `adaption`), Sentinel routes Detective turns through Adaption's Responses API (`POST /api/v1/responses`) on `ADAPTION_STACK=stack/sentinel-sre` (`ADAPTION_MODEL=glm-5.3-flash`, `agentic_memory=true`, hybrid `file_search` over `ADAPTION_KB_DATASET_ID`), and Critic turns through `ADAPTION_CRITIC_MODEL=deepseek-v4-flash`. The API key is never logged or rendered.
  - **Local Fallback (Host Ollama):** Whenever Adaption fails or times out (or when `LLM_PROVIDER=ollama` or no `ADAPTION_API_KEY` is set), that turn falls back to host Ollama (`OLLAMA_MODEL=qwen3.5:4b` at `OLLAMA_URL=http://host.docker.internal:11434` via `extra_hosts: host.docker.internal:host-gateway`) with `"think": false`.
  - **Deterministic Rule Fallback:** If both Adaption and Ollama fail, time out, or produce invalid output, a rule table assigns a diagnosis and sets `ai_available=false`.
  - **Telemetry:** Each recorded `debate` turn stores `meta` (`provider`, `model`, `latency_s`, `tokens`, `kb_citations`, `memory`), displayed under each agent message and summed per provider in the dashboard `Adaption Platform` panel.
- **Adaption Platform Features Used, Data Sent, and Credits:**
  - **Features & Why:**
    - *Inference Stack (`stack/sentinel-sre`) with Agentic Memory (`agentic_memory=true`):* Gives the Detective cross-incident memory (`remember_outcome` posts a short summary after each `RESOLVED`/`ESCALATED` incident so recurring faults are recognized faster).
    - *Knowledge Base `file_search` (`ADAPTION_KB_DATASET_ID=a21e754b-a02a-4285-9f93-39f06da1e41c`):* Hybrid retrieval over SRE runbooks during Detective diagnosis, surfacing `kb_citations` in the dashboard.
    - *Multi-model Debate (`glm-5.3-flash` Detective + `deepseek-v4-flash` Critic):* Separates diagnosis generation from adversarial verification across two models.
    - *Invented Eval Dataset & SDK (`ADAPTION_EVAL_DATASET_ID=9f413652-e1d3-4912-bdbe-6efbca811be5`, official `adaption` SDK):* Downloads 300 synthetic SRE incidents (`datasets.download`), tracks dataset quality (`datasets.get_evaluation`), and feeds `scripts/eval_adaption.py` and the dashboard's `AI Evaluation` SVG charts and confusion table.
  - **What Data Is Sent:** Only **redacted** evidence packs (with connection strings, userinfo URLs, JWTs, Bearer tokens, API keys, secret JSON/KV fields, and email addresses stripped by `redact()`) and **redacted** short outcome summaries (`root_cause`, `action`, `verification result`, `MTTR`) are sent to `{ADAPTION_BASE_URL}`. Container credentials, raw `.env` secrets, and `ADAPTION_API_KEY` are never transmitted in prompts or rendered in UI/logs.
  - **Credits Used:** **30 credits** to invent the 300-incident SRE evaluation dataset (`ADAPTION_EVAL_DATASET_ID`), plus token-based inference credits for Detective, Critic, and `remember_outcome` calls.
- **Two-Agent Debate (`sentinel/rca.py`):**
  1. **Detective** diagnoses the root cause, cites `evidence_ids`, assigns `confidence`, and picks an allowlisted `recommended_action` (`max_tokens` / `num_predict=400`).
  2. **Critic** checks the diagnosis against the same evidence pack (`max_tokens` / `num_predict=600`) and returns `verdict` (`agree` or `object`), cited objections, and `suggested_action`.
  3. **Revision (at most 1):** Only if the Critic objects, the Detective revises once within a 60 s total debate deadline (at most 3 LLM calls).
- **Safeguards:**
  - **Redaction (`redact()`):** Strips database connection URLs, userinfo URLs, JWTs, Bearer tokens, known key prefixes, secret JSON/KV fields, email addresses, and `ADAPTION_API_KEY` before any prompt is constructed or sent to Adaption's cloud API or Ollama.
  - **Prompt-Injection Isolation:** Untrusted logs and prior turns are wrapped inside `<evidence>...</evidence>` and `<untrusted>...</untrusted>` blocks with inner tag neutralization and explicit system instructions to treat them strictly as data.
  - **Schema & Allowlist Enforcement:** Adaption `response_format` (`json_schema`, `strict: true`) and Ollama `format` enforce the JSON schema and restrict `recommended_action` / `suggested_action` to `restart_container` or `rollback_deployment`.
  - **Citation Verification:** Every claim must reference existing `E<id>` items, and quoted substrings are checked against the cited evidence using `difflib.SequenceMatcher` (ratio `>= 0.85`); invalid claims are dropped and `citations_valid` is stored.
  - **Policy Gate:** The LLM never invokes Docker directly; every proposed action passes through `governance.propose()` and `executor.execute()`, which enforces `sentinel.managed=true`.
- **Evaluation Harnesses:**
  - **`scripts/eval.py`:** Runs live `F1` × 3 and `F2` × 3 (auto-approving `AWAITING_APPROVAL` actions via `POST /api/actions/{id}/decide` in eval mode, logged to stdout and the report) and writes `docs/evaluation.md` measuring time to detect, expected root-cause label match, citation validity rate, recovery verification, MTTR, and LLM debate latency.
  - **`scripts/eval_adaption.py`:** Runs inside the `sentinel` container (`docker compose exec sentinel python /workspace/scripts/eval_adaption.py --n 30`), downloads the 300-row eval dataset via the `adaption` SDK (`datasets.download`), samples `n` rows with a fixed seed, runs `rca.detective_only`, writes `/data/eval_adaption.json` (rendered as SVG charts + confusion table on the dashboard), and writes `docs/evaluation_adaption.md` when `/workspace` is writable (or prints it).

---

## Setup and Demo Commands

### Prerequisites

- Docker Engine and Docker Compose plugin (`docker compose`)
- `ADAPTION_API_KEY` (optional; when set, `LLM_PROVIDER` defaults to `adaption` and redacted evidence is sent to Adaption's cloud API) and/or host Ollama listening on port `11434` with `qwen3.5:4b` as the local fallback (no Ollama container is started and no model is pulled during setup)
- Python 3.12+
- `curl`

### 1. Configure and Start the Stack

```bash
cp .env.example .env
# Edit .env and set a strong SENTINEL_TOKEN value
make up
```

`make up` builds `api:v1` and `api:v2` and starts `postgres`, `api`, `prometheus`, and `sentinel` under Compose project `sentinel` (`sentinel` connects to the host's Ollama at `http://host.docker.internal:11434`).

### 2. Run Unit Tests (Offline, No Docker/Ollama Required)

```bash
make test
```

### 3. One-Command Demo

- **F1 (Autonomous Self-Healing — CPU saturation):**

  ```bash
  make demo F=F1
  # or: bash scripts/demo.sh F1
  ```

  Starts steady load (`scripts/load.sh` at ~10 req/s), waits for the baseline warm-up, triggers `POST /fault/cpu` with `SENTINEL_TOKEN`, prints incident state transitions via `GET /api/incidents`, and prints the dashboard URL (`http://localhost:8080`).

- **F2 (Human Approval — Bad Deployment `api:v2`):**

  ```bash
  make demo F=F2
  # or: bash scripts/demo.sh F2
  ```

  Deploys `api:v2` under steady load. When the incident reaches `AWAITING_APPROVAL`, open the printed dashboard URL and Approve/Reject using `SENTINEL_TOKEN`.

### 4. Failure-Handling Checks (§5.2)

1. **LLM Outage Fallback:**
   With `ADAPTION_API_KEY` invalid/unreachable, each turn automatically falls back to host Ollama. If host Ollama is also stopped (or `OLLAMA_URL` points to an unreachable port), then run:
   ```bash
   make demo F=F1
   ```
   Sentinel falls back to the rule table, flags the incident `ai_available=false`, and heals `api`. Restart the host Ollama service afterwards.
2. **Sentinel Restart Persistence:**
   ```bash
   docker compose -p sentinel restart sentinel
   ```
   Incident, alert, diagnosis, action, verification, and audit state persists in SQLite on the `sentinel_data` volume.

### 5. Kubernetes Mode (kind)

```bash
make k8s-up                      # 3-node kind cluster, images loaded, secret from .env, everything deployed
make k8s-demo F=F1               # F1..F8; optional POD=<api pod> to target one replica
make k8s-status                  # pods and nodes
make k8s-down                    # delete the cluster
```

Dashboard: http://localhost:30080 · demo API and fault page: http://localhost:30800/fault. Requires Docker, `kind` and `kubectl`.

### 6. Evaluation and Teardown

```bash
make eval   # runs scripts/eval.py (F1 x 3, F2 x 3) and writes docs/evaluation.md
make down   # stops the sentinel Compose stack
```

---

## Cloud Deployment, Reliability, Scalability, and Cost

- **VM Specification:** Single Ubuntu VM with **4 vCPU / 16 GB RAM** and Docker installed (sized to run host Ollama with `qwen3.5:4b` alongside the Compose stack).
- **Deploy Steps:**
  ```bash
  git clone <repo-url> && cd <repo-dir>
  cp .env.example .env   # set SENTINEL_TOKEN
  make up
  ```
- **Network / Firewall:**
  - Open **only** SSH (`22`) and the Sentinel dashboard port (`8080`) externally.
  - `api` (`127.0.0.1:8000`) and `prometheus` (`127.0.0.1:9090`) bind to localhost only, and host Ollama (`11434`, reachable from `sentinel` via `host.docker.internal:host-gateway`) stays private behind the firewall; `/fault/cpu` is additionally guarded by `SENTINEL_TOKEN`.
  - The dashboard uses `SENTINEL_TOKEN` over HTTP; place an HTTPS reverse proxy in front of port `8080` for long-lived deployments.
- **Reliability:** Containers use `restart: unless-stopped`, SQLite runs in WAL mode on `sentinel_data`, and Sentinel falls back to deterministic rules if Ollama is unreachable.
- **Scalability:** Designed as a single-node Docker Compose prototype monitoring containers labelled `sentinel.managed=true` at a 5 s poll interval. Multi-host scaling would require externalizing Prometheus/database state and replacing direct Docker socket access with a remote agent or socket proxy.
- **Cost Note:** A 4 vCPU / 16 GB cloud VM costs roughly **$0.15–$0.35/hour** depending on provider/region. Adaption cloud API usage incurs per-token charges based on `ADAPTION_MODEL` (tokens per turn and cumulative tokens are shown on the dashboard), while host Ollama acts as a zero-per-token local fallback. **Stop/deallocate the VM when idle** to avoid ongoing compute charges.

---

## Known Limits

- **Cloud LLM data flow:** When `ADAPTION_API_KEY` is configured (or `LLM_PROVIDER=adaption`), redacted incident evidence is sent to Adaption's cloud API (`api.prod.adaptionlabs.ai`). Secrets matched by `redact()` are stripped before transmission, and `ADAPTION_API_KEY` is never logged or rendered.
- **Public read endpoints and HTTP transport:** Action decisions (`POST /actions/{id}/decide` and `POST /api/actions/{id}/decide`) require `SENTINEL_TOKEN`, and the demo `/fault/cpu` endpoint is bound to `127.0.0.1:8000` and token-protected. However, the dashboard (`/`), HTMX partial (`/partials/dashboard`), incident JSON APIs (`/api/incidents`, `/api/incidents/{id}`), and Markdown report export (`/incidents/{id}/report`) do not require authentication and expose redacted incident log excerpts, debate turns, and incident metadata to any client that can reach port `8080`. Because the VM setup exposes port `8080` directly over HTTP, operator approval requests also send `SENTINEL_TOKEN` in plaintext; put an HTTPS reverse proxy with access control in front of Sentinel for long-lived or sensitive deployments.
- **Kubernetes mode:** Sentinel's incident DB is on an `emptyDir` volume, so history resets when its pod restarts. Host Ollama is not reachable in-cluster, so the fallback is the rules engine. Kubernetes never rebalances pods by itself, which is why the F8 demo rebalances first. Automatic actions still need consensus and valid citations, so a run whose citations fail validation waits for approval.
- **Direct Docker socket mount:** Sentinel mounts `/var/run/docker.sock` directly and relies on code-level `sentinel.managed=true` and `com.docker.compose.project=sentinel` checks rather than a Docker socket proxy.
- **Requirement Deviations (Plan §6):**
  - **§3.2 "AI or statistical":** Anomaly detection uses statistical methods (rolling Z-score with a 3-of-4 breach rule), which the problem statement permits. Generative AI is used for root-cause investigation and remediation recommendation.
  - **§3.3 dependencies:** The dependency graph is static (parsed from `sentinel.depends_on` Docker Compose labels), covering the `api` → `postgres` relationship.
  - **§3.5 alternative strategies:** On verification failure, Sentinel tries the next untried allowlisted action (up to `max_attempts_per_incident: 2`) and otherwise escalates to a human operator with a report. There is no automated learning loop.

---

## Third-Party and AI Tool Disclosure

| Category | Name | Role / Data Boundary |
|---|---|---|
| Cloud LLM Provider | Adaption Cloud API (`glm-5.3-flash`, `deepseek-v4-flash`, `api.prod.adaptionlabs.ai`) | Primary Detective (`stack/sentinel-sre` + `agentic_memory` + KB `file_search` via `/api/v1/responses`), Critic (`/api/v1/chat/completions`), post-incident `remember_outcome`, and `adaption` SDK dataset/eval APIs; receives **only redacted evidence** and redacted outcome summaries |
| Local LLM Fallback | Host Ollama (`qwen3.5:4b`, `host.docker.internal:11434`) | Local fallback when Adaption fails or times out (or when `LLM_PROVIDER=ollama` / no key is set); runs locally with `"think": false` |
| Backend & Dashboard | FastAPI, Uvicorn, Jinja2, HTMX, `httpx`, `adaption`, `pyyaml`, `docker`, `pytest` | HTTP API, HTMX polling UI, Adaption SDK & HTTP clients, policy loading, Docker SDK, unit tests |
| Infrastructure & Services | Docker / Docker Compose, PostgreSQL (`postgres:16-alpine`), Prometheus (`prom/prometheus:v2.55.1`), `psycopg2`, `prometheus_client` | Demo service stack, metrics scraping, container lifecycle |
| AI Development Tool | Claude | Architecture planning, requirements mapping, stage prompting, workflow coordination |
| AI Development Tool | agy (Antigravity) | Source code, template, configuration, test, and documentation implementation |
| AI Development Tool | Codex | Diff review, unit test execution, and stage verification |
