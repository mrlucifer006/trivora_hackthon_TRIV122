# Project Sentinel: Slide Content (10 slides)

TRIVORA 2026, Project Sentinel. Each slide has its on-screen text, a suggested visual, and speaker notes.

---

## Slide 1: Project Sentinel

**Autonomous incident response that detects, diagnoses, fixes and verifies, with a human in the loop for risky actions**

- Team: _<team name / members>_
- TRIVORA 2026 · Project Sentinel track

**Visual:** logo or title over a dimmed dashboard screenshot.

**Speaker notes:** Sentinel watches a live service, notices when it degrades, works out why using two AI agents that debate the evidence, applies a safe fix, and then checks that the fix actually worked.

---

## Slide 2: The problem

- Production incidents are found late and diagnosed by hand from scattered logs, metrics and events.
- Mean time to recovery is dominated by **investigation**, not by the fix itself.
- Unchecked automation is dangerous: a wrong restart or rollback can make an outage worse.
- **The challenge:** detect, explain and recover automatically, safely and with evidence.

**Visual:** timeline from "Incident starts" through "Detected", "Root cause found" and "Fixed", with the investigation gap highlighted.

**Speaker notes:** The problem statement asks for monitoring, anomaly detection, root-cause analysis, controlled remediation and verification. The §4.1 scenario is a service slowed down by excessive resource use.

---

## Slide 3: Our solution in one loop

**Monitor → Detect → Diagnose (2-agent debate) → Govern → Act → Verify → Learn**

| Stage | What Sentinel does |
|---|---|
| Monitor | Prometheus metrics, Docker stats, logs and events, every 5 s |
| Detect | Statistical Z-score baseline with a 3-of-4 breach rule; crash or OOM events are critical immediately |
| Diagnose | Detective and Critic AI agents debate an evidence pack with cited claims |
| Govern | Allowlisted actions only; risky actions need token approval |
| Act | Restart a container (automatic) or roll back a deployment (approved) |
| Verify | 30 s health window; on failure, try the next action or escalate |
| Learn | Each outcome is written to the AI stack's memory |

**Visual:** a circular loop diagram with 7 nodes.

**Speaker notes:** This is based on our ARD research paper (four planes: Observability, Conference, Execution, Governance), cut down to what the problem statement actually requires.

---

## Slide 4: Architecture

- **Docker Compose stack:** demo `api` (FastAPI) + Postgres + Prometheus + Sentinel (FastAPI, SQLite audit store).
- **AI layer on the Adaption platform:**
  - Detective: inference stack `stack/sentinel-sre` (glm-5.3-flash) with **agentic memory** and **file_search** over 14 indexed SRE runbooks
  - Critic: **deepseek-v4-flash**, a different model, so its second opinion is more independent
  - Fallback chain: Adaption chat → local Ollama (qwen3.5:4b) → rule table, so the loop never stops
- **Dashboard:** FastAPI + Jinja2 + HTMX (live 2 s refresh).

**Visual:** architecture diagram. Monitored services on the left, the Sentinel core in the middle (detector, RCA debate, governance, executor, verifier), Adaption cloud on the right (stack, runbook index, eval dataset).

**Speaker notes:** Only redacted evidence ever leaves the machine. The demo runs locally today, and the cloud target is an Azure D4ads_v7 VM running the same compose file.

---

## Slide 5: AI root cause with a two-agent debate

1. **Evidence pack:** up to 15 ID-tagged items (E1…E15) covering metrics, logs, events and image history, **redacted** before any prompt.
2. **Detective** returns a strict-JSON diagnosis: root cause, confidence, claims that each cite evidence IDs, and an action. It searches the runbooks first.
3. **Citation validator:** a claim that quotes something not in the evidence is dropped.
4. **Critic** agrees or objects. An objection whose citations are invalid is discarded, never counted as agreement.
5. **Consensus is required** before anything is executed automatically. There is a 60 s deadline for the whole debate.

**Visual:** chat-bubble mock-up of a Detective message (with "RB-01" runbook chip), then a Critic "agree" reply.

**Speaker notes:** Prompt injection is contained: logs sit inside an untrusted `<evidence>` block, and a poisoned log line asking to "delete the database" is rejected by policy. `test_security.py` proves this.

---

