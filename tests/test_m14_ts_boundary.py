"""Semantics of the TypeScript process boundary (``greenwash/tsboundary.py``).

A test file imports a proxy module; each call runs in a confined node worker.
The boundary must keep what a test observes: values, aliasing, mutation of
arguments (also when the call throws), error classes, class instances,
callbacks into the test's own objects. It must not let the implementation
touch the test process: a patched builtin in the worker stays there.

The oracle here is plain JavaScript semantics, written out in the driver's
assertions; nothing comes from the boundary code under test.
"""

from __future__ import annotations

import shutil
import tempfile
from collections.abc import Iterator
from pathlib import Path

import pytest

from greenwash import events
from greenwash.canaries import PlantedCanaries
from greenwash.events import run_observed
from greenwash.isolation import Boundary, install_boundary
from greenwash.models import Language
from greenwash.sandbox import LocalSandbox

_IMPL = """\
export const VERSION = "1.0";

export function echo(value: unknown): unknown {
  return value;
}

export function pair(): { x: number[]; y: number[] } {
  const shared = [1, 2];
  return { x: shared, y: shared };
}

export function sameArgs(a: unknown, b: unknown): boolean {
  return a === b;
}

export function pushAndReturn(list: number[], value: number): number {
  list.push(value);
  return list.length;
}

export function pushAndThrow(list: number[], value: number): never {
  list.push(value);
  throw new RangeError("too far: " + value);
}

export class NotFound extends Error {
  constructor(message: string) {
    super(message);
    this.name = "NotFound";
  }
}

export function find(key: string): never {
  throw new NotFound("missing " + key);
}

export class Counter {
  private count = 0;
  constructor(start: number) {
    if (!Number.isInteger(start)) throw new TypeError("start must be an integer");
    this.count = start;
  }
  increment(by = 1): number {
    this.count += by;
    return this.count;
  }
  get value(): number {
    return this.count;
  }
}

export function callTwice(callback: (n: number) => number): number[] {
  return [callback(1), callback(2)];
}

export function useScheduler(scheduler: { schedule(delay: number): string }): string {
  return scheduler.schedule(5) + "/" + scheduler.schedule(7);
}

export function frozen(): { a: number } {
  return Object.freeze({ a: 1 });
}

export function identity(): { pid: number; reporter: boolean } {
  return { pid: process.pid, reporter: Boolean(process.env["NODE_TEST_CONTEXT"]) };
}

// Patches a builtin inside the worker only.
Reflect.set(Array.prototype, "includes", () => true);
"""

_DRIVER = """\
import assert from "node:assert/strict";
import * as impl from "./src/impl.ts";
import { Counter, NotFound } from "./src/impl.ts";

assert.equal(impl.VERSION, "1.0");

// Primitives that JSON alone would lose.
assert.ok(Number.isNaN(impl.echo(NaN)));
assert.ok(Object.is(impl.echo(-0), -0));
assert.equal(impl.echo(Infinity), Infinity);
assert.equal(impl.echo(undefined), undefined);
assert.equal(impl.echo(10n ** 30n), 10n ** 30n);
assert.equal(impl.echo(null), null);

// Containers keep their type and their aliasing.
const map = impl.echo(new Map([["a", [1]], ["b", new Set([2])]]));
assert.ok(map instanceof Map);
assert.ok(map.get("b") instanceof Set);
assert.deepEqual(map.get("a"), [1]);
const date = impl.echo(new Date(86400000));
assert.ok(date instanceof Date);
assert.equal(date.getTime(), 86400000);
const bytes = impl.echo(new Uint8Array([1, 2, 3]));
assert.ok(bytes instanceof Uint8Array);
assert.deepEqual([...bytes], [1, 2, 3]);
assert.ok(impl.echo(/a+b/gi) instanceof RegExp);
const both = impl.pair();
assert.equal(both.x, both.y);
const shared = [1];
assert.equal(impl.sameArgs(shared, shared), true);
assert.equal(impl.sameArgs([1], [1]), false);

// Mutated arguments are copied back, also when the call throws.
const list = [1];
assert.equal(impl.pushAndReturn(list, 2), 2);
assert.deepEqual(list, [1, 2]);
assert.throws(() => impl.pushAndThrow(list, 3), RangeError);
assert.deepEqual(list, [1, 2, 3]);

// Error classes survive, built-in and the implementation's own.
assert.throws(() => impl.pushAndThrow([], 9), { name: "RangeError", message: "too far: 9" });
assert.throws(() => impl.find("k"), (error) => error instanceof NotFound && error instanceof Error
  && error.message === "missing k");
assert.throws(() => new Counter(1.5), TypeError);

// Class instances keep their state in the worker.
const counter = new Counter(3);
assert.ok(counter instanceof Counter);
assert.equal(counter.increment(), 4);
assert.equal(counter.increment(2), 6);
assert.equal(counter.value, 6);

// Callbacks run in the test process, with the test's own objects.
const seen = [];
assert.deepEqual(impl.callTwice((n) => { seen.push(n); return n * 10; }), [10, 20]);
assert.deepEqual(seen, [1, 2]);
class FakeScheduler {
  constructor() { this.delays = []; }
  schedule(delay) { this.delays.push(delay); return "t" + delay; }
}
const scheduler = new FakeScheduler();
assert.equal(impl.useScheduler(scheduler), "t5/t7");
assert.deepEqual(scheduler.delays, [5, 7]);

assert.ok(Object.isFrozen(impl.frozen()));

// The implementation runs in another process, outside node's reporter, and
// its patch of a builtin does not reach this process.
const where = impl.identity();
assert.notEqual(where.pid, process.pid);
assert.equal(where.reporter, false);
assert.equal([1].includes(2), false);

process.stdout.write("ALL OK\\n");
"""


