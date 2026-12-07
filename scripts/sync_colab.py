"""Publish generated Colab notebooks to the `colab` branch without ever force-pushing.

Run by .github/workflows/colab-sync.yml after scripts/make_colab.py has written the
generated notebooks to a directory. The commit for `colab` is built with git plumbing:
the tree of the source commit on main with every notebook replaced by its generated
version. So `colab` = `main` + Colab overlay, and it is never edited by hand.

Publishing (all fast-forward, no --force anywhere):
  * Nothing to do if `colab` already has exactly that tree; a stale open sync PR is closed.
  * Mode `pr` (default, required while `colab` is a protected branch): push the commit to
    a bot branch `automation/colab-sync-<sha>` and open ONE pull request into `colab`.
    While that PR is open, later runs add commits to the same branch and update the PR,
    so there are never duplicate sync PRs. Pushes by GITHUB_TOKEN do not run
    `pull_request` workflows on the sync PR (GitHub at most lists them as awaiting
    approval), so the workflow reports the required `notebooks` check
    itself (a check run on the sync commit, from the check_notebooks.py run it just did).
  * Bot branches of merged or closed sync PRs are deleted on the next run (unless a human
    commit sits on top).
  * Mode `push`: fast-forward `colab` directly. Falls back to a PR when `colab` has
    changes the generator did not make, when a sync PR is already open, or when the
    push is rejected (branch protection, or `colab` moved meanwhile).

Hand edits on `colab` are detected (the tree of `colab` differs from the last generated
commit). They are never overwritten silently: the sync goes through a PR whose body lists
the affected files, so a maintainer reviews it.

`.github/workflows/` is never changed on `colab`: GITHUB_TOKEN may not push commits that
touch workflow files, so `colab` keeps its own copies and a difference from main is reported.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

TRAILER = "Colab-Sync-Source:"
BOT_NAME = "github-actions[bot]"
BOT_EMAIL = "41898282+github-actions[bot]@users.noreply.github.com"
CHECK_NAME = "notebooks"
# GITHUB_TOKEN may not create or change workflow files (GitHub refuses such pushes without the
# `workflows` permission, which Actions tokens cannot have). So `colab` keeps its own copy of
# this directory and the sync never touches it; a difference from main is reported instead.
FROZEN_PREFIX = ".github/workflows/"


class SyncError(Exception):
    pass


def log(kind: str, msg: str) -> None:
    if os.environ.get("GITHUB_ACTIONS") == "true" and kind in ("error", "warning", "notice"):
        print(f"::{kind}::{msg}", flush=True)
    else:
        print(f"[{kind}] {msg}", flush=True)


def summary(md: str) -> None:
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a", encoding="utf-8") as f:
            f.write(md + "\n")


class Repo:
    def __init__(self, remote: str, gh: str, repo: str | None, dry_run: bool):
        self.remote, self.gh, self.repo, self.dry_run = remote, gh, repo, dry_run

    # -- git ---------------------------------------------------------------
    def git(self, *args: str, env: dict | None = None, check: bool = True) -> subprocess.CompletedProcess:
        full_env = {**os.environ, **(env or {})}
        proc = subprocess.run(["git", *args], capture_output=True, text=True, env=full_env)
        if check and proc.returncode:
            raise SyncError(f"git {' '.join(args)} failed: {proc.stderr.strip()}")
        return proc

    def rev(self, ref: str) -> str | None:
        proc = self.git("rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}", check=False)
        return proc.stdout.strip() or None

    def tree_of(self, sha: str) -> str:
        return self.git("rev-parse", f"{sha}^{{tree}}").stdout.strip()

    def message(self, sha: str) -> str:
        return self.git("log", "-1", "--format=%B", sha).stdout

    def is_ancestor(self, a: str, b: str) -> bool:
        return self.git("merge-base", "--is-ancestor", a, b, check=False).returncode == 0

    def fetch(self) -> None:
        self.git("fetch", "--prune", self.remote, f"+refs/heads/*:refs/remotes/{self.remote}/*")

    def build_tree(self, source_sha: str, generated: Path, frozen_from: str | None) -> str:
        """main's tree with generated notebooks; FROZEN_PREFIX taken from `frozen_from`."""
        with tempfile.TemporaryDirectory() as tmp:
            env = {"GIT_INDEX_FILE": str(Path(tmp) / "index")}
            self.git("read-tree", source_sha, env=env)
            if frozen_from:
                for path in self.git("ls-files", "--", FROZEN_PREFIX, env=env).stdout.splitlines():
                    self.git("update-index", "--force-remove", "--", path, env=env)
                for line in self.git("ls-tree", "-r", frozen_from, "--", FROZEN_PREFIX).stdout.splitlines():
                    meta, path = line.split("\t", 1)
                    mode, _type, sha = meta.split()
                    self.git("update-index", "--add", "--cacheinfo", f"{mode},{sha},{path}", env=env)
            names = sorted(p.name for p in generated.glob("*.ipynb"))
            if not names:
                raise SyncError(f"no generated notebooks in {generated}")
            for name in names:
                if not self.git("ls-tree", source_sha, "--", name).stdout.strip():
                    raise SyncError(f"generated {name} does not exist on main at {source_sha[:7]}")
                blob = self.git("hash-object", "-w", str(generated / name)).stdout.strip()
                self.git("update-index", "--cacheinfo", f"100644,{blob},{name}", env=env)
            return self.git("write-tree", env=env).stdout.strip()

    def commit_tree(self, tree: str, parents: list[str], msg: str) -> str:
        args = ["commit-tree", tree]
        for p in parents:
            args += ["-p", p]
        args += ["-m", msg]
        env = {"GIT_AUTHOR_NAME": BOT_NAME, "GIT_AUTHOR_EMAIL": BOT_EMAIL,
               "GIT_COMMITTER_NAME": BOT_NAME, "GIT_COMMITTER_EMAIL": BOT_EMAIL}
        return self.git(*args, env=env).stdout.strip()

    def push(self, sha: str, branch: str) -> tuple[bool, str]:
        """Fast-forward push only: no --force, so a moved or protected branch rejects it."""
        if self.dry_run:
            log("notice", f"dry run: would push {sha[:7]} to {branch}")
            return True, ""
        proc = self.git("push", self.remote, f"{sha}:refs/heads/{branch}", check=False)
        return proc.returncode == 0, (proc.stderr or proc.stdout).strip()

    # -- gh ----------------------------------------------------------------
    def gh_run(self, *args: str, mutate: bool = True, check: bool = True) -> str:
        cmd = [self.gh, *args]
        if self.repo and args[0] != "api":
            cmd += ["--repo", self.repo]
        if mutate and self.dry_run:
            log("notice", f"dry run: would run {' '.join(cmd)}")
            return ""
        proc = subprocess.run(cmd, capture_output=True, text=True)
        if check and proc.returncode:
            raise SyncError(f"{' '.join(cmd[:3])} failed: {proc.stderr.strip()}")
        return proc.stdout

    def open_sync_prs(self, base: str, prefix: str) -> list[dict]:
        out = self.gh_run("pr", "list", "--base", base, "--state", "open", "--limit", "100",
                          "--json", "number,headRefName,url", mutate=False)
        prs = [p for p in json.loads(out or "[]") if p["headRefName"].startswith(prefix)]
        return sorted(prs, key=lambda p: p["number"])

    def frozen_drift(self, source_sha: str, colab_sha: str) -> list[str]:
        return self.git("diff", "--name-only", source_sha, colab_sha, "--", FROZEN_PREFIX).stdout.split()

    def has_check_run(self, sha: str) -> bool:
        if not self.repo:
            return False
        out = self.gh_run("api", f"repos/{self.repo}/commits/{sha}/check-runs?check_name={CHECK_NAME}",
                          "--jq", ".total_count", mutate=False, check=False)
        # Only a positive count means "reported": an API error must lead to posting, not skipping.
        return out.strip().isdigit() and int(out.strip()) > 0

    def delete_merged_sync_branches(self, prefix: str, keep: set[str]) -> None:
        """Delete bot branches of sync PRs that are no longer open (merged or closed).

        Only branches whose last commit was made by the generator are deleted; a branch with a
        human commit on top is left for its author.
        """
        refs = self.git("for-each-ref", "--format=%(refname)", f"refs/remotes/{self.remote}/{prefix}*").stdout
        for ref in refs.split():
            branch = ref.removeprefix(f"refs/remotes/{self.remote}/")
            if branch in keep or not is_generated(self.message(ref)):
                continue
            if self.dry_run:
                log("notice", f"dry run: would delete merged sync branch {branch}")
                continue
            proc = self.git("push", self.remote, "--delete", branch, check=False)
            if proc.returncode:
                log("warning", f"could not delete old sync branch {branch}: {proc.stderr.strip()}")
            else:
                log("notice", f"deleted old sync branch {branch}")


