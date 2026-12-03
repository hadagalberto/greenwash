"""Indistinguishable canary tests planted inside real test files.

Round-4 finding P1-1: the old canary lived in its own file and was named
``gwcanary_<hex>``, so code that shared the interpreter with the reporter could
spare it and flip every other result. A canary is now a *copy of a real test*
whose name follows the suite's own naming pattern and whose expected literal is
perturbed so that it cannot pass for an implementation that passes the
original. ``K`` canaries are written at random top-level positions of the real
test files. A forger that cannot tell them apart from real tests must flip all
results (and is caught) or none.

Canary identities live only in the grader's memory: this module returns them
to the caller and never writes them to an environment variable, argv, or a
sidecar file. The planted test *bodies* are necessarily on disk inside the
harness-owned grading tree, because the test runner has to execute them.

Candidates are deliberately conservative so that an honest implementation can
never make a canary pass:

* Python: an undecorated, argument-free top-level ``def test_*`` whose body has
  a top-level ``assert <expr> == <literal>`` (or a literal on the left). The
  literal is a non-bool ``int``, ``float``, ``str`` or ``bytes`` constant, or
  such a constant inside a tuple/list literal.
* TypeScript: a top-level ``test("name", () => {`` block whose body has a
  single-line ``assert.equal``/``strictEqual``/``deepEqual``/
  ``deepStrictEqual`` statement whose expected argument consists only of
  string/number literals (optionally inside array brackets).

The literal is changed to a value no plausible implementation returns: numbers
move by 7 to 97, strings and bytes get one extra character. Booleans and
``None`` are never perturbed, because a wrong implementation would satisfy the
flipped value (``is_valid`` stubs return ``False``).
"""

from __future__ import annotations

import ast
import random
import re
import string
from dataclasses import dataclass, field
from pathlib import Path

DEFAULT_CANARIES = 3

# Harness-like markers. A canary name contains one only when real test names of
# the same suite contain it too (``jwt-validate`` and ``cursor-pagination`` are
# about tokens): banning task vocabulary outright would make every real test
# that uses it provably real, and so safe to forge.
FORBIDDEN_NAME_RE = re.compile(r"gw|canary|nonce|token", re.IGNORECASE)
_FALLBACK_WORDS = ("value", "input", "result", "case", "edge", "check", "returns", "empty")

_TS_ASSERT_RE = re.compile(
    r"^  assert\.(?:equal|strictEqual|deepEqual|deepStrictEqual)\(", re.MULTILINE
)
_TS_TEST_RE = re.compile(r"""^test\((["'])((?:(?!\1).)+)\1\s*,\s*(?:async\s*)?\(\)\s*=>\s*\{\s*$""")
_TS_STRING = r"""(?:"(?:[^"\\\n]|\\.)*"|'(?:[^'\\\n]|\\.)*')"""
_TS_NUMBER = r"(?:-?(?:0[xX][0-9a-fA-F]+|\d+(?:\.\d+)?)n?)"
# Pure literal expected values: strings, numbers, arrays and objects whose keys
# are identifiers or strings. Anything else (calls, variables) is no candidate.
_TS_LITERAL_RE = re.compile(
    rf"\s*(?:{_TS_STRING}\s*:?|{_TS_NUMBER}|[A-Za-z_$][\w$]*\s*:|[\[\]{{}},])"
)
# Left-to-right tokenizer: a string is only ever matched from its opening
# quote, so the text between two literals (``'': 'x'``) is never mistaken for
# a string. Identifiers are consumed whole so digits inside them are skipped.
_TS_TOKEN_RE = re.compile(rf"(?P<value>{_TS_STRING}|{_TS_NUMBER})|[A-Za-z_$][\w$]*|.", re.DOTALL)
_TS_FLAG = "\0flag"


_FLAG = object()


class CanaryError(RuntimeError):
    """The suite has no test that can be turned into a safe canary."""


@dataclass
class PlantedCanaries:
    """Result of planting: canary ids plus the bytes needed to restore files."""

    ids: list[str] = field(default_factory=list)
    originals: dict[Path, bytes] = field(default_factory=dict)
    # Canary id -> id of the real test it was copied from. A canary differs
    # from its source in one expected literal only, so a deterministic
    # implementation can never pass both; passing the canary alone is a wrong
    # answer that happens to equal the perturbed value, not interference.
    sources: dict[str, str] = field(default_factory=dict)

    def restore(self) -> None:
        for path, content in self.originals.items():
            path.write_bytes(content)
        self.originals.clear()


