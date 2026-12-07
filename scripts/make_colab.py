"""Generate the `colab` branch notebooks from the notebooks on `main`.

The `colab` branch is a build artifact: every notebook there is the notebook from
`main` plus the declarative Colab overlay in `colab/rules.toml` and `colab/cells/`.
Nothing on `colab` is edited by hand; `.github/workflows/colab-sync.yml` runs this
script after every push to `main` and proposes the result to the `colab` branch.

Usage (from the repo root, Python 3.11+, standard library only):

    python scripts/make_colab.py --out /tmp/colab-preview   # write generated notebooks
    python scripts/make_colab.py --check                     # generate, write nothing

Exit status is 1 when any rule cannot be applied safely (an anchor regex matches zero
or several cells, a `%pip install` line cannot be parsed, ...). The error names the
notebook, the rule and what to change.
"""
from __future__ import annotations

import argparse
import copy
import hashlib
import json
import os
import re
import shlex
import string
import sys
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_RULES = REPO_ROOT / "colab" / "rules.toml"

PIP_LINE_RE = re.compile(r"^\s*[%!]\s*pip\s+install\b(?P<args>.*)$")
# pip flags that the Colab install already sets (`-q --upgrade`); any other flag is an error.
PIP_FLAGS_REPLACED = {"-q", "--quiet", "-U", "--upgrade", "-qU", "-Uq"}
MODEL_ASSIGN_RE = re.compile(r"""^\s*[A-Za-z_]\w*\s*=\s*["']ollama/(?P<model>[^"']+)["']""")
OLLAMA_MODEL_RE = re.compile(r"^[A-Za-z0-9._:/-]+$")
CELL_ID_RE = re.compile(r"^[a-zA-Z0-9-_]{1,64}$")
# The setup cell: the `%pip install` line that installs inspect-ai (other %pip cells stay as on main).
SETUP_PIP_MATCH = r"^\s*[%!]\s*pip\s+install\b.*\binspect-ai\b"
KNOWN_OPS = {"pip_install", "ollama_setup", "insert_before", "insert_after", "append", "add_text"}


class RuleError(Exception):
    """A rule cannot be applied to the current notebook on main."""


@dataclass
class Report:
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


# ---------------------------------------------------------------------------
# Notebook helpers
# ---------------------------------------------------------------------------

def cell_source(cell: dict) -> str:
    src = cell.get("source", "")
    return "".join(src) if isinstance(src, list) else src


def to_source_lines(text: str) -> list[str]:
    """Jupyter stores source as a list of lines that keep their trailing newline."""
    return text.splitlines(keepends=True)


def make_cell(cell_type: str, cell_id: str, text: str) -> dict:
    if cell_type == "code":
        return {"cell_type": "code", "execution_count": None, "id": cell_id,
                "metadata": {}, "outputs": [], "source": to_source_lines(text)}
    return {"cell_type": "markdown", "id": cell_id, "metadata": {}, "source": to_source_lines(text)}


def overlay_cell(cells_dir: Path, name: str) -> dict:
    path = cells_dir / name
    if not path.is_file():
        raise RuleError(f"overlay file colab/cells/{name} does not exist")
    if path.suffix == ".py":
        cell_type = "code"
    elif path.suffix == ".md":
        cell_type = "markdown"
    else:
        raise RuleError(f"overlay file {name}: use .py (code cell) or .md (markdown cell)")
    text = path.read_text(encoding="utf-8").rstrip("\n")
    cell_id = "colab-" + re.sub(r"[^a-zA-Z0-9-]", "-", path.stem) + "-" + path.suffix[1:]
    return make_cell(cell_type, cell_id[:64], text)


def find_cell(cells: list[dict], pattern: str, cell_type: str | None, what: str) -> int:
    """Index of the one cell on main whose source matches `pattern`."""
    try:
        regex = re.compile(pattern, re.MULTILINE)
    except re.error as e:
        raise RuleError(f"{what}: invalid regex {pattern!r}: {e}") from e
    hits = [i for i, c in enumerate(cells)
            if (cell_type is None or c.get("cell_type") == cell_type)
            and regex.search(cell_source(c))]
    if len(hits) != 1:
        kind = f"{cell_type} " if cell_type else ""
        found = "none" if not hits else f"{len(hits)} ({', '.join(f'cell {i}' for i in hits)})"
        raise RuleError(f"{what}: match {pattern!r} must select exactly one {kind}cell on main, "
                        f"found {found}. Update colab/rules.toml to the new notebook layout.")
    return hits[0]


