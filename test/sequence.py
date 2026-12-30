#!/usr/bin/env python3
"""test/sequence.py <port> [<gate port> <key file>] -- examples/sequence.py as a client sees it; test/run.sh starts it
(--steps a,b,c --seconds 0.2 --name t). With a gate, the last check goes through it."""
import base64
import hashlib
import hmac
import json
import os
import socket
import struct
import sys
import time

fails = 0


def check(what, ok, more=""):
    global fails
    print("  %s %s%s" % ("ok  " if ok else "FAIL", what, "" if ok else "  " + str(more)))
    fails += not ok


class Client:
    def __init__(self, port, head=b"", first=None):
        self.s = socket.create_connection(("127.0.0.1", port), timeout=5)
        self.f = self.s.makefile("rb")
        self.events, self.n = [], 0
        if first:
            first(self)
        key = base64.b64encode(os.urandom(16))
        self.s.sendall(b"GET / HTTP/1.1\r\nHost: x\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Version: 13\r\nSec-WebSocket-Key: " + key + b"\r\n" + head + b"\r\n")
        self.status = self.f.readline().decode().strip()
        while self.f.readline() not in (b"\r\n", b""):
            pass

    def send(self, data, op=0x81):
        n, mask = len(data), os.urandom(4)
        size = bytes([128 | n]) if n < 126 else b"\xfe" + struct.pack(">H", n)
        self.s.sendall(bytes([op]) + size + mask + bytes(c ^ mask[i % 4] for i, c in enumerate(data)))

    def frame(self):
        a, n = self.f.read(2)
        n = n if n < 126 else struct.unpack(">H", self.f.read(2))[0] if n == 126 else struct.unpack(">Q", self.f.read(8))[0]
        return a & 15, self.f.read(n)

    def hear(self):
        op, data = self.frame()
        m = json.loads(data)
        if m.get("method") == "witness/event":
            self.events.append(m["params"])
        return m

    def ask(self, method):
        self.n += 1
        self.send(json.dumps({"jsonrpc": "2.0", "id": self.n, "method": method}).encode())
        while True:
            m = self.hear()
            if m.get("id") == self.n:
                return m.get("result", m.get("error"))

    def until(self, address):
        while True:
            self.hear()
            if self.events and self.events[-1]["address"] == address:
                return self.events[-1]


port = int(sys.argv[1])
c = Client(port)
check("a WebSocket, and initialize", c.status.startswith("HTTP/1.1 101") and c.ask("initialize") == {"name": "t", "version": "0.1.0", "schema": 1}, c.status)

c.until("running:t/round")
c.events.clear()
c.until("running:t/round")
says = [e["address"] for e in c.events]
check("a round: the steps in their order, each ended before the next, and again",
      says == ["terminal:t/stdout", "running:t/a", "completed:t/a", "running:t/b", "completed:t/b", "running:t/c", "completed:t/c", "completed:t/round", "running:t/round"], says)
seqs = [e["sequence"] for e in c.events]
check("sequence goes up by one", seqs == list(range(seqs[0], seqs[0] + len(seqs))), seqs)

c.until("running:t/b")
got = c.ask("stop")
check("stop: answered with where it stands", got["state"] == "stopped" and got["step"] == "b", got)
snap = c.ask("snapshot")
check("...and the snapshot has the runs that are open: the round, the step, the stop", [r["address"] for r in snap["runs"]] == ["running:t/round", "running:t/b", "running:t/stopped"], snap)
time.sleep(0.6)
c.events.clear()
check("...and nothing goes on, three steps long", c.ask("stop") == got and not c.events, c.events)
got = c.ask("step")
check("step: that step ends, the next begins, and it is still stopped", got["step"] == "c" and got["state"] == "stopped" and [e["address"] for e in c.events] == ["completed:t/b", "running:t/c"], (got, c.events))
c.events.clear()
got2 = c.ask("step")
check("...over the end of a round too", got2["step"] == "a" and got2["round"] == got["round"] + 1, got2)
d = Client(port)
c.events.clear()
got = d.ask("resume")
c.until("running:t/b")
says = [e["address"] for e in c.events]
check("resume, by another: everyone hears it, and it goes on", got["state"] == "running" and says == ["completed:t/stopped", "completed:t/a", "running:t/b"], says)
got = c.ask("step")
check("step while it runs is refused, and says why", got.get("code") == -32000 and "stop it first" in got["message"], got)
check("a method there is not: an error, and the connection stays", c.ask("nonsense")["code"] == -32601 and c.ask("state")["state"] == "running")

c.send(b"{nonsense")
while "error" not in (m := c.hear()):
    pass
check("not JSON: said", m["error"]["code"] == -32700, m)
c.send(b'{"jsonrpc":"2.0","id":"p",', op=0x01)
c.send(b"hi", op=0x89)
c.send(b'"method":"state"}', op=0x80)
pong, m = False, {}
while m.get("id") != "p":
    op, data = c.frame()
    pong |= op == 10 and data == b"hi"
    m = json.loads(data) if op == 1 else {}
check("a request in two pieces with a ping between", pong and m["result"]["state"] == "running", m)

check("a page (an Origin) is refused", Client(port, b"Origin: http://127.0.0.1:4001\r\n").status.startswith("HTTP/1.1 403"))
s = socket.create_connection(("127.0.0.1", port), timeout=5)
s.sendall(b"GET / HTTP/1.1\r\nHost: x\r\n\r\n")
check("a plain request: 426", s.recv(100).startswith(b"HTTP/1.1 426"))
d.s.close()
check("one that leaves does not stop the others", c.ask("state")["state"] == "running")

if len(sys.argv) > 2:
    gate, key = int(sys.argv[2]), bytes.fromhex(open(sys.argv[3]).read().strip())

    def challenge(self):
        self.s.sendall(b"ZOOZVE/2 " + b"ab" * 16 + b"\r\n")
        want = hmac.new(key, b"zoozve/2 %s 127.0.0.1:%d" % (b"ab" * 16, gate), hashlib.sha256).hexdigest()
        self.answered = self.f.readline().decode().strip() == "ZOOZVE/2 OK " + want

    g = Client(gate, first=challenge)
    check("behind a gate: the same, after the challenge", g.answered and g.ask("stop")["state"] == "stopped" and c.ask("state")["state"] == "stopped")
sys.exit(fails > 0)
