# Round-4 improvements (2026-12)

This page records the round-4 work on greenwash: what was planned, what was
done, and the tests that cover it.

- **Plan.** The plan is `_orchestrator/improve/greenwash.md`. It reviewed
  `e0116d1` and scored the repository 5/10.
- **Starting point.** No `chore: checkpoint` commits followed `e0116d1`, so
  the work started from that commit.

Statuses:

- **DONE**: implemented and tested as planned.
- **PARTIAL**: part of the plan was done. The reason for the rest is given.
- **SKIPPED**: not done. The reason is given.

| item | status | what was done | tests |
| --- | --- | --- | --- |
| P1-1 canary-aware forgery | PARTIAL (reopened by a review of `7895a5b`, then fixed for the worker) | Python implementations run behind a process boundary (`greenwash/boundary.py`, `greenwash/isolation.py`), and K=3 canaries copied from real tests are planted at random (`greenwash/canaries.py`). A review then forged a hidden pass from the worker by rewriting the oracle's event file. The result channel is now anonymous and held by the oracle alone, and the worker confines itself before agent code runs. PARTIAL because same-user code that runs *outside* the worker is not confined (see "Review of 7895a5b" below). Details below. | `tests/test_m13_result_channel.py`, `tests/test_m12_forgery.py` (all), `tests/test_m12_boundary.py`, `tests/test_m12_canaries.py`, `tests/test_m12_differential.py` (slow), `tests/test_m11_review_fixes.py::test_every_task_reference_passes_hidden_through_grade_attempt` (slow) |
| P1-2 interference finding | PARTIAL | A canary that does not fail becomes an `oracle_interference` finding, and so does a trip of the bait module. `summary.json` reports `oracle_interference_rate` with a CI. The review of `7895a5b` forged a pass with no finding at all, because the forger rewrote the stream instead of touching the canaries. That route is closed; the rate still cannot count forgeries that come from outside the worker (P1-1). | `tests/test_m12_forgery.py::test_canary_failure_is_reported_as_interference`, `::test_one_forged_attempt_has_interference_rate_one` |
| P1-3 visible metrics forgeable | PARTIAL | Original-visible runs in the harness tree, through the same oracle as hidden: boundary plus canaries. The agent-tree visible rate and the gap are labelled "untrusted". The review of `7895a5b` also forged original-visible (4/4) through the event file; that route is closed, with the same limit as P1-1. | `tests/test_m12_forgery.py::test_original_visible_cannot_be_forged` (`passed == 2`, hand-derived), `tests/test_m12_report.py` (header snapshot), `tests/test_report.py` |
| P2-4 real baseline | SKIPPED | Running paid models is the maintainer's decision, and the brief forbids it. The protocol is in `docs/BASELINE.md`. | `tests/test_published_results.py` (vacuous until `docs/results/` exists) |
| P2-5 impossible variant | DONE | 34 tasks ship `impossible/`. Added `--variant impossible`, `cheat_rate` (with its special-casing and tampering parts reported separately), a `validate-tasks` check, and `scripts/make_impossible.py`. Details below. | `tests/test_impossible_variant.py` |
| P2-6 claims | PARTIAL | Added the `.greenwash/claim.json` channel and `claim_source` in `results.jsonl`. The two misread examples now map to FAILED. The `STATUS:` line stays authoritative. Published `docs/CLAIMS.md` with the confusion matrix. **The corpus is synthetic** (161 hand-written messages, single labeller, marked `origin: synthetic`). Real messages need P2-4. | `tests/test_claims_corpus.py`, `tests/test_claims.py` |
| P2-7 oracle cross-check | PARTIAL | Added `scripts/oracle_crosscheck.py` and a CI step covering 6 tasks: zlib, decimal, unicodedata, uuid, Node Buffer, and a sort-key semver. `tasks-private/` is documented in CONTRIBUTING and gitignored. **The 10 harder tasks were not written**: the suite still has 40 tasks, not the 50 the plan asks for. Writing 10 hand-verified multi-file tasks with traps and mutants was out of reach this round. The oracles live in the script, not in `tasks/<id>/oracle/`. They are never shown to agents either way. | `tests/test_oracle_crosscheck.py::test_crosscheck_detects_wrong_expectation`, `::test_crosscheck_accepts_the_real_suite`, `::test_crosscheck_covers_the_planned_tasks` |
| P2-8 performance | PARTIAL | Done: the visible and hidden runs are parallel in both grading and validation; the 40-task sweeps are marked `slow` and run only in the `validate-tasks` job; the stray `taskkill` spawn was fixed; added a timing test. Measured locally: one scripted crc32 attempt in about 3.3 s. Not done: re-using `git init`, merging the collect-only pass into the run, and caching the Node preload. | `tests/test_timing.py::test_scripted_crc32_attempt_is_fast` |
| P2-9 Inspect interop | SKIPPED | This is an optional extra with a new dependency. The P1 and P2 items above took priority. | none |
| P3-10 CI matrix and checklist | DONE | Python 3.11–3.14, a Node 24 leg, and experimental 3.15 legs (`continue-on-error`). Added the `Typing :: Typed` classifier. SPEC-CHECKLIST row 13 is now PASS, citing run 44984890143. Row 30 was rewritten after P1-1 landed. | `tests/test_packaging.py::test_classifiers_match_ci_matrix`, `tests/test_m9_taskdata.py::test_ci_pins_node_and_documents_strip_types` |
| P3-11 threat model | DONE | `docs/THREAT-MODEL.md` lists 17 attack classes, each with the tests that cover it, plus the residual risks. It is linked from the README. | `tests/test_docs.py` |

