"""Minimal TCP server on top of a userspace IPv4 stack (pokeldn userspace_ip.Stack).

The stack only offers IPv4/UDP/ARP plus a raw protocol hook
(`Stack.add_protocol(6, handler)` / `Stack.send_ip(6, ...)`), so this module
implements just enough TCP for the NX2 Local Updater's two long-lived,
single-client connections:

  * TCP 55555  nn::lcs lobby control   (small request/response messages)
  * TCP 55556  nim content delivery    (small requests, huge responses)

Scope (deliberate simplifications, single client per port at a time):
  * SYN -> SYN+ACK -> ACK handshake, MSS option honoured
  * seq/ack tracking, cumulative ACKs
  * out-of-order segments are dropped and re-ACKed (the peer retransmits)
  * retransmission of unacknowledged data, RTO 400 ms with exponential backoff
  * the peer's advertised window limits bytes in flight; sent data is kept
    per-sequence until ACKed, then discarded (hundreds of MB are fine)
  * FIN in both directions, RST aborts immediately
  * no window scaling, no SACK, no congestion control beyond the peer window

The stack calls the protocol handler on its radio loop, so the handler here
only enqueues the segment; all TCP work happens on this module's own threads.
"""

from __future__ import annotations

import os
import queue
import socket
import struct
import threading
import time
from typing import NamedTuple

PROTO_TCP = 6

FIN = 0x01
SYN = 0x02
RST = 0x04
PSH = 0x08
ACK = 0x10

_HEADER = struct.Struct("!HHIIHHHH")
_MSS = 1400                # payload bytes per segment we send
_RECV_WINDOW = 0xFFFF      # no window scaling: 64 KiB advertised
_RTO_BASE = 0.4            # seconds, doubled per retry (cap _RTO_MAX)
_RTO_MAX = 2.0
_TIMER_TICK = 0.05


def _checksum(data: bytes) -> int:
    if len(data) % 2:
        data += b"\x00"
    total = sum(struct.unpack(f"!{len(data) // 2}H", data))
    while total >> 16:
        total = (total & 0xFFFF) + (total >> 16)
    return ~total & 0xFFFF


def tcp_checksum(src_ip: str, dst_ip: str, segment: bytes) -> int:
    """The checksum value for `segment` (its checksum field is used as-is,
    so pass a zeroed field when computing, the stored field when verifying:
    a valid segment checksums to 0)."""
    pseudo = socket.inet_aton(src_ip) + socket.inet_aton(dst_ip) \
        + struct.pack("!BBH", 0, PROTO_TCP, len(segment))
    return _checksum(pseudo + segment)


def build_segment(src_ip: str, dst_ip: str, src_port: int, dst_port: int,
                  seq: int, ack: int, flags: int, window: int = _RECV_WINDOW,
                  payload: bytes = b"", options: bytes = b"") -> bytes:
    """Build one complete TCP segment (header + payload) with checksum."""
    options = bytes(options)
    if len(options) % 4:
        options += b"\x00" * (4 - len(options) % 4)
    offset = (20 + len(options)) // 4
    header = _HEADER.pack(src_port, dst_port, seq & 0xFFFFFFFF, ack & 0xFFFFFFFF,
                          (offset << 12) | flags, window, 0, 0) + options
    segment = header + bytes(payload)
    csum = tcp_checksum(src_ip, dst_ip, segment)
    return segment[:16] + struct.pack("!H", csum) + segment[18:]


def mss_option(mss: int = _MSS) -> bytes:
    return struct.pack("!BBH", 2, 4, mss)


class TcpSegment(NamedTuple):
    src_port: int
    dst_port: int
    seq: int
    ack: int
    flags: int
    window: int
    options: bytes
    payload: bytes

    @property
    def peer_mss(self) -> int | None:
        opts = self.options
        i = 0
        while i < len(opts):
            kind = opts[i]
            if kind == 0:
                break
            if kind == 1:
                i += 1
                continue
            if i + 1 >= len(opts):
                break
            length = opts[i + 1]
            if length < 2 or i + length > len(opts):
                break
            if kind == 2 and length == 4:
                return struct.unpack_from("!H", opts, i + 2)[0]
            i += length
        return None


