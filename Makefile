# TalentFlow - developer entry points
PYTHON ?= python3
export PYTHONPATH := $(CURDIR)/src

.PHONY: help install demo test api docker-build docker-up docker-down clean lint

help:
	@echo "make install       Install dependencies"
	@echo "make demo          Run all four capstone scenarios end to end"
	@echo "make test          Run the test suite"
	@echo "make api           Serve the FastAPI app on :8000"
	@echo "make docker-up     Build and start the full stack (api + redis + prometheus)"
	@echo "make docker-down   Stop the stack"
	@echo "make clean         Remove generated state (checkpoints, logs, artefacts)"

install:
	$(PYTHON) -m pip install -r requirements.txt

demo:
	$(PYTHON) run_demo.py

test:
	$(PYTHON) -m pytest tests/ -v

api:
	uvicorn api.main:app --host 0.0.0.0 --port 8000 --reload

docker-build:
	docker compose build

docker-up:
	docker compose up --build -d
	@echo "API      -> http://localhost:8000/docs"
	@echo "Metrics  -> http://localhost:8000/metrics"
	@echo "Promethes-> http://localhost:9090"

docker-down:
	docker compose down -v

clean:
	rm -f data/*.sqlite data/*.sqlite-* logs/*.jsonl artifacts/*.md
	find . -name __pycache__ -type d -exec rm -rf {} + 2>/dev/null || true
