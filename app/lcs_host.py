"""nn::lcs (LcsHost) lobby control server on TCP 55555 (0xD903).

Port of the AIO PC_SERVER lcs_host.py, retargeted from raw sockets to the
transport stream contract in stream.py (recv_exact / sendall / close) so it
can run over the userspace TCP stack in production.

Pairs with:
  - Layer 1: LDN AP hosting (uses build_lcs_advertise_data())
  - Layer 3: nim_server.py (TCP 55556 contents delivery)

Pure Python 3 standard library. Zero embedded keys or Nintendo assets.
"""

from __future__ import annotations

import logging
import socket
import struct
import time
from collections.abc import Callable
from dataclasses import dataclass

try:
    from .stream import Stream
except ImportError:  # running as loose modules (tests)
    from stream import Stream

LOG = logging.getLogger("lcs_host")

LCS_CTRL_PORT = 55555       # 0xD903 (nim delivery runs on 55556 / 0xD904)
LCS_PROTO_TAG = 0x10

MSG_CLIENT_JOIN = 0x05
MSG_CLIENT_LEAVE = 0x06
MSG_HOST_JOIN_ACK = 0x07
MSG_HOST_ERROR = 0x08
MSG_HOST_LOBBY_STATE = 0x09
MSG_HOST_START_COMM = 0x0A
MSG_HOST_PHASE = 0x0C
MSG_CLIENT_PHASE_ACK = 0x0D
MSG_HOST_ASSIGN_SENDER = 0x0E
MSG_HOST_ASSIGN_SYSUPDATE_RECV = 0x10
MSG_CLIENT_ASSIGN_ACK = 0x11
MSG_CLIENT_RESYNC_JOIN = 0x18
MSG_CLIENT_READY_ACK = 0x1A

LCS_HDR_STRUCT = struct.Struct(">BBHI")  # byte[0]=0x10, byte[1]=msg_id, pad(2), payload_len(be32)
# Pack explicitly as <BBH then >I -> use "!BBHI" (big-endian u8,u8,u16,u32; u16 pad is 0).


def pack_lcs_message(msg_id: int, payload: bytes) -> bytes:
    """Wrap payload with the 8-byte nn::lcs TCP header."""
    hdr = struct.pack("!BBHI", LCS_PROTO_TAG, msg_id, 0, len(payload))
    return hdr + payload


def recv_lcs_message(stream: Stream) -> tuple[int, bytes] | None:
    """Read one framed nn::lcs message from a stream.

    Returns None on a clean EOF before a new header; raises on truncation
    or protocol violations, mirroring the socket version's semantics.
    """
    hdr = stream.recv_exact(8)
    if hdr is None:
        return None
    tag, msg_id, _pad, payload_len = struct.unpack("!BBHI", hdr)
    if tag != LCS_PROTO_TAG:
        raise ValueError(f"Unexpected LCS protocol tag 0x{tag:02x}")
    if payload_len > 1024 * 1024:
        raise ValueError(f"Suspicious LCS payload length {payload_len}")
    payload = stream.recv_exact(payload_len) if payload_len > 0 else b""
    if payload is None and payload_len > 0:
        raise EOFError("EOF while reading LCS payload")
    return msg_id, (payload or b"")


def build_lcs_advertise_data(
    nickname: str = "PCUpdater",
    carrier_title_id: int | None = None,
    carrier_app_version: int = 0,
    carrier_size: int = 0,
    carrier_display_version: str = "",
    *,
    session_token: int = 0x2B38E6C3,
    accept_join: bool = True,
    current_members: int = 1,
    max_members: int = 8,
    lobby_state: int = 0,
) -> bytes:
    """Build the 256-byte LcsAdvertiseData payload matching FUN_00421668 / FUN_00421928."""
    if not (1 <= max_members <= 8) or not (1 <= current_members <= max_members):
        raise ValueError("Invalid member counts (must satisfy 1 <= current <= max <= 8)")

    buf = bytearray(256)
    buf[0x00] = 0x13
    buf[0x01] = 1 if accept_join else 0
    buf[0x02] = current_members
    buf[0x03] = max_members
    buf[0x04] = 1 if carrier_title_id is not None else 0
    buf[0x06] = lobby_state & 0xFF
    struct.pack_into("<I", buf, 0x10, session_token & 0xFFFFFFFF)

    nick_bytes = nickname.encode("utf-8")[:0x7F]
    buf[0x17:0x17 + len(nick_bytes)] = nick_bytes

    if carrier_title_id is not None:
        buf[0xD8] = 4
        struct.pack_into(">I", buf, 0xDC, carrier_app_version)
        struct.pack_into(">Q", buf, 0xE0, carrier_title_id)
        struct.pack_into(">Q", buf, 0xE8, carrier_size)
        if carrier_display_version:
            ver_bytes = carrier_display_version.encode("utf-8")[:15]
            buf[0xF0:0xF0 + len(ver_bytes)] = ver_bytes

    return bytes(buf)


