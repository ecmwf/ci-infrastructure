# SPDX-FileCopyrightText: 2026 European Centre for Medium-Range Weather Forecasts (ECMWF)
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

from typing import Any

import pytest
from pydantic import BaseModel, ValidationError

from ci_infrastructure._github_api import ManifestSchemaError
from ci_infrastructure.manifest import (
    DepTable,
    DownstreamTable,
    GeneratedTable,
    ManifestFile,
    MatrixKindTable,
    PackageTable,
    TriggerDownstreamTable,
    validate,
)

_PACKAGE: dict[str, Any] = {"name": "a", "prefix": "a", "repo": "o/a", "compiler-inputs": [], "visibility": "private"}
_DEP: dict[str, Any] = {"repo": "o/b", "package": "b", "ref": "main", "compiler-inputs": []}


@pytest.mark.parametrize(
    "table",
    [PackageTable, DepTable, TriggerDownstreamTable, MatrixKindTable, GeneratedTable, DownstreamTable],
)
def test_every_key_is_described(table: type[BaseModel]) -> None:
    """The manifest reference is generated from these descriptions."""
    assert table.__doc__
    assert [name for name, f in table.model_fields.items() if not f.description] == []


@pytest.mark.parametrize(
    ("data", "match"),
    [
        ({"package": _PACKAGE, "pakage": {}}, r"pakage"),
        ({"package": {**_PACKAGE, "prefx": "a"}}, r"\[package\]\.prefx"),
        ({"package": _PACKAGE, "deps": [{**_DEP, "reff": "x"}]}, r"\[\[deps\]\]\[0\]\.reff"),
        ({"package": _PACKAGE, "downstream": {"exclude": [], "excludes": []}}, r"\[downstream\]\.excludes"),
        ({"package": _PACKAGE, "downstream-gate": {"label": "run-downstream-ci"}}, r"downstream-gate"),
    ],
)
def test_unknown_keys_are_rejected(data: dict[str, Any], match: str) -> None:
    with pytest.raises(ManifestSchemaError, match=match):
        validate(data)


def test_another_repos_unknown_keys_are_ignored() -> None:
    """It may use a newer ci-infrastructure than this repo has locked."""
    matrix = {"build": {"include": [{"platform": "x"}], "new": 1}}
    data = {
        "package": {**_PACKAGE, "abi": "2.6"},
        "deps": [{**_DEP, "release": {"deb": "x"}}],
        "matrix": matrix,
        "deploy": {"deb": {}},
    }
    assert validate(data, other_repo=True) == validate(
        {"package": _PACKAGE, "deps": [_DEP], "matrix": {"build": {"include": [{"platform": "x"}]}}}
    )
    for own in (data, {"package": _PACKAGE, "matrix": matrix}):
        with pytest.raises(ManifestSchemaError):
            validate(own)


def test_another_repos_known_keys_are_still_checked() -> None:
    with pytest.raises(ManifestSchemaError, match=r"\[package\]\.visibility"):
        validate({"package": {**_PACKAGE, "visibility": "secret"}}, other_repo=True)


@pytest.mark.parametrize("other_repo", [False, True])
def test_a_newer_schema_is_rejected_before_anything_else(other_repo: bool) -> None:
    with pytest.raises(ManifestSchemaError, match=r"schema = 2 needs a newer ci-infrastructure"):
        validate({"schema": 2, "package": {"renamed": True}}, other_repo=other_repo)


@pytest.mark.parametrize("schema", [0, "1", True])
def test_schema_is_a_positive_integer(schema: object) -> None:
    with pytest.raises(ManifestSchemaError, match="schema"):
        validate({"schema": schema, "package": _PACKAGE})
    assert validate({"schema": 1, "package": _PACKAGE}) == validate({"package": _PACKAGE})


def test_json_schema_uses_toml_keys() -> None:
    props = ManifestFile.model_json_schema(by_alias=True)["$defs"]["DepTable"]["properties"]
    assert "compiler-inputs" in props
    assert "options-input" in props


def test_prefix_defaults_to_name() -> None:
    package = {k: v for k, v in _PACKAGE.items() if k != "prefix"}
    assert validate({"package": {**package, "name": "b"}}).package.prefix == "b"
    assert validate({"package": {**package, "prefix": "c"}}).package.prefix == "c"


def test_hpc_is_not_an_execution() -> None:
    with pytest.raises(ValidationError):
        MatrixKindTable.model_validate({"execution": "hpc"})


def test_add_to_path_takes_dirs_inside_the_install_tree() -> None:
    assert PackageTable.model_validate({**_PACKAGE, "add-to-path": ["bin", "libexec/tools"]}).add_to_path == (
        "bin",
        "libexec/tools",
    )
    for bad in ["/usr/bin", "../bin", "bin:sbin", ""]:
        with pytest.raises(ValidationError, match="add-to-path"):
            PackageTable.model_validate({**_PACKAGE, "add-to-path": [bad]})


def test_set_env_takes_variable_names_and_plain_values() -> None:
    table = PackageTable.model_validate({**_PACKAGE, "set-env": {"PLUGINS_MANIFEST_PATH": "{prefix}/share/plugins"}})
    assert table.set_env == {"PLUGINS_MANIFEST_PATH": "{prefix}/share/plugins"}
    for bad in [{"PATH": "bin"}, {"LD_LIBRARY_PATH": "lib"}, {"lower": "x"}, {"X": "$HOME"}, {"X": 'a"b'}]:
        with pytest.raises(ValidationError, match="set-env"):
            PackageTable.model_validate({**_PACKAGE, "set-env": bad})


@pytest.mark.parametrize(("value", "level"), [(None, ""), ("require-decision", ""), ("all", "all"), (2, "2")], ids=str)
def test_run_default_is_the_level_of_an_undecided_pull_request(value: object, level: str) -> None:
    downstream = {} if value is None else {"run-default": value}
    assert DownstreamTable.model_validate(downstream).default_level == level


@pytest.mark.parametrize("value", [0, -1, True, "1", "none"])
def test_run_default_must_be_a_decision_or_a_level(value: object) -> None:
    with pytest.raises(ManifestSchemaError, match=r"\[downstream\]\.run-default"):
        validate({"package": _PACKAGE, "downstream": {"run-default": value}})
