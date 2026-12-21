# SPDX-FileCopyrightText: 2026 European Centre for Medium-Range Weather Forecasts (ECMWF)
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import re
from pathlib import Path
from typing import Final

import pytest
from conftest import write_repo

from ci_infrastructure import action_pins
from ci_infrastructure._errors import CIError
from ci_infrastructure.generate_downstream_ci import GENERATED_WORKFLOWS, _run

REPO_ROOT: Final = Path(__file__).resolve().parents[1]
SHA: Final = "0123456789abcdef0123456789abcdef01234567"
OLD: Final = "fedcba9876543210fedcba9876543210fedcba98"

_USES: Final = re.compile(r"^\s*(?:- )?uses:\s*['\"]?([^\s'\"#]+)", re.M)


def _unpinned_third_party(text: str) -> list[str]:
    out = []
    for ref in _USES.findall(text):
        if ref.startswith(("./", "docker://")) or ref.startswith(action_pins.CI_ACTIONS) or "@" not in ref:
            continue
        if ".github/workflows/" in ref:
            continue
        if not action_pins.SHA_RE.fullmatch(ref.rsplit("@", 1)[1]):
            out.append(ref)
    return out


def test_pin_writes_own_actions_at_the_ref_and_third_party_ones_at_their_sha() -> None:
    text = (
        "    - uses: ecmwf/ci-infrastructure/actions/fetch-deps@main\n"
        "      uses: actions/checkout@v6\n"
        "    uses: org/repo/.github/workflows/cross-repo-trigger.yml@main\n"
    )
    token = action_pins.action_ref.set(SHA)
    try:
        out = action_pins.pin(text)
    finally:
        action_pins.action_ref.reset(token)
    assert f"uses: ecmwf/ci-infrastructure/actions/fetch-deps@{SHA} # main\n" in out
    assert f"uses: actions/checkout@{action_pins.THIRD_PARTY['actions/checkout@v6'][0]} # v6\n" in out
    assert "cross-repo-trigger.yml@main" in out


def test_main_leaves_own_actions_unpinned_but_still_pins_third_party_ones() -> None:
    out = action_pins.pin("- uses: ecmwf/ci-infrastructure/actions/x@main\n- uses: actions/checkout@v6\n")
    assert "actions/x@main\n" in out
    assert "actions/checkout@v6" not in out


def test_an_unknown_third_party_tag_is_an_error() -> None:
    with pytest.raises(CIError, match="no pin for someone/thing@v1"):
        action_pins.pin("- uses: someone/thing@v1\n")


def test_the_ref_must_be_main_or_a_sha() -> None:
    assert action_pins.check_ref(SHA) == SHA
    with pytest.raises(CIError, match="40-character"):
        action_pins.check_ref("v1.2")


def test_existing_pin(tmp_path: Path) -> None:
    a, b = tmp_path / "a.yml", tmp_path / "b.yml"
    assert action_pins.existing_pin([a]) is None
    a.write_text(f"      - uses: ecmwf/ci-infrastructure/actions/x@{OLD} # main\n")
    assert action_pins.existing_pin([a, b]) == OLD
    b.write_text("      - uses: ecmwf/ci-infrastructure/actions/y@main\n")
    with pytest.raises(CIError, match="several refs"):
        action_pins.existing_pin([a, b])


_MANIFEST: Final = """
    [matrix.build]
    triggers = ["upstream-change"]
    defaults.job-script = "./.ci/build.sh"
    [[matrix.build.include]]
    runs-on = "ubuntu-latest"
    platform = "linux"
"""


def _pins(repo: Path) -> set[str]:
    refs: set[str] = set()
    for name in GENERATED_WORKFLOWS:
        path = repo / ".github" / "workflows" / name
        if path.is_file():
            refs |= set(re.findall(r"ci-infrastructure/actions/[\w-]+@(\S+)", path.read_text()))
    return refs


def _generate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    write_repo(tmp_path, "a", _MANIFEST)
    repo = tmp_path / "a"
    monkeypatch.chdir(repo)
    return repo


def test_the_generator_pins_to_the_action_ref_and_check_keeps_the_checked_in_pin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _generate(tmp_path, monkeypatch)
    _run(".ci/manifest.toml", check=False, sibling_root=tmp_path, action_ref=OLD)
    assert _pins(repo) == {OLD}
    # A newer ci-infrastructure renders the same content: the pin alone is no drift.
    _run(".ci/manifest.toml", check=True, sibling_root=tmp_path, fail_on_drift=True, action_ref=SHA)
    _run(".ci/manifest.toml", check=False, sibling_root=tmp_path, keep_pin=True, action_ref=SHA)
    assert _pins(repo) == {OLD}
    _run(".ci/manifest.toml", check=False, sibling_root=tmp_path, action_ref=SHA)
    assert _pins(repo) == {SHA}


def test_keep_pin_takes_the_action_ref_where_nothing_is_pinned_yet(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _generate(tmp_path, monkeypatch)
    _run(".ci/manifest.toml", check=False, sibling_root=tmp_path, keep_pin=True, action_ref=SHA)
    assert _pins(repo) == {SHA}


def test_a_content_change_under_the_kept_pin_is_drift(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """What the nightly regeneration runs: a change needs a manual run with advance-pin."""
    repo = _generate(tmp_path, monkeypatch)
    _run(".ci/manifest.toml", check=False, sibling_root=tmp_path, action_ref=OLD)
    ci = repo / ".github" / "workflows" / "retry-nightly.yml"
    ci.write_text(ci.read_text().replace("name: ", "name: x", 1))
    with pytest.raises(CIError, match="generated files are out of date"):
        _run(".ci/manifest.toml", check=True, sibling_root=tmp_path, fail_on_drift=True, action_ref=SHA)


def test_generated_workflows_pin_every_third_party_action(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _generate(tmp_path, monkeypatch)
    _run(".ci/manifest.toml", check=False, sibling_root=tmp_path, action_ref=SHA)
    for path in sorted((repo / ".github" / "workflows").glob("*.yml")):
        assert _unpinned_third_party(path.read_text()) == [], path.name


@pytest.mark.parametrize(
    "path",
    [
        *sorted((REPO_ROOT / "actions").glob("*/action.yml")),
        *sorted((REPO_ROOT / ".github" / "workflows").glob("*.yml")),
    ],
    ids=lambda p: p.relative_to(REPO_ROOT).as_posix(),
)
def test_this_repo_pins_every_third_party_action(path: Path) -> None:
    assert _unpinned_third_party(path.read_text()) == []


@pytest.mark.parametrize("path", sorted((REPO_ROOT / "actions").glob("*/action.yml")), ids=lambda p: p.parent.name)
def test_no_action_calls_another_by_ref(path: Path) -> None:
    """A commit cannot name its own SHA: the outer pin must cover every action it runs."""
    assert "uses: ecmwf/ci-infrastructure/" not in path.read_text()
