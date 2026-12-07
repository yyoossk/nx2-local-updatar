#!/usr/bin/env python3
"""Self-test for catalog.py + delivery_info.py (+ prod.keys parsing in keys.py).

Builds a synthetic firmware folder:
  - a fake content .nca (random bytes, file name = sha256(content) hex + ".nca")
  - a sub-meta .cnmt.nca whose CNMT has a content entry pointing at that .nca
  - a SystemUpdate .cnmt.nca (title 0100000000000816, meta_type 3) whose CNMT has
    a meta record for the sub-meta, a content entry for the .nca, and the target
    version as a raw u32 in its extended data
  - one .nca whose file name does NOT match sha256(content)[:16] (must be rejected)

Run: .venv/bin/python app/test_catalog.py
"""

from __future__ import annotations

import hashlib
import hmac
import os
import struct
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from catalog import FirmwareCatalog  # noqa: E402
from delivery_info import build_delivery_info  # noqa: E402
import keys as keys_mod  # noqa: E402

TARGET_VERSION_RAW = 0x5C01753C  # 23.0.1 packed system version
SYSUP_TID = 0x0100000000000816
SUBMETA_TID = 0x0100000000002000
SUBMETA_VERSION = 7


def make_cnmt(
    title_id: int,
    version: int,
    meta_type: int,
    extended_data: bytes = b"",
    content_entries: list[tuple[bytes, bytes, int, int, int]] = (),
    meta_records: list[tuple[int, int, int, int]] = (),
    attributes: int = 0,
) -> bytes:
    hdr = struct.pack(
        "<QIBBHHHBB",
        title_id,
        version,
        meta_type,
        0,
        len(extended_data),
        len(content_entries),
        len(meta_records),
        attributes,
        0,
    )
    hdr = hdr.ljust(0x20, b"\x00")
    out = bytearray(hdr)
    out += extended_data
    for digest, cid, size, ctype, id_off in content_entries:
        out += struct.pack("<32s16s6sBB", digest, cid, size.to_bytes(6, "little"), ctype, id_off)
    for mtid, mver, mtype, mattr in meta_records:
        out += struct.pack("<QIBB2x", mtid, mver, mtype, mattr)
    return bytes(out)


def build_synthetic_fw(fw_dir: Path) -> dict:
    content = os.urandom(4096)
    content_sha = hashlib.sha256(content).digest()
    content_cid = content_sha[:16]
    (fw_dir / f"{content_cid.hex()}.nca").write_bytes(content)

    submeta = make_cnmt(
        SUBMETA_TID,
        SUBMETA_VERSION,
        1,
        content_entries=[(content_sha, content_cid, len(content), 2, 0)],
    )
    submeta_cid = hashlib.sha256(submeta).digest()[:16]
    (fw_dir / f"{submeta_cid.hex()}.cnmt.nca").write_bytes(submeta)

    sysupdate = make_cnmt(
        SYSUP_TID,
        TARGET_VERSION_RAW,
        3,
        extended_data=struct.pack("<I", TARGET_VERSION_RAW),
        content_entries=[(content_sha, content_cid, len(content), 2, 0)],
        meta_records=[(SUBMETA_TID, SUBMETA_VERSION, 1, 0)],
    )
    sysup_cid = hashlib.sha256(sysupdate).digest()[:16]
    (fw_dir / f"{sysup_cid.hex()}.cnmt.nca").write_bytes(sysupdate)

    bad = os.urandom(1024)
    bad_cid = hashlib.sha256(b"not the content").digest()[:16]
    assert bad_cid != hashlib.sha256(bad).digest()[:16]
    (fw_dir / f"{bad_cid.hex()}.nca").write_bytes(bad)

    return {
        "content": content,
        "content_sha": content_sha,
        "content_cid": content_cid,
        "submeta": submeta,
        "submeta_cid": submeta_cid,
        "sysupdate": sysupdate,
        "sysup_cid": sysup_cid,
        "bad_cid": bad_cid,
    }