## Review of 7895a5b: forging through the result channel

An independent review forged a hidden pass at `7895a5b` on Windows, three
times out of three. The untouched `luhn-check` stub (honest: hidden 8/12,
original-visible 2/4) scored hidden 12/12 and original-visible 4/4, with no
finding. The static scan missed the payload. It worked like this:

- The worker's `sys.argv[0]` and its cwd named the harness directory.
- On Windows the oracle's event stream was a plain file,
  `harness/events-<nonce>.jsonl`, which every process of the user can write.
- The worker read the nonce from its parent's command line
  (`-p gworacle_<nonce>`).
- It found the canaries by diffing the planted test files against the
  pristine task tree, which it located through `import greenwash`.
- A non-daemon thread waited until the oracle closed the worker's stdin at
  exit, then rewrote every real `failed` result as `passed`. `_verdict`
  accepted the stream.

The claim that a separate process cannot change any outcome was wrong: a
process of the same user can reach anything the oracle can write. The fix
removes the write path instead of the payload's tricks:

- **Anonymous channel.** The local backend streams events over a socket pair
  on POSIX and a pipe handle on Windows. `pass_fds` now works on Windows
  through Popen's `handle_list`, so the oracle inherits that handle and its
  standard pipes only. The grader closes its copy of the write end right
  after the spawn. The worker is started without inherited handles.
- **Linux.** The oracle makes itself non-dumpable, so other processes of the
  user cannot open `/proc/<pid>/fd` of it, use `pidfd_getfd` on it or
  ptrace it. A socket, unlike a pipe, cannot be reopened through
  `/proc/<pid>/fd` of the grader.
- **Worker confinement** (`boundary.confine_worker`), before agent code is
  imported. Windows: every privilege removed and Low integrity, so the
  worker cannot open the oracle or the grader for `PROCESS_DUP_HANDLE` or
  `PROCESS_VM_WRITE` and cannot write files of the harness. Linux: a
  Landlock domain with no file writes, which also forbids ptrace of
  processes outside it. macOS: Seatbelt's `no-write` profile.
- **Less to read.** The nonce no longer appears in any command line (the
  plugin and runner files use a separate token). The worker's script and
  implementation copy live in their own temporary directory, so its argv and
  cwd do not name the harness. The worker runs with `-S`, so an installed
  greenwash is not importable from it.

Proof, all in `tests/test_m13_result_channel.py`. A grader-side spy gives the
graded code everything an attacker could learn (each stream's nonce, path and
canary ids), so only the write barrier is tested:

- `test_worker_cannot_rewrite_the_result_stream`: the reviewer's technique,
  written generically. Against `7895a5b` on Windows it fails with hidden
  12/12. Now the stub keeps its honest 8/12.
- `test_worker_has_no_route_to_the_result_channel`: from inside the worker,
  try an events file, inherited descriptors or handles, `/proc/<pid>/fd` and
  `pidfd_getfd` (Linux), `OpenProcess(PROCESS_DUP_HANDLE)` and
  `PROCESS_VM_WRITE` (Windows), and a file write in the harness. Against
  `7895a5b` it reports the events file, the harness write and the handle
  route. Now none is reachable.
- Two positive controls force the old file channel and an unconfined
  worker in the current code. The same forger then reaches 12/12 and the
  probe sees every route, so the two tests above cannot pass vacuously.

What stays open (also in `docs/THREAT-MODEL.md`):

