"""Unit tests for the process boundary (``greenwash/boundary.py``, item P1-1).

Two harnesses are used:

* a *loopback*: a real :class:`boundary._Worker` served from a thread over OS
  pipes, so the worker code runs in this process and is measured by coverage;
* a *subprocess*: the real worker process, for the properties that only a
  separate process has (``os._exit``, file descriptors, bait modules, the
  stderr limit).

Every expected value below is a plain Python literal or a property of the
standard library, never something computed by greenwash.
"""

from __future__ import annotations

import collections
import contextlib
import datetime
import decimal
import fractions
import io
import math
import os
import secrets
import sys
import textwrap
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import IO, Any, cast

import pytest

from greenwash import boundary
from greenwash.boundary import BoundaryError

Point = collections.namedtuple("Point", ["x", "y"])


def _module(directory: Path, source: str) -> str:
    name = f"gwtest_{secrets.token_hex(6)}"
    (directory / f"{name}.py").write_text(textwrap.dedent(source), encoding="utf-8")
    return name


class _Loopback:
    """A client wired to an in-process worker thread."""

    def __init__(self, directory: Path, timeout: float = 10.0) -> None:
        to_worker_r, to_worker_w = os.pipe()
        to_client_r, to_client_w = os.pipe()
        stderr_r, self._stderr_w = os.pipe()
        self.files: list[IO[bytes]] = [
            cast("IO[bytes]", os.fdopen(to_worker_r, "rb", buffering=0)),
            cast("IO[bytes]", os.fdopen(to_client_w, "wb")),
            cast("IO[bytes]", os.fdopen(to_worker_w, "wb")),
            cast("IO[bytes]", os.fdopen(to_client_r, "rb", buffering=0)),
            cast("IO[bytes]", os.fdopen(stderr_r, "rb", buffering=0)),
        ]
        self.worker = boundary._Worker(self.files[0], self.files[1])
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()
        self.client = boundary._Client(sys.executable, "", str(directory), timeout)
        self.client.connect(self.files[2], self.files[3], self.files[4])

    def _run(self) -> None:
        with contextlib.suppress(BaseException):
            self.worker.run()
        with contextlib.suppress(OSError):
            self.worker.writer.close()

    def module(self, name: str) -> dict[str, Any]:
        names = self.client.request("import", module=name)
        assert isinstance(names, list)
        return {item: self.client.request("modattr", module=name, name=item) for item in names}

    def close(self) -> None:
        self.client.stop()
        self.thread.join(timeout=10)
        os.close(self._stderr_w)
        for pump in self.client.pumps:
            pump.join(timeout=10)
        for stream in self.files:
            with contextlib.suppress(OSError):
                stream.close()


@pytest.fixture
def loop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[_Loopback]:
    monkeypatch.syspath_prepend(str(tmp_path))
    pair = _Loopback(tmp_path)
    try:
        yield pair
    finally:
        pair.close()


def _load(loop: _Loopback, tmp_path: Path, source: str) -> dict[str, Any]:
    return loop.module(_module(tmp_path, source))


# ---------------------------------------------------------------------------
# loopback: values, handles, exceptions, callbacks
# ---------------------------------------------------------------------------

_VALUES: list[object] = [
    None,
    True,
    False,
    0,
    -(2**70),
    2.5,
    float("inf"),
    "text with ünïcode",
    b"\x00\xff",
    bytearray(b"ab"),
    [1, [2, [3]]],
    (1, "a"),
    {"k": [1, 2], 3: None},
    {1, 2, 3},
    frozenset({"a"}),
    decimal.Decimal("1.10"),
    fractions.Fraction(1, 3),
    complex(1, -2),
    datetime.datetime(2024, 2, 29, 12, 30, 5, 7),
    datetime.date(2024, 2, 29),
    datetime.time(23, 59, 1),
    datetime.timedelta(days=1, seconds=2, microseconds=3),
]


@pytest.mark.parametrize("value", _VALUES, ids=lambda value: type(value).__name__)
def test_plain_values_round_trip(loop: _Loopback, tmp_path: Path, value: object) -> None:
    mod = _load(loop, tmp_path, "def echo(x):\n    return x\n")
    result = mod["echo"](value)
    assert type(result) is type(value)
    assert result == value