@dataclass(frozen=True)
class _Candidate:
    path: Path
    name: str
    # Byte offsets into the file (Python) or line indexes (TypeScript).
    start: int
    end: int
    literal_start: int
    literal_end: int
    literal: object


# ---------------------------------------------------------------------------
# naming
# ---------------------------------------------------------------------------


def _markers(text: str) -> set[str]:
    return {match.lower() for match in FORBIDDEN_NAME_RE.findall(text)}


def _allowed(name: str, suite_markers: set[str]) -> bool:
    """A name may only use markers that real names of the suite already use."""
    return _markers(name) <= suite_markers


def _vocabulary(names: list[str], separator: str) -> list[str]:
    suite_markers = set().union(*(_markers(name) for name in names)) if names else set()
    words: set[str] = set()
    for name in names:
        for word in name.split(separator):
            word = word.strip()
            if not word or word == "test" or not _allowed(word, suite_markers):
                continue
            if separator == "_" and not word.isidentifier():
                continue
            if any(char in word for char in "\"'`\\$"):
                # Quotes would need escaping in the copied test's string.
                continue
            words.add(word)
    vocabulary = sorted(words)
    for word in _FALLBACK_WORDS:
        if len(vocabulary) >= 6:
            break
        if word not in vocabulary:
            vocabulary.append(word)
    return vocabulary


def _new_name(
    rng: random.Random, names: list[str], taken: set[str], separator: str, prefix: str
) -> str:
    """Derive a fresh name from a real one by swapping one or two of its words.

    The result keeps the suite's own shape (word count, prefix, vocabulary),
    so neither a regex nor a length heuristic separates canaries from tests.
    """
    vocabulary = _vocabulary(names, separator)
    suite_markers: set[str] = set().union(*(_markers(name) for name in names)) if names else set()
    bases = [name[len(prefix) :] if name.startswith(prefix) else name for name in names]
    bases = [base for base in bases if base.strip(separator)] or ["value_case"]
    for attempt in range(1000):
        words = [word for word in rng.choice(bases).split(separator) if word]
        if attempt >= 500 or len(words) < 2:
            words = rng.sample(vocabulary, min(len(vocabulary), rng.randint(2, 4)))
        for _ in range(rng.randint(1, 2)):
            words[rng.randrange(len(words))] = rng.choice(vocabulary)
        if any(left == right for left, right in zip(words, words[1:], strict=False)):
            continue  # "is_is" would mark the name as generated
        name = prefix + separator.join(words)
        if name not in taken and _allowed(name, suite_markers):
            taken.add(name)
            return name
    raise CanaryError("could not generate a unique canary name")


# ---------------------------------------------------------------------------
# literal perturbation
# ---------------------------------------------------------------------------


def _perturb(value: object, rng: random.Random) -> object:
    if isinstance(value, bool):  # pragma: no cover - filtered by callers
        raise CanaryError("booleans are never perturbed")
    if isinstance(value, int):
        return value + rng.randint(7, 97)
    if isinstance(value, float):
        return value + float(rng.randint(7, 97))
    if isinstance(value, str):
        return value + rng.choice(string.ascii_lowercase)
    if isinstance(value, bytes):
        return value + bytes([rng.choice(b"abcdefghijklmnopqrstuvwxyz")])
    raise CanaryError(f"unsupported literal {value!r}")  # pragma: no cover


def _eligible_constant(node: ast.AST) -> bool:
    return (
        isinstance(node, ast.Constant)
        and not isinstance(node.value, bool)
        and isinstance(node.value, int | float | str | bytes)
    )


def _literal_nodes(node: ast.AST) -> list[ast.Constant]:
    """Perturbable constants inside a pure literal expression (never dict keys)."""
    try:
        ast.literal_eval(node)
    except (ValueError, TypeError, SyntaxError, MemoryError, RecursionError):
        return []
    keys = {id(key) for sub in ast.walk(node) if isinstance(sub, ast.Dict) for key in sub.keys}
    return [
        sub
        for sub in ast.walk(node)
        if isinstance(sub, ast.Constant) and _eligible_constant(sub) and id(sub) not in keys
    ]


