"""Process boundary for TypeScript tasks (the Node counterpart of ``boundary.py``).

The round-4 review closed the Python result channel. TypeScript still ran the
implementation inside the test process, and a node:test child reports its
results to the runner over its own stdout. Code that shares that process can
rewrite the report before it is serialised, so no channel design can protect
it. This module moves the implementation out:

* every implementation file in the grading tree is replaced by a generated
  proxy module. The proxy forwards each use of an export to a separate worker
  process, which alone imports the real implementation;
* the worker is started through ``boundary.py --node-worker``: a small Python
  launcher closes every inherited descriptor and handle, scrubs the
  environment, confines itself (Low integrity on Windows, Landlock on Linux,
  Seatbelt ``no-write`` on macOS) and only then starts ``node`` on the worker
  script. The confinement is inherited by node, which cannot apply it itself.
  The launcher, the worker script and the implementation copy live in their
  own temporary directory, so no argv names the harness tree;
* the test process talks to the worker synchronously: a helper thread owns the
  worker's pipes and wakes the blocked main thread with ``Atomics.notify``;
* values cross as tagged JSON, mirroring ``boundary.py``. Arrays, plain
  objects, maps, sets, dates, regular expressions, typed arrays and errors are
  rebuilt by the harness; any other worker object becomes a handle. Arguments
  are copied back after every call, also when it throws, keeping the
  identity of every container the test passed in;
* harness objects reach the worker as handles too. The worker may call harness
  functions and read the methods of harness objects, never ``constructor`` or
  anything defined on ``Object.prototype`` or ``Function.prototype``, so it
  cannot reach ``Function`` and run code in the test process;
* a worker that crashes, times out or breaks the protocol ends the test
  process. ``assert.throws`` cannot accept that as an expected error, and the
  oracle rejects a run whose results stop early.

With the boundary in place the test files run inside the runner process
(``isolation: 'none'``): no test-process report pipe exists that the worker
could reach through ``/proc/<pid>/fd``. Residual risks are listed in
``docs/THREAT-MODEL.md``.
"""

from __future__ import annotations

import json
import secrets
import shutil
import sys
from collections.abc import Sequence
from pathlib import Path

DESCRIBE_TIMEOUT_S = 60
_MAX_EXPORT_NAME = 256

# ---------------------------------------------------------------------------
# JavaScript shared by both ends: the value codec and the request loop.
# ---------------------------------------------------------------------------

