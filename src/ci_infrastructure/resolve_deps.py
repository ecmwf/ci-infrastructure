#!/usr/bin/env python3

# SPDX-FileCopyrightText: 2026 European Centre for Medium-Range Weather Forecasts (ECMWF)
#
# SPDX-License-Identifier: Apache-2.0

"""Resolve the transitive dependency tree of every matrix leg in .ci/manifest.toml (schema: `manifest`).

Upstream manifests are fetched with one batched GraphQL query per BFS layer.

Outputs (to $GITHUB_OUTPUT, or stdout)::

    matrix-<name>=<JSON: {"include": [...]}>
        Each leg plus a '_resolved' object:
          _resolved.cmake-prefix-path     semicolon-separated install paths
          _resolved.all-artifact-names    space-separated transitive artifact names
          _resolved.own-*                 own-name, own-artifact-name, own-tar-name, own-sha,
                                          own-ref, own-platform, own-compiler,
                                          own-build-type, own-python, own-option, own-deps-hash
          _resolved.deps                  list of {name, repo, ref, sha, artifact-name,
                                                   source, install-path}
          _resolved.crates                {crate: repo} of the built packages' deps' `crates`
          _resolved.release-tags          {repo: tag} of the upstreams a compat strategy pinned to a release
          _resolved.job-name              job title without its lane prefix, used as
                                          `name: build+test (${{ matrix._resolved['job-name'] }})`
          _resolved.error                 only on a leg one of whose deps is not to be had; its
                                          deps are then one `unresolved` entry, on which fetch-deps fails

    json=<JSON: all blocks keyed by matrix name>
    dispatch-plans=<JSON: the producers to rebuild, for dispatch_producers; [] for none>
"""

from __future__ import annotations

import json
import os
import re
import sys
import time
import tomllib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Final, Literal, NewType

import click
from botocore.exceptions import BotoCoreError, ClientError

from . import failure_reasons, job_names, s3_store, versions
from ._errors import CIError, escape_command_data
from ._github_api import (
    _OPTION_TOKEN_RE,
    EXECUTION_RUNNER,
    CiRun,
    Execution,
    ManifestSchemaError,
    WorkflowRuns,
    compute_deps_hash8,
    compute_platform_slug,
    fetch_manifests_layer,
    is_ancestor,
    lane_suffix,
    latest_ci_run,
    probe_workflow_runs,
    select_token,
    template_version_for_lane,
    write_outputs,
)
from ._github_api import make_artifact_name as _make_artifact_name
from ._github_api import resolve_ref_to_sha as _resolve_ref_to_sha
from .manifest import DepTable, _check_repo
from .manifest import validate as validate_manifest
from .sync_branch import is_sync_branch

_SHA_PIN_RE: Final = re.compile(r"[0-9a-f]{40}")


def _as_option(raw: Any, context: str) -> str:
    """'' if absent; one name maps to one CMake preset."""
    if raw is None or raw == "":
        return ""
    if isinstance(raw, (list, tuple)):
        raise ResolveError(
            f"{context}: 'options' must be a scalar config name, not a list "
            f"({raw!r}); name the combination explicitly (e.g. 'a-b')"
        )
    if not isinstance(raw, str):
        raise ResolveError(f"{context}: 'options' must be a string, got {type(raw).__name__}")
    if not _OPTION_TOKEN_RE.fullmatch(raw):
        raise ResolveError(f"{context}: invalid build option {raw!r}: only [A-Za-z0-9_-] allowed")
    return raw


Repo = NewType("Repo", str)
PackageName = NewType("PackageName", str)  # the [package].prefix
Ref = NewType("Ref", str)
Sha = NewType("Sha", str)
ArtifactName = NewType("ArtifactName", str)


def as_repo(s: str) -> Repo:
    return Repo(_check_repo(s))


def parse_pin(pin: str) -> dict[Repo, Ref]:
    """Whitespace- or comma-separated `owner/repo@<40-hex sha>` -> {repo: sha}; empty -> {}."""
    pins: dict[Repo, Ref] = {}
    for item in pin.replace(",", " ").split():
        repo, sep, sha = item.partition("@")
        if not sep or not _SHA_PIN_RE.fullmatch(sha):
            raise ResolveError(f"--pin must be owner/repo@<40-hex sha>, got {item!r}")
        r = as_repo(repo)
        if pins.get(r, sha) != sha:
            raise ResolveError(f"--pin pins {r} to both {pins[r]} and {sha}")
        pins[r] = Ref(sha)
    return pins


def format_pins(pins: Mapping[Repo, Ref]) -> str:
    return " ".join(f"{r}@{s}" for r, s in sorted(pins.items()))


class ResolveError(Exception):
    """Resolver gave up."""


class LegError(ResolveError):
    """One dep's artifact is not to be had now, though the manifests could produce it: only its leg fails."""

    def __init__(self, package: str, message: str) -> None:
        super().__init__(message)
        self.package = package


@dataclass(frozen=True)
class DepSpec:
    repo: Repo
    package: PackageName
    ref: Ref
    # None: the producer package's own compiler-inputs.
    compiler_inputs: Sequence[str] | None
    build_type_input: str
    platform_input: str
    # Options do not propagate: `option` is a fixed literal, `options_input` names a
    # leg field to read it from; both empty consumes the plain build.
    option: str = ""
    options_input: str | None = None
    # None consumes the upstream's leg without python-version; else the leg field to read it from.
    python_version_input: str | None = None
    # `options` does not propagate, so a `when` on it in a repo with consumers can make both sides disagree.
    when: Mapping[str, frozenset[str]] | None = None
    unless: Mapping[str, frozenset[str]] | None = None
    # A package of the declaring repo, built from the declaring package's commit; `ref` is unused.
    sibling: bool = False
    crates: tuple[str, ...] = ()
    allow_stale: bool = False

    def applies_to(self, leg: Mapping[str, Any], lane: Execution) -> bool:
        """Compared as str; a missing field never matches. `execution` is the lane."""
        ctx = {**leg, "execution": lane}

        def matches(predicate: Mapping[str, frozenset[str]]) -> bool:
            return all(str(ctx.get(field, "")) in accepted for field, accepted in predicate.items())

        return (self.when is None or matches(self.when)) and (self.unless is None or not matches(self.unless))


@dataclass(frozen=True)
class PackageSpec:
    name: str
    prefix: PackageName
    repo: Repo
    compiler_inputs: Sequence[str]


@dataclass(frozen=True)
class PackageInfo:
    """One package a repo publishes, or its meta `[package]`."""

    prefix: PackageName
    compiler_inputs: Sequence[str]
    deps: Sequence[DepSpec]
    meta: bool = False
    add_to_path: Sequence[str] = ()
    set_env: tuple[tuple[str, str], ...] = ()


@dataclass
class Manifest:
    package: PackageSpec
    deps: list[DepSpec] = field(default_factory=list)
    matrix: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    # Every package by prefix: `[package]`, `[packages.*]` and each `artifact-prefix`.
    packages: dict[PackageName, PackageInfo] = field(default_factory=dict)
    # The prefixes each kind publishes; empty for a kind that publishes nothing.
    packages_by_kind: dict[str, tuple[PackageName, ...]] = field(default_factory=dict)
    # The prefixes each kind builds, published or not.
    built_by_kind: dict[str, tuple[PackageName, ...]] = field(default_factory=dict)
    # Picks which of a producer's lane workflows a recovery rebuild fires.
    execution_by_kind: dict[str, Execution] = field(default_factory=dict)

    def external_deps(self) -> list[DepSpec]:
        """The deps of every package that live in another repo."""
        infos = self.packages.values() or [PackageInfo(self.package.prefix, (), self.deps)]
        return [d for info in infos for d in info.deps if not d.sibling]


@dataclass(frozen=True)
class ResolvedDep:
    name: PackageName
    repo: Repo
    ref: Ref
    sha: Sha
    artifact_name: ArtifactName
    cached: bool  # already in the S3 store at resolve time
    # "artifact": in the store, or a producer run in flight will upload it.
    # "triggered rebuild": timing skew; _run dispatches the producer before exiting.
    # "local": built earlier in the same job; never fetched.
    # "stale artifact": built against older upstreams, which replace the current ones beneath it.
    source: Literal["artifact", "triggered rebuild", "local", "stale artifact"]
    install_path: Path
    # The fields artifact_name is built from; the name alone is ambiguous to parse.
    platform: str
    compiler: str | None
    build_type: str
    python_version: str | None
    option: str
    deps_hash: str | None
    # Install-relative dirs the producer asks its consumers to put on PATH, and variables to set.
    add_to_path: Sequence[str] = ()
    set_env: tuple[tuple[str, str], ...] = ()

    def to_json(self) -> dict[str, str | bool | list[str] | dict[str, str] | None]:
        return {
            "name": self.name,
            "repo": self.repo,
            "ref": self.ref,
            "sha": self.sha,
            "artifact-name": self.artifact_name,
            "cached": self.cached,
            "source": self.source,
            "install-path": str(self.install_path),
            "platform": self.platform,
            "compiler": self.compiler or "",
            "build-type": self.build_type,
            "python-version": self.python_version or "",
            "option": self.option,
            "deps-hash": self.deps_hash or "",
            "add-to-path": list(self.add_to_path),
            "set-env": dict(self.set_env),
        }

    @classmethod
    def from_json(cls, d: Mapping[str, Any], source: Literal["artifact", "stale artifact"]) -> ResolvedDep:
        """A stored dep, as `to_json` wrote it; it is in the store."""
        return cls(
            name=PackageName(d["name"]),
            repo=Repo(d["repo"]),
            ref=Ref(d["ref"]),
            sha=Sha(d["sha"]),
            artifact_name=ArtifactName(d["artifact-name"]),
            cached=True,
            source=source,
            install_path=_install_base() / d["name"],
            platform=d["platform"],
            compiler=d["compiler"] or None,
            build_type=d["build-type"],
            python_version=d["python-version"] or None,
            option=d["option"],
            deps_hash=d["deps-hash"] or None,
            add_to_path=tuple(d["add-to-path"]),
            # Absent from deps stored before set-env existed.
            set_env=tuple((d.get("set-env") or {}).items()),
        )


