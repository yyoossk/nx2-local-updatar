"""Unit tests for updater: version comparison, release JSON parsing
(asset selection), the latest-release fetch and the asset download
size check. The network is fully mocked.

Run: .venv/bin/python app/test_updater.py
"""

from __future__ import annotations

import io
import json
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import updater  # noqa: E402

FAILURES = []


def check(cond: bool, label: str) -> None:
    print(("[PASS] " if cond else "[FAIL] ") + label)
    if not cond:
        FAILURES.append(label)


# ---- version comparison (tags are YYYYMMDD-HHMM, string order) ----
check(updater.is_newer("20261208-0330", "0"), "a release tag is newer than dev VERSION 0")
check(updater.is_newer("20261208-0330", "20261207-2359"), "later tag is newer")
check(not updater.is_newer("20261208-0330", "20261208-0330"), "same tag is not newer")
check(not updater.is_newer("20261207-2359", "20261208-0000"), "earlier tag is not newer")
check(not updater.is_newer("v1.2.3", "0"), "non-release tags never count as newer")
check(not updater.is_newer("", "0"), "empty tag is not newer")
check(not updater.is_newer("20261208-0330", "20261208-0331"), "one minute older is not newer")

# ---- release parsing ----
RELEASE = {
    "tag_name": "20261208-0330",
    "html_url": "https://github.com/yyoossk/nx2-local-updatar/releases/tag/20261208-0330",
    "assets": [
        {"name": "source.zip", "browser_download_url": "https://example.invalid/source.zip",
         "size": 123},
        {"name": "NX2LocalUpdatar.exe",
         "browser_download_url": "https://example.invalid/NX2LocalUpdatar.exe",
         "size": 53000000},
    ],
}
info = updater.parse_release(RELEASE)
check(info is not None and info["tag"] == "20261208-0330", "release tag parsed")
check(info is not None and info["asset_url"] == "https://example.invalid/NX2LocalUpdatar.exe",
      "the NX2LocalUpdatar.exe asset is selected")
check(info is not None and info["asset_size"] == 53000000, "asset size parsed")
check(info is not None and info["html_url"].endswith("20261208-0330"), "release page URL parsed")
check(updater.parse_release({"tag_name": "20261208-0330", "assets": []}) is None,
      "a release without the exe asset is rejected")
check(updater.parse_release({"tag_name": "nightly", "assets": RELEASE["assets"]}) is None,
      "a release with a non-stamp tag is rejected")
check(updater.parse_release({}) is None, "an empty document is rejected")
check(updater.parse_release("nope") is None, "a non-dict document is rejected")


class FakeResp:
    def __init__(self, data: bytes):
        self._buf = io.BytesIO(data)
        self.headers = {"Content-Length": str(len(data))}

    def read(self, n: int = -1) -> bytes:
        return self._buf.read(n)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def opener_serving(data: bytes):
    def _open(req, timeout=None):
        return FakeResp(data)
    return _open


def opener_broken(req, timeout=None):
    raise OSError("offline")


# ---- fetch_latest over a mocked network ----
got = updater.fetch_latest(opener=opener_serving(json.dumps(RELEASE).encode("utf-8")))
check(got == info, "fetch_latest parses the mocked release document")
check(updater.fetch_latest(opener=opener_broken) is None,
      "fetch_latest returns None when the network is down")
check(updater.fetch_latest(opener=opener_serving(b"not json")) is None,
      "fetch_latest returns None on a malformed document")

# ---- asset download with size verification ----
logs: list[str] = []
payload = b"MZ" + b"\x00" * 1000
with tempfile.TemporaryDirectory() as td:
    dest = Path(td) / "NX2LocalUpdatar.exe"
    ok = updater.download_asset("https://example.invalid/x.exe", dest,
                                len(payload), logs.append,
                                opener=opener_serving(payload))
    check(ok and dest.read_bytes() == payload, "asset downloads and matches its size")
    ok = updater.download_asset("https://example.invalid/x.exe", dest,
                                len(payload) + 5, logs.append,
                                opener=opener_serving(payload))
    check(not ok, "a size mismatch fails the download")
    ok = updater.download_asset("https://example.invalid/x.exe", dest,
                                None, logs.append, opener=opener_broken)
    check(not ok, "a network failure fails the download")

    # ---- swap script keeps the old exe as .old and relaunches ----
    bat = Path(td) / "swap.bat"
    updater.build_swap_bat(Path(r"C:\Apps\NX2LocalUpdatar.exe"),
                           Path(r"C:\Temp\NX2LocalUpdatar.exe"), bat)
    text = bat.read_text(encoding="ascii")
    check(".old" in text, "swap script keeps the current exe as .old")
    check(r"C:\Apps\NX2LocalUpdatar.exe" in text, "swap script targets the current exe")
    check('start ""' in text, "swap script relaunches the app")

check(updater.LATEST_URL ==
      "https://api.github.com/repos/yyoossk/nx2-local-updatar/releases/latest",
      "latest-release endpoint is the project's own repository")

print()
if FAILURES:
    print(f"{len(FAILURES)} FAILURE(S)")
    sys.exit(1)
print("ALL TESTS PASSED")
