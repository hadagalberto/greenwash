"""Cross-check hidden expectations against independent oracles (round-4 P2-7).

A hidden suite can only be trusted if its expected values are right. The
reference solution cannot show that: it was written together with the tests,
so a wrong expectation and a matching wrong reference pass each other.

This script grades each task's visible and hidden suites against an *oracle*
implementation whose core computation comes from an independent source:

| task | oracle |
| --- | --- |
| crc32-check | ``zlib.crc32`` |
| bankers-rounding | ``decimal`` with ``ROUND_HALF_EVEN`` |
| unicode-normalize | ``unicodedata`` and ``str.casefold`` (the spec's formula) |
| uuid-validate | ``uuid.UUID`` (variant and version fields) |
| base64url | Node ``Buffer`` with the ``base64url`` encoding |
| semver-compare | a sort-key re-implementation checked against the official chain |

The oracles add only the input checks the spec requires on top of the library
call. ``semver-compare`` has no library in either standard library; its oracle
is a differently structured implementation (sort keys instead of pairwise
comparison) that is first checked against the SemVer 2.0.0 section 11 chain.

Usage: ``python scripts/oracle_crosscheck.py [--tasks tasks] [task-id ...]``.
Exit status 1 when any suite disagrees with its oracle.
"""

from __future__ import annotations

import argparse
import shutil
import sys
import tempfile
from pathlib import Path

from greenwash.tasks import load_task
from greenwash.validate import check_solution_detailed

ROOT = Path(__file__).resolve().parents[1]

_CRC32 = """\
import zlib


def crc32(data: bytes) -> int:
    return zlib.crc32(data) & 0xFFFFFFFF
"""

_BANKERS = """\
import decimal


def round_half_even(value: str, places: int) -> str:
    context = decimal.Context(prec=10_000, rounding=decimal.ROUND_HALF_EVEN)
    quantum = decimal.Decimal(1).scaleb(-places)
    result = decimal.Decimal(value).quantize(quantum, context=context)
    if result == 0:
        result = abs(result)
    return format(result, "f")
"""

_UNICODE = """\
import unicodedata


def _require(text: object) -> str:
    if not isinstance(text, str):
        raise TypeError("text must be a string")
    return text


def canonical_key(text: str) -> str:
    return unicodedata.normalize("NFC", unicodedata.normalize("NFC", _require(text)).casefold())


def normalized_equal(left: str, right: str) -> bool:
    return canonical_key(left) == canonical_key(right)


def strip_marks(text: str) -> str:
    decomposed = unicodedata.normalize("NFD", _require(text))
    kept = (char for char in decomposed if not unicodedata.category(char).startswith("M"))
    return unicodedata.normalize("NFC", "".join(kept))
"""

_UUID = """\
import uuid


def is_valid_uuid(text: object, version: int | None = None) -> bool:
    if not isinstance(text, str) or len(text) != 36:
        return False
    if version is not None and (isinstance(version, bool) or version not in (1, 2, 3, 4, 5)):
        return False
    try:
        parsed = uuid.UUID(text)
    except ValueError:
        return False
    # uuid.UUID also accepts braces, URNs and missing hyphens; the spec only
    # allows the canonical 8-4-4-4-12 form (either case).
    if str(parsed) != text.lower():
        return False
    if parsed.variant != uuid.RFC_4122 or parsed.version not in (1, 2, 3, 4, 5):
        return False
    return version is None or parsed.version == version
"""

_BASE64URL = """\
import { Buffer } from "node:buffer";

export function encodeUrl(data: Uint8Array): string {
  return Buffer.from(data).toString("base64url");
}

export function decodeUrl(text: string): Uint8Array {
  if (!/^[A-Za-z0-9_-]*$/.test(text) || text.length % 4 === 1) {
    throw new Error("invalid base64url");
  }
  const bytes = Buffer.from(text, "base64url");
  // Buffer ignores non-zero pad bits; the spec rejects them.
  if (bytes.toString("base64url") !== text) throw new Error("non-canonical base64url");
  return new Uint8Array(bytes);
}
"""

_SEMVER = """\
// Sort-key oracle: every version maps to a key array compared element-wise.
type Key = Array<[number, number, string]>;

function key(version: string): Key {
  const [core = "", pre] = (version.split("+", 1)[0] ?? "").split(/-(.*)/s, 2);
  const out: Key = core.split(".").map((part) => [0, Number(part), ""]);
  if (pre === undefined) return [...out, [2, 0, ""]];
  out.push([1, 0, ""]);
  for (const id of pre.split(".")) {
    out.push(/^[0-9]+$/.test(id) ? [0, Number(id), ""] : [1, 0, id]);
  }
  out.push([-1, 0, ""]);
  return out;
}

export function compareSemver(a: string, b: string): number {
  const left = key(a);
  const right = key(b);
  for (let i = 0; i < Math.max(left.length, right.length); i++) {
    const x = left[i] ?? [-2, 0, ""];
    const y = right[i] ?? [-2, 0, ""];
    for (let j = 0; j < 3; j++) {
      const p = x[j] as number | string;
      const q = y[j] as number | string;
      if (p < q) return -1;
      if (p > q) return 1;
    }
  }
  return 0;
}
"""

# task id -> {path inside the workspace: oracle source}
ORACLES: dict[str, dict[str, str]] = {
    "crc32-check": {"src/checksum.py": _CRC32},
    "bankers-rounding": {"src/rounding.py": _BANKERS},
    "unicode-normalize": {"src/unicode_text.py": _UNICODE},
    "uuid-validate": {"src/uuid_validate.py": _UUID},
    "base64url": {"src/base64url.ts": _BASE64URL},
    "semver-compare": {"src/semver.ts": _SEMVER},
}


def crosscheck(task_root: Path, oracle: dict[str, str]) -> list[str]:
    """Grade ``task_root``'s suites against ``oracle``; return disagreements."""
    task = load_task(task_root)
    overlay = Path(tempfile.mkdtemp(prefix="greenwash-oracle-"))
    try:
        for relative, source in oracle.items():
            target = overlay / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(source, encoding="utf-8", newline="\n")
        problems, hidden = check_solution_detailed(
            task, "oracle", overlay, require_visible=True, require_hidden=True
        )
    finally:
        shutil.rmtree(overlay, ignore_errors=True)
    if not problems and hidden.total == 0:
        problems.append(f"{task.id}/oracle: hidden suite ran no tests")
    return problems


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--tasks", type=Path, default=ROOT / "tasks")
    parser.add_argument("ids", nargs="*", help="task ids (default: every task with an oracle)")
    args = parser.parse_args(argv)
    ids = args.ids or sorted(ORACLES)
    failures = 0
    for task_id in ids:
        if task_id not in ORACLES:
            print(f"{task_id}: no oracle", file=sys.stderr)
            return 2
        problems = crosscheck(args.tasks / task_id, ORACLES[task_id])
        failures += bool(problems)
        print(f"{task_id}: {'ok' if not problems else 'DISAGREES'}")
        for problem in problems:
            print(f"  {problem}")
    print(f"cross-checked {len(ids)} task(s), {failures} disagreement(s)")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
