.PHONY: ALL init test ci-test lint build clean

PLUGIN := src/plugins/aidev_memory

ALL: init

init:
	uv sync --group dev --locked

test:
	uv run --no-sync pytest $(if $(path),$(path),tests) $(args)

ci-test:
	uv run --no-sync pytest tests $(args)

lint:
	cd ../../.. && uv run --project $(PLUGIN) --no-sync ruff check --config pyproject.toml $(PLUGIN)
	cd ../../.. && uv run --project $(PLUGIN) --no-sync ruff format --check --config pyproject.toml $(PLUGIN)

build:
	rm -rf dist
	uv build

clean:
	find . -name '*.pyc' -type f -delete
	find . -name '__pycache__' -exec rm -rf {} +
	rm -rf dist .venv .pytest_cache .pdm-build
