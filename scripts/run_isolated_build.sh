#!/usr/bin/env bash
set -euo pipefail

# Build an offline APK inside a disposable builder container. The container receives
# no signing or release credentials; only the work/cache/output directories are writable.

usage() {
  echo "usage: $0 --channel C --package P --commit SHA --tag TAG [--upstream-tag TAG] [--version V] [--version-code N] [--pr N] [--ref REF] --work-dir DIR --cache-dir DIR --out-dir DIR" >&2
  exit 2
}

channel= package= commit= tag= upstream_tag= version= version_code= pr=0 ref= work= cache= out=
while [ $# -gt 0 ]; do
  case "$1" in
    --channel) channel=${2:?}; shift 2 ;;
    --package) package=${2:?}; shift 2 ;;
    --commit) commit=${2:?}; shift 2 ;;
    --tag) tag=${2:?}; shift 2 ;;
    --upstream-tag) upstream_tag=${2:?}; shift 2 ;;
    --version) version=${2:?}; shift 2 ;;
    --version-code) version_code=${2:?}; shift 2 ;;
    --pr) pr=${2:?}; shift 2 ;;
    --ref) ref=${2:?}; shift 2 ;;
    --work-dir) work=${2:?}; shift 2 ;;
    --cache-dir) cache=${2:?}; shift 2 ;;
    --out-dir) out=${2:?}; shift 2 ;;
    *) usage ;;
  esac
done
[ -n "$channel" ] && [ -n "$package" ] && [ -n "$commit" ] && [ -n "$tag" ] && [ -n "$work" ] && [ -n "$cache" ] && [ -n "$out" ] || usage
[[ "$channel" =~ ^(stable|preview|tests)$ ]] || { echo "invalid channel" >&2; exit 2; }
[[ "$commit" =~ ^[0-9a-f]{40}$ ]] || { echo "invalid commit" >&2; exit 2; }
[[ "$tag" =~ ^[A-Za-z0-9._-]+$ ]] || { echo "invalid tag" >&2; exit 2; }
if [ -n "$upstream_tag" ] && ! [[ "$upstream_tag" =~ ^[A-Za-z0-9._-]+$ ]]; then echo "invalid upstream-tag" >&2; exit 2; fi
if [ -n "$version" ] && ! [[ "$version" =~ ^[A-Za-z0-9][A-Za-z0-9._+-]*$ ]]; then echo "invalid version" >&2; exit 2; fi
[[ "$pr" =~ ^[0-9]+$ ]] || { echo "invalid pr" >&2; exit 2; }
if [ -n "$version_code" ] && ! [[ "$version_code" =~ ^[0-9]+$ ]]; then echo "invalid version-code" >&2; exit 2; fi

image=${DDOFFLINE_BUILDER_IMAGE:-}
if [ -z "$image" ]; then
  echo "DDOFFLINE_BUILDER_IMAGE is not configured; refusing to run untrusted build code on the host" >&2
  exit 2
fi
if ! command -v docker >/dev/null 2>&1; then
  echo "docker is required for the isolated builder container" >&2
  exit 2
fi

repo=$(CDPATH= cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
mkdir -p "$work" "$cache" "$out"
work=$(CDPATH= cd -- "$work" && pwd)
cache=$(CDPATH= cd -- "$cache" && pwd)
out=$(CDPATH= cd -- "$out" && pwd)
for path in "$work" "$cache" "$out"; do
  case "$path" in
    "$repo"|"$repo"/*) echo "build directories must be outside the source repository: $path" >&2; exit 2 ;;
  esac
done

args=(build --channel "$channel" --package "$package" --commit "$commit" --tag "$tag" --pr "$pr"
      --work-dir "$work" --cache-dir "$cache" --out-dir "$out" --force)
if [ -n "$upstream_tag" ]; then args+=(--upstream-tag "$upstream_tag"); fi
if [ -n "$version" ]; then args+=(--version "$version"); fi
if [ -n "$version_code" ]; then args+=(--version-code "$version_code"); fi
if [ -n "$ref" ]; then
  [[ "$ref" =~ ^refs/pull/[0-9]+/head$ ]] || { echo "invalid ref" >&2; exit 2; }
  args+=(--ref "$ref")
fi
if [ -n "${DDOFFLINE_BUILD_COMMAND:-}" ]; then args+=(--build-command "$DDOFFLINE_BUILD_COMMAND"); fi

# No host secrets are forwarded. /repo is mounted read-only and copied inside the container.
docker run --rm \
  --network bridge \
  --user "$(id -u):$(id -g)" \
  -e HOME=/tmp/home \
  -e UV_CACHE_DIR=/tmp/uv-cache \
  -e PYTHONDONTWRITEBYTECODE=1 \
  -e "DDOFFLINE_BUILD_COMMAND=${DDOFFLINE_BUILD_COMMAND:-}" \
  -v "$repo:/repo:ro" \
  -v "$work:$work" \
  -v "$cache:$cache" \
  -v "$out:$out" \
  -w /tmp \
  "$image" bash -lc '
    set -euo pipefail
    mkdir -p "$HOME"
    cp -a /repo /tmp/repo
    rm -rf /tmp/repo/.venv /tmp/repo/.mypy_cache /tmp/repo/.pytest_cache /tmp/repo/.ruff_cache
    cd /tmp/repo
    uv sync --locked
    exec uv run --locked ddoffline "$@"
  ' -- "${args[@]}"