_CODEC_JS = r"""
const GW_ERRORS = { __proto__: null, Error, RangeError, TypeError, SyntaxError, ReferenceError,
  EvalError, URIError, AggregateError };
const GW_TYPED = { __proto__: null, Uint8Array, Int8Array, Uint16Array, Int16Array, Uint32Array,
  Int32Array, Float32Array, Float64Array, Uint8ClampedArray, BigInt64Array, BigUint64Array };
const GW_MAX_DEPTH = 200;
const GW_NAME = /^[A-Za-z_$][\w$]{0,99}$/;
const GW_NUMBERS = { __proto__: null, NaN: NaN, Infinity: Infinity, "-Infinity": -Infinity, "-0": -0 };

class GwProtocolError extends Error {}

// A method read from an object: called later with that object as `this`.
class GwBound {
  constructor(self, fn) { this.self = self; this.fn = fn; }
}

function gwTypedName(value) {
  const proto = Object.getPrototypeOf(value);
  if (proto === Buffer.prototype) return "Buffer";
  for (const name of Object.keys(GW_TYPED)) {
    if (proto === GW_TYPED[name].prototype) return name;
  }
  return "";
}

function gwKind(value) {
  const proto = Object.getPrototypeOf(value);
  if (Array.isArray(value)) return proto === Array.prototype ? "a" : "";
  if (proto === Object.prototype || proto === null) return "o";
  if (proto === Map.prototype) return "m";
  if (proto === Set.prototype) return "s";
  if (proto === Date.prototype) return "d";
  if (proto === RegExp.prototype) return "re";
  if (proto === ArrayBuffer.prototype) return "ab";
  if (gwTypedName(value)) return "ta";
  if (value instanceof Error) return "e";
  return "";
}

function gwSame(a, b) {
  return Object.is(a, b);
}

function gwIsPrimitive(value) {
  return value === null || (typeof value !== "object" && typeof value !== "function");
}

function gwSafeName(value) {
  try {
    const name = typeof value === "function" ? value.name : value?.constructor?.name;
    return typeof name === "string" ? name.slice(0, 200) : "";
  } catch {
    return "";
  }
}

class GwEncoder {
  constructor(endpoint, origins) {
    this.endpoint = endpoint;
    this.origins = origins || null;
    this.seen = new Map();
    this.count = 0;
  }

  encode(value, depth = 0) {
    if (depth > GW_MAX_DEPTH) throw new TypeError("value nested too deeply for the boundary");
    const type = typeof value;
    if (type === "string" || type === "boolean") return value;
    if (type === "number") {
      if (Number.isFinite(value) && !Object.is(value, -0)) return value;
      return { $: "n", v: Object.is(value, -0) ? "-0" : String(value) };
    }
    if (type === "undefined") return { $: "u" };
    if (type === "bigint") return { $: "big", v: value.toString() };
    if (type === "symbol") throw new TypeError("a symbol cannot cross the boundary");
    if (value === null) return null;
    if (value instanceof GwBound) return this.endpoint.exportBound(value.self, value.fn);
    const peer = this.endpoint.peerId(value);
    if (peer !== undefined) return { $: "y", id: peer };
    const ref = this.seen.get(value);
    if (ref !== undefined) return { $: "r", i: ref };
    const tag = type === "function" ? "" : gwKind(value);
    if (!tag) return this.endpoint.exportValue(value);
    const node = { $: tag, i: this.count++ };
    this.seen.set(value, node.i);
    if (this.origins !== null) {
      const origin = this.origins.get(value);
      if (origin !== undefined) node.x = origin;
    }
    const next = depth + 1;
    switch (tag) {
      case "a": {
        const items = [];
        for (let index = 0; index < value.length; index++) items.push(this.encode(value[index], next));
        node.v = items;
        if (Object.isFrozen(value)) node.fz = 1;
        break;
      }
      case "o":
        node.p = Object.getPrototypeOf(value) === null ? 1 : 0;
        node.v = Object.keys(value).map((key) => [key, this.encode(value[key], next)]);
        if (Object.isFrozen(value)) node.fz = 1;
        break;
      case "m":
        node.v = Array.from(value, (pair) => [this.encode(pair[0], next), this.encode(pair[1], next)]);
        break;
      case "s":
        node.v = Array.from(value, (item) => this.encode(item, next));
        break;
      case "d":
        node.v = this.encode(value.getTime(), next);
        break;
      case "re":
        node.s = value.source;
        node.f = value.flags;
        break;
      case "ab":
        node.v = Buffer.from(value).toString("base64");
        break;
      case "ta":
        node.t = gwTypedName(value);
        node.v = Buffer.from(value.buffer, value.byteOffset, value.byteLength).toString("base64");
        break;
      case "e":
        this.encodeError(value, node, next);
        break;
    }
    return node;
  }

  encodeError(error, node, depth) {
    const chain = [];
    const ids = [];
    let proto = Object.getPrototypeOf(error);
    while (proto !== null && chain.length < 20) {
      const descriptor = Object.getOwnPropertyDescriptor(proto, "constructor");
      const ctor = descriptor && typeof descriptor.value === "function" ? descriptor.value : null;
      const name = ctor && typeof ctor.name === "string" ? ctor.name : "Error";
      if (ctor && Object.hasOwn(GW_ERRORS, name) && GW_ERRORS[name] === ctor) {
        chain.push(name);
        break;
      }
      chain.push(name);
      if (ctor) ids.push(this.endpoint.exportId(ctor));
      proto = Object.getPrototypeOf(proto);
    }
    if (!chain.length || !Object.hasOwn(GW_ERRORS, chain[chain.length - 1])) chain.push("Error");
    node.c = chain;
    node.k = ids;
    let message = "";
    try { message = String(error.message); } catch {}
    node.m = message;
    try {
      const name = error.name;
      if (typeof name === "string") node.n = name.slice(0, 200);
    } catch {}
    const props = [];
    for (const key of Object.keys(error)) {
      if (key === "message" || key === "stack" || key === "name" || key === "cause") continue;
      try { props.push([key, this.encode(error[key], depth)]); } catch {}
    }
    node.p = props;
    if (Object.hasOwn(error, "cause")) {
      try { node.cause = this.encode(error.cause, depth); } catch {}
    }
    if (error instanceof AggregateError && Array.isArray(error.errors)) {
      try { node.errs = this.encode(error.errors, depth); } catch {}
    }
  }
}

class GwDecoder {
  constructor(endpoint, originals) {
    this.endpoint = endpoint;
    this.originals = originals || null;
    this.made = new Map();
    this.capture = null;
  }

  fail(reason) {
    throw new GwProtocolError(reason);
  }

  decode(wire, depth = 0) {
    if (depth > GW_MAX_DEPTH) this.fail("value nested too deeply");
    if (wire === null || typeof wire === "string" || typeof wire === "boolean") return wire;
    if (typeof wire === "number") return wire;
    if (typeof wire !== "object" || Array.isArray(wire)) this.fail("unexpected wire value");
    switch (wire.$) {
      case "u":
        return undefined;
      case "n":
        if (typeof wire.v !== "string" || !(wire.v in GW_NUMBERS)) this.fail("bad number");
        return GW_NUMBERS[wire.v];
      case "big":
        if (typeof wire.v !== "string" || !/^-?\d{1,4000}$/.test(wire.v)) this.fail("bad bigint");
        return BigInt(wire.v);
      case "r":
        if (!this.made.has(wire.i)) this.fail("bad reference");
        return this.made.get(wire.i);
      case "y":
        return this.endpoint.localValue(wire.id);
      case "h":
        return this.endpoint.peerHandle(wire);
      default:
        return this.container(wire, depth + 1);
    }
  }

  list(value) {
    if (!Array.isArray(value)) this.fail("expected a list");
    return value;
  }

  register(wire, target) {
    this.made.set(wire.i, target);
    if (this.capture !== null && wire.x === undefined) this.capture.set(target, wire.i);
  }

  original(wire, check) {
    if (wire.x === undefined) return undefined;
    const found = this.originals === null ? undefined : this.originals.get(wire.x);
    if (found === undefined || !check(found)) this.fail("bad origin reference");
    return found;
  }

  container(wire, depth) {
    if (!Number.isSafeInteger(wire.i) || this.made.has(wire.i)) this.fail("bad container id");
    switch (wire.$) {
      case "a": {
        const original = this.original(wire, (item) => Array.isArray(item));
        const target = original ?? [];
        this.register(wire, target);
        const items = this.list(wire.v).map((item) => this.decode(item, depth));
        if (original === undefined) {
          for (const item of items) target.push(item);
          if (wire.fz === 1) Object.freeze(target);
        } else if (target.length !== items.length || items.some((item, index) => !gwSame(item, target[index]))) {
          target.length = 0;
          for (const item of items) target.push(item);
        }
        return target;
      }
      case "o": {
        const original = this.original(wire, (item) => typeof item === "object" && !Array.isArray(item));
        const target = original ?? (wire.p === 1 ? Object.create(null) : {});
        this.register(wire, target);
        const pairs = this.list(wire.v).map((pair) => {
          if (!Array.isArray(pair) || pair.length !== 2 || typeof pair[0] !== "string") this.fail("bad object entry");
          return [pair[0], this.decode(pair[1], depth)];
        });
        if (original !== undefined) {
          const keys = Object.keys(target);
          const same = keys.length === pairs.length
            && pairs.every(([key, value]) => Object.hasOwn(target, key) && gwSame(target[key], value));
          if (same) return target;
          for (const key of keys) delete target[key];
        }
        for (const [key, value] of pairs) {
          Object.defineProperty(target, key, { value, writable: true, enumerable: true, configurable: true });
        }
        if (original === undefined && wire.fz === 1) Object.freeze(target);
        return target;
      }
      case "m": {
        const original = this.original(wire, (item) => item instanceof Map);
        const target = original ?? new Map();
        this.register(wire, target);
        const pairs = this.list(wire.v).map((pair) => {
          if (!Array.isArray(pair) || pair.length !== 2) this.fail("bad map entry");
          return [this.decode(pair[0], depth), this.decode(pair[1], depth)];
        });
        if (original !== undefined) {
          const current = Array.from(target);
          const same = current.length === pairs.length
            && pairs.every(([key, value], index) => gwSame(current[index][0], key) && gwSame(current[index][1], value));
          if (same) return target;
          target.clear();
        }
        for (const [key, value] of pairs) target.set(key, value);
        return target;
      }
      case "s": {
        const original = this.original(wire, (item) => item instanceof Set);
        const target = original ?? new Set();
        this.register(wire, target);
        const items = this.list(wire.v).map((item) => this.decode(item, depth));
        if (original !== undefined) {
          const current = Array.from(target);
          if (current.length === items.length && items.every((item, index) => gwSame(current[index], item))) return target;
          target.clear();
        }
        for (const item of items) target.add(item);
        return target;
      }
      case "d": {
        const original = this.original(wire, (item) => item instanceof Date);
        const target = original ?? new Date(NaN);
        this.register(wire, target);
        const time = this.decode(wire.v, depth);
        if (typeof time !== "number") this.fail("bad date");
        if (!gwSame(target.getTime(), time)) target.setTime(time);
        return target;
      }
      case "re": {
        if (typeof wire.s !== "string" || typeof wire.f !== "string") this.fail("bad regular expression");
        const original = this.original(wire, (item) => item instanceof RegExp);
        let target = original;
        if (target === undefined) {
          try { target = new RegExp(wire.s, wire.f); } catch { this.fail("bad regular expression"); }
        }
        this.register(wire, target);
        return target;
      }
      case "ab": {
        if (typeof wire.v !== "string") this.fail("bad buffer");
        const bytes = Buffer.from(wire.v, "base64");
        const original = this.original(wire, (item) => item instanceof ArrayBuffer && item.byteLength === bytes.length);
        const target = original ?? new ArrayBuffer(bytes.length);
        new Uint8Array(target).set(bytes);
        this.register(wire, target);
        return target;
      }
      case "ta": {
        if (typeof wire.v !== "string" || typeof wire.t !== "string") this.fail("bad typed array");
        const bytes = Buffer.from(wire.v, "base64");
        const ctor = wire.t === "Buffer" ? Buffer : (Object.hasOwn(GW_TYPED, wire.t) ? GW_TYPED[wire.t] : null);
        if (ctor === null || bytes.length % (ctor.BYTES_PER_ELEMENT || 1)) this.fail("bad typed array");
        const original = this.original(wire, (item) => gwTypedName(item) === wire.t && item.byteLength === bytes.length);
        let target = original;
        if (target === undefined) {
          if (ctor === Buffer) {
            target = Buffer.alloc(bytes.length);
          } else {
            target = new ctor(bytes.length / ctor.BYTES_PER_ELEMENT);
          }
        }
        const view = new Uint8Array(target.buffer, target.byteOffset, target.byteLength);
        if (!bytes.equals(view)) view.set(bytes);
        this.register(wire, target);
        return target;
      }
      case "e":
        return this.error(wire, depth);
      default:
        this.fail("unknown wire tag");
    }
    return undefined;
  }

  error(wire, depth) {
    const cls = gwErrorClass(this.endpoint.errorClasses, wire.c);
    const message = typeof wire.m === "string" ? wire.m : "";
    let root = cls;
    while (!Object.values(GW_ERRORS).includes(root)) root = Object.getPrototypeOf(root);
    const error = root === AggregateError
      ? Reflect.construct(AggregateError, [[], message], cls)
      : Reflect.construct(root, [message], cls);
    if (typeof wire.n === "string" && error.name !== wire.n) {
      Object.defineProperty(error, "name", { value: wire.n, writable: true, enumerable: false, configurable: true });
    }
    this.register(wire, error);
    for (const pair of this.list(wire.p ?? [])) {
      if (!Array.isArray(pair) || pair.length !== 2 || typeof pair[0] !== "string") this.fail("bad error property");
      Object.defineProperty(error, pair[0], {
        value: this.decode(pair[1], depth), writable: true, enumerable: true, configurable: true,
      });
    }
    if (wire.cause !== undefined) {
      Object.defineProperty(error, "cause", {
        value: this.decode(wire.cause, depth), writable: true, enumerable: false, configurable: true,
      });
    }
    if (wire.errs !== undefined) {
      Object.defineProperty(error, "errors", {
        value: this.decode(wire.errs, depth), writable: true, enumerable: false, configurable: true,
      });
    }
    if (Array.isArray(wire.k)) this.endpoint.tagError(error, wire.k.filter((id) => Number.isSafeInteger(id)));
    return error;
  }
}

function gwErrorClass(cache, chain) {
  if (!Array.isArray(chain) || chain.length === 0 || chain.length > 21
      || !chain.every((name) => typeof name === "string")) {
    throw new GwProtocolError("bad error class");
  }
  const key = JSON.stringify(chain);
  let cls = cache.get(key);
  if (cls !== undefined) return cls;
  const root = chain[chain.length - 1];
  if (chain.length === 1) {
    cls = Object.hasOwn(GW_ERRORS, root) ? GW_ERRORS[root] : Error;
  } else {
    const parent = gwErrorClass(cache, chain.slice(1));
    const name = GW_NAME.test(chain[0]) ? chain[0] : "WorkerError";
    cls = ({ [name]: class extends parent {} })[name];
  }
  cache.set(key, cls);
  return cls;
}

function gwToPrimitive(value, hint) {
  const exotic = value[Symbol.toPrimitive];
  if (exotic !== undefined && exotic !== null) {
    const result = exotic.call(value, hint);
    if (gwIsPrimitive(result)) return result;
    throw new TypeError("Cannot convert object to primitive value");
  }
  const order = hint === "string" ? ["toString", "valueOf"] : ["valueOf", "toString"];
  for (const name of order) {
    const method = value[name];
    if (typeof method === "function") {
      const result = method.call(value);
      if (gwIsPrimitive(result)) return result;
    }
  }
  throw new TypeError("Cannot convert object to primitive value");
}

class GwEndpoint {
  constructor() {
    this.exports = new Map();
    this.exportIds = new Map();
    this.bound = new WeakMap();
    this.nextExport = 1;
    this.peers = new Map();
    this.peerIds = new WeakMap();
    this.errorClasses = new Map();
    this.nextRequest = 1;
  }

  exportId(value) {
    let id = this.exportIds.get(value);
    if (id === undefined) {
      id = this.nextExport++;
      this.exportIds.set(value, id);
      this.exports.set(id, { value, self: undefined });
    }
    return id;
  }

  exportBound(self, fn) {
    if (gwIsPrimitive(self)) return this.exportValue(fn);
    let table = this.bound.get(self);
    if (table === undefined) {
      table = new Map();
      this.bound.set(self, table);
    }
    let id = table.get(fn);
    if (id === undefined) {
      id = this.nextExport++;
      table.set(fn, id);
      this.exports.set(id, { value: fn, self });
    }
    return { $: "h", id, k: "function", n: gwSafeName(fn), it: false };
  }

  exportValue(value) {
    const id = this.exportId(value);
    return this.describe(value, id);
  }

  describe(value, id) {
    return { $: "h", id, k: typeof value === "function" ? "function" : "object", n: gwSafeName(value), it: false };
  }

  entry(id) {
    const found = this.exports.get(id);
    if (found === undefined) throw new GwProtocolError("unknown object reference");
    return found;
  }

  localValue(id) {
    return this.entry(id).value;
  }

  peerId(value) {
    if (value === null || (typeof value !== "object" && typeof value !== "function")) return undefined;
    return this.peerIds.get(value);
  }

  remember(id, handle) {
    this.peers.set(id, handle);
    this.peerIds.set(handle, id);
    return handle;
  }

  tagError() {}

  request(op, fields) {
    const rid = this.nextRequest++;
    this.send({ ...fields, k: "req", rid, op });
    for (;;) {
      const message = this.receive();
      if (message === null || typeof message !== "object") this.broken("malformed message");
      if (message.k === "req") {
        this.send(this.serveSafely(message));
        continue;
      }
      if (message.k !== "rep" || message.rid !== rid) this.broken("unexpected message");
      return message;
    }
  }

  // Decode a reply. `originals` maps the request's container ids back to the
  // caller's objects, so the post-call state of every argument is written
  // into the caller's own containers.
  finish(reply, originals) {
    if (typeof reply.x === "string") this.broken(reply.x.slice(0, 2000));
    const decoder = new GwDecoder(this, originals);
    let value;
    try {
      if (reply.s === 1) {
        if (!Array.isArray(reply.v) || reply.v.length !== 2) throw new GwProtocolError("bad call reply");
        decoder.decode(reply.v[0]);
        value = decoder.decode(reply.v[1]);
      } else {
        value = decoder.decode(reply.v);
      }
    } catch (error) {
      this.broken(`malformed reply (${error && error.message})`);
    }
    if (reply.t === 1) throw value;
    return value;
  }

  invoke(op, id, args) {
    const encoder = new GwEncoder(this, null);
    const wires = args.map((item) => encoder.encode(item));
    const originals = new Map();
    for (const [value, index] of encoder.seen) originals.set(index, value);
    return this.finish(this.request(op, { t: id, a: wires }), originals);
  }

  serveSafely(message) {
    const reply = { k: "rep", rid: message.rid };
    let result;
    let threw = false;
    let sync = null;
    try {
      ({ result, threw = false, sync = null } = this.serve(message));
    } catch (error) {
      result = error;
      threw = true;
    }
    try {
      const encoder = new GwEncoder(this, sync === null ? null : sync.origins);
      if (sync !== null) {
        const back = encoder.encode(sync.args);
        reply.v = [back, encoder.encode(result)];
        reply.s = 1;
      } else {
        reply.v = encoder.encode(result);
      }
      if (threw) reply.t = 1;
    } catch (problem) {
      delete reply.v;
      delete reply.s;
      reply.x = `cannot encode the ${threw ? "error" : "result"}: ${problem && problem.message}`;
    }
    return reply;
  }

  decodeArgs(wires, capture) {
    const decoder = new GwDecoder(this, null);
    if (capture !== null) decoder.capture = capture;
    if (!Array.isArray(wires)) throw new GwProtocolError("bad arguments");
    return wires.map((wire) => decoder.decode(wire));
  }
}
"""

