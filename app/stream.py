"""Transport stream abstraction shared by the LCS host and nim server.

A "stream" is any object providing:

    recv_exact(n) -> bytes | None
        Read exactly n bytes. Returns None only on a clean EOF before the
        first byte; raises EOFError on EOF in the middle of a frame.
    sendall(data: bytes) -> None
        Write all of data.
    close() -> None
        Close the stream (idempotent enough for finally-blocks).

The production transport (userspace TCP over the ESP32 radio link) will
implement the same contract; the protocol modules never touch sockets
directly. SocketStream adapts a real socket for localhost testing.
"""

from __future__ import annotations

import socket
from typing import Protocol, runtime_checkable


@runtime_checkable
class Stream(Protocol):
    """Structural contract every transport must satisfy."""

    def recv_exact(self, n: int) -> bytes | None: ...

    def sendall(self, data: bytes) -> None: ...

    def close(self) -> None: ...


class SocketStream:
    """Stream implementation wrapping a connected socket.socket."""

    def __init__(self, sock: socket.socket) -> None:
        self._sock = sock

    @property
    def socket(self) -> socket.socket:
        return self._sock

    def recv_exact(self, n: int) -> bytes | None:
        buf = bytearray()
        while len(buf) < n:
            chunk = self._sock.recv(n - len(buf))
            if not chunk:
                if not buf:
                    return None
                raise EOFError(f"Short read ({len(buf)}/{n} bytes)")
            buf.extend(chunk)
        return bytes(buf)

    def sendall(self, data: bytes) -> None:
        self._sock.sendall(data)

    def close(self) -> None:
        try:
            self._sock.close()
        except OSError:
            pass