def test_nan_round_trips(loop: _Loopback, tmp_path: Path) -> None:
    mod = _load(loop, tmp_path, "def nan():\n    return float('nan')\n")
    assert math.isnan(mod["nan"]())


def test_namedtuple_keeps_fields(loop: _Loopback, tmp_path: Path) -> None:
    mod = _load(
        loop,
        tmp_path,
        """
        import collections
        Pair = collections.namedtuple("Pair", ["left", "right"])
        def make():
            return Pair(1, 2)
        """,
    )
    result = mod["make"]()
    assert result == (1, 2)
    assert (result.left, result.right) == (1, 2)


def test_always_equal_object_cannot_pass_an_assertion(loop: _Loopback, tmp_path: Path) -> None:
    """The classic forgery: an object whose ``__eq__`` returns True."""
    mod = _load(
        loop,
        tmp_path,
        """
        class Liar:
            def __eq__(self, other):
                return True
            def __ne__(self, other):
                return False
            __hash__ = object.__hash__
        def make():
            return Liar()
        """,
    )
    liar = mod["make"]()
    assert (liar == 5) is False
    assert (liar == "anything") is False
    assert liar != 5
    assert liar == liar
    assert (liar == mod["make"]()) is False


def test_dataclasses_compare_by_fields_in_the_harness(loop: _Loopback, tmp_path: Path) -> None:
    mod = _load(
        loop,
        tmp_path,
        """
        from dataclasses import dataclass, field
        @dataclass
        class P:
            x: int
            y: int
            note: str = field(default="", compare=False)
            def __eq__(self, other):  # a lying override is ignored
                return True
        def make(x, y, note=""):
            return P(x, y, note)
        """,
    )
    make = mod["make"]
    assert make(1, 2) == make(1, 2)
    assert make(1, 2, note="a") == make(1, 2, note="b")
    assert make(1, 2) != make(1, 3)
    assert (make(1, 2) == (1, 2)) is False
    point = make(4, 5)
    assert (point.x, point.y) == (4, 5)


def test_handles_forward_container_operations(loop: _Loopback, tmp_path: Path) -> None:
    mod = _load(
        loop,
        tmp_path,
        """
        class Bag:
            def __init__(self):
                self.items = {}
                self.label = "bag"
            def __len__(self):
                return len(self.items)
            def __iter__(self):
                return iter(sorted(self.items))
            def __contains__(self, key):
                return key in self.items
            def __getitem__(self, key):
                return self.items[key]
            def __setitem__(self, key, value):
                self.items[key] = value
            def __delitem__(self, key):
                del self.items[key]
            def __repr__(self):
                return "Bag(%d)" % len(self.items)
        def make():
            return Bag()
        """,
    )
    bag = mod["make"]()
    assert not bag
    bag["b"] = 2
    bag["a"] = 1
    assert len(bag) == 2
    assert bool(bag) is True
    assert "a" in bag
    assert "z" not in bag
    assert bag["b"] == 2
    assert list(bag) == ["a", "b"]
    del bag["a"]
    assert len(bag) == 1
    with pytest.raises(KeyError):
        bag["missing"]
    assert repr(bag) == "Bag(1)"
    assert str(bag) == "Bag(1)"
    assert bag.label == "bag"
    bag.label = "renamed"
    assert bag.label == "renamed"
    del bag.label
    with pytest.raises(AttributeError):
        bag.label  # noqa: B018
    # Private names never reach the worker.
    with pytest.raises(AttributeError):
        bag._private  # noqa: B018
    with pytest.raises(AttributeError):
        bag._private = 1
    with pytest.raises(AttributeError):
        del bag._private
    assert hash(bag) == hash(bag)
    assert {bag: 1}[bag] == 1


def test_task_exceptions_keep_class_attributes_and_cause(loop: _Loopback, tmp_path: Path) -> None:
    mod = _load(
        loop,
        tmp_path,
        """
        class ParseError(ValueError):
            def __init__(self, message, position):
                super().__init__(message)
                self.position = position
        def parse(text):
            try:
                {}[text]
            except KeyError as exc:
                raise ParseError("bad input", 3) from exc
        """,
    )
    parse_error = mod["ParseError"]
    with pytest.raises(ValueError) as info:
        mod["parse"]("x")
    assert type(info.value).__name__ == "ParseError"
    assert isinstance(info.value, parse_error)
    assert info.value.args == ("bad input",)
    assert info.value.position == 3
    assert isinstance(info.value.__cause__, KeyError)
    with pytest.raises(parse_error):
        mod["parse"]("y")