def parse_segment(data: bytes) -> TcpSegment:
    """Parse a TCP segment (the IPv4 payload). Raises ValueError if truncated."""
    if len(data) < 20:
        raise ValueError("segment too short")
    src_port, dst_port, seq, ack, off_flags, window, _csum, _urg = \
        _HEADER.unpack_from(data)
    header_len = (off_flags >> 12) * 4
    if header_len < 20 or len(data) < header_len:
        raise ValueError("bad header length")
    return TcpSegment(
        src_port=src_port, dst_port=dst_port, seq=seq, ack=ack,
        flags=off_flags & 0xFF, window=window,
        options=bytes(data[20:header_len]), payload=bytes(data[header_len:]),
    )


def _seq_lt(a: int, b: int) -> bool:
    return 0 < ((b - a) & 0xFFFFFFFF) < 0x80000000


def _seq_leq(a: int, b: int) -> bool:
    return a == b or _seq_lt(a, b)


class _OutSeg:
    __slots__ = ("seq", "data", "kind", "last_sent", "retries")

    def __init__(self, seq: int, data: bytes, kind: str):
        self.seq = seq            # first sequence number
        self.data = data          # payload bytes (b"" for SYN/FIN)
        self.kind = kind          # "syn" | "data" | "fin"
        self.last_sent = 0.0
        self.retries = 0

    @property
    def end(self) -> int:
        n = len(self.data) + (1 if self.kind in ("syn", "fin") else 0)
        return (self.seq + n) & 0xFFFFFFFF


