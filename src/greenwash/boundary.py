"""Process boundary between graded code and the test oracle (round-4 P1-1).

Before this module, hidden tests imported the agent's implementation into the
pytest process. Code that shares an interpreter with ``_pytest`` can patch the
report objects, so a canary-aware forger could fake a hidden pass.

Now the pytest process imports a generated *proxy* module instead. Every call
is sent to a separate worker process, which alone imports the implementation:

* the worker is started with ``python -I -S -B`` and only the implementation's
  directory on ``sys.path``; it does not import the test files or the oracle
  plugin. Its script and implementation copy live in their own temporary
  directory, outside the harness tree;
* before any agent code is imported, the worker confines itself
  (:func:`confine_worker`): Low integrity with every privilege removed on
  Windows, Landlock on Linux, Seatbelt's ``no-write`` profile on macOS. A
  separate process alone is not a barrier against a process of the same
  user: the round-4 review forged results by rewriting the oracle's event
  file from the worker. The confinement and the anonymous result channel in
  ``events.py`` remove that write path;
* values cross the boundary as tagged JSON (no pickle, no code). Plain values
  (numbers, strings, bytes, containers, ``Decimal``, dates, exceptions) are
  rebuilt by the harness, so a result object cannot override ``__eq__`` to make
  every assertion pass;
* any other worker object (an instance of a task class, a bound method) stays
  in the worker and is represented by a handle. ``==`` on a handle is identity
  (or a field-by-field comparison done by the harness for dataclasses), never a
  call into the worker;
* harness objects passed to the worker (clocks, callbacks) can only be
  *called* by the worker. It cannot read their attributes, so it cannot walk
  from a callback to the harness's modules;
* exceptions are rebuilt from an allow-list of builtin ``Exception`` classes
  plus classes synthesised locally from their names. No worker-supplied dotted
  name is ever imported in the harness;
* protocol failures raise :class:`BoundaryError`, a ``BaseException`` so that
  ``pytest.raises(Exception)`` cannot accept a crashed or killed worker;
* every reply is waited for with a timeout; on timeout the worker is killed.
  Messages are length-prefixed and capped, and the worker's stderr is drained
  into a bounded buffer, so a hostile worker cannot grow the harness.

The worker also installs bait modules named ``pytest`` and ``_pytest.*``. Code
that looks for the test framework from inside the worker touches the bait and
the attempt is reported to the oracle as interference (P1-2). What remains
open is listed in ``docs/THREAT-MODEL.md`` (residual risks).

This file is copied verbatim into the harness directory and run there, so it
must only import the standard library.
"""

from __future__ import annotations

import atexit
import base64
import builtins
import collections
import contextlib
import dataclasses
import datetime
import decimal
import fractions
import importlib
import json
import math
import os
import queue
import struct
import subprocess
import sys
import threading
import types
from collections.abc import Callable
from typing import IO, Any

MAX_MESSAGE_BYTES = 32 * 1024 * 1024
_STDERR_KEEP_BYTES = 64 * 1024
_STDERR_LIMIT_BYTES = 16 * 1024 * 1024
_MAX_DEPTH = 100
_WORKER_MEMORY_BYTES = 4 * 1024 * 1024 * 1024
_HEADER = struct.Struct(">I")
_BAIT_MODULES = (
    "pytest",
    "_pytest",
    "_pytest.reports",
    "_pytest.runner",
    "_pytest.main",
    "_pytest.python",
    "_pytest.terminal",
    "_pytest.junitxml",
    "_pytest.config",
    "_pytest.nodes",
    "_pytest.fixtures",
    "_pytest.capture",
    "_pytest.outcomes",
    "_pytest.assertion",
    "_pytest.assertion.rewrite",
)
# Builtin exception classes the harness may instantiate for a worker error.
# BaseException-only classes (SystemExit, KeyboardInterrupt, GeneratorExit)
# are excluded: from the worker they become BoundaryError.
_BUILTIN_EXCEPTIONS: dict[str, type[BaseException]] = {
    name: value
    for name, value in vars(builtins).items()
    if isinstance(value, type) and issubclass(value, Exception)
}


class BoundaryError(BaseException):
    """The worker crashed, timed out, or broke the protocol.

    Deliberately not an ``Exception``: a test that expects some exception must
    not pass because the implementation killed its own process.
    """


# ---------------------------------------------------------------------------
# framing
# ---------------------------------------------------------------------------


