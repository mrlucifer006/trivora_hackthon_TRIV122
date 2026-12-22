# Project Sentinel

An incident-response agent for containers. It watches a Docker Compose or Kubernetes stack, spots problems, asks two AI agents for the root cause, then fixes low-risk faults itself and holds risky fixes for a person to approve.

```text
monitor → detect → AI root cause (Detective + Critic) → policy and approval → fix → verify → record
```

## Features

- **Detection** from Prometheus metrics, container events and hard limits
- **Two-agent diagnosis:** a Detective proposes a cause with cited evidence and a Critic challenges it
- **Provider fallback:** Adaption's cloud API, then local Ollama, then a fixed rule table
- **Policy gate:** only allowlisted actions can run; rollbacks and database restarts need an approval token
- **Recovery check** for 30 seconds after each fix, with escalation if it fails
- **Secret redaction** before evidence reaches a model, and an append-only audit log
- **Dashboard** with incidents, the agents' debate, approvals and a cluster view
- **Kubernetes mode** on a three-node kind cluster, with eight scripted faults

## Results so far

From the repo's own notes: six of the eight Kubernetes faults were resolved automatically in 50–86 seconds, the bad deployment was correctly held for approval, and the database fault hasn't been run live ([guide](docs/GUIDE.md)). On 30 synthetic incidents, the model chose the expected action 56.7% of the time, with 5 unsafe automatic choices ([evaluation](docs/evaluation_adaption.md)).

## Tech stack

Python, FastAPI, HTMX, SQLite, PostgreSQL, Prometheus, Docker Compose, Kubernetes (kind), Adaption API, Ollama

## How to run

You need Docker with Compose, Python 3.12+ and `make`.

```bash
cp .env.example .env     # set a strong SENTINEL_TOKEN
make up                  # dashboard at http://localhost:8080
make demo F=F1           # CPU fault, fixed automatically
make demo F=F2           # bad deployment, waits for your approval
make down
```

Kubernetes mode also needs `kind` and `kubectl`:

```bash
make k8s-up              # dashboard at http://localhost:30080
make k8s-demo F=F1       # F1 to F8
make k8s-down
```

Unit tests: `pip install -r requirements-sentinel.txt`, then `make test`.

## Notes

- **Hackathon project** (team TRIV122). The demo uses default database credentials, so keep it off public networks.
- More: [technical details](docs/DETAILS.md), [user guide](docs/GUIDE.md).
