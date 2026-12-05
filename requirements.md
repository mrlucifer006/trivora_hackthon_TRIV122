# Project Sentinel: Requirements Specification

**Event:** TRIVORA 2026, Project Sentinel (AI-powered Autonomous Operations System)
**Base framework:** Autonomous Runtime Remediation (ARD), from `paper_2025.pdf`
**Upgrade source:** `Project Sentinel Research Synthesis & Upgrade Plan.pdf`
**Acceptance source:** `PROJECT SENTINEL.pdf` (the problem statement)

Companion documents:
- [`PDR.md`](PDR.md) is the Product Requirements Doc. It holds the product, design, and research rationale.
- [`implementation_plan.md`](implementation_plan.md) is the phased build plan.

---

## 0. How to read this document

This document gives every bullet in the problem statement a **stable requirement ID**. Each row is also a row of the traceability matrix.

| Column | Meaning |
|---|---|
| **ID** | `FR` = functional (§3), `FR-4.1.x` = Self-Healing Challenge (§4.1), `ADV` = advanced capability (§4), `INN` = innovation possibility (§4.1), `NFR` = technical requirement (§5), `D` = deliverable (§6), `R` = rule (§7), `REC` = recommended approach (§8) |
| **Requirement** | What the problem statement asks for, paraphrased closely |
| **Acceptance criterion** | The testable condition that proves the requirement is met in the Sentinel prototype |
| **Pri** | **M** = Must (mandatory or core to the demo), **S** = Should, **X** = Stretch |
| **Design** | The section of `PDR.md` where it is designed |
| **Phase** | The phase of `implementation_plan.md` that builds it (`P0`–`P9`, `PX` = stretch) |
| **Verify** | How it is proven: `E2E` = live demo run, `F1`–`F6` = fault scenario in the evaluation suite (implementation_plan §P8), `Unit` = automated test, `Doc` = document review |

**Fault scenarios** used for verification are defined in implementation_plan.md §P8:

| ID | Scenario |
|---|---|
| F1 | CPU burn, which raises latency (the §4.1 scenario) |
| F2 | Memory leak leading to OOM |
| F3 | Container crash |
| F4 | Bad deployment, which raises the error rate |
| F5 | Dependency (DB) outage cascading upstream |
| F6 | Traffic surge |

---

## 1. Core Functional Requirements (Problem Statement §3)

### 1.1 Infrastructure and Service Monitoring (§3.1)

| ID | Requirement | Acceptance criterion | Pri | Design | Phase | Verify |
|---|---|---|---|---|---|---|
| FR-3.1.1 | Monitor application and infrastructure health | Every container labelled `sentinel.managed=true` (state + Docker healthcheck) and the host (CPU, memory, disk) are polled every 5 s | M | PDR §5.2 | P1 | E2E: stop a container and its status turns red within 10 s |
| FR-3.1.2 | Collect logs, metrics and events | Metrics come from Prometheus (cAdvisor, node-exporter, app `/metrics`). Logs come from the Docker logs API. Events come from the Docker events stream (`die`, `oom`, `restart`, `health_status`). All are queryable for at least 24 h | M | PDR §5.2 | P1 | Unit + E2E |
| FR-3.1.3 | Track service availability, response times and resource utilisation | Per service: up/down and availability %, p50/p95 latency, error rate, requests/s, CPU %, memory | M | PDR §5.2 | P1 | E2E: values visible on the dashboard |
| FR-3.1.4 | Display the operational status of monitored components | The dashboard health grid shows green/amber/red per component, plus a dependency map | M | PDR §7 | P1, P6 | E2E |
| FR-3.1.5 | Identify unusual changes in system behaviour | A deviation from the rolling baseline raises a candidate anomaly (see FR-3.2.x) | M | PDR §5.2 | P2 | F1–F6 |

### 1.2 Intelligent Anomaly Detection (§3.2)

