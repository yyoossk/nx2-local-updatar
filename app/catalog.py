#!/usr/bin/env python3
"""Switch 2 firmware catalog indexer (port of AIO nx2-local-updater's catalog logic).

Scans a firmware folder for `<content_id>.nca` / `<content_id>.cnmt.nca` files and
CNMT metadata (stored as `<content_id>.cnmt.nca` whose payload is the plain CNMT,
or as extracted `<content_id>.cnmt` files, matching PC_SERVER's layout):

  CNMT layout (as parsed by nx2_pc_server.py / catalog.c of the AIO package):
    0x00 u64 title_id
    0x08 u32 version
    0x0C u8  meta_type            (3 = SystemUpdate)
    0x0E u16 extended_header_size
    0x10 u16 content_entry_count
    0x12 u16 meta_entry_count
    0x14 u8  attributes
    0x20     extended header (extended_header_size bytes)
    ...      content entries, 56 bytes each (NcmPackagedContentInfo layout:
             sha256[32] + content_id[16] + size_le48[6] + content_type + id_offset)
    ...      meta entries, 16 bytes each (title_id u64 + version u32 + type u8 + attr u8)

Every indexed file is verified: sha256(file bytes)[:16] must equal the content_id
taken from its file name. Files that fail verification are excluded from the index
and counted in `error_count` (they do not abort indexing).
"""

from __future__ import annotations

import hashlib
import struct
from dataclasses import dataclass, field
from pathlib import Path

META_TYPE_SYSTEM_UPDATE = 3
META_TYPE_BOOT_IMAGE_PACKAGE = 4
CONTENT_TYPE_META = 0

SYSTEM_UPDATE_TITLE_ID = 0x0100000000000816
SYSTEM_UPDATE_TITLE_ID_OUNCE = 0x0400000000000816
BIP_EXFAT_TITLE_ID = 0x040000000000081B

PACKAGED_INFO_STRUCT = struct.Struct("<32s16s6sBB")  # 56 bytes

CHUNK_SIZE = 128 * 1024
_CNMT_HEADER_SIZE = 0x20
_CONTENT_ENTRY_SIZE = 56
_META_ENTRY_SIZE = 16


@dataclass(frozen=True)
class FileEntry:
    content_id: bytes
    size: int
    sha256: bytes
    path: Path


@dataclass(frozen=True)
class ContentEntry:
    """One 56-byte CNMT content record (identical layout to PackagedContentInfo)."""

    sha256: bytes
    content_id: bytes
    size: int
    content_type: int
    id_offset: int

    def to_packaged_content_info(self) -> bytes:
        return PACKAGED_INFO_STRUCT.pack(
            self.sha256,
            self.content_id,
            self.size.to_bytes(6, "little"),
            self.content_type,
            self.id_offset,
        )


@dataclass(frozen=True)
class MetaRecord:
    """One 16-byte CNMT meta record (a reference to another title's meta)."""

    title_id: int
    version: int
    meta_type: int
    attributes: int


@dataclass
class MetaEntry:
    title_id: int
    version: int
    meta_type: int
    attributes: int
    file_entry: FileEntry
    extended_data: bytes
    content_entries: list[ContentEntry]
    meta_records: list[MetaRecord]

    def to_packaged_content_info(self) -> bytes:
        """The meta NCA's own PackagedContentInfo (nx2_pc_server.py MetaEntry)."""
        return PACKAGED_INFO_STRUCT.pack(
            self.file_entry.sha256,
            self.file_entry.content_id,
            self.file_entry.size.to_bytes(6, "little"),
            CONTENT_TYPE_META,
            0,
        )


@dataclass
class SystemUpdateInfo:
    title_id: int
    version: int  # CNMT header version of the SystemUpdate meta
    target_version_raw: int  # raw u32 at the start of the meta extended data
    content_count: int  # distinct contents that make up the update
    total_size: int  # sum of those contents' sizes
    variation: int | None = None  # firmware variation, when readable (see below)


def _is_hex32(name: str) -> bool:
    if len(name) != 32:
        return False
    try:
        bytes.fromhex(name)
        return True
    except ValueError:
        return False


def _sha256_file(path: Path) -> tuple[bytes, int]:
    h = hashlib.sha256()
    total = 0
    with path.open("rb") as f:
        while True:
            buf = f.read(CHUNK_SIZE)
            if not buf:
                break
            h.update(buf)
            total += len(buf)
    return h.digest(), total


