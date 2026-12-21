#!/usr/bin/env bash
# SPDX-FileCopyrightText: 2026 European Centre for Medium-Range Weather Forecasts (ECMWF)
#
# SPDX-License-Identifier: Apache-2.0

set -euo pipefail
python="${PYTHON:?}"
if [ "$BAKED" != "true" ]; then
  force_reinstall="$FORCE"
  repo_root="${REPO_ROOT:?}"
  venv="${VENV:?}"
  venv_root="$(dirname "$venv")"
  if $force_reinstall && [ -d "$venv" ]; then
    echo "_ensure-python-ci-infrastructure: force-reinstall — discarding the cached venv at $venv"
    rm -rf "$venv"
  fi
  if [ -x "$python" ] && "$python" -c "import ci_infrastructure.hpc.orchestrate" >/dev/null 2>&1; then
    echo "_ensure-python-ci-infrastructure: reusing existing venv at $venv (no pip install needed)"
  else
    # -e, not -x: on persistent runners a container job's uv-managed CPython is gone, bin/python dangles.
    if [ -e "$venv" ]; then
      echo "_ensure-python-ci-infrastructure: existing venv at $venv is incomplete (import check failed) — rebuilding from scratch."
      rm -rf "$venv"
    fi
    echo "_ensure-python-ci-infrastructure: no venv at $venv — creating one now."
    echo "  This installs ci-infrastructure from $repo_root, pulling its deps"
    echo "  (pydantic, boto3, click, PyYAML, jinja2) from PyPI and troika from GitHub over git; if this"
    echo "  container has no outbound access to PyPI and GitHub the install will stall below."

    start=$SECONDS
    if command -v uv >/dev/null 2>&1; then
      # uv is the images' way to a Python (public-images/README.md); the venv
      # gets the same uv-managed CPython the baked interpreter is.
      echo "  using $(uv --version) with a uv-managed CPython 3.12"
      UV_PYTHON_PREFERENCE=only-managed uv venv --python 3.12 "$venv"
      # Not --quiet, so a stall is visible; the timeout makes blocked egress fail fast.
      echo "  uv pip install ci-infrastructure from $repo_root ..."
      # [runtime]: the base install is only what the pre-commit hook needs.
      UV_HTTP_TIMEOUT=60 uv pip install --python "$venv/bin/python" "${repo_root}[runtime]"
    else
      # A system interpreter, not the consumer's setup-python one nor an
      # activated venv (setup-uv, a recipe's); gate = requires-python.
      bootstrap_path="$PATH"
      for exclude in "${pythonLocation:+$pythonLocation/bin}" "${VIRTUAL_ENV:+$VIRTUAL_ENV/bin}"; do
        [ -n "$exclude" ] || continue
        cleaned=""
        IFS=:
        for p in $bootstrap_path; do
          [ "$p" = "$exclude" ] && continue
          cleaned="${cleaned:+$cleaned:}$p"
        done
        unset IFS
        bootstrap_path="$cleaned"
      done

      bootstrap_py=""
      for cand in python3.13 python3.12 python3.11 python3; do
        if path="$(PATH="$bootstrap_path" command -v "$cand" 2>/dev/null)"; then
          if "$path" -c 'import sys; sys.exit(0 if sys.version_info >= (3,11,2) else 1)'; then
            bootstrap_py="$path"
            break
          fi
        fi
      done

      if [ -z "$bootstrap_py" ]; then
        echo "::error::_ensure-python-ci-infrastructure: no Python >=3.11.2 found on PATH after excluding the consumer setup-python interpreter (pythonLocation=${pythonLocation:-<unset>}) and any activated venv (VIRTUAL_ENV=${VIRTUAL_ENV:-<unset>}). Install uv (preferred) or python3.11.2+ in the runner image, or in the consumer container." >&2
        exit 1
      fi

      echo "  using bootstrap interpreter: $bootstrap_py ($("$bootstrap_py" --version 2>&1))"
      "$bootstrap_py" -m venv "$venv"
      echo "  pip install ci-infrastructure from $repo_root ..."
      "$venv/bin/pip" install --no-input --timeout 60 --retries 2 --disable-pip-version-check "${repo_root}[runtime]"
    fi
    echo "_ensure-python-ci-infrastructure: venv ready in $((SECONDS - start))s"
  fi
  # Persistent hosts would collect one venv per ci-infrastructure change; keep only this one.
  find "$venv_root" -mindepth 1 -maxdepth 1 -type d ! -path "$venv" -exec rm -rf {} + 2>/dev/null || true
fi
echo "CI_INFRASTRUCTURE_PYTHON=$python" >> "$GITHUB_ENV"
echo "python=$python" >> "$GITHUB_OUTPUT"