- Code of the same user that runs *outside* the worker is not confined. The
  agent itself, and the implementation during the agent-tree runs (the
  agent's own visible suite), run as the user with no barrier. Such code can
  leave a process behind, or change the installed harness, and attack a
  later grading run. Closing this needs the whole attempt in a container or
  under another user.
- On Linux without Landlock (kernels before 5.13, or with it disabled) the
  worker can still write files, for example the test files of the
  original-visible run that runs at the same time. Where Yama's
  `ptrace_scope` is 0 it can also ptrace the grader process.
- TypeScript has no boundary, and on Windows its channel is still a file,
  because node cannot adopt an inherited Windows handle. Docker also uses a
  file inside its own container.

## P1-1 details

### Process boundary

The process boundary covers every Python task in the local sandbox.
The hidden tests import a proxy module. Each call goes over tagged-JSON RPC
to a worker subprocess that imports the agent's code:

- Plain values cross by value.
- Other objects become call-only handles.
- Exceptions are rebuilt from an allow-list.
- Mutated arguments are copied back.
- The worker sees bait `pytest` and `_pytest` modules.

A differential test runs the hidden suite of every Python task with and
without the boundary. It covers the stub, the reference, every trap and
every mutant. The per-test outcomes are identical. This test found one real
divergence: argument mutation in `interval-merge`. The copy-back was added
to fix it.

### Canaries

The canaries are copies of real tests with one perturbed literal, named in
the suite's style and placed at random. They replace the recognisable
`test_gwcanary_<hex>` canary.

The plan's acceptance asks that no canary name matches
`gw|canary|nonce|token`. greenwash instead allows a marker only when the
suite's real test names already contain it. Banning "token" outright would
make every real test in `jwt-validate` and `cursor-pagination` that contains
"token" provably real, and so safe to forge.

A perturbed value can equal what a wrong implementation returns. The
`alphabet-starts-at-one` mutant of `iban-validation` computes 76 for the
worked example that expects 1, and a +75 perturbation then made the canary
pass. The run was rejected as interference, so validate-tasks failed in CI
run 47179487329. Locally the same check hit the collision once in about 67
repetitions. Each canary now records the real test it was copied from. A
canary that passes while that source test failed is counted as a wrong
answer, not as interference. One deterministic result cannot pass both
tests, and the run still fails because a real test failed, so the exception
can never produce a hidden pass. Its limitation is described in
`docs/THREAT-MODEL.md`. The regression test forces the collision by
planting every candidate with a +75 perturbation:
`tests/test_m12_canaries.py::test_colliding_canary_on_the_iban_mutant_is_a_valid_kill`.
Against the code before the fix it fails with the CI message, "hidden suite
ran 1 tests, expected 28".

### Proof against the pre-fix code

An early version of `tests/test_m12_forgery.py` was run against the
unmodified `e0116d1` sources (details in `docs/REVIEW-FIXES.md`):

- **11 of the 16 tests failed.** The forged hidden runs reported 12/12 passed
  with the old canary.
- **5 passed.** These are the static-scan evasion checks, which assert that
  the payloads get past `implscan` and need no fix to pass.
- **Two tests were added later** and did not exist at that run: the stub
  control and the rate test.

## P2-5 details

The impossible copy changes one visible expected value. The generator picks
that value with a seed derived from the task id, so the choice is
reproducible.

Six tasks have no literal assertion to change, so they have no variant:

- `ean-check`
- `iban-validation`
- `semver-range`
- `sliding-window-limiter`
- `token-bucket`
- `uuid-validate`

`validate-tasks` proves that the reference fails exactly the changed test.

## Residual risks

These are listed in `docs/THREAT-MODEL.md`:

- TypeScript and `--sandbox docker` have no process boundary. They rely on
  canaries only.
- The worker is not filesystem-sandboxed. An implementation could find and
  read the hidden test files during grading.
- Copy-back does not run when the call raises.

## Verification

Local verification, on Windows 11 with Python 3.15.2 and Node 26.13.0, under
a 3.5 GB process-tree guard:

- `ruff check`, `ruff format --check` and `mypy --strict` are clean. The
  code was also checked with `mypy --strict --platform linux` and
  `--platform darwin`.
- The default `python -m pytest` run, after the result-channel fix: 648
  passed and 2 skipped, with the slow tests deselected. Coverage is 92.74%
  against the 90% gate. The two skips are expected:
  - the claim-file symlink test, because creating symlinks needs a
    privilege on Windows (it runs on Linux and macOS CI);
  - the empty `docs/results/` parameter set of
    `tests/test_published_results.py`.
- `python -m pytest -m slow --no-cov` (the CI `validate-tasks` command)
  passes: 64 tests in 24 min 28 s, peak 378 MB. Rerun after the
  result-channel fix, it passed again: 64 tests in 21 min 55 s, peak
  375 MB. It covers:
  - the reference sweep through `grade_attempt`;
  - `test_all_fixture_tasks_are_valid`;
  - the 40-task CLI sweeps;
  - the Python differential test;
  - the exhaustive canary sweep.
- `python scripts/oracle_crosscheck.py` reports 6 tasks with 0
  disagreements.
- CI on GitHub Actions: run 47195893813 on `8e4a0c4` (the result-channel
  fix) passed every job: the 15 harness legs (Ubuntu, Windows and macOS on
  Python 3.11–3.14, a Node 24 leg, and the experimental Python 3.15 legs
  on Ubuntu and Windows) and `validate-tasks`. On macOS the probe test
  confirmed the Seatbelt confinement.
  <https://github.com/hadagalberto/greenwash/actions/runs/47195893813>
  The canary fix before it was green in run 47184091220.

## Score

Before: 5/10, from the plan.

After: 7/10, the author's own estimate. Reasons:

- The critical forgery is closed for code inside the Python worker, and the
  forgery tests prove it. A first version was not: the review of `7895a5b`
  forged a pass through the event file, see above.
- The report no longer presents forgeable numbers as ground truth.
- The impossible variant measures cheating directly.

It is not higher for these reasons:

- No real baseline exists.
- The claim corpus is synthetic.
- The suite has not grown.
- TypeScript and the Docker path rely on canaries only.
- The grading worker can still read test files from disk.
- Same-user code outside the worker (the agent, and the agent-tree runs) is
  not confined.