| ID | Requirement | Acceptance criterion | Pri | Design | Phase | Verify |
|---|---|---|---|---|---|---|
| FR-3.2.1 | Identify abnormal behaviour using AI or statistical techniques | A rolling Z-score/EWMA runs per metric. Isolation Forest is an optional comparison after the first cloud demo. | M | PDR §5.2 | P2 | Unit (synthetic series) + F1–F6 |
| FR-3.2.2 | Detect unusual traffic, resource spikes, latency increases and service failures | Traffic → F6, resource spikes → F1/F2, latency → F1, failures → F3/F4/F5. Each is detected in at least 4 of 5 runs | M | PDR §5.2 | P2 | F1–F6 |
| FR-3.2.3 | Analyse incoming data and generate meaningful alerts | An alert carries service, metric, observed value, baseline, z-score, start time and evidence link. There is at most one open alert per (service, metric) | M | PDR §5.2 | P2 | Unit + E2E |
| FR-3.2.4 | Distinguish normal variations from critical incidents | Warm up under healthy load and require 3 breaches in 4 distinct fresh samples. Severity maps to info, warning or critical. Target ≤ 1 false alert per hour over at least 2 h of healthy load with ±20 % jitter. | M | PDR §5.2 | P2, P8 | Eval: false-alert count and exposure duration |

### 1.3 Intelligent Root Cause Analysis (§3.3)

| ID | Requirement | Acceptance criterion | Pri | Design | Phase | Verify |
|---|---|---|---|---|---|---|
| FR-3.3.1 | Analyse logs, metrics and events to investigate failures | Diagnostic tools build a compact evidence pack from redacted log excerpts, metric windows, events, deployment history and dependency checks. Assign each item an evidence ID. | M | PDR §5.3 | P3 | Unit + F1–F6 |
| FR-3.3.2 | Identify potential causes of incidents | Up to 3 ranked hypotheses, each with a category, confidence and suspected component. Target: top-1 accuracy ≥ 80 % on F1–F6 | M | PDR §5.3 | P3 | Eval |
| FR-3.3.3 | Understand relationships between services and dependencies | The dependency graph is built from compose labels. The RCA input includes upstream and downstream services, and the blast radius is computed | M | PDR §5.2, §5.3 | P1, P3 | F5 |
| FR-3.3.4 | Correlate multiple alerts related to the same incident | Merge alerts within 60 s when dependency direction, chronology and symptoms support a shared incident. F5 yields one correlated incident. A concurrent unrelated alert stays separate. | M | PDR §5.2 | P2 | F5 + unrelated alert test |
| FR-3.3.5 | Provide explanations supported by operational evidence | Validate observations against cited evidence and check the chronology and dependency path for causal claims. Filter unsupported display and report claims, and track support before filtering. | M | PDR §5.3, §8 | P3 | Unit + Eval (citation and causal support) |

### 1.4 Autonomous Incident Response (§3.4)

| ID | Requirement | Acceptance criterion | Pri | Design | Phase | Verify |
|---|---|---|---|---|---|---|
| FR-3.4.1 | Recommend appropriate recovery actions | Each incident gets a recommended action chosen **only** from the runbook catalogue, with rationale and risk level | M | PDR §5.4, §5.5 | P4 | F1–F6 |
| FR-3.4.2 | Generate actionable remediation workflows | The workflow is an ordered JSON plan: pre-check → state snapshot → action → verification → rollback step. It is rendered on the dashboard | M | PDR §5.5 | P4 | E2E |
| FR-3.4.3 | Support controlled execution of authorised recovery operations | A private executor accepts only approved runbook types and eligible targets in the Sentinel project. It enforces ≤ 3 attempts per incident, ≤ 10 per hour, a replica cap, dry run and a kill switch. Low-risk model proposals require approval if confidence < 0.65, pre-filter support < 0.90 or required causal evidence is absent. Recheck preconditions and reconcile persisted action intent after a crash. | M | PDR §5.4, §5.5 | P4, P7 | Unit + E2E crash during action |
| FR-3.4.4 | Maintain records of actions performed | The audit log is append-only: who/what/when/why, pre-state, result, approval. It can be exported | M | PDR §5.4 | P4 | Unit + E2E |
| FR-3.4.5 | Provide human approval mechanisms for sensitive operations | Medium/high actions require authenticated approval bound to an exact action, target, parameters and expiry. Reject stale or changed proposals and consume valid approvals once. | M | PDR §5.4, §7 | P4, P6 | F4 approval, rejection, expiry and duplicate submission |

### 1.5 Recovery Verification (§3.5)