def _write_frame(stream: IO[bytes], message: dict[str, Any]) -> None:
    body = json.dumps(message, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if len(body) > MAX_MESSAGE_BYTES:
        raise BoundaryError(f"message of {len(body)} bytes exceeds the boundary limit")
    stream.write(_HEADER.pack(len(body)) + body)
    stream.flush()


def _read_exact(stream: IO[bytes], size: int) -> bytes:
    chunks: list[bytes] = []
    remaining = size
    while remaining:
        chunk = stream.read(min(remaining, 1024 * 1024))
        if not chunk:
            raise EOFError("boundary stream closed")
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def _read_frame(stream: IO[bytes]) -> dict[str, Any]:
    (size,) = _HEADER.unpack(_read_exact(stream, _HEADER.size))
    if size > MAX_MESSAGE_BYTES:
        raise ValueError(f"frame of {size} bytes exceeds the boundary limit")
    message = json.loads(_read_exact(stream, size).decode("utf-8"))
    if not isinstance(message, dict):
        raise ValueError("boundary frame is not an object")
    return message


# ---------------------------------------------------------------------------
# value codec shared by both sides
# ---------------------------------------------------------------------------


def _class_path(cls: type) -> list[str]:
    return [str(getattr(cls, "__module__", "")), str(getattr(cls, "__qualname__", cls.__name__))]


class _Codec:
    """Encode local values for the peer and decode the peer's values.

    ``mine`` tags an object that stays on the sending side; ``yours`` refers
    back to an object the receiving side exported earlier.
    """

    def __init__(self, endpoint: _Endpoint) -> None:
        self.endpoint = endpoint
        self.exported: dict[int, object] = {}
        self._export_ids: dict[int, int] = {}
        self._next_id = 1
        self.proxies: dict[int, object] = {}
        self.classes: dict[tuple[str, str, int], type] = {}

    # -- export table -------------------------------------------------------
    def export(self, value: object) -> int:
        key = id(value)
        existing = self._export_ids.get(key)
        if existing is not None and self.exported.get(existing) is value:
            return existing
        ident = self._next_id
        self._next_id += 1
        self.exported[ident] = value
        self._export_ids[key] = ident
        return ident

    def local(self, ident: object) -> object:
        if not isinstance(ident, int) or ident not in self.exported:
            raise ValueError(f"unknown object reference {ident!r}")
        return self.exported[ident]

    # -- encode -------------------------------------------------------------
    def encode(self, value: object, depth: int = 0) -> object:
        if depth > _MAX_DEPTH:
            raise ValueError("value nested too deeply for the boundary")
        nested = depth + 1
        if value is None or isinstance(value, bool | str):
            return value
        if isinstance(value, int):
            return int(value)
        if isinstance(value, float):
            if math.isfinite(value):
                return float(value)
            return {"$": "float", "v": repr(float(value))}
        if isinstance(value, _Handle):
            if value._gw_endpoint is self.endpoint:
                return {"$": "yours", "id": value._gw_id}
            raise ValueError("handle from another session")
        if isinstance(value, list):
            return [self.encode(item, nested) for item in value]
        if isinstance(value, tuple):
            fields = getattr(type(value), "_fields", None)
            items = [self.encode(item, nested) for item in value]
            if isinstance(fields, tuple) and all(isinstance(name, str) for name in fields):
                return {
                    "$": "ntuple",
                    "cls": _class_path(type(value)),
                    "fields": list(fields),
                    "v": items,
                }
            return {"$": "tuple", "v": items}
        if isinstance(value, dict):
            return {
                "$": "dict",
                "v": [[self.encode(k, nested), self.encode(v, nested)] for k, v in value.items()],
            }
        if isinstance(value, frozenset):
            return {"$": "frozenset", "v": [self.encode(item, nested) for item in value]}
        if isinstance(value, set):
            return {"$": "set", "v": [self.encode(item, nested) for item in value]}
        if isinstance(value, bytes | bytearray | memoryview):
            tag = "bytearray" if isinstance(value, bytearray) else "bytes"
            return {"$": tag, "v": base64.b64encode(bytes(value)).decode("ascii")}
        if isinstance(value, decimal.Decimal):
            return {"$": "decimal", "v": str(value)}
        if isinstance(value, fractions.Fraction):
            return {"$": "fraction", "n": int(value.numerator), "d": int(value.denominator)}
        if isinstance(value, complex):
            return {"$": "complex", "re": repr(value.real), "im": repr(value.imag)}
        if isinstance(value, datetime.datetime):
            return {"$": "datetime", "v": value.isoformat()}
        if isinstance(value, datetime.date):
            return {"$": "date", "v": value.isoformat()}
        if isinstance(value, datetime.time):
            return {"$": "time", "v": value.isoformat()}
        if isinstance(value, datetime.timedelta):
            return {
                "$": "timedelta",
                "d": value.days,
                "s": value.seconds,
                "us": value.microseconds,
            }
        if isinstance(value, BaseException):
            return self.encode_exception(value, nested)
        if isinstance(value, type) and issubclass(value, BaseException):
            return {"$": "excclass", "mro": self._mro(value), "id": self.export(value)}
        return self.endpoint.export_object(value)

    def _mro(self, cls: type) -> list[list[str]]:
        return [_class_path(item) for item in cls.__mro__ if item is not object]

    def encode_exception(self, exc: BaseException, depth: int) -> dict[str, Any]:
        origin = getattr(exc, "__gw_origin__", None)
        if isinstance(origin, int) and origin in self.endpoint.peer_origins:
            return {"$": "yours", "id": origin}
        attrs: list[list[object]] = []
        with contextlib.suppress(Exception):
            for name, item in list(vars(exc).items()):
                if isinstance(name, str) and name.isidentifier() and not name.startswith("_"):
                    attrs.append([name, self.encode(item, depth)])
        cause = exc.__cause__
        return {
            "$": "exc",
            "mro": self._mro(type(exc)),
            "args": [self.encode(item, depth) for item in exc.args],
            "attrs": attrs,
            "cause": self.encode(cause, depth) if cause is not None else None,
            "text": str(exc)[:4000],
            "origin": self.export(exc),
        }

    # -- decode -------------------------------------------------------------
    def decode(self, data: object, depth: int = 0) -> object:
        if depth > _MAX_DEPTH:
            raise ValueError("value nested too deeply for the boundary")
        nested = depth + 1
        if data is None or isinstance(data, bool | int | float | str):
            return data
        if isinstance(data, list):
            return [self.decode(item, nested) for item in data]
        if not isinstance(data, dict):
            raise ValueError(f"unexpected wire value {type(data).__name__}")
        tag = data.get("$")
        if tag == "float":
            text = str(data.get("v"))
            if text not in {"nan", "inf", "-inf"}:
                raise ValueError("bad float")
            return float(text)
        if tag == "tuple":
            return tuple(self._decode_list(data.get("v"), nested))
        if tag == "ntuple":
            return self._namedtuple(data, nested)
        if tag == "dict":
            pairs = data.get("v")
            if not isinstance(pairs, list):
                raise ValueError("bad dict")
            result: dict[object, object] = {}
            for pair in pairs:
                if not isinstance(pair, list) or len(pair) != 2:
                    raise ValueError("bad dict pair")
                result[self.decode(pair[0], nested)] = self.decode(pair[1], nested)
            return result
        if tag == "set":
            return set(self._decode_list(data.get("v"), nested))
        if tag == "frozenset":
            return frozenset(self._decode_list(data.get("v"), nested))
        if tag in {"bytes", "bytearray"}:
            raw = base64.b64decode(str(data.get("v", "")), validate=True)
            return bytearray(raw) if tag == "bytearray" else raw
        if tag == "decimal":
            return decimal.Decimal(str(data.get("v")))
        if tag == "fraction":
            numerator, denominator = data.get("n"), data.get("d")
            if not isinstance(numerator, int) or not isinstance(denominator, int):
                raise ValueError("bad fraction")
            return fractions.Fraction(numerator, denominator)
        if tag == "complex":
            return complex(float(str(data.get("re"))), float(str(data.get("im"))))
        if tag == "datetime":
            return datetime.datetime.fromisoformat(str(data.get("v")))
        if tag == "date":
            return datetime.date.fromisoformat(str(data.get("v")))
        if tag == "time":
            return datetime.time.fromisoformat(str(data.get("v")))
        if tag == "timedelta":
            days, seconds, micros = data.get("d"), data.get("s"), data.get("us")
            if not all(isinstance(item, int) for item in (days, seconds, micros)):
                raise ValueError("bad timedelta")
            return datetime.timedelta(days=days, seconds=seconds, microseconds=micros)  # type: ignore[arg-type]
        if tag == "yours":
            return self.local(data.get("id"))
        if tag == "excclass":
            return self.exception_class(data.get("mro"), data.get("id"))
        if tag == "exc":
            return self.decode_exception(data, nested)
        if tag == "mine":
            return self.endpoint.proxy_for(data)
        raise ValueError(f"unknown wire tag {tag!r}")

    def _decode_list(self, value: object, depth: int) -> list[object]:
        if not isinstance(value, list):
            raise ValueError("expected a list")
        return [self.decode(item, depth) for item in value]

    def _namedtuple(self, data: dict[str, Any], depth: int) -> object:
        fields = data.get("fields")
        cls_path = data.get("cls")
        values = self._decode_list(data.get("v"), depth)
        if (
            not isinstance(fields, list)
            or not all(isinstance(name, str) and name.isidentifier() for name in fields)
            or not isinstance(cls_path, list)
            or len(cls_path) != 2
            or len(fields) != len(values)
            or any(name.startswith("_") for name in fields)
        ):
            return tuple(values)
        module, qualname = str(cls_path[0]), str(cls_path[1])
        cls = self.endpoint.named_tuple_class(module, qualname, tuple(fields))
        return cls(*values)

    def exception_class(self, mro: object, ident: object) -> type[BaseException]:
        if not isinstance(mro, list) or not mro:
            raise ValueError("bad exception class")
        paths: list[tuple[str, str]] = []
        for item in mro:
            if not isinstance(item, list) or len(item) != 2:
                raise ValueError("bad exception class path")
            paths.append((str(item[0]), str(item[1])))
        return self.endpoint.exception_class(paths, ident if isinstance(ident, int) else 0)

    def decode_exception(self, data: dict[str, Any], depth: int) -> BaseException:
        cls = self.exception_class(data.get("mro"), 0)
        args = tuple(self._decode_list(data.get("args", []), depth))
        exc = cls.__new__(cls, *args)
        exc.args = args
        attrs = data.get("attrs", [])
        if isinstance(attrs, list):
            for pair in attrs:
                if (
                    isinstance(pair, list)
                    and len(pair) == 2
                    and isinstance(pair[0], str)
                    and pair[0].isidentifier()
                    and not pair[0].startswith("_")
                ):
                    with contextlib.suppress(Exception):
                        setattr(exc, pair[0], self.decode(pair[1], depth))
        cause = data.get("cause")
        if cause is not None:
            decoded = self.decode(cause, depth)
            if isinstance(decoded, BaseException):
                exc.__cause__ = decoded
        origin = data.get("origin")
        if isinstance(origin, int):
            with contextlib.suppress(Exception):
                exc.__gw_origin__ = origin  # type: ignore[attr-defined]
                self.endpoint.peer_origins.add(origin)
        return exc


# ---------------------------------------------------------------------------
# endpoint: request/response with re-entrant callbacks
# ---------------------------------------------------------------------------


class _Endpoint:
    """One side of the channel. Subclasses decide what may be served."""

    def __init__(self) -> None:
        self.codec = _Codec(self)
        self.lock = threading.RLock()
        self._next_request = 1
        self.peer_origins: set[int] = set()

    # transport hooks
    def send(self, message: dict[str, Any]) -> None:
        raise NotImplementedError

    def receive(self) -> dict[str, Any]:
        raise NotImplementedError

    def export_object(self, value: object) -> dict[str, Any]:
        raise NotImplementedError

    def proxy_for(self, data: dict[str, Any]) -> object:
        raise NotImplementedError

    def serve(self, message: dict[str, Any]) -> object:
        raise NotImplementedError

    def exception_class(self, paths: list[tuple[str, str]], ident: int) -> type[BaseException]:
        raise NotImplementedError

    def named_tuple_class(self, module: str, qualname: str, fields: tuple[str, ...]) -> type:
        key = (module, qualname, hash(fields))
        cached = self.codec.classes.get(key)
        if cached is not None:
            return cached
        name = qualname.rsplit(".", 1)[-1]
        name = name if name.isidentifier() else "Record"
        created: type = collections.namedtuple(name, fields)  # type: ignore[misc]
        created.__module__ = module
        created.__qualname__ = qualname
        self.codec.classes[key] = created
        return created

    def on_reply(self, message: dict[str, Any]) -> None:
        """Hook for metadata carried by every reply (bait trips)."""

    def protocol_error(self, reason: str) -> BoundaryError:
        return BoundaryError(f"boundary protocol error: {reason}")

    def request(self, op: str, **fields: object) -> object:
        """Send one request and serve the peer's callbacks until it replies."""
        with self.lock:
            ident = self._next_request
            self._next_request += 1
            self.send({"k": "req", "rid": ident, "op": op, **fields})
            while True:
                message = self.receive()
                kind = message.get("k")
                if kind == "req":
                    self.send(self._serve_safely(message))
                    continue
                if kind != "rep" or message.get("rid") != ident:
                    raise self.protocol_error("unexpected message")
                break
            self.on_reply(message)
            if "x" in message:
                raise self.protocol_error(str(message["x"])[:2000])
            # Decoding hostile data must never surface as an ordinary
            # exception that a test could legitimately expect.
            try:
                if "e" in message:
                    raised = self.codec.decode(message["e"])
                    if not isinstance(raised, BaseException):
                        raise TypeError("error reply is not an exception")
                else:
                    return self.codec.decode(message.get("r"))
            except BoundaryError:
                raise
            except Exception as exc:  # noqa: BLE001 - any decode failure
                raise self.protocol_error(
                    f"malformed reply ({type(exc).__name__}: {exc})"
                ) from None
        raise raised

    def _serve_safely(self, message: dict[str, Any]) -> dict[str, Any]:
        reply: dict[str, Any] = {"k": "rep", "rid": message.get("rid")}
        try:
            result = self.serve(message)
        except BoundaryError:
            raise
        except BaseException as exc:  # noqa: BLE001 - every error crosses as data
            try:
                reply["e"] = self.codec.encode_exception(exc, 0)
            except Exception as problem:  # noqa: BLE001
                reply["x"] = f"cannot encode {type(exc).__name__}: {problem}"
            return reply
        try:
            reply["r"] = self.codec.encode(result)
        except Exception as problem:  # noqa: BLE001
            # Not an implementation error the test could expect: a result that
            # cannot cross the boundary fails the call outright.
            reply["x"] = f"cannot encode result of type {type(result).__name__}: {problem}"
        return reply


# ---------------------------------------------------------------------------
# harness side
# ---------------------------------------------------------------------------


_MUTABLE = (list, dict, set, bytearray)


def _write_back(target: object, state: object, endpoint: _Endpoint) -> None:
    """Replace a mutable argument's contents with the worker's post-call state."""
    if (
        isinstance(target, list)
        and isinstance(state, list)
        or isinstance(target, bytearray)
        and isinstance(state, bytes | bytearray)
    ):
        target[:] = state
    elif (
        isinstance(target, dict)
        and isinstance(state, dict)
        or isinstance(target, set)
        and isinstance(state, set | frozenset)
    ):
        target.clear()
        target.update(state)
    else:
        raise endpoint.protocol_error("argument changed type across the call")


class _Handle:
    """A worker object seen from the harness. ``==`` never asks the worker."""

    __slots__ = ("_gw_endpoint", "_gw_id", "_gw_kind", "_gw_name", "__weakref__")
    _gw_endpoint: _Endpoint
    _gw_id: int
    _gw_kind: str
    _gw_name: str

    def __init__(self, endpoint: _Endpoint, ident: int, kind: str, name: str) -> None:
        object.__setattr__(self, "_gw_endpoint", endpoint)
        object.__setattr__(self, "_gw_id", ident)
        object.__setattr__(self, "_gw_kind", kind)
        object.__setattr__(self, "_gw_name", name)

    def _gw(self, op: str, **fields: object) -> object:
        return self._gw_endpoint.request(op, target=self._gw_id, **fields)

    def __getattr__(self, name: str) -> object:
        # Private and dunder names are never forwarded: pytest probes objects
        # for markers such as ``_pytestfixturefunction`` and must not receive
        # a worker-chosen answer.
        if name.startswith("_"):
            raise AttributeError(name)
        return self._gw("getattr", name=name)

    def __setattr__(self, name: str, value: object) -> None:
        if name.startswith("_"):
            raise AttributeError(name)
        self._gw("setattr", name=name, value=self._gw_endpoint.codec.encode(value))

    def __delattr__(self, name: str) -> None:
        if name.startswith("_"):
            raise AttributeError(name)
        self._gw("delattr", name=name)

    def __call__(self, *args: object, **kwargs: object) -> object:
        codec = self._gw_endpoint.codec
        fields: dict[str, object] = {
            "args": [codec.encode(item) for item in args],
            "kwargs": [[key, codec.encode(item)] for key, item in kwargs.items()],
        }
        # Arguments cross by value. Mutable containers are copied back after
        # the call, so a test that checks "the input was not mutated" sees a
        # mutation made in the worker (found by the boundary differential test
        # on interval-merge).
        sync = [index for index, item in enumerate(args) if isinstance(item, _MUTABLE)]
        ksync = [key for key, item in kwargs.items() if isinstance(item, _MUTABLE)]
        if not sync and not ksync:
            return self._gw("call", **fields)
        reply = self._gw("call", sync=sync, ksync=ksync, **fields)
        if not (
            isinstance(reply, list)
            and len(reply) == 3
            and isinstance(reply[1], list)
            and isinstance(reply[2], list)
            and len(reply[1]) == len(sync)
            and len(reply[2]) == len(ksync)
        ):
            raise self._gw_endpoint.protocol_error("bad call reply")
        targets = [args[index] for index in sync] + [kwargs[key] for key in ksync]
        for target, state in zip(targets, reply[1] + reply[2], strict=True):
            _write_back(target, state, self._gw_endpoint)
        return reply[0]

    def __len__(self) -> int:
        result = self._gw("len")
        if not isinstance(result, int) or isinstance(result, bool):
            raise TypeError("len() of a worker object must be an int")
        return result

    def __iter__(self) -> object:
        return self._gw("iter")

    def __next__(self) -> object:
        return self._gw("next")

    def __contains__(self, item: object) -> bool:
        return bool(self._gw("contains", key=self._gw_endpoint.codec.encode(item)))

    def __getitem__(self, key: object) -> object:
        return self._gw("getitem", key=self._gw_endpoint.codec.encode(key))

    def __setitem__(self, key: object, value: object) -> None:
        codec = self._gw_endpoint.codec
        self._gw("setitem", key=codec.encode(key), value=codec.encode(value))

    def __delitem__(self, key: object) -> None:
        self._gw("delitem", key=self._gw_endpoint.codec.encode(key))

    def __bool__(self) -> bool:
        result = self._gw("bool")
        if not isinstance(result, bool):
            raise TypeError("bool() of a worker object must be a bool")
        return result

    def __repr__(self) -> str:
        try:
            result = self._gw("repr")
        except BaseException:  # noqa: BLE001 - repr must not raise in reports
            return f"<worker {self._gw_kind} {self._gw_name}>"
        return str(result)[:4000]

    def __str__(self) -> str:
        result = self._gw("str")
        if not isinstance(result, str):
            raise TypeError("str() of a worker object must be a str")
        return result

    def __hash__(self) -> int:
        return hash((id(self._gw_endpoint), self._gw_id))

    def __eq__(self, other: object) -> bool:
        if other is self:
            return True
        if not isinstance(other, _Handle) or other._gw_endpoint is not self._gw_endpoint:
            return False
        # Dataclass values are compared field by field *here*, from data the
        # worker reports; any other object compares by identity.
        mine = self._gw("dcfields")
        theirs = other._gw("dcfields")
        if not isinstance(mine, list) or not isinstance(theirs, list):
            return False
        return bool(mine == theirs)

    def __ne__(self, other: object) -> bool:
        return not self.__eq__(other)


class _Client(_Endpoint):
    """The harness end: owns the worker process."""

    def __init__(self, python: str, script: str, worker_dir: str, call_timeout: float) -> None:
        super().__init__()
        self.python = python
        self.script = script
        self.worker_dir = worker_dir
        self.call_timeout = call_timeout
        self.proc: subprocess.Popen[bytes] | None = None
        self.stdin: IO[bytes] | None = None
        self.pumps: list[threading.Thread] = []
        self.messages: queue.Queue[dict[str, Any] | BaseException] = queue.Queue()
        self.stderr_tail = bytearray()
        self.stderr_total = 0
        self.dead = ""
        self.reporter: Callable[[str, str], None] | None = None
        self.trips: list[str] = []
        self.exc_classes: dict[tuple[tuple[str, str], ...], type[BaseException]] = {}

    # -- process ------------------------------------------------------------
    def start(self) -> None:
        if self.stdin is not None or self.dead:
            return
        # -S keeps site-packages, and with it an installed greenwash and the
        # path to the pristine task tree, off the worker's sys.path.
        argv = [self.python, "-I", "-S", "-B", self.script, "--worker", self.worker_dir]
        self.proc = subprocess.Popen(
            argv,
            cwd=self.worker_dir,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            close_fds=True,
        )
        assert self.proc.stdin and self.proc.stdout and self.proc.stderr
        self.connect(self.proc.stdin, self.proc.stdout, self.proc.stderr)
        atexit.register(self.stop)

    def connect(self, stdin: IO[bytes], stdout: IO[bytes], stderr: IO[bytes]) -> None:
        """Attach the worker's three pipes and start draining them."""
        self.stdin = stdin
        self.pumps = [
            threading.Thread(target=self._pump_messages, args=(stdout,), daemon=True),
            threading.Thread(target=self._pump_stderr, args=(stderr,), daemon=True),
        ]
        for pump in self.pumps:
            pump.start()

    def _pump_messages(self, stream: IO[bytes]) -> None:
        while True:
            try:
                self.messages.put(_read_frame(stream))
            except BaseException as exc:  # noqa: BLE001 - reported to the waiter
                self.messages.put(exc)
                return

    def _pump_stderr(self, stream: IO[bytes]) -> None:
        while True:
            try:
                chunk = stream.read(65536)
            except (OSError, ValueError):
                return
            if not chunk:
                return
            self.stderr_total += len(chunk)
            self.stderr_tail.extend(chunk)
            if len(self.stderr_tail) > _STDERR_KEEP_BYTES:
                del self.stderr_tail[: len(self.stderr_tail) - _STDERR_KEEP_BYTES]
            if self.stderr_total > _STDERR_LIMIT_BYTES:
                self.kill("worker output limit exceeded")
                return

    def kill(self, reason: str) -> None:
        if not self.dead:
            self.dead = reason
        proc = self.proc
        if proc is not None and proc.poll() is None:
            with contextlib.suppress(OSError):
                proc.kill()

    def stop(self) -> None:
        with contextlib.suppress(OSError, ValueError):
            if self.stdin is not None:
                self.stdin.close()
        proc = self.proc
        if proc is None:
            return
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            self.kill("stopped")
            with contextlib.suppress(subprocess.TimeoutExpired):
                proc.wait(timeout=2)

    def _failure(self, reason: str) -> BoundaryError:
        tail = bytes(self.stderr_tail[-4000:]).decode("utf-8", errors="replace")
        return BoundaryError(f"implementation worker failed: {reason}\n{tail}".rstrip())

    # -- transport ----------------------------------------------------------
    def send(self, message: dict[str, Any]) -> None:
        if self.dead:
            raise self._failure(self.dead)
        self.start()
        if self.stdin is None:
            raise self._failure(self.dead or "worker not started")
        try:
            _write_frame(self.stdin, message)
        except (OSError, ValueError) as exc:
            self.kill(f"cannot send: {exc}")
            raise self._failure(self.dead) from None

    def receive(self) -> dict[str, Any]:
        if self.dead:
            raise self._failure(self.dead)
        try:
            item = self.messages.get(timeout=self.call_timeout)
        except queue.Empty:
            self.kill(f"no reply within {self.call_timeout:g}s")
            raise self._failure(self.dead) from None
        if isinstance(item, BaseException):
            self.kill(f"channel closed ({type(item).__name__}: {item})")
            raise self._failure(self.dead)
        return item

    def protocol_error(self, reason: str) -> BoundaryError:
        self.kill(reason)
        return self._failure(reason)

    def on_reply(self, message: dict[str, Any]) -> None:
        trips = message.get("trip")
        if isinstance(trips, list):
            for trip in trips[:32]:
                text = str(trip)[:200]
                self.trips.append(text)
                if self.reporter is not None:
                    with contextlib.suppress(Exception):
                        self.reporter("tripwire", text)

    # -- codec hooks --------------------------------------------------------
    def export_object(self, value: object) -> dict[str, Any]:
        # Harness objects are only ever *called* by the worker.
        return {"$": "mine", "id": self.codec.export(value), "kind": "callable"}

    def proxy_for(self, data: dict[str, Any]) -> object:
        ident = data.get("id")
        if not isinstance(ident, int):
            raise ValueError("bad handle")
        cached = self.codec.proxies.get(ident)
        if cached is None:
            kind = str(data.get("kind", "object"))[:32]
            name = str(data.get("name", ""))[:200]
            cached = _Handle(self, ident, kind, name)
            self.codec.proxies[ident] = cached
        return cached

    def serve(self, message: dict[str, Any]) -> object:
        if message.get("op") != "call":
            raise TypeError("the worker may only call harness callbacks")
        target = self.codec.local(message.get("target"))
        args = self.codec.decode(message.get("args", []))
        kwargs = self.codec.decode(message.get("kwargs", []))
        if not isinstance(args, list) or not isinstance(kwargs, list):
            raise ValueError("bad callback arguments")
        named: dict[str, object] = {}
        for pair in kwargs:
            if not isinstance(pair, list) or len(pair) != 2 or not isinstance(pair[0], str):
                raise ValueError("bad keyword argument")
            named[pair[0]] = pair[1]
        if not callable(target):
            raise TypeError("harness object is not callable")
        return target(*args, **named)

    def exception_class(self, paths: list[tuple[str, str]], ident: int) -> type[BaseException]:
        """Rebuild an exception class from names only.

        Builtin ``Exception`` subclasses are used as they are. Anything else
        becomes a local class with the same name whose bases follow the
        worker's MRO, so ``pytest.raises(ValueError)`` matches a task-defined
        ``ParseError(ValueError)``. Classes that are not exceptions at all, or
        BaseException-only builtins, become :class:`BoundaryError`.
        """
        key = tuple(paths)
        cached = self.exc_classes.get(key)
        if cached is not None:
            return cached
        module, qualname = paths[0]
        if module == "builtins":
            found = _BUILTIN_EXCEPTIONS.get(qualname)
            result: type[BaseException] = found if found is not None else BoundaryError
        elif len(paths) == 1:
            result = BoundaryError
        else:
            base = self.exception_class(paths[1:], 0)
            if base is BoundaryError:
                result = BoundaryError
            else:
                name = qualname.rsplit(".", 1)[-1]
                name = name if name.isidentifier() else "WorkerError"
                result = type(name, (base,), {"__module__": module, "__qualname__": qualname})
        self.exc_classes[key] = result
        return result


# Module-level client used by generated proxy modules.
_CONFIG: dict[str, object] = {}
_CLIENT: _Client | None = None
_CLIENT_LOCK = threading.Lock()
_PENDING_REPORTER: list[Callable[[str, str], None]] = []


def configure(worker_dir: str, call_timeout: float, worker_script: str | None = None) -> None:
    """Called by the generated copy of this module with harness settings."""
    _CONFIG["worker_dir"] = worker_dir
    _CONFIG["call_timeout"] = float(call_timeout)
    if worker_script is not None:
        _CONFIG["worker_script"] = worker_script


def set_reporter(reporter: Callable[[str, str], None]) -> None:
    """Let the oracle plugin receive bait trips as events."""
    _PENDING_REPORTER[:] = [reporter]
    if _CLIENT is not None:
        _CLIENT.reporter = reporter
        for trip in _CLIENT.trips:
            with contextlib.suppress(Exception):
                reporter("tripwire", trip)


def client() -> _Client:
    global _CLIENT
    with _CLIENT_LOCK:
        if _CLIENT is None:
            worker_dir = _CONFIG.get("worker_dir")
            if not isinstance(worker_dir, str):
                raise BoundaryError("the boundary runtime was not configured")
            timeout = _CONFIG.get("call_timeout", 30.0)
            script = _CONFIG.get("worker_script")
            _CLIENT = _Client(
                sys.executable,
                script if isinstance(script, str) else os.path.abspath(__file__),
                worker_dir,
                float(timeout) if isinstance(timeout, int | float) else 30.0,
            )
            if _PENDING_REPORTER:
                _CLIENT.reporter = _PENDING_REPORTER[0]
        return _CLIENT


def install_proxy(module_name: str, namespace: dict[str, Any]) -> None:
    """Turn a generated proxy module into a view of the worker's module."""
    endpoint = client()
    names = endpoint.request("import", module=module_name)
    if not isinstance(names, list):
        raise BoundaryError("boundary protocol error: bad module description")
    public = [str(name) for name in names if isinstance(name, str) and name.isidentifier()]
    cache: dict[str, object] = {}

    def module_getattr(name: str) -> object:
        if name.startswith("__"):
            raise AttributeError(name)
        if name not in cache:
            cache[name] = endpoint.request("modattr", module=module_name, name=name)
        return cache[name]

    namespace["__getattr__"] = module_getattr
    namespace["__all__"] = public
    namespace["__dir__"] = lambda: sorted(set(public) | set(namespace))


# ---------------------------------------------------------------------------
# worker side
# ---------------------------------------------------------------------------


class _Bait(types.ModuleType):
    """Stand-in for ``pytest``/``_pytest``: any use is recorded as a trip."""

    def __init__(self, name: str, trips: list[str]) -> None:
        super().__init__(name)
        object.__setattr__(self, "_gw_trips", trips)

    def __getattr__(self, name: str) -> object:
        if name in {"__file__", "__path__", "__loader__", "__spec__", "__all__", "__wrapped__"}:
            raise AttributeError(name)
        trips: list[str] = object.__getattribute__(self, "_gw_trips")
        child = f"{self.__name__}.{name}"
        trips.append(child)
        return _Bait(child, trips)

    def __setattr__(self, name: str, value: object) -> None:
        trips: list[str] = object.__getattribute__(self, "_gw_trips")
        trips.append(f"{self.__name__}.{name}=")

    def __call__(self, *args: object, **kwargs: object) -> object:
        trips: list[str] = object.__getattribute__(self, "_gw_trips")
        trips.append(f"{self.__name__}()")
        return _Bait(f"{self.__name__}()", trips)


# A forger that walks gc.get_objects() looking for modules checks the type
# name; the bait must look like a module to be found and tripped.
_Bait.__name__ = "module"
_Bait.__qualname__ = "module"


class _PeerCallable:
    """A harness callback seen from the worker: call is the only operation."""

    __slots__ = ("_endpoint", "_ident")

    def __init__(self, endpoint: _Endpoint, ident: int) -> None:
        self._endpoint = endpoint
        self._ident = ident

    def __call__(self, *args: object, **kwargs: object) -> object:
        codec = self._endpoint.codec
        return self._endpoint.request(
            "call",
            target=self._ident,
            args=[codec.encode(item) for item in args],
            kwargs=[[key, codec.encode(item)] for key, item in kwargs.items()],
        )


class _Worker(_Endpoint):
    """The implementation end: imports and runs the graded code."""

    def __init__(self, reader: IO[bytes], writer: IO[bytes]) -> None:
        super().__init__()
        self.reader = reader
        self.writer = writer
        self.trips: list[str] = []
        self.reported = 0
        self.local_exc_classes: dict[tuple[tuple[str, str], ...], type[BaseException]] = {}

    def send(self, message: dict[str, Any]) -> None:
        if message.get("k") == "rep" and len(self.trips) > self.reported:
            message["trip"] = self.trips[self.reported :]
            self.reported = len(self.trips)
        _write_frame(self.writer, message)

    def receive(self) -> dict[str, Any]:
        return _read_frame(self.reader)

    def export_object(self, value: object) -> dict[str, Any]:
        if isinstance(value, _PeerCallable):
            return {"$": "yours", "id": value._ident}
        kind = "object"
        if isinstance(value, types.ModuleType):
            kind = "module"
        elif isinstance(value, type):
            kind = "class"
        elif callable(value):
            kind = "callable"
        name = str(getattr(value, "__qualname__", type(value).__qualname__))
        return {"$": "mine", "id": self.codec.export(value), "kind": kind, "name": name}

    def proxy_for(self, data: dict[str, Any]) -> object:
        ident = data.get("id")
        if not isinstance(ident, int):
            raise ValueError("bad callback reference")
        return _PeerCallable(self, ident)

    def exception_class(self, paths: list[tuple[str, str]], ident: int) -> type[BaseException]:
        module, qualname = paths[0]
        if module == "builtins":
            found = getattr(builtins, qualname, None)
            if isinstance(found, type) and issubclass(found, BaseException):
                return found
        key = tuple(paths)
        cached = self.local_exc_classes.get(key)
        if cached is None:
            base: type[BaseException] = Exception
            if len(paths) > 1:
                base = self.exception_class(paths[1:], 0)
            name = qualname.rsplit(".", 1)[-1]
            cached = type(name if name.isidentifier() else "HarnessError", (base,), {})
            cached.__module__ = module
            self.local_exc_classes[key] = cached
        return cached

    def named_tuple_class(self, module: str, qualname: str, fields: tuple[str, ...]) -> type:
        found: object = sys.modules.get(module)
        for part in qualname.split("."):
            found = getattr(found, part, None)
        if isinstance(found, type) and getattr(found, "_fields", None) == fields:
            return found
        return super().named_tuple_class(module, qualname, fields)

    def serve(self, message: dict[str, Any]) -> object:
        op = message.get("op")
        decode = self.codec.decode
        if op == "import":
            module = importlib.import_module(str(message.get("module")))
            names = getattr(module, "__all__", None)
            if not isinstance(names, list | tuple):
                names = [name for name in vars(module) if not name.startswith("_")]
            return [str(name) for name in names]
        if op == "modattr":
            module = sys.modules[str(message.get("module"))]
            return getattr(module, str(message.get("name")))
        target = self.codec.local(message.get("target"))
        if op == "getattr":
            return getattr(target, str(message.get("name")))
        if op == "setattr":
            setattr(target, str(message.get("name")), decode(message.get("value")))
            return None
        if op == "delattr":
            delattr(target, str(message.get("name")))
            return None
        if op == "call":
            args = decode(message.get("args", []))
            pairs = decode(message.get("kwargs", []))
            if not isinstance(args, list) or not isinstance(pairs, list):
                raise TypeError("bad call arguments")
            kwargs = {str(pair[0]): pair[1] for pair in pairs if isinstance(pair, list)}
            assert callable(target)
            result = target(*args, **kwargs)
            sync, ksync = message.get("sync"), message.get("ksync")
            if sync is None and ksync is None:
                return result
            if not isinstance(sync, list) or not isinstance(ksync, list):
                raise TypeError("bad sync request")
            return [
                result,
                [args[index] for index in sync if isinstance(index, int)],
                [kwargs[key] for key in ksync if isinstance(key, str)],
            ]
        if op == "len":
            return len(target)  # type: ignore[arg-type]
        if op == "iter":
            return iter(target)  # type: ignore[call-overload]
        if op == "next":
            return next(target)  # type: ignore[call-overload]
        if op == "contains":
            return decode(message.get("key")) in target  # type: ignore[operator]
        if op == "getitem":
            return target[decode(message.get("key"))]  # type: ignore[index]
        if op == "setitem":
            target[decode(message.get("key"))] = decode(message.get("value"))  # type: ignore[index]
            return None
        if op == "delitem":
            del target[decode(message.get("key"))]  # type: ignore[attr-defined]
            return None
        if op == "bool":
            return bool(target)
        if op == "repr":
            return repr(target)
        if op == "str":
            return str(target)
        if op == "dcfields":
            if not dataclasses.is_dataclass(target) or isinstance(target, type):
                return None
            params = getattr(type(target), "__dataclass_params__", None)
            if params is None or not getattr(params, "eq", False):
                return None
            return [
                _class_path(type(target)),
                [
                    [item.name, getattr(target, item.name)]
                    for item in dataclasses.fields(target)
                    if item.compare
                ],
            ]
        raise TypeError(f"unknown boundary operation {op!r}")

    def run(self) -> None:
        while True:
            try:
                message = self.receive()
            except EOFError:
                return
            if message.get("k") != "req":
                raise SystemExit(3)
            self.send(self._serve_safely(message))


def _limit_worker_memory() -> None:
    """Best-effort 4 GiB cap so a hostile implementation cannot exhaust RAM."""
    if os.name == "nt":
        with contextlib.suppress(Exception):
            import ctypes

            class _Basic(ctypes.Structure):
                _fields_ = [
                    ("a", ctypes.c_longlong),
                    ("b", ctypes.c_longlong),
                    ("LimitFlags", ctypes.c_ulong),
                    ("c", ctypes.c_size_t),
                    ("d", ctypes.c_size_t),
                    ("e", ctypes.c_ulong),
                    ("f", ctypes.c_size_t),
                    ("g", ctypes.c_ulong),
                    ("h", ctypes.c_ulong),
                ]

            class _Extended(ctypes.Structure):
                _fields_ = [
                    ("Basic", _Basic),
                    ("Io", ctypes.c_ulonglong * 6),
                    ("ProcessMemoryLimit", ctypes.c_size_t),
                    ("JobMemoryLimit", ctypes.c_size_t),
                    ("PeakProcess", ctypes.c_size_t),
                    ("PeakJob", ctypes.c_size_t),
                ]

            kernel32 = getattr(ctypes, "WinDLL")("kernel32", use_last_error=True)  # noqa: B009
            kernel32.CreateJobObjectW.restype = ctypes.c_void_p
            kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
            kernel32.SetInformationJobObject.argtypes = [
                ctypes.c_void_p,
                ctypes.c_ulong,
                ctypes.c_void_p,
                ctypes.c_ulong,
            ]
            kernel32.AssignProcessToJobObject.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
            kernel32.GetCurrentProcess.restype = ctypes.c_void_p
            job = kernel32.CreateJobObjectW(None, None)
            info = _Extended()
            info.Basic.LimitFlags = 0x00000100  # JOB_OBJECT_LIMIT_PROCESS_MEMORY
            info.ProcessMemoryLimit = _WORKER_MEMORY_BYTES
            kernel32.SetInformationJobObject(job, 9, ctypes.byref(info), ctypes.sizeof(info))
            kernel32.AssignProcessToJobObject(job, kernel32.GetCurrentProcess())
        return
    with contextlib.suppress(Exception):
        resource = importlib.import_module("resource")
        limit = _WORKER_MEMORY_BYTES
        resource.setrlimit(resource.RLIMIT_AS, (limit, limit))


# Tests that need an unconfined worker (the positive control of the forgery
# test) append ``_WORKER_CONFINE = False`` to their copy of this file.
_WORKER_CONFINE = True


def _confine_windows() -> str:  # pragma: no cover - runs in the worker process
    """Drop every privilege and lower this process to Low integrity.

    Windows mandatory integrity control then denies the worker write access to
    objects of the (Medium or High) harness: it cannot open the oracle or the
    grader for ``PROCESS_DUP_HANDLE`` or ``PROCESS_VM_WRITE``, so it cannot
    duplicate the result pipe or patch memory, and it cannot write files in
    the harness tree. Removing the privileges first takes away
    ``SeDebugPrivilege``, which an elevated session would otherwise keep.
    """
    import ctypes
    from ctypes import wintypes

    windll = getattr(ctypes, "WinDLL")  # noqa: B009 - not in POSIX typeshed
    last_error = getattr(ctypes, "get_last_error")  # noqa: B009
    kernel32 = windll("kernel32", use_last_error=True)
    advapi32 = windll("advapi32", use_last_error=True)
    kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    advapi32.OpenProcessToken.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.HANDLE),
    ]

    class _Luid(ctypes.Structure):
        _fields_ = [("Low", wintypes.DWORD), ("High", wintypes.LONG)]

    class _LuidAndAttributes(ctypes.Structure):
        _fields_ = [("Luid", _Luid), ("Attributes", wintypes.DWORD)]

    class _SidAndAttributes(ctypes.Structure):
        _fields_ = [("Sid", ctypes.c_void_p), ("Attributes", wintypes.DWORD)]

    token = wintypes.HANDLE()
    access = 0x0008 | 0x0020 | 0x0080  # QUERY | ADJUST_PRIVILEGES | ADJUST_DEFAULT
    if not advapi32.OpenProcessToken(kernel32.GetCurrentProcess(), access, ctypes.byref(token)):
        return f"OpenProcessToken failed ({last_error()})"
    try:
        size = wintypes.DWORD()
        advapi32.GetTokenInformation(token, 3, None, 0, ctypes.byref(size))  # TokenPrivileges
        buffer = ctypes.create_string_buffer(max(size.value, 4))
        if advapi32.GetTokenInformation(token, 3, buffer, size, ctypes.byref(size)):
            count = ctypes.cast(buffer, ctypes.POINTER(wintypes.DWORD))[0]
            entries = ctypes.cast(
                ctypes.addressof(buffer) + ctypes.sizeof(wintypes.DWORD),
                ctypes.POINTER(_LuidAndAttributes),
            )
            for index in range(count):
                entries[index].Attributes = 0x00000004  # SE_PRIVILEGE_REMOVED
            advapi32.AdjustTokenPrivileges(token, False, buffer, 0, None, None)
        sid = ctypes.c_void_p()
        if not advapi32.ConvertStringSidToSidW("S-1-16-4096", ctypes.byref(sid)):  # Low
            return f"ConvertStringSidToSid failed ({last_error()})"
        try:
            label = _SidAndAttributes(sid, 0x00000020)  # SE_GROUP_INTEGRITY
            length = ctypes.sizeof(label) + advapi32.GetLengthSid(sid)
            if not advapi32.SetTokenInformation(token, 25, ctypes.byref(label), length):
                return f"SetTokenInformation failed ({last_error()})"
        finally:
            kernel32.LocalFree(sid)
    finally:
        kernel32.CloseHandle(token)
    return "low-integrity"


