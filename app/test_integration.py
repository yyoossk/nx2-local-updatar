"""End-to-end integration test on the REAL pokeldn userspace IP stack.

Two real `pokeldn.ldn.userspace_ip.Stack` instances (host side / Switch 2
side) have their `transmit` callbacks wired straight into each other's
`deliver()`, so Ethernet frames cross exactly as the Stack builds them
(ARP neighbours are pre-pinned, as LDN does once a station registers).

Host side:  TcpServer (app/tcp_stack.py) on the host Stack, with
            LcsHostServer (TCP 55555) and NimServer (TCP 55556) behind a
            thin TcpConn -> stream-contract adapter, serving a real
            FirmwareCatalog built from a synthetic firmware folder
            (test_catalog.build_synthetic_fw).
Client side: a raw TCP client assembled from tcp_stack.build_segment /
            parse_segment on the Switch 2 Stack (one protocol-6 handler
            multiplexing both connections), driving the full LCS flow
            0x05 -> 0x07 -> 0x09 -> 0x0a -> 0x18 -> 0x0c -> 0x0d -> 0x10
            and nim cmd1/cmd2, asserting cmd2 payloads are byte-identical
            to the catalog's .nca contents.

Also includes a simulated-radio check of app/ldn_host.py: LdnHost creates a
real LDN AP network on pokeldn's esp32_sim board (no hardware), reports
host_ip = 169.254.<net_id>.1 via on_ready, and accepts a live advertise-data
swap through update_advertise().

Run:  ../.venv/bin/python test_integration.py     (from app/)
Exits non-zero on the first failing check.
"""

from __future__ import annotations

import os
import struct
import sys
import tempfile
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

# pokeldn checkout (refs/pokeldn) + its vendored kinnay/LDN package.
_POKELDN_ROOT = Path(__file__).resolve().parent.parent / "refs" / "pokeldn"
for _folder in (str(_POKELDN_ROOT), str(_POKELDN_ROOT / "vendor" / "LDN")):
    if _folder not in sys.path:
        sys.path.insert(0, _folder)

from pokeldn.ldn import userspace_ip  # noqa: E402

from catalog import FirmwareCatalog  # noqa: E402
from delivery_info import build_delivery_info  # noqa: E402
from lcs_host import (  # noqa: E402
    LcsHostServer,
    pack_lcs_message,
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
    MSG_GET_CONTENT,
    MSG_GET_META_PACKAGED_CONTENT_INFO,
    MSG_UPDATE_PROGRESS,
    NimServer,
)
from tcp_stack import ACK, FIN, PSH, SYN, TcpServer, build_segment, mss_option, parse_segment  # noqa: E402
from test_catalog import (  # noqa: E402
    SUBMETA_TID,
    SUBMETA_VERSION,
    SYSUP_TID,
    TARGET_VERSION_RAW,
    build_synthetic_fw,
)

HOST_IP = "169.254.42.1"
CLIENT_IP = "169.254.42.2"
HOST_MAC = b"\x02\x00\x00\x00\x00\x01"
CLIENT_MAC = b"\x02\x00\x00\x00\x00\x02"
CLIENT_PORT = 41000
LCS_PORT = 55555
NIM_PORT = 55556


# ---------------------------------------------------------------------------
# TcpConn -> stream contract adapter (TcpConn has recv/sendall/close but no
# recv_exact; the protocol modules speak the stream contract).
# ---------------------------------------------------------------------------

class TcpConnStream:
    def __init__(self, conn):
        self._conn = conn

    def recv_exact(self, n: int):
        buf = bytearray()
        while len(buf) < n:
            chunk = self._conn.recv(n - len(buf))
            if not chunk:
                if not buf:
                    return None
                raise EOFError(f"Short read ({len(buf)}/{n} bytes)")
            buf += chunk
        return bytes(buf)

    def sendall(self, data: bytes) -> None:
        self._conn.sendall(data)

    def close(self) -> None:
        self._conn.close()


