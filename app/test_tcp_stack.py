"""Tests for tcp_stack.py over two FakeStacks wired to each other.

Run:  ../.venv/bin/python test_tcp_stack.py     (from app/)
Exits non-zero on the first failing check.
"""

import random
import sys
import threading
import time

from tcp_stack import (ACK, FIN, PSH, SYN, TcpServer, build_segment,
                       mss_option, parse_segment)

SERVER_IP = "169.254.42.1"
CLIENT_IP = "169.254.42.2"
CLIENT_PORT = 40000


class FakeStack:
    """Just the contract tcp_stack relies on: .ip, add_protocol,
    remove_protocol, send_ip. send_ip delivers the payload to the peer
    stack's protocol handler, from the receiver's point of view."""

    def __init__(self, ip, drop_rate=0.0, seed=0):
        self.ip = ip
        self.handlers = {}
        self.peer = None
        self.drop_rate = drop_rate
        self._rng = random.Random(seed)
        self._lock = threading.Lock()

    def add_protocol(self, number, handler):
        self.handlers[number] = handler

    def remove_protocol(self, number):
        self.handlers.pop(number, None)

    def send_ip(self, protocol, dst_ip, payload):
        with self._lock:
            drop = self._rng.random() < self.drop_rate
        if drop:
            return True
        peer = self.peer
        handler = peer.handlers.get(protocol) if peer is not None else None
        if handler is not None:
            handler(self.ip, dst_ip, payload)
        return True


def wire(a: FakeStack, b: FakeStack) -> None:
    a.peer = b
    b.peer = a


class TestClient:
    """A raw TCP client built on tcp_stack's build/parse helpers, with its
    own retransmission so lossy tests work in both directions."""

    RTO = 0.3

    def __init__(self, stack, server_ip, server_port, window=65535):
        self.stack = stack
        self.my_ip = stack.ip
        self.server_ip = server_ip
        self.server_port = server_port
        self.window = window
        self.isn = 1000
        self.snd_nxt = self.isn
        self.snd_una = self.isn
        self.rcv_nxt = None
        self.peer_wnd = 65535
        self.buf = bytearray()
        self.fin_received = False
        self.established = threading.Event()
        self.cond = threading.Condition()
        self.unacked = {}   # seq -> [end_seq, payload, kind, last_sent]
        self._stop = threading.Event()
        stack.add_protocol(6, self._handler)
        self._rt = threading.Thread(target=self._rt_loop, daemon=True)
        self._rt.start()

    # -- wire side ---------------------------------------------------------

    def _send(self, flags, payload=b"", options=b"", seq=None):
        seq = self.snd_nxt if seq is None else seq
        ack = self.rcv_nxt or 0
        if self.rcv_nxt is not None:
            flags |= ACK
        seg = build_segment(self.my_ip, self.server_ip, CLIENT_PORT,
                            self.server_port, seq, ack, flags,
                            window=self.window, payload=payload,
                            options=options)
        self.stack.send_ip(6, self.server_ip, seg)

    def _handler(self, src_ip, dst_ip, payload):
        seg = parse_segment(payload)
        reply_ack = False
        with self.cond:
            if seg.window:
                self.peer_wnd = seg.window
            if seg.flags & ACK:
                # Drop entries whose end is <= ack (test seq numbers never wrap).
                done = [s for s, v in self.unacked.items() if v[0] <= seg.ack]
                for s in done:
                    del self.unacked[s]
                if seg.ack > self.snd_una:
                    self.snd_una = seg.ack
                self.cond.notify_all()
            if (seg.flags & SYN) and (seg.flags & ACK):
                self.rcv_nxt = (seg.seq + 1) & 0xFFFFFFFF
                self.established.set()
                reply_ack = True
            elif seg.payload or (seg.flags & FIN):
                data = seg.payload
                seq = seg.seq
                if self.rcv_nxt is not None and seq < self.rcv_nxt:
                    skip = self.rcv_nxt - seq
                    data = data[skip:] if skip <= len(data) else b""
                    seq = self.rcv_nxt
                if self.rcv_nxt is not None and seq == self.rcv_nxt and data:
                    self.buf += data
                    self.rcv_nxt += len(data)
                reply_ack = True
                if seg.flags & FIN and self.rcv_nxt is not None and \
                        seq + len(data) == self.rcv_nxt:
                    self.rcv_nxt += 1
                    self.fin_received = True
                self.cond.notify_all()
        if reply_ack:
            with self.cond:
                seq_now = self.snd_nxt
            self._send(0, seq=seq_now)

    def _rt_loop(self):
        while not self._stop.wait(0.05):
            now = time.monotonic()
            due = []
            with self.cond:
                for seq, v in self.unacked.items():
                    if now - v[3] >= self.RTO:
                        v[3] = now
                        due.append((seq, v))
            for seq, v in due:
                kind = v[2]
                if kind == "syn":
                    self._send(SYN, options=mss_option(), seq=seq)
                elif kind == "fin":
                    self._send(FIN, seq=seq)
                else:
                    self._send(PSH, v[1], seq=seq)

    # -- API used by the tests ----------------------------------------------

    def connect(self, timeout=5.0):
        with self.cond:
            self.unacked[self.isn] = [(self.isn + 1) & 0xFFFFFFFF, b"", "syn",
                                      time.monotonic()]
            self.snd_nxt = self.isn + 1
        self._send(SYN, options=mss_option(), seq=self.isn)
        if not self.established.wait(timeout):
            raise TimeoutError("handshake did not complete")

    def send_data(self, data: bytes):
        offset = 0
        while offset < len(data):
            with self.cond:
                while (self.snd_nxt - self.snd_una) >= self.peer_wnd:
                    self.cond.wait(timeout=0.5)
                size = min(1000, self.peer_wnd - (self.snd_nxt - self.snd_una),
                           len(data) - offset)
                chunk = data[offset:offset + size]
                seq = self.snd_nxt
                self.unacked[seq] = [(seq + len(chunk)) & 0xFFFFFFFF, chunk,
                                     "data", time.monotonic()]
                self.snd_nxt += len(chunk)
                offset += size
            self._send(PSH, chunk, seq=seq)

    def recv_exact(self, n: int, timeout=30.0) -> bytes:
        deadline = time.monotonic() + timeout
        with self.cond:
            while len(self.buf) < n:
                left = deadline - time.monotonic()
                if left <= 0:
                    raise TimeoutError(f"got {len(self.buf)}/{n} bytes")
                self.cond.wait(timeout=left)
            out = bytes(self.buf[:n])
            del self.buf[:n]
            return out

    def send_fin(self):
        with self.cond:
            seq = self.snd_nxt
            self.unacked[seq] = [(seq + 1) & 0xFFFFFFFF, b"", "fin",
                                 time.monotonic()]
            self.snd_nxt += 1
        self._send(FIN, seq=seq)

    def wait_fin(self, timeout=5.0):
        deadline = time.monotonic() + timeout
        with self.cond:
            while not self.fin_received:
                left = deadline - time.monotonic()
                if left <= 0:
                    raise TimeoutError("server FIN not received")
                self.cond.wait(timeout=left)

    def close(self):
        self._stop.set()
        self.stack.remove_protocol(6)


