"""nim contents delivery server on TCP 55556 (0xD904).

Port of the nim session handler from the AIO PC_SERVER nx2_pc_server.py,
retargeted from raw sockets to the transport stream contract in stream.py
(recv_exact / sendall / close) so it can run over the userspace TCP stack
in production.

Wire format (all little-endian), 16-byte header:
    u32 magic ("LDRq" request / "LDRs" reply), u8 msg_id, u8 pad,
    u16 meta_size, i64 data_size
followed by meta_size bytes of meta (read and discarded), then the
message body of data_size bytes.

Messages:
    0 Exit                        -> end session, no reply
    1 GetMetaPackagedContentInfo  -> body: 16B MetaKey; reply: 56B x N
                                     PackagedContentInfo (N=1 in practice)
    2 GetContent                  -> body: 24B (content_id 16B, flag u8);
                                     reply: raw content bytes streamed
    3 GetCommonTicket             -> reply: common ticket bytes
    4 UpdateProgress              -> body: 8B i64 total; reply: empty,
                                     total reported via on_progress

The catalog is supplied by the caller and must provide:
    packaged_infos(title_id, version, meta_type) -> list[bytes(56)] | None
    content_info(content_id: bytes(16)) -> tuple[path, size] | None
    common_ticket() -> bytes | None
"""

from __future__ import annotations

import logging
import struct
import time
from collections.abc import Callable
from pathlib import Path
from typing import Protocol

try:
    from .stream import Stream
except ImportError:  # running as loose modules (tests)
    from stream import Stream

LOG = logging.getLogger("nim_server")

DELIVERY_PORT_DEFAULT = 55556

DELIVERY_MAGIC_REQUEST = 0x7152444C  # "LDRq"
DELIVERY_MAGIC_REPLY = 0x7352444C    # "LDRs"

MSG_EXIT = 0
MSG_GET_META_PACKAGED_CONTENT_INFO = 1
MSG_GET_CONTENT = 2
MSG_GET_COMMON_TICKET = 3
MSG_UPDATE_PROGRESS = 4

DELIVERY_HEADER_STRUCT = struct.Struct("<IBBHq")          # 16 bytes
META_KEY_STRUCT = struct.Struct("<QIBB2x")                # 16 bytes
GET_CONTENT_ARG_STRUCT = struct.Struct("<16sB7x")         # 24 bytes
PACKAGED_INFO_STRUCT = struct.Struct("<32s16s6sBB")       # 56 bytes

CHUNK_SIZE = 128 * 1024


class Catalog(Protocol):
    """Contract the firmware catalog (catalog.py) must satisfy."""

    def packaged_infos(
        self, title_id: int, version: int, meta_type: int
    ) -> list[bytes] | None: ...

    def content_info(self, content_id: bytes) -> tuple[Path | str, int] | None: ...

    def common_ticket(self) -> bytes | None: ...


def _send_reply_header(stream: Stream, msg_id: int, data_size: int) -> None:
    hdr = DELIVERY_HEADER_STRUCT.pack(DELIVERY_MAGIC_REPLY, msg_id, 0, 0, data_size)
    stream.sendall(hdr)