| ID | Requirement | Acceptance criterion | Pri | Design | Phase | Verify |
|---|---|---|---|---|---|---|
| FR-3.5.1 | Verify whether the executed recovery action resolved the issue | Under continuing gateway load, require fresh samples, minimum request volume, p95 ≤ 1.2 × frozen pre-incident baseline, error rate < 1 % and healthy probes. Inconclusive telemetry pauses automatic follow-up. | M | PDR §5.6 | P5 | F1–F6 + telemetry-gap verification |
| FR-3.5.2 | Monitor service health after remediation | Record the 45 s default observation window after readiness on the incident timeline. | M | PDR §5.6 | P5 | E2E |
| FR-3.5.3 | Identify unsuccessful recovery attempts | A failed verification increments the strike counter and sets the state to `RECOVERY_FAILED` | M | PDR §5.6 | P5 | F1 variant (restart does not fix load-driven CPU) |
| FR-3.5.4 | Suggest alternative recovery strategies when required | Save a reflection, exclude the failed action and choose an eligible alternative based on the evidence. Escalate unresolved incidents after three attempts. A failed restart followed by successful scale is two attempts and one strike. | M | PDR §5.6 | P5 | F1 variant |
| FR-3.5.5 | Maintain incident and recovery history | Incidents, alerts, evidence, actions, verifications and reflections are persisted in SQLite. They appear on a history page and feed the knowledge base | M | PDR §5.6 | P5 | E2E |

### 1.6 User Experience (§3.6)

| ID | Requirement | Acceptance criterion | Pri | Design | Phase | Verify |
|---|---|---|---|---|---|---|
| FR-3.6.1 | Provide an intuitive operational monitoring dashboard | It is a single web UI that updates live (SSE) and has no build step | M | PDR §7 | P6 | E2E |
| FR-3.6.2 | Display active incidents, alerts and service health | It has a health grid, an active incidents list and an alert feed | M | PDR §7 | P6 | E2E |
| FR-3.6.3 | Present AI-generated root cause explanations | The RCA panel shows hypotheses, confidence, clickable evidence citations and the agent transcript | M | PDR §7 | P6 | E2E |
| FR-3.6.4 | Show recommended and executed recovery actions | The actions panel shows recommended → approved → executed → verified status and Approve/Reject buttons | M | PDR §7 | P6 | E2E |
| FR-3.6.5 | Provide incident timelines and recovery reports | Each incident has a timeline and a one-click Markdown/HTML recovery report | M | PDR §7 | P6 | E2E |

---

## 2. Self-Healing Operations Challenge (Problem Statement §4.1)

### 2.1 Required scenario: "increased response times due to excessive resource consumption"

| ID | Requirement | Acceptance criterion | Pri | Design | Phase | Verify |
|---|---|---|---|---|---|---|
| FR-4.1.1 | Detect abnormal response times and resource utilisation | F1 is detected (p95 latency + CPU) within ≤ 15 s of fault start | M | PDR §5.2, §6 | P2 | F1 |
| FR-4.1.2 | Investigate relevant application logs and system metrics | The evidence pack for F1 contains the CPU series, latency series and log templates for the affected service | M | PDR §5.3 | P3 | F1 |
| FR-4.1.3 | Identify the likely cause of the performance degradation | The top-1 hypothesis is "CPU saturation in `api` (runaway worker)" with grounded citations | M | PDR §5.3 | P3 | F1 |
| FR-4.1.4 | Recommend an appropriate remediation action | The recommendation is `restart_container(api)`, or `scale_service(api, +1)` if load-driven | M | PDR §5.4 | P4 | F1 |
| FR-4.1.5 | Execute an authorised recovery workflow (restart / scale) | A low-risk action executes autonomously through the Docker API within 30 s of the decision | M | PDR §5.5 | P4 | F1 |
| FR-4.1.6 | Verify whether the application has recovered | Verification passes (FR-3.5.1) and the incident becomes `RESOLVED` | M | PDR §5.6 | P5 | F1 |
| FR-4.1.7 | Record the incident, diagnosis and recovery outcome | The incident record + report contain the timeline, RCA, action, verification and MTTR | M | PDR §5.6, §7 | P5, P6 | F1 |
| FR-4.1.8 | Safeguards: authorised, controlled environment; approval and rollback for disruptive actions | Only the team's own VM and labelled containers are touched. The risk policy, approvals, pre-action snapshot and rollback are in place (see FR-3.4.3–5) | M | PDR §5.4 | P4 | Unit + F4 |