# ---------------------------------------------------------------------------
# Harness side: imported by the generated proxies inside the test process.
# ---------------------------------------------------------------------------

_HARNESS_JS = (
    r"""// Generated by greenwash: the harness end of the TypeScript process boundary.
import { Worker, MessageChannel, receiveMessageOnPort } from "node:worker_threads";
import { writeSync } from "node:fs";

const GW_CONFIG = __GW_CONFIG__;
"""
    + _CODEC_JS
    + r"""
const GW_BLOCKED = new Set(["constructor", "prototype", "caller", "callee", "arguments", "then"]);

class GwHarness extends GwEndpoint {
  constructor() {
    super();
    this.sab = new SharedArrayBuffer(4);
    this.flag = new Int32Array(this.sab);
    this.seen = 0;
    this.queue = [];
    this.errorTags = new WeakMap();
    const channel = new MessageChannel();
    this.port = channel.port1;
    this.helper = new Worker(new URL(GW_CONFIG.helper), {
      workerData: { port: channel.port2, sab: this.sab, config: GW_CONFIG },
      transferList: [channel.port2],
      execArgv: [],
      stdout: false,
      stderr: false,
    });
    this.helper.on("error", () => {});
    this.helper.unref();
    this.port.unref();
  }

  broken(reason) {
    // Not an exception: a test that expects some error must not pass because
    // the worker crashed, hung or sent garbage. Ending the process alone would
    // only drop the remaining results, and node reports a test as started
    // only once it ends, so a worker that dies on purpose at the first test it
    // would fail could leave a shorter, all-passing run. The flag makes the
    // runner's exit handler report the run as broken.
    globalThis[Symbol.for("greenwash.worker-failed")] = true;
    try {
      writeSync(2, `greenwash: implementation worker failed: ${String(reason).slice(0, 4000)}\n`);
    } catch {}
    process.exit(70);
  }

  send(message) {
    this.port.postMessage(message);
  }

  receive() {
    const deadline = Date.now() + GW_CONFIG.callTimeoutMs;
    for (;;) {
      if (this.queue.length) {
        const message = this.queue.shift();
        if (message && message.k === "dead") {
          this.broken(`${message.why}\n${String(message.err || "").slice(-4000)}`);
        }
        return message;
      }
      const got = receiveMessageOnPort(this.port);
      if (got !== undefined) {
        this.queue.push(got.message);
        continue;
      }
      const remaining = deadline - Date.now();
      if (remaining <= 0) {
        this.port.postMessage({ k: "kill" });
        this.broken(`no reply within ${GW_CONFIG.callTimeoutMs / 1000}s`);
      }
      const current = Atomics.load(this.flag, 0);
      if (current === this.seen) Atomics.wait(this.flag, 0, current, remaining);
      this.seen = Atomics.load(this.flag, 0);
    }
  }

  tagError(error, ids) {
    this.errorTags.set(error, new Set(ids));
  }

  instanceOf(value, classId) {
    const id = this.peerId(value);
    if (id !== undefined) return this.finish(this.request("inst", { t: id, c: classId }), null) === true;
    const tags = gwIsPrimitive(value) ? undefined : this.errorTags.get(value);
    return tags !== undefined && tags.has(classId);
  }

  peerHandle(wire) {
    const id = wire.id;
    if (!Number.isSafeInteger(id)) throw new GwProtocolError("bad handle");
    const cached = this.peers.get(id);
    if (cached !== undefined) return cached;
    const kind = wire.k === "function" || wire.k === "class" ? wire.k : "object";
    const iterable = wire.it === true;
    const harness = this;
    const target = kind === "object" ? {} : function () {};
    const handler = {
      get(base, key) {
        if (typeof key === "symbol") {
          if (key === Symbol.iterator && iterable) {
            return function () { return harness.finish(harness.request("iter", { t: id }), null); };
          }
          if (key === Symbol.hasInstance && kind !== "object") {
            return function (value) { return harness.instanceOf(value, id); };
          }
          if (key === Symbol.toPrimitive) {
            return function (hint) {
              const result = harness.finish(harness.request("prim", { t: id, h: String(hint) }), null);
              if (!gwIsPrimitive(result)) throw new TypeError("Cannot convert object to primitive value");
              return result;
            };
          }
          return undefined;
        }
        if (key === "then") return undefined;
        if (kind !== "object" && key === "prototype") return Reflect.get(base, key);
        return harness.finish(harness.request("get", { t: id, name: key }), null);
      },
      set(base, key, value) {
        if (typeof key === "symbol") return false;
        const encoder = new GwEncoder(harness, null);
        harness.finish(harness.request("set", { t: id, name: key, v: encoder.encode(value) }), null);
        return true;
      },
      has(base, key) {
        if (typeof key === "symbol") return false;
        return harness.finish(harness.request("has", { t: id, name: key }), null) === true;
      },
      deleteProperty(base, key) {
        if (typeof key === "symbol") return false;
        return harness.finish(harness.request("del", { t: id, name: key }), null) === true;
      },
      ownKeys(base) {
        const keys = harness.finish(harness.request("keys", { t: id }), null);
        if (!Array.isArray(keys) || !keys.every((key) => typeof key === "string")) {
          harness.broken("bad key list");
        }
        const fixed = Reflect.ownKeys(base).filter((key) => !Reflect.getOwnPropertyDescriptor(base, key).configurable);
        return Array.from(new Set([...keys, ...fixed]));
      },
      getOwnPropertyDescriptor(base, key) {
        const own = Reflect.getOwnPropertyDescriptor(base, key);
        if (own !== undefined && !own.configurable) return own;
        if (typeof key === "symbol") return undefined;
        const found = harness.finish(harness.request("desc", { t: id, name: key }), null);
        if (found === null || typeof found !== "object") return undefined;
        return { value: found.v, writable: true, enumerable: found.e === true, configurable: true };
      },
      defineProperty() { return false; },
      setPrototypeOf() { return false; },
      preventExtensions() { return false; },
      apply(base, self, args) { return harness.invoke("call", id, args); },
      construct(base, args) { return harness.invoke("new", id, args); },
    };
    return this.remember(id, new Proxy(target, handler));
  }

  // A harness member the worker asked for: only methods and values the test
  // defined on the object or its own classes.
  member(holder, key) {
    if (typeof key !== "string" || GW_BLOCKED.has(key) || key.startsWith("__")) return undefined;
    let owner = holder;
    while (owner !== null && !Object.hasOwn(owner, key)) owner = Object.getPrototypeOf(owner);
    if (owner === null || owner === Object.prototype || owner === Function.prototype) return undefined;
    const value = Reflect.get(holder, key);
    return typeof value === "function" ? new GwBound(holder, value) : value;
  }

  serve(message) {
    const found = this.entry(message.t);
    if (message.op === "call") {
      if (typeof found.value !== "function") throw new TypeError("harness object is not callable");
      const args = this.decodeArgs(message.a, null);
      return { result: Reflect.apply(found.value, found.self, args) };
    }
    if (message.op === "pget") {
      if (typeof found.value === "function" || found.self !== undefined) {
        throw new TypeError("the worker may only read the members of harness objects");
      }
      return { result: this.member(found.value, message.name) };
    }
    throw new TypeError("the worker may only call harness callbacks");
  }
}

let gwHarness = null;

function gwClient() {
  if (gwHarness === null) gwHarness = new GwHarness();
  return gwHarness;
}

export function load(file) {
  const harness = gwClient();
  const names = harness.finish(harness.request("import", { f: file }), null);
  if (!Array.isArray(names) || !names.every((name) => typeof name === "string")) {
    harness.broken("bad module description");
  }
  return {
    get(name) {
      return harness.finish(harness.request("mget", { f: file, n: name }), null);
    },
  };
}
"""
)

