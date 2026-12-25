ifeq ($(strip $(COMPOSE_PROJECT_NAME)),)
COMPOSE_PROJECT_NAME := $(shell ref=$$(git symbolic-ref --quiet --short HEAD 2>/dev/null || git describe --tags --exact-match HEAD 2>/dev/null || git rev-parse --short HEAD 2>/dev/null || echo grp-ai-engine); \
	if [ "$$ref" = "development" ] || [ "$$ref" = "grp-ai-engine" ] || [ "$$ref" = "main" ] || [ -z "$$ref" ]; then echo campusly-ai-engine; \
	else slug=$$(printf '%s' "$$ref" | tr '[:upper:]' '[:lower:]' | sed 's/[^a-z0-9_-]/-/g; s/--*/-/g; s/^[_-]*//' | cut -c1-40 | sed 's/[_-]*$$//'); \
	echo "campusly-ai-engine-$${slug:-dev}"; fi)
endif

COMPOSE = docker compose -p $(COMPOSE_PROJECT_NAME)
.DEFAULT_GOAL := check
.PHONY: check verify verify-live up down reset migrate project

check:
	uv run ruff check .
	uv run ruff format --check .
	uv run pyright

up:
	$(COMPOSE) up -d --wait db

migrate: up
	uv run alembic upgrade head

verify: check migrate
	uv run pytest -v

verify-live: check
	CAMPUSLY_AI_LIVE_LLM=1 uv run pytest tests/agents/test_gateway.py -m live -v

down:
	$(COMPOSE) down

reset:
	$(COMPOSE) down -v

project:
	@echo $(COMPOSE_PROJECT_NAME)
