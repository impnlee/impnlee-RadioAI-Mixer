"""Check GitHub releases for a newer version, download the installer, and start it.

The app checks the latest release of impnlee/impnlee-RadioAI-Mixer on GitHub.
An update only installs from a packaged exe (not when running from source).
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import urllib.request
from pathlib import Path
from typing import Callable

from . import __version__
from .config import DATA_DIR

GITHUB_REPO = "impnlee/impnlee-RadioAI-Mixer"
LATEST_URL = f"https://api.github.com/repos/{GITHUB_REPO}/releases/latest"
RELEASES_PAGE = f"https://github.com/{GITHUB_REPO}/releases/latest"
INSTALLER_PREFIX = "impnlee-RadioAI-Mixer-Setup-"
USER_AGENT = f"impnlee-RadioAI-Mixer/{__version__}"


def parse_version(text: str) -> tuple[int, ...]:
    """Turn 'v0.2.0' or '0.2.0' into (0, 2, 0); bad text gives ()."""
    raw = str(text or "").strip().lstrip("vV")
    if "-" in raw:
        raw = raw.split("-", 1)[0]
    parts = []
    for piece in raw.split("."):
        try:
            parts.append(int(piece))
        except ValueError:
            parts.append(0)
    return tuple(parts)


def is_newer(latest: str, current: str = __version__) -> bool:
    a, b = parse_version(latest), parse_version(current)
    if not a or not b:
        return False
    n = max(len(a), len(b))
    a += (0,) * (n - len(a))
    b += (0,) * (n - len(b))
    return a > b


def _pick_asset(assets: list[dict]) -> dict | None:
    """Choose the installer asset, or another runnable exe asset as a fallback."""
    exes = [a for a in assets if str(a.get("name", "")).lower().endswith(".exe")]
    for a in exes:
        if str(a.get("name", "")).startswith(INSTALLER_PREFIX):
            return a
    return exes[0] if exes else None


def check_latest(timeout: float = 10.0) -> dict:
    """Ask GitHub for the latest release. Never raises; returns ok=False on error."""
    req = urllib.request.Request(
        LATEST_URL,
        headers={"Accept": "application/vnd.github+json", "User-Agent": USER_AGENT},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8", "replace"))
    except Exception as exc:
        return {"ok": False, "error": f"Update check failed: {exc}", "current": __version__}
    tag = str(data.get("tag_name") or "")
    asset = _pick_asset(data.get("assets") or [])
    return {
        "ok": True,
        "current": __version__,
        "version": tag.lstrip("vV"),
        "tag": tag,
        "newer": is_newer(tag),
        "notes": str(data.get("body") or ""),
        "page_url": str(data.get("html_url") or RELEASES_PAGE),
        "asset_name": str(asset.get("name")) if asset else "",
        "asset_url": str(asset.get("browser_download_url")) if asset else "",
        "asset_size": int(asset.get("size") or 0) if asset else 0,
    }


def download(url: str, dest: Path, progress: Callable[[int, int], None] | None = None,
             timeout: float = 60.0) -> Path:
    """Download url to dest in chunks. progress(done_bytes, total_bytes) is optional."""
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(dest.name + ".part")
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            total = int(resp.headers.get("Content-Length") or 0)
            done = 0
            with open(tmp, "wb") as f:
                while True:
                    chunk = resp.read(262144)
                    if not chunk:
                        break
                    f.write(chunk)
                    done += len(chunk)
                    if progress:
                        progress(done, total)
        os.replace(tmp, dest)
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return dest


def launch_installer(installer_path: str, restart_exe: str | None = None) -> bool:
    """Start a small hidden batch file that waits, installs silently, then restarts the app.

    Windows asks for admin rights because the installer writes to the install folder.
    Returns True when the helper was started. The caller should close the app next.
    """
    installer = Path(installer_path)
    if not installer.exists():
        return False
    if restart_exe is None:
        if getattr(sys, "frozen", False):
            restart_exe = str(Path(sys.executable).resolve())
    bat = Path(tempfile.gettempdir()) / f"impnlee_radioai_update_{os.getpid()}.bat"
    lines = [
        "@echo off",
        "ping -n 3 127.0.0.1 >nul",
        f'"{installer}" /VERYSILENT /SUPPRESSMSGBOXES /NORESTART /CLOSEAPPLICATIONS',
    ]
    if restart_exe:
        lines.append(f'start "" "{restart_exe}"')
    try:
        bat.write_text("\r\n".join(lines) + "\r\n", encoding="utf-8")
        flags = 0
        if os.name == "nt":
            flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "DETACHED_PROCESS", 0)
        subprocess.Popen(["cmd.exe", "/c", str(bat)], creationflags=flags, close_fds=True)
        return True
    except Exception:
        try:
            bat.unlink(missing_ok=True)
        except OSError:
            pass
        return False


def updates_dir() -> Path:
    return DATA_DIR / "updates"
