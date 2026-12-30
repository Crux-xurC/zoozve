#!/usr/bin/env python3
"""examples/sequence.py [--port 18081] [--name sequence] [--steps ask,make,send] [--seconds 1] [--stopped]
-- the smallest server of signals: the steps, one after another, again and again, until it is told to stop.
For trying a picture that moves (Tezcatl's activity_map) and a panel that stops it. Standard library only.

A WebSocket on 127.0.0.1, JSON-RPC 2.0 text frames. A connection with an Origin (a web page) is refused:
pages come through Tezcatl's relay, which checks theirs.

It says what happens as witness does (its docs/protocol.md, schema 1), {"method": "witness/event", "params": ...}:

    running:<name>/round    completed:<name>/round      once through all the steps
    running:<name>/ask      completed:<name>/ask        each step
    running:<name>/stopped  completed:<name>/stopped    as long as it is stopped
    terminal:<name>/stdout                              a line a round, "round 3"

It takes: initialize, snapshot (as witness), and

    stop      the step under way waits where it is (its run stays open)
    resume    it goes on, for the time it had left
    step      while stopped: that step ends, the next begins, and waits
    state     nothing is changed

Each of the four answers {"state": "running" | "stopped", "round": 3, "step": "make"}, as it is then."""
import argparse
import asyncio
import base64
import datetime
import hashlib
import json
import re
import signal
import struct
import sys

GUID = b"258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
FRAME_MAX = 65536      # a request is short
BEHIND_MAX = 1 << 20   # a reader this far behind is let go
OWN = ("round", "stopped")


class Refused(Exception):
    """a request that is not done: its JSON-RPC code, and why"""

    def __init__(self, code, why):
        super().__init__(why)
        self.code = code


class Sequence:
    """the steps, and what was said of them"""

    def __init__(self, name, steps, seconds, tell):
        self.name, self.steps, self.seconds, self.tell = name, steps, seconds, tell
        self.sequence = self.round = 0
        self.step = steps[0]
        self.stopped = self.skip = False
        self.open, self.lines = {}, []   # step -> its running event; the last lines
        self.changed, self.begun = asyncio.Event(), asyncio.Event()

    def event(self, kind, path, **more):
        self.sequence += 1
        now = datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="milliseconds")
        e = {"schema": 1, "sequence": self.sequence, "time": now.replace("+00:00", "Z"), "kind": kind,
             "source": self.name, "address": "%s:%s/%s" % (kind, self.name, path), **more}
        self.tell({"jsonrpc": "2.0", "method": "witness/event", "params": e})
        return e

    def begin(self, step):
        self.open[step] = self.event("running", step, step=step, run_id="r%d" % (self.sequence + 1))

    def end(self, step):
        self.event("completed", step, step=step, run_id=self.open.pop(step)["run_id"])

    async def run(self):
        while True:
            self.round += 1
            self.begin("round")
            self.lines = (self.lines + ["round %d" % self.round])[-200:]
            self.event("terminal", "stdout", run_id=self.open["round"]["run_id"], stream="stdout", lines=self.lines[-1:])
            for self.step in self.steps:
                self.begin(self.step)
                self.begun.set()
                await self.lasting()
                self.end(self.step)
            self.end("round")

    async def lasting(self):
        """as long as a step takes, not counting the time it is stopped"""
        clock, left = asyncio.get_running_loop().time, self.seconds
        while not self.skip:
            self.changed.clear()
            since = clock()
            try:
                await asyncio.wait_for(self.changed.wait(), None if self.stopped else left)
            except asyncio.TimeoutError:
                return
            # (what was waited for is over: was it running until now?)
            if self.stopped and not self.skip:
                left = max(0.0, left - (clock() - since))
        self.skip = False

    def state(self):
        return {"state": "stopped" if self.stopped else "running", "round": self.round, "step": self.step}

    async def answer(self, method):
        if method == "initialize":
            return {"name": self.name, "version": "0.1.0", "schema": 1}
        if method == "snapshot":
            return {"sequence": self.sequence, "runs": sorted(self.open.values(), key=lambda e: e["sequence"]),
                    "terminal": [{"source": self.name, "stream": "stdout", "lines": self.lines}], "mirrors": [],
                    "applications": [{"name": self.name, "mode": "managed", "state": "running"}], "flows": []}
        if method == "stop" and not self.stopped:
            self.stopped = True
            self.begin("stopped")
            self.changed.set()
        elif method == "resume" and self.stopped:
            self.stopped = False
            self.end("stopped")
            self.changed.set()
        elif method == "step":
            if not self.stopped:
                raise Refused(-32000, "it is running: stop it first")
            self.begun.clear()
            self.skip = True
            self.changed.set()
            await self.begun.wait()
        elif method not in ("stop", "resume", "state"):
            raise Refused(-32601, "no such method: %s" % method)
        return self.state()


