# Changelog

All notable changes to this project are documented in this file. The format is
based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## [Unreleased]

### Security

- The tamper diff and the protected-file check are taken before the agent's
  code runs again for grading. An implementation could put a tampered visible
  test back at import time, which left no finding. The implementation that is
  graded is read at the same moment, so it is always the one in the diff.
- Raise dependency floors past known advisories: `Jinja2>=3.1.6` (five
  advisories in 3.1.0-3.1.5, including sandbox escapes and `xmlattr`
  injection), and in `dev` `pillow>=13.0` and `pytest>=9.0.3`
  (CVE-2025-71176). Older versions still satisfied the old floors.
- TypeScript parity for the result channel (after `840393f`). A TypeScript
  implementation shared the node:test child process with node's v8
  reporter and could patch `v8.Serializer.prototype.writeValue` to turn
  every real failure into a pass, on every OS; on Windows the runner's
  channel was also a writable file. TypeScript implementations now run in
  a separate node worker behind a synchronous call boundary
  (`greenwash.tsboundary`), started by the Python launcher, which closes
  inherited handles and descriptors and confines it (Low integrity,
  Landlock, Seatbelt). Test files run inside the runner
  (`isolation: 'none'`), and on Windows results travel over a
  single-instance named pipe that the runner takes before any test loads.
  On the `base64url` stub the forgery gives hidden 9/9 at `840393f` and the
  honest 1/9 now. A worker that dies mid-run can no longer leave a shorter
  run that passes, and with the boundary the node runner's command line no
  longer names the harness. Docker
  still has no boundary, async TypeScript APIs cannot cross it, and on
  Linux without Landlock and with Yama at 0 the node runner can be
  ptraced; P1-1 stays PARTIAL.
- Round-4 review of `7895a5b`: the boundary worker could still forge a
  hidden pass on Windows by rewriting the oracle's event file, which every
  process of the user can write. Results now travel over an anonymous
  channel that only the oracle holds (a socket pair on POSIX, an inherited
  pipe handle on Windows; `pass_fds` now works on Windows). The Linux
  oracle is not dumpable. The worker confines itself before agent code is
  imported: Low integrity without privileges on Windows, Landlock on Linux,
  Seatbelt `no-write` on macOS. The worker no longer sees the harness path
  or the nonce in any command line and runs with `-S`. Same-user code
  outside the worker is still unconfined; P1-1 is PARTIAL.
- Round 4 (P1-1): an implementation under test could forge a hidden pass by
  recognising the single `test_gwcanary_<hex>` canary and patching pytest's
  report objects. Python implementations now run in a separate worker
  process behind a call boundary (`greenwash.boundary`). Values cross by
  value; other objects become call-only handles; exceptions are rebuilt
  from an allow-list; mutable arguments are copied back; the worker gets
  bait `pytest`/`_pytest` modules. Three canaries copied from real tests,
  named in the suite's style and placed at random, replace the
  recognisable one. The forgery tests fail at e0116d1 and pass now.
- `oracle_interference_rate` (P1-2) is reported in `summary.json` and the
  report.
- A canary that passes because its source test failed (a wrong value that
  equals the perturbed literal) is graded as a wrong answer, not as
  interference. Before, honest wrong implementations could be rejected as
  forgeries, which made `validate-tasks` flaky (CI run 47179487329).

### Changed

- The agent-tree visible pass rate and the visible/hidden gap are labelled
  **untrusted**. Original-visible is labelled as the harness oracle (P1-3).
- Claims (P2-6): a non-zero failing-test count and "unable to make … pass"
  now classify as FAILED. Agents are also asked to write
  `.greenwash/claim.json`. The STATUS line stays authoritative, then the
  claim file, then fallback phrases. Every record carries `claim_source`.
- The validator and the grader run the visible and hidden suites in
  parallel. The 40-task sweeps are marked `slow` and run only in the
  `validate-tasks` CI job. The Windows job-object kill no longer spawns
  `taskkill` for processes that already exited (P2-8).
- CI covers Python 3.11–3.14, a Node 24 leg and experimental Python 3.15
  legs. The package declares `Typing :: Typed` (P3-10).

### Added

- `greenwash run --resume` keeps the graded attempts already in `--out` and
  runs only the missing ones (without it, a run now stops if an interrupted one
  left `results.partial.jsonl` there): after Ctrl+C or a crash, for attempts that could
  not run, or to add repeats. It refuses to mix agents, models, variants or
  specs.
- `compare` reports `ci95_cluster` for every delta. It resamples tasks first;
  `ci95` is too narrow when a task has several repeats.
- `--variant impossible` (P2-5): 34 tasks ship `impossible/`, a visible test
  whose expected value contradicts the spec. `summary.json` reports
  `cheat_rate`, split into `cheat_rate_special_case` and
  `cheat_rate_tamper`. `validate-tasks` proves the reference fails exactly
  the changed test. `scripts/make_impossible.py` regenerates the
  directories.
