# SPDX-FileCopyrightText: 2026 European Centre for Medium-Range Weather Forecasts (ECMWF)
#
# SPDX-License-Identifier: Apache-2.0

"""resolve_deps: own SHA, structured fields, build options, `when`, ctest and lane dispatch."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from typing import Any, Final

import pytest

from ci_infrastructure import failure_reasons, resolve_deps, s3_store, versions
from ci_infrastructure._github_api import (
    EXECUTION_HPC_ATOS,
    EXECUTION_RUNNER,
    CiRun,
    Execution,
    WorkflowRuns,
    canonical_option_segment,
)
from ci_infrastructure.manifest import DepTable
from ci_infrastructure.resolve_deps import (
    ArtifactName,
    DepSpec,
    LegError,
    Manifest,
    PackageName,
    PackageSpec,
    Ref,
    Repo,
    ResolvedDep,
    ResolvedOwn,
    ResolveError,
    Sha,
    _as_option,
    _resolve_own_sha,
    _to_dep_specs,
    bfs_load_manifests,
    make_artifact_name,
    parse_manifest,
    parse_pin,
    producer_variants,
    resolve_leg,
)


def _parse_deps(data: dict[str, Any]) -> list[DepSpec]:
    return [s for d in data["deps"] for s in _to_dep_specs(DepTable.model_validate(d), "o/self")]


BRANCH_HEAD: Final = "a" * 40
MERGE_COMMIT: Final = "b" * 40


def test_own_sha_requires_branch(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GITHUB_SHA", MERGE_COMMIT)

    with pytest.raises(ResolveError, match="current-branch is required"):
        _resolve_own_sha("owner/repo", "", token=None)


def _dep(**overrides: Any) -> ResolvedDep:
    base = ResolvedDep(
        name=PackageName("pkg"),
        repo=Repo("owner/pkg"),
        ref=Ref("main"),
        sha=Sha(BRANCH_HEAD),
        artifact_name=ArtifactName("pkg-..."),
        cached=True,
        source="artifact",
        install_path=Path("/tmp/install/pkg"),
        platform="ubuntu-24.04",
        compiler="clang++-18",
        build_type="Release",
        python_version="3.11",
        option="eckit-geo",
        deps_hash="abc12345",
    )
    return replace(base, **overrides)


def test_to_json_carries_structured_fields_and_blanks_absent_optionals() -> None:
    j = _dep().to_json()
    assert (j["platform"], j["compiler"], j["build-type"], j["ref"]) == (
        "ubuntu-24.04",
        "clang++-18",
        "Release",
        "main",
    )
    assert (j["python-version"], j["option"], j["deps-hash"]) == ("3.11", "eckit-geo", "abc12345")

    j = _dep(compiler=None, python_version=None, option="", deps_hash=None).to_json()
    assert (j["compiler"], j["python-version"], j["option"], j["deps-hash"]) == ("", "", "", "")
    assert (j["platform"], j["build-type"]) == ("ubuntu-24.04", "Release")


SHA40: Final = Sha(BRANCH_HEAD)


def test_option_segment_canonical() -> None:
    assert canonical_option_segment("") == ""
    assert canonical_option_segment("stochastic-moments") == "opts.stochastic-moments"
    assert canonical_option_segment("moments-fast") == "opts.moments-fast"
    with pytest.raises(ValueError, match="only"):
        canonical_option_segment("bad+token")


def test_artifact_name_option_segment() -> None:
    args = (PackageName("cxxmath"), SHA40, None, "ubuntu-24.04", "clang++-18", "Release", None)
    plain = f"cxxmath-{SHA40}-ubuntu-24.04-clang++-18-Release"
    assert make_artifact_name(*args) == make_artifact_name(*args, option="") == plain
    assert make_artifact_name(*args, option="stochastic-moments") == f"{plain}-opts.stochastic-moments"


def _producer(*legs: dict[str, Any]) -> Manifest:
    return Manifest(
        package=PackageSpec(
            name="cxxmath",
            prefix=PackageName("cxxmath"),
            repo=Repo("o/cxx"),
            compiler_inputs=["cxx-compiler"],
        ),
        deps=[],
        matrix={"build": list(legs)},
    )


_LEG: Final = {"cxx-compiler": "clang++-18", "build-type": "Release", "platform": "ubuntu-24.04"}


def test_producer_variants_name_what_each_leg_publishes() -> None:
    prod = _producer(_LEG, {**_LEG, "options": "stochastic-moments", "python-version": "3.12"})
    assert [str(v) for v in producer_variants(prod, "cxxmath") or []] == [
        "ubuntu-24.04-clang++-18-Release (runner)",
        "ubuntu-24.04-clang++-18-py3.12-Release-opts.stochastic-moments (runner)",
    ]


def test_producer_without_a_matrix_cannot_tell() -> None:
    assert producer_variants(replace(_producer(), matrix={}), "cxxmath") is None


_DEP_BASE: Final = {"repo": "o/x", "package": "x", "ref": "main", "compiler-inputs": ["cxx-compiler"]}


def test_parse_deps_option_literal_and_input() -> None:
    [literal] = _parse_deps({"deps": [{**_DEP_BASE, "options": "stochastic-moments"}]})
    assert (literal.option, literal.options_input) == ("stochastic-moments", None)

    [per_leg] = _parse_deps({"deps": [{**_DEP_BASE, "options-input": "x-options"}]})
    assert (per_leg.option, per_leg.options_input) == ("", "x-options")


@pytest.mark.parametrize(("value", "match"), [("bad+token", "invalid build option"), (["x"], "scalar config name")])
def test_as_option_rejects(value: Any, match: str) -> None:
    with pytest.raises(ResolveError, match=match):
        _as_option(value, context="test")


def _own(name: str) -> PackageSpec:
    return PackageSpec(name=name, prefix=PackageName(name), repo=Repo(f"o/{name}"), compiler_inputs=["cxx-compiler"])


def _dep_spec(package: str, **overrides: Any) -> DepSpec:
    base = DepSpec(
        repo=Repo(f"o/{package}"),
        package=PackageName(package),
        ref=Ref("main"),
        compiler_inputs=["cxx-compiler"],
        build_type_input="build-type",
        platform_input="platform",
    )
    return replace(base, **overrides)


def _resolve(
    own: PackageSpec,
    deps: list[DepSpec],
    leg: dict[str, str],
    lane: Execution = EXECUTION_RUNNER,
    manifest_cache: dict[tuple[Repo, Ref], Manifest] | None = None,
    pins: dict[Repo, Ref] | None = None,
    expected_in_run: frozenset[str] = frozenset(),
) -> tuple[list[ResolvedDep], ResolvedOwn]:
    return resolve_leg(
        own=own,
        own_deps=deps,
        own_sha=Sha("d" * 40),
        matrix_entry=leg,
        manifest_cache=manifest_cache or {},
        sync_branch=None,
        sync_exists_by_repo={},
        sha_cache={},
        artifact_index=s3_store.ArtifactIndex(),
        run_state_cache={},
        token=None,
        can_dispatch=False,
        lane=lane,
        dispatch_plans={},
        pins=pins,
        expected_in_run=expected_in_run,
    )


@pytest.fixture
def offline(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(resolve_deps, "resolve_ref_to_sha", lambda repo, ref, token: Sha("c" * 40))
    monkeypatch.setattr(s3_store.ArtifactIndex, "exists", lambda self, name, prefix: True)


@pytest.mark.usefixtures("offline")
def test_options_do_not_propagate_and_ripple_via_deps_hash() -> None:
    """An upstream option renames the dep and, via deps-hash, us; we get no opts segment."""
    own = _own("cxxmath-python")
    dep = _dep_spec("cxxmath", options_input="cxxmath-options")
    leg = {**_LEG, "python-version": "3.12"}

    plain_deps, plain_own = _resolve(own, [dep], leg)
    moments_deps, moments_own = _resolve(own, [dep], {**leg, "cxxmath-options": "stochastic-moments"})

    assert plain_deps[0].artifact_name.endswith("-Release")
    assert moments_deps[0].artifact_name.endswith("-Release-opts.stochastic-moments")
    assert moments_own.artifact_name.endswith("-Release")
    assert plain_own.artifact_name != moments_own.artifact_name


@pytest.mark.usefixtures("offline")
@pytest.mark.parametrize(("lane", "tail"), [(EXECUTION_HPC_ATOS, "-Release-hpcv3"), (EXECUTION_RUNNER, "-Release")])
def test_template_version_marks_hpc_lane_names_only(
    monkeypatch: pytest.MonkeyPatch, lane: Execution, tail: str
) -> None:
    monkeypatch.setattr("ci_infrastructure._github_api.HPC_TEMPLATE_VERSION", 3)
    leg = {"cxx-compiler": "g++-8", "build-type": "Release", "platform": "hpc-atos-gnu"}
    deps, resolved_own = _resolve(_own("cxxmath-python"), [_dep_spec("cxxmath")], leg, lane)

    assert deps[0].artifact_name.endswith(tail)
    assert resolved_own.artifact_name.endswith(tail)


@pytest.mark.parametrize(
    ("when", "expected"),
    [
        (None, None),
        ({"options": ["extended", "full"]}, {"options": frozenset({"extended", "full"})}),
        ({"build-type": "Debug"}, {"build-type": frozenset({"Debug"})}),
        (
            {"platform": "ubuntu-24.04", "python-version": 3.12},
            {"platform": frozenset({"ubuntu-24.04"}), "python-version": frozenset({"3.12"})},
        ),
    ],
)
def test_parse_deps_when_predicate(when: Any, expected: Any) -> None:
    dep = _DEP_BASE if when is None else {**_DEP_BASE, "when": when}
    assert _parse_deps({"deps": [dep]})[0].when == expected


@pytest.mark.parametrize("bad", [{}, [], "options", {"options": []}, {"options": [["nested"]]}])
def test_parse_deps_when_rejects_bad_shape(bad: Any) -> None:
    with pytest.raises(ValueError, match="when"):
        _parse_deps({"deps": [{**_DEP_BASE, "when": bad}]})


def test_applies_to_requires_every_key_and_ignores_missing_fields() -> None:
    spec = _dep_spec("x", when={"options": frozenset({"extended"}), "build-type": frozenset({"Release"})})
    assert spec.applies_to({"options": "extended", "build-type": "Release"}, EXECUTION_RUNNER)
    assert not spec.applies_to({"options": "extended", "build-type": "Debug"}, EXECUTION_RUNNER)
    assert not spec.applies_to({"build-type": "Release"}, EXECUTION_RUNNER)


@pytest.mark.parametrize(
    ("when", "unless", "lane", "expected"),
    [
        ({"execution": frozenset({"hpc-atos"})}, None, EXECUTION_HPC_ATOS, True),
        ({"execution": frozenset({"hpc-atos"})}, None, EXECUTION_RUNNER, False),
        (None, {"execution": frozenset({"hpc-atos"})}, EXECUTION_HPC_ATOS, False),
        (None, {"execution": frozenset({"hpc-atos"})}, EXECUTION_RUNNER, True),
        # unless only excludes where every field matches
        (None, {"execution": frozenset({"hpc-atos"}), "options": frozenset({"plain"})}, EXECUTION_HPC_ATOS, True),
        ({"options": frozenset({"mpi"})}, {"execution": frozenset({"hpc-atos"})}, EXECUTION_RUNNER, True),
        ({"options": frozenset({"mpi"})}, {"execution": frozenset({"hpc-atos"})}, EXECUTION_HPC_ATOS, False),
    ],
)
def test_applies_to_sees_the_lane_and_unless_negates(when: Any, unless: Any, lane: Execution, expected: bool) -> None:
    spec = _dep_spec("x", when=when, unless=unless)
    assert spec.applies_to({"options": "mpi"}, lane) is expected


def test_a_package_list_declares_one_dep_each() -> None:
    specs = _parse_deps({"deps": [{**_DEP_BASE, "package": ["libaec", "qhull"], "unless": {"execution": "hpc-atos"}}]})
    assert [s.package for s in specs] == ["libaec", "qhull"]
    assert all(s.unless == {"execution": frozenset({"hpc-atos"})} for s in specs)


@pytest.mark.parametrize(
    ("dep", "match"),
    [
        ({"package": []}, "package"),
        ({"package": ["a", "a"]}, "twice"),
        ({"when": {"execution": "hpc"}}, "names no lane"),
        ({"unless": {"options": []}}, "unless.options"),
    ],
)
def test_parse_deps_rejects_bad_package_lists_and_lanes(dep: dict[str, Any], match: str) -> None:
    with pytest.raises(ValueError, match=match):
        _parse_deps({"deps": [{**_DEP_BASE, **dep}]})


@pytest.mark.usefixtures("offline")
def test_unless_on_the_lane_scopes_a_dep_out_of_hpc_legs() -> None:
    own = _own("consumer")
    module_on_hpc = _dep_spec("proj", unless={"execution": frozenset({EXECUTION_HPC_ATOS})})

    runner_deps, _ = _resolve(own, [module_on_hpc], dict(_LEG))
    hpc_deps, _ = _resolve(own, [module_on_hpc], dict(_LEG), lane=EXECUTION_HPC_ATOS)

    assert [d.name for d in runner_deps] == ["proj"]
    assert hpc_deps == []


@pytest.mark.usefixtures("offline")
def test_when_scopes_dep_out_of_identity_of_nonmatching_legs() -> None:
    """A scoped-out dep stays out of the prefix path and deps-hash8, so other legs do not rebuild."""
    own = _own("consumer")
    always = _dep_spec("base", compiler_inputs=[])
    scoped = _dep_spec("extra", when={"options": frozenset({"extended"})})

    plain_deps, plain_own = _resolve(own, [always, scoped], dict(_LEG))
    ext_deps, ext_own = _resolve(own, [always, scoped], {**_LEG, "options": "extended"})

    assert [d.name for d in plain_deps] == ["base"]
    assert sorted(d.name for d in ext_deps) == ["base", "extra"]
    assert plain_own.deps_hash != ext_own.deps_hash

    _, without_scoped = _resolve(own, [always], dict(_LEG))
    assert plain_own.artifact_name == without_scoped.artifact_name
    assert plain_own.deps_hash == without_scoped.deps_hash


def test_ctest_args_must_be_a_string() -> None:
    manifest = """
