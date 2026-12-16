"""Offline end-to-end tests for scripts/sync_colab.py.

Builds a throwaway "GitHub": a bare git repository (with an optional pre-receive hook that
rejects direct pushes to `colab`, like branch protection) and a fake `gh` that keeps pull
requests in a JSON file. Then runs the real sync script against it.

Run: python scripts/test_sync_colab.py
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPTS))
import sync_colab  # noqa: E402

FAKE_GH = r'''#!/usr/bin/env python3
import json, os, sys
state_path = os.environ["FAKE_GH_STATE"]
state = json.load(open(state_path))
args = sys.argv[1:]
if "--repo" in args:
    i = args.index("--repo"); del args[i:i + 2]
def opt(name, default=None):
    return args[args.index(name) + 1] if name in args else default
def save():
    json.dump(state, open(state_path, "w"), indent=1)
state["calls"].append(args[:2])
if args[:2] == ["pr", "list"]:
    base = opt("--base")
    print(json.dumps([{"number": p["number"], "headRefName": p["head"], "url": p["url"]}
                      for p in state["prs"] if p["state"] == "open" and p["base"] == base]))
elif args[:2] == ["pr", "create"]:
    n = len(state["prs"]) + 1
    pr = {"number": n, "base": opt("--base"), "head": opt("--head"), "title": opt("--title"),
          "body": open(opt("--body-file")).read(), "state": "open", "url": f"https://example/pull/{n}",
          "comments": []}
    state["prs"].append(pr); save(); print(pr["url"])
elif args[:2] == ["pr", "edit"]:
    pr = state["prs"][int(args[2]) - 1]
    pr["title"] = opt("--title"); pr["body"] = open(opt("--body-file")).read(); save()
elif args[:2] == ["pr", "close"]:
    pr = state["prs"][int(args[2]) - 1]; pr["state"] = "closed"; pr["comments"].append(opt("--comment")); save()
elif args[:2] == ["pr", "comment"]:
    state["prs"][int(args[2]) - 1]["comments"].append(opt("--body")); save()
elif args[:3] == ["api", "-X", "POST"] and args[3].endswith("/check-runs"):
    state["check_runs"].append(json.load(open(opt("--input")))); save()
elif args[0] == "api" and "/check-runs" in args[1] and state.get("check_query_fails"):
    print("null"); sys.exit(1)  # like gh on an API error with --jq
elif args[0] == "api" and "/check-runs" in args[1]:
    sha = args[1].split("/commits/")[1].split("/")[0]
    print(sum(1 for c in state["check_runs"] if c["head_sha"] == sha))
else:
    sys.exit(f"fake gh: unsupported {args}")
'''

# Like GitHub: `colab` may be protected, and a push made with GITHUB_TOKEN (BOT_PUSH=1, set only
# while the sync script runs) may not add commits that create or change workflow files.
PROTECT_HOOK = """#!/bin/sh
while read old new ref; do
  if [ "$ref" = "refs/heads/colab" ] && [ -e "$GIT_DIR/protected" ]; then
    echo "remote: error: GH006: Protected branch update failed for refs/heads/colab." >&2
    exit 1
  fi
  if [ "$BOT_PUSH" = "1" ] && [ "$new" != "0000000000000000000000000000000000000000" ]; then
    for c in $(git rev-list "$new" --not --all); do
      for p in $(git rev-list --parents -n 1 "$c" | cut -d' ' -f2-); do
        if [ -n "$(git diff --name-only "$p" "$c" -- .github/workflows)" ]; then
          echo "! [remote rejected] (refusing to allow a GitHub App to create or update workflow without workflows permission)" >&2
          exit 1
        fi
      done
    done
  fi
