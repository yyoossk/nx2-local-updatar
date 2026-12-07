"""Localhost tests for lcs_host.py and nim_server.py.

Uses socket.socketpair() + SocketStream on the server side and a raw
socket on the client side. The nim catalog is an in-test stub; this file
does not depend on catalog.py.

LCS assertions mirror the AIO lcs_host.py self-test exactly:
0x05 -> 0x07 (member_id=2) -> 0x09 -> 0x0a -> 0x18 -> 0x0c (phase=2)
-> 0x0d -> 0x10 (sender_ip + 256B SDI) -> 0x11 -> 0x1a.

Run:  ../.venv/bin/python test_lcs_nim.py     (from the app/ directory)
or:   .venv/bin/python app/test_lcs_nim.py    (from the project root)
"""

from __future__ import annotations

import hashlib
import socket
import struct
import sys
import tempfile
import threading
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from lcs_host import (  # noqa: E402
    LcsHostServer,
    build_lcs_advertise_data,
    pack_lcs_message,
    recv_lcs_message,
    MSG_CLIENT_ASSIGN_ACK,
    MSG_CLIENT_JOIN,
    MSG_CLIENT_PHASE_ACK,
    MSG_CLIENT_READY_ACK,
    MSG_CLIENT_RESYNC_JOIN,
    MSG_HOST_ASSIGN_SYSUPDATE_RECV,
    MSG_HOST_JOIN_ACK,
    MSG_HOST_LOBBY_STATE,
    MSG_HOST_PHASE,
    MSG_HOST_START_COMM,
)
from nim_server import (  # noqa: E402
    DELIVERY_HEADER_STRUCT,
    DELIVERY_MAGIC_REPLY,
    DELIVERY_MAGIC_REQUEST,
    GET_CONTENT_ARG_STRUCT,
    META_KEY_STRUCT,
    MSG_EXIT,
    MSG_GET_COMMON_TICKET,
    MSG_GET_CONTENT,
    MSG_GET_META_PACKAGED_CONTENT_INFO,
    MSG_UPDATE_PROGRESS,
    PACKAGED_INFO_STRUCT,
    NimServer,
)
from stream import SocketStream  # noqa: E402


# --------------------------------------------------------------------------
# LCS test
# --------------------------------------------------------------------------

def test_advertise_data() -> None:
    adv = build_lcs_advertise_data(
        nickname="TestHost",
        carrier_title_id=0x0100152000022000,
        carrier_app_version=0,
        carrier_size=0x123456789ABCDEF0,
        carrier_display_version="3.0.4",
    )
    assert len(adv) == 256
    assert adv[0] == 0x13 and adv[1] == 1 and adv[2] == 1 and adv[3] == 8 and adv[4] == 1
    assert adv[0x17:0x1F] == b"TestHost"
    assert adv[0xD8] == 4
    assert struct.unpack_from(">IQQ", adv, 0xDC) == (0, 0x0100152000022000, 0x123456789ABCDEF0)
    assert adv[0xF0:0xF6] == b"3.0.4\x00"
    print("[PASS] build_lcs_advertise_data layout (same assertions as original self-test)")


