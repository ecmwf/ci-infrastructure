# SPDX-FileCopyrightText: 2026 European Centre for Medium-Range Weather Forecasts (ECMWF)
#
# SPDX-License-Identifier: Apache-2.0

"""Pick the upstream release tags a compat leg builds against.

The commit under test stays at its head; every upstream repo in its closure is pinned to a tag.
Each repo gets the highest (or lowest) release that satisfies the intersection of every
`[[deps]].versions` on it, read from the root manifest and from the manifests of the tags
chosen so far, until the choice is stable. An empty intersection is an error, never a step down.
"""

from __future__ import annotations

import sys
import tomllib
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Final, Literal

from packaging.specifiers import SpecifierSet
from packaging.version import InvalidVersion, Version

from ._errors import escape_command_data
from ._github_api import ManifestSchemaError, fetch_manifests_layer, list_tags
from .manifest import DEFAULT_TAG_PATTERN, DepTable, ManifestFile, tag_regex, validate

Strategy = Literal["ref", "highest", "lowest"]
STRATEGIES: Final[tuple[Strategy, ...]] = ("ref", "highest", "lowest")
_MAX_ROUNDS: Final = 10
# Manifests fetched per GraphQL call while looking for the first tag that has one.
_CANDIDATE_BATCH: Final = 10


class VersionError(Exception):
    """No consistent set of releases."""


@dataclass(frozen=True)
class Release:
    tag: str
    version: Version
    sha: str


@dataclass
class Choice:
    """Per upstream repo: the pinned commit, its tag, and why it was chosen."""

    pins: dict[str, str] = field(default_factory=dict)
    tags: dict[str, str] = field(default_factory=dict)
    reasons: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class _Constraint:
    spec: SpecifierSet
    source: str


class _Manifests:
    """Manifests by (repo, ref or SHA), fetched in batches; None where there is none."""

    def __init__(self, token: str | None, path: str) -> None:
        self.token, self.path = token, path
        self.cache: dict[tuple[str, str], ManifestFile | None] = {}

    def load(self, keys: Sequence[tuple[str, str]]) -> None:
        missing = [k for k in dict.fromkeys(keys) if k not in self.cache]
        if not missing:
            return
        for key, (text, _) in fetch_manifests_layer(missing, None, self.token, self.path).items():
            self.cache[key] = _parse(text, key)

    def get(self, repo: str, ref: str) -> ManifestFile | None:
        self.load([(repo, ref)])
        return self.cache[(repo, ref)]


def _parse(text: str | None, key: tuple[str, str]) -> ManifestFile | None:
    if text is None:
        return None
    try:
        return validate(tomllib.loads(text))
    except (ManifestSchemaError, tomllib.TOMLDecodeError) as e:
        raise VersionError(f"cannot read the manifest of {key[0]}@{key[1]}: {e}") from e


def external_deps(m: ManifestFile) -> Iterator[DepTable]:
    """The `[[deps]]` of every package of `m` that live in another repo."""
    for d in [*m.deps, *(d for entry in m.packages.values() for d in entry.deps)]:
        if d.repo is not None:
            yield d


def releases(tags: Sequence[tuple[str, str]], pattern: str) -> list[Release]:
    """The tags that name a version under `pattern`, oldest first."""
    regex = tag_regex(pattern)
    out = []
    for name, sha in tags:
        match = regex.fullmatch(name)
        if match is None:
            continue
        try:
            out.append(Release(name, Version(match["version"]), sha))
        except InvalidVersion:
            continue
    return sorted(out, key=lambda r: (r.version, r.tag))