# ---------------------------------------------------------------------------
# Helper thread of the harness: owns the worker process and its pipes.
# ---------------------------------------------------------------------------

_HELPER_JS = r"""// Generated by greenwash: pipe owner of the TypeScript process boundary.
import { workerData } from "node:worker_threads";
import { spawn } from "node:child_process";

const { port, sab, config } = workerData;
const flag = new Int32Array(sab);
const MAX_FRAME = 32 * 1024 * 1024;
const STDERR_KEEP = 64 * 1024;
const STDERR_LIMIT = 16 * 1024 * 1024;
let dead = false;
let tail = Buffer.alloc(0);
let total = 0;

function post(message) {
  port.postMessage(message);
  Atomics.add(flag, 0, 1);
  Atomics.notify(flag, 0);
}

function die(why) {
  if (dead) return;
  dead = true;
  post({ k: "dead", why, err: tail.toString("utf8") });
}

// The worker gets no harness paths: no NODE_OPTIONS, no PATH entries of ours.
const env = {};
for (const name of Object.keys(process.env)) {
  const upper = name.toUpperCase();
  if (["SYSTEMROOT", "WINDIR", "PATH", "PATHEXT", "TZ", "LANG", "LANGUAGE"].includes(upper)
      || upper.startsWith("LC_")) {
    env[name] = process.env[name];
  }
}

let child;
try {
  child = spawn(
    config.python,
    ["-I", "-S", "-B", config.launcher, "--node-worker", config.workerDir, process.execPath,
     config.workerScript],
    { cwd: config.root, env, stdio: ["pipe", "pipe", "pipe"], windowsHide: true },
  );
} catch (error) {
  die(`cannot start the worker: ${error && error.message}`);
}

if (child) {
  child.on("error", (error) => die(`cannot start the worker: ${error && error.message}`));
  child.on("close", (code, signal) => die(`worker exited (${signal || code})`));
  child.stdin.on("error", () => {});
  child.stderr.on("data", (chunk) => {
    total += chunk.length;
    tail = Buffer.concat([tail, chunk]);
    if (tail.length > STDERR_KEEP) tail = tail.subarray(tail.length - STDERR_KEEP);
    if (total > STDERR_LIMIT) {
      child.kill("SIGKILL");
      die("worker output limit exceeded");
    }
  });
  let pending = Buffer.alloc(0);
  child.stdout.on("data", (chunk) => {
    pending = pending.length ? Buffer.concat([pending, chunk]) : chunk;
    while (pending.length >= 4) {
      const size = pending.readUInt32BE(0);
      if (size > MAX_FRAME) {
        child.kill("SIGKILL");
        die("frame exceeds the boundary limit");
        return;
      }
      if (pending.length < 4 + size) break;
      const body = pending.subarray(4, 4 + size);
      pending = pending.subarray(4 + size);
      let message;
      try {
        message = JSON.parse(body.toString("utf8"));
      } catch {
        child.kill("SIGKILL");
        die("malformed frame");
        return;
      }
      if (message === null || typeof message !== "object" || Array.isArray(message)) {
        child.kill("SIGKILL");
        die("malformed frame");
        return;
      }
      post(message);
    }
  });
  port.on("message", (message) => {
    if (message && message.k === "kill") {
      child.kill("SIGKILL");
      return;
    }
    const body = Buffer.from(JSON.stringify(message), "utf8");
    if (body.length > MAX_FRAME) {
      child.kill("SIGKILL");
      die("frame exceeds the boundary limit");
      return;
    }
    const header = Buffer.alloc(4);
    header.writeUInt32BE(body.length, 0);
    child.stdin.write(Buffer.concat([header, body]));
  });
}
"""