def check(name, fn):
    fn()
    print(f"[PASS] {name}")


def main():
    server_stack = FakeStack(SERVER_IP, seed=1)
    client_stack = FakeStack(CLIENT_IP, seed=2)
    wire(server_stack, client_stack)

    server = TcpServer(server_stack)
    listener_lcs = server.listen(55555)
    listener_nim = server.listen(55556)   # two ports at once must work

    client = TestClient(client_stack, SERVER_IP, 55555)
    accepted = {}

    def do_accept():
        accepted["conn"] = listener_lcs.accept(timeout=5.0)

    # (1) handshake
    t = threading.Thread(target=do_accept, daemon=True)
    t.start()
    client.connect(timeout=5.0)
    t.join(timeout=5.0)
    conn = accepted.get("conn")
    assert conn is not None, "accept did not return"
    assert conn.peer == (CLIENT_IP, CLIENT_PORT), conn.peer
    assert conn.local_port == 55555
    check("1 handshake (55555, with 55556 also listening)", lambda: None)

    # (2) client -> server data
    msg = b"hello nx2 lcs " * 100          # 1400 bytes, crosses one segment
    client.send_data(msg)
    got = b""
    while len(got) < len(msg):
        chunk = conn.recv(len(msg) - len(got))
        assert chunk, "server recv returned b'' early"
        got += chunk
    assert got == msg
    check("2 client -> server data", lambda: None)

    # (3) server -> client 200 KB with 10% random drop on both stacks
    server_stack.drop_rate = 0.10
    client_stack.drop_rate = 0.10
    payload = bytes((i * 7 + 3) & 0xFF for i in range(200_000))
    send_err = {}

    def do_send():
        try:
            conn.sendall(payload)
        except Exception as exc:            # noqa: BLE001
            send_err["e"] = exc

    t0 = time.monotonic()
    ts = threading.Thread(target=do_send, daemon=True)
    ts.start()
    received = client.recv_exact(len(payload), timeout=60.0)
    ts.join(timeout=10.0)
    assert "e" not in send_err, send_err.get("e")
    assert received == payload, "payload mismatch after lossy transfer"
    elapsed = time.monotonic() - t0
    check(f"3 server -> client 200KB @10% drop ({elapsed:.1f}s)", lambda: None)
    server_stack.drop_rate = 0.0
    client_stack.drop_rate = 0.0

    # (4) FIN: client closes its side, server recv sees b"", server close
    #     sends its own FIN which the client observes.
    client.send_fin()
    assert conn.recv(16) == b"", "server did not see EOF after client FIN"
    conn.close()
    client.wait_fin(timeout=5.0)
    check("4 FIN both directions", lambda: None)

    client.close()
    server.close()
    print("ALL TESTS PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