@dataclass(frozen=True)
class ResolvedOwn:
    artifact_name: ArtifactName
    platform: str
    compiler: str | None
    build_type: str
    python_version: str | None
    option: str
    deps_hash: str | None
    direct_artifact_names: tuple[ArtifactName, ...] = ()


@dataclass(frozen=True)
class DispatchPlan:
    """A producer whose cross-repo-trigger{,-hpc-atos}.yml must fire before fetch_deps runs.

    `lane` is the consumer kind's lane; orchestrators only wire a lane to the same lane.
    With `rerun_id`, that run of the commit's own CI is re-run instead: it builds exactly `sha`.
    """

    repo: Repo
    ref: Ref
    sha: Sha
    lane: Execution
    rerun_id: int | None = None


def _to_dep_specs(t: DepTable, own_repo: str, allow_stale: bool = False) -> list[DepSpec]:
    """One spec per package of a list-valued `package`; `allow_stale` is the manifest's default."""
    return [_to_dep_spec(t, p, own_repo, allow_stale) for p in t.packages]


def _to_dep_spec(t: DepTable, package: str, own_repo: str, allow_stale: bool = False) -> DepSpec:
    return DepSpec(
        repo=Repo(t.repo or own_repo),
        package=PackageName(package),
        ref=Ref(t.ref or ""),
        compiler_inputs=None if t.compiler_inputs is None else list(t.compiler_inputs),
        build_type_input=t.build_type_input,
        platform_input=t.platform_input,
        option=t.options,
        options_input=t.options_input,
        python_version_input=t.python_version_input,
        when=None if t.when is None else {k: frozenset(v) for k, v in t.when.items()},
        unless=None if t.unless is None else {k: frozenset(v) for k, v in t.unless.items()},
        sibling=t.repo is None,
        crates=t.crates,
        allow_stale=allow_stale if t.allow_stale is None else t.allow_stale,
    )


def parse_manifest(text: str, default_repo: str | None = None) -> Manifest:
    try:
        raw = validate_manifest(tomllib.loads(text))
    except ManifestSchemaError as e:
        raise ValueError(str(e)) from e
    repo = raw.package.repo or default_repo
    if not repo:
        raise ValueError("manifest [package] must define 'repo' (or pass --self-repo)")

    matrix: dict[str, list[dict[str, Any]]] = {}
    for kind in raw.matrix:
        matrix[kind] = list(raw.legs(kind))
        if any(not isinstance(leg.get("ctest-args", ""), str) for leg in matrix[kind]):
            raise ValueError(f"[matrix.{kind}] ctest-args must be a string")

    stale = raw.package.allow_stale_deps
    own_deps = [s for d in raw.deps for s in _to_dep_specs(d, repo, stale)]
    own = PackageInfo(
        prefix=PackageName(raw.package.prefix),
        compiler_inputs=list(raw.package.compiler_inputs),
        deps=own_deps,
        meta=raw.package.meta,
        add_to_path=raw.package.add_to_path,
        set_env=tuple(raw.package.set_env.items()),
    )
    packages = {own.prefix: own}
    for prefix, entry in raw.packages.items():
        packages[PackageName(prefix)] = PackageInfo(
            prefix=PackageName(prefix),
            compiler_inputs=list(entry.compiler_inputs),
            deps=[s for d in entry.deps for s in _to_dep_specs(d, repo, bool(entry.allow_stale_deps))],
            add_to_path=entry.add_to_path,
            set_env=tuple(entry.set_env.items()),
        )
    # An artifact-prefix is [package] under another name: same compilers, same deps.
    for body in raw.matrix.values():
        if body.artifact_prefix is not None and body.artifact_prefix not in packages:
            packages[PackageName(body.artifact_prefix)] = replace(own, prefix=PackageName(body.artifact_prefix))

    return Manifest(
        package=PackageSpec(
            name=raw.package.name,
            prefix=PackageName(raw.package.prefix),
            repo=as_repo(repo),
            compiler_inputs=list(raw.package.compiler_inputs),
        ),
        deps=own_deps,
        matrix=matrix,
        packages=packages,
        packages_by_kind={k: tuple(PackageName(p) for p in raw.published_by(k)) for k in raw.matrix},
        built_by_kind={k: tuple(PackageName(p) for p in raw.built_by(k)) for k in raw.matrix},
        execution_by_kind={k: b.execution for k, b in raw.matrix.items()},
    )


def resolve_ref_to_sha(repo: Repo, ref: Ref, token: str | None) -> Sha:
    return Sha(_resolve_ref_to_sha(repo, ref, token))


def _resolve_own_sha(own_repo: str, current_branch: str, token: str | None) -> Sha:
    """Never GITHUB_SHA: a PR merge commit no consumer can resolve."""
    if not current_branch:
        raise ResolveError("Cannot determine own artifact SHA: --current-branch is required")
    return resolve_ref_to_sha(Repo(own_repo), Ref(current_branch), token)


@dataclass(frozen=True)
class Variant:
    """The segments of an artifact name besides prefix, SHA and deps-hash."""

    lane: Execution
    platform: str
    compiler: str | None
    build_type: str
    python_version: str | None
    option: str

    def __str__(self) -> str:
        parts = [self.platform, self.compiler, f"py{self.python_version}" if self.python_version else None]
        parts += [self.build_type, f"opts.{self.option}" if self.option else None]
        return f"{'-'.join(p for p in parts if p)} ({self.lane})"


def producer_variants(producer_manifest: Manifest, package: str) -> list[Variant] | None:
    """What the producer's own legs name `package`; None if it declares no matrix to tell."""
    if not producer_manifest.matrix:
        return None
    return [v for v, _ in _publishing_legs(producer_manifest, package)]


def _publishing_legs(producer_manifest: Manifest, package: str) -> list[tuple[Variant, Mapping[str, Any]]]:
    """Each leg that publishes `package`, with the variant it names."""
    info = producer_manifest.packages.get(PackageName(package))
    compiler_inputs = info.compiler_inputs if info is not None else producer_manifest.package.compiler_inputs
    kinds = [k for k, pkgs in producer_manifest.packages_by_kind.items() if package in pkgs]
    out: list[tuple[Variant, Mapping[str, Any]]] = []
    for kind, legs in producer_manifest.matrix.items():
        if kinds and kind not in kinds:
            continue
        for leg in legs:
            try:
                variant = Variant(
                    lane=producer_manifest.execution_by_kind.get(kind, EXECUTION_RUNNER),
                    platform=compute_platform_slug(str(leg.get("platform", ""))),
                    compiler=_join_compilers(compiler_inputs, leg, context=f"[matrix.{kind}]"),
                    build_type=str(leg.get("build-type", "Release")),
                    python_version=str(leg.get("python-version", "")).strip() or None,
                    option=_as_option(leg.get("options"), context=f"[matrix.{kind}]"),
                )
            except (ResolveError, ValueError):
                continue  # a leg the producer's own resolve rejects publishes nothing
            out.append((variant, leg))
    return out


def _fields_read_by(specs: Sequence[DepSpec], compiler_inputs: Sequence[str]) -> set[str]:
    """The leg fields that decide which deps apply and what each resolves to."""
    fields = set(compiler_inputs)
    for s in specs:
        fields |= set(s.when or {}) | set(s.unless or {}) | set(s.compiler_inputs or ())
        fields |= {s.build_type_input, s.platform_input}
        fields |= {s.options_input} if s.options_input else set()
        fields |= {s.python_version_input} if s.python_version_input else set()
    return fields - {"execution"}