class NimServer:
    """Serves nim contents-delivery sessions from a firmware catalog."""

    def __init__(self, catalog: Catalog) -> None:
        self.catalog = catalog

    def handle_stream(
        self,
        stream: Stream,
        on_progress: Callable[[int], None] | None = None,
        on_missing: Callable[[str, str], None] | None = None,
    ) -> None:
        """Serve one Switch / Switch 2 Contents Delivery session.

        on_missing, when given, is called as on_missing(kind, target)
        just before a session fails because the client asked for a meta
        (kind="meta", target="0x<tid> v0x<version> type=<n>") or a
        content (kind="content", target=<content_id hex>) that the
        catalog does not have, so the caller can surface the reason.
        """
        total_streamed = 0
        total_reported: int | None = None
        meta_count = 0
        content_count = 0

        try:
            while True:
                raw_hdr = stream.recv_exact(DELIVERY_HEADER_STRUCT.size)
                if raw_hdr is None:
                    LOG.info("nim client disconnected cleanly")
                    break
                magic, msg_id, _pad, meta_size, data_size = DELIVERY_HEADER_STRUCT.unpack(raw_hdr)
                if magic != DELIVERY_MAGIC_REQUEST:
                    raise ValueError(f"Invalid delivery magic 0x{magic:08x}")
                if data_size < 0:
                    raise ValueError(f"Negative data_size {data_size}")
                if meta_size > 0x1000:
                    raise ValueError(f"meta_size too large: {meta_size}")
                if meta_size > 0:
                    stream.recv_exact(meta_size)

                if msg_id == MSG_EXIT:
                    LOG.info("Client requested Exit (meta=%d, content=%d, bytes=%d)",
                             meta_count, content_count, total_streamed)
                    break

                if msg_id == MSG_GET_META_PACKAGED_CONTENT_INFO:
                    if data_size != META_KEY_STRUCT.size:
                        raise ValueError(f"GetMetaPackagedContentInfo expected 16B, got {data_size}")
                    key_bytes = stream.recv_exact(META_KEY_STRUCT.size)
                    assert key_bytes is not None
                    tid, ver, mtype, _install_type = META_KEY_STRUCT.unpack(key_bytes)
                    infos = self.catalog.packaged_infos(tid, ver, mtype)
                    if not infos:
                        if on_missing is not None:
                            on_missing("meta", f"0x{tid:016x} v0x{ver:08x} type={mtype}")
                        raise KeyError(
                            f"Meta not found: title_id=0x{tid:016x} ver=0x{ver:08x} type={mtype}"
                        )
                    payload = b"".join(infos)
                    _send_reply_header(stream, MSG_GET_META_PACKAGED_CONTENT_INFO, len(payload))
                    stream.sendall(payload)
                    meta_count += 1
                    LOG.debug("Meta[%d] 0x%016x v0x%08x -> %d info(s)",
                              meta_count, tid, ver, len(infos))

                elif msg_id == MSG_GET_CONTENT:
                    if data_size != GET_CONTENT_ARG_STRUCT.size:
                        raise ValueError(f"GetContent expected 24B, got {data_size}")
                    arg_bytes = stream.recv_exact(GET_CONTENT_ARG_STRUCT.size)
                    assert arg_bytes is not None
                    cid, flag = GET_CONTENT_ARG_STRUCT.unpack(arg_bytes)
                    found = self.catalog.content_info(cid)
                    if found is None:
                        if on_missing is not None:
                            on_missing("content", cid.hex())
                        raise KeyError(f"ContentId not found: {cid.hex()}")
                    path, size = found

                    t0 = time.monotonic()
                    _send_reply_header(stream, MSG_GET_CONTENT, size)
                    sent = 0
                    with open(path, "rb") as f:
                        while True:
                            chunk = f.read(CHUNK_SIZE)
                            if not chunk:
                                break
                            stream.sendall(chunk)
                            sent += len(chunk)
                    if sent != size:
                        raise ValueError(
                            f"Content size mismatch for {cid.hex()}: catalog says {size}, file gave {sent}"
                        )
                    dt = max(time.monotonic() - t0, 1e-6)
                    content_count += 1
                    if flag == 0:
                        total_streamed += size
                    LOG.info(
                        "Sent[%d] %s (%d bytes in %.2fs, %.1f MB/s)",
                        content_count, cid.hex(), size, dt, (size / (1024 * 1024)) / dt,
                    )

                elif msg_id == MSG_GET_COMMON_TICKET:
                    if data_size > 0:
                        stream.recv_exact(data_size)  # discard any request body
                    ticket = self.catalog.common_ticket()
                    if ticket is None:
                        raise KeyError("No common ticket available")
                    _send_reply_header(stream, MSG_GET_COMMON_TICKET, len(ticket))
                    stream.sendall(ticket)
                    LOG.debug("Sent common ticket (%d bytes)", len(ticket))

                elif msg_id == MSG_UPDATE_PROGRESS:
                    if data_size != 8:
                        raise ValueError(f"UpdateProgress expected 8B, got {data_size}")
                    prog_bytes = stream.recv_exact(8)
                    assert prog_bytes is not None
                    (total_reported,) = struct.unpack("<q", prog_bytes)
                    if on_progress is not None:
                        on_progress(total_reported)
                    _send_reply_header(stream, MSG_UPDATE_PROGRESS, 0)
                    LOG.info("Client UpdateProgress total_size = %d bytes", total_reported)

                else:
                    raise ValueError(f"Unsupported delivery message id={msg_id}")
        except Exception as exc:
            LOG.error("nim session error: %s", exc)
        finally:
            try:
                stream.close()
            except OSError:
                pass
