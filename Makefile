# =============================================================================
# CROS - common tasks.
#
# On Windows without make, run the underlying commands directly; each target is
# a single line so it copies cleanly. The venv interpreter on Windows is
# .venv\Scripts\python.exe instead of .venv/bin/python.
# =============================================================================

PY := .venv/bin/python
COMPOSE := docker compose

.DEFAULT_GOAL := help
.PHONY: help venv install up down logs ps migrate revision test test-unit test-integration \
        cov lint fmt types check backup restore-test shell-db clean

help: ## Show this help
	@grep -E '^[a-zA-Z_-]+:.*?## .*$$' $(MAKEFILE_LIST) | awk 'BEGIN {FS = ":.*?## "}; {printf "  \033[36m%-18s\033[0m %s\n", $$1, $$2}'

# --- Environment -------------------------------------------------------------

venv: ## Create the virtualenv
	python -m venv .venv

install: ## Install the project with dev extras
	$(PY) -m pip install --upgrade pip && $(PY) -m pip install -e ".[dev]"

# --- Stack -------------------------------------------------------------------

up: ## Start the full stack
	$(COMPOSE) up -d

down: ## Stop the stack (volumes preserved)
	$(COMPOSE) down

logs: ## Tail logs
	$(COMPOSE) logs -f

ps: ## Show service status
	$(COMPOSE) ps

# --- Database ----------------------------------------------------------------

migrate: ## Apply migrations
	$(PY) -m alembic upgrade head

revision: ## Autogenerate a migration: make revision m="add x"
	$(PY) -m alembic revision --autogenerate -m "$(m)"

shell-db: ## Open psql against the running database
	$(COMPOSE) exec postgres psql -U cros -d cros

# --- Tests -------------------------------------------------------------------

test: ## Run every test that needs no infrastructure
	$(PY) -m pytest -q

test-unit: ## Unit tests only
	$(PY) -m pytest -q -m unit

test-integration: ## Integration tests (needs CROS_TEST_DATABASE_URL)
	$(PY) -m pytest -q -m integration

cov: ## Tests with domain coverage (gate: 90%)
	$(PY) -m pytest -q --cov=cros.core --cov-report=term-missing

# --- Quality -----------------------------------------------------------------

lint: ## Lint
	$(PY) -m ruff check src tests migrations scripts

fmt: ## Format
	$(PY) -m ruff format src tests migrations scripts

fmt-check: ## Fail if anything is unformatted, without writing
	$(PY) -m ruff format --check src tests migrations scripts

types: ## Type-check
	$(PY) -m mypy src scripts

check: lint fmt-check types test ## Everything CI runs

# --- Disaster recovery -------------------------------------------------------

backup: ## Take a backup now
	$(COMPOSE) exec backup /bin/sh /scripts/backup.sh

restore-test: ## Verify the backup/restore round trip
	$(COMPOSE) exec backup /bin/sh /scripts/test_restore.sh

# --- Housekeeping ------------------------------------------------------------

clean: ## Remove caches
	rm -rf .pytest_cache .ruff_cache .mypy_cache htmlcov .coverage
