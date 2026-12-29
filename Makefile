PYTHON ?= python3

.PHONY: build lint preflight test wheel-check

lint:
	$(PYTHON) -m ruff check .

# The suite against the source, for a quick loop; `preflight` runs it against the built wheel.
test:
	$(PYTHON) -m pytest -q -n auto

build:
	$(PYTHON) -m build
	$(PYTHON) -m twine check dist/*

# Everything CI runs, in one command.
preflight: lint wheel-check

# Installs the freshly built wheel in a throwaway venv (no extras, no kernel),
# proves it scaffolds and reads a memory home, and runs the test suite against it;
# add HOME_PATH=<path> to also run `status` against a live home.
wheel-check: build
	$(PYTHON) scripts/check_installed_wheel.py $(if $(HOME_PATH),--home $(HOME_PATH),)