async def reply(seq, text):
    """a request's text -> its answer, or None for a notification"""
    ident, asked = None, True
    try:
        try:
            q = json.loads(text)
        except ValueError:
            raise Refused(-32700, "not JSON") from None
        if not isinstance(q, dict) or q.get("jsonrpc") != "2.0" or not isinstance(q.get("method"), str):
            raise Refused(-32600, "not a JSON-RPC 2.0 request")
        ident, asked = q.get("id"), "id" in q
        out = {"result": await seq.answer(q["method"])}
    except Refused as e:
        out = {"error": {"code": e.code, "message": str(e)}}
    return {"jsonrpc": "2.0", "id": ident, **out} if asked else None


# --- the WebSocket (RFC 6455), as much of it as this needs

def frame(op, data):
    n = len(data)
    size = bytes([n]) if n < 126 else b"\x7e" + struct.pack(">H", n) if n < 65536 else b"\x7f" + struct.pack(">Q", n)
    return bytes([0x80 | op]) + size + data


async def message(r, w):
    """the next text; None when it is over"""
    whole = None
    while True:
        a, b = await r.readexactly(2)
        op, n = a & 15, b & 127
        if n > 125:
            n = int.from_bytes(await r.readexactly(2 if n == 126 else 8), "big")
        if not b & 128 or a & 0x70 or n > FRAME_MAX:   # not masked, an extension, too long
            return None
        mask = await r.readexactly(4)
        data = bytes(c ^ mask[i % 4] for i, c in enumerate(await r.readexactly(n)))
        if op == 8:
            w.write(frame(8, data[:2]))
            return None
        if op == 9:
            w.write(frame(10, data))
        elif op == 1 and whole is None or op == 0 and whole is not None:
            whole = (whole or b"") + data
            if len(whole) > FRAME_MAX:
                return None
            if a & 128:
                return whole.decode("utf-8", "replace")
        elif op != 10:
            return None


async def handshake(r, w):
    head = (await asyncio.wait_for(r.readuntil(b"\r\n\r\n"), 5)).split(b"\r\n")
    has = {k.strip().lower(): v.strip() for k, _, v in (line.partition(b":") for line in head[1:])}
    key = has.get(b"sec-websocket-key")
    if b"origin" in has:
        no = b"403 Forbidden"
    elif has.get(b"upgrade", b"").lower() != b"websocket" or not key:
        no = b"426 Upgrade Required"
    else:
        accept = base64.b64encode(hashlib.sha1(key + GUID).digest())
        w.write(b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Accept: " + accept + b"\r\n\r\n")
        return True
    w.write(b"HTTP/1.1 " + no + b"\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
    return False


async def main(a):
    # told to end (Ctrl-C does the same): the connections are closed, and that is all
    asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, asyncio.current_task().cancel)
    readers = set()

    def tell(msg):
        data = frame(1, json.dumps(msg, ensure_ascii=False).encode())
        for w in list(readers):
            if w.transport.get_write_buffer_size() > BEHIND_MAX:
                readers.discard(w)
                w.transport.abort()
            else:
                w.write(data)

    seq = Sequence(a.name, a.steps, a.seconds, tell)

    async def connected(r, w):
        try:
            if await handshake(r, w):
                readers.add(w)
                while (text := await message(r, w)) is not None:
                    out = await reply(seq, text)
                    if out:
                        w.write(frame(1, json.dumps(out, ensure_ascii=False).encode()))
                        await w.drain()
        except (OSError, EOFError, asyncio.LimitOverrunError, asyncio.TimeoutError):
            pass
        finally:
            readers.discard(w)
            w.close()

    if a.stopped:
        await seq.answer("stop")
    await asyncio.start_server(connected, "127.0.0.1", a.port)
    print("sequence: 127.0.0.1:%d %s" % (a.port, " -> ".join(a.steps)), flush=True)
    await seq.run()


def step_names(text):
    steps = text.split(",")
    if any(not re.fullmatch(r"[A-Za-z0-9_.-]+", s) for s in steps) or len(set(steps)) < len(steps) or set(steps) & set(OWN):
        raise argparse.ArgumentTypeError("names of A-Z a-z 0-9 _ . - with commas between, each once, none of them %s" % " or ".join(OWN))
    return steps


def name(text):
    if not re.fullmatch(r"[A-Za-z0-9_.-]+", text):
        raise argparse.ArgumentTypeError("made of A-Z a-z 0-9 _ . -")
    return text


def seconds(text):
    v = float(text)
    if not 0.01 <= v <= 86400:
        raise argparse.ArgumentTypeError("from 0.01 to 86400")
    return v


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="the smallest server of signals: steps again and again, until told to stop")
    ap.add_argument("--port", type=int, default=18081)
    ap.add_argument("--name", type=name, default="sequence")
    ap.add_argument("--steps", type=step_names, default=["ask", "make", "send"])
    ap.add_argument("--seconds", type=seconds, default=1.0, help="how long a step takes")
    ap.add_argument("--stopped", action="store_true", help="begin stopped, at the first step")
    try:
        asyncio.run(main(ap.parse_args()))
    except (KeyboardInterrupt, asyncio.CancelledError):
        pass
    except OSError as e:
        sys.exit("sequence: %s" % e)