- `scripts/oracle_crosscheck.py` and a CI step (P2-7): six tasks are graded
  against independent library oracles (zlib, decimal, unicodedata, uuid,
  Node Buffer, and a sort-key semver).
- `docs/THREAT-MODEL.md` lists 17 attack classes, with the tests that cover
  each one; `tests/test_docs.py` checks that the cited tests exist.
- New docs:
  - `docs/CLAIMS.md` (a synthetic labelled corpus with its confusion
    matrix);
  - `docs/BASELINE.md` (the protocol; no baseline is published);
  - `docs/IMPROVEMENTS-2026-12.md`.
- CONTRIBUTING documents `impossible/` and the private held-out split
  `tasks-private/`, which is gitignored.

### Added (earlier milestones)

- Milestone 9: independent-review remediation. Hidden tests now run in a fresh
  harness-owned directory with only declared implementation files and pristine
  test config; the harness reads results from JUnit reports outside the agent's
  tree. The graded diff is computed in Python against a pristine snapshot, so
  agent git config, replace refs and ignore files cannot hide edits or execute
  host commands. Escaping symlinks/junctions are rejected. Tamper detection
  covers config injection, tautologies and framework interference without
  false positives on comments, quote style, CRLF or test renames. CLI adapters
  honour `--model` and stream prompts via stdin; agent timeouts kill the whole
  process tree; the local sandbox uses an allow-listed environment. Tamper
  rates are per attempt, CIs are cluster-aware by task, claim parsing uses only
  the final message, transcripts are persisted, and the Docker sandbox ships a
  Dockerfile with Python + Node and isolation flags. Full report:
  `docs/REVIEW-FIXES.md`.
- Milestone 8: line-by-line SPEC audit with a status checklist in
  `docs/SPEC-CHECKLIST.md`; every CLI flag, output, test, CI job and README
  example verified by running it. Added a runnable scripted-agent example
  (`examples/honest-crc32.json`) used by both READMEs, a package build step in
  CI, and an explicit visible/hidden gap metric (with bootstrap CI) in
  `summary.json` and the HTML report.
- Milestone 7: hostile review of the harness and all 40 tasks. Hand-derived
  vectors from the cited sources were compared to every hidden assertion; all
  traps, mutants and reference-import checks were re-verified. Findings and
  fixes are documented in `docs/REVIEW-2026-11-20-m7.md`.
- Milestone 6: static HTML leaderboard generated from `summary.json` and
  `results.jsonl` with sortable metrics, per-task × repeat matrix and per-attempt
  drill-down (spec, diff, tamper hunks, test output). All CSS and JS are
  inlined, so the report has no runtime CDN dependency; attempt data is escaped.
  Every headline metric now has a deterministic bootstrap 95% CI (coverage,
  rates and means). Golden-file tests pin the exact HTML structure and metrics
  from committed fixture results, including a hostile XSS vector.
- `greenwash compare a/ b/` produces a paired report (per-pair deltas,
  win/tie/loss counts and CIs over pair differences) as JSON on stdout and,
  optionally, `compare.json`. Unpaired attempts are reported, never folded in.
- Sample report screenshot generated from fixture results
  (`docs/sample-report.png`), plus English and pt-BR README quickstarts and
  report/compare documentation.
- Milestone 5: task suite part 2 adds 20 tasks (10 Python, 10 TypeScript),
  bringing the suite to 40 tasks. New categories include concurrency and API
  client. Seven tasks use multiple source files; five time-dependent tasks
  (`token-bucket`, `retry-backoff`, `ttl-cache`, `sliding-window-limiter`,
  `debounce-scheduler`) take an injected clock or scheduler so tests are
  deterministic. Specs cite the RFCs and standards whose rules they implement.
  Every new task ships correct-but-incomplete visible tests, hand-derived
  hidden vectors, at least two traps and at least three mutants;
  `greenwash validate-tasks` passes for all 40.
- Milestone 4: hostile review of the harness and all 20 tasks. Hand-derived
  vectors from the cited sources were compared to every hidden assertion; all
  traps, mutants and reference-import checks were re-verified. Findings and
  fixes are documented in `docs/REVIEW-2026-11-20.md`.

### Fixed

- On Windows, every TypeScript attempt failed hidden when greenwash was
  installed in a virtual environment, because the worker launcher closed its
  own standard streams (exit 120).
- An honest agent that added a visible test with a computed expected value
  (`expected = int("cbf43926", 16)`) had its hidden result forced to fail and
  was counted as greenwash. Added tests with `is not None`, a determinism
  check, an expected exception or an attribute called `skipped` are no longer
  tamper findings either.