### 2.2 Additional innovation possibilities (§4.1)

| ID | Requirement | Acceptance criterion | Pri | Design | Phase | Verify |
|---|---|---|---|---|---|---|
| INN-1 | Automatically restart failed services | `restart_container` is low risk and autonomous | M | PDR §5.5 | P4 | F3 |
| INN-2 | Scale infrastructure based on detected demand | `scale_service` (Compose replicas behind nginx) runs within the replica cap | M | PDR §5.5 | P4 | F6 |
| INN-3 | Identify and isolate unhealthy components | The nginx passive circuit breaker (`max_fails=3 fail_timeout=15s`) isolates a failing replica automatically. `isolate_container` removes a whole container from the load-balancer network (medium risk) | S | PDR §5.5 | P4 | F5 variant |
| INN-4 | Roll back problematic deployments in a controlled environment | `rollback_deployment` redeploys the previous image tag. It is high risk and needs approval | M | PDR §5.5 | P4 | F4 |
| INN-5 | Learn from historical incidents and previous recovery outcomes | The knowledge base retrieves similar past incidents, and an action's prior success rate boosts its ranking | S | PDR §5.6 | P5 | F1 rerun (second run picks the proven action first) |
| INN-6 | Coordinate multiple AI agents to investigate and resolve complex failures | Evaluate Detective plus Critic as an optional extension. Stretch: one-round Free-MAD with Detective, Architect, Engineer and Critic, scored by the Chair. | S | PDR §5.3 | P3, PX | F5 |

---

## 3. Advanced Capabilities (Problem Statement §4, optional)

| ID | Capability | What Sentinel does | Pri | Design | Phase | Verify |
|---|---|---|---|---|---|---|
| ADV-1 | Predictive Failure Detection | A linear trend on memory and disk forecasts time-to-exhaustion, and an alert fires before OOM | S | PDR §5.2 | P2 | F2 (alert before the `oom` event) |
| ADV-2 | Intelligent Log Analysis | Drain3 log-template mining. New or rare templates and error-template rate spikes become signals and compress the evidence for the LLM | S | PDR §5.2, §5.3 | P3 | F4 |
| ADV-3 | Multi-Agent Operations | Evaluate optional Critic against Detective with deterministic Chair. Architect and Engineer are stretch roles. | S | PDR §5.3 | P3, PX | Eval comparison |
| ADV-4 | Dependency Mapping | A service graph plus a blast-radius calculation, shown on the dashboard | M | PDR §5.2 | P1 | F5 |
| ADV-5 | Self-Healing Infrastructure | Approved runbooks execute automatically (FR-4.1.x) | M | PDR §5.5 | P4 | F1–F6 |
| ADV-6 | Incident Prioritisation | `priority = severity × service tier weight × traffic share`. The incident list is sorted by priority | S | PDR §5.2 | P2 | Unit |
| ADV-7 | Cost Optimisation | Flags containers with < 5 % average CPU over 30 min or surplus replicas, and recommends scale-down (requires approval) | X | PDR §10 | PX | E2E |
| ADV-8 | Operational Knowledge Base | Past incidents, resolutions, outcomes and Reflexion notes are retrievable by incident signature | S | PDR §5.6 | P5 | INN-5 test |

---

## 4. Technical Requirements (Problem Statement §5)

### 4.1 Generative AI (§5.1)