def _parse_cnmt(raw: bytes, source: str) -> tuple[int, int, int, int, int, bytes, list[ContentEntry], list[MetaRecord]]:
    """Parse one CNMT blob. Returns (title_id, version, meta_type, attributes,
    meta_entry_count, extended_data, content_entries, meta_records)."""
    if len(raw) < _CNMT_HEADER_SIZE:
        raise ValueError(f"Truncated CNMT file: {source}")
    title_id = struct.unpack_from("<Q", raw, 0x00)[0]
    version = struct.unpack_from("<I", raw, 0x08)[0]
    meta_type = raw[0x0C]
    ext_size = struct.unpack_from("<H", raw, 0x0E)[0]
    content_count = struct.unpack_from("<H", raw, 0x10)[0]
    meta_count = struct.unpack_from("<H", raw, 0x12)[0]
    attributes = raw[0x14]

    ext_off = _CNMT_HEADER_SIZE
    extended_data = raw[ext_off : ext_off + ext_size]
    if len(extended_data) != ext_size:
        raise ValueError(f"Truncated CNMT extended header in {source}")

    entries_off = ext_off + ext_size
    content_entries: list[ContentEntry] = []
    for i in range(content_count):
        rec = raw[entries_off + i * _CONTENT_ENTRY_SIZE : entries_off + (i + 1) * _CONTENT_ENTRY_SIZE]
        if len(rec) != _CONTENT_ENTRY_SIZE:
            raise ValueError(f"Truncated CNMT content table in {source}")
        digest, cid, size_le48, ctype, id_off = PACKAGED_INFO_STRUCT.unpack(rec)
        content_entries.append(
            ContentEntry(
                sha256=digest,
                content_id=cid,
                size=int.from_bytes(size_le48, "little"),
                content_type=ctype,
                id_offset=id_off,
            )
        )

    meta_off = entries_off + content_count * _CONTENT_ENTRY_SIZE
    meta_records: list[MetaRecord] = []
    for i in range(meta_count):
        rec = raw[meta_off + i * _META_ENTRY_SIZE : meta_off + (i + 1) * _META_ENTRY_SIZE]
        if len(rec) != _META_ENTRY_SIZE:
            raise ValueError(f"Truncated CNMT meta table in {source}")
        mtid, mver = struct.unpack_from("<QI", rec, 0)
        meta_records.append(
            MetaRecord(title_id=mtid, version=mver, meta_type=rec[12], attributes=rec[13])
        )
    return title_id, version, meta_type, attributes, meta_count, extended_data, content_entries, meta_records