class TcpConn:
    """One established (or establishing) TCP connection. Thread-safe."""

    def __init__(self, server: "TcpServer", peer_ip: str, peer_port: int,
                 local_port: int, isn: int):
        self._server = server
        self.stack = server.stack
        self.peer = (peer_ip, peer_port)
        self.local_port = local_port
        self._iss = isn
        self._snd_una = isn
        self._snd_nxt = isn
        self._peer_wnd = _RECV_WINDOW
        self._peer_mss = _MSS
        self._rcv_nxt: int | None = None
        self._state = "SYN_RCVD"
        self._out: dict[int, _OutSeg] = {}
        self._recv_buf = bytearray()
        self._peer_fin = False
        self._fin_sent = False
        self._dup_acks = 0
        self._rto = _RTO_BASE   # one retransmit timer per connection (RFC 6298 style)
        self._reset = False
        self._closed = False
        self._cond = threading.Condition()
        self._timer_stop = threading.Event()
        self._timer = threading.Thread(target=self._timer_loop,
                                       name=f"tcp-timer-{local_port}", daemon=True)
        self._timer.start()

    # -- sending ---------------------------------------------------------

    def _send_raw(self, seq: int, flags: int, payload: bytes = b"",
                  options: bytes = b"") -> bool:
        with self._cond:
            ack = self._rcv_nxt or 0
            if self._rcv_nxt is not None:
                flags |= ACK
        segment = build_segment(self.stack.ip, self.peer[0], self.local_port,
                                self.peer[1], seq, ack, flags,
                                window=_RECV_WINDOW, payload=payload,
                                options=options)
        try:
            return bool(self.stack.send_ip(PROTO_TCP, self.peer[0], segment))
        except OSError:
            return False

    def _send_ack(self) -> None:
        with self._cond:
            seq = self._snd_nxt
        self._send_raw(seq, 0)

    def _timer_loop(self) -> None:
        while not self._timer_stop.wait(_TIMER_TICK):
            now = time.monotonic()
            resend: list[_OutSeg] = []
            with self._cond:
                if self._reset or self._state == "CLOSED":
                    break
                if self._out:
                    ordered = sorted(
                        self._out.values(),
                        key=lambda s: (s.seq - self._snd_una) & 0xFFFFFFFF)
                    head = ordered[0]
                    if now - head.last_sent >= self._rto:
                        # Retransmit from the head (go-back-N), capped: with
                        # a lossy link most of a full-window resend would be
                        # dropped by the peer as out-of-order anyway. Back the
                        # connection RTO off; snd_una advancing resets it.
                        resend = ordered[:8]
                        for seg in resend:
                            seg.last_sent = now
                            seg.retries += 1
                        self._rto = min(self._rto * 2, _RTO_MAX)
            for seg in resend:
                if seg.kind == "syn":
                    self._send_raw(seg.seq, SYN, options=mss_option())
                elif seg.kind == "fin":
                    self._send_raw(seg.seq, FIN)
                else:
                    self._send_raw(seg.seq, PSH, seg.data)
            with self._cond:
                self._cond.notify_all()

    # -- receive path (called on the server dispatcher thread) ------------

    def _handle(self, seg: TcpSegment) -> None:
        if seg.flags & RST:
            with self._cond:
                self._reset = True
                self._state = "CLOSED"
                self._cond.notify_all()
            self._server._forget(self)
            return

        send_ack = False
        fast_resend = None
        with self._cond:
            if seg.window:
                self._peer_wnd = seg.window
            mss = seg.peer_mss
            if mss:
                self._peer_mss = max(64, min(mss, _MSS))

            # ACK processing: drop everything fully acknowledged.
            if seg.flags & ACK:
                if _seq_lt(self._snd_una, seg.ack) and \
                        _seq_leq(seg.ack, self._snd_nxt):
                    self._snd_una = seg.ack
                    self._dup_acks = 0
                    self._rto = _RTO_BASE
                    done = [s for s in self._out.values()
                            if _seq_leq(s.end, seg.ack)]
                    for s in done:
                        del self._out[s.seq]
                        if s.kind == "syn" and self._state == "SYN_RCVD":
                            self._state = "ESTABLISHED"
                            self._server._established(self)
                        if s.kind == "fin":
                            self._state = "CLOSED"
                    self._cond.notify_all()
                elif seg.ack == self._snd_una and not seg.payload and \
                        not (seg.flags & (SYN | FIN)) and \
                        any(s.kind == "data" for s in self._out.values()):
                    # Duplicate ACK: three in a row mean a segment was lost.
                    self._dup_acks += 1
                    if self._dup_acks >= 3:
                        self._dup_acks = 0
                        oldest = min(
                            (s for s in self._out.values() if s.kind == "data"),
                            key=lambda s: (s.seq - self._snd_una) & 0xFFFFFFFF)
                        oldest.last_sent = time.monotonic()
                        oldest.retries += 1
                        fast_resend = oldest
                if self._state == "SYN_RCVD" and not self._out:
                    # SYN+ACK was acked (belt and braces for the loop above).
                    self._state = "ESTABLISHED"
                    self._server._established(self)

            payload = seg.payload
            seq = seg.seq
            fin = bool(seg.flags & FIN)
            if self._rcv_nxt is None:
                self._rcv_nxt = (seq + (1 if seg.flags & SYN else 0)) & 0xFFFFFFFF
                seq = self._rcv_nxt
            else:
                if _seq_lt(seq, self._rcv_nxt):
                    skip = (self._rcv_nxt - seq) & 0xFFFFFFFF
                    if skip <= len(payload):
                        payload = payload[skip:]
                        seq = self._rcv_nxt
                    elif fin and skip == len(payload) + 1:
                        fin = False       # retransmitted FIN, already counted
                        send_ack = True
                if seq != self._rcv_nxt:
                    # Out of order: drop it all and re-ACK what we have;
                    # the peer's retransmission will fill the gap.
                    send_ack = True
                    payload = b""
                    fin = False

            end_seq = (seq + len(payload)) & 0xFFFFFFFF
            if payload:
                self._recv_buf += payload
                self._rcv_nxt = end_seq
                send_ack = True
                self._cond.notify_all()

            if fin and end_seq == self._rcv_nxt and not self._peer_fin:
                self._rcv_nxt = (self._rcv_nxt + 1) & 0xFFFFFFFF
                self._peer_fin = True
                send_ack = True
                self._cond.notify_all()
        if fast_resend is not None:
            self._send_raw(fast_resend.seq, PSH, fast_resend.data)
        if send_ack:
            self._send_ack()

    # -- public socket-like API -------------------------------------------

    def recv(self, n: int) -> bytes:
        """Block until at least 1 byte is available; b"" on FIN/reset/close."""
        with self._cond:
            while not self._recv_buf:
                if self._peer_fin or self._reset or self._closed:
                    return b""
                self._cond.wait(timeout=0.5)
            out = bytes(self._recv_buf[:n])
            del self._recv_buf[:n]
            return out

    def sendall(self, data: bytes) -> None:
        view = memoryview(bytes(data))
        offset = 0
        while offset < len(view):
            with self._cond:
                while True:
                    if self._reset:
                        raise ConnectionResetError("connection reset by peer")
                    if self._closed:
                        raise BrokenPipeError("connection closed")
                    in_flight = (self._snd_nxt - self._snd_una) & 0xFFFFFFFF
                    room = self._peer_wnd - in_flight
                    if room > 0:
                        break
                    self._cond.wait(timeout=0.5)
                size = min(self._peer_mss, room, len(view) - offset)
                chunk = bytes(view[offset:offset + size])
                seg = _OutSeg(self._snd_nxt, chunk, "data")
                seg.last_sent = time.monotonic()
                self._out[seg.seq] = seg
                self._snd_nxt = seg.end
                offset += size
            if not self._send_raw(seg.seq, PSH, chunk):
                with self._cond:
                    seg.last_sent = 0.0   # let the timer resend at once

    def close(self) -> None:
        with self._cond:
            if self._closed:
                return
            self._closed = True
            already = self._fin_sent or self._reset
            fin = None
            if not already:
                fin = _OutSeg(self._snd_nxt, b"", "fin")
                fin.last_sent = time.monotonic()
                self._out[fin.seq] = fin
                self._snd_nxt = fin.end
                self._fin_sent = True
            self._cond.notify_all()
        if fin is not None:
            if not self._send_raw(fin.seq, FIN):
                with self._cond:
                    fin.last_sent = 0.0
            # Give the FIN a short chance to be ACKed; never hang the caller.
            deadline = time.monotonic() + 1.0
            with self._cond:
                while fin.seq in self._out and not self._reset:
                    left = deadline - time.monotonic()
                    if left <= 0:
                        break
                    self._cond.wait(timeout=left)
        self._timer_stop.set()
        self._server._forget(self)

    # -- handshake entry (server dispatcher) -------------------------------

    def _start_handshake(self, syn: TcpSegment) -> None:
        with self._cond:
            self._rcv_nxt = (syn.seq + 1) & 0xFFFFFFFF
            if syn.window:
                self._peer_wnd = syn.window
            mss = syn.peer_mss
            if mss:
                self._peer_mss = max(64, min(mss, _MSS))
            seg = _OutSeg(self._iss, b"", "syn")
            seg.last_sent = time.monotonic()
            self._out[seg.seq] = seg
            self._snd_nxt = seg.end
        if not self._send_raw(self._iss, SYN, options=mss_option()):
            with self._cond:
                seg.last_sent = 0.0

    @property
    def closed(self) -> bool:
        return self._closed or self._reset