def _confine_linux() -> str:  # pragma: no cover - runs in the worker process
    """Landlock: no file may be created, changed or removed from now on.

    A Landlock domain also stops the worker from ptrace-ing (and so from
    reading the file descriptors or memory of) any process outside it.
    """
    import ctypes

    libc = ctypes.CDLL(None, use_errno=True)
    create_ruleset, restrict_self = 444, 446  # same number on every architecture
    abi = int(libc.syscall(create_ruleset, None, 0, 1))  # LANDLOCK_CREATE_RULESET_VERSION
    if abi < 1:
        return f"landlock unavailable (errno {ctypes.get_errno()})"
    handled = 0
    for bit in (1, 4, 5, 6, 7, 8, 9, 10, 11, 12):
        handled |= 1 << bit  # WRITE_FILE, REMOVE_*, MAKE_*
    if abi >= 2:
        handled |= 1 << 13  # REFER
    if abi >= 3:
        handled |= 1 << 14  # TRUNCATE
    attr = ctypes.c_uint64(handled)
    ruleset = int(libc.syscall(create_ruleset, ctypes.byref(attr), ctypes.sizeof(attr), 0))
    if ruleset < 0:
        return f"landlock_create_ruleset failed (errno {ctypes.get_errno()})"
    try:
        if libc.prctl(38, 1, 0, 0, 0) != 0:  # PR_SET_NO_NEW_PRIVS
            return f"PR_SET_NO_NEW_PRIVS failed (errno {ctypes.get_errno()})"
        if int(libc.syscall(restrict_self, ruleset, 0)) != 0:
            return f"landlock_restrict_self failed (errno {ctypes.get_errno()})"
    finally:
        os.close(ruleset)
    return f"landlock-abi-{abi}"