@dataclass
class FirmwareCatalog:
    files_by_id: dict[bytes, FileEntry] = field(default_factory=dict)
    metas_by_key: dict[tuple[int, int, int], MetaEntry] = field(default_factory=dict)
    metas_by_id_type: dict[tuple[int, int], list[MetaEntry]] = field(default_factory=dict)
    system_update: SystemUpdateInfo | None = None
    has_exfat: bool = False
    error_count: int = 0
    errors: list[str] = field(default_factory=list)
    _ticket: bytes | None = None

    # ------------------------------------------------------------------ build

    @classmethod
    def from_folder(cls, path: str | Path) -> "FirmwareCatalog":
        """Index a firmware folder (.nca / .cnmt.nca / .cnmt), verifying SHA-256."""
        fw_dir = Path(path)
        if not fw_dir.is_dir():
            raise FileNotFoundError(f"Firmware directory not found: {fw_dir}")

        cat = cls()

        def note_error(msg: str) -> None:
            cat.error_count += 1
            cat.errors.append(msg)

        nca_paths: dict[bytes, Path] = {}
        cnmt_blobs: list[tuple[bytes, Path, bool]] = []  # (cid, path, is_nca_payload)

        for entry in sorted(fw_dir.iterdir()):
            if not entry.is_file() or entry.name.startswith("."):
                continue
            name = entry.name
            lower = name.lower()
            if lower.endswith(".tik") or "ticket" in lower:
                if cat._ticket is None:
                    cat._ticket = entry.read_bytes()
                continue
            if name.endswith(".cnmt"):
                stem = name[: -len(".cnmt")]
                if _is_hex32(stem):
                    cnmt_blobs.append((bytes.fromhex(stem), entry, False))
                continue
            cid_hex: str | None = None
            is_cnmt_nca = False
            if name.endswith(".cnmt.nca"):
                cand = name[: -len(".cnmt.nca")]
                if _is_hex32(cand):
                    cid_hex = cand
                    is_cnmt_nca = True
            elif name.endswith(".nca"):
                cand = name[: -len(".nca")]
                if _is_hex32(cand):
                    cid_hex = cand
            if cid_hex is None:
                continue
            cid = bytes.fromhex(cid_hex)
            # Prefer .cnmt.nca over a duplicate .nca, as nx2_pc_server.py does.
            if cid not in nca_paths or is_cnmt_nca:
                nca_paths[cid] = entry
            if is_cnmt_nca:
                cnmt_blobs.append((cid, entry, True))

        # Index + verify every content file: sha256(content)[:16] == content_id.
        for cid in sorted(nca_paths):
            fpath = nca_paths[cid]
            digest, size = _sha256_file(fpath)
            if digest[:16] != cid:
                note_error(
                    f"SHA-256 prefix mismatch for {fpath.name}: "
                    f"expected {cid.hex()}, got {digest[:16].hex()}"
                )
                continue
            cat.files_by_id[cid] = FileEntry(content_id=cid, size=size, sha256=digest, path=fpath)

        # Parse CNMTs into meta entries.
        sysupdate_candidates: list[MetaEntry] = []
        for cid, cpath, _is_nca in cnmt_blobs:
            fe = cat.files_by_id.get(cid)
            if fe is None:
                note_error(f"CNMT {cpath.name} has no verified matching content file")
                continue
            try:
                parsed = _parse_cnmt(cpath.read_bytes(), cpath.name)
            except ValueError as exc:
                note_error(str(exc))
                continue
            tid, ver, mtype, attr, _mcnt, ext_data, content_entries, meta_records = parsed
            me = MetaEntry(
                title_id=tid,
                version=ver,
                meta_type=mtype,
                attributes=attr,
                file_entry=fe,
                extended_data=ext_data,
                content_entries=content_entries,
                meta_records=meta_records,
            )
            cat.metas_by_key[(tid, ver, mtype)] = me
            cat.metas_by_id_type.setdefault((tid, mtype), []).append(me)

            # Cross-check this meta's content entries against indexed files.
            for ce in content_entries:
                target = cat.files_by_id.get(ce.content_id)
                if target is None:
                    note_error(
                        f"CNMT {cpath.name} references missing content {ce.content_id.hex()}"
                    )
                elif target.sha256 != ce.sha256 or target.size != ce.size:
                    note_error(
                        f"CNMT {cpath.name} content entry mismatch for {ce.content_id.hex()}"
                    )

            if mtype == META_TYPE_SYSTEM_UPDATE and tid in (
                SYSTEM_UPDATE_TITLE_ID,
                SYSTEM_UPDATE_TITLE_ID_OUNCE,
            ):
                sysupdate_candidates.append(me)
            if tid == BIP_EXFAT_TITLE_ID or (
                mtype == META_TYPE_BOOT_IMAGE_PACKAGE and (attr & 1)
            ):
                cat.has_exfat = True

        if not sysupdate_candidates:
            # Fall back to any SystemUpdate-type meta, like nx2_pc_server.py.
            sysupdate_candidates = [
                me for me in cat.metas_by_key.values() if me.meta_type == META_TYPE_SYSTEM_UPDATE
            ]
        if sysupdate_candidates:
            su_meta = max(sysupdate_candidates, key=lambda m: m.version)
            cat.system_update = cat._build_system_update_info(su_meta)
        return cat

    def _build_system_update_info(self, su_meta: MetaEntry) -> SystemUpdateInfo:
        if len(su_meta.extended_data) >= 4:
            target_raw = struct.unpack_from("<I", su_meta.extended_data, 0)[0]
        else:
            target_raw = su_meta.version

        # Firmware variation: the second u32 of the SystemUpdate extended
        # data, when present and in a plausible range. When it cannot be
        # read this stays None and the caller shows it as unknown (the
        # has_exfat flag is reported separately).
        variation: int | None = None
        if len(su_meta.extended_data) >= 8:
            candidate = struct.unpack_from("<I", su_meta.extended_data, 4)[0]
            if candidate <= 0xFF:
                variation = candidate

        content_ids: set[bytes] = {su_meta.file_entry.content_id}
        for ce in su_meta.content_entries:
            content_ids.add(ce.content_id)
        for rec in su_meta.meta_records:
            sub = self.metas_by_key.get((rec.title_id, rec.version, rec.meta_type))
            if sub is None:
                matches = self.metas_by_id_type.get((rec.title_id, rec.meta_type), [])
                sub = matches[0] if len(matches) == 1 else None
            if sub is None:
                continue
            content_ids.add(sub.file_entry.content_id)
            for ce in sub.content_entries:
                content_ids.add(ce.content_id)

        total = 0
        counted = 0
        for cid in content_ids:
            fe = self.files_by_id.get(cid)
            if fe is not None:
                total += fe.size
                counted += 1
        return SystemUpdateInfo(
            title_id=su_meta.title_id,
            version=su_meta.version,
            target_version_raw=target_raw,
            content_count=counted,
            total_size=total,
            variation=variation,
        )

    # ---------------------------------------------------------------- queries

    @property
    def content_count(self) -> int:
        return len(self.files_by_id)

    @property
    def total_size(self) -> int:
        return sum(fe.size for fe in self.files_by_id.values())

    def packaged_infos(
        self, title_id: int, version: int, meta_type: int
    ) -> list[bytes] | None:
        """PackagedContentInfo (56B) for a meta, as served by nim cmd1.

        Mirrors nx2_pc_server.py: exact (title_id, version, meta_type) match,
        falling back to a unique (title_id, meta_type) match. None if not found.
        """
        me = self.metas_by_key.get((title_id, version, meta_type))
        if me is None:
            matches = self.metas_by_id_type.get((title_id, meta_type), [])
            if len(matches) == 1:
                me = matches[0]
        if me is None:
            return None
        return [me.to_packaged_content_info()]

    def content_info(self, content_id: bytes) -> tuple[Path, int] | None:
        fe = self.files_by_id.get(bytes(content_id))
        if fe is None:
            return None
        return (fe.path, fe.size)

    def common_ticket(self) -> bytes | None:
        return self._ticket
