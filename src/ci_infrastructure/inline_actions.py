# SPDX-FileCopyrightText: 2026 European Centre for Medium-Range Weather Forecasts (ECMWF)
#
# SPDX-License-Identifier: Apache-2.0

"""Inline ci-infrastructure's actions into the composite actions that use them.

A commit cannot name its own SHA, so an action pinned at `@<sha>` that called a sibling as
`ecmwf/ci-infrastructure/actions/<x>@main` would run that sibling from main. Instead, each
such call is a block of the sibling's steps, written from a spec in comments:

    # inline: mint-token
    #   id: token
    #   with:
    #     permissions: actions:write
    - id: token--check
      ...
    # end inline: mint-token

`python -m ci_infrastructure.inline_actions` rewrites every block from its sibling's action.yml;
`--check` fails on a stale block. A spec's `id` names the block's last step, so the caller reads
the sibling's outputs as before; `if`, `continue-on-error` and `name` apply to every step.
"""

from __future__ import annotations

import re
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Final

import click
import yaml

from ._errors import CIError

ACTIONS_DIR: Final = Path(__file__).resolve().parents[2] / "actions"
_PREFIX: Final = "ecmwf/ci-infrastructure/actions/"
_SPEC_KEYS: Final = frozenset({"id", "if", "with", "name", "continue-on-error"})
_BEGIN_RE: Final = re.compile(r"^( *)# inline: ([\w-]+)$")
_EXPR_RE: Final = re.compile(r"\$\{\{(.*?)\}\}", re.S)
_WHOLE_EXPR_RE: Final = re.compile(r"^\s*\$\{\{\s*(.*?)\s*\}\}\s*$", re.S)


class _Dumper(yaml.SafeDumper):
    pass


def _str(dumper: yaml.SafeDumper, data: str) -> yaml.ScalarNode:
    style = "|" if "\n" in data else None
    return dumper.represent_scalar("tag:yaml.org,2002:str", data, style=style)


_Dumper.add_representer(str, _str)


def _load(name: str) -> dict[str, Any]:
    path = ACTIONS_DIR / name / "action.yml"
    if not path.is_file():
        raise CIError(f"inline: no action {name!r} under {ACTIONS_DIR}")
    doc: dict[str, Any] = yaml.safe_load(path.read_text())
    if doc.get("runs", {}).get("using") != "composite":
        raise CIError(f"inline: {name} is not a composite action")
    return doc


def _as_expr(raw: Any, what: str) -> str:
    """A `with:` value as an expression operand."""
    text = "" if raw is None else str(raw).lower() if isinstance(raw, bool) else str(raw)
    whole = _WHOLE_EXPR_RE.match(text)
    if whole:
        return f"({whole.group(1)})"
    if "${{" in text:
        raise CIError(f"inline: {what} mixes text and expressions, so it cannot be used inside an expression")
    return "'" + text.replace("'", "''") + "'"


