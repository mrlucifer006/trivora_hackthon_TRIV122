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
- About 4 GB of free RAM (about 6 GB for Kubernetes mode; stop the Compose stack first).
- For Kubernetes mode: `kind` and `kubectl` on your PATH (tested with kind v0.33.0 and kubectl v1.37.3).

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

To start or stop Docker Compose, Kubernetes, or both in one command (including starting Docker Desktop, syncing to `~/sentinel-run`, resuming an existing kind cluster, and waiting for health checks), run `make start [MODE=compose|k8s|all] [REBUILD=1]` and `make stop [MODE=compose|k8s|all]` (or `scripts/start.sh` directly). `make stop` pauses the kind node containers with `docker stop` rather than deleting the cluster so it can be resumed on the next `make start`.

| URL | What |
|---|---|
| http://localhost:8080 | Sentinel dashboard |
| http://localhost:8000 | Demo API (`/health`, `/work`, `/metrics`) |
| http://localhost:9090 | Prometheus (bound to 127.0.0.1) |

> On Linux with Docker Desktop, the project must be on a path Docker can mount. If it sits on an external drive, copy it first (`rsync -a ./ ~/sentinel-run/`) and run everything from the copy.

### 1.4 Dashboard tour

| Panel | Shows |
|---|---|
| Cluster tree (top of Overview) | The Cluster Head card (health badge, **X / Y Pods Working**, active incidents and alerts) with a card for each pod beneath it. A pod with its own fault signal (hot CPU, not ready, restarts) turns amber or crimson, and the edge leading to it pulses. If no single pod is at fault but the whole service is failing, as with a bad deploy, every pod of that service turns amber. Click a pod, or press Enter/Space, to open its **internal AST**: failing functions glow, with the fault type, the value against baseline, the time and an **Evidence** link. Use **Back to Cluster** or the pod tabs to move around. The selected pod and the zoom level survive the 2 s refresh. |
| AST zoom | In the pod AST view: zoom with the scroll wheel or a trackpad pinch (it keeps the point under the cursor in place), use the **Zoom out / Zoom in / Reset zoom** buttons, or press `+` `-` `0` while the canvas has focus. The range is 40–300 %. |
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

On Kubernetes, the faults F1–F8 (crash, OOM, readiness and worker-node failure included) are run with `make k8s-demo F=<id>`; see §1.9.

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
| Kill switch (Kubernetes) | Set `AUTONOMY=off` in `.env` and run `make k8s-up` again. The secret is recreated and the Sentinel pod restarts with the new value. |
| Scope (Kubernetes) | Only Deployments labelled `sentinel.managed=true` in namespace `sentinel-demo`. Pods are deleted only after the Deployment → ReplicaSet → Pod ownership check. RBAC is namespace-scoped, and nodes are read-only. |
| Noise floor | A CPU anomaly needs at least 50 % CPU as well as a high z-score, so idle noise never restarts a pod |
| Reset agent memory | Analytics page → Adaption panel → **Reset agent memory** (enter `SENTINEL_TOKEN`), or `curl -X POST localhost:8080/api/adaption/reset-memory -H 'Content-Type: application/json' -d '{"token":"<SENTINEL_TOKEN>"}'`. Adaption has no API to delete memories, so Sentinel deletes the `sentinel-sre` stack and recreates it with the same name and settings: same `stack/sentinel-sre` ID, empty memory. Every reset is written to the audit log. Use it before a live demo so the debate starts fresh. |

### 1.8 Troubleshooting

