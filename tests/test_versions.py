# SPDX-FileCopyrightText: 2026 European Centre for Medium-Range Weather Forecasts (ECMWF)
#
# SPDX-License-Identifier: Apache-2.0

"""versions: release tags, and the intersection of every `versions` in the closure."""

from __future__ import annotations

import tomllib
from collections.abc import Mapping, Sequence
from typing import Any

import pytest

from ci_infrastructure import versions
from ci_infrastructure._github_api import ManifestSchemaError
from ci_infrastructure.manifest import ManifestFile, validate


def _manifest(repo: str, deps: Sequence[tuple[str, str | None]] = (), tag_pattern: str = "") -> str:
    lines = [
        "[package]",
        f'name = "{repo.split("/")[1]}"',
        f'repo = "{repo}"',
        'visibility = "private"',
        "compiler-inputs = []",
    ]
    if tag_pattern:
        lines.append(f'tag-pattern = "{tag_pattern}"')
    for dep, spec in deps:
        lines += ["[[deps]]", f'repo = "{dep}"', f'package = "{dep.split("/")[1]}"', 'ref = "main"']
        if spec is not None:
            lines.append(f'versions = "{spec}"')
    return "\n".join(lines) + "\n"


def _root(deps: Sequence[tuple[str, str | None]]) -> ManifestFile:
    return validate(tomllib.loads(_manifest("o/top", deps)))


class _GitHub:
    """Tags per repo, and the manifest at each tag's commit (None: no manifest there)."""

    def __init__(self, repos: Mapping[str, Mapping[str, str | None]], heads: Mapping[str, str] | None = None) -> None:
        self.tags = {repo: [(tag, f"{repo}@{tag}") for tag in tags] for repo, tags in repos.items()}
        self.text = {f"{repo}@{tag}": text for repo, tags in repos.items() for tag, text in tags.items()}
        self.heads = dict(heads or {})
        self.fetched: list[tuple[str, str]] = []

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(versions, "list_tags", lambda repo, token: self.tags.get(repo, []))
        monkeypatch.setattr(versions, "fetch_manifests_layer", self.layer)

    def layer(self, keys: Sequence[tuple[str, str]], sync: Any, token: Any, path: Any) -> dict[Any, Any]:
        self.fetched += keys
        return {(r, ref): (self.text.get(ref, self.heads.get(r)), False) for r, ref in keys}


def _choose(monkeypatch: pytest.MonkeyPatch, gh: _GitHub, root: ManifestFile, strategy: Any) -> versions.Choice:
    gh.install(monkeypatch)
    return versions.choose(root, "o/top", strategy, None)


_LEAF = _manifest("o/eckit")


@pytest.mark.parametrize(
    ("pattern", "tags", "expected"),
    [
        (
            "v?{version}",
            ["2.5.0", "v2.6.1", "openifs", "rc_v2.33.0_20231019", "2.6.0rc1"],
            ["2.5.0", "2.6.0rc1", "v2.6.1"],
        ),
        ("training-{version}", ["training-0.18.1", "graphs-0.5.0", "0.1.0"], ["training-0.18.1"]),
    ],
)
def test_releases_keep_the_tags_the_pattern_names_in_version_order(
    pattern: str, tags: list[str], expected: list[str]
) -> None:
    assert [r.tag for r in versions.releases([(t, "x") for t in tags], pattern)] == expected


def test_the_intersection_picks_the_newest_release_in_it(monkeypatch: pytest.MonkeyPatch) -> None:
    gh = _GitHub(
        {
            "o/eckit": {t: _LEAF for t in ("2.6.0", "2.7.0", "2.8.0", "2.8.3", "2.9.0")},
            "o/eccodes": {"1.0.0": _manifest("o/eccodes", [("o/eckit", ">2.6")])},
        }
    )
    choice = _choose(monkeypatch, gh, _root([("o/eckit", "<2.9"), ("o/eccodes", None)]), "highest")
    assert choice.tags == {"o/eckit": "2.8.3", "o/eccodes": "1.0.0"}
    assert choice.pins["o/eckit"] == "o/eckit@2.8.3"
    assert choice.reasons["o/eckit"] == "highest in <2.9,>2.6"
    assert choice.reasons["o/eccodes"] == "newest release, unconstrained"


def test_lowest_picks_the_oldest_release_and_unconstrained_repos_their_newest(monkeypatch: pytest.MonkeyPatch) -> None:
    gh = _GitHub(
        {
            "o/eckit": {t: _LEAF for t in ("2.5.0", "2.6.0", "2.7.0")},
            "o/eccodes": {t: _manifest("o/eccodes", [("o/eckit", ">=2.6")]) for t in ("1.0.0", "1.1.0")},
        }
    )
    choice = _choose(monkeypatch, gh, _root([("o/eccodes", None)]), "lowest")
    assert choice.tags == {"o/eccodes": "1.1.0", "o/eckit": "2.6.0"}