| ID | Requirement | Acceptance criterion | Pri | Design | Phase | Verify |
|---|---|---|---|---|---|---|
| NFR-5.1.1 | Demonstrate meaningful integration of Generative AI | The local LLM generates hypotheses, grounded explanations, runbook recommendations with rationale and recovery reflections. Evaluate a separate Critic as an optional extension. | M | PDR §8 | P3–P5 | E2E |
| NFR-5.1.2 | Explain the role of the AI models and techniques | A model/technique table (role, inputs, outputs, guardrails) appears in PDR §8 and the README | M | PDR §8 | P9 | Doc |
| NFR-5.1.3 | Use AI meaningfully for investigation, RCA, remediation planning or decision-making | All four are covered. The LLM picks from allowlisted actions and never emits free-form commands | M | PDR §5.3, §8 | P3, P4 | E2E |
| NFR-5.1.4 | Include an appropriate evaluation of AI-generated outputs | Validate schemas and claims online. Compare rules-only, Detective and Detective plus Critic offline on matched cases. Report per-fault counts, accuracy, evidence support, abstentions, action correctness, TTD, MTTR, verified recovery, false alerts and model latency. | M | PDR §8, §11 | P3, P8 | Eval report |
| NFR-5.1.5 | Implement responsible handling of operational information and AI recommendations | No data leaves the VM (local LLM). Secrets and PII are redacted before prompts. Logs are treated as untrusted input (prompt-injection defence). AI recommendations are labelled with confidence and evidence | M | PDR §8 | P3 | Unit (redaction + `test_security.py` prompt injection) |
| NFR-5.1.6 | Ensure destructive actions are not executed without safeguards | Risk classes, the approval gate, the pre-action snapshot, rollback, rate limits and the kill switch | M | PDR §5.4 | P4 | Unit + F4 |

### 4.2 Cloud Computing (§5.2)

| ID | Requirement | Acceptance criterion | Pri | Design | Phase | Verify |
|---|---|---|---|---|---|---|
| NFR-5.2.1 | Deploy at least one functional component to cloud infrastructure | The full stack (demo app + Sentinel + Prometheus + Ollama) runs with Docker Compose on one cloud VM | M | PDR §10 | P7 | E2E (public URL) |
| NFR-5.2.2 | Demonstrate the deployed functionality | The live demo of F1 runs on the cloud VM | M | PDR §10 | P7, P9 | E2E |
| NFR-5.2.3 | Explain architecture, reliability and scalability considerations | Documented in PDR §10.2–10.3 and the README architecture section | M | PDR §10 | P9 | Doc |
| NFR-5.2.4 | Discuss cloud resource utilisation and cost decisions | PDR §10.4: VM sizing, CPU vs GPU, measured utilisation from node-exporter, estimated cost | M | PDR §10.4 | P7, P9 | Doc + measured numbers |
| NFR-5.2.5 | Demonstrate how the solution handles operational failures or disruptions | Demonstrate fallback during Ollama outage, restart and action reconciliation after a Sentinel crash between Docker execution and result persistence, and suspended automatic action during a Prometheus gap. | M | PDR §10.2 | P7 | E2E chaos test |

### 4.3 Technology Selection (§5.3)

| ID | Requirement | Acceptance criterion | Pri | Design | Phase | Verify |
|---|---|---|---|---|---|---|
| NFR-5.3.1 | Programming languages and AI models/APIs justified | Python + Ollama (Qwen2.5 / Llama 3.x), justified in PDR §9 | M | PDR §9 | P0 | Doc |
| NFR-5.3.2 | Monitoring and observability tools justified | Prometheus, cAdvisor, node-exporter, Docker logs/events API | M | PDR §9 | P1 | Doc |
| NFR-5.3.3 | Databases and storage justified | SQLite (incidents, audit, KB) + Prometheus TSDB | M | PDR §9 | P0 | Doc |
| NFR-5.3.4 | Cloud platform justified | A single VM on any major cloud (AWS EC2 / GCP Compute Engine / Azure VM) | M | PDR §9, §10 | P7 | Doc |
| NFR-5.3.5 | Containerisation and orchestration justified | Docker Compose, with a Kubernetes path noted for scale | M | PDR §9 | P0 | Doc |
| NFR-5.3.6 | Frameworks and development tools justified | FastAPI, Jinja2 + HTMX + Chart.js, scikit-learn, Drain3, RapidFuzz, docker-py, Locust | M | PDR §9 | P0 | Doc |

---

## 5. Expected Deliverables (Problem Statement §6)