def build_join_ack(assigned_member_id: int) -> bytes:
    """Build msg 0x07 payload (4 bytes = 12 bytes total on wire): be32(assigned_member_id)."""
    payload = struct.pack("!I", assigned_member_id)
    return pack_lcs_message(MSG_HOST_JOIN_ACK, payload)


def build_lobby_state_broadcast(
    members: list[tuple[int, str]],
    app_block: bytes | None = None,
) -> bytes:
    """Build msg 0x09 payload: app_count=1 + App Block (0x88 + sub*0x100) + 0x8C member entries."""
    blk = app_block if app_block is not None else bytes(0x88)
    header = struct.pack("!BB6x", 1, len(members))
    entries = bytearray()
    for member_id, nick in members:
        entry = bytearray(0x8C)
        struct.pack_into(">I", entry, 0, member_id)
        nb = nick.encode("utf-8")[:0x80]
        entry[11:11 + len(nb)] = nb
        entries.extend(entry)
    return pack_lcs_message(MSG_HOST_LOBBY_STATE, header + blk + bytes(entries))


def build_phase_notify(phase: int) -> bytes:
    """Build msg 0x0c payload (4 bytes)."""
    return pack_lcs_message(MSG_HOST_PHASE, struct.pack("<I", phase))


def build_assign_sysupdate_receiver(
    sender_ip: str,
    sender_member_id: int,
    delivery_info: bytes,
) -> bytes:
    """Build msg 0x10 payload (0x110 = 272 bytes) triggering ReceiveSystemUpdate on Switch 2."""
    if len(delivery_info) != 256:
        raise ValueError(f"delivery_info must be 256 bytes, got {len(delivery_info)}")
    ip_bytes = socket.inet_aton(sender_ip)
    meta = struct.pack("!BBBB4sII", 2, 0x14, 0, 0, ip_bytes, sender_member_id, 0)
    assert len(meta) == 16
    return pack_lcs_message(MSG_HOST_ASSIGN_SYSUPDATE_RECV, meta + delivery_info)


@dataclass
class JoinedClient:
    member_id: int
    nickname: str
    app_count: int
    client_delivery_info: bytes
    app_block: bytes = b""


def parse_join_payload(payload: bytes) -> JoinedClient:
    """Parse msg 0x05 / 0x18 client JOIN payload (>= 0x188 bytes)."""
    if len(payload) < 0x188:
        raise ValueError(f"Client JOIN payload too short: {len(payload)} < 392")
    _flag = payload[0]
    app_count = payload[1]
    raw_nick = payload[3:0x84]
    nick = raw_nick.split(b"\x00", 1)[0].decode("utf-8", errors="replace")
    client_delivery_info = payload[0x88:0x188]
    app_block = bytes(0x88)
    if app_count == 1 and len(payload) >= 0x188 + 0x88:
        sub_cnt = payload[0x188]
        elen = 0x88 + sub_cnt * 0x100
        if len(payload) >= 0x188 + elen:
            app_block = payload[0x188:0x188 + elen]
    return JoinedClient(
        member_id=2,
        nickname=nick or "Switch2",
        app_count=app_count,
        client_delivery_info=client_delivery_info,
        app_block=app_block,
    )


