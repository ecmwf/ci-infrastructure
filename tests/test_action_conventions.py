# SPDX-FileCopyrightText: 2026 European Centre for Medium-Range Weather Forecasts (ECMWF)
#
# SPDX-License-Identifier: Apache-2.0

"""Conventions every action under actions/ satisfies."""

from __future__ import annotations

import re
import tomllib
from pathlib import Path
from typing import Any, Final

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
ACTIONS_DIR = REPO_ROOT / "actions"
BOOTSTRAP = "_ensure-python-ci-infrastructure"
# What BOOTSTRAP forwards to, and a workflow calls.
SETUP = "setup-ci-infrastructure"

# Run with a bare python3 from the checkout; must not bootstrap.
STDLIB_ONLY = {"check-pr-declaration", "pick-ref"}


def _console_scripts() -> list[str]:
    with (REPO_ROOT / "pyproject.toml").open("rb") as fh:
        return sorted(tomllib.load(fh)["project"]["scripts"])


def _action_files() -> list[Path]:
    files = sorted(ACTIONS_DIR.glob("*/action.yml"))
    assert files, f"no actions found under {ACTIONS_DIR}"
    return files


def _steps(doc: dict[str, Any]) -> list[dict[str, Any]]:
    return doc.get("runs", {}).get("steps", []) or []


def _executable_text(doc: dict[str, Any]) -> str:
    """Step scripts, env and with values; not description prose, which names these too."""
    parts: list[str] = []
    for step in _steps(doc):
        parts.append(str(step.get("run", "")))
        parts.extend(str(v) for v in (step.get("env") or {}).values())
        parts.extend(str(v) for v in (step.get("with") or {}).values())
    return "\n".join(parts)


def _nests_bootstrap(doc: dict[str, Any]) -> bool:
    return any(BOOTSTRAP in str(step.get("uses", "")) for step in _steps(doc))


def _needs_package(doc: dict[str, Any]) -> bool:
    text = _executable_text(doc)
    markers = ["CI_INFRASTRUCTURE_PYTHON", *_console_scripts()]
    return any(m in text for m in markers)


@pytest.mark.parametrize("path", _action_files(), ids=lambda p: p.parent.name)
def test_action_bootstraps_exactly_when_it_needs_the_package(path: Path) -> None:
    name = path.parent.name
    if name in {BOOTSTRAP, SETUP}:
        pytest.skip("the bootstrap does not nest itself")

    doc = yaml.safe_load(path.read_text())
    nests = _nests_bootstrap(doc)
    needs = _needs_package(doc)

    if name in STDLIB_ONLY:
        assert not nests, (
            f"{name} is registered as stdlib-only but nests {BOOTSTRAP}; either it "
            "stopped being stdlib-only, or the exemption should go"
        )
        return

    if needs and not nests:
        pytest.fail(
            f"{name} uses the ci_infrastructure package but does not nest "
            f"{BOOTSTRAP}, so its caller has to bootstrap -- which no action may "
            "require (see actions/_ensure-python-ci-infrastructure/action.yml)"
        )
    if nests and not needs:
        pytest.fail(
            f"{name} nests {BOOTSTRAP} but runs nothing from the package, so every caller pays for a venv it never uses"
        )


def test_the_bootstrap_forwards_every_input_and_output_of_setup() -> None:
    bootstrap, setup = (yaml.safe_load((ACTIONS_DIR / a / "action.yml").read_text()) for a in (BOOTSTRAP, SETUP))
    [step] = _steps(bootstrap)
    assert step["uses"] == f"$/actions/{SETUP}"
    assert step["with"] == {name: f"${{{{ inputs.{name} }}}}" for name in setup["inputs"]}
    assert {n: i.get("default") for n, i in bootstrap["inputs"].items()} == {
        n: i.get("default") for n, i in setup["inputs"].items()
    }
    assert {n: o["value"] for n, o in bootstrap["outputs"].items()} == {
        n: f"${{{{ steps.{step['id']}.outputs.{n} }}}}" for n in setup["outputs"]
    }


