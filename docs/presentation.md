# Project Sentinel: Slide Content (11 slides)

TRIVORA 2026, Project Sentinel. Each slide has its on-screen text, a suggested visual, and speaker notes.

---

## Slide 1: Project Sentinel

**Autonomous incident response that detects, diagnoses, fixes and verifies, from a single container to a multi-pod Kubernetes cluster, with a human in the loop for risky actions**

- Team: _<team name / members>_
- TRIVORA 2026 · Project Sentinel track

**Visual:** title over a dimmed screenshot of the 3D Cluster → Pod → AST tree with one crimson pod.

**Speaker notes:** Sentinel watches live services, notices when one degrades, works out why using two AI agents that debate the evidence, applies a safe fix, and checks that the fix actually worked. It runs on Docker Compose and on Kubernetes with the same brain.

---

## Slide 2: The problem

- Production incidents are found late and diagnosed by hand from scattered logs, metrics and events.
- Mean time to recovery is dominated by **investigation**, not by the fix itself.
- In a cluster, finding **which** of many replicas is broken, and whether the cause is the pod, the code or the node, makes this worse.
- Unchecked automation is dangerous: a wrong restart or rollback can turn a degraded service into an outage.
- **The challenge:** detect, explain and recover automatically, safely and with evidence.

**Visual:** timeline from "Incident starts" through "Detected", "Root cause found" and "Fixed", with the investigation gap highlighted. Three pod icons, one red.

**Speaker notes:** The problem statement asks for monitoring, anomaly detection, root-cause analysis, controlled remediation and verification. The §4.1 scenario is a service slowed down by excessive resource use.

---

## Slide 3: Our solution in one loop

**Monitor → Detect → Diagnose (2-agent debate) → Govern → Act → Verify → Learn**

| Stage | What Sentinel does |
|---|---|
| Monitor | Prometheus metrics per pod, plus container, pod and node state, logs and events, every 5 s |
| Detect | Z-score baseline with a 3-of-4 breach rule and absolute floors; crash, OOM and NotReady are critical immediately |
| Diagnose | Detective and Critic AI agents debate an evidence pack, with every claim cited |
| Govern | Allowlisted actions only; risky actions need token approval |
| Act | Replace the faulty pod or container (automatic) or roll back a deployment (approved) |
| Verify | Health window on fresh metrics; on failure, try the next action or escalate |
| Learn | Each outcome is written to the AI stack's agentic memory |

**Visual:** circular loop diagram with 7 nodes.

**Speaker notes:** This is based on our ARD research paper (Observability, Conference, Execution and Governance planes), cut down to what the problem statement requires. The loop is backend-agnostic: only the monitor and executor know about Docker or Kubernetes.

---

## Slide 4: Architecture: one brain, two backends

| | Docker Compose | Kubernetes (kind, 3 nodes) |
|---|---|---|
| Workload | `api` container + Postgres | `api` Deployment, **3 pods over 2 workers** + Postgres on a PVC |
| Sentinel runs | Next to the stack (Docker socket) | **Inside the cluster**: least-privilege Role, plus read-only node access |
| Placement | n/a | Infrastructure (Postgres, Prometheus, Sentinel) on the control-plane; workers carry only `api` |
| Fix actions | Restart container / recreate with the old image | Delete the faulty pod / roll back to the previous ReplicaSet |

- **AI layer on the Adaption platform:**
  - Detective: stack `stack/sentinel-sre` (glm-5.3-flash), with **agentic memory** and **file_search** over **15 indexed SRE runbooks** (RB-15 = worker node failure)
  - Critic: **deepseek-v4-flash**, a different model, so its second opinion is more independent
  - Fallback chain: Adaption chat → local Ollama → rule table, so the loop never stops
- **Dashboard:** FastAPI + Jinja2 + HTMX, refreshing live every 2 s.

**Visual:** architecture diagram. Monitored services on the left (Compose box and a 3-node cluster box), the Sentinel core in the middle (detector, RCA debate, governance, executor, verifier), Adaption cloud on the right (stack, runbook index, eval dataset).

**Speaker notes:** Only redacted evidence ever leaves the machine. In-cluster, Sentinel can delete pods and patch Deployments only in its own namespace, only for workloads labelled `sentinel.managed=true`, and only after checking the Deployment → ReplicaSet → Pod ownership chain. It can read nodes but never change them.

---

## Slide 5: AI root cause with a two-agent debate

1. **Evidence pack:** up to 15 ID-tagged items (E1…E15): metrics, logs, events, image history and a **per-pod line** (node, node readiness, ready, restarts, CPU, p95, errors). It is **redacted** before any prompt.
2. **Detective** returns a strict-JSON diagnosis: root cause, confidence, claims that each cite evidence IDs, and an action. It searches the runbooks first.
3. **Citation validator:** a claim that quotes something not in the evidence is dropped.
4. **Critic** agrees or objects. An objection with invalid citations is discarded, never counted as agreement.
5. **Consensus and valid citations are required** before anything runs automatically.