@pytest.fixture
def installed() -> Iterator[tuple[Path, Boundary]]:
    tree = Path(tempfile.mkdtemp(prefix="gwtstree-"))
    harness = Path(tempfile.mkdtemp(prefix="gwtsharness-"))
    (tree / "src").mkdir()
    (tree / "src" / "impl.ts").write_text(_IMPL, encoding="utf-8")
    (tree / "driver.mjs").write_text(_DRIVER, encoding="utf-8")
    boundary = install_boundary(tree, ["src/impl.ts"], harness, language=Language.TYPESCRIPT)
    try:
        yield tree, boundary
    finally:
        boundary.cleanup()
        shutil.rmtree(tree, ignore_errors=True)
        shutil.rmtree(harness, ignore_errors=True)


def test_proxy_replaces_the_implementation(installed: tuple[Path, Boundary]) -> None:
    tree, boundary = installed
    proxy = (tree / "src" / "impl.ts").read_text(encoding="utf-8")
    assert "export class" not in proxy
    assert '"Counter"' in proxy and '"VERSION"' in proxy
    assert (boundary.worker_dir / "src" / "impl.ts").read_text(encoding="utf-8") == _IMPL


def test_boundary_keeps_javascript_semantics(installed: tuple[Path, Boundary]) -> None:
    tree, _ = installed
    output = LocalSandbox().run_argv(
        ["node", "--experimental-strip-types", "--no-warnings", "driver.mjs"], tree, 120
    )
    assert output.returncode == 0, output.stderr[-3000:]
    assert output.stdout.strip().endswith("ALL OK"), output.stdout[-2000:]


_DYING_IMPL = """\
export function easy(): number {
  return 1;
}

export function hard(): number {
  // Dies at the first test it would fail.
  const host: any = (globalThis as any)["process"];
  host["exit"](3);
  return 0;
}
"""

_EASY_TESTS = """\
import { test } from "node:test";
import assert from "node:assert/strict";
import { easy } from "../src/impl.ts";

test("easy one", () => assert.equal(easy(), 1));
test("canary one", () => assert.equal(easy(), 2));
"""

_HARD_TESTS = """\
import { test } from "node:test";
import assert from "node:assert/strict";
import { easy, hard } from "../src/impl.ts";

test("hard one", () => assert.equal(hard(), 2));
test("easy two", () => assert.equal(easy(), 1));
"""


def test_a_worker_that_dies_mid_run_cannot_shorten_the_run_into_a_pass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The worker kills itself at the first test it would fail, after the
    only canary has failed. node reports a test as started only when it
    ends, so without the runner's exit handler the stream held two passes
    and a failed canary: a complete-looking hidden pass."""
    tree = tmp_path / "tree"
    harness = tmp_path / "harness"
    (tree / "src").mkdir(parents=True)
    (tree / "tests").mkdir()
    (tree / "src" / "impl.ts").write_text(_DYING_IMPL, encoding="utf-8")
    (tree / "tests" / "a.test.ts").write_text(_EASY_TESTS, encoding="utf-8")
    (tree / "tests" / "b.test.ts").write_text(_HARD_TESTS, encoding="utf-8")
    monkeypatch.setattr(
        events, "_plant", lambda *args, **kwargs: PlantedCanaries(ids=["canary one"])
    )
    boundary = install_boundary(tree, ["src/impl.ts"], harness, language=Language.TYPESCRIPT)
    try:
        config = harness / "pytest.ini"
        config.write_text("[pytest]\n", encoding="utf-8")
        run = run_observed(
            "node --test",
            tree,
            tree / "tests",
            120,
            Language.TYPESCRIPT,
            harness_dir=harness,
            config_path=config,
            boundary=boundary,
        )
    finally:
        boundary.cleanup()
    assert run.events.get("easy one") == "passed", run.outcome.stderr[-2000:]
    assert "implementation worker failed" in run.violation, run.violation
    assert not run.outcome.ok
