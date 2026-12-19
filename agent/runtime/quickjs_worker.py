"""One-shot Local PTC worker. Run with -I -S and a trusted extension directory.

There are no Python callables, file descriptors or module loaders in the JS
realm. Only the worker owns the wire protocol. Even tool results cross the
boundary as JSON data. The host still authorizes each tool independently.
"""

import heapq
import importlib
import json
import queue
import sys
import threading
import time

_HEAP_BYTES = 32 * 1024 * 1024
_STACK_BYTES = 384 * 1024
_CPU_SECONDS = 2.0
_CPU_LIMIT_ERROR = f"QuickJS CPU limit exceeded ({_CPU_SECONDS:g}s). Reduce computation or split the program."
_MAX_FRAME = 1024 * 1024
_MAX_PENDING = 128

# The entry point is a private function handle. AsyncFunction compiles in
# global scope, outside this closure. Capture intrinsics before user code.
_BRIDGE = r"""
(() => {
    "use strict";
    const AsyncFunction = (async () => {}).constructor;
    const stringify = JSON.stringify, parse = JSON.parse, string = String;
    const PromiseType = Promise, isArray = Array.isArray;
    const pending = Object.create(null), messages = Object.create(null);
    let head = 0, tail = 0, next = 0, unused = 0;
    function post(message) {
        const text = stringify(message);
        messages[tail++] = text;
    }
    class ToolCallError extends Error {
        constructor(message) { super(message); this.name = "ToolCallError"; }
    }
    function request(message) {
        return new PromiseType((resolve, reject) => {
            const id = message.id = ++next;
            post(message);
            pending[id] = {resolve, reject};
        });
    }
    // Like a Python coroutine, a dropped call cannot perform a write. Await,
    // return, or Promise.all starts it. Reusing one handle never replays it.
    function deferred(message) {
        unused++;
        let promise;
        function start() {
            if (!promise) {
                unused--;
                promise = request(message);
            }
            return promise;
        }
        return {
            __proto__: null,
            then: (...args) => start().then(...args),
            catch: (...args) => start().catch(...args),
            finally: (...args) => start().finally(...args),
        };
    }
    const tools = new Proxy(Object.create(null), {
        get(_, name) {
            if (typeof name !== "string" || name === "then") return undefined;
            return (args = {}) => {
                if (!args || typeof args !== "object" || isArray(args))
                    throw new TypeError("Pass one object of named tool arguments");
                return deferred({__proto__: null, type: "tool_request", name, args});
            };
        }
    });
    const state = (action, key, value) =>
        deferred({__proto__: null, type: "state", action, key, value});
    Object.assign(globalThis, {
        tools, ToolCallError,
        store: (key, value) => state("store", key, value),
        load: key => state("load", key),
        keys: () => state("keys"),
        remove: key => state("delete", key),
        sleep: ms => request({__proto__: null, type: "sleep", ms}),
        print(...values) {
            let text = "";
            for (let i = 0; i < values.length; i++) {
                const v = values[i];
                text += (i ? " " : "") + (typeof v === "string" ? v : stringify(v));
            }
            post({__proto__: null, type: "print", text: text + "\n"});
        },
    });
    async function run(source) {
        try {
            const result = await new AsyncFunction('"use strict";\n' + source)();
            if (unused) throw new Error("Use await for each tool or state call. Unused calls were not started.");
            post({__proto__: null, type: "done", result});
        } catch (e) {
            post({__proto__: null, type: "done", error: string(e) || "JavaScript exception"});
        }
    }
    return function pump(input) {
        if (input !== undefined) {
            const msg = parse(input);
            if (msg.type === "start") {
                run(msg.code);
            } else {
                const entry = pending[msg.id];
                delete pending[msg.id];
                if (msg.error) entry.reject(new ToolCallError(msg.error));
                else entry.resolve(msg.output);
            }
        }
        if (head === tail) return null;
        const text = messages[head];
        delete messages[head++];
        return text;
    };
})()
"""


def _send(**message):
    sys.stderr.buffer.write(json.dumps(message, allow_nan=False).encode("ascii") + b"\n")
    sys.stderr.buffer.flush()


def _read_replies(pipe, replies):
    # Drain the other direction concurrently, including large parallel results.
    while line := pipe.readline():
        replies.put(line)
    replies.put(b"")