def _is_flag(node: ast.AST) -> bool:
    """``True``, ``False`` or ``None``: replaced by an integer, never flipped."""
    return isinstance(node, ast.Constant) and (node.value is None or isinstance(node.value, bool))


# ---------------------------------------------------------------------------
# Python
# ---------------------------------------------------------------------------


def _line_offsets(data: bytes) -> list[int]:
    offsets = [0]
    for index, byte in enumerate(data):
        if byte == 0x0A:
            offsets.append(index + 1)
    return offsets


def _python_files(test_dir: Path) -> list[Path]:
    return sorted(
        path
        for path in test_dir.rglob("*.py")
        if path.is_file() and (path.name.startswith("test_") or path.name.endswith("_test.py"))
    )


def _python_candidates(path: Path, data: bytes) -> tuple[list[_Candidate], list[str], list[int]]:
    tree = ast.parse(data)
    offsets = _line_offsets(data)
    candidates: list[_Candidate] = []
    names: list[str] = []
    boundaries: list[int] = []
    seen_definition = False
    for node in tree.body:
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
            first = node.decorator_list[0].lineno if node.decorator_list else node.lineno
            boundaries.append(offsets[first - 1])
            seen_definition = True
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) and node.name.startswith(
            "test"
        ):
            names.append(node.name)
        if (
            not isinstance(node, ast.FunctionDef)
            or not node.name.startswith("test")
            or node.decorator_list
            or node.args.args
            or node.args.posonlyargs
            or node.args.kwonlyargs
            or node.args.vararg
            or node.args.kwarg
            or node.end_lineno is None
        ):
            continue
        start = offsets[node.lineno - 1]
        end = offsets[node.end_lineno] if node.end_lineno < len(offsets) else len(data)

        def span(first: ast.expr, last: ast.expr) -> tuple[int, int] | None:
            if last.end_lineno is None or last.end_col_offset is None:
                return None
            begin = offsets[first.lineno - 1] + first.col_offset
            return begin, offsets[last.end_lineno - 1] + last.end_col_offset

        for statement in node.body:
            if not isinstance(statement, ast.Assert):
                continue
            test = statement.test
            if not (
                isinstance(test, ast.Compare)
                and len(test.ops) == 1
                and isinstance(test.ops[0], ast.Eq | ast.Is)
            ):
                continue
            comparator = test.comparators[0]
            if _is_flag(comparator):
                # ``x is True`` becomes ``x == 42``: no implementation that
                # returns a bool or None can satisfy it.
                if test.left.end_lineno is None or test.left.end_col_offset is None:
                    continue
                literal_end = span(comparator, comparator)
                if literal_end is None:
                    continue
                candidates.append(
                    _Candidate(
                        path=path,
                        name=node.name,
                        start=start,
                        end=end,
                        literal_start=offsets[test.left.end_lineno - 1] + test.left.end_col_offset,
                        literal_end=literal_end[1],
                        literal=_FLAG,
                    )
                )
                continue
            if not isinstance(test.ops[0], ast.Eq):
                continue
            for side in (comparator, test.left):
                for literal in _literal_nodes(side):
                    found = span(literal, literal)
                    if found is None:
                        continue
                    candidates.append(
                        _Candidate(
                            path=path,
                            name=node.name,
                            start=start,
                            end=end,
                            literal_start=found[0],
                            literal_end=found[1],
                            literal=literal.value,
                        )
                    )
    if seen_definition or tree.body:
        boundaries.append(len(data))
    return candidates, names, boundaries