def producer_leg(
    producer_manifest: Manifest, package: str, variant: Variant, specs: Sequence[DepSpec]
) -> Mapping[str, Any] | None:
    """The producer's own leg that publishes `variant` of `package`; None if none does.

    Legs that publish the same variant must agree on every field `specs` read, or the
    artifact name would depend on which of them ran.
    """
    legs = [leg for v, leg in _publishing_legs(producer_manifest, package) if v == variant]
    if not legs:
        return None
    info = producer_manifest.packages.get(PackageName(package))
    compiler_inputs = info.compiler_inputs if info is not None else producer_manifest.package.compiler_inputs
    fields = sorted(_fields_read_by(specs, compiler_inputs))
    differing = [f for f in fields if len({str(leg.get(f, "")) for leg in legs}) > 1]  # unset reads as ""
    if differing:
        raise ResolveError(
            f"{producer_manifest.package.repo} has {len(legs)} legs publishing {package} as {variant}, "
            f"which differ in {differing}, fields its deps read; the artifact name would depend on "
            "which leg ran. Make them differ in the name too (e.g. options), or drop one."
        )
    return legs[0]


def is_normal_ref(
    spec: DepSpec,
    ref: Ref,
    sync_branch: Ref | None,
    sync_exists_by_repo: Mapping[Repo, bool],
) -> bool:
    """Declared ref or a valid sync/ or feature/ override; only then is auto-dispatch allowed."""
    if sync_branch and sync_exists_by_repo.get(spec.repo, False):
        return ref == sync_branch
    return ref == spec.ref


def plan_record(plan: DispatchPlan, *, from_sha: str, branch: str, pin: str) -> dict[str, object]:
    """What dispatch_producers needs to start `plan`'s rebuild; it checks every field again."""
    record: dict[str, object] = {
        "repo": plan.repo,
        "ref": plan.ref,
        "sha": plan.sha,
        "lane": plan.lane,
        "from-sha": from_sha,
        "branch": branch,
        "pin": pin,
    }
    if plan.rerun_id is not None:
        record["rerun-id"] = plan.rerun_id
    return record


def make_artifact_name(
    prefix: PackageName,
    sha: Sha,
    deps_hash8: str | None,
    platform_slug: str,
    compiler: str | None,
    build_type: str,
    python_version: str | None,
    option: str = "",
    *,
    template_version: int = 0,
) -> ArtifactName:
    return ArtifactName(
        _make_artifact_name(
            prefix,
            sha,
            deps_hash8,
            platform_slug,
            compiler,
            build_type,
            python_version,
            option,
            template_version=template_version,
        )
    )


def _install_base() -> Path:
    """Literal `$RUNNER_TEMP/install`, expanded by the consuming job: it may run on another runner."""
    return Path("$RUNNER_TEMP") / "install"


def _with_producer_compilers(
    leg: Mapping[str, Any], compiler_inputs: Sequence[str], producer_inputs: Sequence[str] | None
) -> Mapping[str, Any]:
    """`leg` with each unset compiler input taken from the producer's field in the same sorted position."""
    if producer_inputs is None or len(producer_inputs) != len(compiler_inputs):
        return leg
    pairs = zip(sorted(compiler_inputs), sorted(producer_inputs), strict=True)
    return {**{field: leg[own] for field, own in pairs if field not in leg and own in leg}, **leg}


def _join_compilers(
    compiler_inputs: Sequence[str],
    matrix_entry: Mapping[str, Any],
    context: str,
) -> str | None:
    """In alphabetical field-name order."""
    if not compiler_inputs:
        return None
    parts: list[str] = []
    for field_name in sorted(compiler_inputs):
        if field_name not in matrix_entry:
            raise ResolveError(
                f"{context}: compiler-inputs references matrix field "
                f"'{field_name}', which is not set on this matrix entry. "
                f"Available fields: {sorted(matrix_entry)}"
            )
        value = matrix_entry[field_name]
        if not value:
            raise ResolveError(
                f"{context}: matrix field '{field_name}' is empty: {matrix_entry!r}. "
                "Set a compiler binary like 'clang++-18' or 'gfortran-14'."
            )
        parts.append(str(value))
    return "-".join(parts)


def _classify_orphan_pin(
    *,
    spec: DepSpec,
    ref: Ref,
    sha: Sha,
    artifact_name: ArtifactName,
    manifest_cache: Mapping[tuple[Repo, Ref], Manifest],
    sync_branch: Ref | None,
    sync_exists_by_repo: Mapping[Repo, bool],
    can_dispatch: bool,
    lane: Execution,
    dispatch_plans: dict[tuple[Repo, Ref, Execution], DispatchPlan],
    pins: Mapping[Repo, Ref] | None = None,
    ci_run: CiRun | None = None,
    release_tags: Mapping[Repo, str] | None = None,
) -> Literal["triggered rebuild"]:
    """Artifact missing, no producer CI in flight: raise, or record a DispatchPlan.

    A pinned or divergent commit is rebuilt by re-running its own CI, never a fork's.
    A release a compat leg chose is rebuilt by dispatching at its tag: its own CI built it against other upstreams.
    """
    key = (spec.repo, ref, lane)
    producer_manifest = manifest_cache.get((spec.repo, ref))
    tag = (release_tags or {}).get(spec.repo)
    if tag is not None:
        if not can_dispatch:
            raise LegError(
                spec.package,
                f"dep '{spec.package}' at release {tag} of {spec.repo} has no artifact '{artifact_name}' "
                "and no CI is in flight for it. Set rebuild-missing to rebuild it at the tag.",
            )
        _check_lane(spec, ref, artifact_name, lane, producer_manifest)
        dispatch_plans.setdefault(key, DispatchPlan(repo=spec.repo, ref=Ref(tag), sha=sha, lane=lane))
        return "triggered rebuild"
    rerun_id = ci_run.id if can_dispatch and ci_run is not None and ci_run.head_repo == spec.repo else None
    pinned = bool(pins and spec.repo in pins)
    if (pinned or not is_normal_ref(spec, ref, sync_branch, sync_exists_by_repo)) and rerun_id is not None:
        dispatch_plans.setdefault(key, DispatchPlan(spec.repo, ref, sha, lane, rerun_id=rerun_id))
        return "triggered rebuild"

    if pinned:
        raise LegError(
            spec.package,
            f"dep '{spec.package}' is pinned to {spec.repo}@{sha[:8]}, but "
            f"no artifact named '{artifact_name}' exists and no CI is in flight for it: "
            "that commit's CI did not publish this leg.",
        )

    if not is_normal_ref(spec, ref, sync_branch, sync_exists_by_repo):
        raise LegError(
            spec.package,
            f"dep '{spec.package}' from {spec.repo}@{ref} is pinned to a non-default ref but "
            f"no artifact named '{artifact_name}' exists in the producer's store and no CI is "
            "in flight for that commit. Refusing to auto-rebuild on a divergent ref — fix the pin "
            f"in the consumer manifest (declared ref was {spec.ref!r}), or trigger the producer "
            "CI manually for that ref.",
        )

    if not can_dispatch:
        raise LegError(
            spec.package,
            f"dep '{spec.package}' from {spec.repo}@{ref} resolved to {sha}, "
            f"but no artifact named '{artifact_name}' is in the producer's store "
            "and no producer CI is in flight for that commit. The pin is orphaned. "
            "Set rebuild-missing on actions/resolve-deps, and run actions/dispatch-producers "
            "on its dispatch-plans, to rebuild it.",
        )

    _check_lane(spec, ref, artifact_name, lane, producer_manifest)
    # Keyed by lane too: a producer needed by both lanes needs two dispatches.
    dispatch_plans.setdefault(key, DispatchPlan(repo=spec.repo, ref=ref, sha=sha, lane=lane))
    return "triggered rebuild"


def _check_lane(
    spec: DepSpec, ref: Ref, artifact_name: ArtifactName, lane: Execution, producer_manifest: Manifest | None
) -> None:
    """The producer has a cross-repo-trigger workflow for `lane`, which a rebuild dispatches."""
    if producer_manifest is None:
        return
    publishing = [k for k, pkgs in producer_manifest.packages_by_kind.items() if spec.package in pkgs]
    lanes = {producer_manifest.execution_by_kind[k] for k in publishing or producer_manifest.execution_by_kind}
    if lane not in lanes:
        raise ResolveError(
            f"dep '{spec.package}' from {spec.repo}@{ref} is missing its {lane} artifact "
            f"'{artifact_name}', but the producer's manifest declares no [matrix.<kind>] with "
            f"execution = '{lane}', so it has no cross-repo-trigger{lane_suffix(lane)}.yml to rebuild "
            "it. Add the lane to the producer, or drop the dep from this consumer's "
            f"{lane} kinds."
        )


_PULL_REQUEST_EVENTS: Final = frozenset({"pull_request", "pull_request_target"})
# A stale fallback reads at most this many sidecars per dep, newest first.
_STALE_CANDIDATES: Final = 5


def _sidecar_payload(
    artifact_name: ArtifactName, direct: Sequence[ArtifactName], deps: Sequence[ResolvedDep]
) -> dict[str, Any]:
    """What `artifact_name` was built against: its direct deps and their whole tree, leaves first."""
    entries = [{k: v for k, v in d.to_json().items() if k not in ("cached", "source", "install-path")} for d in deps]
    return {"artifact-name": artifact_name, "direct": list(direct), "deps": entries}