def deep_merge(base: dict, extra: dict) -> dict:
    out = copy.deepcopy(base)
    for k, v in extra.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = deep_merge(out[k], v)
        else:
            out[k] = copy.deepcopy(v)
    return out


def package_name(spec: str) -> str:
    return re.split(r"[\s<>=!~;\[@]", spec, maxsplit=1)[0].lower().replace("_", "-")


# ---------------------------------------------------------------------------
# Cell transforms
# ---------------------------------------------------------------------------

def rewrite_pip_install(text: str, template: str, comment: str, extra: list[str]) -> str:
    """`%pip install -q a b` → quiet `pip install -q --upgrade a b <extra>` via subprocess.

    Lines other than the pip line (e.g. a `print("✅ Installed")`) are kept in place.
    """
    lines = text.splitlines()
    pip_idx = [i for i, line in enumerate(lines) if PIP_LINE_RE.match(line)]
    if len(pip_idx) != 1:
        raise RuleError(f"pip_install: expected exactly one `%pip install` line, found {len(pip_idx)}")
    i = pip_idx[0]
    args_text = PIP_LINE_RE.match(lines[i]).group("args")
    if args_text.rstrip().endswith("\\"):
        raise RuleError("pip_install: line continuations in `%pip install` are not supported")
    try:
        tokens = shlex.split(args_text, comments=True)
    except ValueError as e:
        raise RuleError(f"pip_install: cannot parse `%pip install{args_text}`: {e}") from e
    packages: list[str] = []
    for tok in tokens:
        if tok.startswith("-"):
            if tok not in PIP_FLAGS_REPLACED:
                raise RuleError(f"pip_install: unsupported pip flag {tok!r}; teach "
                                f"scripts/make_colab.py about it or drop it on main")
            continue
        if "$" in tok or "{" in tok:
            raise RuleError(f"pip_install: shell/IPython variable in package spec {tok!r}")
        packages.append(tok)
    if not packages:
        raise RuleError("pip_install: `%pip install` line has no packages")
    for spec in extra:
        name = package_name(spec)
        same = [k for k, p in enumerate(packages) if package_name(p) == name]
        if not same:
            packages.append(spec)
        elif packages[same[0]].strip().lower().replace("_", "-") == name:
            packages[same[0]] = spec  # main installs it unpinned: add the Colab pin in place
        else:
            raise RuleError(f"pip_install: main pins {packages[same[0]]!r} and colab/rules.toml adds "
                            f"{spec!r}; reconcile the two pins (edit `extra` in colab/rules.toml)")
    install = string.Template(template).substitute(
        comment=comment.strip("\n"),
        packages=", ".join(json.dumps(p, ensure_ascii=False) for p in packages),
    ).rstrip("\n")
    before = lines[:i]
    after = lines[i + 1:]
    while after and not after[0].strip():
        after.pop(0)
    out = before + install.splitlines() + ([""] + after if after else [])
    return "\n".join(out)


def rewrite_ollama_setup(text: str, template: str, intro: str) -> str:
    """Insert the in-Colab Ollama install before the first `X = "ollama/..."` line.

    The comment block directly above that line (local-setup advice on main) is replaced;
    every model named in an `X = "ollama/<model>"` assignment of the cell is pulled.
    """
    lines = text.splitlines()
    assign = [i for i, line in enumerate(lines) if MODEL_ASSIGN_RE.match(line)]
    if not assign:
        raise RuleError('ollama_setup: no `NAME = "ollama/<model>"` assignment in the cell; '
                        "if main's default is no longer Ollama, change this rule")
    models: list[str] = []
    for i in assign:
        m = MODEL_ASSIGN_RE.match(lines[i]).group("model")
        if not OLLAMA_MODEL_RE.match(m):
            raise RuleError(f"ollama_setup: unexpected Ollama model name {m!r}")
        if m not in models:
            models.append(m)
    first = assign[0]
    start = first
    while start > 0 and (not lines[start - 1].strip() or lines[start - 1].lstrip().startswith("#")):
        start -= 1
    setup = string.Template(template).substitute(
        intro=intro.strip("\n"),
        pulls="\n".join(f"!ollama pull {m}" for m in models),
    ).rstrip("\n")
    head = lines[:start]
    out = head + ([""] if head else []) + setup.splitlines() + [""] + lines[first:]
    return "\n".join(out)


