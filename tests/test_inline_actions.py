# SPDX-FileCopyrightText: 2026 European Centre for Medium-Range Weather Forecasts (ECMWF)
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import textwrap
from pathlib import Path

import pytest
import yaml

from ci_infrastructure import inline_actions
from ci_infrastructure._errors import CIError


def test_the_inlined_blocks_are_up_to_date() -> None:
    stale = inline_actions.run(check=True)
    assert stale == [], "run `python -m ci_infrastructure.inline_actions` and commit the result"


_INNER = """
name: inner
inputs:
  what:
    required: true
  mode:
    required: false
    default: fast
outputs:
  token:
    value: ${{ steps.mint.outputs.token }}
runs:
  using: composite
  steps:
    - id: check
      shell: bash
      env:
        WHAT: ${{ inputs.what }}
      run: echo "$WHAT"
    - id: mint
      if: steps.check.outcome == 'success' && inputs.mode == 'fast'
      uses: some/action@0123456789abcdef0123456789abcdef01234567
      with:
        repositories: ${{ steps.check.outputs.repos }}
"""


@pytest.fixture
def actions_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    (tmp_path / "inner").mkdir()
    (tmp_path / "inner" / "action.yml").write_text(_INNER)
    monkeypatch.setattr(inline_actions, "ACTIONS_DIR", tmp_path)
    return tmp_path


def test_expand_renames_steps_and_substitutes_inputs(actions_dir: Path) -> None:
    steps = inline_actions.expand(
        "inner", {"id": "token", "if": "inputs.go == 'true'", "with": {"what": "${{ inputs.target }}", "mode": "slow"}}
    )
    assert [s["id"] for s in steps] == ["token--check", "token"]
    assert steps[0]["if"] == "inputs.go == 'true'"
    assert steps[0]["env"]["WHAT"] == "${{ inputs.target }}"
    assert steps[1]["if"] == "(inputs.go == 'true') && (steps.token--check.outcome == 'success' && 'slow' == 'fast')"
    assert steps[1]["with"]["repositories"] == "${{ steps.token--check.outputs.repos }}"


def test_a_missing_required_input_is_an_error(actions_dir: Path) -> None:
    with pytest.raises(CIError, match="'what' is required"):
        inline_actions.expand("inner", {})


def test_rewrite_turns_a_uses_into_a_block_and_keeps_its_spec(actions_dir: Path) -> None:
    caller = textwrap.dedent(
        """\
        runs:
          using: composite
          steps:
            # Mint it.
            - id: token
              uses: ecmwf/ci-infrastructure/actions/inner@main
              with:
                what: eckit

            - run: echo done
              shell: bash
        """
    )
    once = inline_actions.rewrite(caller)
    assert "uses: ecmwf/ci-infrastructure/" not in once
    assert "    # Mint it.\n    # inline: inner\n    #   id: token\n" in once
    assert once.count("# end inline: inner") == 1
    assert inline_actions.rewrite(once) == once
    steps = yaml.safe_load(once)["runs"]["steps"]
    assert [s.get("id") for s in steps] == ["token--check", "token", None]