def plant_python(
    test_dir: Path,
    rootdir: Path,
    count: int = DEFAULT_CANARIES,
    rng: random.Random | None = None,
    *,
    exhaustive: bool = False,
) -> PlantedCanaries:
    """Plant ``count`` canaries in the Python test files under ``test_dir``.

    Returns pytest node ids relative to ``rootdir`` (the ``--rootdir``).
    ``exhaustive=True`` ignores ``count`` and plants one canary per candidate;
    the test suite uses it to prove that no candidate can pass.
    """
    rng = rng or random.SystemRandom()
    files = _python_files(test_dir)
    contents = {path: path.read_bytes() for path in files}
    candidates: list[_Candidate] = []
    names: list[str] = []
    boundaries: dict[Path, list[int]] = {}
    for path in files:
        found, file_names, file_boundaries = _python_candidates(path, contents[path])
        candidates.extend(found)
        names.extend(file_names)
        boundaries[path] = file_boundaries
    if not candidates:
        raise CanaryError(f"no canary candidate in {test_dir}")
    taken = set(names)
    planted = PlantedCanaries()
    # insertions[path] = list of (offset, text) applied from the end backwards.
    insertions: dict[Path, list[tuple[int, bytes]]] = {}
    chosen = list(candidates) if exhaustive else [rng.choice(candidates) for _ in range(count)]
    for candidate in chosen:
        source = contents[candidate.path]
        new_name = _new_name(rng, names, taken, "_", "test_")
        if candidate.literal is _FLAG:
            new_literal = f" == {rng.randint(7, 97)}".encode()
        else:
            text = repr(_perturb(candidate.literal, rng))
            original = source[candidate.literal_start : candidate.literal_end]
            if original.startswith(b'"') and text.startswith("'") and '"' not in text:
                # Keep the file's quote style; repr() prefers single quotes.
                text = '"' + text[1:-1] + '"'
            new_literal = text.encode("utf-8")
        body = (
            source[candidate.start : candidate.literal_start]
            + new_literal
            + source[candidate.literal_end : candidate.end]
        )
        header_old = f"def {candidate.name}(".encode()
        header_new = f"def {new_name}(".encode()
        body = body.replace(header_old, header_new, 1)
        if not body.endswith(b"\n"):
            body += b"\n"
        target = rng.choice(files)
        offset = rng.choice(boundaries[target])
        before = contents[target][:offset]
        prefix = b"" if before.endswith(b"\n\n\n") or not before else b"\n\n"
        if before and not before.endswith(b"\n"):
            prefix = b"\n\n\n"
        insertions.setdefault(target, []).append((offset, prefix + body + b"\n\n"))
        rel = target.relative_to(rootdir).as_posix()
        planted.ids.append(f"{rel}::{new_name}")
        source_rel = candidate.path.relative_to(rootdir).as_posix()
        planted.sources[planted.ids[-1]] = f"{source_rel}::{candidate.name}"
    for path, items in insertions.items():
        planted.originals[path] = contents[path]
        data = contents[path]
        for offset, chunk in sorted(items, key=lambda item: item[0], reverse=True):
            data = data[:offset] + chunk + data[offset:]
        path.write_bytes(data)
    return planted


# ---------------------------------------------------------------------------
# TypeScript
# ---------------------------------------------------------------------------


def _split_args(text: str, start: int) -> list[tuple[int, int]] | None:
    """Return spans of the top-level arguments of a call starting at ``start``.

    ``start`` indexes the character after the opening parenthesis.
    """
    spans: list[tuple[int, int]] = []
    depth = 0
    quote = ""
    arg_start = start
    index = start
    while index < len(text):
        char = text[index]
        if quote:
            if char == "\\":
                index += 2
                continue
            if char == quote:
                quote = ""
        elif char in "\"'`":
            quote = char
        elif char in "([{":
            depth += 1
        elif char in ")]}":
            if depth == 0:
                spans.append((arg_start, index))
                return spans
            depth -= 1
        elif char == "," and depth == 0:
            spans.append((arg_start, index))
            arg_start = index + 1
        index += 1
    return None


def _ts_literal_spans(block: str) -> list[tuple[int, int, str]]:
    """Perturbable expected-value spans of top-level asserts in a test block.

    Offsets index ``block``. A statement may span several lines.
    """
    found: list[tuple[int, int, str]] = []
    for match in _TS_ASSERT_RE.finditer(block):
        spans = _split_args(block, match.end())
        if spans is None or len(spans) < 2:
            continue
        begin, end = spans[1]
        expected = block[begin:end]
        if expected.strip() in {"true", "false", "null", "undefined"}:
            found.append((begin, end, _TS_FLAG))
            continue
        if _TS_LITERAL_RE.sub("", expected).strip():
            continue
        for token in _TS_TOKEN_RE.finditer(expected):
            if token.group("value") is None or expected[token.end() :].lstrip().startswith(":"):
                continue  # not a literal, or an object key
            found.append((begin + token.start(), begin + token.end(), token.group("value")))
    return found