@dataclass(frozen=True)
class _DepTree:
    """A leg's deps as resolved against the current upstreams, with the edges between them."""

    nodes: Mapping[PackageName, ResolvedDep]
    direct_of: Mapping[PackageName, Sequence[ArtifactName]]

    def package_of(self, artifact_name: ArtifactName) -> PackageName | None:
        return next((n for n, d in self.nodes.items() if d.artifact_name == artifact_name), None)

    def below(self, root: PackageName) -> set[PackageName]:
        out: set[PackageName] = set()
        stack = [root]
        while stack:
            for artifact_name in self.direct_of.get(stack.pop(), ()):
                p = self.package_of(artifact_name)
                if p is not None and p not in out:
                    out.add(p)
                    stack.append(p)
        return out

    def sidecar(self, name: PackageName) -> tuple[ArtifactName, str, dict[str, Any]]:
        node = self.nodes[name]
        below = self.below(name)
        deps = [d for n, d in self.nodes.items() if n in below]
        payload = _sidecar_payload(node.artifact_name, self.direct_of[name], deps)
        return node.artifact_name, f"{name}-{node.sha}-", payload


@dataclass
class StaleFallback:
    """One resolve's `allow-stale` fallbacks: the notices they leave, and which commits are older than which."""

    token: str | None
    notes: set[str] = field(default_factory=set)
    ancestry: dict[tuple[Repo, Sha, Sha], bool] = field(default_factory=dict)

    def is_older(self, repo: Repo, older: Sha, head: Sha) -> bool:
        key = (repo, older, head)
        if key not in self.ancestry:
            self.ancestry[key] = is_ancestor(repo, older, head, self.token)
        return self.ancestry[key]


def _stale_fallback(
    dep: ResolvedDep,
    current: Mapping[PackageName, ResolvedDep],
    tree: _DepTree,
    replaced: set[PackageName],
    keep: set[PackageName],
    index: s3_store.ArtifactIndex,
    lane: Execution,
    stale: StaleFallback,
    pending: frozenset[PackageName] = frozenset(),
) -> tuple[dict[PackageName, ResolvedDep], set[PackageName]] | None:
    """`current` with `dep` and its tree swapped for a stored build of `dep`'s commit against older upstreams.

    The stored tree must hold the same packages, at commits in the history of the current ones and still in
    the store, leave `keep` alone and agree with every package outside it but `pending`; else None.
    """
    below = tree.below(dep.name)
    prefix = f"{dep.name}-{dep.sha}-"
    variant = make_artifact_name(
        prefix=dep.name,
        sha=dep.sha,
        deps_hash8=None,
        platform_slug=dep.platform,
        compiler=dep.compiler,
        build_type=dep.build_type,
        python_version=dep.python_version,
        option=dep.option,
        template_version=template_version_for_lane(lane),
    )[len(prefix) - 1 :]
    # The listing holds every leg's builds of this commit; the cap applies to this leg's.
    own_leg = [n for n in index.with_sidecar(prefix) if n[len(prefix) + 8 :] == variant]
    for candidate in own_leg[:_STALE_CANDIDATES]:
        name = ArtifactName(candidate)
        if name == dep.artifact_name:
            continue
        try:
            sidecar = index.read_sidecar(name)
            direct = [ArtifactName(n) for n in sidecar["direct"]]
            stored = {d.name: d for d in (ResolvedDep.from_json(e, "stale artifact") for e in sidecar["deps"])}
        except (ClientError, ValueError, KeyError, TypeError) as e:
            print(f"::warning::Unreadable dep tree of {name}, not used: {escape_command_data(str(e))}")
            continue
        deps_hash = compute_deps_hash8(direct)
        same_variant = name == make_artifact_name(
            prefix=dep.name,
            sha=dep.sha,
            deps_hash8=deps_hash,
            platform_slug=dep.platform,
            compiler=dep.compiler,
            build_type=dep.build_type,
            python_version=dep.python_version,
            option=dep.option,
            template_version=template_version_for_lane(lane),
        )
        if not same_variant or set(stored) != below or any(d.repo != tree.nodes[n].repo for n, d in stored.items()):
            continue
        swapped = {n: d for n, d in stored.items() if d.artifact_name != tree.nodes[n].artifact_name}
        if keep & set(swapped):
            continue
        if any(n in replaced and current[n].artifact_name != d.artifact_name for n, d in stored.items()):
            continue
        if not all(index.exists(d.artifact_name, prefix=f"{n}-{d.sha}-") for n, d in swapped.items()):
            continue
        if not all(stale.is_older(d.repo, d.sha, tree.nodes[n].sha) for n, d in swapped.items()):
            continue
        trial = {
            **current,
            **swapped,
            dep.name: replace(
                dep,
                artifact_name=name,
                deps_hash=deps_hash,
                cached=index.exists(name, prefix=prefix),
                source="stale artifact",
            ),
        }
        subtree = below | {dep.name}
        outside = [n for n in trial if n not in replaced | subtree | pending]
        if all(
            trial[p].artifact_name == a
            for n in outside
            for a in tree.direct_of.get(n, ())
            if (p := tree.package_of(a)) is not None
        ):
            return trial, subtree
    return None


def _consistent(final: Mapping[PackageName, ResolvedDep], tree: _DepTree, replaced: set[PackageName]) -> bool:
    """Every package not swapped still finds the builds it was resolved against."""
    return all(
        final[p].artifact_name == a
        for n in final
        if n not in replaced
        for a in tree.direct_of.get(n, ())
        if (p := tree.package_of(a)) is not None
    )


def _stale_note(
    dep: ResolvedDep,
    final: Mapping[PackageName, ResolvedDep],
    current: Mapping[PackageName, ResolvedDep],
    subtree: set[PackageName],
) -> str:
    older = [
        f"{final[n].repo}@{final[n].sha[:8]} ({current[n].ref} is at {current[n].sha[:8]})"
        for n in sorted(subtree)
        if final[n].sha != current[n].sha
    ]
    return (
        f"dep '{dep.name}' ({dep.repo}@{dep.sha[:8]}) is an artifact built against "
        f"{', '.join(older) if older else 'older builds of its upstreams'}; "
        "the default branch rebuilds it against the current ones after merge."
    )