done
"""


def nb(*sources):
    return {"cells": [{"cell_type": "code", "execution_count": None, "id": f"c{i}", "metadata": {},
                       "outputs": [], "source": s} for i, s in enumerate(sources)],
            "metadata": {}, "nbformat": 4, "nbformat_minor": 5}


class World:
    def __init__(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.remote = root / "remote.git"
        self.work = root / "work"
        self.gen = root / "gen"
        self.gh = root / "gh"
        self.state = root / "gh-state.json"
        self.env = {**os.environ,
                    "GIT_AUTHOR_NAME": "Maintainer", "GIT_AUTHOR_EMAIL": "m@example.com",
                    "GIT_COMMITTER_NAME": "Maintainer", "GIT_COMMITTER_EMAIL": "m@example.com",
                    "FAKE_GH_STATE": str(self.state), "FAKE_GH_REMOTE": str(self.remote)}
        for k in ("GITHUB_ACTIONS", "GITHUB_STEP_SUMMARY", "GITHUB_RUN_ID", "COLAB_SYNC_MODE"):
            self.env.pop(k, None)
        self.gh.write_text(FAKE_GH)
        self.gh.chmod(0o755)
        self.state.write_text(json.dumps({"prs": [], "calls": [], "check_runs": []}))
        self.sh("git", "init", "-q", "--bare", "-b", "main", str(self.remote))
        (self.remote / "hooks" / "pre-receive").write_text(PROTECT_HOOK)
        (self.remote / "hooks" / "pre-receive").chmod(0o755)
        self.sh("git", "clone", "-q", str(self.remote), str(self.work))
        self.git("checkout", "-q", "-b", "main")
        self.write("a.ipynb", nb("print(1)"))
        self.write("README.md", "readme\n")
        (self.work / ".github" / "workflows").mkdir(parents=True)
        self.write(".github/workflows/ci.yml", "on: push\n")
        self.commit("main: initial")
        self.git("push", "-q", "origin", "main")
        # A hand-made colab branch with history that predates the generator.
        self.git("checkout", "-q", "-b", "colab")
        self.write("a.ipynb", nb("print('colab by hand')"))
        self.commit("colab: hand edit")
        self.git("push", "-q", "origin", "colab")
        self.git("checkout", "-q", "main")

    # helpers
    def sh(self, *cmd, cwd=None, check=True):
        p = subprocess.run(cmd, cwd=cwd, env=self.env, capture_output=True, text=True)
        if check and p.returncode:
            raise AssertionError(f"{cmd} failed: {p.stderr}")
        return p.stdout.strip()

    def git(self, *args, check=True):
        return self.sh("git", *args, cwd=self.work, check=check)

    def rgit(self, *args):
        return self.sh("git", "--git-dir", str(self.remote), *args)

    def write(self, name, content):
        text = json.dumps(content, indent=1) + "\n" if isinstance(content, dict) else content
        (self.work / name).write_text(text)

    def commit(self, msg):
        self.git("add", "-A")
        self.git("commit", "-q", "-m", msg)

    def advance_main(self, source):
        self.git("checkout", "-q", "main")
        self.write("a.ipynb", nb(source))
        self.commit(f"main: {source}")
        self.git("push", "-q", "origin", "main")

    def protect(self, on=True):
        p = self.remote / "protected"
        p.touch() if on else p.unlink(missing_ok=True)

    def generate(self):
        """Stand-in for make_colab.py: the colab version of a.ipynb = main + a marker cell."""
        self.git("checkout", "-q", "main")
        self.git("pull", "-q", "--ff-only", "origin", "main")
        main_nb = json.loads((self.work / "a.ipynb").read_text())
        main_nb["cells"].append({"cell_type": "markdown", "id": "colab-x", "metadata": {},
                                 "source": "Colab only"})
        main_nb["metadata"] = {"accelerator": "GPU"}
        self.gen.mkdir(exist_ok=True)
        (self.gen / "a.ipynb").write_text(json.dumps(main_nb, indent=1) + "\n")

    def sync(self, mode="pr", extra=()):
        self.generate()
        old = os.getcwd()
        os.chdir(self.work)
        saved_env = dict(os.environ)
        os.environ.clear()
        os.environ.update(self.env)
        os.environ["BOT_PUSH"] = "1"
        try:
            return sync_colab.main(["--generated", str(self.gen), "--mode", mode, "--repo", "o/r",
                                    "--gh", str(self.gh), *extra])
        finally:
            os.environ.clear()
            os.environ.update(saved_env)
            os.chdir(old)

    def gh_state(self):
        return json.loads(self.state.read_text())

    def open_prs(self):
        return [p for p in self.gh_state()["prs"] if p["state"] == "open"]

    def remote_sha(self, branch):
        return self.rgit("rev-parse", f"refs/heads/{branch}")

    def remote_file(self, branch, name="a.ipynb"):
        return self.rgit("show", f"refs/heads/{branch}:{name}")

    def merge_pr(self, pr):
        """Maintainer merges the sync PR with a merge commit (like the GitHub button)."""
        self.git("fetch", "-q", "origin")
        self.git("checkout", "-q", "-B", "merge-tmp", "origin/colab")
        self.git("merge", "-q", "--no-ff", "-m", f"Merge pull request #{pr['number']}", f"origin/{pr['head']}")
        self.protect(False)
        self.git("push", "-q", "origin", "merge-tmp:colab")
        state = self.gh_state()
        state["prs"][pr["number"] - 1]["state"] = "merged"
        self.state.write_text(json.dumps(state))
        self.git("checkout", "-q", "main")

    def close(self):
        self.tmp.cleanup()


class SyncFlow(unittest.TestCase):
    def setUp(self):
        self.w = World()
        self.addCleanup(self.w.close)

    def assert_fast_forward(self, old, new):
        self.assertEqual(self.w.rgit("merge-base", old, new), old, "history was rewritten")

    def test_bootstrap_update_merge_and_idempotence(self):
        w = self.w
        w.protect()
        colab_before = w.remote_sha("colab")

        # 1. First sync: colab has hand-made history -> PR (never a push), flagged for review.
        self.assertEqual(w.sync(), 0)
        self.assertEqual(w.remote_sha("colab"), colab_before)
        prs = w.open_prs()
        self.assertEqual(len(prs), 1)
        pr = prs[0]
        self.assertTrue(pr["head"].startswith("automation/colab-sync-"))
        self.assertIn("first sync", pr["body"])
        self.assertIn("Colab only", w.remote_file(pr["head"]))
        self.assertIn("print(1)", w.remote_file(pr["head"]))
        head1 = w.remote_sha(pr["head"])
        self.assert_fast_forward(colab_before, head1)
        runs = w.gh_state()["check_runs"]
        self.assertEqual([(c["name"], c["head_sha"], c["conclusion"]) for c in runs],
                         [("notebooks", head1, "success")])

        # 2. Rerun with nothing new: no new PR, no new commit, no second check run.
        self.assertEqual(w.sync(), 0)
        self.assertEqual(len(w.gh_state()["prs"]), 1)
        self.assertEqual(w.remote_sha(pr["head"]), head1)
        self.assertEqual(len(w.gh_state()["check_runs"]), 1)

        # 3. main moves while the PR is open: the same PR gets a fast-forward commit.
        w.advance_main("print(2)")
        self.assertEqual(w.sync(), 0)
        self.assertEqual(len(w.gh_state()["prs"]), 1)
        head2 = w.remote_sha(pr["head"])
        self.assert_fast_forward(head1, head2)
        self.assertIn("print(2)", w.remote_file(pr["head"]))
        self.assertIn("(", w.open_prs()[0]["title"])
        self.assertEqual([c["head_sha"] for c in w.gh_state()["check_runs"]], [head1, head2])

        # 4. Maintainer merges; the next sync has nothing to do.
        w.merge_pr(w.open_prs()[0])
        w.protect()
        merged = w.remote_sha("colab")
        merged_branch = w.gh_state()["prs"][0]["head"]
        self.assertEqual(w.sync(), 0)
        self.assertEqual(w.remote_sha("colab"), merged)
        self.assertEqual(w.open_prs(), [])
        # ... except deleting the merged PR's bot branch.
        self.assertEqual(w.rgit("branch", "--list", merged_branch), "")

        # 5. main moves again: a new PR, and this time no "hand edits" warning.
        w.advance_main("print(3)")
        self.assertEqual(w.sync(), 0)
        prs = w.open_prs()
        self.assertEqual(len(prs), 1)
        self.assertNotIn("WARNING", prs[0]["body"])
        self.assert_fast_forward(merged, w.remote_sha(prs[0]["head"]))

    def test_push_mode_fast_forwards_and_falls_back_when_protected(self):
        w = self.w
        # Bootstrap through a PR (hand-made history), then merge it.
        self.assertEqual(w.sync(mode="push"), 0)
        self.assertEqual(len(w.open_prs()), 1)
        w.merge_pr(w.open_prs()[0])

        # Unprotected: direct fast-forward push, no PR.
        w.advance_main("print(2)")
        before = w.remote_sha("colab")
        self.assertEqual(w.sync(mode="push"), 0)
        self.assertEqual(w.open_prs(), [])
        self.assert_fast_forward(before, w.remote_sha("colab"))
        self.assertIn("print(2)", w.remote_file("colab"))

        # Protected: the push is rejected and a PR is opened instead.
        w.protect()
        w.advance_main("print(3)")
        before = w.remote_sha("colab")
        self.assertEqual(w.sync(mode="push"), 0)
        self.assertEqual(w.remote_sha("colab"), before)
        self.assertEqual(len(w.open_prs()), 1)
        self.assertIn("print(3)", w.remote_file(w.open_prs()[0]["head"]))

    def test_hand_edit_on_colab_is_never_overwritten_silently(self):
        w = self.w
        self.assertEqual(w.sync(mode="push"), 0)
        w.merge_pr(w.open_prs()[0])
        # Someone edits colab by hand after the generated commit.
        w.git("fetch", "-q", "origin")
        w.git("checkout", "-q", "-B", "edit", "origin/colab")
        w.write("COLAB_NOTE.md", "manual\n")
        w.commit("hand edit on colab")
        w.git("push", "-q", "origin", "edit:colab")
        edited = w.remote_sha("colab")
        w.advance_main("print(2)")
        self.assertEqual(w.sync(mode="push"), 0)
        self.assertEqual(w.remote_sha("colab"), edited, "push mode must not overwrite hand edits")
        body = w.open_prs()[0]["body"]
        self.assertIn("COLAB_NOTE.md", body)
        self.assertIn("WARNING", body)

    def test_human_commit_on_sync_branch_stops_the_update(self):
        w = self.w
        self.assertEqual(w.sync(), 0)
        pr = w.open_prs()[0]
        w.git("fetch", "-q", "origin")
        w.git("checkout", "-q", "-B", "fix", f"origin/{pr['head']}")
        w.write("FIX.md", "fix\n")
        w.commit("maintainer fix on sync branch")
        w.git("push", "-q", "origin", f"fix:{pr['head']}")
        human = w.remote_sha(pr["head"])
        w.advance_main("print(2)")
        self.assertEqual(w.sync(), 1)
        self.assertEqual(w.remote_sha(pr["head"]), human)
        self.assertTrue(any("not made by the generator" in c for c in w.gh_state()["prs"][0]["comments"]))
        # The maintainer closes that PR and reruns: a fresh PR, and the human branch is kept.
        state = w.gh_state()
        state["prs"][0]["state"] = "closed"
        w.state.write_text(json.dumps(state))
        self.assertEqual(w.sync(), 0)
        self.assertEqual(w.remote_sha(pr["head"]), human)
        self.assertEqual(len(w.open_prs()), 1)
        self.assertNotEqual(w.open_prs()[0]["head"], pr["head"])

    def test_check_run_is_posted_when_the_lookup_fails(self):
        w = self.w
        state = w.gh_state()
        state["check_query_fails"] = True
        w.state.write_text(json.dumps(state))
        self.assertEqual(w.sync(), 0)
        self.assertEqual(len(w.gh_state()["check_runs"]), 1)

    def test_dry_run_changes_nothing(self):
        w = self.w
        w.protect()
        refs_before = w.rgit("for-each-ref")
        self.assertEqual(w.sync(extra=["--dry-run"]), 0)
        self.assertEqual(w.rgit("for-each-ref"), refs_before)
        self.assertEqual(w.gh_state()["prs"], [])
        self.assertEqual(w.gh_state()["check_runs"], [])
        # A merged sync branch is only reported, not deleted, in a dry run.
        self.assertEqual(w.sync(), 0)
        w.merge_pr(w.open_prs()[0])
        refs_before = w.rgit("for-each-ref")
        self.assertEqual(w.sync(extra=["--dry-run"]), 0)
        self.assertEqual(w.rgit("for-each-ref"), refs_before)

    def test_stale_sync_pr_is_closed_when_colab_already_matches(self):
        w = self.w
        self.assertEqual(w.sync(), 0)
        pr = w.open_prs()[0]
        # Someone fast-forwards colab to the generated content by other means.
        w.git("fetch", "-q", "origin")
        w.git("push", "-q", "origin", f"origin/{pr['head']}:refs/heads/colab")
        self.assertEqual(w.sync(), 0)
        self.assertEqual(w.open_prs(), [])
        self.assertIn("no longer needed", w.gh_state()["prs"][0]["comments"][0])

    def test_workflow_files_on_colab_are_kept_and_drift_is_reported(self):
        w = self.w
        self.assertEqual(w.sync(mode="push"), 0)
        w.merge_pr(w.open_prs()[0])
        colab_ci = w.remote_file("colab", ".github/workflows/ci.yml")
        # main changes and adds workflows; GITHUB_TOKEN could not push that to colab.
        w.git("checkout", "-q", "main")
        w.write(".github/workflows/ci.yml", "on: [push, pull_request]\n")
        w.write(".github/workflows/new.yml", "on: push\n")
        w.write("a.ipynb", nb("print(2)"))
        w.commit("main: new workflows")
        w.git("push", "-q", "origin", "main")
        before = w.remote_sha("colab")
        self.assertEqual(w.sync(mode="push"), 0)
        self.assert_fast_forward(before, w.remote_sha("colab"))
        self.assertIn("print(2)", w.remote_file("colab"))
        self.assertEqual(w.remote_file("colab", ".github/workflows/ci.yml"), colab_ci)
        self.assertNotIn("new.yml", w.rgit("ls-tree", "-r", "--name-only", "refs/heads/colab"))
        # Protected: the PR says which workflow files differ.
        w.protect()
        w.advance_main("print(3)")
        self.assertEqual(w.sync(), 0)
        body = w.open_prs()[0]["body"]
        self.assertIn(".github/workflows/new.yml", body)
        self.assertNotIn("WARNING", body)

    def test_workflow_edit_on_colab_is_not_a_hand_edit(self):
        w = self.w
        self.assertEqual(w.sync(mode="push"), 0)
        w.merge_pr(w.open_prs()[0])
        w.git("fetch", "-q", "origin")
        w.git("checkout", "-q", "-B", "edit", "origin/colab")
        w.write(".github/workflows/ci.yml", "on: workflow_dispatch\n")
        w.commit("maintainer updates colab workflow")
        w.git("push", "-q", "origin", "edit:colab")
        w.advance_main("print(2)")
        self.assertEqual(w.sync(mode="push"), 0)
        self.assertEqual(w.open_prs(), [], "a workflow edit on colab must not force a review PR")
        self.assertEqual(w.remote_file("colab", ".github/workflows/ci.yml"), "on: workflow_dispatch")

    def test_colab_moving_under_an_open_sync_pr_replaces_it(self):
        w = self.w
        self.assertEqual(w.sync(), 0)
        old_pr = w.open_prs()[0]
        # A maintainer changes a workflow on colab while the sync PR is open.
        w.git("fetch", "-q", "origin")
        w.git("checkout", "-q", "-B", "edit", "origin/colab")
        w.write(".github/workflows/ci.yml", "on: workflow_dispatch\n")
        w.commit("maintainer updates colab workflow")
        w.git("push", "-q", "origin", "edit:colab")
        colab_now = w.remote_sha("colab")
        w.advance_main("print(2)")
        self.assertEqual(w.sync(), 0)
        prs = w.open_prs()
        self.assertEqual(len(prs), 1)
        self.assertNotEqual(prs[0]["number"], old_pr["number"])
        self.assertIn("has moved", w.gh_state()["prs"][old_pr["number"] - 1]["comments"][0])
        self.assert_fast_forward(colab_now, w.remote_sha(prs[0]["head"]))
        self.assertEqual(w.remote_file(prs[0]["head"], ".github/workflows/ci.yml"), "on: workflow_dispatch")

    def test_missing_colab_branch_is_created(self):
        w = self.w
        w.rgit("update-ref", "-d", "refs/heads/colab")
        w.git("fetch", "-q", "--prune", "origin")
        self.assertEqual(w.sync(), 0)
        self.assertIn("Colab only", w.remote_file("colab"))

    def test_generated_file_not_on_main_is_rejected(self):
        w = self.w
        w.generate()
        (w.gen / "ghost.ipynb").write_text("{}\n")
        old = os.getcwd()
        os.chdir(w.work)
        try:
            rc = sync_colab.main(["--generated", str(w.gen), "--repo", "o/r", "--gh", str(w.gh), "--no-fetch"])
        finally:
            os.chdir(old)
        self.assertEqual(rc, 1)
        self.assertEqual(w.open_prs(), [])


if __name__ == "__main__":
    unittest.main(verbosity=1)
