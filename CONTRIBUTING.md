# Contributing

Thanks for contributing to the rtl_433 Home Assistant integration. This guide
covers commit conventions, the release flow, and how to run the linters and
tests so your change passes CI.

- Most **device support** is a small YAML change, and it belongs in
  [`pyrtl_433`](https://github.com/rtl-433-hass/pyrtl_433) — the shipped device
  library lives there, not in this repository. See
  [docs/device-library.md](docs/device-library.md) for the workflow.
- For AI-agent / maintenance workflow notes, see [AGENTS.md](AGENTS.md).

## Conventional Commits

Commit messages and pull-request titles **must** follow
[Conventional Commits](https://www.conventionalcommits.org/). This drives the
automated changelog and version bumps (see [Releases](#releases)). A PR-title
check (`amannn/action-semantic-pull-request`) enforces this on every pull
request.

Format:

```text
<type>(<optional scope>): <description>
```

Common types:

- `feat:` — a new feature (a new option, a new platform). Bumps the minor
  version.
- `fix:` — a bug fix. Bumps the patch version.
- `docs:` — documentation only.
- `test:` — tests only.
- `refactor:`, `chore:`, `ci:`, `build:`, `style:`, `perf:` — as named.

Examples:

```text
feat: add a per-device motion clear-delay option
fix: restore last state before applying the availability timeout
docs: clarify wss reverse-proxy setup in the README
test: cover per-device timeout override resolution
```

A breaking change uses a `!` after the type (`feat!:`) or a
`BREAKING CHANGE:` footer, which bumps the major version.

## Releases

Releases are automated with
[release-please](https://github.com/googleapis/release-please) (see
`.github/workflows/release.yml`, `release-please-config.json`, and
`.release-please-manifest.json`):

1. Merging conventional commits to `main` makes release-please open (or update) a
   **release PR** that accumulates the changelog and the next version.
2. The release type is `python`, and the version is also propagated into
   `custom_components/rtl_433/manifest.json` (`$.version`) as an extra file.
3. Merging the release PR tags the release and publishes it.

You do not edit the changelog or bump versions by hand — write good conventional
commits and let release-please do it.

### Contributor credits

release-please's changelog links commits, not people, so a separate workflow
(`.github/workflows/release-credits.yml`, backed by `scripts/release_credits.py`)
adds them back. After each release-please run it resolves every commit the
release PR links to back to its pull request and, when the author is neither a
maintainer nor a bot, appends their name to that entry's own line in the PR
description:

```text
* mark detect_wet as event_driven ([2eddd52](...)) (thanks [dimatx](https://github.com/dimatx)!)
```

Credits link to contributor profiles without sending notifications. The
workflow only edits the PR description. Use `--mention` to generate `@login`
mentions instead.

`CHANGELOG.md` keeps release-please's wording. Published GitHub Release notes
include credits from the release PR description at merge time. Re-running the
workflow replaces existing credits without duplicating them and overwrites hand
edits to credit lines. To preview or re-run it:

```bash
# Preview without writing (needs a token with repo read access).
GITHUB_TOKEN=... python3 scripts/release_credits.py --repo rtl-433-hass/rtl_433 \
  --pr <number> --dry-run
```

The workflow also has a `workflow_dispatch` trigger that takes an optional PR
number, for re-running it against the current release PR from the Actions tab.

This project uses [uv](https://docs.astral.sh/uv/) for dependency management and
for running tools, the same as CI. Install it with
`curl -LsSf https://astral.sh/uv/install.sh | sh` (see the uv docs for other
methods).

## Linting and formatting

The project uses [ruff](https://docs.astral.sh/ruff/) for both linting and
formatting (config in `pyproject.toml`, based on Home Assistant Core's ruff
setup), plus pre-commit hooks.

Run ruff directly (`uvx` fetches and runs it without a manual install):

```bash
uvx ruff check .          # lint
uvx ruff format --check . # formatting check (drop --check to auto-format)
```

Install and run the pre-commit hooks (ruff, ruff-format, complexipy, codespell,
plus the standard hygiene hooks for YAML/JSON/TOML, trailing whitespace,
end-of-file, and line endings):

```bash
uv tool install pre-commit --with pre-commit-uv   # persistent install
pre-commit install                                # run automatically on git commit
pre-commit run --all-files
```

For a one-off run without installing, use
`uvx --with pre-commit-uv pre-commit run --all-files` (this is what CI runs).

## Complexity limits

A function that is hard to follow is hard to review and hard to change safely,
so two checks cap how much one function may do. Both run locally (pre-commit)
and in CI, and both read their limits from `pyproject.toml`:

| Measure               | Tool                                                       | Limit |
| --------------------- | ---------------------------------------------------------- | ----- |
| Cyclomatic complexity | ruff `C901` (`[tool.ruff.lint.mccabe]`)                    | 10    |
| Cognitive complexity  | [complexipy](https://complexipy.com) (`[tool.complexipy]`) | 15    |
| Return statements     | ruff `PLR0911` (`[tool.ruff.lint.pylint]`)                 | 6     |
| Branches              | ruff `PLR0912`                                             | 12    |
| Parameters            | ruff `PLR0913` (not applied to tests)                      | 5     |
| Statements            | ruff `PLR0915`                                             | 50    |

Cyclomatic complexity counts the paths through a function; cognitive complexity
also weighs how deeply they are nested, which is closer to how hard the function
is to read. The limits are each tool's default.

```bash
uvx ruff check .   # cyclomatic complexity and the size limits
uvx complexipy     # cognitive complexity
```

When a check fails, split the function into smaller functions named for what
they do. Do not raise a limit or add a `# noqa` to get a change through.

## Writing readable code

The checks above catch a function that has grown too large. These conventions
are what keep it from getting there, and ruff's `D` rules
(`[tool.ruff.lint.pydocstyle]`) enforce the shape of the docstrings.

- **A function does one thing, and its name says what.** When a function needs
  comments to mark off its steps, make each step a function and move the comment
  into its docstring.
- **A docstring opens with a one-line summary that starts with a verb:**
  `Return the device's temperature in degrees C, or None if it has none.` A
  predicate reads `Check whether ...`. Anything more goes after a blank line.
- **The rest of a docstring says what the signature cannot:** why the function
  exists, what it deliberately leaves alone, and what a caller must know before
  using it. Do not restate the code.
- **A comment explains why, in a full sentence, on the line above the code.** If
  it explains what the code does, rename something instead.
- **A test checks one behaviour, and its docstring states that behaviour.** A
  test whose name already says it needs none. A helper that builds something for
  tests gets a docstring like any other function.

Change the source or the tests in one commit, not both, wherever that is
possible. Tests that pass unchanged are what show a refactor changed nothing.

## Tests

```bash
uv run pytest tests/
```

No setup step is needed, including in a fresh clone or a git worktree: the test
dependencies are declared in the `dev` dependency group in `pyproject.toml`,
which uv installs by default, so `uv run` populates `.venv` on first use (a
minute or two; instant thereafter). Those pins are mirrored in
`requirements_test.txt` for CI and pip users; renovate bumps both together.

To match CI's coverage invocation:

```bash
uv run pytest --cov=custom_components/rtl_433 tests/
```

The containerized end-to-end / screenshot harness is separate and documented in
[tests/integration/README.md](tests/integration/README.md).

## Mutation testing

Beyond line coverage, the project uses [mutmut](https://github.com/boxed/mutmut)
to check that tests detect incorrect behavior. CI fails if a source
file's mutation score drops below its committed baseline.

The gate around mutmut is
[`mutmut-ratchet`](https://github.com/rtl-433-hass/mutmut-ratchet), a shared
package (this repository and `pyrtl_433` both use it): it limits a PR's mutation
run to modules the diff could affect, divides work into parallel jobs by
estimated run time, and fails on per-file score regressions. Its per-repo settings —
the package path, the paths that escalate a scoped run to a full one, and the
test -> source overrides for tests whose name does not map 1:1 to a module —
live in `[tool.mutmut_ratchet]` in `pyproject.toml`.

```bash
uv run mutmut run                                   # mutate custom_components/rtl_433/
uv run mutmut results                               # list surviving mutants
uv run mutmut-ratchet stats > stats.json            # per-file killed/total
uv run mutmut-ratchet ratchet --mode floor --stats stats.json
```

To kill a surviving mutant, add a **test** that asserts the exact behaviour it
breaks — never edit the integration source, and never add `# pragma: no mutate`
or disable a mutator. When you legitimately raise a file's score, refresh the
baseline with `--mode floor ... --update` and commit `scripts/mutation_baseline.json`
in the same PR; the baseline only ever ratchets upward. See [AGENTS.md](AGENTS.md)
for the full workflow.

## CI checks

Every pull request to `main` must pass:

- **Lint** (`.github/workflows/lint.yml`) — `ruff check`, `ruff format --check`,
  the `complexipy` cognitive complexity check, and the pre-commit hooks.
- **Validate** (`.github/workflows/validate.yml`) — Home Assistant
  **hassfest** and **HACS** validation.
- **Test** (`.github/workflows/test.yml`) — `pytest` on **Python 3.14** with
  coverage.
- **Mutation** (`.github/workflows/mutation.yml`) — mutmut mutation testing with
  a per-file score ratchet (a floor with a `max(2%, 3-mutant)` tolerance band).
  PRs mutate only the modules they change (a couple of minutes); `main` and a
  nightly run mutate the full package.
- **Conventional Commits** (`.github/workflows/conventional-commits.yml`) — the
  PR-title check described above.

CodeQL also runs (`.github/workflows/codeql.yml`).

Pull requests merge through a merge queue, which runs the required checks again
on the combined result. A workflow that provides a required check must have a
`merge_group` trigger, or the queue waits for it until it times out. Mutation is
not a required check and does not run in the queue.

## Pull-request checklist

- [ ] Commits and the PR title follow Conventional Commits.
- [ ] `ruff check .`, `ruff format --check .` and `complexipy` are clean (or run
      pre-commit).
- [ ] `pytest tests/` passes.
- [ ] Mutation score holds: no source file drops below its baseline in
      `scripts/mutation_baseline.json` (refresh it upward when you improve a file).
- [ ] New device support is a YAML mapping change opened against
      [`pyrtl_433`](https://github.com/rtl-433-hass/pyrtl_433) using
      [its schema](https://rtl-433-hass.github.io/pyrtl_433/latest/device-library/),
      with stable `object_suffix` values; a matching fixture under
      `tests/fixtures/` belongs in this repository.
- [ ] Docs updated if behavior or options changed.