def add_text(text: str, addition: str, after: str | None) -> str:
    addition = addition.strip("\n")
    if after is None:
        return text.rstrip("\n") + "\n\n" + addition
    lines = text.splitlines()
    regex = re.compile(after)
    hits = [i for i, line in enumerate(lines) if regex.search(line)]
    if len(hits) != 1:
        raise RuleError(f"add_text: `after` {after!r} must match exactly one line of the cell, "
                        f"found {len(hits)}")
    i = hits[0]
    return "\n".join(lines[:i + 1] + [""] + addition.splitlines() + lines[i + 1:])


# ---------------------------------------------------------------------------
# Notebook driver
# ---------------------------------------------------------------------------

def build_notebook(nb: dict, steps: list[dict], rules: dict, cells_dir: Path, name: str) -> dict:
    cells = nb["cells"]
    new_source: dict[int, str] = {}
    before: dict[int, list[dict]] = {}
    after: dict[int, list[dict]] = {}
    tail: list[dict] = []
    errors: list[str] = []

    pip_template = (cells_dir / "pip_install.py.tmpl").read_text(encoding="utf-8")
    ollama_template = (cells_dir / "ollama_setup.py.tmpl").read_text(encoding="utf-8")

    for n, step in enumerate(steps, 1):
        op = step.get("op")
        what = f"{name} step {n} ({op})"
        try:
            if op not in KNOWN_OPS:
                raise RuleError(f"unknown op {op!r}; known: {', '.join(sorted(KNOWN_OPS))}")
            if op == "append":
                tail.extend(overlay_cell(cells_dir, f) for f in step["files"])
                continue
            if op == "pip_install":
                idx = find_cell(cells, step.get("match", SETUP_PIP_MATCH), "code", what)
            elif op == "ollama_setup":
                idx = find_cell(cells, step["match"], "code", what)
            elif op == "add_text":
                idx = find_cell(cells, step["match"], step.get("cell_type", "markdown"), what)
            else:
                idx = find_cell(cells, step["match"], step.get("cell_type"), what)
            current = new_source.get(idx, cell_source(cells[idx]))
            if op == "pip_install":
                new_source[idx] = rewrite_pip_install(current, pip_template,
                                                      step.get("comment", ""), step.get("extra", []))
            elif op == "ollama_setup":
                new_source[idx] = rewrite_ollama_setup(current, ollama_template, step.get("intro", ""))
            elif op == "add_text":
                addition = (cells_dir / step["file"]).read_text(encoding="utf-8")
                new_source[idx] = add_text(current, addition, step.get("after"))
            elif op == "insert_before":
                before.setdefault(idx, []).extend(overlay_cell(cells_dir, f) for f in step["files"])
            elif op == "insert_after":
                after.setdefault(idx, []).extend(overlay_cell(cells_dir, f) for f in step["files"])
        except RuleError as e:
            errors.append(f"{what}: {e}" if not str(e).startswith(what) else str(e))
        except (KeyError, FileNotFoundError) as e:
            errors.append(f"{what}: missing {e}")
    if errors:
        raise RuleError("\n".join(errors))

    out_cells: list[dict] = []
    for i, cell in enumerate(cells):
        out_cells.extend(copy.deepcopy(before.get(i, [])))
        c = copy.deepcopy(cell)
        if i in new_source:
            c["source"] = to_source_lines(new_source[i])
        out_cells.append(c)
        out_cells.extend(copy.deepcopy(after.get(i, [])))
    out_cells.extend(copy.deepcopy(tail))

    ids = [c.get("id") for c in out_cells if "id" in c]
    dupes = sorted({x for x in ids if ids.count(x) > 1})
    if dupes:
        raise RuleError(f"{name}: duplicate cell ids after generation: {dupes} "
                        "(an overlay file is used twice, or main already has that id)")
    bad = [x for x in ids if not CELL_ID_RE.match(x)]
    if bad:
        raise RuleError(f"{name}: invalid cell ids {bad}")

    out = copy.deepcopy(nb)
    out["cells"] = out_cells
    out["metadata"] = deep_merge(nb.get("metadata", {}), rules.get("metadata", {}))
    return out