[package]
visibility = "private"
name = "x"
prefix = "x"
repo = "o/x"
compiler-inputs = []

[[matrix.build.include]]
platform = "ubuntu-24.04"

[matrix.build]
defaults.ctest-args = 8
"""
    with pytest.raises(ValueError, match=r"\[matrix\.build\] ctest-args must be a string"):
        resolve_deps.parse_manifest(manifest)


_PINNED: Final = Ref("a" * 40)
Plans = dict[tuple[Repo, Ref, Execution], resolve_deps.DispatchPlan]


def _classify(plans: Plans, ref: Ref, lane: Execution = EXECUTION_RUNNER, **kw: Any) -> Plans:
    resolve_deps._classify_orphan_pin(
        spec=_dep_spec("base"),
        ref=ref,
        sha=Sha(BRANCH_HEAD),
        artifact_name=ArtifactName(f"base-{lane}"),
        manifest_cache={},
        sync_branch=None,
        sync_exists_by_repo={},
        can_dispatch=True,
        lane=lane,
        dispatch_plans=plans,
        **kw,
    )
    return plans


def test_dispatch_plans_are_keyed_by_lane_not_just_repo_and_ref() -> None:
    plans: Plans = {}
    for lane in (EXECUTION_RUNNER, EXECUTION_HPC_ATOS):
        _classify(plans, Ref("main"), lane)
    assert sorted(p.lane for p in plans.values()) == ["hpc-atos", "runner"]


_MIDDLE_MANIFEST: Final = """
[package]
visibility = "private"
name = "middle"
prefix = "middle"
repo = "o/middle"
compiler-inputs = ["cxx-compiler"]