def expand(name: str, spec: Mapping[str, Any]) -> list[dict[str, Any]]:
    """The steps of action `name`, called as `spec` describes."""
    unknown = set(spec) - _SPEC_KEYS
    if unknown:
        raise CIError(f"inline {name}: unsupported keys {sorted(unknown)}")
    doc = _load(name)
    steps: list[dict[str, Any]] = doc["runs"]["steps"]
    if any(_PREFIX in str(s.get("uses", "")) for s in steps):
        raise CIError(f"inline {name}: it calls another ci-infrastructure action by ref; inline that first")
    inputs: dict[str, Any] = doc.get("inputs") or {}
    given: dict[str, Any] = dict(spec.get("with") or {})
    extra = set(given) - set(inputs)
    if extra:
        raise CIError(f"inline {name}: no inputs {sorted(extra)}")

    def raw_input(key: str) -> Any:
        if key in given:
            return given[key]
        if key not in inputs:
            raise CIError(f"inline {name}: it reads inputs.{key}, which it does not declare")
        if inputs[key].get("required") and "default" not in inputs[key]:
            raise CIError(f"inline {name}: input {key!r} is required")
        return inputs[key].get("default", "")

    caller_id: str | None = spec.get("id")
    prefix = caller_id or name
    ids: dict[str, str] = {}
    for i, step in enumerate(steps):
        own = step.get("id")
        renamed = caller_id if (caller_id and i == len(steps) - 1) else f"{prefix}--{own or i}"
        if own:
            ids[own] = renamed

    for out_name, out in (doc.get("outputs") or {}).items():
        last = steps[-1].get("id")
        if caller_id and f"steps.{last}.outputs.{out_name}" not in str(out.get("value", "")):
            raise CIError(f"inline {name}: output {out_name!r} must come from its last step for the caller's id")

    def in_expr(expr: str) -> str:
        expr = re.sub(r"\bsteps\.([\w-]+)\.", lambda m: f"steps.{ids.get(m.group(1), m.group(1))}.", expr)
        return re.sub(r"\binputs\.([\w-]+)", lambda m: _as_expr(raw_input(m.group(1)), f"input {m.group(1)!r}"), expr)

    def value(v: Any, *, is_if: bool = False) -> Any:
        if not isinstance(v, str):
            return v
        whole = re.fullmatch(r"\s*\$\{\{\s*inputs\.([\w-]+)\s*\}\}\s*", v)
        if whole and not is_if:
            raw = raw_input(whole.group(1))
            return str(raw).lower() if isinstance(raw, bool) else ("" if raw is None else raw)
        if is_if:
            inner = _WHOLE_EXPR_RE.match(v)
            return in_expr(inner.group(1) if inner else v)
        if re.search(r"\$\{\{\s*github\.action_path\s*\}\}/(?!\.\./)", v):
            raise CIError(f"inline {name}: a path under its own directory would point at the caller's")
        return _EXPR_RE.sub(lambda m: "${{" + in_expr(m.group(1)) + "}}", v)

    caller_if = spec.get("if")
    if isinstance(caller_if, str):
        m = _WHOLE_EXPR_RE.match(caller_if)
        caller_if = m.group(1) if m else caller_if
    out_steps: list[dict[str, Any]] = []
    for i, step in enumerate(steps):
        new: dict[str, Any] = {}
        new_id = caller_id if (caller_id and i == len(steps) - 1) else f"{prefix}--{step.get('id') or i}"
        name_value = step.get("name") or spec.get("name")
        if name_value:
            new["name"] = value(name_value)
        new["id"] = new_id
        own_if = value(step["if"], is_if=True) if "if" in step else None
        if caller_if and own_if:
            new["if"] = f"({caller_if}) && ({own_if})"
        elif caller_if or own_if:
            new["if"] = caller_if or own_if
        if spec.get("continue-on-error"):
            new["continue-on-error"] = spec["continue-on-error"]
        for key, v in step.items():
            if key in {"id", "if", "name"}:
                continue
            if isinstance(v, dict):
                new[key] = {k: value(x) for k, x in v.items()}
            else:
                new[key] = value(v)
        out_steps.append(new)
    return out_steps


def _pin_comments() -> dict[str, str]:
    """The `# vN` comment each pinned SHA carries in the actions' sources."""
    found: dict[str, str] = {}
    for path in ACTIONS_DIR.glob("*/action.yml"):
        found.update(dict(re.findall(r"@([0-9a-f]{40}) # (\S+)", path.read_text())))
    return found


def _render(indent: str, name: str, spec: Mapping[str, Any]) -> list[str]:
    lines = [f"{indent}# inline: {name}\n"]
    if spec:
        dumped = yaml.dump(
            dict(spec), Dumper=_Dumper, sort_keys=False, default_flow_style=False, width=10**9, allow_unicode=True
        )
        lines += [f"{indent}#   {line}\n" if line else f"{indent}#\n" for line in dumped.splitlines()]
    body = yaml.dump(
        expand(name, spec), Dumper=_Dumper, sort_keys=False, default_flow_style=False, width=10**9, allow_unicode=True
    )
    tags = _pin_comments()
    body = re.sub(
        r"(uses: \S+@([0-9a-f]{40}))$",
        lambda m: f"{m.group(1)} # {tags[m.group(2)]}" if m.group(2) in tags else m.group(0),
        body,
        flags=re.M,
    )
    lines += [f"{indent}{line}\n" if line else "\n" for line in body.splitlines()]
    lines.append(f"{indent}# end inline: {name}\n")
    return lines


