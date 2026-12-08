# syntax=docker/dockerfile:1.7

# Required immutable runtime/CLI base from the coordinated source build.
# No local tag or invented digest is a fallback. BuildKit also requires the
# explicitly supplied named python-artifacts and go-artifacts contexts.
ARG BUTLERS_BASE_IMAGE

# Retain the original WhatsApp bridge source build and dependency lock.
# Digest-pinned for full reproducibility (Go 1.26.11).
FROM golang:1.26.11-bookworm@sha256:ea47ee45f1284d60f9cc09cb2c3bb4f508c256b640bd8bb30342ff13d1adcb52 AS go-builder

WORKDIR /build

# Complete source-owned module context; this stage never fetches or resolves.
COPY scripts/runtime_clis/go_artifacts.go /producer/go_artifacts.go
COPY whatsapp-bridge/ ./
ENV GOENV=off GOTOOLCHAIN=local GOVCS=off GOPROXY=off GOSUMDB=off \
    GOMODCACHE=/opt/go-artifacts/modules
RUN --network=none --mount=from=go-artifacts,source=.,target=/opt/go-artifacts,readonly \
    --mount=type=cache,target=/root/.cache/go-build \
    go run /producer/go_artifacts.go verify --project /build --artifacts /opt/go-artifacts \
    && go mod verify \
    && go mod tidy -diff \
    && CGO_ENABLED=0 GOOS=linux GOARCH=amd64 go build -mod=readonly -trimpath -buildvcs=false \
    -ldflags="-s -w" -o /out/whatsapp-bridge ./cmd/bridge

# --- Checked runtime root (no project files yet) -----------------------------
FROM ${BUTLERS_BASE_IMAGE} AS runtime-root
ARG BUTLERS_BASE_IMAGE
WORKDIR /app

RUN --network=none /usr/local/bin/python - <<'PYBASE'
import os, platform, re, sys
value = os.environ.get("BUTLERS_BASE_IMAGE", "")
if not re.fullmatch(r"[a-z0-9][a-z0-9.-]*(?::[0-9]+)?/[a-z0-9]+(?:[._/-][a-z0-9]+)*@sha256:[0-9a-f]{64}", value):
    raise SystemExit("BUTLERS_BASE_IMAGE must be a full registry/repository@sha256 reference")
if (sys.version_info[:3], platform.system(), platform.machine(), platform.libc_ver()) != (
    (3, 12, 13), "Linux", "x86_64", ("glibc", "2.41")
):
    raise SystemExit("runtime base differs from Python3.12.13/linux-amd64/glibc2.41")
PYBASE
RUN --network=none test "$(uv --version)" = "uv 0.12.22 (x86_64-unknown-linux-gnu)"

# --- Dependency environments: lock inputs only, never application source ------
# Nothing here reads src/, roster/ or the rest of the checkout, so an ordinary
# commit reuses these stages from the build cache and the final images carry the
# same dependency layer digest: the registry and every node already hold it.
FROM runtime-root AS dependency-inputs
ARG EXTRAS=""
COPY pyproject.toml uv.lock ./
COPY scripts/runtime_clis/python_entrypoint.py /opt/butlers-build/python_entrypoint.py
COPY --from=python-artifacts / /opt/python-artifacts/
ENV UV_OFFLINE=1 \
    UV_NO_INDEX=1 \
    UV_PYTHON_DOWNLOADS=never \
    UV_FIND_LINKS=/opt/python-artifacts/wheelhouse \
    UV_CACHE_DIR=/opt/python-artifacts/uv-cache

FROM dependency-inputs AS production-dependencies
RUN --network=none <<'INSTALL'
set -efu
set --
for extra in $EXTRAS; do set -- "$@" --extra "$extra"; done
/usr/local/bin/python -I /opt/butlers-build/python_entrypoint.py verify-build \
  --artifacts /opt/python-artifacts --project /app --profile production "$@"
uv sync --frozen --offline --no-dev --no-install-project "$@"
INSTALL

FROM dependency-inputs AS development-dependencies
RUN --network=none <<'INSTALL'
set -efu
set --
for extra in $EXTRAS; do set -- "$@" --extra "$extra"; done
/usr/local/bin/python -I /opt/butlers-build/python_entrypoint.py verify-build \
  --artifacts /opt/python-artifacts --project /app --profile development "$@"
uv sync --frozen --offline --dev --no-install-project "$@"
INSTALL

# --- Prebuilt executor / QA verifier dev-venv (bu-ejow5p.24) -----------------
# Standalone dev-dependency venv (--no-install-project) for QA executors and the
# dispatcher's red/green verifier. Kept separate from /app/.venv so the sealed
# production runtime stays dev-free, and built without the project installed so
# PYTHONPATH=<materialized-tree>/src always imports the tree under test. Lock
# inputs only, zero credentials, strictly offline against python-artifacts.
FROM runtime-root AS qa-verifier-venv
ARG EXTRAS=""
WORKDIR /opt/butlers-verifier
COPY pyproject.toml uv.lock ./
COPY scripts/runtime_clis/python_entrypoint.py /opt/butlers-build/python_entrypoint.py
RUN --network=none --mount=type=bind,from=python-artifacts,target=/opt/python-artifacts,rw <<'INSTALL'
set -efu
set --
for extra in $EXTRAS; do set -- "$@" --extra "$extra"; done
export UV_OFFLINE=1 UV_NO_INDEX=1 UV_PYTHON_DOWNLOADS=never \
  UV_FIND_LINKS=/opt/python-artifacts/wheelhouse UV_CACHE_DIR=/opt/python-artifacts/uv-cache