[[deps]]
repo = "o/base"
package = "base"
ref = "main"
compiler-inputs = []
"""


@pytest.mark.usefixtures("offline")
def test_pin_resolves_the_change_under_test_directly_and_through_a_middle_package() -> None:
    """Downstream CI builds against the commit under test, not the pinned repo's default branch."""
    own = _own("top")
    base, middle = _dep_spec("base", compiler_inputs=[]), _dep_spec("middle")
    cache = {(Repo("o/middle"), Ref("main")): parse_manifest(_MIDDLE_MANIFEST)}

    unpinned, _ = _resolve(own, [base, middle], dict(_LEG), manifest_cache=cache)
    pinned, _ = _resolve(own, [base, middle], dict(_LEG), manifest_cache=cache, pins={Repo("o/base"): _PINNED})

    by_name = {str(d.name): d for d in pinned}
    assert by_name["base"].sha == Sha(_PINNED)
    assert by_name["middle"].sha == "c" * 40
    assert by_name["middle"].deps_hash != {str(d.name): d for d in unpinned}["middle"].deps_hash


def _missing_artifact(monkeypatch: pytest.MonkeyPatch, ci_run: CiRun | None) -> None:
    monkeypatch.setattr(s3_store.ArtifactIndex, "exists", lambda self, name, prefix: False)
    monkeypatch.setattr(resolve_deps, "probe_workflow_runs", lambda repo, sha, token, **_: WorkflowRuns(state="none"))
    monkeypatch.setattr(resolve_deps, "latest_ci_run", lambda repo, sha, token: ci_run)


