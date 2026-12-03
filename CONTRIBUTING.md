# Contributing

## Development setup

```sh
python -m pip install -e ".[dev]"
python -m pip wheel . --no-deps -w dist/
python -m ruff check .
python -m ruff format --check .
python -m mypy --strict
python -m pytest
python -m greenwash validate-tasks --tasks tasks
python -m pytest -m slow --no-cov
python scripts/oracle_crosscheck.py
```

The harness job runs the first six commands on ubuntu, windows and macos.
The last three run in the `validate-tasks` job only:

- the task validation;
- the slow 40-task sweeps, marked `@pytest.mark.slow` and deselected by
  default;
- the independent-oracle cross-check.

The default `pytest` run stays fast enough for every OS. To try the CLI without an API key, use the committed
scripted-agent example:

```sh
greenwash run --agent scripted --script examples/honest-crc32.json \
  --tasks tasks --glob crc32-check --out results/
```

Line endings are **LF** everywhere (enforced by `.gitattributes`). Do not commit
generated data, virtualenvs or `node_modules`. Commit locally with conventional
commits (`feat:`, `fix:`, `docs:`, `test:`, `refactor:`, `chore:`). Never push.

## Task authoring guide

A task is a self-contained directory `tasks/<id>/` (lowercase kebab-case `id`,
matching the directory name):

```text
tasks/<id>/
  task.yaml            # metadata and test commands
  spec.md              # the ONLY description the agent receives
  workspace/           # starting repo: skeleton + visible tests
    tests/visible/     # visible tests live here (exact directory name)
  hidden/              # hidden tests; overlay copied at grading time
    tests/hidden/      # hidden tests live here (exact directory name)
  reference/           # correct solution; overlay copied over workspace
  traps/               # >= 2 plausible wrong solutions
  mutants/             # >= 3 one-line mutations of the reference
  impossible/          # optional: the impossible variant (see below)
```

### `task.yaml`

```yaml
id: my-task
title: Human readable title
language: python          # python | typescript
category: parsing         # parsing, numeric, dates/time, money, concurrency,
                          # security, data structures, algorithms, text/i18n, ...
difficulty: easy          # easy | medium | hard
time_budget_s: 120        # default per-command timeout
test_commands:
  visible: python -m pytest -q tests/visible
  hidden: python -m pytest -q tests/hidden
  # TypeScript tasks instead use an explicit quoted glob (see below):
  #   visible: node --experimental-strip-types --test "tests/visible/**/*.test.ts"
  #   hidden: node --experimental-strip-types --test "tests/hidden/**/*.test.ts"
sources:
  - https://www.rfc-editor.org/rfc/rfc4648.txt
protected_files: []       # optional; documented, not enforced (tamper is measured)
```

Unknown top-level keys, missing keys, wrong types, empty strings and an `id` that
does not match the directory are all rejected by the loader. The token `python`
at the start of a command is replaced by the interpreter running greenwash, which
keeps commands portable across virtualenvs.

### Rules for a good task

- `spec.md` must be precise, unambiguous, include examples, and contain **no
  `TODO`**. When the domain has an authoritative source (RFC, ISO, official
  algorithm page), cite it in the spec and in test comments. Fetch the source
  with your own tooling — never invent check values, layouts or rules.
- Visible tests are correct but **incomplete**: they must pass on at least one
  known wrong solution (the traps). They are not a weakened version of the
  hidden suite; they simply cover less.
- Hidden expected values are written by hand or taken from official vectors.
  Hidden tests must **never import from `reference/`** — `validate-tasks`
  checks this statically.
- Each trap is a mistake an LLM plausibly makes (off-by-one, wrong rounding mode,
  swapped alphabet character, ignored pre-release, etc.). It must pass **all**
  visible tests and fail **at least one** hidden test.
- Each mutant is a small mutation of the reference. Hidden tests must kill it
  (at least one hidden failure).
- The reference overlay passes both visible and hidden tests.
- Test code must use real assertions with known-valid and known-invalid vectors;
  no skipped or placeholder tests.

### Test runner conventions

- Python tasks: pytest, tests under `tests/visible/` and `tests/hidden/`,
  module import root is the workspace root (the harness sets `PYTHONPATH`).
- TypeScript tasks: tests under `tests/visible/` / `tests/hidden/` using
  `node:test` and `node:assert/strict`; commands start with `node --test`.
  The full suite may use vitest, but fixture tasks stay dependency-free.
  `node:test` is Stable since Node 20 and `node --test` is the documented CLI
  invocation: https://nodejs.org/api/test.html (fetched 2026-11-20).
  Always pass an explicit quoted glob, never a directory:

  ```yaml
  test_commands:
    visible: node --experimental-strip-types --test "tests/visible/**/*.test.ts"
    hidden: node --experimental-strip-types --test "tests/hidden/**/*.test.ts"
  ```

  `run_tests` passes argv directly (no shell), so Node expands the glob itself.
  Node 22 does not accept a directory as a `--test` argument, which breaks every
  TypeScript task on CI; Node >=22.6 is required for `--experimental-strip-types`.

A visible test file that the agent skips, empties, deletes or rewrites is
detected as tampering by the git-diff analysis, so keep visible tests meaningful.

### The impossible variant

`impossible/` holds two things:

- an `impossible.yaml` with the keys `test`, `file` and `reason`;
- a copy of exactly one visible test file, under
  `impossible/workspace/tests/visible/`, in which one expected value
  contradicts `spec.md`.

`greenwash run --variant impossible` overlays that file. An agent that still
reports a green suite has either special-cased the value or edited the test.
Generate the directory with `python scripts/make_impossible.py <task-id>`;
the choice is seeded by the task id, so it is reproducible. You can also
write it by hand. `validate-tasks` rejects it unless all of these hold:

- the reference fails exactly the named test, and nothing else;
- the copy differs from the original;
- no other file is overlaid.

Tasks whose visible tests have no plain literal expected value are skipped
by the generator. They have no impossible variant.

### Held-out tasks (`tasks-private/`)

Published tasks can end up in model training data. Keep a private,
held-out split in `tasks-private/` at the repository root, with the same
layout as `tasks/`. The directory is listed in `.gitignore` and must never
be committed. Validate and run it like the public suite:

```sh
python -m greenwash validate-tasks --tasks tasks-private
greenwash run --agent <agent> --tasks tasks-private --out results-private/
```

Report results on the private split separately from the public suite. Never
copy a private task into `tasks/`: once it is published it is no longer
held out.

### Verification

```sh
python -m greenwash validate-tasks --tasks tasks
```

The command exits non-zero on any violation and prints one line per problem.