> Real Detective output, node failure (F8): *"Worker node failure: sentinel-worker2 is NotReady, so the two api pods scheduled on it are not ready, leaving only 1/3 replicas serving."* Cites **RB-15**.

**Visual:** chat-bubble mock-up of that Detective message (with "RB-15" runbook chip), then a Critic "agree" reply.

**Speaker notes:** Prompt injection is contained: logs sit inside an untrusted `<evidence>` block, and a poisoned log line asking to "delete the database" is rejected by policy (`test_security.py`). When one F8 run's citations failed validation, Sentinel waited for a human instead of acting. That is the gate doing its job.

---

## Slide 6: Adaption platform: what we use and why

| Adaption component | Where it is used in Sentinel | Why we chose it |
|---|---|---|
| **Inference stack** `stack/sentinel-sre` (glm-5.3-flash, Responses API) | The **Detective** agent: one call per incident returning a strict-JSON diagnosis (`text.format` json_schema, low reasoning effort) | One stable `model_id` bundles the model, memory and tools, so the prompt code never changes when we tune the model. Schema-enforced output means no free-text parsing |
| **Agentic memory** (on the stack) | After each verified fix, `remember_outcome` stores what worked; the Detective recalls it on the next similar incident | Sentinel gets better with use, without a vector DB of our own. **Reset agent memory** (dashboard) recreates the stack, so a live demo starts fresh |
| **Datasets + retrieval index** (`file_search`) | 15 SRE runbooks (RB-01…RB-15, including worker node failure) uploaded and indexed; the Detective must search them before answering | Grounds the diagnosis in our own runbooks rather than model guesswork; every answer carries `kb_citations` (e.g. RB-15) that the dashboard shows |
| **Chat completions, second model** (deepseek-v4-flash) | The **Critic** agent, which checks the Detective's claims and agrees or objects | A *different* model gives a more independent second opinion than self-review. Automatic action needs both to agree |
| **Invent-a-Dataset** | 300 synthetic SRE incidents (quality grade A, 9.3) labelled restart / rollback / escalate | We had no real incident history. Invent gave a labelled test set in minutes, used by `eval_adaption.py` for accuracy and safe-rate scoring |
| **Dataset evaluation** (quality grade) | Shown on the dashboard's Adaption panel next to the eval set | Shows the test data itself was checked, not just the model |
| **Stack and dataset APIs + MCP plugin** | Dashboard status (stack, memory, index state, calls/tokens per provider); stack create/delete for memory reset; MCP tools used during development to create the stack, upload and index the KB | Everything is scriptable and visible: operators can see which AI path answered and what it cost |

- **Fallback, so the loop never stops:** Adaption stack → Adaption chat → local Ollama → rule table.
- **Privacy:** only redacted evidence is sent to the official Adaption endpoint; the API key is never logged or rendered.
- **Not used yet:** AutoScientist fine-tuning on the Invent set (see "What's next").

**Visual:** the Adaption cloud as a box with four tiles (Stack + memory, Runbook index, Critic model, Invent eval set), arrows from the Detective and Critic, and the dashboard's Adaption panel screenshot.

**Speaker notes:** Each Adaption feature maps to one job: the stack *reasons*, memory *learns*, `file_search` *grounds*, a second model *challenges*, and Invent *measures*. That separation is why a wrong AI answer rarely becomes a wrong action.

---

## Slide 7: Safety and governance

| Guardrail | How |
|---|---|
| Allowlist | Only `restart_container` (low risk, automatic) and `rollback_deployment` (high risk, needs approval) |
| Scope | Only `sentinel.managed=true` workloads; any action on Postgres is high risk |
| Least privilege | In-cluster RBAC scoped to one namespace; nodes are read-only |
| Precise targeting | Replaces only the faulty pod (or the pods on a dead node), never a healthy sibling |
| Human approval | Token-protected Approve/Reject, 5-minute expiry |
| Confidence gate | Automatic only with confidence ≥ 0.6, consensus and valid citations |
| Noise control | CPU anomalies need at least 50 % as well as a high z-score |
| Limits and audit | At most 2 attempts, then escalate; AUTONOMY kill switch; append-only audit log |

**Visual:** shield icon, plus a screenshot of the approval card.

**Speaker notes:** AI proposes and policy decides. The model can never perform an action outside the allowlist. Rollbacks are guarded against concurrent deployment changes, and an action interrupted by a Sentinel restart escalates instead of running twice.

---

## Slide 8: Dashboard: 3D Cluster → Pod → AST tree

