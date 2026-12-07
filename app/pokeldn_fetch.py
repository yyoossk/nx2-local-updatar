"""Locate the pokeldn checkout, downloading it on first use.

The published form of NX2LocalUpdatar ships only its own sources; the
pokeldn base library (AGPL-3.0 / GPL-3.0) is not bundled. At runtime it
is resolved in this order:

    1. $NX2_POKELDN_PATH
    2. the development layout: <project root>/refs/pokeldn
    3. the per-user data folder: <app data>/pokeldn
       (Windows: %APPDATA%\\nx2-local-updatar\\pokeldn,
        elsewhere: ~/.config/nx2-local-updatar/pokeldn)

If none of those holds a usable checkout, the pinned upstream commit
is downloaded as a zip from GitHub (codeload) and extracted into
location 3. A checkout counts as usable when pokeldn/ldn/network.py
exists inside it (the same marker ldn_host's import relies on).

Downloads never raise out of ensure_pokeldn(): failures are reported
through the log callback and None is returned, so the app keeps
working offline for everything that does not need the radio.
"""

from __future__ import annotations

import os
import shutil
import tempfile
import threading
import urllib.request
import zipfile
from collections.abc import Callable
from pathlib import Path

UPSTREAM_OWNER = "Decryptu"
UPSTREAM_REPO = "pokeldn"
UPSTREAM_COMMIT = "d4f38ddb792020b58938abf5ce268073320ba346"
UPSTREAM_ZIP_URL = (
    f"https://codeload.github.com/{UPSTREAM_OWNER}/{UPSTREAM_REPO}"
    f"/zip/{UPSTREAM_COMMIT}"
)
USER_AGENT = "NX2LocalUpdatar"
DOWNLOAD_TIMEOUT = 120

LogFn = Callable[[str], None]

# Serialise concurrent ensure calls (startup thread + a retry from the
# connection check / delivery workers) so the zip is fetched only once.
_ensure_lock = threading.Lock()


def app_data_dir() -> Path:
    """The per-user data folder, same base as main.settings_path()."""
    if os.name == "nt":
        base = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
        return Path(base) / "nx2-local-updatar"
    return Path.home() / ".config" / "nx2-local-updatar"


def user_pokeldn_dir() -> Path:
    return app_data_dir() / "pokeldn"


def dev_pokeldn_dir() -> Path:
    """<project root>/refs/pokeldn (this file lives in <root>/app)."""
    return Path(__file__).resolve().parent.parent / "refs" / "pokeldn"


def is_valid_checkout(root: Path) -> bool:
    return (Path(root) / "pokeldn" / "ldn" / "network.py").is_file()


def candidate_roots() -> list[Path]:
    roots: list[Path] = []
    env = os.environ.get("NX2_POKELDN_PATH")
    if env:
        roots.append(Path(env).expanduser())
    roots.append(dev_pokeldn_dir())
    roots.append(user_pokeldn_dir())
    return roots


def find_existing() -> Path | None:
    """First usable checkout among the candidates, without downloading."""
    for root in candidate_roots():
        if is_valid_checkout(root):
            return root
    return None


def _safe_extract(zip_path: Path, dest_dir: Path, log: LogFn) -> None:
    """Extract `zip_path` under `dest_dir`, refusing path traversal.

    Entries that are absolute or would land outside dest_dir are
    skipped (and logged), never written.
    """
    dest_root = dest_dir.resolve()
    with zipfile.ZipFile(zip_path) as zf:
        for info in zf.infolist():
            name = info.filename
            if not name or name.endswith("/"):
                continue
            target = (dest_root / name).resolve()
            if target != dest_root and dest_root not in target.parents:
                log(f"[pokeldn] skipped unsafe zip entry: {name}")
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(info) as src, open(target, "wb") as dst:
                shutil.copyfileobj(src, dst, length=1 << 16)


