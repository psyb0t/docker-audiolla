PORT ?= 8000

DEV_IMAGE  := psyb0t/audiolla-dev:latest
CPU_IMAGE  := psyb0t/audiolla:local
CUDA_IMAGE := psyb0t/audiolla:local-cuda
TORCHBASE_CPU_IMAGE ?= psyb0t/torchbase:py3.12-torch2.5.1-v0.1.1-cpu@sha256:805f9ea0ad6a815b144e5d110cc762bd4e976e5ba1f6682ea347a485db0d7b37
TORCHBASE_CUDA_IMAGE ?= psyb0t/torchbase:py3.12-torch2.5.1-v0.1.1-cu124@sha256:11ccac6fafe5c136cbff749f8690ca2a98d0abe84ce6f673df4db2be7a265d63
VERSION := $(shell awk -F\" '/^version *= *"/ {print $$2; exit}' pyproject.toml)

PYPROJECT := pyproject.toml
BUMP_HOST := bash scripts/bump_exclude_newer.sh $(PYPROJECT)

UID := $(shell id -u)
GID := $(shell id -g)

# Sandboxed dev container — all dev-side commands run inside this so the host
# stays clean. Heavy ML deps (demucs, matchering, etc.) live ONLY in the prod
# images. Unit tests stub the engine backends.
DEV_RUN := docker run --rm \
	-u $(UID):$(GID) \
	-e HOME=/tmp \
	-v $(PWD):/work \
	-w /work \
	$(DEV_IMAGE)

DEV_RUN_TTY := docker run --rm -it \
	-u $(UID):$(GID) \
	-e HOME=/tmp \
	-v $(PWD):/work \
	-w /work \
	$(DEV_IMAGE)

.PHONY: help dev-image shell \
        build build-cuda build-all \
        run run-cuda \
        test test-unit test-integration \
        lint sec format check clean \
        generate version docs \
        test-retention test-image \
        pkg-lock pkg-upgrade pkg-add pkg-remove pkg-update pkg-compile-heavy

help: ## Show this help
	@awk 'BEGIN {FS = ":.*?## "} /^[a-zA-Z_-]+:.*?## / {printf "  \033[36m%-22s\033[0m %s\n", $$1, $$2}' $(MAKEFILE_LIST)

version: ## Print the canonical release version
	@echo v$(VERSION)

# -----------------------------------------------------------------------------
# Dev container — every other target depends on this.
# -----------------------------------------------------------------------------

dev-image: ## Build/refresh the sandboxed dev image
	docker build -f Dockerfile.dev -t $(DEV_IMAGE) .

shell: dev-image ## Drop into a shell inside the dev container
	$(DEV_RUN_TTY) bash

# -----------------------------------------------------------------------------
# Package management — uv inside the dev container.
# Every mutation bumps [tool.uv] exclude-newer to today first so the
# supply-chain age gate is always anchored to the moment of the change.
# -----------------------------------------------------------------------------

pkg-lock: dev-image ## Refresh uv.lock (honors current exclude-newer)
	$(DEV_RUN) uv lock

pkg-upgrade: dev-image ## Bump exclude-newer + refresh lock with newest pins
	$(BUMP_HOST)
	$(DEV_RUN) uv lock --upgrade

pkg-add: dev-image ## Add a package (usage: make pkg-add PKG=name[==ver])
	@test -n "$(PKG)" || (echo "usage: make pkg-add PKG=name[==ver]" >&2; exit 1)
	$(BUMP_HOST)
	$(DEV_RUN) uv add --no-sync $(PKG)

pkg-remove: dev-image ## Remove a package (usage: make pkg-remove PKG=name)
	@test -n "$(PKG)" || (echo "usage: make pkg-remove PKG=name" >&2; exit 1)
	$(BUMP_HOST)
	$(DEV_RUN) uv remove --no-sync $(PKG)

pkg-update: dev-image ## Upgrade ONE package (usage: make pkg-update PKG=name)
	@test -n "$(PKG)" || (echo "usage: make pkg-update PKG=name" >&2; exit 1)
	$(BUMP_HOST)
	$(DEV_RUN) uv lock --upgrade-package $(PKG)

# Heavy ML/DSP stack used by the prod images is NOT part of the uv.lock
# resolution (different torch flavor per variant, fetched from the pytorch
# index). It lives in scripts/heavy-deps-{cpu,cuda}.in and is compiled to
# hash-locked requirements-heavy-{cpu,cuda}.txt — both committed and
# consumed by Dockerfile / Dockerfile.cuda via `uv pip install
# --require-hashes`. Re-run this after editing the .in files.
pkg-compile-heavy: dev-image ## Re-compile heavy locks preserving versions (VARIANT=cpu/cuda/all)
	$(DEV_RUN) bash scripts/compile_heavy_deps.sh $(or $(VARIANT),all)

# -----------------------------------------------------------------------------
# Production image builds.
# -----------------------------------------------------------------------------

build: ## Build the CPU production image
	docker build --build-arg TORCHBASE_IMAGE=$(TORCHBASE_CPU_IMAGE) -f Dockerfile -t $(CPU_IMAGE) -t psyb0t/audiolla:v$(VERSION) -t psyb0t/audiolla:latest .

build-cuda: ## Build the CUDA production image
	docker build --build-arg TORCHBASE_IMAGE=$(TORCHBASE_CUDA_IMAGE) -f Dockerfile.cuda -t $(CUDA_IMAGE) -t psyb0t/audiolla:v$(VERSION)-cuda -t psyb0t/audiolla:latest-cuda .

build-all: build build-cuda ## Build both production images

# -----------------------------------------------------------------------------
# Local run targets.
# -----------------------------------------------------------------------------

run: build ## Run CPU image locally (uses ~/.audiolla-data for models + files)
	mkdir -p $$HOME/.audiolla-data
	docker run --rm -it \
		-v $$HOME/.audiolla-data:/data \
		-e AUDIOLLA_DEVICE=cpu \
		-e HF_HUB_OFFLINE=0 \
		-p $(PORT):8000 \
		$(CPU_IMAGE)

run-cuda: build-cuda ## Run CUDA image locally (requires --gpus all support)
	mkdir -p $$HOME/.audiolla-data
	docker run --rm -it --gpus all \
		-v $$HOME/.audiolla-data:/data \
		-e AUDIOLLA_DEVICE=cuda \
		-e HF_HUB_OFFLINE=0 \
		-p $(PORT):8000 \
		$(CUDA_IMAGE)

# -----------------------------------------------------------------------------
# Test / lint / format — all inside the dev container.
# -----------------------------------------------------------------------------

test: test-unit ## Run unit tests (fast, offline, no GPU)

test-retention: dev-image ## Test staged-file retention and configuration
	$(DEV_RUN) pytest tests/test_file_retention.py tests/test_config.py tests/test_retention_server.py -v --cov=audiolla.file_retention --cov-fail-under=90

test-image: ## Exercise the built production image (DEVICE=cpu/cuda)
	docker run --rm $(if $(filter cuda,$(DEVICE)),--gpus all,) \
		-e AUDIOLLA_DEVICE=$(or $(DEVICE),cpu) \
		-e RELEASE_VERSION=$(VERSION) \
		-e AUDIOLLA_DATA_DIR=/tmp/audiolla-image-smoke \
		-e AUDIOLLA_ENABLED_ENGINES=sox-transform \
		-e AUDIOLLA_FILES_TTL=60 -e AUDIOLLA_SWEEPER_INTERVAL=0.05 \
		-v $(PWD)/tests/image_smoke.py:/image_smoke.py:ro \
		--entrypoint python $(if $(filter cuda,$(DEVICE)),$(CUDA_IMAGE),$(CPU_IMAGE)) /image_smoke.py

test-unit: dev-image ## Run unit tests in the dev container with coverage
	$(DEV_RUN) pytest tests/ --ignore=tests/integration -v \
		--cov=src/audiolla \
		--cov-report=term-missing:skip-covered

# Stricter gate: fail if line coverage on the support modules drops below
# 80%. Engine bodies (`_separate_sync` / `_master_sync` / etc.) are NOT in
# this gate because they all import heavy ML libs (demucs, librosa,
# matchering, pedalboard, sox, torch) lazily and those libs aren't in the
# dev image — the dev image is intentionally lightweight. The integration
# suite under `tests/integration/` covers the engine inference paths
# end-to-end against the prod image. This gate covers the glue code.
test-unit-cov-gate: dev-image ## Enforce ≥80% line coverage on support modules
	$(DEV_RUN) pytest tests/ --ignore=tests/integration \
		--cov=audiolla.audio \
		--cov=audiolla.auth \
		--cov=audiolla.files \
		--cov=audiolla.config \
		--cov=audiolla.engines.base \
		--cov-fail-under=80

# Integration suite — runs on the host (NOT inside the dev container) because
# it spawns sibling docker containers and pokes the audiolla HTTP port directly.
# The pytest session-scoped fixture (tests/integration/conftest.py) builds the
# CPU image first unless HARNESS_SKIP_BUILD=1, computes the union of engines
# needed by collected tests, spawns ONE container, and tears it down at
# session end (with atexit + SIGINT/SIGTERM/SIGHUP guards for interrupted
# sessions).
#
# Markers + env knobs:
#   HARNESS_GPU=1                              run CUDA tests (gpu marker)
#   HARNESS_IMAGE=psyb0t/audiolla:local-cuda   override the docker image
#   HF_TOKEN / HUGGINGFACE_TOKEN               unlock hf_gated tests
#   AUDIOLLA_ENABLE_NONCOMMERCIAL=1            unlock noncommercial (MusicGen)
#   HARNESS_KEEP=1                             leave container running on exit
#   HARNESS_SKIP_BUILD=1                       skip `make build` preflight
#
# Run subsets via pytest's own selection: `pytest tests/integration/ -k generate`,
# `pytest tests/integration/test_audio_enhance_deepfilter.py`, etc.
test-integration: ## Run integration tests (host-side; spawns docker containers via pytest)
	@pytest tests/integration/ -v

lint: dev-image ## Lint python sources
	$(DEV_RUN) flake8 src
	$(DEV_RUN) mypy src

format: dev-image ## Format python sources
	$(DEV_RUN) isort src
	$(DEV_RUN) black src

# Ruff writes absolute SARIF paths, so the scan must see the CI checkout path.
sec: dev-image ## Report Python security findings in sec.sarif
	docker run --rm --network none --read-only --cap-drop ALL \
		--security-opt no-new-privileges -u $(UID):$(GID) -e HOME=/tmp \
		-v "$(CURDIR):$(CURDIR):ro" -w "$(CURDIR)" $(DEV_IMAGE) \
		ruff check --no-cache --select S --exit-zero --output-format sarif src > sec.sarif

check: lint test sec ## Lint, test, and scan Python source

# -----------------------------------------------------------------------------
# Code generation — Pydantic schema from the OpenAPI source-of-truth.
# Re-run after every change to openapi.yaml. Generated files live in
# src/audiolla/schema/ and ARE committed to the repo (not built on container
# startup) so prod images don't need datamodel-codegen installed.
# -----------------------------------------------------------------------------

generate: dev-image ## Regenerate src/audiolla/schema/ from openapi.yaml
	$(DEV_RUN) bash scripts/generate_models.sh

# -----------------------------------------------------------------------------
# Documentation site: build docs/ with the same Jekyll image GitHub Pages uses.
# Output lands in the gitignored .testing/docs-site.
# -----------------------------------------------------------------------------

docs: docs-build ## Build the GitHub Pages site into website/build



clean: ## Remove build / cache artifacts (host-side)
	docker rmi $(CPU_IMAGE) $(CUDA_IMAGE) 2>/dev/null || true
	rm -rf build dist *.egg-info .pytest_cache .mypy_cache .ruff_cache .venv
	find . -type d -name __pycache__ -exec rm -rf {} + 2>/dev/null || true

PAGES_NODE_IMAGE := node:24.21.0-bookworm-slim@sha256:d6aa754f16b3197301076f047b5def2f02ea1dbbc2ca920407d46d7ec7f87b20
DOCS_RUN := docker run --rm --cap-drop ALL --security-opt no-new-privileges \
	--user "$$(id -u):$$(id -g)" -e HOME=/tmp -e COREPACK_HOME=/work/website/.corepack \
	-v "$(CURDIR):/work:ro" -v "$(CURDIR)/website:/work/website" -w /work/website
OPENAPI_FILE ?= openapi.yaml

.PHONY: docs-build
docs-build: ## Build and check the documentation site
	$(DOCS_RUN) $(PAGES_NODE_IMAGE) corepack pnpm install --frozen-lockfile --ignore-scripts --store-dir .pnpm-store
	$(DOCS_RUN) --network none -e OPENAPI_FILE="$(OPENAPI_FILE)" $(PAGES_NODE_IMAGE) corepack pnpm run build