def test_tags_without_a_manifest_and_calendar_tags_do_not_count(monkeypatch: pytest.MonkeyPatch) -> None:
    gh = _GitHub({"o/eckit": {"2021.12.0": None, "2.6.0": _LEAF, "2.7.0": None}})
    choice = _choose(monkeypatch, gh, _root([("o/eckit", None)]), "highest")
    assert choice.tags == {"o/eckit": "2.6.0"}


def test_a_conflict_names_every_source(monkeypatch: pytest.MonkeyPatch) -> None:
    gh = _GitHub(
        {
            "o/eckit": {t: _LEAF for t in ("2.5.0", "2.6.0")},
            "o/eccodes": {"2.51.0": _manifest("o/eccodes", [("o/eckit", ">=2.6")])},
        }
    )
    with pytest.raises(versions.VersionError) as e:
        _choose(monkeypatch, gh, _root([("o/eckit", "<2.6"), ("o/eccodes", None)]), "highest")
    message = str(e.value)
    assert message.startswith("o/eckit: no release with a manifest satisfies every constraint")
    assert "o/top (the commit under test) requires <2.6" in message
    assert "o/eccodes 2.51.0 requires >=2.6" in message


def test_a_constrained_repo_without_releases_is_an_error(monkeypatch: pytest.MonkeyPatch) -> None:
    gh = _GitHub({"o/eckit": {"2.5.0": None}})
    with pytest.raises(versions.VersionError, match="o/eckit: no release"):
        _choose(monkeypatch, gh, _root([("o/eckit", ">=2")]), "highest")


def test_an_unconstrained_repo_without_releases_stays_at_its_ref(monkeypatch: pytest.MonkeyPatch) -> None:
    gh = _GitHub({}, heads={"o/ecbuild": _manifest("o/ecbuild")})
    choice = _choose(monkeypatch, gh, _root([("o/ecbuild", None)]), "highest")
    assert choice.tags == {} and choice.pins == {}
    assert choice.reasons == {"o/ecbuild": "no release, stays at main"}


def test_a_transitive_repo_is_reached_through_a_repo_at_its_ref(monkeypatch: pytest.MonkeyPatch) -> None:
    gh = _GitHub(
        {"o/eckit": {"1.0.0": _LEAF, "2.0.0": _LEAF}},
        heads={"o/middle": _manifest("o/middle", [("o/eckit", "<2")])},
    )
    choice = _choose(monkeypatch, gh, _root([("o/middle", None)]), "highest")
    assert choice.tags == {"o/eckit": "1.0.0"}


def test_the_choice_follows_new_constraints_until_it_settles(monkeypatch: pytest.MonkeyPatch) -> None:
    """eccodes 1.1.0 narrows eckit after the first round picked eckit's newest."""
    gh = _GitHub(
        {
            "o/eckit": {t: _LEAF for t in ("2.5.0", "2.6.0")},
            "o/eccodes": {"1.1.0": _manifest("o/eccodes", [("o/eckit", "<2.6")])},
        }
    )
    choice = _choose(monkeypatch, gh, _root([("o/eckit", None), ("o/eccodes", None)]), "highest")
    assert choice.tags == {"o/eckit": "2.5.0", "o/eccodes": "1.1.0"}


def test_a_choice_that_never_settles_is_an_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """a 2 wants b 1, b 1 wants a 1, a 1 wants b 2, b 2 wants a 2: it flips each round."""
    gh = _GitHub(
        {
            "o/a": {"1": _manifest("o/a", [("o/b", "==2")]), "2": _manifest("o/a", [("o/b", "==1")])},
            "o/b": {"1": _manifest("o/b", [("o/a", "==1")]), "2": _manifest("o/b", [("o/a", "==2")])},
        }
    )
    with pytest.raises(versions.VersionError, match="does not settle"):
        _choose(monkeypatch, gh, _root([("o/a", None), ("o/b", None)]), "highest")


def test_ref_chooses_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    gh = _GitHub({"o/eckit": {"1.0.0": _LEAF}})
    assert _choose(monkeypatch, gh, _root([("o/eckit", ">=1")]), "ref") == versions.Choice()
    assert gh.fetched == []


@pytest.mark.parametrize(
    ("dep", "message"),
    [
        ({"repo": "o/x", "package": "x", "ref": "main", "versions": "2.5"}, "PEP 440 specifier"),
        ({"package": "x", "versions": ">=1"}, "'versions' without 'repo'"),
    ],
)
def test_versions_are_checked(dep: dict[str, Any], message: str) -> None:
    doc = tomllib.loads(_manifest("o/top"))
    doc["deps"] = [dep]
    with pytest.raises(ManifestSchemaError, match=message):
        validate(doc)


@pytest.mark.parametrize("pattern", ["v{version}-{version}", "release", "({version}"])
def test_a_tag_pattern_needs_one_version_and_a_valid_regex(pattern: str) -> None:
    with pytest.raises(ManifestSchemaError, match="tag-pattern"):
        validate(tomllib.loads(_manifest("o/top", tag_pattern=pattern)))