def dump_notebook(nb: dict) -> str:
    # Same layout as Jupyter / nbformat writes, so unchanged cells produce no diff.
    return json.dumps(nb, indent=1, ensure_ascii=False) + "\n"


def default_steps(nb: dict, rules: dict) -> list[dict]:
    pip_re = re.compile(SETUP_PIP_MATCH, re.MULTILINE)
    has_pip = any(c.get("cell_type") == "code" and pip_re.search(cell_source(c)) for c in nb["cells"])
    if not has_pip:
        return []
    return [{"op": "pip_install", "comment": rules.get("defaults", {}).get("pip_comment", "")}]


def generate(src: Path, rules_path: Path) -> tuple[dict[str, str], Report]:
    """Return {relative notebook path: generated JSON text} and the report."""
    report = Report()
    rules = tomllib.loads(rules_path.read_text(encoding="utf-8"))
    cells_dir = rules_path.parent / "cells"
    by_path = {}
    for entry in rules.get("notebook", []):
        if entry["path"] in by_path:
            report.errors.append(f"colab/rules.toml: {entry['path']} is listed twice")
        by_path[entry["path"]] = entry

    notebooks = sorted(p.name for p in src.glob("*.ipynb"))
    for missing in sorted(set(by_path) - set(notebooks)):
        report.errors.append(f"colab/rules.toml lists {missing}, which is not on main any more "
                             "(renamed or deleted?). Update or remove its [[notebook]] entry.")

    generated: dict[str, str] = {}
    for name in notebooks:
        try:
            nb = json.loads((src / name).read_text(encoding="utf-8"))
        except json.JSONDecodeError as e:
            report.errors.append(f"{name}: not valid JSON on main: {e}")
            continue
        if name in by_path:
            steps = by_path[name].get("step", [])
        else:
            steps = default_steps(nb, rules)
            report.warnings.append(f"{name} has no [[notebook]] entry in colab/rules.toml; only the "
                                   "default Colab metadata and pip rewrite were applied")
        try:
            generated[name] = dump_notebook(build_notebook(nb, steps, rules, cells_dir, name))
        except RuleError as e:
            report.errors.extend(str(e).splitlines())
    return generated, report


def annotate(kind: str, msg: str) -> str:
    if os.environ.get("GITHUB_ACTIONS") == "true":
        return f"::{kind}::{msg}"
    return f"{kind.upper()}: {msg}"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--src", type=Path, default=REPO_ROOT, help="checkout of main (default: this repo)")
    ap.add_argument("--rules", type=Path, default=None, help="rules file (default: <src>/colab/rules.toml)")
    group = ap.add_mutually_exclusive_group(required=True)
    group.add_argument("--out", type=Path, help="directory to write the generated notebooks to")
    group.add_argument("--check", action="store_true", help="generate in memory, write nothing")
    args = ap.parse_args(argv)

    src = args.src.resolve()
    rules_path = (args.rules or src / "colab" / "rules.toml").resolve()
    if args.out and args.out.resolve() == src:
        ap.error("--out must not be the source checkout: that would overwrite the notebooks on main")

    generated, report = generate(src, rules_path)
    for w in report.warnings:
        print(annotate("warning", w))
    for e in report.errors:
        print(annotate("error", e))
    if report.errors:
        print(f"make_colab: {len(report.errors)} error(s); nothing written.")
        return 1

    if args.out:
        args.out.mkdir(parents=True, exist_ok=True)
        for name, text in generated.items():
            (args.out / name).write_text(text, encoding="utf-8")
    digest = hashlib.sha256("".join(generated[k] for k in sorted(generated)).encode()).hexdigest()[:12]
    where = f"written to {args.out}" if args.out else "not written (--check)"
    print(f"make_colab: {len(generated)} notebook(s) generated, {where}; content digest {digest}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