class TcpListener:
    def __init__(self, server: "TcpServer", port: int):
        self._server = server
        self.port = port
        self._pending: queue.Queue[TcpConn] = queue.Queue()
        self._closed = False

    def _deliver(self, conn: TcpConn) -> None:
        if not self._closed:
            self._pending.put(conn)

    def accept(self, timeout: float | None = None) -> TcpConn:
        try:
            return self._pending.get(timeout=timeout)
        except queue.Empty:
            raise TimeoutError(
                f"no connection on port {self.port} within {timeout}s") from None

    def close(self) -> None:
        self._closed = True
        self._server._unlisten(self.port)


class TcpServer:
    """Owns IP protocol 6 on `stack` and dispatches segments to listeners
    and connections. Multiple ports can be listened on at once."""

    def __init__(self, stack):
        self.stack = stack
        self._listeners: dict[int, TcpListener] = {}
        self._conns: dict[tuple[str, int, int], TcpConn] = {}
        self._lock = threading.Lock()
        self._inbox: queue.Queue = queue.Queue()
        self._closed = False
        self._dispatcher = threading.Thread(target=self._dispatch_loop,
                                            name="tcp-dispatch", daemon=True)
        self._dispatcher.start()
        stack.add_protocol(PROTO_TCP, self._on_segment)

    # The stack calls this on its radio loop: enqueue only, return at once.
    def _on_segment(self, src_ip: str, dst_ip: str, payload: bytes) -> None:
        self._inbox.put((src_ip, payload))

    def listen(self, port: int) -> TcpListener:
        with self._lock:
            if port in self._listeners:
                raise ValueError(f"port {port} already listened")
            listener = TcpListener(self, port)
            self._listeners[port] = listener
            return listener

    def _unlisten(self, port: int) -> None:
        with self._lock:
            self._listeners.pop(port, None)

    def _established(self, conn: TcpConn) -> None:
        with self._lock:
            listener = self._listeners.get(conn.local_port)
        if listener is not None:
            listener._deliver(conn)

    def _forget(self, conn: TcpConn) -> None:
        with self._lock:
            self._conns.pop((conn.peer[0], conn.peer[1], conn.local_port), None)

    def _dispatch_loop(self) -> None:
        while not self._closed:
            try:
                src_ip, payload = self._inbox.get(timeout=0.2)
            except queue.Empty:
                continue
            try:
                seg = parse_segment(payload)
            except ValueError:
                continue
            if tcp_checksum(src_ip, self.stack.ip, payload) != 0:
                continue    # corrupted segment: drop silently, peer resends
            key = (src_ip, seg.src_port, seg.dst_port)
            with self._lock:
                conn = self._conns.get(key)
                listener = self._listeners.get(seg.dst_port)
            if conn is not None:
                conn._handle(seg)
            elif seg.flags & SYN and listener is not None:
                isn = struct.unpack("!I", os.urandom(4))[0]
                conn = TcpConn(self, src_ip, seg.src_port, seg.dst_port, isn)
                with self._lock:
                    self._conns[key] = conn
                conn._start_handshake(seg)
            elif seg.flags & RST:
                continue
            else:
                # Nothing here: answer RST so the peer stops retrying.
                if seg.flags & ACK:
                    rst = build_segment(self.stack.ip, src_ip, seg.dst_port,
                                        seg.src_port, seg.ack, 0, RST)
                else:
                    ack = (seg.seq + len(seg.payload)
                           + (1 if seg.flags & SYN else 0)
                           + (1 if seg.flags & FIN else 0)) & 0xFFFFFFFF
                    rst = build_segment(self.stack.ip, src_ip, seg.dst_port,
                                        seg.src_port, 0, ack, RST | ACK)
                try:
                    self.stack.send_ip(PROTO_TCP, src_ip, rst)
                except OSError:
                    pass

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            self.stack.remove_protocol(PROTO_TCP)
        except Exception:
            pass
        with self._lock:
            conns = list(self._conns.values())
            self._listeners.clear()
        for conn in conns:
            conn._timer_stop.set()
            with conn._cond:
                conn._reset = True
                conn._cond.notify_all()
