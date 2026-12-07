"""Auto-update against the GitHub releases of yyoossk/nx2-local-updatar.

Same scheme as the user's other software: at startup the app fetches
the latest release in the background and, when its tag is newer than
version.VERSION, the page shows a banner. Tags use the YYYYMMDD-HHMM
release format, so a plain string comparison orders them
chronologically.

Applying an update only happens for the frozen (exe) build: the new
NX2LocalUpdatar.exe asset is downloaded, its size is checked against
the release metadata, and a small .bat in the temp folder performs
the swap once this process has exited (the current exe is kept as
<exe>.old so a failed swap can be rolled back by hand), then
relaunches the app.

Network failures are silent by design: fetch_latest() returns None
and the app simply keeps working offline.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import urllib.request
from collections.abc import Callable
from pathlib import Path

REPO = "yyoossk/nx2-local-updatar"
LATEST_URL = f"https://api.github.com/repos/{REPO}/releases/latest"
ASSET_NAME = "NX2LocalUpdatar.exe"
USER_AGENT = "NX2LocalUpdatar"
FETCH_TIMEOUT = 15
DOWNLOAD_TIMEOUT = 600
TAG_RE = re.compile(r"^\d{8}-\d{4}$")

LogFn = Callable[[str], None]


def is_newer(latest_tag: str, current: str) -> bool:
    """True when `latest_tag` is a release tag strictly newer than
    `current`. Both use YYYYMMDD-HHMM, so string order is time order.
    A development VERSION ("0") sorts before every real tag."""
    if not latest_tag or not TAG_RE.match(latest_tag):
        return False
    return latest_tag > (current or "")


def parse_release(data: dict) -> dict | None:
    """Pull {tag, asset_url, asset_size, html_url} out of a GitHub
    latest-release JSON document. Returns None when the tag or the
    NX2LocalUpdatar.exe asset is missing."""
    if not isinstance(data, dict):
        return None
    tag = data.get("tag_name")
    if not isinstance(tag, str) or not TAG_RE.match(tag):
        return None
    asset_url = None
    asset_size = None
    for asset in data.get("assets") or []:
        if isinstance(asset, dict) and asset.get("name") == ASSET_NAME:
            asset_url = asset.get("browser_download_url")
            size = asset.get("size")
            asset_size = size if isinstance(size, int) else None
            break
    if not asset_url:
        return None
    return {
        "tag": tag,
        "asset_url": asset_url,
        "asset_size": asset_size,
        "html_url": data.get("html_url") or
        f"https://github.com/{REPO}/releases/tag/{tag}",
    }


def fetch_latest(opener=None) -> dict | None:
    """GET the latest release and parse it. None on any failure."""
    open_url = opener or urllib.request.urlopen
    req = urllib.request.Request(LATEST_URL, headers={
        "User-Agent": USER_AGENT,
        "Accept": "application/vnd.github+json",
    })
    try:
        with open_url(req, timeout=FETCH_TIMEOUT) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except Exception:
        return None
    return parse_release(data)


def download_asset(url: str, dest: Path, expected_size: int | None,
                   log: LogFn, opener=None) -> bool:
    """Stream the release asset to `dest`. When the release metadata
    gave a size, the downloaded file must match it exactly."""
    open_url = opener or urllib.request.urlopen
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with open_url(req, timeout=DOWNLOAD_TIMEOUT) as resp:
            done = 0
            last_pct = -1
            with open(dest, "wb") as out:
                while True:
                    chunk = resp.read(1 << 16)
                    if not chunk:
                        break
                    out.write(chunk)
                    done += len(chunk)
                    if expected_size:
                        pct = done * 100 // expected_size
                        if pct >= last_pct + 25:
                            last_pct = pct
                            log(f"[update] downloading... {pct}%")
    except Exception as exc:
        log(f"[update] download failed: {exc}")
        return False
    if expected_size is not None and done != expected_size:
        log(f"[update] size mismatch: got {done} bytes, expected {expected_size}")
        return False
    log(f"[update] download finished ({done} bytes)")
    return True


def build_swap_bat(current_exe: Path, new_exe: Path, bat_path: Path) -> Path:
    """Write the .bat that swaps the exe after this process exits.

    The script waits until the current exe can be overwritten (i.e.
    the process holding it has ended), keeps the old binary as
    <exe>.old, copies the new one in, relaunches it and deletes
    itself. Paths are quoted; the caller keeps them space-safe by
    staging the download in the temp folder.
    """
    current_exe = Path(current_exe)
    new_exe = Path(new_exe)
    old_exe = current_exe.with_suffix(current_exe.suffix + ".old")
    lines = [
        "@echo off",
        "setlocal",
        f'set "CUR={current_exe}"',
        f'set "NEW={new_exe}"',
        f'set "OLD={old_exe}"',
        "set /a TRIES=0",
        ":waitloop",
        'copy /y "%CUR%" "%OLD%" >nul 2>&1',
        "if not errorlevel 1 goto swap",
        "set /a TRIES+=1",
        "if %TRIES% geq 60 goto fail",
        "ping -n 2 127.0.0.1 >nul",
        "goto waitloop",
        ":swap",
        'copy /y "%NEW%" "%CUR%" >nul 2>&1',
        "if errorlevel 1 goto fail",
        f'start "" "%CUR%"',
        "goto done",
        ":fail",
        'copy /y "%OLD%" "%CUR%" >nul 2>&1',
        f'start "" "%CUR%"',
        ":done",
        'del "%~f0"',
    ]
    bat_path.write_text("\r\n".join(lines) + "\r\n", encoding="ascii", errors="replace")
    return bat_path


def launch_swap(current_exe: Path, new_exe: Path, log: LogFn) -> bool:
    """Stage and launch the swap .bat. Windows + frozen builds only."""
    if os.name != "nt" or not getattr(sys, "frozen", False):
        log("[update] self-update is only available in the exe build on Windows")
        return False
    try:
        bat_path = Path(tempfile.gettempdir()) / "nx2-local-updatar-swap.bat"
        build_swap_bat(Path(current_exe), Path(new_exe), bat_path)
        subprocess.Popen(
            ["cmd", "/c", str(bat_path)],
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            close_fds=True,
        )
        log("[update] swap script launched; restarting")
        return True
    except Exception as exc:
        log(f"[update] could not launch the swap script: {exc}")
        return False
