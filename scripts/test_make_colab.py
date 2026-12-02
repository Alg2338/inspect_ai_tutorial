"""Offline tests for scripts/make_colab.py (standard library only).

Run: python scripts/test_make_colab.py
"""
from __future__ import annotations

import json
import re
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import make_colab  # noqa: E402

REPO = Path(__file__).resolve().parents[1]
TEMPLATE_PIP = (REPO / "colab" / "cells" / "pip_install.py.tmpl").read_text(encoding="utf-8")
TEMPLATE_OLLAMA = (REPO / "colab" / "cells" / "ollama_setup.py.tmpl").read_text(encoding="utf-8")


def nb(*cells):
    return {"cells": [make_colab.make_cell(t, f"c{i}", s) for i, (t, s) in enumerate(cells)],
            "metadata": {"kernelspec": {"name": "python3"}}, "nbformat": 4, "nbformat_minor": 5}


class Sandbox:
    """A fake repo root with notebooks, colab/rules.toml and colab/cells/."""

    def __init__(self, notebooks: dict, rules: str, cells: dict | None = None):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        cdir = self.root / "colab" / "cells"
        cdir.mkdir(parents=True)
        (cdir / "pip_install.py.tmpl").write_text(TEMPLATE_PIP, encoding="utf-8")
        (cdir / "ollama_setup.py.tmpl").write_text(TEMPLATE_OLLAMA, encoding="utf-8")
        for name, text in (cells or {}).items():
            (cdir / name).write_text(text, encoding="utf-8")
        (self.root / "colab" / "rules.toml").write_text(textwrap.dedent(rules), encoding="utf-8")
        for name, content in notebooks.items():
            (self.root / name).write_text(json.dumps(content, indent=1), encoding="utf-8")

    def run(self):
        return make_colab.generate(self.root, self.root / "colab" / "rules.toml")

    def close(self):
        self.tmp.cleanup()


BASE_RULES = """
[metadata]
accelerator = "GPU"
colab = { gpuType = "T4", provenance = [] }

[defaults]
pip_comment = "# default comment"
"""


class PipInstall(unittest.TestCase):
    def rewrite(self, text, extra=()):
        return make_colab.rewrite_pip_install(text, TEMPLATE_PIP, "# c", list(extra))

    def test_adds_upgrade_and_keeps_other_lines(self):
        out = self.rewrite('%pip install -q inspect-ai openai\nprint("ok")')
        self.assertIn('"-q", "--upgrade",\n     "inspect-ai", "openai"]', out)
        self.assertTrue(out.endswith('\n\nprint("ok")'))
        self.assertNotIn("%pip", out)
        compile(out, "cell", "exec")

    def test_quoted_specs_flags_and_trailing_space(self):
        out = self.rewrite('%pip install -qU "inspect-ai>=0.3" openai   ')
        self.assertIn('"inspect-ai>=0.3", "openai"]', out)

    def test_extra_pins_unpinned_package_in_place(self):
        out = self.rewrite("%pip install -q inspect-ai openai", ["inspect-ai>=0.3.239", "fsspec<=1"])
        self.assertIn('"inspect-ai>=0.3.239", "openai", "fsspec<=1"]', out)

    def test_conflicting_pins_fail(self):
        with self.assertRaisesRegex(make_colab.RuleError, "reconcile"):
            self.rewrite("%pip install -q inspect-ai fsspec<2", ["fsspec<=1"])

    def test_unknown_flag_fails(self):
        with self.assertRaisesRegex(make_colab.RuleError, "unsupported pip flag '-r'"):
            self.rewrite("%pip install -r requirements.txt")

    def test_two_pip_lines_fail(self):
        with self.assertRaisesRegex(make_colab.RuleError, "exactly one"):
            self.rewrite("%pip install a\n%pip install b")

    def test_line_continuation_fails(self):
        with self.assertRaisesRegex(make_colab.RuleError, "continuation"):
            self.rewrite("%pip install a \\\n  b")

    def test_variables_fail(self):
        with self.assertRaisesRegex(make_colab.RuleError, "variable"):
            self.rewrite("%pip install $PKG")


