"""Unit test for main.read_carrier_folder (extracted-folder carrier reader).

Builds a dummy plain-text .cnmt (via catalog's PackagedContentInfo layout)
and a dummy control.nacp in a nested folder, and checks the values read
back. Also checks the failure paths.

Run: .venv/bin/python app/test_carrier.py
"""

from __future__ import annotations

import importlib.util
import struct
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
spec = importlib.util.spec_from_file_location("nx2_main", HERE / "main.py")
main = importlib.util.module_from_spec(spec)
spec.loader.exec_module(main)

from catalog import PACKAGED_INFO_STRUCT  # noqa: E402

FAILURES = []


def check(cond: bool, label: str) -> None:
    print(("[PASS] " if cond else "[FAIL] ") + label)
    if not cond:
        FAILURES.append(label)


def build_cnmt(title_id: int, version: int, sizes: list[int]) -> bytes:
    hdr = bytearray(0x20)
    struct.pack_into("<Q", hdr, 0x00, title_id)
    struct.pack_into("<I", hdr, 0x08, version)
    hdr[0x0C] = 0  # meta_type: Application
    struct.pack_into("<H", hdr, 0x0E, 0)  # extended header size
    struct.pack_into("<H", hdr, 0x10, len(sizes))  # content entry count
    struct.pack_into("<H", hdr, 0x12, 0)  # meta entry count
    body = bytearray()
    for i, size in enumerate(sizes):
        cid = bytes([i + 1]) * 16
        body += PACKAGED_INFO_STRUCT.pack(b"\xAA" * 32, cid,
                                          size.to_bytes(6, "little"), 1, 0)
    return bytes(hdr) + bytes(body)


def build_nacp(display_version: str) -> bytes:
    raw = bytearray(0x4000)
    field = display_version.encode("ascii")
    raw[0x3060:0x3060 + len(field)] = field
    return bytes(raw)


TITLE_ID = 0x0100C3601518C000
VERSION = 0x00040000
SIZES = [1000, 2000, 3456]

with tempfile.TemporaryDirectory() as td:
    root = Path(td)
    nested = root / "extracted" / "0100c3601518c000"
    nested.mkdir(parents=True)
    (nested / "0123456789abcdeffedcba9876543210.cnmt").write_bytes(
        build_cnmt(TITLE_ID, VERSION, SIZES))
    (nested / "control.nacp").write_bytes(build_nacp("4.0.1"))
    (root / "readme.txt").write_text("noise", encoding="utf-8")

    values = main.read_carrier_folder(root)
    check(values["title_id"] == TITLE_ID, f"title_id read back (0x{values['title_id']:016X})")
    check(values["version"] == VERSION, f"version read back (0x{values['version']:08X})")
    check(values["display_version"] == "4.0.1",
          f"display version read back ({values['display_version']!r})")
    check(values["size"] == sum(SIZES), f"total size read back ({values['size']})")

with tempfile.TemporaryDirectory() as td:
    try:
        main.read_carrier_folder(td)
        check(False, "empty folder raises")
    except ValueError as exc:
        check("cnmt" in str(exc), f"empty folder raises a cnmt reason ({exc})")

with tempfile.TemporaryDirectory() as td:
    root = Path(td)
    (root / "x.cnmt").write_bytes(build_cnmt(TITLE_ID, VERSION, SIZES))
    try:
        main.read_carrier_folder(root)
        check(False, "missing control.nacp raises")
    except ValueError as exc:
        check("nacp" in str(exc), f"missing control.nacp raises a nacp reason ({exc})")

try:
    main.read_carrier_folder("/nonexistent-folder-xyz")
    check(False, "missing folder raises")
except ValueError:
    check(True, "missing folder raises")

print()
if FAILURES:
    print(f"{len(FAILURES)} FAILURE(S)")
    sys.exit(1)
print("ALL TESTS PASSED")
