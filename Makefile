# Write Python bytecode caches outside the working tree so the checkout stays
# clean. The entry point does the same on its own; this covers test runs.
export PYTHONPYCACHEPREFIX := $(HOME)/.cache/session-manager/pycache

# Pulls in ruff and mypy on demand so no project virtualenv is needed. The
# versions are pinned so the gate does not change under the tree.
CHECK_PY := uv run --with ruff==0.17.3 --with mypy==2.4.1 python3

PY_FILES := $(shell find src/session_manager tests -name '*.py') bin/session-manager

.DEFAULT_GOAL := help

.PHONY: help check lint format test integration integration-remote bench bench-remote remote-sync

help:
	@echo "  check       - Lint, format-check, type check, and run the test suite"
	@echo "  lint        - Lint and format-check without modifying files"
	@echo "  format      - Apply ruff fixes and formatting"
	@echo "  test        - Run the unit tests"
	@echo "  integration - Run i3 and Sway roundtrip tests in Docker"
	@echo "  integration-remote - Run the same tests on $(REMOTE) over SSH"
	@echo "  bench       - Benchmark restore in a headless Sway container"
	@echo "  bench-remote - Run the benchmark on $(REMOTE) over SSH"

check: lint
	@$(MAKE) test
	@echo "all checks passed"

lint:
	$(CHECK_PY) -m ruff check --no-cache $(PY_FILES)
	$(CHECK_PY) -m ruff format --check --no-cache $(PY_FILES)
	$(CHECK_PY) -m mypy --cache-dir=/dev/null src/session_manager

format:
	$(CHECK_PY) -m ruff check --fix --no-cache $(PY_FILES)
	$(CHECK_PY) -m ruff format --no-cache $(PY_FILES)

test:
	PYTHONPATH=src:. $(CHECK_PY) -m unittest discover -s tests -t .

integration:
	./tests/integration/run.sh

# Docker lives on $(REMOTE) now. Copy the repo there and run the same script,
# which builds its images and runs the containers locally on that host.
REMOTE ?= optiplex
REMOTE_DIR ?= /tmp/session-manager-remote
TAR_EXCLUDES = --exclude ./.git --exclude ./.venv --exclude ./build \
	--exclude __pycache__ --exclude .ruff_cache --exclude .pytest_cache

remote-sync:
	ssh $(REMOTE) 'rm -rf $(REMOTE_DIR) && mkdir -p $(REMOTE_DIR)'
	tar -C . -cf - $(TAR_EXCLUDES) . | ssh $(REMOTE) 'tar -C $(REMOTE_DIR) -xf -'

integration-remote: remote-sync
	ssh $(REMOTE) 'cd $(REMOTE_DIR) && ./tests/integration/run.sh $(ARGS)'

bench-remote: remote-sync
	ssh $(REMOTE) 'cd $(REMOTE_DIR) && ./tests/bench/run.sh $(ARGS)'

bench:
	./tests/bench/run.sh $(ARGS)
