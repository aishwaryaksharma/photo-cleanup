# Show scan progress immediately. Python otherwise buffers output when it is not a terminal.
export PYTHONUNBUFFERED := 1

ifeq ($(OS),Windows_NT)
PYTHON ?= py
PYTHON_FLAGS ?= -3
VENV_PY := .venv/Scripts/python.exe
else
PYTHON ?= python3
PYTHON_FLAGS ?=
VENV_PY := .venv/bin/python
endif

DB ?= photoclean.sqlite
LIBRARY ?=
DELETE_DIR ?=
QUARANTINE ?=
LIMIT ?=
WORKERS ?=
GLOBAL ?=
NEAR ?=
TRUST ?=
TIME_WINDOW ?=
USE_MTIME ?=
IMAGE ?=
THRESHOLD ?=
SQL ?=
CONFIRM ?=
EXTRA ?=

REPORT_DIR := $(dir $(DB))$(basename $(notdir $(DB)))_report
STAMP := .venv/.installed

INDEX_ARGS := --db "$(DB)"
ifneq ($(strip $(WORKERS)),)
INDEX_ARGS += --workers $(WORKERS)
endif

GROUP_ARGS :=
ifneq ($(strip $(GLOBAL)),)
GROUP_ARGS += --global-threshold $(GLOBAL)
endif
ifneq ($(strip $(NEAR)),)
GROUP_ARGS += --near-threshold $(NEAR)
endif
ifneq ($(strip $(TRUST)),)
GROUP_ARGS += --trust-distance $(TRUST)
endif
ifneq ($(strip $(TIME_WINDOW)),)
GROUP_ARGS += --time-window $(TIME_WINDOW)
endif
ifneq ($(strip $(USE_MTIME)),)
GROUP_ARGS += --use-mtime
endif

DELETE_ARGS :=
ifneq ($(strip $(DELETE_DIR)),)
DELETE_ARGS := --delete-dir "$(DELETE_DIR)"
else ifneq ($(strip $(QUARANTINE)),)
DELETE_ARGS := --delete-dir "$(QUARANTINE)"
endif

.DEFAULT_GOAL := help
.DELETE_ON_ERROR:
.PHONY: help install compile test check trial run cluster plan report open-report stats similar query apply-trusted apply-review restore reset-catalog clean distclean guard-library guard-image guard-sql guard-confirm

help: ## Show targets. Does not scan or move photos.
	@echo "Photo cleanup"
	@echo ""
	@echo "Setup"
	@echo "  make install                         Create .venv and install dependencies"
	@echo "  make compile                         Byte-compile the package (syntax check)"
	@echo "  make test                            Install deps, compile, and run unit tests"
	@echo "  make check                           Same as make test"
	@echo ""
	@echo "Scan and review (nothing is moved)"
	@echo "  make trial LIBRARY=D:/Photos         Scan at most 2000 photos and write the report"
	@echo "  make run LIBRARY=D:/Photos           Scan the whole library, group, and write the report"
	@echo "  make cluster                         Regroup fingerprints already in the catalog"
	@echo "  make plan TRUST=2                    Relabel keep/remove using a new trust distance"
	@echo "  make report                          Rebuild the HTML review and decisions.csv"
	@echo "  make open-report                     Open the HTML review in a browser"
	@echo "  make stats                           Print catalog counts"
	@echo "  make similar IMAGE=D:/Photos/a.jpg   List photos within a fingerprint distance"
	@echo "  make query SQL='SELECT COUNT(*) FROM images'"
	@echo ""
	@echo "Move photos into a folder named Delete (the program asks you to type YES)"
	@echo "  make apply-trusted                       Show the total, then move exact and very close duplicates"
	@echo "  make apply-review                        Show the total, then move near-duplicates"
	@echo "  make restore                             Move photos back from the Delete folder"
	@echo "  make apply-trusted DELETE_DIR=D:/Delete  Use a specific Delete folder"
	@echo "  make reset-catalog CONFIRM=yes           Delete the catalog and report. Photos stay put."
	@echo ""
	@echo "Cleanup of this project"
	@echo "  make clean                           Remove Python bytecode"
	@echo "  make distclean                       Remove bytecode and .venv"
	@echo ""
	@echo "Variables: LIBRARY, DB ($(DB)), DELETE_DIR, LIMIT, WORKERS,"
	@echo "           GLOBAL, NEAR, TRUST, TIME_WINDOW, USE_MTIME=1, EXTRA=\"...\""
	@echo "Use forward slashes in Windows paths. Quote paths that contain spaces."

install: $(STAMP) ## Create .venv and install requirements.txt

$(STAMP): requirements.txt
	$(PYTHON) $(PYTHON_FLAGS) -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)" || { echo "Python 3.10 or newer is required."; exit 1; }
	$(PYTHON) $(PYTHON_FLAGS) -m venv .venv
	$(VENV_PY) -m pip install --upgrade pip
	$(VENV_PY) -m pip install -r requirements.txt
	$(VENV_PY) -c "import PIL, imagehash, numpy, tqdm; print('Ready. Pillow', PIL.__version__)"
	-$(VENV_PY) -c "import pillow_heif; print('HEIC support ready')" || echo "pillow-heif is missing. JPEG and PNG still work. HEIC files will fail to open."
	@mkdir -p .venv
	@touch $(STAMP)

