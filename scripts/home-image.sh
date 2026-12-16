#!/bin/bash
#
# Test and build the patched image for the Raspberry Pi. Needs only Docker:
# Poetry runs in throwaway containers, never on the host.
#
# Usage (normally through the Makefile):
#   scripts/home-image.sh test     run the unit tests in a python container
#   scripts/home-image.sh image    build the wheel and the linux/arm64 image
#   scripts/home-image.sh test-image
#                                  run the unit tests inside the built image
#   scripts/home-image.sh name     print the image name and exit
#   scripts/home-image.sh push     push the image to $REGISTRY, releases only
#
# The image is the upstream release tag this checkout is sitting on plus the
# local commits on top of it. With REGISTRY set it is
# <registry>/psa-car-controller:<upstream version>-<revision>, from the git tag
# home-<upstream version>-<revision> on the commit. Never tag a release of this
# fork v*: that starts upstream's publishing workflow. Without REGISTRY it is
# psa-car-controller:<tag>-local. Releasing and deploying it is done from the
# raspberry repository: ./pi release peugeot.
#
# The tests are not run on the host: macOS Pythons are often linked against
# the system SQLite, which is not built thread-safe, and the app refuses to
# open its database there. Downloads are cached in the psacc-test-cache volume.
#
# Environment overrides:
#   REGISTRY     registry host to name and push the image for (default: none)
#   PLATFORM     target platform          (default: linux/arm64)
#   TEST_IMAGE   image the tests run in   (default: python:3.13-slim)

set -euo pipefail

cd "$(dirname "${BASH_SOURCE[0]}")/.."
SRC_DIR="$(pwd)"

PLATFORM="${PLATFORM:-linux/arm64}"
TEST_IMAGE="${TEST_IMAGE:-python:3.13-slim}"
TEST_ONLY_PACKAGES="deepdiff greenery orderly-set"