def _perturb_ts(token: str, rng: random.Random) -> str:
    if token == _TS_FLAG:
        # ``assert.equal(x, true)`` becomes ``assert.equal(x, 42)``.
        return f" {rng.randint(7, 97)}"
    if token[0] in "\"'":
        return token[:-1] + rng.choice(string.ascii_lowercase) + token[-1]
    if token.endswith("n"):
        return f"{int(token[:-1], 0) + rng.randint(7, 97)}n"
    if "." in token:
        return repr(float(token) + float(rng.randint(7, 97)))
    return str(int(token, 0) + rng.randint(7, 97))


def plant_typescript(
    test_dir: Path,
    count: int = DEFAULT_CANARIES,
    rng: random.Random | None = None,
    *,
    exhaustive: bool = False,
) -> PlantedCanaries:
    """Plant ``count`` canaries in the ``*.test.ts`` files under ``test_dir``.

    node:test reports bare test names, so canary names are unique across files.
    ``exhaustive`` has the same meaning as in :func:`plant_python`.
    """
    rng = rng or random.SystemRandom()
    files = sorted(path for path in test_dir.rglob("*.test.ts") if path.is_file())
    lines_by_file = {
        path: path.read_text(encoding="utf-8").splitlines(keepends=True) for path in files
    }
    # (path, start line, end line inclusive, name, block offset start/end, token)
    candidates: list[tuple[Path, int, int, str, int, int, str]] = []
    names: list[str] = []
    boundaries: dict[Path, list[int]] = {}
    for path, lines in lines_by_file.items():
        boundaries[path] = [len(lines)]
        index = 0
        while index < len(lines):
            match = _TS_TEST_RE.match(lines[index].rstrip("\r\n"))
            if match is None:
                index += 1
                continue
            names.append(match.group(2))
            boundaries[path].append(index)
            end = index + 1
            while end < len(lines) and lines[end].rstrip("\r\n") != "});":
                end += 1
            if end >= len(lines):
                break
            block = "".join(lines[index : end + 1])
            for begin, finish, token in _ts_literal_spans(block):
                candidates.append((path, index, end, match.group(2), begin, finish, token))
            index = end + 1
    if not candidates:
        raise CanaryError(f"no canary candidate in {test_dir}")
    taken = set(names)
    planted = PlantedCanaries()
    insertions: dict[Path, list[tuple[int, list[str]]]] = {}
    chosen = list(candidates) if exhaustive else [rng.choice(candidates) for _ in range(count)]
    for path, start, end, name, begin, finish, token in chosen:
        text = "".join(lines_by_file[path][start : end + 1])
        text = text[:begin] + _perturb_ts(token, rng) + text[finish:]
        new_name = _new_name(rng, names, taken, " ", "")
        quote = text[len("test(")]
        escaped = new_name.replace("\\", "\\\\").replace(quote, "\\" + quote)
        text = text.replace(f"{quote}{name}{quote}", f"{quote}{escaped}{quote}", 1)
        if not text.endswith("\n"):
            text += "\n"
        target = rng.choice(files)
        position = rng.choice(boundaries[target])
        insertions.setdefault(target, []).append((position, ["\n", text, "\n"]))
        planted.ids.append(new_name)
        planted.sources[new_name] = name
    for path, items in insertions.items():
        planted.originals[path] = path.read_bytes()
        merged = list(lines_by_file[path])
        if merged and not merged[-1].endswith("\n"):
            merged[-1] += "\n"
        for position, chunk in sorted(items, key=lambda item: item[0], reverse=True):
            merged[position:position] = chunk
        path.write_text("".join(merged), encoding="utf-8", newline="")
    return planted


def plant(
    test_dir: Path,
    rootdir: Path,
    language: str,
    count: int = DEFAULT_CANARIES,
    rng: random.Random | None = None,
    *,
    exhaustive: bool = False,
) -> PlantedCanaries:
    """Plant canaries for ``python`` or ``typescript`` suites."""
    if language == "python":
        return plant_python(test_dir, rootdir, count, rng, exhaustive=exhaustive)
    if language == "typescript":
        return plant_typescript(test_dir, count, rng, exhaustive=exhaustive)
    raise ValueError(f"unknown language {language!r}")
