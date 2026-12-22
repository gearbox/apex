# Apex API - Makefile
# Common commands for development and deployment

COMPOSE := deploy/compose.sh dev

.PHONY: help dev dev-native down logs logs-api migrate migrate-new migrate-down migrate-history shell db-shell test test-cov test-integration test-integration-local test-all lint clean clean-all migrate-reset format map secrets-edit secrets-check

# Default target
help:
	@echo "Apex API - Available Commands"
	@echo ""
	@echo "Development:"
	@echo "  make dev        - Start development environment (hot reload)"
	@echo "  make down       - Stop all containers"
	@echo "  make logs       - Follow container logs"
	@echo "  make shell      - Open shell in API container"
	@echo "  make db-shell   - Open PostgreSQL shell"
	@echo "  make dev-native - Run the API directly with dev secrets"
	@echo "  make secrets-edit - Edit the encrypted dev secrets"
	@echo "  make secrets-check - Check that dev secrets reach Compose"
	@echo ""
	@echo "Database:"
	@echo "  make migrate    - Run database migrations"
	@echo "  make migrate-new NAME=xxx - Create new migration"
	@echo ""
	@echo "Testing:"
	@echo "  make test                    - Run unit tests (in API container)"
	@echo "  make test-integration        - Run integration tests (Docker with DB)"
	@echo "  make test-integration-local  - Run integration tests locally (needs postgres-test on 5433)"
	@echo "  make test-all                - Run all tests (unit + integration) in Docker with DB"
	@echo "  make test-cov                - Run all tests with coverage in Docker with DB"
	@echo "  make lint                    - Run linter"
	@echo ""
	@echo "Production: deploy/deploy.sh <commit-sha> (see the production deployment guide)"
	@echo "  make build      - Build a local image"
	@echo ""
	@echo "Cleanup:"
	@echo "  make clean      - Remove containers and volumes"

# =============================================================================
# Development
# =============================================================================

dev:
	$(COMPOSE) up -d --build
	@echo ""
	@echo "Development environment started!"
	@echo "  API: http://localhost:8000"
	@echo "  Docs: http://localhost:8000/docs"
	@echo "  Database: localhost:5432"
	@echo ""
	@echo "Run 'make logs' to follow logs"
	@echo "Run 'make migrate' to apply migrations"

dev-native:
	deploy/with-secrets.sh dev uv run python -m src.main

secrets-edit:
	@cd "$${APEX_SECRETS_DIR:-../apex-secrets}" && sops edit environments/dev/apex.enc.yaml

secrets-check:
	deploy/check-secrets.sh dev

down:
	$(COMPOSE) down

logs:
	$(COMPOSE) logs -f

logs-api:
	$(COMPOSE) logs -f api

shell:
	$(COMPOSE) exec api /bin/bash

db-shell:
	$(COMPOSE) exec postgres psql -U apex -d apex

# =============================================================================
# Database
# =============================================================================

migrate:
	$(COMPOSE) exec api alembic upgrade head

migrate-new:
ifndef NAME
	$(error NAME is required. Usage: make migrate-new NAME=add_users_table)
endif
	$(COMPOSE) exec api alembic revision --autogenerate -m "$(NAME)"

migrate-down:
	$(COMPOSE) exec api alembic downgrade -1

migrate-history:
	$(COMPOSE) exec api alembic history

migrate-reset: ## Drop and recreate the local dev database, then migrate
	$(COMPOSE) exec postgres psql -U apex -d postgres -c "DROP DATABASE IF EXISTS apex;" -c "CREATE DATABASE apex;"
	deploy/with-secrets.sh dev uv run alembic upgrade head

# =============================================================================
# Testing
# =============================================================================

test:
	$(COMPOSE) exec api pytest tests/unit/ -v

test-cov:
	docker compose -f docker-compose.test.yml run --build test-runner \
		pytest tests/ --cov=src --cov-report=html --tb=short --no-header
	docker compose -f docker-compose.test.yml down -v

test-integration:
	docker compose -f docker-compose.test.yml up --build --abort-on-container-exit --exit-code-from test-runner
	docker compose -f docker-compose.test.yml down -v

test-integration-local:
	TEST_DATABASE_URL=postgresql+asyncpg://apex_test:apex_test@localhost:5433/apex_test \
	pytest tests/integration/ -v --tb=short

test-all:
	docker compose -f docker-compose.test.yml run --build --rm test-runner \
		pytest tests/ -v --tb=short --no-header
	docker compose -f docker-compose.test.yml down -v

lint:
	uv run ruff check
	uv run ruff format --check
	uv run mypy --strict src
	uv run pyright

format:
	$(COMPOSE) exec api ruff format src/

map: ## Regenerate docs/MAP.md from module docstrings
	uv run --frozen python tools/gen_map.py

# =============================================================================
# Production
# =============================================================================

build:
	docker build -t apex-api:latest .

# =============================================================================
# Cleanup
# =============================================================================

clean:
	$(COMPOSE) down -v --remove-orphans
	docker image prune -f

clean-all: clean
	docker volume rm apex_postgres_data 2>/dev/null || true
	docker rmi apex-api:latest 2>/dev/null || true
