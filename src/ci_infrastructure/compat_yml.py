# SPDX-FileCopyrightText: 2026 European Centre for Medium-Range Weather Forecasts (ECMWF)
#
# SPDX-License-Identifier: Apache-2.0

"""The generated `compat.yml`: the commit under test against its upstreams' releases, not their heads.

Each strategy resolves every upstream to a release tag within the `[[deps]].versions` of the closure:
`highest` on every push and pull request, `lowest` nightly and by hand. Each posts its own status,
`compat/<strategy>`, which no ruleset requires. A separate workflow, so a red leg never turns `ci.yml` red:
consumers read that run's conclusion. Nothing here publishes an artifact.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any, Final

from ._github_api import EXECUTION_RUNNER
from .ci_yml import (
    _ACTIONS,
    _NOT_A_FORKS_OWN_RUN,
    APPROVAL,
    _checkout,
    _local_needs,
    _wait_step,
    artifact_env,
    ci_cron,
    ci_kinds,
)
from .generate_downstream_ci import (
    PACKAGE_RUNNER,
    SLIM_RUNNER,
    Manifest,
    Step,
    _git_read_mint_step,
    _job_script_step,
    _reader_mint_step,
    _rebuild_job,
    _render_doc,
    container_credentials,
    upstream_repos,
)

COMPAT_YML: Final = "compat.yml"
STRATEGIES: Final = ("highest", "lowest")
_LOWEST_RUNS: Final = "github.event_name == 'schedule' || github.event_name == 'workflow_dispatch'"
_AFTER_CI: Final = 30


def compat_kinds(m: Manifest) -> list[str]:
    """The runner kinds of ci.yml that build from upstream artifacts alone, not from this run's."""
    return [k for k in ci_kinds(m) if m.matrices[k].execution == EXECUTION_RUNNER and not _local_needs(m, k)]


def has_versions(m: Manifest) -> bool:
    return any(d.versions is not None for p in m.packages.values() for d in p.deps)


def compat_cron(ci: str | None) -> str | None:
    """`_AFTER_CI` minutes after ci.yml's nightly, so its artifacts are there."""
    if ci is None:
        return None
    minute, hour, *rest = ci.split()
    if not (minute.isdigit() and hour.isdigit()):
        return ci
    start = (int(hour) * 60 + int(minute) + _AFTER_CI) % (24 * 60)
    return " ".join([str(start % 60), str(start // 60), *rest])


def _kind_job(m: Manifest, kind: str, strategy: str, repos: Sequence[str]) -> dict[str, Any]:
    mk = m.matrices[kind]
    resolve = f"resolve-{strategy}"
    steps: list[Step] = [
        {"name": "Announce image", "uses": f"{_ACTIONS}/announce-image@main"},
        _reader_mint_step(repos),
        _checkout(m),
        {
            "name": "Fetch resolved deps",
            "id": "deps",
            "uses": f"{_ACTIONS}/fetch-deps@main",
            "with": {"deps-json": "${{ toJSON(matrix._resolved.deps) }}", "token": "${{ steps.mint.outputs.token }}"},
        },
        {
            "name": "Print dependency table",
            "uses": f"{_ACTIONS}/print-dep-table@main",
            "with": {"resolved": "${{ toJSON(matrix._resolved) }}"},
        },
    ]
    if m.git_read:
        steps.append(_git_read_mint_step(m))
    steps.append(_job_script_step(m, mk))
    container: dict[str, Any] = {"image": "${{ matrix.container || '' }}"}
    if mk.container_credentials:
        container["credentials"] = container_credentials(mk.container_credentials)
    return {
        "needs": [APPROVAL, resolve, f"rebuild-producers-{strategy}"],
        "name": f"{kind} {strategy} (${{{{ matrix._resolved['job-name'] }}}})",
        "runs-on": "${{ matrix['runs-on'] }}",
        "container": container,
        "strategy": {"fail-fast": False, "matrix": f"${{{{ fromJSON(needs.{resolve}.outputs.matrices).{kind} }}}}"},
        "steps": steps,
    }


def render_compat_workflow(m: Manifest, by_repo: Mapping[str, Manifest]) -> str | None:
    """`compat.yml`; None unless a `[[deps]]` declares `versions` and a kind can use it."""
    kinds = compat_kinds(m) if has_versions(m) else []
    if not kinds:
        return None
    repos = upstream_repos(m, by_repo)
    # A fork's pull request has no secrets to resolve with; its CI runs through ci-fork.yml.
    jobs: dict[str, Any] = {
        APPROVAL: {
            "if": _NOT_A_FORKS_OWN_RUN,
            "runs-on": SLIM_RUNNER,
            "steps": [{"uses": f"{_ACTIONS}/require-ci-approval@main"}],
        }
    }
    for s in STRATEGIES:
        resolve = f"resolve-{s}"
        steps: list[Step] = [
            _reader_mint_step(repos),
            _checkout(m),
            {
                "id": "r",
                "uses": f"{_ACTIONS}/resolve-deps@main",
                "with": {
                    "matrix": ",".join(kinds),
                    "strategy": s,
                    "token": "${{ steps.mint.outputs.token }}",
                    "rebuild-missing": "true",
                },
            },
            _wait_step(kinds, "${{ steps.r.outputs.json }}", "steps.r.outputs.dispatch-plans == '[]'"),
        ]
        jobs[resolve] = {
            "needs": APPROVAL,
            **({"if": _LOWEST_RUNS} if s == "lowest" else {}),
            "name": f"resolve {s} + wait",
            "runs-on": PACKAGE_RUNNER,
            "outputs": {
                "matrices": "${{ steps.r.outputs.json }}",
                "dispatch-plans": "${{ steps.r.outputs.dispatch-plans }}",
            },
            "steps": steps,
        }
        jobs[f"rebuild-producers-{s}"] = _rebuild_job(repos, [APPROVAL, resolve], resolve=resolve)
        for k in kinds:
            jobs[f"{k}-{s}"] = _kind_job(m, k, s, repos)
        runs = f"({_LOWEST_RUNS}) && ({_NOT_A_FORKS_OWN_RUN})" if s == "lowest" else _NOT_A_FORKS_OWN_RUN
        jobs[f"compat-{s}"] = {
            "name": f"collect {s} results",
            "if": f"always() && ({runs})",
            "needs": [APPROVAL, resolve, f"rebuild-producers-{s}", *(f"{k}-{s}" for k in kinds)],
            "runs-on": SLIM_RUNNER,
            "permissions": {"statuses": "write"},
            "steps": [
                {
                    "uses": f"{_ACTIONS}/ci-result@main",
                    "with": {"needs": "${{ toJSON(needs) }}", "context": f"compat/{s}"},
                }
            ],
        }

    on: dict[str, Any] = {
        "push": {"branches": ["develop", "master", "main"]},
        "pull_request": {"types": ["opened", "reopened", "synchronize"]},
        "workflow_dispatch": None,
    }
    if m.ci_paths_ignore:
        for trigger in ("push", "pull_request"):
            on[trigger]["paths-ignore"] = list(m.ci_paths_ignore)
    if (cron := compat_cron(ci_cron(m, by_repo))) is not None:
        on["schedule"] = [{"cron": cron}]
    doc = {
        "name": "Compat",
        "on": on,
        "concurrency": {
            "group": "${{ github.workflow }}-${{ github.event.pull_request.number || github.run_id }}",
            "cancel-in-progress": True,
        },
        "permissions": {"contents": "read"},
        "env": artifact_env(),
        "jobs": jobs,
    }
    return _render_doc(m, doc)