class OllamaSetup(unittest.TestCase):
    def rewrite(self, text):
        return make_colab.rewrite_ollama_setup(text, TEMPLATE_OLLAMA, "# intro")

    def test_replaces_comment_block_and_pulls_every_model_once(self):
        src = ("import x\n\n# Configure models\n# Examples: 'ollama/llama3.2'\n\n"
               'A = "ollama/m:1b"  # weak\nB = "ollama/m:3b"\nC = "ollama/m:1b"\nprint(A)')
        out = self.rewrite(src)
        self.assertTrue(out.startswith("import x\n\n# intro\n"))
        self.assertNotIn("Configure models", out)
        self.assertEqual(re.findall(r"^!ollama pull (\S+)$", out, re.M), ["m:1b", "m:3b"])
        self.assertIn('\n\nA = "ollama/m:1b"  # weak\n', out)

    def test_models_in_comments_are_not_pulled(self):
        out = self.rewrite('# e.g. X = "ollama/huge:70b"\nX = "ollama/small:1b"')
        self.assertEqual(re.findall(r"^!ollama pull (\S+)$", out, re.M), ["small:1b"])

    def test_no_ollama_default_fails(self):
        with self.assertRaisesRegex(make_colab.RuleError, "no longer Ollama"):
            self.rewrite('MODEL = "openai/gpt-4o-mini"')

    def test_strange_model_name_fails(self):
        with self.assertRaisesRegex(make_colab.RuleError, "unexpected Ollama model name"):
            self.rewrite('MODEL = "ollama/x; rm -rf /"')