def choose(
    root: ManifestFile,
    own_repo: str,
    strategy: Strategy,
    token: str | None,
    manifest_path: str = ".ci/manifest.toml",
) -> Choice:
    """The release of every upstream repo in the closure of `root`; raises VersionError on a conflict."""
    if strategy == "ref":
        return Choice()
    manifests = _Manifests(token, manifest_path)
    tags_by_repo: dict[str, list[Release]] = {}
    root_source = f"{own_repo} (the commit under test)"
    chosen: dict[str, Release | None] = {}
    heads: dict[str, str] = {}
    history: list[dict[str, str]] = []
    for _ in range(_MAX_ROUNDS):
        sources = [(root_source, root)]
        manifests.load([(repo, release.sha if release else heads[repo]) for repo, release in chosen.items()])
        for repo, release in chosen.items():
            ref = release.sha if release else heads[repo]
            m = manifests.get(repo, ref)
            if m is not None:
                sources.append((f"{repo} {release.tag}" if release else f"{repo}@{ref}", m))
        constraints, heads = _constraints(sources, own_repo)
        manifests.load([(repo, ref) for repo, ref in heads.items()])
        pick: dict[str, Release | None] = {}
        reasons: dict[str, str] = {}
        for repo in sorted(heads):
            if repo not in tags_by_repo:
                head = manifests.get(repo, heads[repo])
                pattern = head.package.tag_pattern if head is not None else DEFAULT_TAG_PATTERN
                tags_by_repo[repo] = releases(list_tags(repo, token), pattern)
            pick[repo], reasons[repo] = _pick(
                repo, constraints.get(repo, []), tags_by_repo[repo], strategy, manifests, heads[repo]
            )
        history.append({r: (p.tag if p else heads[r]) for r, p in pick.items()})
        if pick == chosen:
            return _result(pick, reasons)
        chosen = pick
    states = "; ".join(", ".join(f"{r} {t}" for r, t in sorted(h.items())) for h in history[-2:])
    raise VersionError(f"the release choice does not settle after {_MAX_ROUNDS} rounds; last states: {states}")


def _constraints(
    sources: Sequence[tuple[str, ManifestFile]], own_repo: str
) -> tuple[dict[str, list[_Constraint]], dict[str, str]]:
    """Per repo: every `versions` on it with its source, and the first declared `ref`."""
    constraints: dict[str, list[_Constraint]] = {}
    heads: dict[str, str] = {}
    for label, m in sources:
        for d in external_deps(m):
            assert d.repo is not None and d.ref is not None
            if d.repo == own_repo:
                continue
            heads.setdefault(d.repo, d.ref)
            if d.versions is not None:
                constraints.setdefault(d.repo, []).append(_Constraint(SpecifierSet(d.versions), label))
    return constraints, heads


def _pick(
    repo: str,
    constraints: Sequence[_Constraint],
    candidates: Sequence[Release],
    strategy: Strategy,
    manifests: _Manifests,
    head: str,
) -> tuple[Release | None, str]:
    spec = SpecifierSet(",".join(str(c.spec) for c in constraints))
    # An unconstrained repo has no lower bound to test: it takes its newest release.
    newest_first = strategy == "highest" or not constraints
    ordered = [r for r in candidates if spec.contains(r.version)]
    if newest_first:
        ordered.reverse()
    for start in range(0, len(ordered), _CANDIDATE_BATCH):
        batch = ordered[start : start + _CANDIDATE_BATCH]
        manifests.load([(repo, r.sha) for r in batch])
        for release in batch:
            if manifests.cache[(repo, release.sha)] is not None:
                if not constraints:
                    return release, "newest release, unconstrained"
                return release, f"{'highest' if newest_first else 'lowest'} in {spec}"
    if not constraints:
        print(
            f"::warning::{escape_command_data(repo)} has no release tag with a manifest; "
            f"it stays at {escape_command_data(head)}.",
            file=sys.stderr,
        )
        return None, f"no release, stays at {head}"
    required = "; ".join(f"{c.source} requires {c.spec}" for c in constraints)
    raise VersionError(f"{repo}: no release with a manifest satisfies every constraint: {required}")


def _result(pick: Mapping[str, Release | None], reasons: Mapping[str, str]) -> Choice:
    out = Choice()
    for repo, release in sorted(pick.items()):
        out.reasons[repo] = reasons[repo]
        if release is not None:
            out.pins[repo] = release.sha
            out.tags[repo] = release.tag
    return out