def resolve_leg(
    own: PackageSpec,
    own_deps: Sequence[DepSpec],
    own_sha: Sha,
    matrix_entry: Mapping[str, Any],
    manifest_cache: Mapping[tuple[Repo, Ref], Manifest],
    sync_branch: Ref | None,
    sync_exists_by_repo: Mapping[Repo, bool],
    sha_cache: dict[tuple[Repo, Ref], Sha],
    artifact_index: s3_store.ArtifactIndex,
    run_state_cache: dict[tuple[Repo, Sha, Execution], WorkflowRuns],
    token: str | None,
    can_dispatch: bool,
    lane: Execution,
    dispatch_plans: dict[tuple[Repo, Ref, Execution], DispatchPlan],
    own_prefix_override: str | None = None,
    pins: Mapping[Repo, Ref] | None = None,
    own_ref: Ref = Ref(""),
    own_compiler_inputs: Sequence[str] | None = None,
    local: Mapping[PackageName, ResolvedDep] | None = None,
    published_in_run: frozenset[PackageName] = frozenset(),
    stale: StaleFallback | None = None,
    expected_in_run: frozenset[str] = frozenset(),
    release_tags: Mapping[Repo, str] | None = None,
) -> tuple[list[ResolvedDep], ResolvedOwn]:
    """Transitive deps (leaves first) and the OWN artifact of one matrix entry.

    `own_ref` is the commit's ref, for deps on packages of the own repo (siblings);
    `local` are siblings built earlier in the same job, `published_in_run` those another job of this run uploads.
    `expected_in_run` are artifacts of other repos that an earlier job of this run uploads.
    With `stale`, a missing `allow-stale` dep falls back to `_stale_fallback`.
    """
    local = local or {}
    pins = pins or {}
    release_tags = release_tags or {}
    # Rebuilds a stale fallback makes unnecessary are not dispatched.
    plans: dict[tuple[Repo, Ref, Execution], DispatchPlan] = {} if stale else dispatch_plans
    plan_key_of: dict[PackageName, tuple[Repo, Ref, Execution]] = {}
    direct_of: dict[PackageName, list[ArtifactName]] = {}
    visited: dict[PackageName, ResolvedDep] = {}
    expanded: dict[PackageName, list[ResolvedDep]] = {}
    requests: dict[PackageName, tuple[str, dict[str, Any]]] = {}
    order: list[PackageName] = []

    def visit(spec: DepSpec, parent_ctx: Mapping[str, Any], declared_by: str, parent_ref: Ref) -> list[ResolvedDep]:
        """The artifact `spec` names, or the members of a meta package."""
        if spec.sibling and parent_ref == own_ref and spec.package in local:
            visited[spec.package] = local[spec.package]
            expanded[spec.package] = [local[spec.package]]
            if spec.package not in order:
                order.append(spec.package)
            return expanded[spec.package]
        if spec.sibling:
            ref = parent_ref
        elif spec.repo in pins:
            ref = pins[spec.repo]
        elif sync_branch and sync_exists_by_repo.get(spec.repo, False):
            ref = sync_branch
        else:
            ref = spec.ref
        producer = manifest_cache.get((spec.repo, ref))
        info = producer.packages.get(spec.package) if producer is not None else None

        compiler_inputs = spec.compiler_inputs
        if compiler_inputs is None and info is not None:
            compiler_inputs = info.compiler_inputs
        if compiler_inputs is None:
            raise ResolveError(
                f"dep '{spec.package}' (declared by '{declared_by}') takes its compiler-inputs from its producer, "
                f"but {spec.repo}@{ref} declares no package '{spec.package}'"
            )
        compiler = _join_compilers(
            compiler_inputs,
            _with_producer_compilers(parent_ctx, compiler_inputs, info.compiler_inputs if info else None),
            context=f"dep '{spec.package}'",
        )

        build_type = str(parent_ctx.get(spec.build_type_input, "Release"))
        platform = str(parent_ctx.get(spec.platform_input, parent_ctx.get("platform", "")))
        platform_slug = compute_platform_slug(platform)

        if spec.option:
            dep_option = spec.option
        elif spec.options_input is not None:
            dep_option = _as_option(parent_ctx.get(spec.options_input), context=f"dep '{spec.package}'")
        else:
            dep_option = ""
        dep_python = (
            str(parent_ctx.get(spec.python_version_input, "")).strip() or None if spec.python_version_input else None
        )

        # The ref, not its SHA: two lookups of one branch may see different commits.
        request = {
            "repo": spec.repo,
            "ref": ref,
            "compiler": compiler,
            "build-type": build_type,
            "platform": platform_slug,
            "option": dep_option,
            "python-version": dep_python or "",
        }
        if spec.package in requests:
            first_by, first = requests[spec.package]
            differs = {k: (first[k], v) for k, v in request.items() if first[k] != v}
            if differs:
                detail = ", ".join(f"{k} {a!r} vs {b!r}" for k, (a, b) in differs.items())
                raise ResolveError(
                    f"dep '{spec.package}' is declared differently by '{first_by}' and '{declared_by}' "
                    f"({detail}). Declarations of the same package must agree."
                )
            return expanded[spec.package]
        requests[spec.package] = (declared_by, request)

        if info is not None and info.meta:
            ignored = [
                name
                for name, is_set in (
                    ("options", bool(spec.option)),
                    ("options-input", spec.options_input is not None),
                    ("python-version-input", spec.python_version_input is not None),
                    ("build-type-input", spec.build_type_input != "build-type"),
                    ("platform-input", spec.platform_input != "platform"),
                )
                if is_set
            ]
            if ignored:
                raise ResolveError(
                    f"dep '{spec.package}' (declared by '{declared_by}') is a meta package of {spec.repo}: "
                    f"it has no artifact, and its members resolve against this leg, so {', '.join(ignored)} "
                    "would be ignored. Declare the member packages that need them instead."
                )
            members: list[ResolvedDep] = []
            for member in info.deps:
                if member.applies_to(parent_ctx, lane):
                    members += visit(member, parent_ctx, declared_by=spec.package, parent_ref=ref)
            expanded[spec.package] = _unique(members)
            return expanded[spec.package]

        # The leg the upstream's own CI built this variant on: sub-deps resolve and filter
        # by `when` against it, so deps-hash8 reproduces the published name.
        sub_specs = info.deps if info is not None else (producer.deps if producer is not None else [])
        requested = Variant(lane, platform_slug, compiler, build_type, dep_python, dep_option)
        variants = producer_variants(producer, spec.package) if producer is not None else None
        if variants is None:
            # No matrix to tell (no manifest upstream): the requested variant over this leg stands in.
            dep_ctx = {**parent_ctx, "build-type": build_type, "platform": platform, "options": dep_option}
            if dep_python:
                dep_ctx["python-version"] = dep_python
        else:
            assert producer is not None
            own_leg = producer_leg(producer, spec.package, requested, sub_specs)
            if own_leg is None:
                published = "".join(f"\n  {v}" for v in variants) or " none"
                raise ResolveError(
                    f"dep '{spec.package}' (declared by '{declared_by}') from {spec.repo}@{ref} is requested as "
                    f"{requested}, which no leg of the producer's manifest publishes, so it can never be built. "
                    f"The producer publishes:{published}\n"
                    "Add the leg to the producer, or change what this consumer requests."
                )
            dep_ctx = dict(own_leg)

        sub_deps: list[ResolvedDep] = []
        for sub_spec in sub_specs:
            if sub_spec.applies_to(dep_ctx, lane):
                sub_deps += visit(sub_spec, dep_ctx, declared_by=spec.package, parent_ref=ref)

        sha_key = (spec.repo, ref)
        if sha_key not in sha_cache:
            sha_cache[sha_key] = Sha(ref) if spec.repo in pins else resolve_ref_to_sha(spec.repo, ref, token)
        sha = sha_cache[sha_key]

        deps_hash8 = compute_deps_hash8([d.artifact_name for d in _unique(sub_deps)])

        artifact_name = make_artifact_name(
            prefix=spec.package,
            sha=sha,
            deps_hash8=deps_hash8,
            platform_slug=platform_slug,
            compiler=compiler,
            build_type=build_type,
            python_version=dep_python,
            option=dep_option,
            template_version=template_version_for_lane(lane),
        )

        cached = artifact_index.exists(artifact_name, prefix=f"{spec.package}-{sha}-")

        if cached:
            source: Literal["artifact", "triggered rebuild"] = "artifact"
        elif spec.sibling and ref == own_ref and spec.package in published_in_run:
            # Another job of this run uploads it; a fork's run carries the base branch's commit, so no probe finds it.
            source = "artifact"  # fetch_deps polls for the upload
        elif artifact_name in expected_in_run:
            source = "artifact"
        else:
            run_key = (spec.repo, sha, lane)
            if run_key not in run_state_cache:
                run_state_cache[run_key] = probe_workflow_runs(spec.repo, sha, token, lane=lane)
            run = run_state_cache[run_key]
            elsewhere = (
                bool(run.run_ids)
                and can_dispatch
                and (
                    spec.repo in release_tags
                    or (spec.repo not in pins and is_normal_ref(spec, ref, sync_branch, sync_exists_by_repo))
                )
                and s3_store.builds_other_variants(
                    artifact_name, run.run_ids, artifact_index.run_markers(f"{spec.package}-{sha}-")
                )
            )
            if elsewhere:
                print(
                    f"::notice::{spec.repo}@{sha[:8]} is building, but against other upstream commits than "
                    f"'{artifact_name}' needs, so it will not publish it: a rebuild is planned. Run: {run.url}"
                )
            if run.in_flight and not elsewhere:
                source = "artifact"
            else:
                ci_run = latest_ci_run(spec.repo, sha, token)
                if ci_run is not None and ci_run.conclusion == "failure":
                    raise LegError(
                        spec.package,
                        f"dep '{spec.package}' from {spec.repo}@{sha[:8]} has no artifact '{artifact_name}', "
                        f"and that commit's CI was red, so it is not rebuilt: {ci_run.url}"
                        + failure_reasons.explain(ci_run.url, token),
                    )
                source = _classify_orphan_pin(
                    spec=spec,
                    ref=ref,
                    sha=sha,
                    artifact_name=artifact_name,
                    manifest_cache=manifest_cache,
                    sync_branch=sync_branch,
                    sync_exists_by_repo=sync_exists_by_repo,
                    can_dispatch=can_dispatch,
                    lane=lane,
                    dispatch_plans=plans,
                    pins=pins,
                    ci_run=ci_run,
                    release_tags=release_tags,
                )
                plan_key_of[spec.package] = (spec.repo, ref, lane)

        resolved = ResolvedDep(
            name=spec.package,
            repo=spec.repo,
            ref=ref,
            sha=sha,
            artifact_name=artifact_name,
            cached=cached,
            source=source,
            install_path=_install_base() / spec.package,
            platform=platform_slug,
            compiler=compiler,
            build_type=build_type,
            python_version=dep_python,
            option=dep_option,
            deps_hash=deps_hash8,
            add_to_path=tuple(info.add_to_path) if info is not None else (),
            set_env=info.set_env if info is not None else (),
        )
        visited[spec.package] = resolved
        expanded[spec.package] = [resolved]
        direct_of[spec.package] = [d.artifact_name for d in _unique(sub_deps)]
        order.append(spec.package)
        return [resolved]

    direct: list[ResolvedDep] = []
    stale_ok: dict[PackageName, None] = {}
    keep: set[PackageName] = set()  # direct deps without allow-stale
    for spec in own_deps:
        if spec.applies_to(matrix_entry, lane):
            got = visit(spec, matrix_entry, declared_by=own.name, parent_ref=own_ref)
            direct += got
            names = [d.name for d in got if d.source != "local"]
            if spec.allow_stale:
                stale_ok.update(dict.fromkeys(names))
            else:
                keep.update(names)
    direct = _unique(direct)

    tree = _DepTree(visited, direct_of)
    for name in direct_of:
        artifact_index.record_sidecar(*tree.sidecar(name))

    final = dict(visited)
    if stale:
        candidates = [n for n in stale_ok if not visited[n].cached and n not in keep]

        def fall_back(joint: bool) -> tuple[dict[PackageName, ResolvedDep], set[PackageName], set[str]]:
            """Swap the candidates one by one; `joint` lets a swap break deps a later swap may mend."""
            out, replaced, notes = dict(visited), set[PackageName](), set[str]()
            for i, name in enumerate(candidates):
                if name in replaced:
                    continue
                later = candidates[i + 1 :]
                pending = frozenset(later).union(*(tree.below(n) for n in later)) if joint else frozenset()
                hit = _stale_fallback(visited[name], out, tree, replaced, keep, artifact_index, lane, stale, pending)
                if hit is not None:
                    out, subtree = hit
                    replaced |= subtree
                    notes.add(_stale_note(out[name], out, visited, subtree))
            return out, replaced, notes

        # Direct deps sharing upstreams only fall back together: each swap alone would break the other's tree.
        final, replaced, notes = fall_back(joint=True)
        if not _consistent(final, tree, replaced):
            final, replaced, notes = fall_back(joint=False)
        stale.notes |= notes
        for name, key in plan_key_of.items():
            if final[name].source == "triggered rebuild":
                dispatch_plans.setdefault(key, plans[key])

    deps_resolved = [final[name] for name in order]
    direct = [final[d.name] for d in direct]

    direct_dep_artifact_names = [d.artifact_name for d in direct]
    own_compiler = _join_compilers(
        own.compiler_inputs if own_compiler_inputs is None else own_compiler_inputs,
        matrix_entry,
        context=f"[package] '{own.name}'",
    )
    own_build_type = str(matrix_entry.get("build-type", "Release"))
    own_platform = compute_platform_slug(str(matrix_entry.get("platform", "")))
    own_python_raw = str(matrix_entry.get("python-version", "")).strip()
    own_python: str | None = own_python_raw or None
    own_option = _as_option(matrix_entry.get("options"), context=f"[package] '{own.name}'")

    own_deps_hash = compute_deps_hash8(direct_dep_artifact_names)
    own_artifact = make_artifact_name(
        prefix=PackageName(own_prefix_override) if own_prefix_override else own.prefix,
        sha=own_sha,
        deps_hash8=own_deps_hash,
        platform_slug=own_platform,
        compiler=own_compiler,
        build_type=own_build_type,
        python_version=own_python,
        option=own_option,
        template_version=template_version_for_lane(lane),
    )

    own_name = PackageName(own_prefix_override) if own_prefix_override else own.prefix
    own_tree = _sidecar_payload(own_artifact, direct_dep_artifact_names, deps_resolved)
    artifact_index.record_sidecar(own_artifact, f"{own_name}-{own_sha}-", own_tree)
    if own_name in published_in_run:
        artifact_index.publish_in_run(own_artifact, own_tree)

    return deps_resolved, ResolvedOwn(
        artifact_name=own_artifact,
        platform=own_platform,
        compiler=own_compiler,
        build_type=own_build_type,
        python_version=own_python,
        option=own_option,
        deps_hash=own_deps_hash,
        direct_artifact_names=tuple(direct_dep_artifact_names),
    )