| Symptom | Cause / fix |
|---|---|
| Debate shows provider `ollama` or `rules` | Adaption was unreachable or rate-limited (429). Check the key, then `docker compose logs sentinel \| grep WARNING`. |
| `Adaption responses incomplete: max_output_tokens` | `ADAPTION_REASONING_EFFORT` is missing. Set it to `low`. |
| Stack card shows "unavailable" | `ADAPTION_STACK` doesn't match any stack `model_id` in your Adaption organization |
| Eval cases report errors with 429 | Increase `--delay`. Retries with backoff are automatic. |
| No incident is detected | Hard faults (errors ≥ 10 %, CPU ≥ 90 %) are caught at once; subtler latency changes need ~60 s of steady load first (`scripts/load.sh`) |
| Approval returns 403 | Wrong token, or the approval is older than 5 minutes |
| Sentinel pod crashes with `403 … system:anonymous` | The kubernetes Python client is not `33.1.0` (36.0.0 sends no token in-cluster). Keep the pin in `requirements-sentinel.txt`. |
| http://localhost:30080 does not answer | The kind port mappings exist only if the cluster was created from `k8s/kind-config.yaml`. Run `make k8s-down && make k8s-up`. |
| `F4 needs the PVC-backed postgres` | Postgres was created before the PVC change. Rebuild the cluster: `make k8s-down && make k8s-up` (this wipes the demo data). |
| F8 refuses to stop a node | The target node hosts an infrastructure pod or every api replica. The script rebalances first; check `make k8s-status`. |
| An automatic fault ends in AWAITING_APPROVAL | The Detective's citations failed validation or the agents disagreed, so the gate asks a human. Approve or reject on the dashboard; the next run usually acts on its own. |
| Pod metrics show `-` right after a fix | New pods need about 15 s before Prometheus has a rate window. Verification in Kubernetes mode waits up to 90 s + 60 s for this. |

### 1.9 Kubernetes mode (multi-pod)

Sentinel can also watch a Kubernetes namespace instead of the Compose project. Detection, the AI debate, governance and verification are the same code. Only the backend changes (`SENTINEL_BACKEND=k8s`, `sentinel/k8s.py`).

**Cluster layout**

| Item | Value |
|---|---|
| Cluster | kind `sentinel`: 1 control-plane + 2 workers |
| Namespace | `sentinel-demo` |
| Infrastructure | Postgres (on a PersistentVolumeClaim), Prometheus and Sentinel are pinned to the **control-plane** node, so a worker can fail without taking down the system that watches it |
| Workloads | `api` Deployment with 3 replicas, spread across both workers (preferred anti-affinity), NodePort **30800** |
| Sentinel | Runs inside the cluster as a Deployment under ServiceAccount `sentinel`. Dashboard at **http://localhost:30080** |
| Permissions | A namespaced Role covering pods (get/list/watch/delete), pod logs, events, Deployments (get/list/patch) and ReplicaSets (get/list), plus a read-only ClusterRole `sentinel-node-reader` (nodes get/list). Sentinel cannot change nodes. |
| Scope | Only Deployments labelled `sentinel.managed=true`. A pod is deleted only after its ownership chain (Deployment → ReplicaSet → Pod) has been checked. |

```bash
make k8s-up                     # create the cluster, build and load images, create the secret from .env, deploy (about 5 min the first time)
make k8s-status                 # pods, nodes, restarts
make k8s-demo F=F1              # run fault F1..F8
make k8s-demo F=F5 POD=api-...  # target one specific api pod
make k8s-down                   # delete the cluster
```

The fault injector page is at **http://localhost:30800/fault**. From that page, a fault lands on whichever api pod the NodePort picks. `k8s-demo.sh` instead sends the fault from inside the chosen pod, so it hits exactly that pod and the token never appears on a command line.

**Demo faults and live results** (kind, 2026-12-05)

| Fault | What it does | What Sentinel does | Live result |
|---|---|---|---|
| **F1** CPU burn | Runaway `process_report_batch` on one pod | Deletes the hot pod (auto) | ✅ RESOLVED, MTTR 50.6 / 54.3 / 55.6 s; only the hot pod was replaced |
| **F2** bad deploy | `kubectl set image api=api:v2` (HTTP 500s) | Rolls back to the previous ReplicaSet revision (**approval**) | ✅ Diagnosed (error spike after `api:v1 → api:v2`) and the rollback was proposed; you approve it on the dashboard |
| **F3** multi-node | CPU burn + 50 % errors on one pod | Deletes the faulty pod (auto) | ✅ RESOLVED, 54.5 s |
| **F4** database | Runaway rollup queries pin Postgres CPU | Restarts Postgres (**approval**; the PVC keeps the data) | Not run live yet. The script refuses to run without the PVC. |
| **F5** crash | Process exits; the container restarts | Replaces the pod that crashed (auto) | ✅ RESOLVED, 86.1 s |
| **F6** OOM | Memory leak until OOMKilled | Replaces the OOMKilled pod (auto); the diagnosis says "OOM-killed" | ✅ RESOLVED, 56.1 s |
| **F7** readiness | `/health` returns 503; the pod stays running (liveness is TCP) | Replaces the NotReady pod (auto) | ✅ RESOLVED, 58.3 s |
| **F8** node down | `docker stop` of the worker node hosting the target pod (always restored on exit) | Deletes all pods on the dead node in one action; they reschedule on the healthy worker (auto). The diagnosis cites **RB-15** | ✅ RESOLVED, 78.7 s; no follow-up incident |