def test_pinned_commit_without_its_artifact_is_named(monkeypatch: pytest.MonkeyPatch) -> None:
    _missing_artifact(monkeypatch, None)
    with pytest.raises(ResolveError, match="is pinned to"):
        _resolve(_own("top"), [_dep_spec("base")], dict(_LEG), pins={Repo("o/base"): _PINNED})


def test_an_artifact_an_earlier_job_of_the_run_publishes_is_awaited(monkeypatch: pytest.MonkeyPatch) -> None:
    """The downstream runner resolves a consumer before its upstream consumer built it."""
    monkeypatch.setattr(resolve_deps, "resolve_ref_to_sha", lambda repo, ref, token: Sha("c" * 40))
    pins = {Repo("o/base"): _PINNED}
    _missing_artifact(monkeypatch, None)
    with pytest.raises(ResolveError, match="is pinned to"):
        _resolve(_own("top"), [_dep_spec("base")], dict(_LEG), pins=pins)

    monkeypatch.setattr(s3_store.ArtifactIndex, "exists", lambda self, name, prefix: True)
    [base], _ = _resolve(_own("top"), [_dep_spec("base")], dict(_LEG), pins=pins)
    _missing_artifact(monkeypatch, None)
    [awaited], _ = _resolve(
        _own("top"), [_dep_spec("base")], dict(_LEG), pins=pins, expected_in_run=frozenset({base.artifact_name})
    )
    assert (awaited.artifact_name, awaited.source, awaited.cached) == (base.artifact_name, "artifact", False)


def test_used_pins_add_this_repo_and_each_dep_repo_resolved_at_one_commit() -> None:
    def leg(*deps: tuple[str, str, str]) -> dict[str, Any]:
        return {"_resolved": {"deps": [{"repo": r, "sha": sha, "source": src} for r, sha, src in deps]}}

    a, b, c = "a" * 40, "b" * 40, "c" * 40
    matrices = {
        "build": {
            "include": [
                leg(("o/base", a, "artifact"), ("o/two", a, "artifact"), ("o/own", c, "local")),
                leg(("o/base", a, "triggered rebuild"), ("o/two", b, "artifact"), ("o/gone", c, "unresolved")),
                {"_resolved": {"error": "dep 'x' has no artifact"}},
            ]
        }
    }
    pins = resolve_deps._used_pins({Repo("o/up"): Ref(b)}, Repo("o/own"), Sha(c), matrices)
    assert resolve_deps.format_pins(pins) == f"o/base@{a} o/own@{c} o/up@{b}"


def test_published_artifacts_skip_the_kinds_that_publish_nothing() -> None:
    manifest = parse_manifest(_PY_LEGS_PRODUCER)
    [kind] = [k for k, pkgs in manifest.packages_by_kind.items() if pkgs]
    leg = {"_resolved": {"packages": {"p": {"own-artifact-name": "p-1"}, "q": {"own-artifact-name": "q-1"}}}}
    matrices: dict[str, dict[str, Any]] = {
        kind: {"include": [leg, {"_resolved": {"error": "x"}}]},
        "lint": {"include": [leg]},
    }
    assert resolve_deps._published_artifacts(manifest, matrices) == {"p-1", "q-1"}


@pytest.mark.usefixtures("offline")
def test_a_red_commit_is_not_rebuilt_and_fails_only_its_leg_with_the_reasons(monkeypatch: pytest.MonkeyPatch) -> None:
    _missing_artifact(monkeypatch, CiRun(7, "failure", "o/base", "https://run/7"))
    monkeypatch.setattr(failure_reasons, "explain", lambda url, token: f"\n  o/base › build: red because of {url}")
    with pytest.raises(LegError, match=r"CI was red.*https://run/7\n  o/base › build: red because") as e:
        _resolve(_own("top"), [_dep_spec("base")], dict(_LEG))
    assert e.value.package == "base"