## Slide 6: Safety and governance

| Guardrail | How |
|---|---|
| Allowlist | Only `restart_container` (low risk, automatic) and `rollback_deployment` (high risk, needs approval) |
| Scope | Acts only on containers labelled `sentinel.managed=true`; any action on Postgres is high risk |
| Human approval | Token-protected Approve/Reject, 5-minute expiry |
| Confidence gate | Automatic only with confidence ≥ 0.6, agent consensus and valid citations |
| Limits | At most 2 attempts, then escalate; AUTONOMY kill switch |
| Audit | Append-only log of every proposal, decision and action |

**Visual:** shield icon, plus a screenshot of the approval card.

**Speaker notes:** The rule is that AI proposes and policy decides. The model can never perform an action outside the allowlist.

---

## Slide 7: Dashboard (agent chat and AST node map)

- Service health, alerts, active incidents and timeline.
- **Agent communication:** the live Detective ↔ Critic debate, with evidence links and runbook citations.
- **AST node map** of the demo app's source code:
  - 🟢 **green:** a node is healthy and shows what the function does (from its docstring)
  - 🔴 **red:** a node is faulty and shows which function failed and how (traceback / `node=` log marker)
- **Adaption panel:** stack and memory status, runbook index, provider calls and tokens.
- **AI evaluation panel:** accuracy charts and a confusion table.
- One-click Markdown incident report.

**Visual:** full dashboard screenshot during F1, with the red node `process_report_batch` highlighted.

**Speaker notes:** The AST map is built with Python's standard `ast` module, so it needs no extra dependency. Fault location is deterministic, not guessed by the LLM.

---

## Slide 8: Live demo results

| Fault | What happens | Detective / Critic | MTTR |
|---|---|---|---|
| **F1: CPU burn** (§4.1 scenario) | Latency spikes → restart executed automatically → verified | Restart, cites RB-01 (CPU saturation) / agree | **72 s** |
| **F2: bad deploy** (`api:v2` returns HTTP 500) | Error spike → rollback **waits for human approval** → verified | Rollback, cites RB-05 (bad deployment) / agree | **106 s** (including approval) |

- Detective 4.9–6.4 s, Critic 2.5–3.4 s: the whole AI diagnosis takes under 10 s.
- Every repeated run resolved with zero fallbacks.

**Visual:** two side-by-side incident timelines (INVESTIGATING → VERIFYING → RESOLVED).

**Speaker notes:** Run it live with `bash scripts/demo.sh F1`, then `F2`. Approve the F2 rollback on the dashboard with the operator token.

---

## Slide 9: Evaluating the AI honestly

- **Test set:** 300 synthetic SRE incidents generated with **Adaption Invent** (quality grade A, 9.3), labelled restart, rollback or escalate.
- **30 stratified cases, fixed seed:**

| Metric | Result |
|---|---|
| Action accuracy | 53.3 % (restart 30 %, rollback 50 %, escalate 80 %) |
| Errors | 0 / 30 (rate limits handled with backoff) |
| **Safe rate** (would not auto-execute a wrong action) | **83.3 %** |
| Mean latency | 4.9 s |

- **Finding:** the model is *cautious* and escalates 7 of 10 restart cases, which the approval gate turns into "safe but slower". We did not tune prompts toward the labels.
- Unit and security tests: **135 passing**, plus independent code review (Codex) at every stage.

**Visual:** bar chart of accuracy per action, plus a confusion matrix (both exported from the dashboard).

**Speaker notes:** Accuracy against synthetic labels and real-world safety are different metrics. We report both, because a wrong automatic action costs far more than an escalation.

---

## Slide 10: What's next

- **Cloud:** deploy the same compose stack to an Azure D4ads_v7 VM with HTTPS in front of the dashboard.
- **More faults:** memory leak / OOM, crash loop, database outage, traffic surge (detection exists; demos to add).
- **Learning:** feed resolved incidents back as runbooks; fine-tune with Adaption AutoScientist on the Invent set.
- **Wider actions:** scaling and isolation behind the same approval gate.

**Thank you. Questions?**

**Visual:** roadmap with 3 columns (Now / Next / Later).

**Speaker notes:** Summary: detection is fast, diagnoses are grounded in evidence and debated by two models, fixes go through policy, and every fix is verified.