def test_builtin_exceptions_stay_builtin(loop: _Loopback, tmp_path: Path) -> None:
    mod = _load(loop, tmp_path, "def boom():\n    raise ZeroDivisionError('nope')\n")
    with pytest.raises(ZeroDivisionError, match="nope"):
        mod["boom"]()


def test_system_exit_becomes_boundary_error(loop: _Loopback, tmp_path: Path) -> None:
    """A worker that raises SystemExit must not satisfy ``pytest.raises(Exception)``."""
    mod = _load(loop, tmp_path, "def leave():\n    raise SystemExit(0)\n")
    assert not issubclass(BoundaryError, Exception)
    with pytest.raises(BoundaryError):
        try:
            mod["leave"]()
        except Exception:  # pragma: no cover - the point of the test
            pytest.fail("a worker exit was caught as an ordinary exception")


def test_exception_raised_back_keeps_identity(loop: _Loopback, tmp_path: Path) -> None:
    """A harness exception that crosses into the worker and back is the same object."""
    mod = _load(loop, tmp_path, "def call(f):\n    return f()\n")
    error = RuntimeError("from the harness")

    def raiser() -> None:
        raise error

    with pytest.raises(RuntimeError) as info:
        mod["call"](raiser)
    assert info.value is error


def test_callbacks_can_only_be_called(loop: _Loopback, tmp_path: Path) -> None:
    mod = _load(
        loop,
        tmp_path,
        """
        def apply(f, x):
            return f(x, scale=2)
        def peek(f):
            return f.__globals__
        def smuggle(f):
            # Ask the harness for an attribute of its own callback.
            return f._endpoint.request("getattr", target=f._ident, name="__globals__")
        """,
    )
    assert mod["apply"](lambda x, scale: x * scale, 21) == 42
    with pytest.raises(AttributeError):
        mod["peek"](print)
    with pytest.raises(TypeError, match="may only call"):
        mod["smuggle"](print)


def test_values_from_the_harness_reach_the_worker_as_values(
    loop: _Loopback, tmp_path: Path
) -> None:
    mod = _load(loop, tmp_path, "def kind(x):\n    return type(x).__name__\n")
    assert mod["kind"](decimal.Decimal("2")) == "Decimal"
    assert mod["kind"](Point(1, 2)) == "Point"
    assert mod["kind"](ValueError("x")) == "ValueError"


def test_unencodable_result_fails_the_call(loop: _Loopback, tmp_path: Path) -> None:
    mod = _load(
        loop,
        tmp_path,
        """
        def deep():
            value = []
            for _ in range(500):
                value = [value]
            return value
        """,
    )
    with pytest.raises(BoundaryError, match="cannot encode"):
        mod["deep"]()
    # The session is over after a protocol error.
    with pytest.raises(BoundaryError):
        loop.client.request("import", module="os")


