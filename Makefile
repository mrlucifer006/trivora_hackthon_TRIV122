F ?= F1

.PHONY: up down demo eval test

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