F8 safety rules: the script first rebalances the api pods across both workers. It refuses to stop a node that hosts any infrastructure pod, or one that holds every api replica.

**How each signal maps to Kubernetes**

| Concept | Docker backend | Kubernetes backend |
|---|---|---|
| Service | Compose container | Deployment (metrics aggregated across its own pods; CPU = the hottest pod) |
| Health | Container health check | Ready replicas: all ready → `healthy`, some → `starting`, none → `unhealthy` |
| Crash / OOM | Docker events | Pod `restartCount` increases: `OOMKilled` → `oom`, any other restart → `die` |
| Not ready | Health check | A pod not ready for ≥ 15 s that was ready before → `unhealthy` event (fires once per episode) |
| Node failure | n/a | Node readiness is read every sample. The pod evidence shows `node=<name> (NotReady)` and lists the NotReady nodes |
| Logs | Container logs | Last lines from every pod, each prefixed with the pod name |
| Dependencies | Compose labels | `sentinel.depends_on` annotation on the Deployment |
| `restart_container` | Restart the container | Delete the faulty pod: not ready first, then recently restarted, then highest CPU. If 2 or more pods are not ready (dead node), delete all of them in one action. A ready pod is never deleted on that path. |
| `rollback_deployment` | Recreate with the previous image | Patch the Deployment back to the previous ReplicaSet revision's images, guarded against concurrent changes |
| Verification | 30 s readiness + 15 s settle | `SENTINEL_VERIFY_READY_S=90`, `SENTINEL_VERIFY_SETTLE_S=60`, because rescheduled pods need time to become ready and produce metrics |

**Dashboard.** The Overview page opens with the 3D Cluster → Pod → AST tree (see 1.4). Only the pod with its own fault signal turns red, so you can see which replica is broken at a glance.

Notes:
- The kubernetes Python client is pinned to `33.1.0`. With 36.0.0, in-cluster calls go out as `system:anonymous` and are rejected with 403.
- Sentinel's SQLite DB lives on an `emptyDir` volume, so incident history resets whenever the Sentinel pod restarts.
- Host Ollama is not reachable from inside the cluster, so Adaption is the primary provider and the rules engine is the fallback.
- CPU anomalies need at least 50 % CPU as well as a high z-score. This stops idle noise (for example 2 % → 7.5 %) from restarting healthy pods.
- Automatic action still needs consensus and valid citations. If the Detective's citations fail validation, the action waits for approval: the gate working as designed.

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
- **Backends.** The engine reaches the outside world only through hooks (`sample_fn`, `logs_fn`, `events_fn`, `deps_fn`, `images_fn`, `execute_fn`). With the default Docker backend these are `monitor.py`/`executor.py`; with `SENTINEL_BACKEND=k8s`, `_make_engine` wires them to `k8s.Cluster`. Detection, the debate, governance and verification are shared. A monitor hook that raises is logged and skipped, so one bad poll never stops the loop.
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
206 tests currently pass. All LLM and Docker calls are mocked, so tests never touch the network.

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
2. Add a branch to `scripts/demo.sh` and/or `scripts/k8s-demo.sh` (pod-targeted faults go through `kubectl exec` so the token never appears in argv), with stub-based tests in `sentinel/tests/test_k8s_scripts.py`. Optionally add cases to `scripts/eval.py`.
3. Add a runbook line to `sentinel/knowledge/runbooks.jsonl`, then re-upload and re-index it on Adaption (§3.6, "Updating the runbook knowledge base").