# ---------------------------------------------------------------------------
# Raw TCP client on the Switch 2 Stack: one protocol-6 handler, one
# retransmit thread, per-connection state keyed by server port. Mirrors the
# TestClient technique in test_tcp_stack.py.
# ---------------------------------------------------------------------------

class _ClientConn:
    def __init__(self, server_port: int):
        self.server_port = server_port
        self.isn = 3000 + server_port
        self.snd_nxt = self.isn
        self.snd_una = self.isn
        self.rcv_nxt: int | None = None
        self.peer_wnd = 65535
        self.buf = bytearray()
        self.fin_received = False
        self.established = threading.Event()
        self.unacked: dict[int, list] = {}  # seq -> [end, payload, kind, last_sent]


class RawTcpClient:
    RTO = 0.3

    def __init__(self, stack, server_ip: str):
        self.stack = stack
        self.my_ip = stack.ip
        self.server_ip = server_ip
        self.conns: dict[int, _ClientConn] = {}
        self.cond = threading.Condition()
        self._stop = threading.Event()
        stack.add_protocol(6, self._handler)
        self._rt = threading.Thread(target=self._rt_loop, name="rawtcp-rt", daemon=True)
        self._rt.start()

    # -- wire side -----------------------------------------------------------

    def _send(self, conn: _ClientConn, flags: int, payload: bytes = b"",
              options: bytes = b"", seq: int | None = None) -> None:
        seq = conn.snd_nxt if seq is None else seq
        ack = conn.rcv_nxt or 0
        if conn.rcv_nxt is not None:
            flags |= ACK
        seg = build_segment(self.my_ip, self.server_ip, CLIENT_PORT,
                            conn.server_port, seq, ack, flags,
                            window=65535, payload=payload, options=options)
        self.stack.send_ip(6, self.server_ip, seg)

    def _handler(self, src_ip: str, dst_ip: str, payload: bytes) -> None:
        seg = parse_segment(payload)
        conn = self.conns.get(seg.src_port)
        if conn is None:
            return
        reply_ack = False
        with self.cond:
            if seg.window:
                conn.peer_wnd = seg.window
            if seg.flags & ACK:
                done = [s for s, v in conn.unacked.items() if v[0] <= seg.ack]
                for s in done:
                    del conn.unacked[s]
                if seg.ack > conn.snd_una:
                    conn.snd_una = seg.ack
                self.cond.notify_all()
            if (seg.flags & SYN) and (seg.flags & ACK):
                conn.rcv_nxt = (seg.seq + 1) & 0xFFFFFFFF
                conn.established.set()
                reply_ack = True
            elif seg.payload or (seg.flags & FIN):
                data = seg.payload
                seq = seg.seq
                if conn.rcv_nxt is not None and seq < conn.rcv_nxt:
                    skip = conn.rcv_nxt - seq
                    data = data[skip:] if skip <= len(data) else b""
                    seq = conn.rcv_nxt
                if conn.rcv_nxt is not None and seq == conn.rcv_nxt and data:
                    conn.buf += data
                    conn.rcv_nxt += len(data)
                reply_ack = True
                if seg.flags & FIN and conn.rcv_nxt is not None and \
                        seq + len(data) == conn.rcv_nxt:
                    conn.rcv_nxt += 1
                    conn.fin_received = True
                self.cond.notify_all()
        if reply_ack:
            with self.cond:
                seq_now = conn.snd_nxt
            self._send(conn, 0, seq=seq_now)

    def _rt_loop(self) -> None:
        while not self._stop.wait(0.05):
            now = time.monotonic()
            due = []
            with self.cond:
                for conn in self.conns.values():
                    for seq, v in conn.unacked.items():
                        if now - v[3] >= self.RTO:
                            v[3] = now
                            due.append((conn, seq, v))
            for conn, seq, v in due:
                if v[2] == "syn":
                    self._send(conn, SYN, options=mss_option(), seq=seq)
                elif v[2] == "fin":
                    self._send(conn, FIN, seq=seq)
                else:
                    self._send(conn, PSH, v[1], seq=seq)

    # -- API used by the test --------------------------------------------------

    def connect(self, server_port: int, timeout: float = 10.0) -> _ClientConn:
        conn = _ClientConn(server_port)
        with self.cond:
            self.conns[server_port] = conn
            conn.unacked[conn.isn] = [(conn.isn + 1) & 0xFFFFFFFF, b"", "syn",
                                      time.monotonic()]
            conn.snd_nxt = conn.isn + 1
        self._send(conn, SYN, options=mss_option(), seq=conn.isn)
        if not conn.established.wait(timeout):
            raise TimeoutError(f"handshake to port {server_port} did not complete")
        return conn

    def send_data(self, conn: _ClientConn, data: bytes) -> None:
        offset = 0
        while offset < len(data):
            with self.cond:
                while (conn.snd_nxt - conn.snd_una) >= conn.peer_wnd:
                    self.cond.wait(timeout=0.5)
                size = min(1000, conn.peer_wnd - (conn.snd_nxt - conn.snd_una),
                           len(data) - offset)
                chunk = data[offset:offset + size]
                seq = conn.snd_nxt
                conn.unacked[seq] = [(seq + len(chunk)) & 0xFFFFFFFF, chunk,
                                     "data", time.monotonic()]
                conn.snd_nxt += len(chunk)
                offset += size
            self._send(conn, PSH, chunk, seq=seq)

    def recv_exact(self, conn: _ClientConn, n: int, timeout: float = 30.0) -> bytes:
        deadline = time.monotonic() + timeout
        with self.cond:
            while len(conn.buf) < n:
                left = deadline - time.monotonic()
                if left <= 0:
                    raise TimeoutError(
                        f"port {conn.server_port}: got {len(conn.buf)}/{n} bytes")
                self.cond.wait(timeout=left)
            out = bytes(conn.buf[:n])
            del conn.buf[:n]
            return out

    def send_fin(self, conn: _ClientConn) -> None:
        with self.cond:
            seq = conn.snd_nxt
            conn.unacked[seq] = [(seq + 1) & 0xFFFFFFFF, b"", "fin",
                                 time.monotonic()]
            conn.snd_nxt += 1
        self._send(conn, FIN, seq=seq)

    def close(self) -> None:
        self._stop.set()
        self.stack.remove_protocol(6)