def unresolved_leg(own_name: str, job_name: str, error: LegError) -> dict[str, Any]:
    """A leg's `_resolved` when a dep is not to be had: one `unresolved` dep, on which fetch-deps fails at once."""
    dep = {
        "name": error.package,
        "repo": "",
        "ref": "",
        "sha": "",
        "artifact-name": "",
        # Nothing to wait for.
        "cached": True,
        "source": "unresolved",
        "error": str(error),
        "install-path": "",
    }
    return {"own-name": own_name, "own-artifact-name": "", "job-name": job_name, "error": str(error), "deps": [dep]}


def resolve_packages(
    manifest: Manifest,
    prefixes: Sequence[PackageName],
    *,
    own_sha: Sha,
    own_ref: Ref,
    matrix_entry: Mapping[str, Any],
    manifest_cache: Mapping[tuple[Repo, Ref], Manifest],
    sync_branch: Ref | None,
    sync_exists_by_repo: Mapping[Repo, bool],
    sha_cache: dict[tuple[Repo, Ref], Sha],
    artifact_index: s3_store.ArtifactIndex,
    run_state_cache: dict[tuple[Repo, Sha, Execution], WorkflowRuns],
    token: str | None,
    can_dispatch: bool,
    lane: Execution,
    dispatch_plans: dict[tuple[Repo, Ref, Execution], DispatchPlan],
    pins: Mapping[Repo, Ref] | None = None,
    published_in_run: frozenset[PackageName] = frozenset(),
    stale: StaleFallback | None = None,
    expected_in_run: frozenset[str] = frozenset(),
    release_tags: Mapping[Repo, str] | None = None,
) -> tuple[list[ResolvedDep], dict[PackageName, ResolvedOwn]]:
    """One leg of a kind publishing `prefixes` in build order: the deps to fetch, and each package's artifact.

    The packages share one install tree: where stale fallbacks would put two builds of one dep in it,
    the leg resolves without them.
    """
    attempts = [replace(stale, notes=set()), None] if stale else [None]
    for attempt in attempts:
        built: dict[PackageName, ResolvedDep] = {}
        per_package: dict[PackageName, ResolvedOwn] = {}
        to_fetch: dict[PackageName, ResolvedDep] = {}
        clash = False
        primary = manifest.packages[manifest.package.prefix]
        for prefix in prefixes:
            info = manifest.packages.get(prefix, primary)
            deps, own = resolve_leg(
                own=manifest.package,
                own_deps=info.deps,
                own_sha=own_sha,
                matrix_entry=matrix_entry,
                manifest_cache=manifest_cache,
                sync_branch=sync_branch,
                sync_exists_by_repo=sync_exists_by_repo,
                sha_cache=sha_cache,
                artifact_index=artifact_index,
                run_state_cache=run_state_cache,
                token=token,
                can_dispatch=can_dispatch,
                lane=lane,
                dispatch_plans=dispatch_plans,
                own_prefix_override=None if prefix == manifest.package.prefix else prefix,
                pins=pins,
                own_ref=own_ref,
                own_compiler_inputs=info.compiler_inputs,
                local=built,
                published_in_run=published_in_run,
                stale=attempt,
                expected_in_run=expected_in_run,
                release_tags=release_tags,
            )
            for d in deps:
                if d.source != "local":
                    clash |= to_fetch.setdefault(d.name, d).artifact_name != d.artifact_name
            per_package[prefix] = own
            built[prefix] = _as_local(prefix, manifest.package.repo, own_ref, own_sha, own)
        if not clash:
            break
    if stale and attempt:
        stale.notes |= attempt.notes
    return list(to_fetch.values()), per_package


def leg_crates(
    manifest: Manifest, prefixes: Sequence[PackageName], leg: Mapping[str, Any], lane: Execution
) -> dict[str, Repo]:
    """{crate: repo} of the `crates` the built packages' deps that apply to `leg` list."""
    return {
        crate: spec.repo
        for p in prefixes
        for spec in manifest.packages[p].deps
        if spec.applies_to(leg, lane)
        for crate in spec.crates
    }


def _used_pins(
    pins: Mapping[Repo, Ref], own_repo: Repo, own_sha: Sha, matrices: Mapping[str, Mapping[str, Any]]
) -> dict[Repo, Ref]:
    """`pins`, this repo's commit and each dep repo's commit, so later resolves of one run build the same tree.

    A repo resolved at two commits (two refs of it in the graph) stays unpinned.
    """
    seen: dict[Repo, set[str]] = {}
    for mdata in matrices.values():
        for entry in mdata["include"]:
            for dep in entry["_resolved"].get("deps", ()):
                if dep.get("source") in ("artifact", "triggered rebuild") and dep.get("sha"):
                    seen.setdefault(Repo(dep["repo"]), set()).add(dep["sha"])
    used = {r: Ref(next(iter(shas))) for r, shas in seen.items() if len(shas) == 1}
    return {**used, own_repo: Ref(own_sha), **pins}


def _published_artifacts(manifest: Manifest, matrices: Mapping[str, Mapping[str, Any]]) -> set[str]:
    """The artifacts the legs of publishing kinds upload."""
    names: set[str] = set()
    for mname, mdata in matrices.items():
        if not manifest.packages_by_kind.get(mname):
            continue
        for entry in mdata["include"]:
            names.update(p["own-artifact-name"] for p in entry["_resolved"].get("packages", {}).values())
    return names


def build_order(manifest: Manifest, prefixes: Sequence[PackageName]) -> list[PackageName]:
    """`prefixes` with every package after the packages of this repo it depends on."""
    wanted = set(prefixes)
    out: list[PackageName] = []

    def place(p: PackageName) -> None:
        if p in out:
            return
        for d in manifest.packages[p].deps:
            if d.sibling and d.package in wanted:
                place(d.package)
        out.append(p)

    for p in prefixes:
        place(p)
    return out


