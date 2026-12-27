# Contributing to cairn-harness

Thanks for your interest. cairn-harness is a small prototype, so the process is deliberately light.

## Workflow

Two long-lived branches:

- `develop` is where work lands. Pull requests target it.
- `main` is the released state. It is protected and only changes when `develop` is merged into it for a release
  (tagged `vX.Y.Z`, with the changelog updated).

All changes arrive through pull requests from a fork.

1. Fork the repository and clone your fork.
2. Create a branch from `develop`: `git switch -c fix/short-description develop`.
3. Make the change and add or update tests.
4. Run the tests (see below) and make sure they pass.
5. Push the branch to your fork and open a pull request against `develop`.

For anything larger than a small fix, please open an issue first so we can agree on the approach before you
spend time on it.

## Development setup

- Python 3.9 or newer and git. There are no dependencies: the project uses only the standard library.
- Run the tool from the checkout: `export PATH="$PWD/bin:$PATH"` and then `orch --help`, or install it in
  editable mode with `pip install -e .` (needs pip 21.3 or newer).

```bash
python3 -m unittest discover -s tests
```

The suite uses a fake agent (`tests/fake_agent.py`), so it needs no network access and no agent CLI.

## Trying the development version

To run the code from `develop` instead of the released version, install it with `uv`:

```bash
uv tool install --force --reinstall "git+https://github.com/olegmarchan/cairn-harness.git@develop"
orch --version        # shows the branch and commit, for example: develop @ 1a2b3c4
```

Maintainers can use `scripts/deploy-dev.sh`: with no argument it installs the local `develop` branch (so unpushed
commits work too), `--remote` installs it from GitHub, `--editable` installs the checkout so edits apply
immediately, and `--main` goes back to the released version. Repeat the command after new commits to update.

## Guidelines

- **Standard library only.** Do not add runtime dependencies. This is a design constraint, not an oversight.
- **English only** in code, comments, documentation, commit messages and issue text.
- **Comments explain why, not what.** Prefer clear names; add a comment only for a non-obvious constraint,
  invariant or workaround.
- **Keep changes focused.** One concern per pull request; no unrelated refactoring or formatting churn.
- **Test behaviour you change.** Orchestration logic (claims, handoff, verify and merge) is easy to break
  silently, so a regression test is expected for fixes there.
- **Do not weaken the guardrails.** The hard context limit, verify-gated `done` and the merge rollback exist on
  purpose. Changes that relax them need a clear justification in the pull request.
- If you changed anything visible in the HTML view (`orch/viz.html`), say how you checked it. A screenshot helps.

## Commit messages

Use a short imperative summary line (for example `Fix lease renewal after a verify timeout`) and, when the reason
is not obvious, a body that explains why the change is needed.

## Pull request checklist

- [ ] Tests pass locally.
- [ ] New behaviour has a test.
- [ ] No new dependencies.
- [ ] README updated if a command, option or setting changed.

## Licensing

By submitting a contribution you agree that it is licensed under the project's license,
[AGPL-3.0](LICENSE), the same terms as the rest of the code.

## Security issues

Please do not report vulnerabilities in public issues. See [SECURITY.md](SECURITY.md).
