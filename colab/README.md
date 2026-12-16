# The generated `colab` branch

The `colab` branch holds the Google Colab version of every tutorial. It is **generated
from `main`**: each notebook on `colab` is the notebook from `main` plus the Colab overlay
in this directory. Nobody edits `colab` by hand; edit `main` (shared content) or this
directory (Colab-only content), and the [Colab sync workflow](../.github/workflows/colab-sync.yml)
updates `colab` after the merge.

```
main ──push──► Colab sync workflow
                 1. scripts/make_colab.py      main notebooks + colab/rules.toml → generated notebooks
                 2. scripts/check_notebooks.py same static checks as PRs, in Colab mode (GPU metadata)
                 3. scripts/sync_colab.py      commit = main's tree with the notebooks replaced;
                                               open or update ONE sync PR into colab (never force-push)
                 4. on failure                 red run + a "Colab sync failed" issue
```

## What is Colab-specific

Everything Colab-only lives here, so it is reviewed on `main` like any other change:

| Rule (`op` in `rules.toml`) | What it does on Colab |
|---|---|
| `[metadata]` | Every notebook asks Colab for a T4 GPU (`accelerator`, `colab.gpuType`). |
| `pip_install` | The setup cell's `%pip install -q …` becomes a quiet `pip install -q --upgrade …` (Colab ships old preinstalled packages; output is shown only on failure). The package list comes from `main`; `extra` adds Colab-only pins (e.g. the `fsspec` cap). |
| `ollama_setup` | Before the model variables, installs and starts Ollama inside the Colab VM and pulls every model named in a `X = "ollama/<model>"` assignment of that cell. The local-setup comment just above the assignments is replaced. Changing the default model on `main` changes what Colab pulls. |
| `insert_after` / `insert_before` / `append` | Adds Colab-only cells from `colab/cells/` (`.py` = code cell, `.md` = markdown cell): the OpenRouter-via-Colab-Secrets cell, "download your logs" cells (Colab can't open `inspect view`'s localhost). |
| `add_text` | Adds a Colab note (`colab/cells/*.md`) inside a markdown cell, after the line matching `after`. |

Each rule finds its cell on `main` with a regex (`match`). The regex must select **exactly
one** cell; if a change on `main` removes or duplicates the anchor, the generator stops with
an error naming the notebook and rule. It never guesses.

A notebook on `main` with no `[[notebook]]` entry (a new tutorial) gets the defaults: GPU
metadata and the `pip_install` rewrite, plus a warning in the run. Add an entry if it needs
Ollama or other Colab cells.

Why an overlay and not `colab-only` cells inside the `main` notebooks: Jupyter, VS Code and
GitHub do not hide cells by tag, so local learners would see (and might run) `sudo apt-get`
Ollama installers and `google.colab` imports. The overlay keeps `main` exactly as local users
need it, keeps the Colab differences in one reviewable place, and lets the generator fail
loudly when they no longer apply.

## Run it manually

Preview locally (Python 3.11+, standard library only):

```bash
python scripts/make_colab.py --out /tmp/colab-preview   # writes the generated notebooks
python scripts/make_colab.py --check                     # only validates the rules
python scripts/test_make_colab.py                        # generator tests
python scripts/test_sync_colab.py                        # publishing tests (local git + fake gh)
```

Rerun the sync on GitHub: **Actions → Colab sync → Run workflow** (branch `main`).
Inputs: `mode` (`pr`, default, or `push`) and `dry_run` (generate and check only).
The repository variable `COLAB_SYNC_MODE` sets the mode for automatic runs.

## How publishing works

- **PR mode (default).** `colab` is a protected branch with the required `notebooks` check,
  so the workflow pushes the generated commit to `automation/colab-sync-<sha>` and opens a
  pull request into `colab`. While that PR is open, later pushes to `main` add commits to
  the same branch and update the PR, so there is never more than one sync PR. A sync PR
  that is no longer needed (colab already matches) is closed. Merge it with any method; the
  next run deletes the bot branches of merged or closed sync PRs (a branch with a human
  commit on top is kept).