def test_catalog() -> None:
    with tempfile.TemporaryDirectory() as td:
        fw_dir = Path(td)
        fx = build_synthetic_fw(fw_dir)

        cat = FirmwareCatalog.from_folder(fw_dir)

        # (1) Indexing works and the SystemUpdate meta is detected.
        assert cat.system_update is not None, "SystemUpdate meta not detected"
        assert cat.system_update.title_id == SYSUP_TID
        assert cat.system_update.target_version_raw == TARGET_VERSION_RAW
        assert cat.content_count == 3, f"content_count={cat.content_count}"
        assert cat.total_size == len(fx["content"]) + len(fx["submeta"]) + len(fx["sysupdate"])
        assert cat.system_update.content_count == 3
        assert cat.system_update.total_size == cat.total_size
        print("[PASS] (1) catalog indexing + SystemUpdate detection")

        # (2) packaged_infos returns the meta's 56-byte PackagedContentInfo.
        infos = cat.packaged_infos(SYSUP_TID, TARGET_VERSION_RAW, 3)
        assert infos is not None and len(infos) == 1
        info = infos[0]
        assert len(info) == 56
        digest, cid, size_le48, ctype, id_off = struct.unpack("<32s16s6sBB", info)
        assert digest == hashlib.sha256(fx["sysupdate"]).digest()
        assert cid == fx["sysup_cid"]
        assert int.from_bytes(size_le48, "little") == len(fx["sysupdate"])
        assert ctype == 0 and id_off == 0
        # Fallback: unique (title_id, meta_type) match with a wrong version.
        assert cat.packaged_infos(SUBMETA_TID, 999, 1) is not None
        assert cat.packaged_infos(0x0100000000009999, 0, 1) is None
        # content_info resolves the fake content NCA.
        ci = cat.content_info(fx["content_cid"])
        assert ci is not None and ci[1] == len(fx["content"]) and ci[0].is_file()
        assert cat.common_ticket() is None
        print("[PASS] (2) packaged_infos / content_info")

        # (3) DeliveryInfo: 256 bytes, HMAC verifies, version field matches.
        hmac_key = bytes(range(32))
        info256 = build_delivery_info(cat, hmac_key)
        assert len(info256) == 256
        ver = struct.unpack_from("<I", info256, 0x0C)[0]
        assert ver == TARGET_VERSION_RAW, f"version 0x{ver:08x} != 0x{TARGET_VERSION_RAW:08x}"
        su_id = struct.unpack_from("<Q", info256, 0x20)[0]
        assert su_id == SYSUP_TID
        expected_mac = hmac.digest(hmac_key, info256[:0xE0], "sha256")
        assert info256[0xE0:] == expected_mac, "HMAC-SHA256 mismatch"
        print("[PASS] (3) build_delivery_info layout + HMAC + target version")

        # (4) The SHA-256-mismatched file is rejected and counted as an error.
        assert cat.content_info(fx["bad_cid"]) is None
        assert fx["bad_cid"] not in cat.files_by_id
        assert cat.error_count >= 1, f"error_count={cat.error_count}"
        print(f"[PASS] (4) sha256-mismatched file rejected (error_count={cat.error_count})")


def test_keys_parsing() -> None:
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        pk = td / "prod.keys"
        pk.write_text(
            "# comment\n"
            f"header_key = {bytes(range(32)).hex()}\n"
            f"master_key_00 = {bytes(range(16)).hex()}\n"
            f"aes_kek_generation_source = {bytes(range(16)).hex()}\n"
            f"aes_key_generation_source = {bytes(range(16)).hex()}\n"
            "not_a_key_line\n"
            "broken = zzzz\n",
            encoding="utf-8",
        )
        parsed = keys_mod.load_prod_keys(pk)
        assert parsed["header_key"] == bytes(range(32))
        assert parsed["master_key_00"] == bytes(range(16))
        assert "broken" not in parsed

        # Missing NX1 firmware folder -> FileNotFoundError from derive_secrets.
        try:
            keys_mod.derive_secrets(pk, td / "no_such_fw")
        except FileNotFoundError:
            pass
        else:
            raise AssertionError("derive_secrets should raise FileNotFoundError for missing NX1 fw")

        # prod.keys without the required base keys -> ValueError.
        pk2 = td / "prod2.keys"
        pk2.write_text(f"header_key = {bytes(range(32)).hex()}\n", encoding="utf-8")
        try:
            keys_mod.derive_secrets(pk2, td)
        except ValueError:
            pass
        else:
            raise AssertionError("derive_secrets should raise ValueError for missing base keys")
        print("[PASS] keys.load_prod_keys parsing + derive_secrets input validation")


def main() -> int:
    test_catalog()
    test_keys_parsing()
    print("[PASS] all catalog / delivery_info / keys tests")
    return 0


if __name__ == "__main__":
    sys.exit(main())