class LcsHostServer:
    """TCP 55555 (0xD903) lobby coordinator for nn::lcs Switch 2 SystemUpdate delivery.

    Transport-agnostic: call handle_stream() once per accepted connection
    with any object satisfying the stream contract (see stream.py).
    """

    def __init__(
        self,
        delivery_info: bytes,
        sender_ip: str,
        host_nickname: str = "PCUpdater",
        auto_start: bool = True,
        on_client_joined: Callable[[JoinedClient], None] | None = None,
        on_transfer_started: Callable[[], None] | None = None,
        on_client_left: Callable[[], None] | None = None,
        on_ready_ack: Callable[[], None] | None = None,
    ) -> None:
        if len(delivery_info) != 256:
            raise ValueError("delivery_info must be 256 bytes")
        self.delivery_info = delivery_info
        self.sender_ip = sender_ip
        self.host_nickname = host_nickname
        self.auto_start = auto_start
        self.on_client_joined = on_client_joined
        self.on_transfer_started = on_transfer_started
        self.on_client_left = on_client_left
        self.on_ready_ack = on_ready_ack

    def handle_stream(self, stream: Stream) -> None:
        """Run the full lobby state machine for one client connection."""
        joined = False
        try:
            res = recv_lcs_message(stream)
            if res is None:
                return
            msg_id, payload = res
            if msg_id not in (MSG_CLIENT_JOIN, MSG_CLIENT_RESYNC_JOIN):
                raise ValueError(f"Expected JOIN (0x05/0x18), got 0x{msg_id:02x}")
            client = parse_join_payload(payload)
            (peer_ver,) = struct.unpack_from("<I", client.client_delivery_info, 0x0C)
            peer_exfat = client.client_delivery_info[0x08]
            peer_plat = client.client_delivery_info[0x1B]
            LOG.info(
                "Client JOIN: nick=%r apps=%d peer_ver=0x%08x plat=%d has_exfat=%d",
                client.nickname, client.app_count, peer_ver, peer_plat, peer_exfat,
            )

            stream.sendall(build_join_ack(client.member_id))
            stream.sendall(
                build_lobby_state_broadcast(
                    [(1, self.host_nickname), (client.member_id, client.nickname)],
                    app_block=client.app_block,
                )
            )
            LOG.info("Sent JOIN ACK (member_id=%d) + Lobby State (0x09)", client.member_id)
            joined = True
            if self.on_client_joined is not None:
                self.on_client_joined(client)

            if not self.auto_start:
                input("Press Enter to instruct Switch 2 to start SystemUpdate download...")
            else:
                time.sleep(0.5)

            stream.sendall(pack_lcs_message(MSG_HOST_START_COMM, b""))
            while True:
                nxt = recv_lcs_message(stream)
                if nxt is None:
                    return
                nid, npayload = nxt
                LOG.info("Received pre-0x0c client msg 0x%02x (len=%d)", nid, len(npayload))
                if nid == MSG_CLIENT_RESYNC_JOIN:
                    break
                if nid == MSG_CLIENT_LEAVE:
                    return

            stream.sendall(build_phase_notify(2))
            while True:
                nxt = recv_lcs_message(stream)
                if nxt is None:
                    return
                nid, npayload = nxt
                LOG.info("Received pre-0x10 client msg 0x%02x (len=%d)", nid, len(npayload))
                if nid == MSG_CLIENT_PHASE_ACK:
                    break
                if nid == MSG_CLIENT_LEAVE:
                    return

            stream.sendall(build_assign_sysupdate_receiver(self.sender_ip, 1, self.delivery_info))
            LOG.info(
                "Sent SystemUpdate trigger (msg 0x10 -> %s:55556); waiting for Ready/Leave...",
                self.sender_ip,
            )
            if self.on_transfer_started is not None:
                self.on_transfer_started()

            while True:
                nxt = recv_lcs_message(stream)
                if nxt is None:
                    break
                nid, _npayload = nxt
                LOG.info("Received post-trigger client msg 0x%02x", nid)
                if nid == MSG_CLIENT_READY_ACK:
                    if self.on_ready_ack is not None:
                        self.on_ready_ack()
                    break
                if nid == MSG_CLIENT_LEAVE:
                    break
        except Exception as exc:
            LOG.error("LCS client error: %s", exc)
        finally:
            try:
                stream.close()
            except OSError:
                pass
            if joined and self.on_client_left is not None:
                self.on_client_left()