def test_lcs_handshake() -> None:
    dummy_info = bytes(range(256))
    events: list[str] = []
    srv = LcsHostServer(
        delivery_info=dummy_info,
        sender_ip="169.254.42.1",
        host_nickname="PCUpdater",
        auto_start=True,
        on_client_joined=lambda c: events.append(f"joined:{c.nickname}"),
        on_transfer_started=lambda: events.append("xfer"),
        on_client_left=lambda: events.append("left"),
    )

    srv_sock, cli_sock = socket.socketpair()
    cli_sock.settimeout(10.0)
    t = threading.Thread(target=srv.handle_stream, args=(SocketStream(srv_sock),), daemon=True)
    t.start()

    cli = SocketStream(cli_sock)
    try:
        # Build mock Switch 2 Client JOIN (0x05) -- same as original self-test
        join_body = bytearray(0x188)
        join_body[0] = 1
        join_body[1] = 0
        join_body[3:10] = b"Switch2"
        client_info = bytearray(256)
        struct.pack_into("<I", client_info, 0x0C, 0x5C007802)
        client_info[0x1B] = 1
        join_body[0x88:0x188] = client_info
        cli_sock.sendall(pack_lcs_message(MSG_CLIENT_JOIN, bytes(join_body)))

        # Expect 0x07 JOIN ACK with member_id=2
        m_id, p_ack = recv_lcs_message(cli)
        assert m_id == MSG_HOST_JOIN_ACK and len(p_ack) == 4
        assert struct.unpack_from("!I", p_ack, 0)[0] == 2

        # Expect 0x09 Lobby State
        m_id, p_lobby = recv_lcs_message(cli)
        assert m_id == MSG_HOST_LOBBY_STATE and p_lobby[0] == 1 and p_lobby[1] == 2
        assert len(p_lobby) == 8 + 0x88 + 2 * 0x8C
        m1_id = struct.unpack_from(">I", p_lobby, 8 + 0x88)[0]
        m2_id = struct.unpack_from(">I", p_lobby, 8 + 0x88 + 0x8C)[0]
        assert (m1_id, m2_id) == (1, 2)

        # Expect 0x0a Start Communication, reply 0x18 Resync JOIN
        m_id, p_start = recv_lcs_message(cli)
        assert m_id == MSG_HOST_START_COMM and len(p_start) == 0
        cli_sock.sendall(pack_lcs_message(MSG_CLIENT_RESYNC_JOIN, bytes(join_body)))

        # Expect 0x0c phase notify (phase=2), reply 0x0d ACK, then 0x10
        m_id, p_phase = recv_lcs_message(cli)
        assert m_id == MSG_HOST_PHASE and struct.unpack("<I", p_phase)[0] == 2
        cli_sock.sendall(pack_lcs_message(MSG_CLIENT_PHASE_ACK, bytes(260)))

        m_id, p_recv = recv_lcs_message(cli)
        assert m_id == MSG_HOST_ASSIGN_SYSUPDATE_RECV and len(p_recv) == 0x110
        role, c14, is_su, _z, ip_raw, sender_mid, _z2 = struct.unpack("!BBBB4sII", p_recv[:16])
        assert (role, c14, is_su, sender_mid) == (2, 0x14, 0, 1)
        assert socket.inet_ntoa(ip_raw) == "169.254.42.1"
        assert p_recv[16:272] == dummy_info

        cli_sock.sendall(pack_lcs_message(MSG_CLIENT_ASSIGN_ACK, bytes(260)))
        cli_sock.sendall(pack_lcs_message(MSG_CLIENT_READY_ACK, b""))
    finally:
        cli_sock.close()

    t.join(timeout=5.0)
    assert not t.is_alive(), "LCS server thread did not finish"
    assert events == ["joined:Switch2", "xfer", "left"], events
    print("[PASS] LCS handshake 0x05 -> 0x07 -> 0x09 -> 0x0a -> 0x18 -> 0x0c -> 0x0d -> 0x10 -> 0x11 -> 0x1a")


# --------------------------------------------------------------------------
# nim test
# --------------------------------------------------------------------------

class StubCatalog:
    """In-test catalog stub implementing the fixed catalog contract."""

    TITLE_ID = 0x0100000000000816
    VERSION = 0x5C01753C
    META_TYPE = 3
    CONTENT_ID = bytes.fromhex("00112233445566778899aabbccddeeff")
    TICKET = b"STUB-COMMON-TICKET" * 4

    def __init__(self, content: bytes, path: Path) -> None:
        self._content = content
        self._path = path
        self._info = PACKAGED_INFO_STRUCT.pack(
            hashlib.sha256(content).digest(),
            self.CONTENT_ID,
            len(content).to_bytes(6, "little"),
            0,  # content_type = Meta
            0,  # id_offset
        )

    def packaged_infos(self, title_id: int, version: int, meta_type: int):
        if (title_id, version, meta_type) == (self.TITLE_ID, self.VERSION, self.META_TYPE):
            return [self._info]
        return None

    def content_info(self, content_id: bytes):
        if content_id == self.CONTENT_ID:
            return (self._path, len(self._content))
        return None

    def common_ticket(self):
        return self.TICKET


def _nim_send_req(sock: socket.socket, msg_id: int, payload: bytes = b"") -> None:
    hdr = DELIVERY_HEADER_STRUCT.pack(DELIVERY_MAGIC_REQUEST, msg_id, 0, 0, len(payload))
    sock.sendall(hdr + payload)