def rewrite(text: str) -> str:
    """Each block re-rendered from its spec, and each `uses:` of a sibling turned into a block."""
    lines = text.splitlines(keepends=True)
    out: list[str] = []
    i = 0
    while i < len(lines):
        begin = _BEGIN_RE.match(lines[i].rstrip("\n"))
        if begin:
            indent, name = begin.group(1), begin.group(2)
            i += 1
            spec_lines: list[str] = []
            while i < len(lines) and lines[i].startswith(f"{indent}#   "):
                spec_lines.append(lines[i][len(indent) + 4 :])
                i += 1
            end = f"{indent}# end inline: {name}"
            while i < len(lines) and lines[i].rstrip("\n") != end:
                i += 1
            if i == len(lines):
                raise CIError(f"inline: no '{end.strip()}'")
            i += 1
            spec = yaml.safe_load("".join(spec_lines)) or {}
            out += _render(indent, name, spec)
            continue
        out.append(lines[i])
        i += 1
    return _convert_uses("".join(out))


def _convert_uses(text: str) -> str:
    lines = text.splitlines(keepends=True)
    out: list[str] = []
    i = 0
    while i < len(lines):
        start = re.match(r"^( *)- ", lines[i])
        if not start:
            out.append(lines[i])
            i += 1
            continue
        indent = start.group(1)
        j = i + 1
        while j < len(lines) and (lines[j].startswith(indent + "  ") or not lines[j].strip()):
            j += 1
        while j > i + 1 and (not lines[j - 1].strip() or lines[j - 1].lstrip().startswith("#")):
            j -= 1
        block = "".join(lines[i:j])
        m = re.search(rf"uses: {re.escape(_PREFIX)}([\w-]+)@main", block)
        if not m:
            out.append(lines[i])
            i += 1
            continue
        step = yaml.safe_load(block)[0]
        spec = {k: v for k, v in step.items() if k != "uses"}
        out += _render(indent, m.group(1), spec)
        i = j
    return "".join(out)


def _ordered() -> list[Path]:
    """Every action after the ones it inlines."""
    paths = {p.parent.name: p for p in sorted(ACTIONS_DIR.glob("*/action.yml"))}
    pattern = re.compile(rf"(?:uses: {re.escape(_PREFIX)}|# inline: )([\w-]+)")
    order: list[Path] = []
    seen: set[str] = set()

    def visit(name: str, stack: tuple[str, ...] = ()) -> None:
        if name in stack:
            raise CIError(f"inline: a cycle through {' -> '.join((*stack, name))}")
        if name in seen or name not in paths:
            return
        for dep in pattern.findall(paths[name].read_text()):
            visit(dep, (*stack, name))
        seen.add(name)
        order.append(paths[name])

    for name in paths:
        visit(name)
    return order


def run(check: bool) -> list[Path]:
    """Rewrite every action; returns those that changed (with `check`, that are stale)."""
    changed: list[Path] = []
    for path in _ordered():
        text = path.read_text()
        new = rewrite(text)
        if new != text:
            changed.append(path)
            if not check:
                path.write_text(new)
    return changed


@click.command(help=__doc__)
@click.option("--check", is_flag=True, help="Write nothing; fail if a block is stale.")
def main(check: bool) -> None:
    stale = run(check)
    for path in stale:
        click.echo(f"{'stale' if check else 'rewrote'}: {path.relative_to(ACTIONS_DIR.parent)}")
    if check and stale:
        sys.exit(1)


if __name__ == "__main__":
    main()