**Change the AI provider or models.** Use only the environment variables in §1.2; the code doesn't need to change. A new provider goes in `rca.py` next to `_call_adaption_responses` / `_call_adaption_chat` / `_default_llm`. It must:
- return `(text, meta)` with `provider`, `model`, `latency_s`, `tokens`, `kb_citations` and `memory`;
- raise an exception on any unusable reply, so the fallback chain continues.

### 3.5 Rules that must not be broken
- **Secrets.** The API key goes only to `ADAPTION_BASE_URL`, and only over https with redirects disabled. Never log it, render it or return it. Error text shown on the dashboard is fixed and sanitized.
- **Untrusted input.** Logs and evidence are untrusted. They are redacted (`rca.redact`), wrapped in `<evidence>`, and never treated as instructions.
- **Policy decides, not the model.** The LLM only proposes; `governance.py` decides. Nothing outside the allowlist is ever executed.
- **Eval memory.** Evaluation never writes to stack memory (`detective_only(..., memory=False)`).
- **Shutdown order.** Call `SentinelEngine.stop()` (which joins the workers) before closing a database connection. Closing a sqlite3 connection that a thread is still using segfaults.

### 3.6 Adaption components: what we use and why

| Adaption component | ID / name | Where Sentinel uses it | Why |
|---|---|---|---|
| **Inference stack** (Responses API) | `stack/sentinel-sre` (glm-5.3-flash) | The **Detective**: `rca._call_adaption_responses`, one call per incident, strict JSON via `text.format` json_schema, `reasoning.effort=low` | One stable `model_id` bundles the model, memory and tools, so tuning the model never changes Sentinel's code. Schema-enforced output means no free-text parsing |
| **Agentic memory** | Enabled on the stack | `remember_outcome` stores each verified outcome; the Detective recalls it on similar incidents. Evaluation never writes to memory | Sentinel learns from past incidents without running its own vector store. **Reset agent memory** (§1.7) gives a live demo a fresh start |
| **Datasets + retrieval index** (`file_search`) | Runbooks `a21e754b-a02a-4285-9f93-39f06da1e41c` (15 rows, RB-01…RB-15, indexed) | The Detective is forced to search it (`tool_choice` = `file_search`) before answering; the hits appear as `kb_citations` | Grounds the diagnosis in our own runbooks rather than model guesswork, with citations (e.g. RB-15) the operator can check |
| **Chat completions (second model)** | `deepseek-v4-flash` | The **Critic**: `rca._call_adaption_chat` (max_tokens floor 1500; a truncated reply is rejected) | A different model gives a more independent second opinion; automatic action needs both agents to agree |
| **Invent-a-Dataset** | `9f413652-e1d3-4912-bdbe-6efbca811be5` (300 rows) | `scripts/eval_adaption.py` → `docs/evaluation_adaption.md` and the dashboard's AI-evaluation panel | We had no real incident history; Invent produced a labelled restart/rollback/escalate test set |
| **Dataset evaluation** | Quality grade A (9.3) of the Invent set | Shown on the Adaption panel (Analytics page) | Shows the test data was itself checked, not only the model |
| **Stack and dataset APIs** | `adaption_client.py` | Dashboard status (stack, memory, KB index, eval quality, calls and tokens per provider); stack delete + recreate for the memory reset | Everything is visible and scriptable from Sentinel itself |
| **Adaption MCP plugin** | Claude Code plugin | Development only: creating the stack, uploading and indexing datasets, generating the Invent set | Faster setup without writing one-off scripts |

**Fallback chain.** Detective: Adaption stack → Adaption chat → host Ollama → rule table. Critic: Adaption chat → host Ollama. In Kubernetes mode host Ollama is not reachable, so the rule table is the last step.

**Privacy.** Only redacted evidence and redacted outcome summaries are sent, and only to `ADAPTION_BASE_URL` (`https://api.prod.adaptionlabs.ai`) over https with redirects disabled. The key is never logged or rendered.

**Not used yet:** AutoScientist fine-tuning on the Invent set.