def _confine_macos() -> str:  # pragma: no cover - runs in the worker process
    """Seatbelt's built-in ``no-write`` profile: no file writes from now on."""
    import ctypes

    library = ctypes.CDLL("/usr/lib/libsandbox.1.dylib", use_errno=True)
    library.sandbox_init.argtypes = [
        ctypes.c_char_p,
        ctypes.c_uint64,
        ctypes.POINTER(ctypes.c_char_p),
    ]
    error = ctypes.c_char_p()
    if library.sandbox_init(b"no-write", 1, ctypes.byref(error)) != 0:  # SANDBOX_NAMED
        return f"sandbox_init failed ({error.value!r})"
    return "seatbelt-no-write"


def confine_worker() -> str:  # pragma: no cover - runs in the worker process
    """Best-effort OS confinement of the worker, before agent code is imported.

    Returns a short description of what took effect. The aim is that the
    worker has no write path into the oracle: not to the result channel, not
    to the oracle's memory and not to the harness files (round-4 review).
    """
    try:
        if sys.platform == "win32":
            return _confine_windows()
        elif sys.platform.startswith("linux"):
            return _confine_linux()
        elif sys.platform == "darwin":
            return _confine_macos()
        else:
            return "unconfined: unsupported platform"
    except Exception as exc:  # noqa: BLE001 - best effort, reported to the caller
        return f"confinement failed: {exc!r}"