# ---------------------------------------------------------------------------
# LCS / nim client helpers over a _ClientConn
# ---------------------------------------------------------------------------

def lcs_send(client: RawTcpClient, conn: _ClientConn, msg_id: int, payload: bytes) -> None:
    client.send_data(conn, pack_lcs_message(msg_id, payload))


def lcs_recv(client: RawTcpClient, conn: _ClientConn) -> tuple[int, bytes]:
    hdr = client.recv_exact(conn, 8)
    tag, msg_id, _pad, payload_len = struct.unpack("!BBHI", hdr)
    assert tag == 0x10, f"LCS tag 0x{tag:02x}"
    payload = client.recv_exact(conn, payload_len) if payload_len else b""
    return msg_id, payload


def nim_send(client: RawTcpClient, conn: _ClientConn, msg_id: int, payload: bytes = b"") -> None:
    hdr = DELIVERY_HEADER_STRUCT.pack(DELIVERY_MAGIC_REQUEST, msg_id, 0, 0, len(payload))
    client.send_data(conn, hdr + payload)


def nim_recv(client: RawTcpClient, conn: _ClientConn, expected_id: int) -> bytes:
    raw = client.recv_exact(conn, DELIVERY_HEADER_STRUCT.size)
    magic, msg_id, _pad, meta_size, data_size = DELIVERY_HEADER_STRUCT.unpack(raw)
    assert magic == DELIVERY_MAGIC_REPLY, f"nim magic 0x{magic:08x}"
    assert msg_id == expected_id, f"nim id {msg_id} != {expected_id}"
    assert meta_size == 0
    return client.recv_exact(conn, data_size) if data_size > 0 else b""