def _nim_recv_exact(sock: socket.socket, n: int) -> bytes:
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise EOFError(f"Short read: expected {n}, got {len(buf)}")
        buf.extend(chunk)
    return bytes(buf)


def _nim_recv_reply(sock: socket.socket, expected_id: int) -> bytes:
    raw_hdr = _nim_recv_exact(sock, DELIVERY_HEADER_STRUCT.size)
    magic, msg_id, _pad, meta_size, data_size = DELIVERY_HEADER_STRUCT.unpack(raw_hdr)
    assert magic == DELIVERY_MAGIC_REPLY, f"bad magic 0x{magic:08x}"
    assert msg_id == expected_id, f"bad id {msg_id} != {expected_id}"
    assert meta_size == 0
    return _nim_recv_exact(sock, data_size) if data_size > 0 else b""


def test_nim_session() -> None:
    content = (bytes(range(256)) * 41) + b"NX2-ESP32-NIM-TEST"  # 10514 bytes, crosses no chunk boundary but non-trivial
    with tempfile.TemporaryDirectory() as td:
        path = Path(td) / "content.nca"
        path.write_bytes(content)
        stub = StubCatalog(content, path)
        server = NimServer(stub)
        progress: list[int] = []

        srv_sock, cli_sock = socket.socketpair()
        cli_sock.settimeout(10.0)
        t = threading.Thread(
            target=server.handle_stream,
            args=(SocketStream(srv_sock),),
            kwargs={"on_progress": progress.append},
            daemon=True,
        )
        t.start()

        try:
            # cmd1: GetMetaPackagedContentInfo for the known MetaKey
            _nim_send_req(
                cli_sock,
                MSG_GET_META_PACKAGED_CONTENT_INFO,
                META_KEY_STRUCT.pack(stub.TITLE_ID, stub.VERSION, stub.META_TYPE, 0),
            )
            pkg = _nim_recv_reply(cli_sock, MSG_GET_META_PACKAGED_CONTENT_INFO)
            assert len(pkg) == PACKAGED_INFO_STRUCT.size == 56
            digest, cid, sz_le48, ctype, id_off = PACKAGED_INFO_STRUCT.unpack(pkg)
            assert cid == stub.CONTENT_ID
            assert digest == hashlib.sha256(content).digest()
            assert int.from_bytes(sz_le48, "little") == len(content)
            assert ctype == 0 and id_off == 0
            print("[PASS] nim cmd1 GetMetaPackagedContentInfo returns the stub PackagedContentInfo")

            # cmd2: GetContent returns the exact bytes
            _nim_send_req(cli_sock, MSG_GET_CONTENT, GET_CONTENT_ARG_STRUCT.pack(stub.CONTENT_ID, 0))
            blob = _nim_recv_reply(cli_sock, MSG_GET_CONTENT)
            assert blob == content, "cmd2 payload mismatch"
            print(f"[PASS] nim cmd2 GetContent byte-exact ({len(blob)} bytes)")

            # cmd3: GetCommonTicket
            _nim_send_req(cli_sock, MSG_GET_COMMON_TICKET, b"")
            ticket = _nim_recv_reply(cli_sock, MSG_GET_COMMON_TICKET)
            assert ticket == stub.TICKET
            print("[PASS] nim cmd3 GetCommonTicket returns the stub ticket")

            # cmd4: UpdateProgress fires the callback and ACKs empty
            _nim_send_req(cli_sock, MSG_UPDATE_PROGRESS, struct.pack("<q", 5289472))
            upd = _nim_recv_reply(cli_sock, MSG_UPDATE_PROGRESS)
            assert upd == b""
            assert progress == [5289472], progress
            print("[PASS] nim cmd4 UpdateProgress -> on_progress(5289472) + empty ACK")

            # cmd0: Exit ends the session
            _nim_send_req(cli_sock, MSG_EXIT, b"")
        finally:
            cli_sock.close()

        t.join(timeout=5.0)
        assert not t.is_alive(), "nim server thread did not finish"
        print("[PASS] nim cmd0 Exit ends session cleanly")


def main() -> int:
    test_advertise_data()
    test_lcs_handshake()
    test_nim_session()
    print("ALL TESTS PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