**Updating the runbook knowledge base** (as done for RB-15):
1. Append a line to `sentinel/knowledge/runbooks.jsonl` with the same keys (`runbook_id`, `symptoms`, `diagnosis_steps`, `root_cause`, `action`, `risk`, `verify`). Sentinel validates runbook citations against this local file.
2. Upload the whole file as a new dataset: `processing_mode="raw"`, `column_mapping={"prompt": "symptoms", "completion": "root_cause", "context": ["runbook_id", "diagnosis_steps", "action", "risk", "verify"]}`. Then PUT the file to the presigned URL and complete the upload.
3. Index it with `text_columns=["runbook_id", "original_prompt", "original_completion", "diagnosis_steps", "action", "risk", "verify"]`, and wait until the retrieval index status is `succeeded`.
4. Point Sentinel at the new dataset: set `ADAPTION_KB_DATASET_ID`, or change the default in `rca.py`, `adaption_client.py` and `docker-compose.yml`. Then redeploy (`docker compose up -d sentinel` or `make k8s-up`). Keep the old dataset until the new one is verified.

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
| `Makefile` | `up` (build api:v1/v2 and start), `down`, `demo F=F1\|F2`, `eval`, `test`, `k8s-up`, `k8s-down`, `k8s-status`, `k8s-demo F=F1…F8 [POD=…]` |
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
| `main.py` | FastAPI demo service: `/health`, `/work` (Postgres-backed request), `/metrics` (Prometheus), `/fault` page with token-protected faults: `/fault/cpu` (F1, CPU burn in `process_report_batch`), `/fault/errors` (F2, 50% errors in `run_work_query`), `/fault/multi` (F3, both at once: two red AST nodes, one restart fixes both) `/fault/db` (F4, runaway rollup queries pin postgres CPU; restarting postgres is high risk, so Sentinel shows Approve/Reject at the top of the dashboard), and the cluster faults `/fault/crash` (F5, process exits), `/fault/oom` (F6, memory leak until OOMKilled) and `/fault/unready` (F7, `/health` returns 503 while `/work` keeps serving). The `v2` image returns HTTP 500 with a traceback (bad deploy). |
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
| `adaption_client.py` | `reset_stack_memory()` (recreates the stack to clear its memory) and cached (60 s) platform status through the Adaption SDK: stack (looked up by `model_id`), runbook dataset and index, eval dataset and quality. Never raises; errors are sanitized. |
| `policy.yaml` | Autonomy flag, managed label and targets, max attempts, `min_confidence`, approval timeout, the action allowlist with risk levels, high-risk targets |
| `Dockerfile` | Sentinel image |
| `knowledge/runbooks.jsonl` | 15 SRE runbooks (RB-01…RB-15, RB-15 = worker node failure): symptoms, diagnosis steps, root cause, action, risk, verification |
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
| `POST /api/adaption/reset-memory` (form version: `/adaption/reset-memory`) | Token-protected reset of the Detective stack's agentic memory |

`k8s.py`: Kubernetes backend (`Cluster.sample/logs/events/dependencies/image_tags/execute`), selected with `SENTINEL_BACKEND=k8s`. It reads pods, node readiness and Prometheus per-pod metrics, and deletes pods or patches Deployments only after ownership checks.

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
| `test_k8s.py` | Kubernetes backend with fake API clients: sampling and pod aggregation, node readiness, restart/OOM/NotReady events, victim choice, ownership checks, rollback guards |
| `test_k8s_scripts.py` | `k8s-up.sh` / `k8s-demo.sh` with stubbed `kubectl`/`docker`: context pinning, secrets never in argv, F1–F8 validation, F4 PVC check, F8 node safety, rebalance and restore |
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

| `k8s-up.sh` / `k8s-down.sh` | Create or delete the kind cluster and deploy the stack |
| `k8s-demo.sh` | `k8s-demo.sh F1`…`F8` on the cluster, with optional `POD=<name>`. Faults are sent from inside the target pod; F8 stops and always restores a worker node |

### `k8s/`
| File | Purpose |
|---|---|
| `kind-config.yaml` | 3-node cluster with port mappings for 30080 and 30800 |
| `namespace.yaml`, `postgres.yaml`, `api.yaml` | Demo workloads (`api` has 3 replicas, probes and Prometheus annotations) |
| `prometheus.yaml` | Prometheus with pod discovery via a namespace-scoped Role |
| `sentinel.yaml` | Sentinel Deployment, ServiceAccount, least-privilege Role and RoleBinding, NodePort 30080 |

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
