.PHONY: check rollback-check

# The full gate: frozen dependencies, Ruff, mypy, tests, example config.
check:
	./scripts/check

# Runs the previous release against state this version has written.
rollback-check:
	uv run --python 3.13 --frozen --all-extras python scripts/rollback-check.py