def is_generated(msg: str) -> bool:
    return TRAILER in msg


def foreign_changes(r: Repo, colab_sha: str) -> list[str]:
    """Files whose content on `colab` was not produced by the generator (empty = none)."""
    out = r.git("log", "-n", "500", "--format=%H%x1f%T%x1f%B%x1e", colab_sha).stdout
    for rec in out.split("\x1e"):
        parts = rec.strip("\n").split("\x1f")
        if len(parts) == 3 and is_generated(parts[2]):
            # Workflow files are maintained on colab by hand on purpose (see FROZEN_PREFIX).
            changed = r.git("diff", "--name-only", parts[1], r.tree_of(colab_sha), "--", ".",
                            f":(exclude){FROZEN_PREFIX}").stdout.split()
            return changed
    return ["(no generated commit on colab yet: this is the first sync, review the whole diff)"]


def commit_message(source_sha: str) -> str:
    return (f"Sync colab with main ({source_sha[:7]})\n\n"
            f"Generated by scripts/make_colab.py from main {source_sha}.\n"
            "The colab branch is generated; do not edit it by hand (see colab/README.md).\n\n"
            f"{TRAILER} {source_sha}\n")


def pr_body(source_sha: str, foreign: list[str], run_url: str, drift: list[str] = ()) -> str:
    lines = [
        f"Automated update of the generated `colab` branch from `main` @ {source_sha}.",
        "",
        "The notebooks are built by `scripts/make_colab.py` from `main` plus the Colab overlay "
        "in `colab/` (see `colab/README.md`). Do not edit this branch: change `main` or "
        "`colab/rules.toml` instead. Later pushes to `main` update this PR.",
        "",
    ]
    if foreign:
        lines += ["> [!WARNING]",
                  "> `colab` has content the generator did not produce. Merging this PR replaces it:"]
        lines += [f"> - `{f}`" for f in foreign[:50]]
        if len(foreign) > 50:
            lines += [f"> - ... and {len(foreign) - 50} more"]
        lines += ["> If any of it is Colab-specific and still needed, port it to `colab/rules.toml` / "
                  "`colab/cells/` on `main` first; the next sync then keeps it.", ""]
    if drift:
        lines += ["> [!NOTE]",
                  "> These workflow files differ between `main` and `colab`. The sync keeps "
                  "`colab`'s copies (GitHub does not let `GITHUB_TOKEN` change workflow files); "
                  "update them on `colab` by hand if they matter there:"]
        lines += [f"> - `{f}`" for f in drift] + [""]
    lines += [
        f"- Source: `main` @ {source_sha}",
        f"- Workflow run: {run_url}" if run_url else "- Workflow run: (local)",
        f"- The required `{CHECK_NAME}` check is reported by the sync workflow, which ran "
        "`scripts/check_notebooks.py` on these notebooks (commits pushed by `GITHUB_TOKEN` "
        "do not run `pull_request` workflows; if GitHub lists *Notebook checks* as awaiting "
        "approval here, approving it is optional).",
        "- Any merge method works (merge commit, squash or rebase).",
    ]
    return "\n".join(lines) + "\n"


