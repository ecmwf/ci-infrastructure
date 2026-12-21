# SPDX-FileCopyrightText: 2026 European Centre for Medium-Range Weather Forecasts (ECMWF)
#
# SPDX-License-Identifier: Apache-2.0

"""Pins for the `uses:` of generated workflows.

ci-infrastructure's own actions are written `@<sha> # main`, the commit the generator ran
from, so every commit of a repo keeps the actions it was generated with. Third-party actions
are always pinned to a full SHA from `THIRD_PARTY`.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from contextvars import ContextVar
from pathlib import Path
from typing import Final

from ._errors import CIError

CI_ACTIONS: Final = "ecmwf/ci-infrastructure/actions/"
SHA_RE: Final = re.compile(r"[0-9a-f]{40}")

# owner/name@tag as the generator writes it -> (full SHA, tag).
THIRD_PARTY: Final[dict[str, tuple[str, str]]] = {
    "actions/checkout@v6": ("d23441a48e516b6c34aea4fa41551a30e30af803", "v6"),
}

# The ref the current render pins ci-infrastructure's actions to; "main" leaves them unpinned.
action_ref: ContextVar[str] = ContextVar("action_ref", default="main")

_OWN_RE: Final = re.compile(rf"^(\s*(?:- )?uses: ){re.escape(CI_ACTIONS)}([\w-]+)@main$", re.M)
_USES_RE: Final = re.compile(r"^(\s*(?:- )?uses: )([\w.-]+/[\w./-]+)@([^\s#]+)", re.M)
_PIN_RE: Final = re.compile(rf"uses: {re.escape(CI_ACTIONS)}[\w-]+@([^\s#]+)")


def check_ref(ref: str) -> str:
    if ref != "main" and not SHA_RE.fullmatch(ref):
        raise CIError(f"--action-ref must be 'main' or a 40-character commit SHA, got {ref!r}")
    return ref


def pin(text: str) -> str:
    """Pin every `uses:` of a rendered workflow: own actions to `action_ref`, third-party ones from `THIRD_PARTY`."""
    ref = action_ref.get()
    if ref != "main":
        text = _OWN_RE.sub(lambda m: f"{m.group(1)}{CI_ACTIONS}{m.group(2)}@{ref} # main", text)

    def third_party(m: re.Match[str]) -> str:
        name, version = m.group(2), m.group(3)
        if name.startswith(CI_ACTIONS) or name.startswith("./") or ".github/workflows/" in name:
            return m.group(0)
        if SHA_RE.fullmatch(version):
            return m.group(0)
        pinned = THIRD_PARTY.get(f"{name}@{version}")
        if pinned is None:
            raise CIError(f"no pin for {name}@{version}; add it to action_pins.THIRD_PARTY")
        return f"{m.group(1)}{name}@{pinned[0]} # {pinned[1]}"

    return _USES_RE.sub(third_party, text)


def existing_pin(paths: Iterable[Path]) -> str | None:
    """The ref the checked-in files pin ci-infrastructure's actions to; None if they name none."""
    refs = {ref for p in paths if p.is_file() for ref in _PIN_RE.findall(p.read_text())}
    if len(refs) > 1:
        raise CIError(f"the generated workflows pin ci-infrastructure to several refs: {', '.join(sorted(refs))}")
    return next(iter(refs), None)