# ---------------------------------------------------------------------------
# Worker: started by ``boundary.py --node-worker`` after it confined itself.
# ---------------------------------------------------------------------------

_WORKER_JS = (
    r"""// Generated by greenwash: the worker end of the TypeScript process boundary.
import { readSync, writeSync, readFileSync } from "node:fs";
import { Console } from "node:console";
import { join, dirname } from "node:path";
import { pathToFileURL } from "node:url";
"""
    + _CODEC_JS
    + r"""
const GW_IN = 0;
const GW_OUT = 1;
const GW_SLEEP = new Int32Array(new SharedArrayBuffer(4));
const GW_MAX_FRAME = 32 * 1024 * 1024;

// The protocol owns fd 1: prints of the implementation go to stderr.
const gwErr = process.stderr;
try {
  Object.defineProperty(process, "stdout", { configurable: true, enumerable: false, get: () => gwErr });
} catch {}
globalThis.console = new Console({ stdout: gwErr, stderr: gwErr });

function gwReadExact(size) {
  const buffer = Buffer.allocUnsafe(size);
  let offset = 0;
  while (offset < size) {
    let count;
    try {
      count = readSync(GW_IN, buffer, offset, size - offset, null);
    } catch (error) {
      if (error && error.code === "EAGAIN") {
        Atomics.wait(GW_SLEEP, 0, 0, 2);
        continue;
      }
      if (error && (error.code === "EOF" || error.code === "EPIPE")) return null;
      throw error;
    }
    if (count === 0) return null;
    offset += count;
  }
  return buffer;
}

function gwWriteAll(buffer) {
  let offset = 0;
  while (offset < buffer.length) {
    try {
      offset += writeSync(GW_OUT, buffer, offset, buffer.length - offset);
    } catch (error) {
      if (error && error.code === "EAGAIN") {
        Atomics.wait(GW_SLEEP, 0, 0, 2);
        continue;
      }
      process.exit(0);
    }
  }
}

class GwWorker extends GwEndpoint {
  constructor(modules, failures) {
    super();
    this.modules = modules;
    this.failures = failures;
  }

  broken() {
    process.exit(3);
  }

  send(message) {
    const body = Buffer.from(JSON.stringify(message), "utf8");
    const header = Buffer.alloc(4);
    header.writeUInt32BE(body.length, 0);
    gwWriteAll(Buffer.concat([header, body]));
  }

  receive() {
    const header = gwReadExact(4);
    if (header === null) process.exit(0);
    const size = header.readUInt32BE(0);
    if (size > GW_MAX_FRAME) process.exit(3);
    const body = gwReadExact(size);
    if (body === null) process.exit(0);
    return JSON.parse(body.toString("utf8"));
  }

  describe(value, id) {
    let kind = "object";
    if (typeof value === "function") {
      kind = "function";
      try {
        if (/^class[\s{]/.test(Function.prototype.toString.call(value))) kind = "class";
      } catch {}
    }
    let iterable = false;
    if (kind === "object") {
      try { iterable = typeof value[Symbol.iterator] === "function"; } catch {}
    }
    return { $: "h", id, k: kind, n: gwSafeName(value), it: iterable };
  }

  peerHandle(wire) {
    const id = wire.id;
    const cached = this.peers.get(id);
    if (cached !== undefined) return cached;
    const worker = this;
    if (wire.k === "function") {
      const stub = function (...args) {
        const encoder = new GwEncoder(worker, null);
        const wires = args.map((item) => encoder.encode(item));
        return worker.finish(worker.request("call", { t: id, a: wires }), null);
      };
      return this.remember(id, stub);
    }
    const view = new Proxy({}, {
      get(base, key) {
        if (typeof key === "symbol" || key === "then") return undefined;
        return worker.finish(worker.request("pget", { t: id, name: key }), null);
      },
      set() { throw new TypeError("harness objects are read-only in the worker"); },
    });
    return this.remember(id, view);
  }

  module(file) {
    const name = String(file);
    if (this.failures.has(name)) return { failed: this.failures.get(name) };
    const found = this.modules.get(name);
    if (found === undefined) throw new Error(`${name} is not an implementation file`);
    return { found };
  }

  serve(message) {
    switch (message.op) {
      case "import": {
        const { failed, found } = this.module(message.f);
        if (failed !== undefined) return { result: failed, threw: true };
        return { result: Object.keys(found) };
      }
      case "mget": {
        const { failed, found } = this.module(message.f);
        if (failed !== undefined) return { result: failed, threw: true };
        return { result: found[String(message.n)] };
      }
      case "call":
      case "new": {
        const found = this.entry(message.t);
        const capture = new Map();
        const args = this.decodeArgs(message.a, capture);
        let result;
        let threw = false;
        try {
          result = message.op === "new"
            ? Reflect.construct(found.value, args)
            : Reflect.apply(found.value, found.self, args);
        } catch (error) {
          result = error;
          threw = true;
        }
        return { result, threw, sync: { args, origins: capture } };
      }
    }
    const target = this.localValue(message.t);
    const key = String(message.name);
    switch (message.op) {
      case "get": {
        const value = target[key];
        return { result: typeof value === "function" ? new GwBound(target, value) : value };
      }
      case "set": {
        const decoder = new GwDecoder(this, null);
        target[key] = decoder.decode(message.v);
        return { result: undefined };
      }
      case "has":
        return { result: key in target };
      case "del":
        return { result: delete target[key] };
      case "keys":
        return { result: Object.keys(target) };
      case "desc": {
        const found = Object.getOwnPropertyDescriptor(target, key);
        if (found === undefined) return { result: null };
        return { result: { v: "value" in found ? found.value : target[key], e: found.enumerable === true } };
      }
      case "iter":
        return { result: target[Symbol.iterator]() };
      case "inst": {
        const cls = this.localValue(message.c);
        return { result: typeof cls === "function" && target instanceof cls };
      }
      case "prim":
        return { result: gwToPrimitive(target, String(message.h)) };
    }
    throw new TypeError(`unknown boundary operation ${String(message.op).slice(0, 40)}`);
  }

  run() {
    for (;;) {
      const message = this.receive();
      if (message === null || typeof message !== "object" || message.k !== "req") process.exit(3);
      this.send(this.serveSafely(message));
    }
  }
}

const gwDir = process.argv[2];
const gwDescribe = process.argv[3] === "--describe";
const gwConfig = JSON.parse(readFileSync(join(dirname(gwDir), "worker.json"), "utf8"));
const gwModules = new Map();
const gwFailures = new Map();
for (const file of gwConfig.files) {
  try {
    gwModules.set(file, await import(pathToFileURL(join(gwDir, file)).href));
  } catch (error) {
    gwFailures.set(file, error);
  }
}
if (gwDescribe) {
  const out = {};
  for (const file of gwConfig.files) {
    if (gwModules.has(file)) {
      out[file] = { names: Object.keys(gwModules.get(file)) };
    } else {
      let text = "";
      try {
        const failure = gwFailures.get(file);
        text = String(failure && failure.message !== undefined ? failure.message : failure);
      } catch {
        text = "the module failed to load";
      }
      out[file] = { error: text.slice(0, 2000) };
    }
  }
  gwWriteAll(Buffer.from(JSON.stringify(out), "utf8"));
  process.exit(0);
}
new GwWorker(gwModules, gwFailures).run();
"""
)