compile: install ## Byte-compile photo_cleanup and tests
	$(VENV_PY) -m compileall -q photo_cleanup tests

test: compile ## Run unit tests
	$(VENV_PY) -m unittest discover -s tests -v

check: test ## Install, compile, and test

trial: guard-library install ## Scan a sample (default 2000 photos) and write the report
	$(VENV_PY) -m photo_cleanup run "$(LIBRARY)" $(INDEX_ARGS) --limit $(if $(LIMIT),$(LIMIT),2000) $(GROUP_ARGS) $(EXTRA)

run: guard-library install ## Scan LIBRARY, group photos, and write the report. Does not move files.
	$(VENV_PY) -m photo_cleanup run "$(LIBRARY)" $(INDEX_ARGS) $(if $(LIMIT),--limit $(LIMIT),) $(GROUP_ARGS) $(EXTRA)

cluster: install ## Regroup the catalog. Fast. Does not rescan files.
	$(VENV_PY) -m photo_cleanup cluster --db "$(DB)" $(GROUP_ARGS) $(EXTRA)

plan: install ## Rebuild keep/remove labels. Set TRUST=2 to be stricter.
	$(VENV_PY) -m photo_cleanup plan --db "$(DB)" $(if $(TRUST),--trust-distance $(TRUST),) $(EXTRA)
	$(VENV_PY) -m photo_cleanup report --db "$(DB)"

report: install ## Rebuild photoclean_report/index.html and decisions.csv
	$(VENV_PY) -m photo_cleanup report --db "$(DB)" $(EXTRA)

open-report: ## Open the HTML review
	$(PYTHON) $(PYTHON_FLAGS) -c "import os, pathlib, sys, webbrowser; p=pathlib.Path(r'$(REPORT_DIR)')/'index.html'; p=p.resolve(); sys.exit('Report not found: %s' % p) if not p.is_file() else webbrowser.open(p.as_uri())"

stats: install ## Print catalog counts
	$(VENV_PY) -m photo_cleanup stats --db "$(DB)"

similar: guard-image install ## Compare one photo to the catalog. Set IMAGE= and optional THRESHOLD=
	$(VENV_PY) -m photo_cleanup similar --db "$(DB)" --image "$(IMAGE)" $(if $(THRESHOLD),--threshold $(THRESHOLD),)

query: guard-sql install ## Run one read-only SQL statement. Set SQL='...'
	$(VENV_PY) -m photo_cleanup query --db "$(DB)" "$(SQL)"

apply-trusted: install ## Show how many photos will move into Delete, then ask for YES
	$(VENV_PY) -m photo_cleanup apply --db "$(DB)" --include trusted $(DELETE_ARGS)

apply-review: install ## Show how many near-duplicates will move into Delete, then ask for YES
	$(VENV_PY) -m photo_cleanup apply --db "$(DB)" --include review $(DELETE_ARGS)

restore: install ## Show how many photos will move back, then ask for YES
	$(VENV_PY) -m photo_cleanup restore --db "$(DB)" --include all

reset-catalog: guard-confirm ## Delete the SQLite catalog and HTML report. Does not touch photos. Requires CONFIRM=yes
	rm -f "$(DB)" "$(DB)-wal" "$(DB)-shm"
	rm -rf "$(REPORT_DIR)"
	@echo "Removed catalog $(DB) and report $(REPORT_DIR). Photo files were not changed."

clean: ## Remove bytecode caches
	rm -rf photo_cleanup/__pycache__ tests/__pycache__
	rm -f photo_cleanup/*.pyc tests/*.pyc

distclean: clean ## Remove bytecode and the virtualenv
	rm -rf .venv

define require_library
@if [ -z "$(LIBRARY)" ]; then \
	echo "Set LIBRARY to the photo folder. Example: make trial LIBRARY=D:/Photos"; \
	exit 1; \
fi
endef

define require_image
@if [ -z "$(IMAGE)" ]; then \
	echo "Set IMAGE to one photo. Example: make similar IMAGE=D:/Photos/IMG_0001.jpg"; \
	exit 1; \
fi
endef

define require_sql
@if [ -z "$(SQL)" ]; then \
	echo "Set SQL to one statement. Example: make query SQL='SELECT COUNT(*) FROM images'"; \
	exit 1; \
fi
endef

define require_confirm
@if [ "$(CONFIRM)" != "yes" ]; then \
	echo "This target changes files on disk. Re-run with CONFIRM=yes"; \
	exit 1; \
fi
endef

guard-library:
	$(call require_library)

guard-image:
	$(call require_image)

guard-sql:
	$(call require_sql)

guard-confirm:
	$(call require_confirm)
