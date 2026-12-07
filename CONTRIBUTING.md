# Contributing

- Pick an [issue](https://github.com/Alg2338/inspect_ai_tutorial/issues) and comment before starting.
- For `complex` issues, discuss your proposed approach first (here or at the [discord](https://discord.gg/xdFw32jcv3)).
- Fork the repo, make your changes, and open a PR against `main` with `Fixes #<issue-number>`.
- Run any changed code cells and briefly describe what you tested in the PR.

## The `colab` branch is generated

- Do not open PRs against `colab` and do not edit it by hand. It is rebuilt from `main` after every merge by the [Colab sync workflow](.github/workflows/colab-sync.yml).
- Make content changes on `main`; they reach Colab automatically.
- To change something only Colab users see (setup cells, pip flags, Colab notes), edit [colab/rules.toml](colab/rules.toml) or a file in [colab/cells/](colab/cells/) in your PR to `main`. Preview the result with `python scripts/make_colab.py --out /tmp/colab-preview`.
- The PR checks run the generator, so a change on `main` that breaks a Colab rule fails before the merge. Details and troubleshooting: [colab/README.md](colab/README.md).