def _as_local(prefix: PackageName, repo: Repo, ref: Ref, sha: Sha, own: ResolvedOwn) -> ResolvedDep:
    """A package built earlier in the same job, as its siblings see it."""
    return ResolvedDep(
        name=prefix,
        repo=repo,
        ref=ref,
        sha=sha,
        artifact_name=own.artifact_name,
        cached=False,
        source="local",
        install_path=_install_base() / prefix,
        platform=own.platform,
        compiler=own.compiler,
        build_type=own.build_type,
        python_version=own.python_version,
        option=own.option,
        deps_hash=own.deps_hash,
    )


def _unique(deps: Sequence[ResolvedDep]) -> list[ResolvedDep]:
    """First occurrence wins; a package reached through two members appears once."""
    out: dict[PackageName, ResolvedDep] = {}
    for d in deps:
        out.setdefault(d.name, d)
    return list(out.values())


def _without_deps_hash(artifact_name: str, deps_hash: str) -> str:
    return artifact_name.replace(f"-{deps_hash}-", "-", 1) if deps_hash else artifact_name


def _awaited_siblings(
    matrices: Mapping[str, Mapping[str, Any]], own_sha: Sha, published_in_run: frozenset[PackageName]
) -> set[str]:
    """Variants (artifact names without deps hash) of siblings a leg awaits from this run but no leg publishes."""
    published = {
        pkg["own-artifact-name"]
        for m in matrices.values()
        for leg in m["include"]
        for pkg in leg["_resolved"].get("packages", {}).values()
    }
    return {
        _without_deps_hash(d["artifact-name"], d["deps-hash"])
        for m in matrices.values()
        for leg in m["include"]
        for d in leg["_resolved"]["deps"]
        if d["sha"] == own_sha
        and d["name"] in published_in_run
        and d["source"] == "artifact"
        and not d["cached"]
        and d["artifact-name"] not in published
    }


def _legs_publishing(matrices: Mapping[str, Mapping[str, Any]], variants: set[str]) -> set[tuple[str, int]]:
    return {
        (mname, i)
        for mname, m in matrices.items()
        for i, leg in enumerate(m["include"])
        for pkg in leg["_resolved"].get("packages", {}).values()
        if _without_deps_hash(pkg["own-artifact-name"], pkg["own-deps-hash"]) in variants
    }


def bfs_load_manifests(
    root_deps: Sequence[DepSpec],
    sync_branch: Ref | None,
    token: str | None,
    manifest_path: str,
    max_depth: int = 8,
    pins: Mapping[Repo, Ref] | None = None,
) -> tuple[dict[tuple[Repo, Ref], Manifest], dict[Repo, bool]]:
    """Returns (manifests, sync_branch exists per repo)."""
    pins = pins or {}
    manifest_cache: dict[tuple[Repo, Ref], Manifest] = {}
    sync_exists: dict[Repo, bool] = {}
    queue: list[tuple[Repo, Ref]] = [(d.repo, pins.get(d.repo, d.ref)) for d in root_deps]

    for _depth in range(max_depth):
        layer = [(r, ref) for (r, ref) in queue if (r, ref) not in manifest_cache]
        if not layer:
            break

        results = fetch_manifests_layer(layer, sync_branch, token, manifest_path)

        next_queue: list[tuple[Repo, Ref]] = []
        for (raw_repo, raw_ref), (text, sync_present) in results.items():
            repo, ref = Repo(raw_repo), Ref(raw_ref)
            if sync_branch and repo not in pins:
                sync_exists.setdefault(repo, sync_present)
                if sync_present and ref != sync_branch:
                    next_queue.append((repo, sync_branch))
                    continue
            if text is None:
                manifest_cache[(repo, ref)] = Manifest(
                    package=PackageSpec(
                        name=repo.split("/", 1)[1],
                        prefix=PackageName(""),
                        repo=repo,
                        compiler_inputs=(),
                    ),
                    deps=[],
                )
                continue
            try:
                m = parse_manifest(text, default_repo=repo)
            except ValueError as e:
                raise ResolveError(f"Failed to parse manifest from {repo}@{ref}: {e}") from e
            manifest_cache[(repo, ref)] = m
            for sub in m.external_deps():
                next_queue.append((sub.repo, pins.get(sub.repo, sub.ref)))

        queue = next_queue

    return manifest_cache, sync_exists


@click.command(help="Resolve dep tree for all matrix legs in a manifest.")
@click.option("--manifest", default=".ci/manifest.toml", help="Path to local manifest TOML")
@click.option(
    "--current-branch",
    "current_branch",
    default="",
    help="Branch being built; a sync/ or feature/ branch is used where an upstream has it too",
)
@click.option(
    "--matrix",
    default="build",
    help="Which [matrix.<name>] to expand (default 'build'). Can be repeated comma-separated.",
)
@click.option(
    "--self-repo",
    "self_repo",
    default="",
    help="Override [package].repo (for testing without GITHUB_REPOSITORY env).",
)
@click.option(
    "--upstream-manifest-path",
    "upstream_manifest_path",
    default=".ci/manifest.toml",
    help="Where to look for manifests in upstream repos (default: same as local).",
)
@click.option(
    "--pin",
    default="",
    help=(
        "owner/repo@sha, several separated by spaces or commas: resolve each repo at its commit "
        "wherever it appears (the change under test, and in downstream CI the commits the run resolved)."
    ),
)
@click.option(
    "--expected-artifacts",
    "expected_artifacts",
    default="",
    help="Space-separated artifacts of other repos that an earlier job of this run publishes.",
)
@click.option(
    "--rebuild-missing",
    "rebuild_missing",
    is_flag=True,
    help="Plan a rebuild of a producer whose artifact is missing (output dispatch-plans) instead of failing.",
)
@click.option(
    "--strategy",
    type=click.Choice(versions.STRATEGIES),
    default="ref",
    show_default=True,
    help="ref: each upstream at its declared ref. highest, lowest: each upstream at the highest or lowest "
    "release tag that satisfies every `versions` in the closure.",
)
def main(
    manifest: str,
    current_branch: str,
    matrix: str,
    self_repo: str,
    upstream_manifest_path: str,
    pin: str,
    expected_artifacts: str,
    rebuild_missing: bool,
    strategy: versions.Strategy,
) -> None:
    try:
        _run(
            manifest,
            current_branch,
            matrix,
            self_repo,
            upstream_manifest_path,
            pin,
            expected_artifacts,
            rebuild_missing,
            strategy,
        )
    except (ResolveError, ValueError, versions.VersionError) as e:
        raise CIError(str(e)) from e