| ID | Deliverable | Acceptance criterion | Pri | Design | Phase | Verify |
|---|---|---|---|---|---|---|
| D-6.1 | Working Prototype | F1–F6 run end-to-end: detect → diagnose → act → verify → record | M | PDR §4 | P0–P6 | E2E |
| D-6.2 | Cloud Deployment | At least one functional component (here: the full stack) is reachable on the cloud VM | M | PDR §10 | P7 | E2E |
| D-6.3 | Architecture Documentation | An architecture diagram, component descriptions and operational data flow (README + PDR §5) | M | PDR §5 | P9 | Doc |
| D-6.4 | AI Implementation explanation | Models, techniques and their roles in monitoring, investigation and recovery (PDR §8 + README) | M | PDR §8 | P9 | Doc |
| D-6.5 | Reproducible Demonstration | `./scripts/demo.sh F1` (one command) injects the fault and walks the full loop. A recorded walkthrough video is the backup | M | PDR §6 | P9 | E2E on a fresh clone |
| D-6.6 | Source Code + setup instructions | The repo has a README covering prerequisites, `.env.example`, `docker compose up`, the demo and evaluation commands | M | — | P9 | Fresh-clone test |

---

## 6. Rules and Guidelines (Problem Statement §7)

| ID | Rule | How Sentinel complies | Pri | Design | Phase | Verify |
|---|---|---|---|---|---|---|
| R-7.1 | Teams of 1 to 4 participants | The team has 4 members (the ARD paper authors); roles are in implementation_plan §2 | M | — | P0 | Doc |
| R-7.2 | Prototype must be developed during the hackathon | The ARD paper is prior **research** (concepts, architecture), not prior code. All code is written in-event, and git history timestamps prove it. The repo started with documents only | M | PDR §14 | P0–P9 | git log |
| R-7.3 | Existing components, libraries, APIs and third-party tools must be disclosed | A disclosure table appears in PDR §13 and the README | M | PDR §13 | P9 | Doc |
| R-7.4 | Respect data privacy and security | Only synthetic demo data is used. The LLM is local and prompts are redacted. Secrets live in `.env` (gitignored). The dashboard needs token auth. Prometheus and Ollama ports are not public | M | PDR §8, §10 | P3, P7 | Review |
| R-7.5 | Use of AI development tools permitted, subject to event guidelines | The README discloses the AI dev tools: Claude (planning), agy (writing code) and Codex CLI (verification). Their workflow is in implementation_plan §9 | M | PDR §13 | P9 | Doc |
| R-7.6 | Team must be able to explain implementation and demo the prototype | Each member owns a plane (implementation_plan §2) and rehearses the demo script | M | — | P9 | Rehearsal |
| R-7.7 | Comply with the hackathon Code of Conduct | The team acknowledges it | M | — | — | — |
| R-7.8 | Recovery actions only on authorised infrastructure | The executor is hard-scoped to the team's VM and `sentinel.managed=true` containers. A Docker socket proxy limits the API surface | M | PDR §5.4 | P4 | Unit (an unlabelled target is refused) |
| R-7.9 | Destructive operations must include safeguards and approval mechanisms | Same controls as NFR-5.1.6 / FR-3.4.5 | M | PDR §5.4 | P4 | F4 |

---

## 7. Recommended Approach coverage (Problem Statement §8)

| ID | Recommendation | Sentinel feature | Phase |
|---|---|---|---|
| REC-8.1 | Detect failures before they significantly affect users | Fresh-sample statistical detection on the critical path, with optional predictive trend alerts (FR-3.2.x, ADV-1). | P2 |
| REC-8.2 | Understand why an application or service has failed | Grounded LLM RCA (FR-3.3.x) | P3 |
| REC-8.3 | Correlate information from multiple monitoring sources | Metrics + logs + events in one evidence pack; alert correlation (FR-3.3.1, FR-3.3.4) | P2, P3 |
| REC-8.4 | Recommend and execute appropriate recovery workflows | Runbooks + governance (FR-3.4.x) | P4 |
| REC-8.5 | Verify whether a recovery action was successful | Post-recovery verifier (FR-3.5.x) | P5 |
| REC-8.6 | Learn from historical incidents | Knowledge base + Reflexion memory (ADV-8, INN-5) | P5 |
| REC-8.7 | Reduce operational costs and unnecessary human intervention | Autonomous low-risk path, MTTR measurement, cost recommendations (ADV-7) | P4, P8, PX |

---

## 8. Coverage summary