BASE_TAG="$(git describe --tags --abbrev=0 --match 'v[0-9]*' 2>/dev/null || echo v0.0.0)"
COMMIT="$(git rev-parse --short HEAD)"
RELEASE="$(git describe --tags --exact-match --match "home-${BASE_TAG#v}-[0-9]*" 2>/dev/null | sed 's/^home-//')" || RELEASE=""
DIRTY=""
[ -z "$(git status --porcelain --untracked-files=no)" ] || { DIRTY="-dirty"; RELEASE=""; }
REGISTRY="${REGISTRY:-}"
if [ -n "$REGISTRY" ]; then
    IMAGE="$REGISTRY/psa-car-controller:${RELEASE:-$COMMIT$DIRTY}"
else
    IMAGE="psa-car-controller:${BASE_TAG}-local"
fi
# pyproject.toml always declares 0.0.0; the web UI shows the wheel's version.
if [ -n "$RELEASE" ]; then
    PSACC_VERSION="${RELEASE%-*}+home.${RELEASE##*-}"
else
    PSACC_VERSION="${BASE_TAG#v}+local.${COMMIT}"
fi

step() { printf '\n\033[1m==> %s\033[0m\n' "$*" >&2; }
fail() { printf '\033[31mERROR: %s\033[0m\n' "$*" >&2; exit 1; }

docker_ok() {
    command -v docker >/dev/null || fail "docker is not installed"
    docker info >/dev/null 2>&1 || fail "The Docker daemon is not reachable (is your Docker VM running?)"
    docker buildx version >/dev/null 2>&1 || fail "docker buildx is not available"
}

# The source is mounted read-only and copied inside the container, so neither a
# host .venv nor the files the tests leave behind end up in the checkout.
run_tests() {
    step "Running the unit tests ($TEST_IMAGE)"
    local log
    log="$(mktemp "${TMPDIR:-/tmp}/psacc-tests.XXXXXX")"
    if docker run --rm \
        -v "$SRC_DIR":/src:ro \
        -v psacc-test-cache:/root/.cache \
        -e PIP_DEFAULT_TIMEOUT=120 \
        -e PIP_RETRIES=10 \
        -e PYTHONWARNINGS=ignore \
        "$TEST_IMAGE" \
        bash -c '
            set -e
            cp -a /src /work && cd /work && rm -rf .venv dist
            pip install --quiet --root-user-action=ignore poetry
            poetry config virtualenvs.in-project true
            poetry install --no-interaction --quiet
            .venv/bin/python -m unittest
        ' >"$log" 2>&1; then
        grep -E '^Ran [0-9]+ tests' "$log" | sed 's/^/  /' >&2
        echo "  OK" >&2
        rm -f "$log"
    else
        grep -E '^(ERROR|FAIL):|^Ran [0-9]+ tests|^FAILED' "$log" | sed 's/^/  /' >&2 || true
        fail "Unit tests failed. Full output: $log"
    fi
}

# Like upstream's release workflow, set the real version with `poetry version`
# before building, then rename the wheel to the 0.0.0 filename the Dockerfile
# expects. The build runs on a copy, so pyproject.toml is left untouched.
build_image() {
    if [ -n "$DIRTY" ]; then
        echo "WARNING: uncommitted changes in $SRC_DIR will be baked into the image." >&2
    fi

    step "Building the Python wheel $PSACC_VERSION (containerised Poetry)"
    mkdir -p dist
    docker run --rm \
        -v "$SRC_DIR":/src:ro \
        -v "$SRC_DIR/dist":/out \
        -e PSACC_VERSION="$PSACC_VERSION" \
        python:3.13-slim \
        bash -c '
            set -e
            cp -a /src /work && cd /work && rm -rf .venv dist
            pip install --quiet --root-user-action=ignore poetry
            poetry version "$PSACC_VERSION"
            poetry build --format wheel
            cp dist/psa_car_controller-*-py3-none-any.whl /out/psa_car_controller-0.0.0-py3-none-any.whl
        ' >&2 || fail "Wheel build failed"
    [ -f dist/psa_car_controller-0.0.0-py3-none-any.whl ] || fail "Expected wheel not found in dist/"

    step "Building $IMAGE for $PLATFORM"
    docker buildx build --pull --no-cache-filter runtime --platform "$PLATFORM" --tag "$IMAGE" --load --file Dockerfile . >&2 \
        || fail "Image build failed"

    local arch
    arch="$(docker image inspect "$IMAGE" --format '{{.Os}}/{{.Architecture}}')"
    [ "$arch" = "$PLATFORM" ] || fail "Built $arch but wanted $PLATFORM"
    echo "  built $IMAGE ($arch, version $PSACC_VERSION)" >&2
}

test_image() {
    step "Running the unit tests inside $IMAGE"
    docker image inspect "$IMAGE" >/dev/null 2>&1 || fail "$IMAGE does not exist, run make image first"
    local log
    log="$(mktemp "${TMPDIR:-/tmp}/psacc-image-tests.XXXXXX")"
    local requirements
    requirements="$(awk -F'"' -v wanted=" $TEST_ONLY_PACKAGES " '
        /^name = / { name = $2 }
        /^version = / && index(wanted, " " name " ") { print name "==" $2 }
    ' poetry.lock)"
    if docker run --rm "$TEST_IMAGE" \
        bash -c '
            set -e
            pip install --quiet --root-user-action=ignore --no-deps --target /packages "$@" >&2
            tar -c -C /packages .
        ' install $requirements 2>"$log" | docker run --rm -i --platform "$PLATFORM" \
        -v "$SRC_DIR/tests":/src/tests:ro \
        -e PYTHONWARNINGS=ignore \
        "$IMAGE" \
        bash -c '
            set -e
            mkdir /work && tar -x -C /work && cp -a /src/tests /work && cd /work
            python3 -m unittest
        ' >>"$log" 2>&1; then
        grep -E '^Ran [0-9]+ tests' "$log" | sed 's/^/  /' >&2
        echo "  OK" >&2
        rm -f "$log"
    else
        grep -E '^(ERROR|FAIL):|^Ran [0-9]+ tests|^FAILED|Error' "$log" | head -30 | sed 's/^/  /' >&2 || true
        fail "Unit tests failed inside the image. Full output: $log"
    fi
}

push_image() {
    [ -n "$REGISTRY" ] || fail "Set REGISTRY=<host>"
    [ -n "$RELEASE" ] || fail "Not on a clean home-${BASE_TAG#v}-<revision> tag, refusing to push $IMAGE"
    step "Pushing $IMAGE"
    docker push "$IMAGE" >&2 || fail "Push failed"
}

case "${1:-}" in
    test)  docker_ok; run_tests ;;
    image) docker_ok; build_image ;;
    test-image) docker_ok; test_image ;;
    name)  echo "$IMAGE" ;;
    push)  docker_ok; push_image ;;
    *)     echo "Usage: $0 test|image|test-image|name|push" >&2; exit 2 ;;
esac
