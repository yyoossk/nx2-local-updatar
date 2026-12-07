"""Unit tests for pokeldn_fetch: candidate resolution, environment
priority, safe zip extraction and the download-install path.

Everything runs against dummy trees and in-memory zips; no real
pokeldn checkout is imported or executed, and no network is used
(the one live-download check lives outside this file).

Run: .venv/bin/python app/test_pokeldn_fetch.py
"""

from __future__ import annotations

import io
import os
import sys
import tempfile
import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import pokeldn_fetch  # noqa: E402

FAILURES = []


def check(cond: bool, label: str) -> None:
    print(("[PASS] " if cond else "[FAIL] ") + label)
    if not cond:
        FAILURES.append(label)


def make_checkout(root: Path) -> Path:
    net = root / "pokeldn" / "ldn" / "network.py"
    net.parent.mkdir(parents=True, exist_ok=True)
    net.write_text("# dummy network module\n", encoding="utf-8")
    return root


def make_zip(top: str, include_evil: bool) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(f"{top}/pokeldn/ldn/network.py", "# dummy\n")
        zf.writestr(f"{top}/pokeldn/__init__.py", "")
        zf.writestr(f"{top}/README.md", "dummy\n")
        if include_evil:
            zf.writestr("../evil.txt", "evil")
            zf.writestr(f"{top}/../../evil2.txt", "evil")
    return buf.getvalue()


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
    raise OSError("network is down")


logs: list[str] = []
log = logs.append

with tempfile.TemporaryDirectory() as td:
    tmp = Path(td)
    env_root = make_checkout(tmp / "envroot")
    dev_root = make_checkout(tmp / "devroot")
    user_root = make_checkout(tmp / "userroot")
    empty_dir = tmp / "empty"
    empty_dir.mkdir()

    orig_dev = pokeldn_fetch.dev_pokeldn_dir
    orig_user = pokeldn_fetch.user_pokeldn_dir
    pokeldn_fetch.dev_pokeldn_dir = lambda: dev_root
    pokeldn_fetch.user_pokeldn_dir = lambda: user_root
    try:
        # ---- validity marker ----
        check(pokeldn_fetch.is_valid_checkout(env_root), "dummy checkout is valid")
        check(not pokeldn_fetch.is_valid_checkout(empty_dir), "empty dir is not valid")

        # ---- environment variable wins over dev and user dirs ----
        os.environ["NX2_POKELDN_PATH"] = str(env_root)
        check(pokeldn_fetch.candidate_roots()[0] == env_root,
              "env var is the first candidate")
        check(pokeldn_fetch.find_existing() == env_root,
              "find_existing prefers the env var checkout")
        got = pokeldn_fetch.ensure_pokeldn(log, opener=opener_broken)
        check(got == env_root, "ensure returns the existing checkout without downloading")

        # ---- invalid env path falls through to the dev layout ----
        os.environ["NX2_POKELDN_PATH"] = str(empty_dir)
        check(pokeldn_fetch.find_existing() == dev_root,
              "invalid env path falls through to the dev checkout")

        # ---- user data dir is the last resort ----
        pokeldn_fetch.dev_pokeldn_dir = lambda: empty_dir
        check(pokeldn_fetch.find_existing() == user_root,
              "user data checkout is found when env and dev are unusable")
        del os.environ["NX2_POKELDN_PATH"]

        # ---- safe extraction refuses traversal entries ----
        extract_dir = tmp / "extract"
        extract_dir.mkdir()
        zip_path = tmp / "test.zip"
        zip_path.write_bytes(make_zip("pokeldn-deadbeef", include_evil=True))
        pokeldn_fetch._safe_extract(zip_path, extract_dir, log)
        check((extract_dir / "pokeldn-deadbeef" / "pokeldn" / "ldn" / "network.py").is_file(),
              "safe extract installs the checkout files")
        check(not (tmp / "evil.txt").exists() and not (tmp / "evil2.txt").exists(),
              "path traversal entries are refused")
        check(any("unsafe zip entry" in line for line in logs),
              "skipped traversal entries are logged")

        # ---- full fetch path with a fake opener ----
        dest = tmp / "installed"
        got = pokeldn_fetch._fetch_into(
            dest, log, "https://example.invalid/pokeldn.zip",
            opener=opener_serving(make_zip("pokeldn-deadbeef", include_evil=False)))
        check(got == dest and pokeldn_fetch.is_valid_checkout(dest),
              "fetch installs a valid checkout at the destination")

        # ---- download failure returns None instead of raising ----
        pokeldn_fetch.dev_pokeldn_dir = lambda: empty_dir
        pokeldn_fetch.user_pokeldn_dir = lambda: tmp / "nowhere"
        got = pokeldn_fetch.ensure_pokeldn(log, opener=opener_broken)
        check(got is None, "ensure returns None when the download fails")

        # ---- archive without a checkout is rejected ----
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("pokeldn-deadbeef/README.md", "no code here\n")
        got = pokeldn_fetch._fetch_into(
            tmp / "bad", log, "https://example.invalid/x.zip",
            opener=opener_serving(buf.getvalue()))
        check(got is None, "an archive without pokeldn/ldn/network.py is rejected")
    finally:
        pokeldn_fetch.dev_pokeldn_dir = orig_dev
        pokeldn_fetch.user_pokeldn_dir = orig_user
        os.environ.pop("NX2_POKELDN_PATH", None)

# ---- pinned upstream coordinates ----
check(pokeldn_fetch.UPSTREAM_OWNER == "Decryptu"
      and pokeldn_fetch.UPSTREAM_REPO == "pokeldn",
      "upstream is Decryptu/pokeldn")
check(pokeldn_fetch.UPSTREAM_COMMIT == "d4f38ddb792020b58938abf5ce268073320ba346",
      "upstream commit is the tested checkout's commit")
check(pokeldn_fetch.UPSTREAM_ZIP_URL ==
      "https://codeload.github.com/Decryptu/pokeldn/zip/"
      "d4f38ddb792020b58938abf5ce268073320ba346",
      "zip URL is the codeload URL of the pinned commit")

print()
if FAILURES:
    print(f"{len(FAILURES)} FAILURE(S)")
    sys.exit(1)
print("ALL TESTS PASSED")
