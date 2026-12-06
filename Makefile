F ?= F1
MODE ?= all

.PHONY: up down demo eval test k8s-up k8s-down k8s-demo k8s-status start stop help

up:
	docker build --build-arg API_VERSION=v1 -t api:v1 ./demo-app/api
	docker build --build-arg API_VERSION=v2 -t api:v2 ./demo-app/api
	docker compose -p sentinel up -d --build

down:
	docker compose -p sentinel down

demo:
	bash scripts/demo.sh $(F)

eval:
	python3 scripts/eval.py

test:
	python3 -m pytest sentinel/tests -q -p no:cacheprovider

k8s-up:
	bash scripts/k8s-up.sh

k8s-down:
	bash scripts/k8s-down.sh

# Usage: make k8s-demo F=F1..F8 [POD=<name>]  (e.g. make k8s-demo F=F5 POD=api-...)
k8s-demo: export F := $(F)
k8s-demo:
	bash scripts/k8s-demo.sh "$$F"

k8s-status:
	PATH="$$HOME/.local/bin:$$PATH" kubectl --context kind-sentinel -n sentinel-demo get pods -o wide

start:
	bash scripts/start.sh $(MODE) $(if $(filter 1,$(REBUILD)),--rebuild,)

stop:
	bash scripts/start.sh stop $(MODE)

help:
	@echo "Targets: up, down, demo F=F1|F2, eval, test, k8s-up, k8s-down, k8s-status, start, stop"
	@echo "         make start [MODE=compose|k8s|all] [REBUILD=1] | make stop [MODE=compose|k8s|all]"
	@echo "         make k8s-demo F=F1..F8 [POD=<name>]  (e.g. make k8s-demo F=F5 POD=...)"