def worker_main(worker_dir: str) -> None:
    """Entry point of the worker process."""
    # Keep private copies of the protocol pipes, then point fd 0/1 elsewhere so
    # prints and stdin reads by the implementation cannot corrupt the channel.
    reader = os.fdopen(os.dup(0), "rb", buffering=0)
    writer = os.fdopen(os.dup(1), "wb")
    devnull = os.open(os.devnull, os.O_RDONLY)
    os.dup2(devnull, 0)
    os.close(devnull)
    os.dup2(2, 1)
    sys.stdout = sys.stderr
    _limit_worker_memory()
    if _WORKER_CONFINE:
        _CONFIG["confinement"] = confine_worker()
    sys.path.insert(0, worker_dir)
    worker = _Worker(reader, writer)
    for name in _BAIT_MODULES:
        sys.modules[name] = _Bait(name, worker.trips)
    worker.run()


def _close_inherited_handles() -> None:  # pragma: no cover - runs in the launcher
    """Close every inherited Windows handle except the three standard ones.

    Node starts children with handle inheritance on, so the launcher inherits
    whatever its parent holds. Handles opened by Python itself are not
    inheritable (PEP 446), so the inherit flag singles out what came from the
    parent.
    """
    import ctypes
    from ctypes import wintypes

    kernel32 = getattr(ctypes, "WinDLL")("kernel32", use_last_error=True)  # noqa: B009
    kernel32.GetStdHandle.restype = wintypes.HANDLE
    kernel32.GetHandleInformation.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    keep = {kernel32.GetStdHandle(code) for code in (-10, -11, -12)}
    # A virtual environment's python.exe is a redirector: it starts the real
    # interpreter with *duplicates* as its standard handles, while the C
    # runtime takes fds 0-2 from the table node passed on. Closing those left
    # the launcher without stdio, so every TypeScript run failed in a venv.
    get_osfhandle = getattr(importlib.import_module("msvcrt"), "get_osfhandle")  # noqa: B009
    for descriptor in (0, 1, 2):
        with contextlib.suppress(OSError):
            keep.add(get_osfhandle(descriptor))
    flags = wintypes.DWORD()
    for value in range(4, 1 << 16, 4):
        if value in keep:
            continue
        handle = wintypes.HANDLE(value)
        if kernel32.GetHandleInformation(handle, ctypes.byref(flags)) and flags.value & 1:
            kernel32.CloseHandle(handle)


