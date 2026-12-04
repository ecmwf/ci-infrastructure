# SPDX-FileCopyrightText: 2026 European Centre for Medium-Range Weather Forecasts (ECMWF)
#
# SPDX-License-Identifier: Apache-2.0

"""Plan a deployment of the `[deploy]` legs: the artifacts a green CI run tested, and where they go.

`select-run` picks and checks that run; `plan` turns its resolved matrix into one entry per leg,
each a fetch-deps list plus the cluster directory it is pushed to.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Mapping, Sequence
from typing import Any, Final

import click

from . import s3_store
from ._errors import CIError
from ._github_api import gh_api_rest, leg_matches, resolve_ref_to_sha, select_token, write_outputs

CI_WORKFLOW_PATH: Final = ".github/workflows/ci.yml"
# A pull request's run tested a merge commit, not the branch head, so it is never deployed.
DEPLOYABLE_EVENTS: Final = ("push", "schedule", "workflow_dispatch")
_SLUG_UNSAFE_RE: Final = re.compile(r"[^A-Za-z0-9._-]+")


def slug(job_name: str) -> str:
    """A directory name for a leg, e.g. `hpc-atos-intel, icpx-2025.3.1` -> `hpc-atos-intel-icpx-2025.3.1`."""
    out = _SLUG_UNSAFE_RE.sub("-", job_name).strip("-.")
    if not out:
        raise CIError(f"leg name {job_name!r} leaves no directory name")
    return out


def _own_entries(resolved: Mapping[str, Any], packages: Sequence[str], repo: str) -> list[dict[str, Any]]:
    """The kind's own published packages, in the shape of `_resolved.deps`."""
    out = []
    for prefix in packages:
        pkg = resolved.get("packages", {}).get(prefix)
        if pkg is None:
            raise CIError(f"the resolved leg {resolved.get('job-name')!r} has no package {prefix!r}")
        out.append(
            {
                "name": prefix,
                "repo": repo,
                "ref": resolved.get("own-ref", ""),
                "sha": resolved["own-sha"],
                "artifact-name": pkg["own-artifact-name"],
                "cached": True,
                "source": "artifact",
                "install-path": pkg["install-path"],
            }
        )
    return out


def plan_legs(
    matrices: Mapping[str, Any], config: Mapping[str, Any], *, repo: str, run_id: str, head_sha: str
) -> list[dict[str, Any]]:
    kind = config["kind"]
    legs = (matrices.get(kind) or {}).get("include")
    if not legs:
        raise CIError(f"the resolved matrices have no legs of {kind!r}")
    planned: list[dict[str, Any]] = []
    for selector in config["legs"]:
        hits = [leg for leg in legs if leg_matches({k: v for k, v in leg.items() if k != "_resolved"}, selector)]
        if len(hits) != 1:
            raise CIError(f"[deploy] selector {selector} matches {len(hits)} resolved legs of {kind!r}, not one")
        leg = hits[0]
        resolved = leg["_resolved"]
        if resolved.get("error"):
            raise CIError(f"leg {resolved.get('job-name')!r} did not resolve: {resolved['error']}")
        site = config.get("site") or leg.get("site")
        if not site:
            raise CIError(f"leg {resolved['job-name']!r} names no site; set [deploy].site")
        deps = [{**d, "cached": True} for d in resolved["deps"]]
        deps += _own_entries(resolved, config.get("packages") or (), repo)
        leg_slug = slug(resolved["job-name"])
        planned.append(
            {
                "job-name": resolved["job-name"],
                "slug": leg_slug,
                "site": site,
                "remote-dir": f"{config['remote-dir'].rstrip('/')}/{repo.split('/')[-1]}/{run_id}/{leg_slug}",
                "deps": deps,
                "record": {
                    "repo": repo,
                    "run-id": run_id,
                    "head-sha": head_sha,
                    "job-name": resolved["job-name"],
                    "artifacts": [
                        {"name": d["name"], "repo": d["repo"], "sha": d["sha"], "artifact-name": d["artifact-name"]}
                        for d in deps
                    ],
                },
            }
        )
    return planned


def missing_artifacts(planned: Sequence[Mapping[str, Any]]) -> list[str]:
    names = sorted({d["artifact-name"] for leg in planned for d in leg["deps"]})
    return [n for n in names if not s3_store.object_exists(n)]


def summary(planned: Sequence[Mapping[str, Any]], *, dry_run: bool) -> str:
    lines = ["## Deploy plan" + (" (dry run)" if dry_run else ""), ""]
    for leg in planned:
        lines += [f"### {leg['job-name']}", "", f"Site `{leg['site']}`, directory `{leg['remote-dir']}`", ""]
        lines += ["| Package | Repo | Commit | Artifact |", "|---|---|---|---|"]
        lines += [f"| {d['name']} | {d['repo']} | `{d['sha'][:8]}` | `{d['artifact-name']}` |" for d in leg["deps"]]
        lines.append("")
    return "\n".join(lines)


