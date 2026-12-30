#!/usr/bin/env python3

# SPDX-FileCopyrightText: 2026 European Centre for Medium-Range Weather Forecasts (ECMWF)
#
# SPDX-License-Identifier: Apache-2.0

"""End each pull request of a coordinated change with the list of all of them, in dependency order.

They are those from `sync/<name>` and any branch below it. Run from pr-sync-branch.yml when one of them
opens, reopens or closes; every listed pull request is rewritten, so one event updates them all. Open and
merged pull requests count, closed ones drop out; with fewer than two the block is removed. A public
repo's pull request names only the repo of a private one, without its URL.
The block sits after the Contributor Declaration, where check_pr_declaration ignores it.
"""

from __future__ import annotations

import json
import re
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final

import click

from ._errors import CIError
from ._github_api import _alias, _gh, gh_api_graphql, select_token
from .default_branch_status import Edges, discover, ordered, rolled_out
from .sync_branch import is_sync_branch, sync_root

BEGIN: Final = "<!-- SYNC-BRANCH_BEGIN -->"
END: Final = "<!-- SYNC-BRANCH_END -->"
HEADING: Final = "Synchronised rollout:"
_PR_FIELDS: Final = "number url body state headRefName headRepository { nameWithOwner }"
_BLOCK_RE: Final = re.compile(rf"\s*{re.escape(BEGIN)}.*?{re.escape(END)}", re.DOTALL)


@dataclass(frozen=True)
class PullRequest:
    repo: str
    number: int
    url: str
    body: str
    public: bool


def query_for(branch: str) -> Callable[[Sequence[str]], str]:
    """The pull requests from `branch` and from the existing branches of its coordinated change."""
    # A JSON string is a valid GraphQL string literal, so the branch name cannot break out of it.
    head, root = json.dumps(branch), json.dumps(sync_root(branch))

    def query(repos: Sequence[str]) -> str:
        parts = []
        for repo in repos:
            owner, name = repo.split("/", 1)
            parts.append(
                f'r_{_alias(repo)}: repository(owner: "{owner}", name: "{name}") {{\n'
                "  isPrivate\n"
                '  manifest: object(expression: "HEAD:.ci/manifest.toml") { ... on Blob { text } }\n'
                "  defaultBranchRef { name }\n"
                f"  pullRequests(headRefName: {head}, states: [OPEN, MERGED], first: 20) {{"
                f" nodes {{ {_PR_FIELDS} }} }}\n"
                # Not refPrefix "refs/heads/sync/": GitHub then answers without pull requests.
                f'  refs(refPrefix: "refs/heads/", query: {root}, first: 100) {{\n'
                f"    nodes {{ associatedPullRequests(states: [OPEN, MERGED], first: 20) {{"
                f" nodes {{ {_PR_FIELDS} }} }} }}\n"
                "  }\n"
                "}"
            )
        return "{\n" + "\n".join(parts) + "\n}"

    return query


def search(root: str, token: str | None) -> list[Mapping[str, Any]]:
    """The pull requests from `root` or below, also from deleted branches; one just opened may be missing."""
    terms = json.dumps(f"org:ecmwf is:pr head:{root} sort:created-desc")
    nodes = f"nodes {{ ... on PullRequest {{ {_PR_FIELDS} }} }}"
    result = gh_api_graphql(f"{{ search(type: ISSUE, query: {terms}, first: 100) {{ {nodes} }} }}", token)
    data = result.get("data") if isinstance(result, dict) else None
    if not isinstance(data, dict) or not data.get("search"):
        raise CIError(f"cannot search the pull requests of {root}")
    return [pr for pr in data["search"]["nodes"] if pr]


def involved(
    root: str,
    nodes: Mapping[str, Mapping[str, Any]],
    edges: Mapping[str, Edges],
    found: Sequence[Mapping[str, Any]] = (),
) -> list[PullRequest]:
    """The open and merged pull requests from `root` or below, no fork's, upstream repos first, each once.

    `found` adds those of `search` to those in `nodes`.
    """
    upstream = {repo: tuple(u for u in edges[repo].upstream if u in nodes) for repo in nodes}
    prs: dict[str, PullRequest] = {}
    for repo in ordered(upstream):
        node = nodes[repo]
        candidates = [
            *node["pullRequests"]["nodes"],
            *(pr for ref in node["refs"]["nodes"] for pr in ref["associatedPullRequests"]["nodes"]),
            *(pr for pr in found if pr["url"].startswith(f"https://github.com/{repo}/pull/")),
        ]
        for pr in sorted(candidates, key=lambda p: p["number"]):
            if (pr.get("headRepository") or {}).get("nameWithOwner") != repo:
                continue
            if pr["state"] == "CLOSED" or not f"{pr['headRefName']}/".startswith(f"{root}/"):
                continue
            prs.setdefault(
                pr["url"], PullRequest(repo, pr["number"], pr["url"], pr["body"] or "", not node["isPrivate"])
            )
    return list(prs.values())


def render_block(entries: Sequence[str]) -> str:
    return "\n".join([BEGIN, HEADING, "", *(f"- {entry}" for entry in entries), END])


def with_block(body: str, entries: Sequence[str]) -> str:
    """`body` ending with the block for `entries`, or without any block for fewer than two."""
    if len(entries) < 2:
        return _BLOCK_RE.sub("", body) if BEGIN in body else body
    return f"{_BLOCK_RE.sub('', body).rstrip()}\n\n{render_block(entries)}"


def updates(prs: Sequence[PullRequest]) -> list[tuple[PullRequest, str]]:
    """The pull requests whose description changes, with the new one."""
    out = []
    for pr in prs:
        entries = [p.url if p.public or not pr.public else f"PR in {p.repo.split('/', 1)[1]} (private)" for p in prs]
        body = with_block(pr.body, entries)
        if body != pr.body:
            out.append((pr, body))
    return out


def _patch_body(pr: PullRequest, body: str, token: str | None) -> bool:
    rc, _, err = _gh(
        ["gh", "api", "-X", "PATCH", f"repos/{pr.repo}/pulls/{pr.number}", "--input", "-", "--silent"],
        token,
        input_text=json.dumps({"body": body}),
    )
    if rc != 0:
        print(f"::error::{pr.url}: could not update the description: {err.strip()}", file=sys.stderr)
    return rc == 0


@click.command()
@click.option("--branch", required=True, help="The head branch of one of the pull requests.")
@click.option("--dry-run", is_flag=True, help="Print the descriptions that would change instead of changing them.")
def main(branch: str, dry_run: bool) -> None:
    """List the pull requests of sync branch BRANCH's coordinated change at the end of each one's description."""
    if not is_sync_branch(branch):
        click.echo(f"{branch!r} is not a sync branch; nothing to list")
        return
    token = select_token()
    try:
        root = sync_root(branch)
        prs = involved(root, *discover(rolled_out(), token, query_for(branch)), search(root, token))
    except CIError as exc:
        raise click.ClickException(str(exc)) from exc
    click.echo(f"{root}: " + (", ".join(p.url for p in prs) or "no pull requests"))
    failed = False
    for pr, body in updates(prs):
        if dry_run:
            click.echo(f"would update {pr.url}:\n{body[-2000:]}\n")
        elif _patch_body(pr, body, token):
            click.echo(f"updated {pr.url}")
        else:
            failed = True
    if failed:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