class Notebooks(unittest.TestCase):
    def setUp(self):
        self.main = nb(("markdown", "## Setup\nFirst line.\nSecond line."),
                       ("code", "%pip install -q inspect-ai\nprint('ok')"),
                       ("code", 'MODEL = "ollama/m:3b"'),
                       ("markdown", "## Results"))

    def sandbox(self, rules, cells=None, notebooks=None):
        sb = Sandbox(notebooks or {"t.ipynb": self.main}, BASE_RULES + rules, cells)
        self.addCleanup(sb.close)
        return sb

    def test_full_rule_set(self):
        sb = self.sandbox("""
        [[notebook]]
        path = "t.ipynb"
        [[notebook.step]]
        op = "add_text"
        match = '^## Setup'
        after = '^First line'
        file = "note.md"
        [[notebook.step]]
        op = "pip_install"
        [[notebook.step]]
        op = "ollama_setup"
        match = '^MODEL ='
        [[notebook.step]]
        op = "insert_after"
        match = '^MODEL ='
        files = ["extra.py"]
        [[notebook.step]]
        op = "insert_before"
        match = '^## Results'
        files = ["before.md"]
        [[notebook.step]]
        op = "append"
        files = ["tail.md"]
        """, {"note.md": "> Colab note\n", "extra.py": "# optional\n",
              "before.md": "Before\n", "tail.md": "Tail\n"})
        generated, report = sb.run()
        self.assertEqual(report.errors, [])
        out = json.loads(generated["t.ipynb"])
        srcs = [make_colab.cell_source(c) for c in out["cells"]]
        self.assertEqual(srcs[0], "## Setup\nFirst line.\n\n> Colab note\nSecond line.")
        self.assertIn("--upgrade", srcs[1])
        self.assertIn("!ollama pull m:3b", srcs[2])
        self.assertEqual(srcs[3:], ["# optional", "Before", "## Results", "Tail"])
        self.assertEqual([c["id"] for c in out["cells"]],
                         ["c0", "c1", "c2", "colab-extra-py", "colab-before-md", "c3", "colab-tail-md"])
        self.assertEqual(out["metadata"]["accelerator"], "GPU")
        self.assertEqual(out["metadata"]["colab"]["gpuType"], "T4")
        self.assertEqual(out["metadata"]["kernelspec"], {"name": "python3"})
        self.assertEqual(out["cells"][3]["outputs"], [])

    def test_anchor_missing_or_ambiguous_fails_with_location(self):
        sb = self.sandbox("""
        [[notebook]]
        path = "t.ipynb"
        [[notebook.step]]
        op = "insert_after"
        match = '^## Gone'
        files = ["x.md"]
        [[notebook.step]]
        op = "insert_after"
        match = '^##'
        cell_type = "markdown"
        files = ["x.md"]
        """, {"x.md": "x"})
        _, report = sb.run()
        self.assertEqual(len(report.errors), 2)
        self.assertIn("t.ipynb step 1 (insert_after)", report.errors[0])
        self.assertIn("found none", report.errors[0])
        self.assertIn("found 2 (cell 0, cell 3)", report.errors[1])

    def test_missing_overlay_file_and_unknown_op_fail(self):
        sb = self.sandbox("""
        [[notebook]]
        path = "t.ipynb"
        [[notebook.step]]
        op = "append"
        files = ["nope.md"]
        [[notebook.step]]
        op = "delete_everything"
        """)
        _, report = sb.run()
        self.assertTrue(any("nope.md does not exist" in e for e in report.errors))
        self.assertTrue(any("unknown op 'delete_everything'" in e for e in report.errors))

    def test_same_overlay_twice_is_a_duplicate_id(self):
        sb = self.sandbox("""
        [[notebook]]
        path = "t.ipynb"
        [[notebook.step]]
        op = "append"
        files = ["x.md", "x.md"]
        """, {"x.md": "x"})
        _, report = sb.run()
        self.assertTrue(any("duplicate cell ids" in e for e in report.errors))

    def test_new_notebook_on_main_gets_defaults_with_warning(self):
        sb = self.sandbox("", notebooks={"new.ipynb": self.main})
        generated, report = sb.run()
        self.assertEqual(report.errors, [])
        self.assertTrue(any("new.ipynb has no [[notebook]] entry" in w for w in report.warnings))
        out = json.loads(generated["new.ipynb"])
        self.assertIn("--upgrade", make_colab.cell_source(out["cells"][1]))
        self.assertIn("# default comment", make_colab.cell_source(out["cells"][1]))
        self.assertEqual(out["metadata"]["accelerator"], "GPU")

    def test_rules_for_deleted_notebook_fail(self):
        sb = self.sandbox("""
        [[notebook]]
        path = "renamed.ipynb"
        """)
        _, report = sb.run()
        self.assertTrue(any("renamed.ipynb, which is not on main" in e for e in report.errors))

    def test_invalid_json_on_main_fails(self):
        sb = self.sandbox("")
        (sb.root / "broken.ipynb").write_text("{", encoding="utf-8")
        _, report = sb.run()
        self.assertTrue(any("broken.ipynb: not valid JSON" in e for e in report.errors))

    def test_out_must_not_be_source(self):
        with self.assertRaises(SystemExit):
            make_colab.main(["--src", str(REPO), "--out", str(REPO)])


class RealRepository(unittest.TestCase):
    """The rules in colab/ apply cleanly to the notebooks in this checkout."""

    def test_current_main_generates(self):
        generated, report = make_colab.generate(REPO, REPO / "colab" / "rules.toml")
        self.assertEqual(report.errors, [])
        self.assertEqual(sorted(generated), sorted(p.name for p in REPO.glob("*.ipynb")))
        for name, text in generated.items():
            out = json.loads(text)
            srcs = [make_colab.cell_source(c) for c in out["cells"]]
            joined = "\n".join(srcs)
            self.assertEqual(out["metadata"]["colab"]["gpuType"], "T4", name)
            self.assertIn('"--upgrade"', joined, name)
            self.assertNotRegex(joined, r"(?m)^%pip install -q inspect-ai\b", name)
            self.assertIn("!ollama pull ", joined, name)
            self.assertIn("google.colab import userdata", joined, name)
            self.assertIn("files.download(\"inspect_logs.zip\")", joined, name)
            for c in out["cells"]:
                if c["cell_type"] == "code" and c["id"].startswith("colab-"):
                    compile(make_colab.cell_source(c).replace("!", "#"), name, "exec")


if __name__ == "__main__":
    unittest.main(verbosity=1)
