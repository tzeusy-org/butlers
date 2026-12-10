.PHONY: lint format check-format typecheck prepare-typecheck update-type-baseline \
	install-lint-tools secrets-scan lint-workflows check-lock check-for-update-joins \
	check-duplicate-names test test-unit test-integration test-frontend check \
	bump-version release-tag

lint: export UV_NO_SYNC = 1
lint:
	uv run ruff check src/ tests/ roster/ scripts/
	uv run --no-sync lint-imports
	$(MAKE) --no-print-directory secrets-scan lint-workflows
	$(MAKE) --no-print-directory typecheck

prepare-typecheck:
	.venv/bin/python -B scripts/pyright_runtime.py prepare

typecheck:
	.venv/bin/python -B scripts/pyright_runtime.py check

update-type-baseline:
	.venv/bin/python -B scripts/pyright_runtime.py update

install-lint-tools:
	python3 scripts/lint_tools.py install

secrets-scan:
	python3 scripts/lint_tools.py secrets-scan

lint-workflows:
	python3 scripts/lint_tools.py lint-workflows

check-lock:
	uv lock --check

check-format:
	uv run ruff format --check src/ tests/ roster/ conftest.py -q

format:
	uv run ruff format src/ tests/ roster/ conftest.py

check-for-update-joins:
	python3 scripts/check_for_update_joins.py src/ tests/ roster/

check-duplicate-names:
	python3 scripts/check_duplicate_toplevel_names.py

test:
	uv run pytest -q --tb=short

test-unit:
	uv run --no-sync pytest tests/ roster/ -q --tb=short --ignore=tests/e2e -m "not integration and not e2e and not nightly and not bench and not perf"

test-integration:
	uv run --no-sync pytest tests/ roster/ -q --tb=short --ignore=tests/e2e -m "integration and not e2e and not nightly and not bench and not perf" -n auto --dist loadfile

test-frontend:
	cd frontend && npm run lint && npm run build && npm test

check: lint check-format check-for-update-joins check-duplicate-names test-unit

bump-version:
	@if [ -z "$(VERSION)" ]; then \
		python3 scripts/bump_version.py; \
	else \
		python3 scripts/bump_version.py "$(VERSION)"; \
	fi

release-tag:
	@python3 scripts/release_tag.py
