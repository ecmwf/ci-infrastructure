# SPDX-FileCopyrightText: 2026 European Centre for Medium-Range Weather Forecasts (ECMWF)
#
# SPDX-License-Identifier: Apache-2.0

"""Remove what has not changed lately under a directory. Runs on the cluster, over ssh's stdin.

Hence standard library only, and Python 3.6, the cluster's /usr/bin/python3.
"""

import os
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor

DEPTH = 5
#: The reports of the system's own purge, which belong to root.
KEEP = ".ec_purge"
_BATCH = 50


def stale(directory: str, cutoff: float, depth: int = DEPTH) -> "tuple[list[str], bool]":
    """The entries to remove, and whether anything in ``directory`` changed after ``cutoff``.

    An entry goes if neither it nor anything in it, ``depth`` levels down, changed since. ctime, as
    unpacking an archive sets mtime back, and per level, as a change does not reach the grandparent.
    """
    out = []  # type: list[str]
    any_fresh = False
    try:
        entries = list(os.scandir(directory))
    except OSError:
        # Gone meanwhile, or unreadable: then its own age decides, and rm reports what it cannot remove.
        return out, any_fresh
    for entry in entries:
        try:
            fresh = entry.stat(follow_symlinks=False).st_ctime > cutoff
            is_dir = entry.is_dir(follow_symlinks=False)
        except FileNotFoundError:
            continue
        inside = []  # type: list[str]
        if is_dir and depth > 1:
            inside, fresh_inside = stale(entry.path, cutoff, depth - 1)
            fresh = fresh or fresh_inside
        if fresh:
            any_fresh = True
            out += inside
        else:
            out.append(entry.path)
    return out, any_fresh


def _remove(paths: "list[str]") -> str:
    proc = subprocess.run(["rm", "-rf", "--"] + paths, stderr=subprocess.PIPE)
    return proc.stderr.decode(errors="replace").strip() if proc.returncode else ""


def main(root: str, older_than_days: str, mode: str) -> int:
    cutoff = time.time() - float(older_than_days) * 86400
    keep = os.path.join(root, KEEP)
    paths = [p for p in stale(root, cutoff)[0] if p != keep and not p.startswith(keep + "/")]
    if mode == "dryrun":
        print("\n".join([ascii(p) for p in paths] + [f"gc: {root}: would remove {len(paths)} entries"]))
        return 0
    batches = [paths[i : i + _BATCH] for i in range(0, len(paths), _BATCH)]
    with ThreadPoolExecutor(4) as pool:
        errors = [error for error in pool.map(_remove, batches) if error]
    for error in errors:
        print(error[-2000:])
    print("gc: {}: {} {} entries".format(root, "could not remove all of" if errors else "removed", len(paths)))
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main(*sys.argv[1:]))