- **The `notebooks` check.** GitHub does not run `pull_request` workflows for commits pushed
  with `GITHUB_TOKEN` (at most it lists *Notebook checks* as awaiting approval), so it never
  runs on a sync PR by itself. The sync
  workflow has already run `scripts/check_notebooks.py` (Colab mode) on exactly the notebooks
  it commits and stops on any error, so it reports that result as the `notebooks` check run
  on the sync commit (`checks: write`); that satisfies the required check.
- **Workflow files stay as they are on `colab`.** GitHub refuses pushes made with
  `GITHUB_TOKEN` that create or change files in `.github/workflows/`, so the generated commit
  keeps `colab`'s own copies of that directory (everything else comes from `main`). When they
  differ from `main`, the run warns and the sync PR lists them; update them on `colab` by hand
  (a maintainer PR into `colab`) if it matters. Such an edit is not counted as a hand edit of
  `colab`, and later syncs keep it.
- **Push mode** (`COLAB_SYNC_MODE=push`): fast-forwards `colab` directly. It falls back to a
  PR when the push is rejected (protection, or `colab` moved), when a sync PR is open, or
  when `colab` has hand edits.
- **Never force.** Every push is a fast-forward. Each generated commit carries a
  `Colab-Sync-Source: <main sha>` trailer.
- **Hand edits are not overwritten silently.** If the content of `colab` differs from the
  last generated commit, the sync goes through a PR whose description lists those files.
- **No loops.** The workflow listens only to pushes to `main`; pushes made with
  `GITHUB_TOKEN` do not start workflows anyway. Runs are serialised (`concurrency: colab-sync`)
  and always build from the current tip of `main`.

## Troubleshooting

A failed sync leaves `colab` unchanged, marks the run red and opens (or comments on) an
issue titled **Colab sync failed**; the next successful sync closes that issue. Open the
run; the error says which rule failed.

| Error in the run | Cause | Fix |
|---|---|---|
| `match '…' must select exactly one … cell on main, found none` | A cell the rule anchors to was rewritten or removed on `main`. | Update `match` in `colab/rules.toml` (or drop the rule) in a PR to `main`. |
| `… found 2 (cell 3, cell 68)` | The anchor became ambiguous. | Make `match` more specific. |
| `expected exactly one %pip install line` / `unsupported pip flag` | The setup cell's install line changed shape. | Keep one `%pip install` line with plain package specs, or extend `scripts/make_colab.py`. |
| `main pins 'x' and colab/rules.toml adds 'y'` | `main` now pins a package that the Colab rule also pins. | Reconcile: remove or change the `extra` entry. |
| `no NAME = "ollama/<model>" assignment` | `main` no longer defaults to an Ollama model. | Change or remove the `ollama_setup` rule for that notebook. |
| `rules.toml lists X, which is not on main` | A notebook was renamed or deleted. | Update its `[[notebook]] path`. |
| `check_notebooks.py` errors in "Check generated notebooks" | The overlay produced invalid code or metadata. | Fix the file in `colab/cells/`. |
| `sync branch … has a commit not made by the generator` | Someone pushed to the sync PR branch. | Move that change to `main` / `colab/`, close the PR, rerun. |
| `could not report the notebooks check` | The workflow token lacks `checks: write`. | Keep `checks: write` in `colab-sync.yml`; rerun. |
| `refusing to allow a GitHub App to create or update workflow … without workflows permission` | A sync commit changed `.github/workflows/` (should not happen: the sync keeps `colab`'s copies). | Report it; meanwhile update the workflow file on `colab` by hand. |
| `workflow files differ between main and colab` (warning) | A workflow changed on `main`. | Optional: port it to `colab` in a maintainer PR. |
| `gh pr create` fails with "GitHub Actions is not permitted to create … pull requests" | Repository setting. | Settings → Actions → General → enable "Allow GitHub Actions to create and approve pull requests". |
| Sync PR lists *Notebook checks* as "awaiting approval" (or a failed check suite with no jobs after the merge) | GitHub does not run `pull_request` workflows for commits pushed by `GITHUB_TOKEN`. | Nothing to do: the required `notebooks` check is already reported by the sync. Approving the run is optional. |
| Sync PR shows the "content the generator did not produce" warning | `colab` was edited by hand (or this is the first sync). | Port anything still needed to `colab/`, then merge. |

The same checks run on every PR to `main` ("Colab generator dry run" in *Notebook checks*),
so most of these show up before the merge.
