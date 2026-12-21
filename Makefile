# Targets for the guarded gateway. On Windows without make, run the commands shown in the README.
GATEWAY_REF := 2f464f5bbb0ed0940b9abad342f2645d31af3a8b
PY ?= python

.PHONY: install keys gateway-image up down logs test lint e2e validate-offline validate-live

install:
	$(PY) -m pip install -e ".[dev]"

keys:
	$(PY) -m guarded_gateway.keys

gateway-image:
	docker build -t llm-gateway:2f464f5 "https://github.com/SaketOdin/llm-gateway.git#$(GATEWAY_REF)"

up: keys gateway-image
	docker compose up -d --build --wait

down:
	docker compose down

logs:
	docker compose logs -f guard gateway gateway-outage

test:
	$(PY) -m pytest

lint:
	$(PY) -m ruff check .
	$(PY) -m mypy guarded_gateway

validate-offline:
	$(PY) -m guarded_gateway.validate.cli --mode offline

validate-live:
	$(PY) -m guarded_gateway.validate.cli --mode live