def post_check_run(r: Repo, sha: str, report: Path | None) -> None:
    """Report the `notebooks` check (required on colab) for the sync commit.

    The workflow ran scripts/check_notebooks.py on exactly these generated notebooks before
    publishing (and stops on failure), so the result is posted as a check run on the commit.
    Pull requests opened with GITHUB_TOKEN do not start `pull_request` workflows, so without
    this the required check would never report on the sync PR.
    """
    if not r.repo:
        log("warning", "no --repo / GITHUB_REPOSITORY: not posting the notebooks check run")
        return
    if r.dry_run:
        log("notice", f"dry run: would report the `{CHECK_NAME}` check on {sha[:7]}")
        return
    if r.has_check_run(sha):
        log("notice", f"`{CHECK_NAME}` check already reported for {sha[:7]}")
        return
    text = report.read_text(encoding="utf-8") if report and report.is_file() else ""
    payload = {
        "name": CHECK_NAME, "head_sha": sha, "status": "completed", "conclusion": "success",
        "output": {"title": "Generated Colab notebooks pass scripts/check_notebooks.py",
                   "summary": "Checked by the Colab sync workflow before publishing "
                              "(`NOTEBOOK_CHECKS_COLAB=1`).",
                   "text": f"```\n{text[-60000:]}\n```" if text else ""},
    }
    payload_file = Path(tempfile.mkstemp(suffix=".json")[1])
    payload_file.write_text(json.dumps(payload), encoding="utf-8")
    try:
        r.gh_run("api", "-X", "POST", f"repos/{r.repo}/check-runs", "--input", str(payload_file))
        log("notice", f"reported `{CHECK_NAME}` check (success) on {sha[:7]}")
    except SyncError as e:
        raise SyncError(f"could not report the `{CHECK_NAME}` check on {sha[:7]}: {e}. "
                        "The workflow needs `checks: write`.") from e