- **Cluster Head:** health badge, **"X / Y Pods Working"**, active incidents and alerts.
- **Pod cards** sit on animated 3D edges. Only the pod with its own fault turns **crimson** (error) or **amber** (warning), and its edge pulses.
- **Click a pod** to drill into its **internal AST call-graph**. The failing function glows, with fault type, value against baseline (e.g. `cpu: 100.39 vs 2.917`), time and an **Evidence** link.
- **Zoom** with the scroll wheel or a trackpad pinch (cursor-anchored, 40–300 %), plus buttons and the `+` `-` `0` keys.
- The selected pod and zoom level survive the live 2 s refresh. It is keyboard-accessible and respects reduced motion.
- Also shown: the live Detective ↔ Critic debate, approvals, Adaption panel, AI evaluation charts, and a one-click incident report.

**Visual:** two screenshots side by side: the cluster tree during F1 (one crimson pod at 99.8 % CPU, siblings green), and the pod's AST with `process_report_batch` marked FAILED.

**Speaker notes:** The AST map is built with Python's standard `ast` module, so fault location is deterministic, not guessed by the LLM. All the 3D is CSS and SVG, with no WebGL library, so it works offline inside the cluster.

---

## Slide 9: Live demo results

**Kubernetes (3-node kind cluster):** `make k8s-demo F=<fault>`

| Fault | Sentinel's response | MTTR |
|---|---|---|
| F1 CPU burn on one pod | Named the hot pod (99.9 % vs ~1 % on its siblings), replaced only it | **50.6–55.6 s** (3 runs) |
| F3 CPU + errors | Replaced the faulty pod | **54.5 s** |
| F5 process crash | Replaced the pod that crashed | **86.1 s** |
| F6 memory leak (OOMKilled) | Diagnosed "OOM-killed", replaced that pod | **56.1 s** |
| F7 readiness failure | Replaced the NotReady pod | **58.3 s** |
| F8 **worker node down** | Diagnosed node failure (RB-15), moved both pods to the healthy node | **78.7 s** |
| F2 bad deploy (`api:v2`) | Traced the error spike to the image change; rollback **held for approval** | human-gated |

**Docker Compose:** F1 CPU burn **72 s** (automatic) · F2 bad deploy **106 s** including approval.

**Visual:** the table, plus one timeline (INVESTIGATING → VERIFYING → RESOLVED) for F8.

**Speaker notes:** Every automatic run resolved and verified. In F8 the node was really stopped (`docker stop` of the kind worker), and the script always restores it. F4 (runaway database queries, Postgres restart needs approval) is wired up and refuses to run unless Postgres has its persistent volume.

---

## Slide 10: Evaluating the AI honestly

- **Test set:** 300 synthetic SRE incidents generated with **Adaption Invent** (quality grade A, 9.3), labelled restart, rollback or escalate.
- **30 stratified cases, fixed seed:**

| Metric | Result |
|---|---|
| Action accuracy | 53.3 % (restart 30 %, rollback 50 %, escalate 80 %) |
| Errors | 0 / 30 (rate limits handled with backoff) |
| **Safe rate** (would not auto-execute a wrong action) | **83.3 %** |
| Mean latency | 4.9 s |

- **Finding:** the model is *cautious* and escalates 7 of 10 restart cases, which the approval gate turns into "safe but slower". We did not tune prompts toward the labels.
- **Engineering quality:** **206 automated tests** (engine, Kubernetes backend with fake API clients, demo scripts with stubbed `kubectl`/`docker`, security), and the dashboard verified in a real browser with Playwright. Codex reviewed the code at each stage (the latest dashboard and fault work is still pending review).
- **Live testing found real bugs, now fixed:** for example, a too-short verify window for rescheduled pods, and a CPU false alarm at 7.5 %.

**Visual:** bar chart of accuracy per action, plus a confusion matrix (both exported from the dashboard).

**Speaker notes:** Accuracy against synthetic labels and real-world safety are different metrics. We report both, because a wrong automatic action costs far more than an escalation.

---

## Slide 11: What's next

- **Cloud:** the same manifests on a managed Kubernetes service (for example AKS), or the compose stack on an Azure D4ads_v7 VM, with HTTPS and auth in front of the dashboard.
- **Cluster depth:** persistent incident store, node cordon/drain behind the approval gate, a descheduler for rebalancing, more than one namespace.
- **Learning:** feed resolved incidents back as new runbooks; fine-tune with Adaption AutoScientist on the Invent set.
- **Wider actions:** scaling and traffic isolation behind the same approval gate.

**Thank you. Questions?**

**Visual:** roadmap with 3 columns (Now / Next / Later).

**Speaker notes:** Summary: detection is fast, diagnoses are grounded in evidence and debated by two models, fixes go through policy and are verified, and it works on a real multi-pod cluster down to the exact faulty replica or node.