def make_join_payload() -> bytes:
    """Mock Switch 2 JOIN body, same layout as the AIO self-test."""
    join_body = bytearray(0x188)
    join_body[0] = 1
    join_body[1] = 0
    join_body[3:10] = b"Switch2"
    client_info = bytearray(256)
    struct.pack_into("<I", client_info, 0x0C, 0x5C007802)
    client_info[0x1B] = 1
    join_body[0x88:0x188] = client_info
    return bytes(join_body)


# ---------------------------------------------------------------------------
# Main integration test
# ---------------------------------------------------------------------------

def test_integration() -> None:
    with tempfile.TemporaryDirectory() as td:
        fw_dir = Path(td) / "fw"
        fw_dir.mkdir()
        fx = build_synthetic_fw(fw_dir)
        catalog = FirmwareCatalog.from_folder(fw_dir)
        assert catalog.system_update is not None
        delivery_info = build_delivery_info(catalog, bytes(range(32)))
        assert len(delivery_info) == 256

        # Two REAL userspace stacks, transmit wired into each other's deliver.
        host_stack = userspace_ip.Stack("host", HOST_MAC, lambda frame: client_stack.deliver(frame))
        client_stack = userspace_ip.Stack("sw2", CLIENT_MAC, lambda frame: host_stack.deliver(frame))
        host_stack.set_address(HOST_IP, "169.254.42.255")
        client_stack.set_address(CLIENT_IP, "169.254.42.255")
        host_stack.add_neighbor(CLIENT_IP, CLIENT_MAC)
        client_stack.add_neighbor(HOST_IP, HOST_MAC)

        server = TcpServer(host_stack)
        lcs_listener = server.listen(LCS_PORT)
        nim_listener = server.listen(NIM_PORT)

        events: list[str] = []
        lcs = LcsHostServer(
            delivery_info=delivery_info,
            sender_ip=HOST_IP,
            host_nickname="PCUpdater",
            auto_start=True,
            on_client_joined=lambda c: events.append(f"joined:{c.nickname}"),
            on_transfer_started=lambda: events.append("xfer"),
            on_client_left=lambda: events.append("left"),
        )
        nim = NimServer(catalog)
        server_errors: list[BaseException] = []

        def serve_lcs() -> None:
            try:
                conn = lcs_listener.accept(timeout=30.0)
                lcs.handle_stream(TcpConnStream(conn))
            except BaseException as exc:  # noqa: BLE001
                server_errors.append(exc)

        def serve_nim() -> None:
            try:
                conn = nim_listener.accept(timeout=30.0)
                nim.handle_stream(TcpConnStream(conn))
            except BaseException as exc:  # noqa: BLE001
                server_errors.append(exc)

        t_lcs = threading.Thread(target=serve_lcs, daemon=True)
        t_nim = threading.Thread(target=serve_nim, daemon=True)
        t_lcs.start()
        t_nim.start()

        client = RawTcpClient(client_stack, HOST_IP)
        try:
            # --- LCS full flow -------------------------------------------
            lc = client.connect(LCS_PORT)
            join = make_join_payload()
            lcs_send(client, lc, MSG_CLIENT_JOIN, join)

            m_id, p = lcs_recv(client, lc)
            assert m_id == MSG_HOST_JOIN_ACK and struct.unpack_from("!I", p, 0)[0] == 2, \
                f"JOIN ACK: id=0x{m_id:02x}"
            m_id, p = lcs_recv(client, lc)
            assert m_id == MSG_HOST_LOBBY_STATE and p[0] == 1 and p[1] == 2
            assert len(p) == 8 + 0x88 + 2 * 0x8C
            m_id, p = lcs_recv(client, lc)
            assert m_id == MSG_HOST_START_COMM and len(p) == 0
            lcs_send(client, lc, MSG_CLIENT_RESYNC_JOIN, join)
            m_id, p = lcs_recv(client, lc)
            assert m_id == MSG_HOST_PHASE and struct.unpack("<I", p)[0] == 2
            lcs_send(client, lc, MSG_CLIENT_PHASE_ACK, bytes(260))
            m_id, p = lcs_recv(client, lc)
            assert m_id == MSG_HOST_ASSIGN_SYSUPDATE_RECV and len(p) == 0x110
            role, c14, is_su, _z, ip_raw, sender_mid, _z2 = struct.unpack("!BBBB4sII", p[:16])
            assert (role, c14, is_su, sender_mid) == (2, 0x14, 0, 1)
            import socket as _socket
            assert _socket.inet_ntoa(ip_raw) == HOST_IP
            assert p[16:272] == delivery_info, "0x10 must carry our signed delivery_info"
            print("[PASS] LCS over userspace TCP: 0x05 -> 0x07 -> 0x09 -> 0x0a "
                  "-> 0x18 -> 0x0c -> 0x0d -> 0x10 (sender_ip + 256B SDI verified)")

            # --- nim over the second connection ---------------------------
            nc = client.connect(NIM_PORT)

            nim_send(client, nc, MSG_GET_META_PACKAGED_CONTENT_INFO,
                     META_KEY_STRUCT.pack(SYSUP_TID, TARGET_VERSION_RAW, 3, 0))
            info = nim_recv(client, nc, MSG_GET_META_PACKAGED_CONTENT_INFO)
            assert len(info) == 56
            digest, cid, size_le48, ctype, id_off = struct.unpack("<32s16s6sBB", info)
            assert cid == fx["sysup_cid"] and digest == __import__("hashlib").sha256(fx["sysupdate"]).digest()
            assert int.from_bytes(size_le48, "little") == len(fx["sysupdate"])
            print("[PASS] nim cmd1 (SystemUpdate meta) -> catalog PackagedContentInfo")

            nim_send(client, nc, MSG_GET_META_PACKAGED_CONTENT_INFO,
                     META_KEY_STRUCT.pack(SUBMETA_TID, SUBMETA_VERSION, 1, 0))
            info = nim_recv(client, nc, MSG_GET_META_PACKAGED_CONTENT_INFO)
            _d, cid2, _s, _t, _o = struct.unpack("<32s16s6sBB", info)
            assert cid2 == fx["submeta_cid"]
            print("[PASS] nim cmd1 (sub-meta) -> catalog PackagedContentInfo")

            for cid_key, want_key, label in (
                ("content_cid", "content", "content .nca"),
                ("sysup_cid", "sysupdate", "SystemUpdate .cnmt.nca"),
                ("submeta_cid", "submeta", "sub-meta .cnmt.nca"),
            ):
                nim_send(client, nc, MSG_GET_CONTENT,
                         GET_CONTENT_ARG_STRUCT.pack(fx[cid_key], 0))
                blob = nim_recv(client, nc, MSG_GET_CONTENT)
                assert blob == fx[want_key], f"cmd2 payload mismatch for {label}"
                print(f"[PASS] nim cmd2 GetContent byte-exact: {label} ({len(blob)} bytes)")

            progress: list[int] = []
            nim_send(client, nc, MSG_UPDATE_PROGRESS, struct.pack("<q", 123456789))
            assert nim_recv(client, nc, MSG_UPDATE_PROGRESS) == b""
            nim_send(client, nc, MSG_EXIT)
            print("[PASS] nim cmd4 UpdateProgress ACK + cmd0 Exit")

            # --- finish the LCS flow --------------------------------------
            lcs_send(client, lc, MSG_CLIENT_ASSIGN_ACK, bytes(260))
            lcs_send(client, lc, MSG_CLIENT_READY_ACK, b"")

            t_lcs.join(timeout=10.0)
            t_nim.join(timeout=10.0)
            assert not t_lcs.is_alive(), "LCS server thread stuck"
            assert not t_nim.is_alive(), "nim server thread stuck"
            assert not server_errors, server_errors
            assert events == ["joined:Switch2", "xfer", "left"], events
            print("[PASS] LCS 0x11 -> 0x1a completion + server callbacks "
                  "['joined:Switch2', 'xfer', 'left']")

            client.send_fin(lc)
            client.send_fin(nc)
        finally:
            client.close()
            server.close()