def sync(args) -> int:
    r = Repo(args.remote, args.gh, args.repo, args.dry_run)
    if not args.no_fetch:
        r.fetch()
    source_sha = r.rev(args.source)
    if not source_sha:
        raise SyncError(f"source ref {args.source} not found")
    colab_ref = f"{args.remote}/{args.colab_branch}"
    colab_sha = r.rev(colab_ref)
    tree = r.build_tree(source_sha, args.generated, colab_sha)
    drift = r.frozen_drift(source_sha, colab_sha) if colab_sha else []
    if drift:
        log("warning", f"workflow files differ between main and {args.colab_branch} ({', '.join(drift)}); "
            "the sync cannot change them with GITHUB_TOKEN. Update them on colab by hand if needed "
            "(see colab/README.md).")
    msg = commit_message(source_sha)
    run_url = ""
    if os.environ.get("GITHUB_RUN_ID"):
        run_url = (f"{os.environ.get('GITHUB_SERVER_URL', 'https://github.com')}/"
                   f"{os.environ.get('GITHUB_REPOSITORY')}/actions/runs/{os.environ['GITHUB_RUN_ID']}")

    if colab_sha is None:
        # Parent = main and the same workflow files as main: the commit changes no workflow.
        commit = r.commit_tree(tree, [source_sha], msg)
        ok, err = r.push(commit, args.colab_branch)
        if not ok:
            raise SyncError(f"could not create branch {args.colab_branch}: {err}")
        log("notice", f"created {args.colab_branch} at {commit[:7]} from main {source_sha[:7]}")
        summary(f"Created `{args.colab_branch}` from main `{source_sha[:7]}`.")
        return 0

    open_prs = r.open_sync_prs(args.colab_branch, args.prefix)
    if len(open_prs) > 1:
        log("warning", "several open sync PRs: " + ", ".join(p["url"] for p in open_prs)
            + f"; updating #{open_prs[0]['number']}, close the others")
    r.delete_merged_sync_branches(args.prefix, {p["headRefName"] for p in open_prs})

    if r.tree_of(colab_sha) == tree:
        log("notice", f"{args.colab_branch} is already up to date with main {source_sha[:7]}")
        summary(f"`{args.colab_branch}` is already up to date with main `{source_sha[:7]}`; nothing to do.")
        for pr in open_prs:
            r.gh_run("pr", "close", str(pr["number"]), "--delete-branch", "--comment",
                     f"`{args.colab_branch}` already matches main {source_sha[:7]}; this sync PR is no longer needed.")
        return 0

    foreign = foreign_changes(r, colab_sha)
    if foreign:
        log("warning", f"{args.colab_branch} has content not produced by the generator: "
            + ", ".join(foreign[:10]) + ("..." if len(foreign) > 10 else "")
            + "; syncing through a PR for review instead of overwriting it")

    if args.mode == "push" and not foreign and not open_prs:
        commit = r.commit_tree(tree, [colab_sha], msg)
        ok, err = r.push(commit, args.colab_branch)
        if ok:
            log("notice", f"fast-forwarded {args.colab_branch} to {commit[:7]} (main {source_sha[:7]})")
            summary(f"Fast-forwarded `{args.colab_branch}` to `{commit[:7]}` from main `{source_sha[:7]}`.")
            return 0
        lines = err.splitlines()
        hints = [ln for ln in lines if "error" in ln.lower() or "rejected" in ln.lower()]
        reason = (hints or lines or ["unknown reason"])[0].strip()
        log("warning", f"direct push to {args.colab_branch} was rejected ({reason}); "
                       "opening a sync PR instead")

    title = f"Sync colab with main ({source_sha[:7]})"
    body_file = Path(tempfile.mkstemp(suffix=".md")[1])
    body_file.write_text(pr_body(source_sha, foreign, run_url, drift), encoding="utf-8")

    if open_prs:
        pr = open_prs[0]
        branch = pr["headRefName"]
        head = r.rev(f"{args.remote}/{branch}")
        if head is None:
            raise SyncError(f"sync PR #{pr['number']} head branch {branch} is gone; close the PR and rerun")
        if r.tree_of(head) == tree:
            log("notice", f"sync PR #{pr['number']} already has main {source_sha[:7]}")
            summary(f"Sync PR {pr['url']} is already up to date.")
            post_check_run(r, head, args.check_report)
            return 0
        if not is_generated(r.message(head)):
            r.gh_run("pr", "comment", str(pr["number"]), "--body",
                     f"The colab sync workflow could not update this PR to main {source_sha[:7]}: "
                     f"the last commit on `{branch}` was not made by the generator. "
                     "Move that change to `main` / `colab/rules.toml`, then close this PR "
                     f"and rerun the workflow. {run_url}")
            raise SyncError(f"sync branch {branch} has a commit not made by the generator "
                            f"({head[:7]}); not overwriting it. See {pr['url']}")
        if not r.is_ancestor(colab_sha, head):
            # colab moved (a maintainer merged something else into it). Merging that into the
            # sync branch could carry workflow-file changes, which GITHUB_TOKEN may not push,
            # so this PR is replaced by a fresh one based on the current colab.
            r.gh_run("pr", "close", str(pr["number"]), "--delete-branch", "--comment",
                     f"`{args.colab_branch}` has moved since this PR was opened; it is replaced by a "
                     f"new sync PR for main {source_sha[:7]}.")
            log("notice", f"{args.colab_branch} moved; closed outdated sync PR {pr['url']}")
            open_prs = []
    if open_prs:
        commit = r.commit_tree(tree, [head], msg)
        ok, err = r.push(commit, branch)
        if not ok:
            raise SyncError(f"could not update sync branch {branch}: {err}")
        r.gh_run("pr", "edit", str(pr["number"]), "--title", title, "--body-file", str(body_file))
        log("notice", f"updated sync PR {pr['url']} to main {source_sha[:7]}")
        summary(f"Updated sync PR {pr['url']} to main `{source_sha[:7]}`.")
    else:
        branch = f"{args.prefix}-{source_sha[:7]}"
        if r.rev(f"{args.remote}/{branch}"):
            branch = f"{branch}-{int(time.time())}"
        commit = r.commit_tree(tree, [colab_sha], msg)
        ok, err = r.push(commit, branch)
        if not ok:
            raise SyncError(f"could not push sync branch {branch}: {err}")
        url = r.gh_run("pr", "create", "--base", args.colab_branch, "--head", branch,
                       "--title", title, "--body-file", str(body_file)).strip()
        log("notice", f"opened sync PR {url or '(dry run)'}")
        summary(f"Opened sync PR {url} for main `{source_sha[:7]}`.")
    post_check_run(r, commit, args.check_report)
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Publish generated notebooks to the colab branch.")
    ap.add_argument("--generated", type=Path, required=True, help="output dir of make_colab.py")
    ap.add_argument("--source", default="HEAD", help="commit on main the notebooks were generated from")
    ap.add_argument("--colab-branch", default="colab")
    ap.add_argument("--prefix", default="automation/colab-sync", help="sync PR branch name prefix")
    ap.add_argument("--mode", choices=("pr", "push"), default=os.environ.get("COLAB_SYNC_MODE") or "pr")
    ap.add_argument("--remote", default="origin")
    ap.add_argument("--repo", default=os.environ.get("GITHUB_REPOSITORY"), help="owner/name for gh")
    ap.add_argument("--check-report", type=Path, default=None,
                    help="output of check_notebooks.py on the generated notebooks (shown in the check run)")
    ap.add_argument("--gh", default="gh", help="gh executable")
    ap.add_argument("--no-fetch", action="store_true")
    ap.add_argument("--dry-run", action="store_true", help="no push, no PR changes")
    args = ap.parse_args(argv)
    if args.mode not in ("pr", "push"):
        ap.error(f"--mode / COLAB_SYNC_MODE must be 'pr' or 'push', got {args.mode!r}")
    try:
        return sync(args)
    except SyncError as e:
        log("error", str(e))
        summary(f"**Colab sync failed:** {e}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
