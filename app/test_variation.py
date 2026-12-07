"""Unit test for catalog variation reading (SystemUpdateInfo.variation).

Builds synthetic firmware folders whose SystemUpdate .cnmt.nca carries
(a) a variation u32 in the extended data and (b) only the version u32,
and checks what FirmwareCatalog reports.

Run: .venv/bin/python app/test_variation.py
"""

from __future__ import annotations

import hashlib
import struct
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from catalog import FirmwareCatalog  # noqa: E402

FAILURES = []


def check(cond: bool, label: str) -> None:
    print(("[PASS] " if cond else "[FAIL] ") + label)
    if not cond:
        FAILURES.append(label)


def make_cnmt(title_id: int, version: int, meta_type: int,
              extended_data: bytes = b"") -> bytes:
    hdr = struct.pack("<QIBBHHHBB", title_id, version, meta_type, 0,
                      len(extended_data), 0, 0, 0, 0)
    return hdr.ljust(0x20, b"\x00") + extended_data


SYSUP_TID = 0x0100000000000816
TARGET_RAW = 0x5C01753C


def build_fw(fw_dir: Path, extended_data: bytes) -> None:
    cnmt = make_cnmt(SYSUP_TID, 1, 3, extended_data)
    cid = hashlib.sha256(cnmt).digest()[:16]
    (fw_dir / f"{cid.hex()}.cnmt.nca").write_bytes(cnmt)


with tempfile.TemporaryDirectory() as td:
    fw = Path(td)
    build_fw(fw, struct.pack("<II", TARGET_RAW, 12))
    cat = FirmwareCatalog.from_folder(fw)
    check(cat.system_update is not None, "system update detected (with variation)")
    check(cat.system_update.variation == 12,
          f"variation read from cnmt extended data (got {cat.system_update.variation})")
    check(cat.system_update.target_version_raw == TARGET_RAW,
          "target version still read from extended data")

with tempfile.TemporaryDirectory() as td:
    fw = Path(td)
    build_fw(fw, struct.pack("<I", TARGET_RAW))
    cat = FirmwareCatalog.from_folder(fw)
    check(cat.system_update is not None, "system update detected (no variation field)")
    check(cat.system_update.variation is None,
          f"variation is None when the field is absent (got {cat.system_update.variation})")

with tempfile.TemporaryDirectory() as td:
    fw = Path(td)
    build_fw(fw, struct.pack("<II", TARGET_RAW, 0x12345678))
    cat = FirmwareCatalog.from_folder(fw)
    check(cat.system_update.variation is None,
          "implausible variation value is not trusted")

print()
if FAILURES:
    print(f"{len(FAILURES)} FAILURE(S)")
    sys.exit(1)
print("ALL TESTS PASSED")