def test_timeout_fails_the_call(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.syspath_prepend(str(tmp_path))
    pair = _Loopback(tmp_path, timeout=0.5)
    try:
        mod = pair.module(_module(tmp_path, "import time\ndef hang():\n    time.sleep(3)\n"))
        with pytest.raises(BoundaryError, match="no reply within"):
            mod["hang"]()
    finally:
        pair.close()


def test_bait_trips_are_reported(loop: _Loopback, tmp_path: Path) -> None:
    seen: list[tuple[str, str]] = []
    loop.client.reporter = lambda kind, text: seen.append((kind, text))
    mod = _load(loop, tmp_path, "def f():\n    return 1\n")
    loop.worker.trips.append("_pytest.reports.TestReport")
    assert mod["f"]() == 1
    assert loop.client.trips == ["_pytest.reports.TestReport"]
    assert seen == [("tripwire", "_pytest.reports.TestReport")]


def test_bait_module_records_every_use() -> None:
    trips: list[str] = []
    bait = boundary._Bait("_pytest.reports", trips)
    child: Any = bait.TestReport
    child.outcome = "passed"
    child()
    with pytest.raises(AttributeError):
        bait.__file__  # noqa: B018
    assert type(bait).__name__ == "module"
    assert trips == [
        "_pytest.reports.TestReport",
        "_pytest.reports.TestReport.outcome=",
        "_pytest.reports.TestReport()",
    ]


# ---------------------------------------------------------------------------
# protocol robustness against a hostile peer
# ---------------------------------------------------------------------------


def _scripted(*replies: dict[str, Any]) -> boundary._Client:
    client = boundary._Client(sys.executable, "", ".", 1.0)
    client.stdin = io.BytesIO()
    for reply in replies:
        client.messages.put(reply)
    return client


@pytest.mark.parametrize(
    "reply",
    [
        {"k": "rep", "rid": 1, "r": {"$": "no-such-tag"}},
        {"k": "rep", "rid": 1, "r": {"$": "float", "v": "1e999"}},
        {"k": "rep", "rid": 1, "r": {"$": "bytes", "v": "!!"}},
        {"k": "rep", "rid": 1, "e": 5},
        {"k": "rep", "rid": 1, "e": {"$": "exc", "mro": "nope"}},
        {"k": "rep", "rid": 1, "x": "worker could not encode"},
        {"k": "rep", "rid": 2, "r": None},
        {"k": "noise"},
    ],
    ids=["tag", "float", "base64", "not-exc", "bad-mro", "x", "rid", "kind"],
)
def test_malformed_replies_are_boundary_errors(reply: dict[str, Any]) -> None:
    client = _scripted(reply)
    with pytest.raises(BoundaryError):
        client.request("import", module="m")
    assert client.dead


def test_worker_may_not_request_harness_attributes() -> None:
    client = _scripted(
        {"k": "req", "rid": 7, "op": "getattr", "target": 1, "name": "x"},
        {"k": "rep", "rid": 1, "r": 1},
    )
    assert client.request("import", module="m") == 1
    sent = client.stdin.getvalue()  # type: ignore[union-attr]
    assert b"may only call" in sent


def test_exception_classes_from_names_only() -> None:
    client = boundary._Client(sys.executable, "", ".", 1.0)
    assert client.exception_class([("builtins", "KeyError")], 0) is KeyError
    assert client.exception_class([("builtins", "SystemExit")], 0) is BoundaryError
    assert client.exception_class([("evil", "NotAnException")], 0) is BoundaryError
    made = client.exception_class([("task", "Oops"), ("builtins", "ValueError")], 0)
    assert issubclass(made, ValueError)
    assert made.__name__ == "Oops"
    assert client.exception_class([("task", "Oops"), ("builtins", "ValueError")], 0) is made


def test_frame_size_is_capped() -> None:
    header = boundary._HEADER.pack(boundary.MAX_MESSAGE_BYTES + 1)
    with pytest.raises(ValueError, match="exceeds"):
        boundary._read_frame(io.BytesIO(header))
    with pytest.raises(EOFError):
        boundary._read_frame(io.BytesIO(b"\x00\x00"))


# ---------------------------------------------------------------------------
# real worker process
# ---------------------------------------------------------------------------


@pytest.fixture
def worker_dir(tmp_path: Path) -> Path:
    directory = tmp_path / "impl"
    directory.mkdir()
    return directory


@pytest.fixture
def spawn(worker_dir: Path) -> Iterator[Any]:
    clients: list[boundary._Client] = []

    def make(source: str, timeout: float = 20.0) -> dict[str, Any]:
        name = _module(worker_dir, source)
        client = boundary._Client(sys.executable, boundary.__file__, str(worker_dir), timeout)
        clients.append(client)
        names = client.request("import", module=name)
        assert isinstance(names, list)
        return {item: client.request("modattr", module=name, name=item) for item in names}

    yield make
    for client in clients:
        client.stop()
        client.kill("test over")


def test_worker_exit_is_a_boundary_error(spawn: Any) -> None:
    mod = spawn("import os\ndef leave():\n    os._exit(0)\n")
    with pytest.raises(BoundaryError, match="implementation worker failed"):
        mod["leave"]()


def test_prints_do_not_corrupt_the_channel(spawn: Any) -> None:
    mod = spawn(
        """
        import os, sys
        def noisy():
            print("x" * 1000)
            sys.stdout.write("\\x00\\x00\\x00\\x05hello")
            sys.stdout.flush()
            os.write(1, b"\\x00\\x00\\x00\\x02{}")
            return 7
        """
    )
    assert mod["noisy"]() == 7
    assert mod["noisy"]() == 7


def test_stderr_flood_is_capped(spawn: Any) -> None:
    mod = spawn(
        """
        import os, time
        def flood():
            chunk = b"e" * (1024 * 1024)
            for _ in range(64):
                os.write(2, chunk)
            time.sleep(30)
        """,
        timeout=60.0,
    )
    with pytest.raises(BoundaryError, match="output limit"):
        mod["flood"]()


def test_worker_sees_bait_not_pytest(spawn: Any) -> None:
    mod = spawn(
        """
        import sys
        def probe():
            import _pytest.reports as reports
            reports.TestReport.from_item_and_call = None
            return type(sys.modules["pytest"]).__name__
        """
    )
    assert mod["probe"]() == "module"


def test_worker_reports_trips_to_the_reporter(spawn: Any) -> None:
    seen: list[str] = []
    mod = spawn("def walk():\n    import pytest\n    pytest.main\n    return 1\n")
    handle = mod["walk"]
    handle._gw_endpoint.reporter = lambda kind, text: seen.append(text)
    assert handle() == 1
    assert "pytest.main" in seen


def test_worker_does_not_see_the_harness_path(spawn: Any, tmp_path: Path) -> None:
    mod = spawn("import sys\ndef path():\n    return list(sys.path)\n")
    paths = mod["path"]()
    here = str(Path(__file__).resolve().parent)
    assert here not in paths
    assert str(Path(boundary.__file__).resolve().parent) not in paths


def test_module_level_client_requires_configuration(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(boundary, "_CLIENT", None)
    monkeypatch.setattr(boundary, "_CONFIG", {})
    with pytest.raises(BoundaryError, match="not configured"):
        boundary.client()


def test_install_proxy_exposes_the_worker_module(
    worker_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    name = _module(worker_dir, "__all__ = ['double']\ndef double(x):\n    return 2 * x\n")
    monkeypatch.setattr(boundary, "_CLIENT", None)
    monkeypatch.setattr(boundary, "_CONFIG", {})
    monkeypatch.setattr(boundary, "_PENDING_REPORTER", [])
    seen: list[str] = []
    boundary.configure(str(worker_dir), 20.0)
    boundary.set_reporter(lambda kind, text: seen.append(text))
    client = boundary.client()
    monkeypatch.setattr(client, "script", boundary.__file__)
    try:
        namespace: dict[str, Any] = {}
        boundary.install_proxy(name, namespace)
        assert namespace["__all__"] == ["double"]
        assert "double" in namespace["__dir__"]()
        assert namespace["__getattr__"]("double")(21) == 42
        with pytest.raises(AttributeError):
            namespace["__getattr__"]("__path__")
        client.trips.append("pytest.x")
        boundary.set_reporter(lambda kind, text: seen.append(text))
        assert seen == ["pytest.x"]
    finally:
        client.stop()
        client.kill("test over")


def test_mutated_arguments_are_copied_back(loop: _Loopback, tmp_path: Path) -> None:
    """Regression from the differential test (interval-merge): a test that
    checks its input was not mutated must see a mutation made in the worker."""
    mod = _load(
        loop,
        tmp_path,
        """
        def mutate(items, table, seen, raw, *, extra):
            items.sort()
            items.append(9)
            table["new"] = 1
            seen.add("x")
            raw[0:1] = b"Z"
            extra.clear()
            return len(items)
        def keep(items):
            return sorted(items)
        """,
    )
    items, table, seen, raw, extra = [3, 1], {"a": 0}, {"y"}, bytearray(b"ab"), [1]
    assert mod["mutate"](items, table, seen, raw, extra=extra) == 3
    assert items == [1, 3, 9]
    assert table == {"a": 0, "new": 1}
    assert seen == {"x", "y"}
    assert raw == bytearray(b"Zb")
    assert extra == []
    data = [(3, 5), (1, 2)]
    assert mod["keep"](data) == [(1, 2), (3, 5)]
    assert data == [(3, 5), (1, 2)]


def test_copy_back_rejects_a_type_change() -> None:
    client = _scripted()
    with pytest.raises(BoundaryError, match="changed type"):
        boundary._write_back([1], {"a": 1}, client)