# ---------------------------------------------------------------------------
# LdnHost on the simulated ESP32 radio (pokeldn esp32_sim)
# ---------------------------------------------------------------------------

def test_ldn_host_sim() -> None:
    import contextlib

    from ldn import wlan

    from pokeldn.ldn import esp32, esp32_sim, esp32_wlan

    from ldn_host import LdnHost
    from lcs_host import build_lcs_advertise_data

    prev_env = os.environ.get("POKELDN_RADIO")
    os.environ["POKELDN_RADIO"] = "esp32:simulated"
    try:
        with tempfile.TemporaryDirectory() as td:
            keys_path = Path(td) / "prod.keys"
            keys_path.write_text("".join(
                f"{name} = {os.urandom(16).hex()}\n"
                for name in ("aes_kek_generation_source", "aes_key_generation_source",
                             "master_key_00", "master_key_12")
            ))

            air = esp32_sim.Air()
            radio = esp32.Radio(esp32_sim.SimulatedBoard(air).host_stream())

            @contextlib.asynccontextmanager
            async def factory():
                esp = esp32_wlan.EspFactory(
                    radio, port_factory=userspace_ip.userspace_port, join_timeout=5)
                try:
                    yield esp
                finally:
                    esp.router.close()

            wlan.set_factory(factory)
            try:
                adv_holder = {"data": build_lcs_advertise_data(
                    nickname="PCUpdater", carrier_title_id=0x0100152000022000,
                    carrier_app_version=0, carrier_size=0,
                    carrier_display_version="3.0.4")}
                lines: list[str] = []
                host = LdnHost(
                    serial_port=None,
                    prodkeys_path=str(keys_path),
                    passphrase=b"\x2a" * 16,
                    nickname="PCUpdater",
                    advertise_provider=lambda: adv_holder["data"],
                    log=lines.append,
                )
                ready: dict = {}
                ready_event = threading.Event()

                def on_ready(stack, host_ip):
                    ready["stack"] = stack
                    ready["host_ip"] = host_ip
                    ready_event.set()

                stop_event = threading.Event()
                errors: list[BaseException] = []

                def run_host():
                    try:
                        host.run(stop_event, on_ready)
                    except BaseException as exc:  # noqa: BLE001
                        errors.append(exc)
                        ready_event.set()

                t = threading.Thread(target=run_host, daemon=True)
                t.start()
                assert ready_event.wait(timeout=60), \
                    f"LdnHost never became ready; log: {lines[-5:]}"
                assert not errors, errors
                host_ip = ready["host_ip"]
                assert host_ip.startswith("169.254.") and host_ip.endswith(".1"), host_ip
                stack = ready["stack"]
                assert stack.ip == host_ip
                assert stack.application_data == adv_holder["data"]
                print(f"[PASS] LdnHost sim: AP up, on_ready(stack, host_ip={host_ip}), "
                      "advertise data live")

                adv_holder["data"] = build_lcs_advertise_data(
                    nickname="PCUpdater", carrier_title_id=0x0100152000022000,
                    carrier_app_version=0, carrier_size=0,
                    carrier_display_version="3.0.4", accept_join=False)
                host.update_advertise()
                assert stack.application_data == adv_holder["data"]
                print("[PASS] LdnHost sim: update_advertise() swaps live application data")

                stop_event.set()
                t.join(timeout=15)
                assert not t.is_alive(), "LdnHost.run did not stop"
                assert not errors, errors
                print("[PASS] LdnHost sim: clean stop on stop_event")
            finally:
                wlan.set_factory(None)
                radio.close()
    finally:
        if prev_env is None:
            os.environ.pop("POKELDN_RADIO", None)
        else:
            os.environ["POKELDN_RADIO"] = prev_env


def main() -> int:
    test_integration()
    test_ldn_host_sim()
    print("ALL INTEGRATION TESTS PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