def _run(
    manifest: str,
    current_branch: str,
    matrix: str,
    self_repo: str,
    upstream_manifest_path: str,
    pin: str = "",
    expected_artifacts: str = "",
    rebuild_missing: bool = False,
    strategy: versions.Strategy = "ref",
) -> None:
    if not os.path.exists(manifest):
        raise ResolveError(f"Manifest not found: {manifest}")

    with open(manifest) as f:
        manifest_text = f.read()
    local_manifest = parse_manifest(manifest_text, default_repo=self_repo or os.environ.get("GITHUB_REPOSITORY"))

    sync_branch: Ref | None = None
    if current_branch and is_sync_branch(current_branch):
        sync_branch = Ref(current_branch)

    pins = parse_pin(pin)
    expected_in_run = frozenset(expected_artifacts.split())
    token = select_token()
    own_repo = local_manifest.package.repo
    choice = versions.choose(
        validate_manifest(tomllib.loads(manifest_text)), own_repo, strategy, token, upstream_manifest_path
    )
    # An explicit pin wins over a chosen release; this repo stays at the commit under test.
    release_tags = {Repo(r): t for r, t in choice.tags.items() if r != own_repo and Repo(r) not in pins}
    pins = {**{r: Ref(choice.pins[r]) for r in release_tags}, **pins}
    for repo, reason in choice.reasons.items():
        print(f"{repo}: {choice.tags.get(repo, '-')} ({reason})")

    t_start = time.monotonic()
    own_pin = pins.get(Repo(str(local_manifest.package.repo)))
    # A fork's branch lives in the fork, never in this repo: it names nothing here.
    own_sha = Sha(own_pin) if own_pin else _resolve_own_sha(str(local_manifest.package.repo), current_branch, token)

    manifest_cache, sync_exists = bfs_load_manifests(
        root_deps=local_manifest.external_deps(),
        sync_branch=sync_branch,
        token=token,
        manifest_path=upstream_manifest_path,
        pins=pins,
    )

    t_manifests = time.monotonic()
    own_ref = Ref(current_branch)
    # Packages of this repo resolve against this commit.
    manifest_cache[(own_repo, own_ref)] = local_manifest
    sha_cache: dict[tuple[Repo, Ref], Sha] = {(own_repo, own_ref): own_sha}
    artifact_index = s3_store.ArtifactIndex()
    # Pull requests only, never downstream CI (a pin) or a sync branch: those test exactly one tree.
    allow_stale = (
        os.environ.get("GITHUB_EVENT_NAME") in _PULL_REQUEST_EVENTS
        and sync_branch is None
        and all(r == own_repo for r in pins)
    )
    stale = StaleFallback(token) if allow_stale else None
    run_state_cache: dict[tuple[Repo, Sha, Execution], WorkflowRuns] = {}

    # Without rebuild_missing, orphan pins hard-fail.
    can_dispatch = rebuild_missing
    dispatch_plans: dict[tuple[Repo, Ref, Execution], DispatchPlan] = {}

    matrix_names = [m.strip() for m in matrix.split(",") if m.strip()]
    # Only the kinds this run resolves upload during it; a sibling no one of them publishes is not on its way.
    published_in_run = frozenset(
        p
        for mname in matrix_names
        if local_manifest.matrix.get(mname)
        for p in local_manifest.packages_by_kind.get(mname, ())
    )

    # A leg that drops its stale fallbacks needs its siblings built without them too:
    # re-resolve their legs until every sibling awaited from this run is one a leg of it publishes.
    fresh_legs: set[tuple[str, int]] = set()
    while True:
        matrices_out: dict[str, dict[str, Any]] = {}
        unresolved: list[str] = []
        if stale:
            stale.notes = set()
        for mname in matrix_names:
            include = local_manifest.matrix.get(mname, [])
            if not include:
                print(f"::warning::No [matrix.{mname}.include] in manifest; skipping.", file=sys.stderr)
                continue

            out_include: list[dict[str, Any]] = []
            built = build_order(local_manifest, local_manifest.built_by_kind.get(mname, ()))
            prefixes = built or [local_manifest.package.prefix]
            lane = local_manifest.execution_by_kind.get(mname, EXECUTION_RUNNER)
            package = local_manifest.packages.get(prefixes[0], local_manifest.packages[local_manifest.package.prefix])
            for i, entry in enumerate(include):
                job_name = job_names.name_suffix(entry, include, package.compiler_inputs)
                try:
                    deps_resolved, per_package = resolve_packages(
                        local_manifest,
                        prefixes,
                        own_sha=own_sha,
                        own_ref=own_ref,
                        matrix_entry=entry,
                        manifest_cache=manifest_cache,
                        sync_branch=sync_branch,
                        sync_exists_by_repo=sync_exists,
                        sha_cache=sha_cache,
                        artifact_index=artifact_index,
                        run_state_cache=run_state_cache,
                        token=token,
                        can_dispatch=can_dispatch,
                        lane=lane,
                        dispatch_plans=dispatch_plans,
                        pins=pins,
                        published_in_run=published_in_run,
                        stale=None if (mname, i) in fresh_legs else stale,
                        expected_in_run=expected_in_run,
                        release_tags=release_tags,
                    )
                except LegError as e:
                    print(f"::warning::[{mname}] {job_name}: {escape_command_data(str(e))}", file=sys.stderr)
                    unresolved.append(f"[{mname}] {job_name}")
                    out_include.append({**entry, "_resolved": unresolved_leg(local_manifest.package.name, job_name, e)})
                    continue
                own = per_package[prefixes[0]]
                cmake_paths = [str(d.install_path) for d in deps_resolved]
                all_artifact_names = [d.artifact_name for d in deps_resolved]
                resolved_block: dict[str, Any] = {
                    "cmake-prefix-path": ";".join(cmake_paths),
                    "all-artifact-names": " ".join(all_artifact_names),
                    "all-artifact-sources": " ".join(d.source for d in deps_resolved),
                    "own-name": local_manifest.package.name,
                    "own-artifact-name": own.artifact_name,
                    "own-sha": own_sha,
                    "own-ref": current_branch,
                    "own-platform": own.platform,
                    "own-compiler": own.compiler or "",
                    "own-build-type": own.build_type,
                    "own-python": own.python_version or "",
                    "own-option": own.option,
                    "own-deps-hash": own.deps_hash or "",
                    "own-tar-name": f"{own.artifact_name}.tar.gz",
                    "deps": [d.to_json() for d in deps_resolved],
                    "direct-artifact-names": " ".join(own.direct_artifact_names),
                    "job-name": job_name,
                }
                if release_tags:
                    resolved_block["release-tags"] = dict(release_tags)
                resolved_block["crates"] = leg_crates(local_manifest, prefixes, entry, lane)
                resolved_block["packages"] = {
                    p: {
                        "own-artifact-name": o.artifact_name,
                        "own-deps-hash": o.deps_hash or "",
                        "direct-artifact-names": " ".join(o.direct_artifact_names),
                        "install-path": str(_install_base() / p),
                    }
                    for p, o in per_package.items()
                }
                out_include.append({**entry, "_resolved": resolved_block})

            matrices_out[mname] = {"include": out_include}
        more = _legs_publishing(matrices_out, _awaited_siblings(matrices_out, own_sha, published_in_run)) - fresh_legs
        if not more:
            break
        fresh_legs |= more

    t_legs = time.monotonic()
    for note in sorted(stale.notes if stale else ()):
        print(f"::notice::{escape_command_data(note)}")
    try:
        written = artifact_index.flush_sidecars()
    except (CIError, ClientError, BotoCoreError) as e:
        print(f"Dep trees not recorded beside the artifacts: {e}")
    else:
        print(f"Recorded the dep trees of {written} artifact(s) beside them.")
    published = _published_artifacts(local_manifest, matrices_out)
    run_id = os.environ.get("GITHUB_RUN_ID", "")
    # A compat strategy's legs publish nothing; no consumer may wait on them.
    if run_id.isdigit() and strategy == "ref":
        # Consumers wait on this run only for these; for other variants of the commit they plan a rebuild.
        try:
            s3_store.mark_building(sorted(published), int(run_id))
        except (CIError, ClientError, BotoCoreError) as e:
            print(f"Run not marked beside the artifacts it builds: {e}")
    # After all legs, so a producer flagged by several legs is planned once.
    branch = current_branch or os.environ.get("GITHUB_HEAD_REF") or os.environ.get("GITHUB_REF_NAME") or "main"
    # A rebuilt producer without the sync branch would otherwise resolve its deps at their default refs.
    used_pins = format_pins(_used_pins(pins, own_repo, own_sha, matrices_out))
    # A rebuild at a release tag builds against the same releases: every pin, and its tag as the branch.
    plans_out = [
        plan_record(p, from_sha=own_sha, branch=p.ref, pin=format_pins(pins))
        if release_tags.get(p.repo) == p.ref
        else plan_record(p, from_sha=own_sha, branch=branch, pin=used_pins)
        for p in dispatch_plans.values()
    ]
    if plans_out:
        rebuild_repos = ", ".join(sorted(p.repo for p in dispatch_plans.values()))
        print(
            f"::notice::{len(dispatch_plans)} upstream package(s) need a rebuild before this repo can "
            f"build: {rebuild_repos}. dispatch-producers starts their CI; the build jobs will wait for them."
        )

    t_dispatch = time.monotonic()
    print(
        f"Timing: manifests {t_manifests - t_start:.1f}s ({len(manifest_cache) - 1} upstream), "
        f"legs {t_legs - t_manifests:.1f}s ({artifact_index.listings} S3 listings, "
        f"{len(run_state_cache)} run probes), planning {t_dispatch - t_legs:.1f}s ({len(dispatch_plans)} plans)"
    )

    outputs: dict[str, str] = {
        f"matrix-{mname}": json.dumps(mdata, separators=(",", ":")) for mname, mdata in matrices_out.items()
    }
    outputs["json"] = json.dumps(matrices_out, separators=(",", ":"))
    outputs["own-sha"] = own_sha
    outputs["pins"] = used_pins
    outputs["artifacts"] = " ".join(sorted(published))
    outputs["dispatch-plans"] = json.dumps(plans_out, separators=(",", ":"))
    outputs["versions"] = json.dumps(
        {r: {"tag": choice.tags.get(r, ""), "reason": why} for r, why in choice.reasons.items()},
        separators=(",", ":"),
    )
    write_outputs(outputs)

    print(
        f"Resolved {sum(len(v['include']) for v in matrices_out.values())} matrix legs across "
        f"{len(matrices_out)} matrix block(s)."
    )
    for mname, mdata in matrices_out.items():
        for entry in mdata["include"]:
            label_bits = [f"{k}={v}" for k, v in entry.items() if k != "_resolved"]
            print(f"  [{mname}] " + " ".join(label_bits))
            if "error" in entry["_resolved"]:
                print("    unresolved, the leg will fail: " + entry["_resolved"]["error"].replace("\n", "\n    "))
                continue
            print(f"    own:  {entry['_resolved']['own-artifact-name']}")
            for dep in entry["_resolved"]["deps"]:
                src = dep["source"]
                cached = "cached" if dep["cached"] else "—"
                print(f"    dep:  {dep['name']:24s} source={src:17s} {cached:>6s}  {dep['artifact-name']}")
    if unresolved:
        print(
            f"::warning::{len(unresolved)} leg(s) will fail, as a dep of theirs is not to be had: "
            + ", ".join(unresolved)
        )
    if sync_branch:
        sync_repos = [r for r, present in sync_exists.items() if present]
        print(f"'{sync_branch}' also used in: {', '.join(sync_repos) if sync_repos else '(none)'}")


if __name__ == "__main__":
    main()