def _download_zip(url: str, zip_path: Path, log: LogFn, opener=None) -> None:
    """Stream `url` to `zip_path`, logging progress about every 10%."""
    open_url = opener or urllib.request.urlopen
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with open_url(req, timeout=DOWNLOAD_TIMEOUT) as resp:
        total = int(resp.headers.get("Content-Length") or 0)
        done = 0
        last_pct = -1
        with open(zip_path, "wb") as out:
            while True:
                chunk = resp.read(1 << 16)
                if not chunk:
                    break
                out.write(chunk)
                done += len(chunk)
                if total > 0:
                    pct = done * 100 // total
                    if pct >= last_pct + 10:
                        last_pct = pct
                        log(f"[pokeldn] downloading the base library... {pct}%")
    log(f"[pokeldn] download finished ({done} bytes)")


def _copy_tree(src: Path, dest: Path) -> None:
    """Copy a tree with plain stream I/O.

    shutil.copytree is avoided on purpose: on Windows it goes through
    the CopyFile2 API, which some environments (notably Wine) do not
    implement, aborting the calling thread.
    """
    for root, _dirs, files in os.walk(src):
        out_dir = dest / Path(root).relative_to(src)
        out_dir.mkdir(parents=True, exist_ok=True)
        for name in files:
            with open(Path(root) / name, "rb") as fsrc, \
                    open(out_dir / name, "wb") as fdst:
                shutil.copyfileobj(fsrc, fdst, length=1 << 16)


def _install_tree(src: Path, dest: Path, log: LogFn) -> None:
    """Move the validated tree at `src` into place at `dest`.

    The tree is first stream-copied to a staging sibling of `dest`
    (same folder, hence same volume) and then renamed over `dest`,
    so the final step is a metadata-only rename.
    """
    dest.parent.mkdir(parents=True, exist_ok=True)
    staging = dest.parent / (dest.name + ".staging")
    if staging.exists():
        shutil.rmtree(staging)
    _copy_tree(src, staging)
    if dest.exists():
        shutil.rmtree(dest)
    os.rename(staging, dest)


def _fetch_into(dest: Path, log: LogFn, url: str, opener=None) -> Path | None:
    """Download the pinned upstream zip and install it at `dest`.

    The codeload zip wraps everything in a single top folder
    (pokeldn-<commit>); that folder's contents become `dest` itself.
    Returns dest when the installed tree passes is_valid_checkout().
    """
    with tempfile.TemporaryDirectory(prefix="nx2-pokeldn-") as tmp:
        tmpdir = Path(tmp)
        zip_path = tmpdir / "pokeldn.zip"
        log(f"[pokeldn] downloading the base library from {url}")
        _download_zip(url, zip_path, log, opener=opener)
        extract_dir = tmpdir / "extract"
        extract_dir.mkdir()
        _safe_extract(zip_path, extract_dir, log)
        tops = [p for p in extract_dir.iterdir() if p.is_dir()]
        src = next((p for p in tops if is_valid_checkout(p)), None)
        if src is None and is_valid_checkout(extract_dir):
            src = extract_dir
        if src is None:
            log("[pokeldn] the downloaded archive did not contain a usable checkout")
            return None
        _install_tree(src, dest, log)
    if is_valid_checkout(dest):
        log(f"[pokeldn] base library installed at {dest}")
        return dest
    log("[pokeldn] the installed base library failed validation")
    return None


def ensure_pokeldn(log: LogFn, *, url: str = UPSTREAM_ZIP_URL,
                   dest: Path | None = None, opener=None) -> Path | None:
    """Return a usable pokeldn checkout, downloading it if needed.

    Never raises: on any failure the reason is logged and None is
    returned. Concurrent calls are serialised; a second caller simply
    re-checks the candidates after the first one finishes.
    """
    with _ensure_lock:
        found = find_existing()
        if found is not None:
            log(f"[pokeldn] base library found at {found}")
            return found
        target = Path(dest) if dest is not None else user_pokeldn_dir()
        try:
            return _fetch_into(target, log, url, opener=opener)
        except Exception as exc:
            log(f"[pokeldn] could not download the base library: {exc}")
            return None
