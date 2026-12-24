# air-harness — everything runs through docker compose. `make help` lists the targets.
-include .env
DATA_DIR ?= /var/tmp/air-harness
LLM_MODEL ?= qwen3:8b
export HARNESS_UID := $(shell id -u)
export HARNESS_GID := $(shell id -g)
COMPOSE := docker compose
# what `make console` prints before it starts (harness.mk runs it only when a project sets it)
CONSOLE_LISTING := CONSOLE_STARTING=1 ./run.sh --urls

.DEFAULT_GOAL := help
.PHONY: help start check full up-llm up-console console-stop status pull export guide up up-core up-observability urls down ps logs build test contract seed eval llm clean purge adoption-test

help:                    ## list targets
	@grep -hE '^[a-z-]+:.*## ' $(MAKEFILE_LIST) | awk -F':.*## ' '{printf "  %-22s %s\n", $$1, $$2}'

build:                   ## build all images (application, tools, harness)
	$(COMPOSE) --profile tools build
	$(COMPOSE) -f docker-compose.yml -f compose.harness.yml --profile harness build harness

up:                      ## everything: the stack, Prometheus, the local model (Ollama), the console; smoke test; URLs and sign-in
	@./run.sh --llm --console

start: up                ## the same as make up

check:                   ## start + prove the harness works (seeded defects, fast loop, unit + contract)
	@./run.sh --check

full:                    ## check + the pipeline stage (search eval, alert rules): what CI runs
	@./run.sh --full

up-llm:                  ## the stack, Prometheus and the local model, without the console
	@./run.sh --llm

up-console:              ## the stack, Prometheus and the console, without the model
	@./run.sh --console

console-stop:            ## stop the console that make up started (make down stops it too)
	@./run.sh --console-stop

status: urls             ## the same as make urls

pull:                    ## (re)pull the chat model into Ollama and wait until it is loaded: make pull m=qwen3:8b
	@./app.sh pull $(m)

export:                  ## copy the application, without the harness, into a directory: make export dir=/path
	@[ -n "$(dir)" ] || { echo "usage: make export dir=/path/to/new/project"; exit 1; }
	@./app.sh export "$(dir)"

guide:                   ## the guide: make guide, or one topic: make guide t=harness (run, urls, agent, config, troubleshoot)
	@./help.sh $(t)

up-core:                 ## only the services (no Prometheus, model or console): quickest start, what the tests need
	$(COMPOSE) up -d --build --wait
	@[ "$(URLS)" = 0 ] || ./run.sh --urls

up-observability:        ## stack + Prometheus on :9090
	$(COMPOSE) --profile observability up -d --build --wait
	@[ "$(URLS)" = 0 ] || ./run.sh --urls

urls:                    ## URLs, sign-in, database passwords and settings of the running stack
	@./run.sh --urls

down:                    ## stop everything: services, Prometheus, the model, the console (data in DATA_DIR is kept)
	@./run.sh --console-stop
	$(COMPOSE) --profile observability --profile local-llm down --remove-orphans

ps:                      ## service status
	$(COMPOSE) ps -a

logs:                    ## follow logs: make logs s=content
	$(COMPOSE) logs -f --tail=200 $(s)

test:                    ## unit tests (no network)
	$(COMPOSE) --profile tools run --rm --build unit

contract:                ## contract suite against the running stack (the specification)
	$(COMPOSE) --profile tools run --rm --build contract

seed:                    ## load sample data through the API (stack up): make seed d=bank  (general|bank|ibank|planner)
	$(COMPOSE) --profile tools run --rm --build seed $(or $(d),general)

eval:                    ## search quality against eval/baseline.json; report in .harness/eval-report.md
	@mkdir -p .harness
	$(COMPOSE) --profile tools run --rm --build eval

llm:                     ## start the local LLM and pull the review model
	$(COMPOSE) --profile local-llm up -d ollama
	tools/ollama-pull.sh http://127.0.0.1:$(or $(OLLAMA_PORT),11434) $(strip $(LLM_MODEL)) container
	@[ "$(URLS)" = 0 ] || ./run.sh --urls

clean:                   ## stop the stack and drop compose volumes (service keys); DATA_DIR is kept
	$(COMPOSE) --profile observability --profile local-llm --profile tools down -v --remove-orphans

purge: clean             ## clean + delete DATA_DIR contents (database, topics, models)
	@printf 'Delete everything under %s? [y/N] ' "$(strip $(DATA_DIR))"; read ans; [ "$$ans" = y ]
	docker run --rm -v "$(strip $(DATA_DIR)):/data" busybox:1.37 sh -c 'rm -rf /data/postgres /data/kafka /data/ollama'

include harness.mk

adoption-test:           ## install the harness into a fresh sample project: GREEN on first run and after --upgrade
	@set -e; d=$$(mktemp -d); trap 'rm -rf "$$d"' EXIT; p="$$d/sample"; mkdir -p "$$p/app"; \
	printf 'def add(a, b):\n    return a + b\n' > "$$p/app/calc.py"; \
	printf 'services:\n  app:\n    image: python:3.12-slim\n' > "$$p/docker-compose.yml"; \
	git -C "$$p" init -q; git -C "$$p" add -A; git -C "$$p" -c user.email=ci@local -c user.name=ci commit -qm init; \
	python3 harness/install.py "$$p"; \
	$(MAKE) -s -C "$$p" harness-test harness-coverage harness-selftest harness-static; \
	head -1 "$$p/.harness/report.md" | grep -q GREEN; echo "adoption-test: GREEN on first run"; \
	python3 harness/install.py "$$p" --upgrade; \
	$(MAKE) -s -C "$$p" harness-coverage harness-static; \
	head -1 "$$p/.harness/report.md" | grep -q GREEN && echo "adoption-test: GREEN after --upgrade"