def _write_summary(text: str) -> None:
    print(text)
    if path := os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(path, "a") as fh:
            fh.write(text + "\n")


@click.group(help="Plan a deployment of the [deploy] legs to the cluster.")
def main() -> None:
    pass


@main.command("plan", help="One entry per [deploy] leg: the artifacts to fetch and the cluster directory.")
@click.option("--matrices", required=True, help="resolve-deps' `json` output.")
@click.option("--config", "config_json", required=True, help="The [deploy] table as JSON, from the generator.")
@click.option("--repo", required=True, help="owner/name of this repository.")
@click.option("--run-id", "run_id", required=True, help="The CI run whose artifacts are deployed.")
@click.option("--head-sha", "head_sha", required=True, help="The commit that run built.")
@click.option("--check-store/--no-check-store", "check_store", default=False, help="Fail on a missing artifact.")
@click.option("--dry-run", "dry_run", is_flag=True, help="Only label the summary as a dry run.")
def plan(
    matrices: str, config_json: str, repo: str, run_id: str, head_sha: str, check_store: bool, dry_run: bool
) -> None:
    planned = plan_legs(json.loads(matrices), json.loads(config_json), repo=repo, run_id=run_id, head_sha=head_sha)
    _write_summary(summary(planned, dry_run=dry_run))
    if check_store and (missing := missing_artifacts(planned)):
        raise CIError(f"not in the artifact store: {', '.join(missing)}")
    write_outputs({"legs": json.dumps(planned, separators=(",", ":"))})


def check_run(run: Mapping[str, Any], *, repo: str, branch: str = "", sha: str = "") -> list[str]:
    """Why `run` may not be deployed; empty when it may. It must have built `branch`, or the commit `sha`."""
    problems = []
    if run.get("path") != CI_WORKFLOW_PATH:
        problems.append(f"is a run of {run.get('path')!r}, not {CI_WORKFLOW_PATH}")
    if (run.get("repository") or {}).get("full_name") != repo:
        problems.append(f"belongs to {(run.get('repository') or {}).get('full_name')!r}, not {repo}")
    if (run.get("head_repository") or {}).get("full_name", repo) != repo:
        problems.append(f"built a branch of {run['head_repository'].get('full_name')!r}, not of {repo}")
    if branch and run.get("head_branch") != branch:
        problems.append(f"built {run.get('head_branch')!r}, not {branch!r}, the branch this deployment runs on")
    if sha and run.get("head_sha") != sha:
        problems.append(f"built {run.get('head_sha')!r}, not {sha}, the commit of the tag this deployment runs on")
    if run.get("event") not in DEPLOYABLE_EVENTS:
        problems.append(f"was started by {run.get('event')!r}, not one of {', '.join(DEPLOYABLE_EVENTS)}")
    if run.get("conclusion") != "success":
        problems.append(f"concluded {run.get('conclusion')!r}, not success")
    return problems


@main.command("select-run", help="Pick, or check, the green CI run of this branch or tag to deploy.")
@click.option("--repo", required=True, help="owner/name of this repository.")
@click.option("--ref", required=True, help="The branch or tag this deployment was started on.")
@click.option("--ref-type", "ref_type", type=click.Choice(["branch", "tag"]), required=True)
@click.option("--run-id", "run_id", default="", help="Empty: the latest green push, scheduled, or dispatched run.")
def select_run(repo: str, ref: str, ref_type: str, run_id: str) -> None:
    token = select_token()
    # A tag deploys the run that tested its commit, normally the push to the branch it was tagged on.
    sha = resolve_ref_to_sha(repo, f"tags/{ref}", token) if ref_type == "tag" else ""
    branch = "" if sha else ref
    if not run_id:
        query = f"head_sha={sha}" if sha else f"branch={branch}"
        runs = gh_api_rest(f"repos/{repo}/actions/workflows/ci.yml/runs?{query}&status=success&per_page=30", token)
        listed = runs.get("workflow_runs", []) if isinstance(runs, dict) else []
        candidates = [r for r in listed if r.get("event") in DEPLOYABLE_EVENTS]
        if not candidates:
            raise CIError(f"no successful {', '.join(DEPLOYABLE_EVENTS)} CI run of {ref_type} {ref!r} to deploy")
        run_id = str(candidates[0]["id"])
    run = gh_api_rest(f"repos/{repo}/actions/runs/{run_id}", token)
    if not isinstance(run, dict):
        raise CIError(f"cannot read run {run_id} of {repo}")
    if problems := check_run(run, repo=repo, branch=branch, sha=sha):
        raise CIError(f"run {run_id} cannot be deployed: it " + "; it ".join(problems))
    print(f"Deploying CI run {run_id} ({run.get('html_url')}) of {run['head_sha']}.")
    write_outputs({"run-id": run_id, "head-sha": run["head_sha"]})


if __name__ == "__main__":
    main()