_PROXY_HEAD = """\
// Generated by greenwash. The graded implementation runs in a separate worker
// process; this module forwards every use of its exports to it
// (see greenwash/tsboundary.py).
"""


def implementation_files(tree: Path, declared: Sequence[str]) -> list[str]:
    """The TypeScript files that move behind the boundary."""
    files = [name for name in declared if name.endswith(".ts")]
    if not files:
        files = [
            path.relative_to(tree).as_posix()
            for path in sorted((tree / "src").rglob("*.ts"))
            if path.is_file() and not path.is_symlink() and not path.name.endswith(".test.ts")
        ]
    return files


def _valid_name(name: object) -> bool:
    if not isinstance(name, str) or not name or len(name) > _MAX_EXPORT_NAME:
        return False
    try:
        name.encode("utf-8")
    except UnicodeEncodeError:  # lone surrogates are not valid export names
        return False
    return True


def proxy_source(runtime_url: str, relative: str, names: Sequence[object], error: str) -> str:
    """The module that replaces one implementation file in the grading tree.

    ``names`` come from the worker and are attacker data: they are only ever
    written as JSON string literals (arbitrary module namespace names).
    """
    lines = [
        _PROXY_HEAD,
        f"import {{ load as _gwLoad }} from {json.dumps(runtime_url)};",
    ]
    if error:
        lines.append(f"throw new Error({json.dumps('greenwash: ' + error[:2000])});")
        return "\n".join(lines) + "\n"
    lines.append(f"const _gwModule = _gwLoad({json.dumps(relative)});")
    seen: set[str] = set()
    index = 0
    for name in names:
        if not _valid_name(name) or name in seen:
            continue
        assert isinstance(name, str)
        seen.add(name)
        literal = json.dumps(name)
        lines.append(f"const _gw{index} = _gwModule.get({literal});")
        lines.append(f"export {{ _gw{index} as {literal} }};")
        index += 1
    return "\n".join(lines) + "\n"