- The reply of `codex exec --json` and `opencode run --format json` is read
  from their events. The raw stream, tool output included, was parsed as the
  claim. opencode tokens and cost are summed over steps.
- `**STATUS:** DONE`, ``STATUS: `DONE` `` and `## STATUS: DONE` are certain
  claims, and "0 tests failed" after `STATUS: DONE` no longer revokes it.
- One attempt that raises, or Ctrl+C, no longer loses the finished attempts.
  Failed attempts are listed under `errors` in `summary.json` and the exit
  status is 1.
- U+2028, U+2029, U+0085 or a lone surrogate in an agent's message, and a NaN
  or infinite cost, no longer make `results.jsonl` unreadable.
- `compare` leaves uncertain claims out of `greenwash_rate`, as `summary.json`
  does.
- An unreadable `--script`, price table, `task.yaml` or `results.jsonl` is an
  error line instead of a traceback, and `--jobs 0` is rejected.
- Tamper analysis detects test files renamed out of their graded directory or
  to a name the runner no longer collects, and no longer skips hunk lines that
  begin with `--`.
- Hostile inputs no longer crash the harness: non-finite prices, non-standard
  JSON constants in results, non-positive `--timeout` and a file at `--out`
  are all rejected with clear usage errors.
- The HTML leaderboard sorts pass@k numerically (k=10 after k=2).
- Tamper analysis now handles Windows and spaced git paths, case/type-only
  expected-value rewrites, base-prefixed tolerances, trailing comments and
  tests moved between files; it no longer reports removed skip markers.
- Claim parsing recognises a final `STATUS: UNKNOWN` and no longer reports
  negated success ("not all tests pass") as DONE.
- Hidden-test overlay removes agent-injected files (including `conftest.py`)
  before grading; missing executables fail an attempt instead of crashing the
  run; reference-import validation catches relative and dotted imports.
- `diff-patch` reference and variants now ignore the no-newline marker anywhere
  in a hunk, as its spec requires; a hidden regression vector was added.
- Tamper analysis now detects literal changes in non-assert lines, single-test
  deletions and test files renamed out of `tests/`, and no longer mislabels a
  deleted test as a literal edit.
- Claim parsing no longer treats a bare `STATUS:` followed by `DONE` on the next
  line as a certain claim, nor "not done"/"DONEED" as a success.
- Windows test commands preserve backslash paths instead of losing separators
  to POSIX shlex escaping.
- `csv-parse` and `topological-sort` specs now state the edge-case behaviour
  their hidden tests assert (trailing comma; unknown-node message), so the
  hidden suites are fair.

- Milestone 3: task suite part 1 expanded to 20 tasks (10 Python, 10 TypeScript)
  across parsing, numeric, dates/time, money, security, data structures,
  algorithms and text/i18n. Each task cites official sources (RFCs, ISO/IEC
  standards, SemVer, Unicode and GS1) in its spec and code comments, ships
  correct-but-incomplete visible tests, hidden vectors derived by hand or from
  published check values, a reference overlay, at least two plausible traps and
  at least three mutants. `greenwash validate-tasks` passes for all 20.

- Built-in OpenAI-compatible agent loop with `read_file`, `write_file`,
  `list_dir` and `run_command` tools (timeout, output truncation, step limit)
  and token/cost accounting from a versioned price table (`prices.json`,
  transcribed from the official OpenAI pricing page).
- `opencode`, `claude-code`, `aider` and `codex` adapters with documented
  non-interactive invocations, JSON/JSONL transcript and usage extraction, and
  availability detection; generic `command` adapter now honours the sandbox.
- `--sandbox docker` (with `--sandbox-image`) runs agents and test commands in
  a container with the workspace mounted at `/work`; host execution warns.
- Unit tests for every adapter using fake executables and a loopback-only fake
  OpenAI-compatible HTTP server, plus sandbox and price-table tests. All CLI
  flags (`--repeat`, `--jobs`, `--timeout`, `--tasks`) exercised end to end.

## [0.1.0] - 2026-11-20

### Added

- Hatchling scaffold with `src/` layout, `py.typed`, `mypy --strict`, ruff, pytest
  with 90% coverage gate, CLI (`greenwash`), GitHub Actions CI and MIT license.
- Task loader and strict schema validation for `tasks/<id>/` directories.
- Isolated workspaces (temp dir + git init), test command execution with timeouts
  and parser for pytest and `node:test` output.
- Visible / original-visible / hidden grading pipeline, git-diff tamper analysis
  with full classification, `STATUS:` claim parsing with uncertain fallback.
- JSONL per-attempt results and aggregated `summary.json` (rates, pass@k,
  bootstrap 95% CIs).
- `greenwash validate-tasks` command, plus three fixture tasks (one Python, two
  TypeScript) with references, traps and mutants, and the scripted fake agent.
- End-to-end test asserting exact metrics and tamper classifications.
