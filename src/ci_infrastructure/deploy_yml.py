# SPDX-FileCopyrightText: 2026 European Centre for Medium-Range Weather Forecasts (ECMWF)
#
# SPDX-License-Identifier: Apache-2.0

"""The generated `deploy-hpc.yml`: copy the artifacts a green CI run tested to the cluster.

Dispatched by hand on the default branch. `plan` re-resolves the `[deploy]` legs with the pins
that run recorded, so it gets the same artifacts; `deploy` pushes them as the deploy identity,
whose pull secret only the `hpc-deploy` environment holds. Nothing removes the directory.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Final

from .ci_yml import CI_YML, artifact_env
from .generate_downstream_ci import (
    PACKAGE_RUNNER,
    Manifest,
    Step,
    _BlockScalar,
    _reader_mint_step,
    _render_doc,
    container_credentials,
    upstream_repos,
)

DEPLOY_ENVIRONMENT: Final = "hpc-deploy"
DEPLOY_CREDENTIALS: Final = "ECCR_PULL_ATOS_DEPLOYER"
DEPLOY_RUNNER: Final = "hpc"
_ACTIONS: Final = "ecmwf/ci-infrastructure/actions"

# All of the run's pins, this repo's included: the plan resolves exactly what that run built.
_PINS_SCRIPT: Final = """\
set -euo pipefail
dir="${RUNNER_TEMP}/resolved-pins"
if ! gh run download "${RUN_ID}" --repo "${GITHUB_REPOSITORY}" --name resolved-pins --dir "$dir"; then
  echo "::error::CI run ${RUN_ID} has no resolved-pins artifact; deploy a run that recorded its pins."
  exit 1
fi
pins=""
while read -r pin; do
  if [[ "$pin" =~ ^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+@[0-9a-f]{40}$ ]]; then
    pins="$pins $pin"
  fi
done < <(tr ' ' '\\n' < "$dir/pins.txt")
echo "Resolving as run ${RUN_ID} did:$pins"
echo "pins=${pins# }" >> "$GITHUB_OUTPUT"
"""

_SELECT_RUN_SCRIPT: Final = """\
set -euo pipefail
"$CI_INFRASTRUCTURE_PYTHON" -I -u -m ci_infrastructure.deploy select-run \\
  --repo "$GITHUB_REPOSITORY" --default-branch "$DEFAULT_BRANCH" --ref-name "$GITHUB_REF_NAME" --run-id "$RUN_ID_INPUT"
"""

_RECORD_SCRIPT: Final = """\
set -euo pipefail
printf '%s\\n' "$RECORD" > "${RUNNER_TEMP}/install/deploy.json"
"""

_SUMMARY_SCRIPT: Final = """\
set -euo pipefail
echo "Deployed to \\`${SITE}:${REMOTE_DIR}\\`; it stays there for inspection." >> "$GITHUB_STEP_SUMMARY"
"""


def render_deploy_workflow(m: Manifest, by_repo: Mapping[str, Manifest]) -> str | None:
    """`deploy-hpc.yml`; None without `[deploy]`."""
    if m.deploy is None:
        return None
    d = m.deploy
    plan_steps: list[Step] = [
        _reader_mint_step(upstream_repos(m, by_repo)),
        {"uses": f"{_ACTIONS}/_ensure-python-ci-infrastructure@main"},
        {
            "name": "Select the CI run",
            "id": "run",
            "env": {
                "GH_TOKEN": "${{ steps.mint.outputs.token }}",
                "DEFAULT_BRANCH": "${{ github.event.repository.default_branch }}",
                "RUN_ID_INPUT": "${{ inputs.run-id }}",
            },
            "run": _BlockScalar(_SELECT_RUN_SCRIPT),
        },
        {
            "name": "Read the commits that run resolved",
            "id": "pins",
            "env": {"GH_TOKEN": "${{ steps.mint.outputs.token }}", "RUN_ID": "${{ steps.run.outputs.run-id }}"},
            "run": _BlockScalar(_PINS_SCRIPT),
        },
        {
            "uses": "actions/checkout@v6",
            "with": {"ref": "${{ steps.run.outputs.head-sha }}", "persist-credentials": False},
        },
        {
            "id": "r",
            "uses": f"{_ACTIONS}/resolve-deps@main",
            "with": {
                "matrix": d.kind,
                "token": "${{ steps.mint.outputs.token }}",
                "pin": "${{ steps.pins.outputs.pins }}",
                "current-branch": "${{ github.event.repository.default_branch }}",
            },
        },
        {
            "id": "plan",
            "uses": f"{_ACTIONS}/deploy-plan@main",
            "with": {
                "matrices": "${{ steps.r.outputs.json }}",
                "config": d.config_json(),
                "run-id": "${{ steps.run.outputs.run-id }}",
                "head-sha": "${{ steps.run.outputs.head-sha }}",
                "check-store": "true",
            },
        },
    ]
    deploy_steps: list[Step] = [
        {"name": "Announce image", "uses": f"{_ACTIONS}/announce-image@main"},
        {
            "name": "Fetch the tested artifacts",
            "uses": f"{_ACTIONS}/fetch-deps@main",
            # Built for the cluster: staged only, nothing goes on this container's paths.
            "with": {"deps-json": "${{ toJSON(matrix.deps) }}", "stage-only": "true"},
        },
        {
            "name": "Record the deployment",
            "env": {"RECORD": "${{ toJSON(matrix.record) }}"},
            "run": _BlockScalar(_RECORD_SCRIPT),
        },
        {
            "name": "Push to the cluster",
            "id": "push",
            "uses": f"{_ACTIONS}/push-hpc-tree@main",
            "with": {
                "site": "${{ matrix.site }}",
                "local-dir": "${{ runner.temp }}/install",
                "remote-dir": "${{ matrix['remote-dir'] }}",
            },
        },
        {
            "name": "Summary",
            "env": {"SITE": "${{ matrix.site }}", "REMOTE_DIR": "${{ steps.push.outputs.remote-dir }}"},
            "run": _BlockScalar(_SUMMARY_SCRIPT),
        },
    ]
    doc: dict[str, Any] = {
        "name": "Deploy to HPC",
        "on": {
            "workflow_dispatch": {
                "inputs": {
                    "run-id": {
                        "description": f"CI run to deploy; empty for the latest green push or nightly {CI_YML}",
                        "type": "string",
                        "required": False,
                        "default": "",
                    }
                }
            }
        },
        "permissions": {"contents": "read", "actions": "read"},
        "concurrency": {"group": "deploy-hpc", "cancel-in-progress": False},
        "env": artifact_env(),
        "jobs": {
            "plan": {
                "runs-on": PACKAGE_RUNNER,
                "outputs": {
                    "legs": "${{ steps.plan.outputs.legs }}",
                    "run-id": "${{ steps.run.outputs.run-id }}",
                    "head-sha": "${{ steps.run.outputs.head-sha }}",
                },
                "steps": plan_steps,
            },
            "deploy": {
                "name": "deploy (${{ matrix['job-name'] }})",
                "needs": "plan",
                "environment": DEPLOY_ENVIRONMENT,
                "runs-on": DEPLOY_RUNNER,
                "container": {"image": d.container, "credentials": container_credentials(DEPLOY_CREDENTIALS)},
                "strategy": {"fail-fast": False, "matrix": {"include": "${{ fromJSON(needs.plan.outputs.legs) }}"}},
                "steps": deploy_steps,
            },
        },
    }
    return _render_doc(m, doc)
