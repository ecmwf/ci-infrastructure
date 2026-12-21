#!/usr/bin/env bash
# SPDX-FileCopyrightText: 2026 European Centre for Medium-Range Weather Forecasts (ECMWF)
#
# SPDX-License-Identifier: Apache-2.0

set -euo pipefail

rel="src/ci_infrastructure/__init__.py"

# Relative paths, so an installed tree and a source tree compare equal. The package
# data (pyproject.toml's package-data) counts too: a template-only change must not
# reuse a stale baked interpreter.
pkg_hash() {
  local dir="$1" list
  [ -d "$dir" ] || return 1
  list="$(cd "$dir" && find . -name '__pycache__' -prune -o -type f \
          \( -name '*.py' -o -name '*.j2' -o -name '*.yml' -o -name '*.pem' \) -print \
          | LC_ALL=C sort)"
  [ -n "$list" ] || return 1
  ( cd "$dir" && printf '%s\n' "$list" | xargs sha256sum | sha256sum | cut -c1-16 )
}

# The workspace wins when it is a ci-infrastructure checkout (this repo's CI).
cands=()
if [ -n "${GITHUB_WORKSPACE:-}" ] && [ -f "$GITHUB_WORKSPACE/$rel" ] \
   && grep -qE '^name[[:space:]]*=[[:space:]]*"ci-infrastructure"' "$GITHUB_WORKSPACE/pyproject.toml" 2>/dev/null; then
  cands+=( "$GITHUB_WORKSPACE" )
fi
cands+=( "${GITHUB_ACTION_PATH:-}/../.." )
case "${GITHUB_ACTION_PATH:-}" in
  */_actions/*)
    if [ -n "${RUNNER_WORKSPACE:-}" ]; then
      # ARC's Kubernetes mode mounts the work tree elsewhere, so
      # re-anchor the _actions tail on the in-container work root.
      cands+=( "$(dirname "$RUNNER_WORKSPACE")/_actions/${GITHUB_ACTION_PATH#*/_actions/}/../.." )
    fi
    ;;
esac
repo_root=""
for cand in "${cands[@]}"; do
  if [ -f "$cand/$rel" ] && [ -f "$cand/pyproject.toml" ]; then
    repo_root="$(cd "$cand" && pwd -P)"
    break
  fi
done
if [ -z "$repo_root" ]; then
  echo "::error::_ensure-python-ci-infrastructure: cannot locate a ci-infrastructure checkout (probed: ${cands[*]})." >&2
  exit 1
fi
if [ "$repo_root" = "${GITHUB_WORKSPACE:-}" ]; then
  echo "_ensure-python-ci-infrastructure: sources = the job workspace ($repo_root)"
else
  echo "_ensure-python-ci-infrastructure: sources = the action checkout ($repo_root)"
fi

# The env var reaches nested calls, which cannot forward inputs.
force_reinstall=false
[ "${FORCE_REINSTALL_INPUT:-}" = "true" ] && force_reinstall=true
[ "${CI_INFRASTRUCTURE_FORCE_REINSTALL:-}" = "true" ] && force_reinstall=true
if $force_reinstall && [ "$repo_root" != "${GITHUB_WORKSPACE:-}" ]; then
  echo "::warning::_ensure-python-ci-infrastructure: force-reinstall is set, but the workspace is not a ci-infrastructure checkout — installing from the action checkout ($repo_root), which is the ref this action was pinned at, not a branch under test."
fi

checkout_hash="$(pkg_hash "$repo_root/src/ci_infrastructure")" \
  || { echo "::error::_ensure-python-ci-infrastructure: no package files under $repo_root/src/ci_infrastructure" >&2; exit 1; }

python="${CI_INFRASTRUCTURE_PYTHON:-}"
baked_ok=false
if ! $force_reinstall && [ -n "$python" ] && [ -x "$python" ] \
   && "$python" -c "import ci_infrastructure.hpc.orchestrate" >/dev/null 2>&1; then
  baked_dir="$("$python" -c 'import ci_infrastructure, os; print(os.path.dirname(os.path.abspath(ci_infrastructure.__file__)))' 2>/dev/null || true)"
  baked_hash="$(pkg_hash "$baked_dir" || true)"
  if [ -n "$baked_hash" ] && [ "$baked_hash" = "$checkout_hash" ]; then
    baked_ok=true
    echo "_ensure-python-ci-infrastructure: reusing the baked interpreter $python (package digest $baked_hash matches the checkout)"
  else
    baked_ref="${CI_INFRASTRUCTURE_BAKED_REF:-}"
    echo "::warning::_ensure-python-ci-infrastructure: the ci-infrastructure baked into this image does not match the checkout (baked package digest ${baked_hash:-unreadable}, checkout $checkout_hash${baked_ref:+, image built from $baked_ref}); installing from the checkout instead. Expected on a pull request or just after a merge to main, until images.yml republishes the image; if it persists, check images.yml."
  fi
fi

if ! $baked_ok; then
  ref="${GITHUB_ACTION_REF:-main}"
  src_hash="$(cd "$repo_root" && find pyproject.toml src \
    \( -name '__pycache__' -o -name '*.egg-info' \) -prune -o \
    -type f -exec sha256sum {} + | sort -k 2 | sha256sum | cut -c1-16)"
  venv_root="${RUNNER_TOOL_CACHE}/ci-infrastructure-venv"
  venv="${venv_root}/${ref}-${src_hash}"
  python="$venv/bin/python"
  # Hosted runners start empty. Only those with an image version, which keys the system
  # Python the venv links to; not with uv, whose managed CPython is outside the venv.
  if [ "${RUNNER_ENVIRONMENT:-}" = "github-hosted" ] && [ -n "${ImageVersion:-}" ] \
     && ! $force_reinstall && [ ! -d "$venv" ] && ! command -v uv >/dev/null 2>&1; then
    echo "cache-key=ci-infrastructure-venv-${ImageOS:-}-${ImageVersion}-$(uname -m)-${ref}-${src_hash}" >> "$GITHUB_OUTPUT"
  fi
fi
{
  echo "baked=$baked_ok"
  echo "force=$force_reinstall"
  echo "repo-root=$repo_root"
  echo "python=$python"
  echo "venv=${venv:-}"
} >> "$GITHUB_OUTPUT"