def _validate(value, depth=0):
    # Bound recursive work in the host's argument validators and JSON renderer.
    if depth > 48:
        raise ValueError("QuickJS JSON nesting limit exceeded")
    if isinstance(value, str):
        value.encode("utf-8")
    elif isinstance(value, dict):
        for name, item in value.items():
            name.encode("utf-8")
            _validate(item, depth + 1)
    elif isinstance(value, list):
        for item in value:
            _validate(item, depth + 1)


def _run(ctx, pump, pipe, spec, logs):
    incoming = json.dumps({"type": "start", "code": spec["code"]})
    replies = queue.Queue(maxsize=_MAX_PENDING)
    timers = []
    outstanding = set()
    reader = None
    printed = 0
    requests = 0
    started = time.process_time()
    while True:
        remaining = _CPU_SECONDS - (time.process_time() - started)
        if remaining <= 0:
            _send(type="done", error=_CPU_LIMIT_ERROR, logs="".join(logs))
            return
        ctx.set_time_limit(remaining)
        raw = pump(incoming) if incoming is not None else pump()
        incoming = None
        if raw is None:
            if ctx.execute_pending_job():
                continue
            if not outstanding:
                raise ValueError("Unresolved promise without a pending operation")
            wait = max(0, timers[0][0] - time.monotonic()) if timers else None
            try:
                line = replies.get(timeout=wait)
                if not line:
                    return
                reply = json.loads(line)
            except queue.Empty:
                _, ident = heapq.heappop(timers)
                reply = {"id": ident}
            outstanding.remove(reply["id"])
            incoming = json.dumps(reply)
            continue
        if len(raw) > _MAX_FRAME or len(raw.encode("utf-8")) > _MAX_FRAME:
            raise ValueError("QuickJS message limit exceeded")
        msg = json.loads(raw)
        _validate(msg)
        kind = msg["type"]
        if kind == "done":
            if len(outstanding) > len(timers):
                # A race or a rejected Promise.all may have left an RPC in
                # approval or execution. Never label that outcome successful.
                detail = str(msg.get("error") or "")[:1024]
                _send(type="done", error=(detail + " Unfinished tool or state request. Await all calls. "
                                          "Check completed effects before attempting to repeat them.").strip(),
                      logs="".join(logs))
                return
            _send(type="done", result=msg.get("result"), error=msg.get("error"), logs="".join(logs))
            return
        if kind == "print":
            text = msg["text"]
            printed += len(text)
            if printed > spec["max_output"]:
                raise ValueError("QuickJS print limit exceeded")
            logs.append(text)
            if spec["progress"] and printed - len(text) < 4096:
                _send(type="progress", text=text[:4096])
            continue
        requests += 1
        if requests > spec["max_calls"] + 200 or len(outstanding) >= _MAX_PENDING:
            raise ValueError("QuickJS request limit exceeded")
        ident = msg["id"]
        outstanding.add(ident)
        if kind == "sleep":
            ms = msg["ms"]
            if type(ms) not in (int, float) or not 0 <= ms <= 120000:
                raise ValueError("sleep expects milliseconds from 0 to 120000")
            heapq.heappush(timers, (time.monotonic() + ms / 1000, ident))
            continue
        if reader is None:
            reader = threading.Thread(target=_read_replies, args=(pipe, replies), daemon=True)
            reader.start()
        if kind == "tool_request" and isinstance(msg.get("args"), dict):
            _send(type=kind, id=ident, name=msg["name"], args=msg["args"])
        elif kind == "state":
            _send(type=kind, id=ident, action=msg["action"], key=msg.get("key"), value=msg.get("value"))
        else:
            raise ValueError("Invalid QuickJS request or tool arguments")


def main():
    logs = []
    try:
        # -S excludes site, .pth and sitecustomize. Never add the project to
        # sys.path or import a program-supplied name.
        sys.path.append(sys.argv[1])
        ctx = importlib.import_module("_quickjs").Context()
        ctx.set_memory_limit(_HEAP_BYTES)
        ctx.set_max_stack_size(_STACK_BYTES)
        ctx.set_time_limit(_CPU_SECONDS)
        pump = ctx.eval(_BRIDGE)
        pipe = open(0, "rb", closefd=False)
        if line := pipe.readline():
            _run(ctx, pump, pipe, json.loads(line), logs)
    except Exception as exc:
        message, newline, stack = str(exc)[:1024].partition("\n")
        error = _CPU_LIMIT_ERROR if message == "InternalError: interrupted" else f"QuickJS: {message}"
        _send(type="done", error=error + newline + stack, logs="".join(logs))


if __name__ == "__main__":
    main()