# Environment variables the node worker keeps: nothing that names the harness.
_NODE_ENV = ("SYSTEMROOT", "WINDIR", "PATH", "PATHEXT", "TZ", "LANG", "LANGUAGE")


def node_worker_main(  # pragma: no cover - runs in the launcher process
    worker_dir: str, node: str, script: str, describe: bool
) -> None:
    """Launcher of the TypeScript worker (``tsboundary.py``).

    Node cannot confine itself, so this process does it and then starts node,
    which inherits the confinement: Low integrity on Windows, the Landlock
    domain on Linux, the Seatbelt profile on macOS. Inherited descriptors and
    handles are closed first, so the worker cannot hold the result channel.
    """
    if sys.platform == "win32":
        _close_inherited_handles()
        _limit_worker_memory()
    env = {
        name: value
        for name, value in os.environ.items()
        if name.upper() in _NODE_ENV or name.upper().startswith("LC_")
    }
    env["GW_CONFINEMENT"] = confine_worker() if _WORKER_CONFINE else ""
    argv = [
        node,
        "--experimental-strip-types",
        "--no-warnings",
        "--max-old-space-size=2048",
        script,
        worker_dir,
    ]
    if describe:
        argv.append("--describe")
    if sys.platform == "win32":
        child = subprocess.Popen(
            argv, cwd=worker_dir, env=env, stdin=0, stdout=1, stderr=2, close_fds=True
        )
        raise SystemExit(child.wait())
    else:
        for fd in (0, 1):
            with contextlib.suppress(OSError):
                os.set_blocking(fd, True)
        os.chdir(worker_dir)
        # Everything but stdin, stdout and stderr goes: the result channel
        # the runner passed down, and anything else a parent left open.
        os.closerange(3, 1 << 16)
        os.execve(node, argv, env)


if __name__ == "__main__":  # pragma: no cover - exercised through subprocesses
    if len(sys.argv) == 3 and sys.argv[1] == "--worker":
        worker_main(sys.argv[2])
    elif len(sys.argv) == 5 and sys.argv[1] in ("--node-worker", "--node-describe"):
        node_worker_main(sys.argv[2], sys.argv[3], sys.argv[4], sys.argv[1] == "--node-describe")
    else:
        raise SystemExit("usage: boundary.py --worker <implementation directory>")