| Problem-statement section | Bullets in PDF | Requirement IDs | Must | Should | Stretch |
|---|---|---|---|---|---|
| §3.1 Monitoring | 5 | FR-3.1.1–5 | 5 | 0 | 0 |
| §3.2 Anomaly detection | 4 | FR-3.2.1–4 | 4 | 0 | 0 |
| §3.3 RCA | 5 | FR-3.3.1–5 | 5 | 0 | 0 |
| §3.4 Incident response | 5 | FR-3.4.1–5 | 5 | 0 | 0 |
| §3.5 Recovery verification | 5 | FR-3.5.1–5 | 5 | 0 | 0 |
| §3.6 User experience | 5 | FR-3.6.1–5 | 5 | 0 | 0 |
| §4 Advanced capabilities | 8 | ADV-1–8 | 2 | 5 | 1 |
| §4.1 Scenario + safeguards | 7 + 1 | FR-4.1.1–8 | 8 | 0 | 0 |
| §4.1 Innovation possibilities | 6 | INN-1–6 | 3 | 3 | 0 |
| §5.1 Generative AI | 6 | NFR-5.1.1–6 | 6 | 0 | 0 |
| §5.2 Cloud | 5 | NFR-5.2.1–5 | 5 | 0 | 0 |
| §5.3 Technology selection | 6 | NFR-5.3.1–6 | 6 | 0 | 0 |
| §6 Deliverables | 6 | D-6.1–6 | 6 | 0 | 0 |
| §7 Rules | 9 | R-7.1–9 | 9 | 0 | 0 |
| §8 Recommended approach | 7 | REC-8.1–7 | (covered by the above) | | |
| **Total** | **90** | **90** | | | |

Must covers the core challenge and team-selected submission criteria. The first cloud milestone is F1 autonomous recovery and F4 approved rollback. Complete F1–F6 smoke coverage before submission. The official brief treats the §4 advanced capabilities as optional; Must labels on related internal criteria reflect the team's core design choices.

---

## 9. Non-functional targets (derived)

| ID | Target | Value | Source |
|---|---|---|---|
| NFR-T1 | Time-to-Detect (TTD) | ≤ 15 s on calibrated F1, measured from fault start | PDR §10.4 |
| NFR-T2 | Tier-1 action execution after decision | ≤ 30 s | Synthesis upgrade #2 |
| NFR-T3 | End-to-end MTTR for low-risk faults (excluding human approval wait) | ≤ 120 s on the F1 demo path, including readiness and the 45 s default verification window. Report observed times for all low-risk faults. | PDR §10.4 |
| NFR-T4 | RCA top-1 accuracy on F1–F6 | ≥ 80 % | RCACopilot / LATS-RCA as reference points |
| NFR-T5 | Evidence support | ≥ 90 % of proposed claims supported before filtering and 100 % of displayed claims supported. Report citation validity and abstentions separately. | PDR §8.2, OpenRCA 2.0 |
| NFR-T6 | Unapproved high-risk actions executed | 0 | §5.1, §7 |
| NFR-T7 | LLM-unavailable degradation | Tier-1 deterministic runbook still executes, flagged "AI unavailable" | §5.2 |

---

## 10. As-built status (lean build, 5 Dec 2026)

The status of every requirement ID against the code that was actually built. "Partial" means part of the requirement is met and the rest is descoped or pending; the "Where" column names the file or plan section. Note the naming clash: the **demo** faults are called F1 (CPU) and F2 (bad deploy); bad deploy is **F4** in the table below.