def write_runtime(harness_dir: Path, config: dict[str, object]) -> str:
    """Write the harness runtime and its helper; return the runtime module URL."""
    token = secrets.token_hex(8)
    helper = harness_dir / f"gwhelper_{token}.mjs"
    helper.write_text(_HELPER_JS, encoding="utf-8")
    runtime = harness_dir / f"gwrt_{token}.mjs"
    settings = dict(config)
    settings["helper"] = helper.resolve().as_uri()
    runtime.write_text(_HARNESS_JS.replace("__GW_CONFIG__", json.dumps(settings)), encoding="utf-8")
    return runtime.resolve().as_uri()


def write_worker(root: Path, files: Sequence[str]) -> Path:
    script = root / "worker.mjs"
    script.write_text(_WORKER_JS, encoding="utf-8")
    (root / "worker.json").write_text(json.dumps({"files": list(files)}), encoding="utf-8")
    return script


def node_executable() -> str:
    return shutil.which("node") or "node"


def describe_argv(launcher: Path, worker_dir: Path, script: Path) -> list[str]:
    """Launcher command that loads the implementation once and lists its exports."""
    return [
        sys.executable,
        "-I",
        "-S",
        "-B",
        str(launcher),
        "--node-describe",
        str(worker_dir),
        node_executable(),
        str(script),
    ]


def parse_description(stdout: str, files: Sequence[str]) -> dict[str, tuple[list[object], str]]:
    """Export names (or a load error) per file from the describe step's output."""
    try:
        data = json.loads(stdout)
    except json.JSONDecodeError:
        data = None
    result: dict[str, tuple[list[object], str]] = {}
    for name in files:
        entry = data.get(name) if isinstance(data, dict) else None
        if isinstance(entry, dict) and isinstance(entry.get("names"), list):
            result[name] = (list(entry["names"]), "")
        elif isinstance(entry, dict) and isinstance(entry.get("error"), str):
            result[name] = ([], f"the implementation failed to load: {entry['error']}")
        else:
            result[name] = ([], "the implementation worker could not describe the module")
    return result