def test_the_bootstrap_is_nested_first_and_only_behind_an_opt_in() -> None:
    for path in _action_files():
        doc = yaml.safe_load(path.read_text())
        steps = _steps(doc)
        idx = [i for i, s in enumerate(steps) if BOOTSTRAP in str(s.get("uses", ""))]
        if not idx:
            continue
        assert idx == [0], f"{path.parent.name}: bootstrap must be the first step, found at {idx}"
        # An opt-in input may skip it, with every step that uses the package.
        cond = steps[0].get("if")
        assert cond is None or re.fullmatch(r"inputs\.[\w-]+ == 'true'", cond), (
            f"{path.parent.name}: bootstrap may only be conditional on an opt-in input, got {cond!r}"
        )
        if cond is not None:
            for step in steps[1:]:
                if "CI_INFRASTRUCTURE_PYTHON" in str(step.get("run", "")):
                    assert step.get("if") == cond, f"{path.parent.name}: a step using the package must share if: {cond}"


@pytest.mark.parametrize("path", _action_files(), ids=lambda p: p.parent.name)
def test_sibling_actions_are_called_at_the_callers_commit(path: Path) -> None:
    for step in _steps(yaml.safe_load(path.read_text())):
        uses = str(step.get("uses", ""))
        assert not uses.startswith("ecmwf/ci-infrastructure/"), f"{uses}: call it as $/actions/<name>"
        if uses.startswith("$/"):
            assert (REPO_ROOT / uses.removeprefix("$/") / "action.yml").is_file(), f"no such action: {uses}"


def test_stdlib_only_exemptions_exist_and_run_python() -> None:
    for name in STDLIB_ONLY:
        path = ACTIONS_DIR / name / "action.yml"
        assert path.is_file(), f"{name} is exempted but has no action.yml"
        assert "python" in _executable_text(yaml.safe_load(path.read_text())).lower(), (
            f"{name} is exempted as stdlib-only python but runs no python at all"
        )


# Contexts a COMPOSITE action may reference. `matrix`, `needs`, `job`, `vars` and
# `secrets` belong to a workflow job, not to the action it calls.
_COMPOSITE_CONTEXTS: Final = frozenset({"inputs", "github", "env", "runner", "steps", "strategy"})


@pytest.mark.parametrize("path", _action_files(), ids=lambda p: p.parent.name)
def test_action_descriptions_reference_no_workflow_only_context(path: Path) -> None:
    """A `${{ }}` in a description is evaluated; actionlint only checks .github/workflows."""
    text = path.read_text()
    for block in re.finditer(r"description:.*?(?=\n\s{0,4}[\w-]+:)", text, re.S):
        for expr in re.findall(r"\$\{\{(.*?)\}\}", block.group(0), re.S):
            named = set(re.findall(r"\b([a-z]+)\s*\.", expr)) | set(re.findall(r"\b([a-z]+)\s*\)", expr))
            bad = sorted(n for n in named if n not in _COMPOSITE_CONTEXTS and n not in {"toJSON", "fromJSON"})
            assert not bad, (
                f"{path}: description contains a live expression '${{{{{expr}}}}}' naming "
                f"{bad}, which a composite action cannot resolve — the action will fail to load. "
                f"Write the expression without the delimiters."
            )


_CI_PYTHON_CALL: Final = re.compile(r'"\$CI_INFRASTRUCTURE_PYTHON"(?! -I )')


@pytest.mark.parametrize(
    "path",
    [*_action_files(), *sorted((REPO_ROOT / ".github" / "workflows").glob("*.yml"))],
    ids=lambda p: p.relative_to(REPO_ROOT).as_posix(),
)
def test_ci_python_runs_isolated(path: Path) -> None:
    """-I: a job's PYTHONPATH, PYTHONHOME or user site must not reach ci-infrastructure."""
    for lineno, line in enumerate(path.read_text().splitlines(), start=1):
        if line.lstrip().startswith("#"):
            continue
        assert not _CI_PYTHON_CALL.search(line), f"{path.name}:{lineno}: call $CI_INFRASTRUCTURE_PYTHON with -I"