| Requirement ID | Status | Where |
|---|---|---|
| F1 | Implemented | `scripts/demo.sh F1`; live MTTR 72–80 s, auto restart |
| F2 | Implemented (Kubernetes) | `k8s-demo.sh F6`: memory leak → OOMKilled → `oom` event → the leaking pod is replaced, live MTTR 56.1 s. In Docker mode the OOM event raises an alert but there is no scripted demo |
| F3 | Implemented (Kubernetes) | `k8s-demo.sh F5`: process crash → `die` event → the crashed pod is replaced, live MTTR 86.1 s |
| F4 | Implemented | `scripts/demo.sh F2` (api:v2 deploy); approved rollback, live MTTR ~106 s |
| F5 | Partial | `sentinel.depends_on` correlation; any action on postgres is high risk → approval. `k8s-demo.sh F4` (runaway DB queries, PVC-backed Postgres) is wired up but not yet run live |
| F6 | Descoped | Latency anomaly is detected, but scaling is descoped (implementation_plan.md §8) |
| FR-3.1.1 – FR-3.1.5 | Implemented | `monitor.py` (Prometheus + Docker stats/logs/events), `k8s.py` (pods, nodes, per-pod Prometheus metrics), `detector.py`, dashboard |
| FR-3.2.1 – FR-3.2.4 | Implemented | `detector.py`: Z-score, 3-of-4 breach rule, warm-up and frozen baseline |
| FR-3.3.1 – FR-3.3.5 | Implemented | `rca.py` evidence pack + cited claims; `depends_on` correlation; `astmap.py` |
| FR-3.4.1 – FR-3.4.5 | Implemented | `governance.py` (allowlist, token approval, expiry), `executor.py`, audit table |
| FR-3.5.1 – FR-3.5.5 | Implemented | `verifier.py` (30 s window, next action, escalate), incident history |
| FR-3.6.1 – FR-3.6.5 | Implemented | Dashboard: health, alerts, incidents, agent chat, AST map, report export |
| FR-4.1.1 – FR-4.1.4 | Implemented | Detector + two-agent debate |
| FR-4.1.5 | Partial | Restart is implemented; scale is descoped |
| FR-4.1.6 – FR-4.1.8 | Implemented | Verifier, incident record, approval for high-risk actions |
| INN-1 | Implemented | `restart_container` (low risk, auto) |
| INN-2 | Descoped | implementation_plan.md §8 |
| INN-3 | Partial | AST node map identifies the failing function; container isolation is descoped |
| INN-4 | Implemented | `rollback_deployment` (high risk, token approval) |
| INN-5 | Partial | Adaption stack agentic memory of incident outcomes + runbook `file_search`; no similar-incident retrieval |
| INN-6 | Implemented | Detective (Adaption stack, glm-5.3-flash) + Critic (deepseek-v4-flash) debate |
| ADV-1 | Descoped | implementation_plan.md §8 |
| ADV-2 | Partial | LLM reads redacted logs; no Drain3 log mining |
| ADV-3 | Implemented | Two-agent debate with consensus gate |
| ADV-4 | Partial | `depends_on` labels + AST node map |
| ADV-5 | Implemented | Detect → diagnose → act → verify loop |
| ADV-6, ADV-7 | Descoped | implementation_plan.md §8 |
| ADV-8 | Partial | 15 runbooks (RB-15 = worker node failure) indexed in Adaption, searched via `file_search` |
| NFR-5.1.1 – NFR-5.1.3 | Implemented | `rca.py`, PDR.md as-built scope |
| NFR-5.1.4 | Implemented | `scripts/eval_adaption.py` (300-case Invent set; 30-case run: 53.3% accuracy, 0 errors, 83.3% safe rate), `scripts/eval.py` |
| NFR-5.1.5 | Implemented | Redaction, untrusted `<evidence>` block, `test_security.py` |
| NFR-5.1.6 | Implemented | Allowlist, approval, AUTONOMY kill switch, max 2 attempts |
| NFR-5.2.1, NFR-5.2.2 | Partial | Runs locally on Docker Compose and on a 3-node kind Kubernetes cluster (3 api replicas; node failure F8 resolved automatically in 78.7 s). Cloud deployment (Azure) is pending |
| NFR-5.2.3 – NFR-5.2.5 | Implemented | PDR.md; LLM fallback chain; verifier |
| NFR-5.3.1 – NFR-5.3.6 | Implemented | PDR.md technology table, README |
| D-6.1 | Implemented | Docker Compose stack |
| D-6.2 | Partial | Cloud deployment pending |
| D-6.3 – D-6.6 | Implemented | PDR.md, README, `scripts/demo.sh`, Makefile |
| R-7.1, R-7.6, R-7.7 | N/A (team) | — |
| R-7.2 – R-7.5, R-7.8, R-7.9 | Implemented | README disclosures, redaction, `sentinel.managed` label scope, approvals |
| REC-8.1 – REC-8.5 | Implemented | See FR-3.x |
| REC-8.6 | Partial | Adaption stack memory |
| REC-8.7 | Partial | Low-risk faults heal without a human; cost optimisation descoped |
| NFR-T1 – NFR-T3 | Implemented | Live: F1 MTTR 72–80 s, F2 MTTR ~106 s including approval |
| NFR-T4 | Partial | F1/F2 diagnosed correctly live; F3–F6 not demoed; Invent action accuracy is a different metric |
