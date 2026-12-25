# Targets for the guarded gateway. On Windows without make, run the commands shown in the README.
PY ?= python

.PHONY: install keys up down logs test lint e2e validate-offline validate-live redteam

install:
	$(PY) -m pip install -e ".[dev]" -e "./gateway[dev]"

keys:
	$(PY) -m guarded_gateway.keys

up: keys
	docker compose up -d --build --wait

down:
	docker compose down

logs:
	docker compose logs -f guard gateway gateway-outage

test:
	$(PY) -m pytest
	cd gateway && $(PY) -m pytest

lint:
	$(PY) -m ruff check .
	$(PY) -m mypy guarded_gateway lgr tests/guard
	cd gateway && $(PY) -m mypy app

validate-offline:
	$(PY) -m guarded_gateway.validate.cli --mode offline

redteam:
	lgr redteam --gate --out reports/raw

validate-live:
	$(PY) -m guarded_gateway.validate.cli --mode live