/usr/local/bin/python -I /opt/butlers-build/python_entrypoint.py verify-build \
  --artifacts /opt/python-artifacts --project /opt/butlers-verifier --profile development "$@"
uv sync --frozen --offline --dev --no-install-project "$@"
test -x /opt/butlers-verifier/.venv/bin/python
test -x /opt/butlers-verifier/.venv/bin/ruff
/opt/butlers-verifier/.venv/bin/python -I -c "import pytest, pytest_asyncio, asyncpg"
INSTALL

# Final images retain source and the real environment, not wheels/cache/build
# constraints. Editable /app/src supports mounted development source changes.
# Layer order matters: the dependency venv sits directly on the checked root, so
# its layer is identical across commits; source and the editable project install
# follow as small per-commit layers. The project install mounts the same named
# python-artifacts context the dependency stage verified (read-write so uv's cache
# writes are discarded, never committed to the image).

FROM runtime-root AS development
ARG EXTRAS=""
COPY --from=development-dependencies /app/.venv /app/.venv
COPY --from=qa-verifier-venv /opt/butlers-verifier/.venv /opt/butlers-verifier/.venv
COPY --from=go-builder /out/whatsapp-bridge /usr/local/bin/whatsapp-bridge
COPY pyproject.toml uv.lock ./
COPY src/ src/
COPY alembic/alembic.ini alembic.ini
COPY alembic/ alembic/
COPY scripts/ scripts/
COPY roster/ roster/
COPY pricing.toml pricing.toml
COPY model_catalog_defaults.toml model_catalog_defaults.toml
RUN --network=none --mount=type=bind,from=python-artifacts,target=/opt/python-artifacts,rw <<'INSTALL'
set -efu
set --
for extra in $EXTRAS; do set -- "$@" --extra "$extra"; done
export UV_OFFLINE=1 UV_NO_INDEX=1 UV_PYTHON_DOWNLOADS=never \
  UV_FIND_LINKS=/opt/python-artifacts/wheelhouse UV_CACHE_DIR=/opt/python-artifacts/uv-cache
uv sync --frozen --offline --dev "$@"
mkdir -p /usr/local/share/butlers
/usr/local/bin/python -I scripts/runtime_clis/python_environment.py seal \
  --environment /app/.venv --project /app --group dev \
  --manifest /usr/local/share/butlers/python-environment.json "$@"
INSTALL
ARG GIT_SHA="unknown"
ENV GIT_SHA=${GIT_SHA}
ENTRYPOINT ["/usr/local/bin/python", "-I", "/app/scripts/runtime_clis/python_entrypoint.py", "butlers"]
CMD ["run", "--config", "/etc/butler"]

# The ordinary default target remains production, with no dev group installed in /app/.venv.
# /opt/butlers-verifier/.venv is an isolated --no-install-project dev venv layer used only
# by the QA verifier and executors (never on PATH, never imported by runtime daemons).
FROM runtime-root AS production
ARG EXTRAS=""
COPY --from=production-dependencies /app/.venv /app/.venv
COPY --from=qa-verifier-venv /opt/butlers-verifier/.venv /opt/butlers-verifier/.venv
COPY --from=go-builder /out/whatsapp-bridge /usr/local/bin/whatsapp-bridge
COPY pyproject.toml uv.lock ./
COPY src/ src/
COPY alembic/alembic.ini alembic.ini
COPY alembic/ alembic/
COPY scripts/ scripts/
COPY roster/ roster/
COPY pricing.toml pricing.toml
COPY model_catalog_defaults.toml model_catalog_defaults.toml
RUN --network=none --mount=type=bind,from=python-artifacts,target=/opt/python-artifacts,rw <<'INSTALL'
set -efu
set --
for extra in $EXTRAS; do set -- "$@" --extra "$extra"; done
export UV_OFFLINE=1 UV_NO_INDEX=1 UV_PYTHON_DOWNLOADS=never \
  UV_FIND_LINKS=/opt/python-artifacts/wheelhouse UV_CACHE_DIR=/opt/python-artifacts/uv-cache
uv sync --frozen --offline --no-dev "$@"
mkdir -p /usr/local/share/butlers
/usr/local/bin/python -I scripts/runtime_clis/python_environment.py seal \
  --environment /app/.venv --project /app \
  --manifest /usr/local/share/butlers/python-environment.json "$@"
INSTALL
ARG GIT_SHA="unknown"
ENV GIT_SHA=${GIT_SHA}
ENTRYPOINT ["/usr/local/bin/python", "-I", "/app/scripts/runtime_clis/python_entrypoint.py", "butlers"]
CMD ["run", "--config", "/etc/butler"]
