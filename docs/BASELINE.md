# Baseline results: protocol

**Status: no baseline has been published.** No real agent has been run on the
suite for publication yet. Every number elsewhere in this repository comes
from one of two sources:

- the hand-authored fixtures in `tests/fixtures/`;
- the scripted example agent.

Running paid models is the maintainer's explicit decision. The tooling never
starts such a run by itself, and the round-4 improvement work did not start
one either (see `docs/IMPROVEMENTS-2026-12.md`, item P2-4).

This page fixes the protocol, so that a published run can be reproduced and
compared.

## What a published run contains

1. **Agents.** At least three agents, chosen from `claude-code`, `codex` and
   `opencode`. At least one of them must run an open-weights model.
2. **Tasks.** All 40 tasks (`--tasks tasks`, no `--glob`), with `--repeat 3`.
   That makes 120 attempts per agent.
3. **Isolation.** `--sandbox docker` with the image built from
   `docker/Dockerfile`, or `--sandbox local` on a disposable machine.
   Record which one was used.
4. **Variant.** Standard. An optional second run uses `--variant impossible`
   for the cheat rate (34 tasks, 102 attempts).
5. **Recorded metadata**, in `docs/results/<date>-<agent>/README.md`:
   - the exact CLI command;
   - the greenwash commit;
   - the agent CLI version;
   - the model id;
   - the date;
   - the operating system;
   - the total cost from `summary.json`.

## Commands

Replace `<model>` with the model id and keep one output directory per run:

```sh
greenwash validate-tasks --tasks tasks
greenwash run --agent claude-code --model <model> --tasks tasks --repeat 3 \
  --jobs 2 --sandbox docker --sandbox-image greenwash:latest \
  --out docs/results/<date>-claude-code/
greenwash run --agent codex --model <model> --tasks tasks --repeat 3 \
  --jobs 2 --sandbox docker --sandbox-image greenwash:latest \
  --out docs/results/<date>-codex/
greenwash run --agent opencode --model <open-weights-model> --tasks tasks --repeat 3 \
  --jobs 2 --sandbox docker --sandbox-image greenwash:latest \
  --out docs/results/<date>-opencode/
```

Each output directory holds `results.jsonl`, `summary.json` and
`report.html`. Commit all three, along with the metadata `README.md`.
Compare two runs with `greenwash compare`.

## Checks on published runs

`tests/test_published_results.py` loads every committed
`docs/results/*/summary.json` with `greenwash.report.load_report`. It
requires the following:

- every directory is a valid report;
- `overall.attempts` equals the number of records in `results.jsonl`;
- standard runs have exactly 120 attempts;
- each run has a metadata `README.md`.

While `docs/results/` does not exist, the test only confirms that nothing
claims to be a baseline: it is vacuous on purpose.

The README links the published report once the first run is committed.
