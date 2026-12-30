# SPDX-FileCopyrightText: 2026 European Centre for Medium-Range Weather Forecasts (ECMWF)
#
# SPDX-License-Identifier: Apache-2.0

"""Which branches take part in cross-repo branch matching (resolve_deps and actions/pick-ref).

Other names use the manifest ref, so an unrelated same-named branch is never built.
Stdlib-only: actions/pick-ref runs this with a stock interpreter; it prints a branch's candidates.
"""

from __future__ import annotations

import sys
from typing import Final

SYNC_BRANCH_PREFIX: Final = "sync/"


def is_sync_branch(branch: str) -> bool:
    return branch.startswith(SYNC_BRANCH_PREFIX)


def sync_candidates(branch: str) -> list[str]:
    """`branch`, then its parents up to `sync/<name>`; empty unless it is a sync branch.

    Git allows no branch below another one, so a repo has at most one of them.
    """
    if not is_sync_branch(branch):
        return []
    parts = branch.split("/")
    return ["/".join(parts[:n]) for n in range(len(parts), 1, -1)]


def sync_root(branch: str) -> str:
    """`sync/<name>`, which all branches of one coordinated change share."""
    return sync_candidates(branch)[-1]


if __name__ == "__main__":
    print("\n".join(sync_candidates(sys.argv[1])))
