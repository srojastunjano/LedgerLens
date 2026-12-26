PYTHON ?= python3.13
VENV := .venv
BIN := $(VENV)/bin
DB_IMAGE := pgvector/pgvector:0.8.1-pg17

.PHONY: setup db-up db-down migrate test lint

setup:
	$(PYTHON) -m venv $(VENV)
	$(BIN)/pip install -e ".[dev]"

db-up:
	@if docker inspect ledgerlens-db >/dev/null 2>&1; then docker start ledgerlens-db; \
	else docker run -d --name ledgerlens-db \
		-p 127.0.0.1:5433:5432 \
		-v ledgerlens-pgdata:/var/lib/postgresql/data \
		-e POSTGRES_USER=ledgerlens -e POSTGRES_PASSWORD=ledgerlens -e POSTGRES_DB=ledgerlens \
		$(DB_IMAGE); fi
	@until docker exec ledgerlens-db pg_isready -q -h 127.0.0.1 -U ledgerlens -d ledgerlens; do sleep 1; done

db-down:
	docker stop ledgerlens-db

migrate:
	$(BIN)/python -m ledgerlens.db

test:
	$(BIN)/pytest

lint:
	$(BIN)/ruff check src tests
