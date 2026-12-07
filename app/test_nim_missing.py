"""Unit test for nim_server's on_missing callback (cmd1 / cmd2 misses).

Feeds a GetMetaPackagedContentInfo (cmd1) and a GetContent (cmd2)
request for items the catalog does not have into NimServer.handle_stream
and checks that on_missing fires with the kind and the requested id.

Run: .venv/bin/python app/test_nim_missing.py
"""

from __future__ import annotations

import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import nim_server  # noqa: E402
from nim_server import (  # noqa: E402
    DELIVERY_HEADER_STRUCT,
    DELIVERY_MAGIC_REQUEST,
    GET_CONTENT_ARG_STRUCT,
    META_KEY_STRUCT,
    NimServer,
)

FAILURES = []


def check(cond: bool, label: str) -> None:
    print(("[PASS] " if cond else "[FAIL] ") + label)
    if not cond:
        FAILURES.append(label)


class BufferStream:
    """Stream-contract stub over a fixed request buffer."""

    def __init__(self, data: bytes):
        self._buf = bytearray(data)
        self.sent = bytearray()

    def recv_exact(self, n: int):
        if len(self._buf) >= n:
            out = bytes(self._buf[:n])
            del self._buf[:n]
            return out
        if not self._buf:
            return None
        raise EOFError("connection closed mid-message")

    def sendall(self, data: bytes) -> None:
        self.sent += data

    def close(self) -> None:
        pass


class EmptyCatalog:
    def packaged_infos(self, title_id, version, meta_type):
        return None

    def content_info(self, content_id):
        return None

    def common_ticket(self):
        return None


def request(msg_id: int, body: bytes) -> bytes:
    return DELIVERY_HEADER_STRUCT.pack(
        DELIVERY_MAGIC_REQUEST, msg_id, 0, 0, len(body)) + body


calls: list[tuple[str, str]] = []
on_missing = lambda kind, target: calls.append((kind, target))  # noqa: E731

# cmd1: unknown meta
calls.clear()
stream = BufferStream(request(1, META_KEY_STRUCT.pack(0x0100000000009999, 3, 1, 0)))
NimServer(EmptyCatalog()).handle_stream(stream, on_missing=on_missing)
check(len(calls) == 1 and calls[0][0] == "meta",
      f"cmd1 miss fires on_missing('meta', ...) (got {calls})")
check(calls and "0x0100000000009999" in calls[0][1],
      f"cmd1 miss reports the requested title id (got {calls})")

# cmd2: unknown content
calls.clear()
cid = bytes.fromhex("0123456789abcdeffedcba9876543210")
stream = BufferStream(request(2, GET_CONTENT_ARG_STRUCT.pack(cid, 0)))
NimServer(EmptyCatalog()).handle_stream(stream, on_missing=on_missing)
check(calls == [("content", cid.hex())],
      f"cmd2 miss fires on_missing('content', <id hex>) (got {calls})")

# no callback: session still just ends (no exception escapes)
stream = BufferStream(request(1, META_KEY_STRUCT.pack(1, 1, 1, 0)))
NimServer(EmptyCatalog()).handle_stream(stream)
check(True, "cmd1 miss without on_missing does not raise")

print()
if FAILURES:
    print(f"{len(FAILURES)} FAILURE(S)")
    sys.exit(1)
print("ALL TESTS PASSED")