def test_a_leg_without_its_dep_is_emitted_to_fail_while_the_others_resolve(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    manifest = tmp_path / "manifest.toml"
    manifest.write_text(_PY_LEGS_PRODUCER)
    out = tmp_path / "out"
    monkeypatch.setenv("GITHUB_OUTPUT", str(out))
    monkeypatch.setattr(resolve_deps, "select_token", lambda: None)
    monkeypatch.setattr(resolve_deps, "bfs_load_manifests", lambda **kw: ({}, {}))
    real = resolve_deps.resolve_packages

    def resolve_packages(*args: Any, **kwargs: Any) -> Any:
        if kwargs["matrix_entry"]["python-version"] == "3.12":
            raise LegError("base", "dep 'base' has no artifact: https://run/7")
        return real(*args, **kwargs)

    monkeypatch.setattr(resolve_deps, "resolve_packages", resolve_packages)
    resolve_deps._run(str(manifest), "main", "build", "", ".ci/manifest.toml", pin=f"o/up@{_PINNED}")

    legs = json.loads(next(line for line in out.read_text().splitlines() if line.startswith("matrix-build="))[13:])[
        "include"
    ]
    assert [leg["python-version"] for leg in legs] == ["3.11", "3.12"]
    assert "error" not in legs[0]["_resolved"]
    assert legs[1]["_resolved"]["error"] == "dep 'base' has no artifact: https://run/7"
    assert legs[1]["_resolved"]["job-name"]
    assert [(d["name"], d["source"], d["cached"]) for d in legs[1]["_resolved"]["deps"]] == [
        ("base", "unresolved", True)
    ]
    outputs = dict(line.split("=", 1) for line in out.read_text().splitlines() if "=" in line)
    own_sha = legs[0]["_resolved"]["own-sha"]
    assert outputs["own-sha"] == own_sha
    assert f"o/up@{_PINNED}" in outputs["pins"].split()
    assert outputs["artifacts"].split() == [legs[0]["_resolved"]["own-artifact-name"]]


def test_a_manifest_mismatch_still_fails_resolve(monkeypatch: pytest.MonkeyPatch) -> None:
    """A variant no producer leg publishes can never be built: no leg is worth starting."""
    _in_flight(monkeypatch)
    cache = {(Repo("o/up"), Ref("main")): parse_manifest(_PY_LEG_PRODUCER)}
    with pytest.raises(ResolveError) as e:
        _resolve(_own("top"), [_dep_spec("up")], {**_LEG, "python-version": "3.11"}, manifest_cache=cache)
    assert not isinstance(e.value, LegError)


def _classify_pinned(ci_run: CiRun | None) -> Plans:
    return _classify({}, _PINNED, pins={Repo("o/base"): _PINNED}, ci_run=ci_run)


def test_a_pinned_commit_is_rebuilt_by_re_running_its_ci() -> None:
    plans = _classify_pinned(CiRun(7, "success", "o/base", None))
    assert [p.rerun_id for p in plans.values()] == [7]


def test_a_fork_commit_is_not_rebuilt() -> None:
    with pytest.raises(ResolveError, match="is pinned to"):
        _classify_pinned(CiRun(7, "success", "someone/base", None))


def test_bfs_reads_pinned_manifests_at_the_pin(monkeypatch: pytest.MonkeyPatch) -> None:
    requested: list[tuple[str, str]] = []

    def layer(
        repos_refs: Any, sync_branch: Any, token: Any, path: Any
    ) -> dict[tuple[str, str], tuple[str | None, bool]]:
        requested.extend(repos_refs)
        return {rr: (_MIDDLE_MANIFEST if rr[0] == "o/middle" else None, False) for rr in repos_refs}

    monkeypatch.setattr(resolve_deps, "fetch_manifests_layer", layer)
    bfs_load_manifests([_dep_spec("middle")], None, None, ".ci/manifest.toml", pins={Repo("o/base"): _PINNED})
    assert requested == [("o/middle", "main"), ("o/base", _PINNED)]


@pytest.mark.parametrize(
    ("pin", "expected"),
    [
        ("", {}),
        (f"o/base@{'a' * 40}", {Repo("o/base"): Ref("a" * 40)}),
        (
            f" o/base@{'a' * 40}  o/up@{'b' * 40},o/base@{'a' * 40} ",
            {Repo("o/base"): Ref("a" * 40), Repo("o/up"): Ref("b" * 40)},
        ),
    ],
)
def test_parse_pin(pin: str, expected: dict[Repo, Ref]) -> None:
    assert parse_pin(pin) == expected


@pytest.mark.parametrize("pin", ["o/base", "o/base@main", f"base@{'a' * 40}", f"o/base@{'a' * 40} o/base@{'b' * 40}"])
def test_parse_pin_rejects(pin: str) -> None:
    with pytest.raises((ResolveError, ValueError)):
        parse_pin(pin)


def _middle_declaring_base(**base: str) -> dict[tuple[Repo, Ref], Manifest]:
    decl = "".join(f"{k} = {v}\n" for k, v in {"ref": '"main"', "compiler-inputs": "[]", **base}.items())
    text = _MIDDLE_MANIFEST.replace('ref = "main"\ncompiler-inputs = []\n', decl)
    return {(Repo("o/middle"), Ref("main")): parse_manifest(text)}


@pytest.mark.usefixtures("offline")
@pytest.mark.parametrize("base_first", [True, False])
def test_conflicting_declarations_of_a_dep_fail_in_either_order(base_first: bool) -> None:
    base, middle = _dep_spec("base", ref=Ref("develop"), compiler_inputs=[]), _dep_spec("middle")
    deps = [base, middle] if base_first else [middle, base]
    with pytest.raises(
        ResolveError, match=r"'base' is declared differently .*ref 'develop' vs 'main'|ref 'main' vs 'develop'"
    ):
        _resolve(_own("top"), deps, dict(_LEG), manifest_cache=_middle_declaring_base())


@pytest.mark.usefixtures("offline")
def test_differing_compiler_inputs_fail() -> None:
    base, middle = _dep_spec("base"), _dep_spec("middle")
    with pytest.raises(ResolveError, match="compiler"):
        _resolve(_own("top"), [base, middle], dict(_LEG), manifest_cache=_middle_declaring_base())


_OPTIONED_MIDDLE_MANIFEST: Final = """
[package]
visibility = "private"
name = "middle"
prefix = "middle"
repo = "o/middle"
compiler-inputs = ["cxx-compiler"]

[[deps]]
repo = "o/base"
package = "base"
ref = "main"
compiler-inputs = []
options-input = "options"

[[deps]]
repo = "o/extra"
package = "extra"
ref = "main"
compiler-inputs = []
when = { options = ["geo"] }
"""


@pytest.mark.usefixtures("offline")
@pytest.mark.parametrize("consumer_options", ["", "atlas"])
def test_a_dep_variant_resolves_its_deps_as_its_own_ci_did(consumer_options: str) -> None:
    """`options-input` and `when` of a dep's deps read the variant requested, not the consumer's leg."""
    manifest = parse_manifest(_OPTIONED_MIDDLE_MANIFEST)
    leg = {**_LEG, "options": consumer_options}

    deps, _ = _resolve(
        _own("top"),
        [_dep_spec("middle", option="geo")],
        leg,
        manifest_cache={(Repo("o/middle"), Ref("main")): manifest},
    )
    _, published = _resolve(manifest.package, manifest.deps, {**_LEG, "options": "geo"})

    by_name = {str(d.name): d for d in deps}
    assert by_name["base"].artifact_name.endswith("-opts.geo")
    assert "extra" in by_name
    assert by_name["middle"].artifact_name.replace("c" * 40, "d" * 40) == published.artifact_name


_PY_LEG_PRODUCER: Final = """
[package]
visibility = "private"
name = "up"
prefix = "up"
repo = "o/up"
compiler-inputs = ["cxx-compiler"]

[[matrix.build.include]]
cxx-compiler = "clang++-18"
build-type = "Release"
platform = "ubuntu-24.04"
python-version = "3.11"
"""


def _in_flight(monkeypatch: pytest.MonkeyPatch, stored: bool = False) -> None:
    monkeypatch.setattr(resolve_deps, "resolve_ref_to_sha", lambda repo, ref, token: Sha("c" * 40))
    monkeypatch.setattr(s3_store.ArtifactIndex, "exists", lambda self, name, prefix: stored)
    monkeypatch.setattr(
        resolve_deps, "probe_workflow_runs", lambda repo, sha, token, **_: WorkflowRuns(state="running")
    )


@pytest.mark.parametrize("stored", [False, True], ids=["ci-in-flight", "stale-artifact"])
def test_a_name_no_producer_leg_publishes_fails(monkeypatch: pytest.MonkeyPatch, stored: bool) -> None:
    """The producer's legs carry python-version, which a dep without python-version-input never requests."""
    _in_flight(monkeypatch, stored)
    cache = {(Repo("o/up"), Ref("main")): parse_manifest(_PY_LEG_PRODUCER)}
    leg = {**_LEG, "python-version": "3.11"}
    match = r"requested as ubuntu-24.04-clang\+\+-18-Release .*no leg of the producer's manifest publishes"
    with pytest.raises(ResolveError, match=match):
        _resolve(_own("top"), [_dep_spec("up")], leg, manifest_cache=cache)


_PY_LEGS_PRODUCER: Final = (
    _PY_LEG_PRODUCER
    + """
[[matrix.build.include]]
cxx-compiler = "clang++-18"
build-type = "Release"
platform = "ubuntu-24.04"
python-version = "3.12"
"""
)


@pytest.mark.usefixtures("offline")
@pytest.mark.parametrize("python", ["3.11", "3.12"])
def test_python_version_input_requests_the_producers_leg_of_that_python(python: str) -> None:
    cache = {(Repo("o/up"), Ref("main")): parse_manifest(_PY_LEGS_PRODUCER)}
    leg = {**_LEG, "python-version": python}
    deps, own = _resolve(
        _own("top"), [_dep_spec("up", python_version_input="python-version")], leg, manifest_cache=cache
    )
    _, published = _resolve(parse_manifest(_PY_LEGS_PRODUCER).package, [], leg)

    assert deps[0].python_version == python
    assert deps[0].artifact_name.endswith(f"-py{python}-Release")
    assert deps[0].artifact_name.replace("c" * 40, "d" * 40) == published.artifact_name
    assert own.artifact_name.endswith(f"-py{python}-Release")


def test_python_version_input_fails_for_a_python_no_producer_leg_publishes(monkeypatch: pytest.MonkeyPatch) -> None:
    _in_flight(monkeypatch)
    cache = {(Repo("o/up"), Ref("main")): parse_manifest(_PY_LEGS_PRODUCER)}
    leg = {**_LEG, "python-version": "3.13"}
    with pytest.raises(ResolveError, match=r"requested as ubuntu-24.04-clang\+\+-18-py3.13-Release .*no leg"):
        _resolve(_own("top"), [_dep_spec("up", python_version_input="python-version")], leg, manifest_cache=cache)


@pytest.mark.usefixtures("offline")
def test_without_python_version_input_a_dep_name_has_no_python() -> None:
    deps, _ = _resolve(_own("top"), [_dep_spec("up")], {**_LEG, "python-version": "3.12"})
    assert deps[0].python_version is None and "-py" not in deps[0].artifact_name


@pytest.mark.usefixtures("offline")
def test_declarations_disagreeing_on_the_python_fail() -> None:
    """One declarer reads the leg's Python, the other takes the plain build."""
    leg = {**_LEG, "python-version": "3.12", "other-python": "3.11"}
    one = _dep_spec("up", python_version_input="python-version")
    with pytest.raises(ResolveError, match="python-version '3.12' vs '3.11'"):
        _resolve(_own("top"), [one, replace(one, python_version_input="other-python")], leg)


def test_parse_deps_python_version_input() -> None:
    [dep] = _parse_deps({"deps": [{**_DEP_BASE, "python-version-input": "python-version"}]})
    assert dep.python_version_input == "python-version"
    [plain] = _parse_deps({"deps": [_DEP_BASE]})
    assert plain.python_version_input is None


_META_MANIFEST: Final = """
[package]
visibility = "private"
name = "umbrella"
prefix = "umbrella"
repo = "o/umbrella"
compiler-inputs = []
meta = true

[[deps]]
package = "lib"

[packages.lib]
compiler-inputs = []
"""


@pytest.mark.usefixtures("offline")
@pytest.mark.parametrize(
    ("override", "named"),
    [
        ({"option": "x"}, "options"),
        ({"options_input": "options"}, "options-input"),
        ({"build_type_input": "dep-build-type"}, "build-type-input"),
        ({"python_version_input": "python-version"}, "python-version-input"),
    ],
)
def test_a_meta_dep_rejects_what_it_could_not_pass_on(override: dict[str, Any], named: str) -> None:
    cache = {(Repo("o/umbrella"), Ref("main")): parse_manifest(_META_MANIFEST)}
    spec = _dep_spec("umbrella", compiler_inputs=None)

    deps, _ = _resolve(_own("top"), [spec], dict(_LEG), manifest_cache=cache)
    assert [d.name for d in deps] == ["lib"]
    with pytest.raises(ResolveError, match=f"meta package.*{named}"):
        _resolve(_own("top"), [replace(spec, **override)], dict(_LEG), manifest_cache=cache)


def test_one_branch_agrees_while_its_commit_moves(monkeypatch: pytest.MonkeyPatch) -> None:
    """Declarations compare refs, not SHAs, so a push between lookups is not a conflict."""
    commits = iter("abcdef")
    monkeypatch.setattr(resolve_deps, "resolve_ref_to_sha", lambda repo, ref, token: Sha(next(commits) * 40))
    monkeypatch.setattr(s3_store.ArtifactIndex, "exists", lambda self, name, prefix: True)
    base, middle = _dep_spec("base", compiler_inputs=[]), _dep_spec("middle")
    deps, _ = _resolve(_own("top"), [base, middle], dict(_LEG), manifest_cache=_middle_declaring_base())
    assert [d.name for d in deps] == ["base", "middle"]


_FORTRAN_WHEN_MANIFEST: Final = """
[package]
visibility = "private"
name = "middle"
prefix = "middle"
repo = "o/middle"
compiler-inputs = ["cxx-compiler"]

[[deps]]
repo = "o/fortranlib"
package = "fortranlib"
ref = "main"
compiler-inputs = []
when = { fortran-compiler = ["gfortran-13"] }

[[matrix.build.include]]
cxx-compiler = "clang++-18"
build-type = "Release"
platform = "ubuntu-24.04"
fortran-compiler = "gfortran-13"
runs-on = "small"
"""


@pytest.mark.usefixtures("offline")
def test_a_dep_resolves_its_deps_against_the_producer_leg_not_the_consumers() -> None:
    """The producer's `when` reads a field the consumer's leg lacks; its own leg has it."""
    manifest = parse_manifest(_FORTRAN_WHEN_MANIFEST)
    deps, _ = _resolve(
        _own("top"), [_dep_spec("middle")], dict(_LEG), manifest_cache={(Repo("o/middle"), Ref("main")): manifest}
    )
    _, published = _resolve(manifest.package, manifest.deps, dict(manifest.matrix["build"][0]))

    assert "fortranlib" in [d.name for d in deps]
    assert {str(d.name): d for d in deps}["middle"].artifact_name.replace("c" * 40, "d" * 40) == published.artifact_name


@pytest.mark.usefixtures("offline")
def test_legs_naming_one_variant_must_agree_on_what_the_deps_read() -> None:
    """Across kinds: within one, the manifest schema already rejects legs with one artifact name."""
    second = (
        "\n[[matrix.build-other.include]]\n"
        'cxx-compiler = "clang++-18"\nbuild-type = "Release"\nplatform = "ubuntu-24.04"\n'
    )
    cache = {(Repo("o/middle"), Ref("main")): parse_manifest(_FORTRAN_WHEN_MANIFEST + second)}
    with pytest.raises(ResolveError, match=r"2 legs publishing middle .* differ in \['fortran-compiler'\]"):
        _resolve(_own("top"), [_dep_spec("middle")], dict(_LEG), manifest_cache=cache)

    same = second.replace(
        'platform = "ubuntu-24.04"\n', 'platform = "ubuntu-24.04"\nfortran-compiler = "gfortran-13"\nruns-on = "big"\n'
    )
    cache = {(Repo("o/middle"), Ref("main")): parse_manifest(_FORTRAN_WHEN_MANIFEST + same)}
    deps, _ = _resolve(_own("top"), [_dep_spec("middle")], dict(_LEG), manifest_cache=cache)
    assert "fortranlib" in [d.name for d in deps]


_CXXMATH_MANIFEST: Final = """
[package]
visibility = "private"
name = "cxxmath"
prefix = "cxxmath"
repo = "o/cxxmath"
compiler-inputs = ["cxx-compiler"]

[[matrix.build.include]]
cxx-compiler = "clang++-18"
build-type = "Release"
platform = "ubuntu-24.04"
runs-on = "small"
"""


@pytest.mark.usefixtures("offline")
@pytest.mark.parametrize(
    "leg",
    [
        dict(_LEG),
        {
            "cxx-compiler": "g++-11",
            "build-type": "Release",
            "platform": "ubuntu-22.04",
            "upstream-cxx-compiler": "clang++-18",
            "upstream-platform": "ubuntu-24.04",
        },
    ],
)
def test_a_leg_without_the_upstream_fields_uses_its_own(leg: dict[str, str]) -> None:
    cache = {(Repo("o/cxxmath"), Ref("main")): parse_manifest(_CXXMATH_MANIFEST)}
    spec = _dep_spec("cxxmath", compiler_inputs=["upstream-cxx-compiler"], platform_input="upstream-platform")
    [dep], _ = _resolve(_own("top"), [spec], leg, manifest_cache=cache)
    assert "ubuntu-24.04-clang++-18-Release" in dep.artifact_name


def _resolve_while_base_builds(
    monkeypatch: pytest.MonkeyPatch, marked: str | None, pins: dict[Repo, Ref] | None = None
) -> tuple[ResolvedDep, Plans]:
    """o/base's run 7 is in flight and marked `marked` ('want', 'other' or nothing) as what it builds."""
    monkeypatch.setattr(resolve_deps, "resolve_ref_to_sha", lambda repo, ref, token: Sha("c" * 40))
    monkeypatch.setattr(s3_store.ArtifactIndex, "exists", lambda self, name, prefix: False)
    monkeypatch.setattr(
        resolve_deps,
        "probe_workflow_runs",
        lambda repo, sha, token, **_: WorkflowRuns("running", "in_progress", "https://gh/run/7", run_ids=(7,)),
    )
    monkeypatch.setattr(resolve_deps, "latest_ci_run", lambda repo, sha, token: None)

    names = {"want": f"base-{'c' * 40}-ubuntu-24.04-clang++-18-Release", "other": f"base-{'c' * 40}-ubuntu-24.04-gcc"}
    markers = {} if marked is None else {names[marked]: frozenset({7})}
    monkeypatch.setattr(s3_store.ArtifactIndex, "run_markers", lambda self, prefix: markers)
    plans: Plans = {}
    deps, _ = resolve_leg(
        own=_own("top"),
        own_deps=[_dep_spec("base")],
        own_sha=Sha("d" * 40),
        matrix_entry=dict(_LEG),
        manifest_cache={},
        sync_branch=None,
        sync_exists_by_repo={},
        sha_cache={},
        artifact_index=s3_store.ArtifactIndex(),
        run_state_cache={},
        token=None,
        can_dispatch=True,
        lane=EXECUTION_RUNNER,
        dispatch_plans=plans,
        pins=pins,
    )
    return deps[0], plans


@pytest.mark.parametrize("marked", ["want", None], ids=["marked-ours", "not-marked-yet"])
def test_a_run_in_flight_for_our_variant_is_awaited(monkeypatch: pytest.MonkeyPatch, marked: str | None) -> None:
    dep, plans = _resolve_while_base_builds(monkeypatch, marked)
    assert (dep.source, plans) == ("artifact", {})


def test_a_run_in_flight_for_another_variant_is_not_awaited(monkeypatch: pytest.MonkeyPatch) -> None:
    """The run resolved against older upstreams: it will not publish our deps-hash."""
    dep, plans = _resolve_while_base_builds(monkeypatch, "other")
    assert dep.source == "triggered rebuild"
    assert [(p.repo, p.sha, p.rerun_id) for p in plans.values()] == [("o/base", "c" * 40, None)]


def test_a_pinned_dep_waits_for_its_run_in_flight(monkeypatch: pytest.MonkeyPatch) -> None:
    """A pinned commit is rebuilt by re-running its CI, which a run in flight cannot be."""
    dep, plans = _resolve_while_base_builds(monkeypatch, "other", pins={Repo("o/base"): Ref("c" * 40)})
    assert (dep.source, plans) == ("artifact", {})


def test_a_release_a_compat_leg_chose_is_rebuilt_at_its_tag_not_by_a_re_run() -> None:
    """Its own CI built it against the upstreams' heads, under another deps hash."""
    plans = _classify(
        {},
        _PINNED,
        pins={Repo("o/base"): _PINNED},
        ci_run=CiRun(7, "success", "o/base", None),
        release_tags={Repo("o/base"): "2.5.1"},
    )
    [plan] = plans.values()
    assert (plan.ref, plan.sha, plan.rerun_id) == ("2.5.1", BRANCH_HEAD, None)


def test_a_release_is_not_rebuilt_without_rebuild_missing() -> None:
    with pytest.raises(LegError, match="release 2.5.1 of o/base"):
        resolve_deps._classify_orphan_pin(
            spec=_dep_spec("base"),
            ref=_PINNED,
            sha=Sha(BRANCH_HEAD),
            artifact_name=ArtifactName("base-x"),
            manifest_cache={},
            sync_branch=None,
            sync_exists_by_repo={},
            can_dispatch=False,
            lane=EXECUTION_RUNNER,
            dispatch_plans={},
            pins={Repo("o/base"): _PINNED},
            release_tags={Repo("o/base"): "2.5.1"},
        )


def test_a_compat_strategy_pins_the_releases_and_rebuilds_at_the_tag_with_every_pin(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    manifest = tmp_path / "manifest.toml"
    manifest.write_text(_PY_LEGS_PRODUCER)
    out = tmp_path / "out"
    monkeypatch.setenv("GITHUB_OUTPUT", str(out))
    monkeypatch.setenv("GITHUB_RUN_ID", "5")
    monkeypatch.setattr(resolve_deps, "select_token", lambda: None)
    monkeypatch.setattr(resolve_deps, "resolve_ref_to_sha", lambda repo, ref, token: Sha("c" * 40))
    monkeypatch.setattr(resolve_deps, "bfs_load_manifests", lambda **kw: ({}, {}))
    marked: list[Any] = []
    monkeypatch.setattr(s3_store, "mark_building", lambda names, run_id: marked.append(names))
    base_sha, mid_sha = "1" * 40, "2" * 40
    choice = versions.Choice(
        pins={"o/base": base_sha, "o/mid": mid_sha, "o/up": "3" * 40},
        tags={"o/base": "2.5.1", "o/mid": "1.0.0", "o/up": "9.9.9"},
        reasons={"o/base": "highest in <3", "o/mid": "newest release, unconstrained", "o/up": "x"},
    )
    monkeypatch.setattr(versions, "choose", lambda root, own, strategy, token, path: choice)
    seen: dict[str, Any] = {}

    def resolve_packages(*args: Any, **kwargs: Any) -> Any:
        seen.update(kwargs)
        plan = resolve_deps.DispatchPlan(Repo("o/base"), Ref("2.5.1"), Sha(base_sha), EXECUTION_RUNNER)
        kwargs["dispatch_plans"][(plan.repo, plan.ref, plan.lane)] = plan
        raise LegError("base", "rebuilding")

    monkeypatch.setattr(resolve_deps, "resolve_packages", resolve_packages)
    resolve_deps._run(str(manifest), "main", "build", "", ".ci/manifest.toml", strategy="highest")

    # This repo stays at the commit under test.
    assert seen["pins"] == {"o/base": base_sha, "o/mid": mid_sha}
    assert seen["release_tags"] == {"o/base": "2.5.1", "o/mid": "1.0.0"}
    outputs = dict(line.split("=", 1) for line in out.read_text().splitlines() if "=" in line)
    [plan] = json.loads(outputs["dispatch-plans"])
    assert (plan["ref"], plan["branch"]) == ("2.5.1", "2.5.1")
    assert plan["pin"].split() == [f"o/base@{base_sha}", f"o/mid@{mid_sha}"]
    assert json.loads(outputs["versions"])["o/base"] == {"tag": "2.5.1", "reason": "highest in <3"}
    assert marked == []
