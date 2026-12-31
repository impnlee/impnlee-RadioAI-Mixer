"""Check GitHub releases for a newer version, download the installer, and start it.

The app checks the latest release of impnlee/impnlee-RadioAI-Mixer on GitHub.
An update only installs from a packaged exe (not when running from source).
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import urllib.request
from pathlib import Path
from typing import Callable

from . import __version__
from .ai_dj import KOKORO_DIR, KOKORO_MODEL, KOKORO_VOICES, PIPER_DIR, list_piper_voices
from .config import DATA_DIR

GITHUB_REPO = "impnlee/impnlee-RadioAI-Mixer"
LATEST_URL = f"https://api.github.com/repos/{GITHUB_REPO}/releases/latest"
RELEASES_PAGE = f"https://github.com/{GITHUB_REPO}/releases/latest"
INSTALLER_PREFIX = "impnlee-RadioAI-Mixer-Setup-"
USER_AGENT = f"impnlee-RadioAI-Mixer/{__version__}"

# Voice engines: PyPI gives the latest engine package; model files come from
# the Kokoro-ONNX GitHub releases and the Piper voices Hugging Face repo.
ENGINE_PACKAGES = {"kokoro": "kokoro-onnx", "piper": "piper-tts"}
KOKORO_RELEASES_URL = "https://api.github.com/repos/thewh1teagle/kokoro-onnx/releases"
PIPER_HF_API = "https://huggingface.co/api/models/rhasspy/piper-voices?blobs=true"
PIPER_HF_RESOLVE = "https://huggingface.co/rhasspy/piper-voices/resolve/main/"
_KOKORO_MODEL_TAG = re.compile(r"^model-files-v(\d+(?:\.\d+)*)$")
_KOKORO_ONNX = re.compile(r"^kokoro-v\d+(?:\.\d+)?\.onnx$")
_KOKORO_VOICE_BIN = re.compile(r"^voices-v\d+(?:\.\d+)?\.bin$")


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
        "tts": check_tts(timeout=timeout),
    }


# ---------------------------------------------------------------- Piper and Kokoro checks
def _http_json(url: str, timeout: float = 10.0):
    req = urllib.request.Request(
        url,
        headers={"Accept": "application/json", "User-Agent": USER_AGENT},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", "replace"))


def installed_package_version(name: str) -> str:
    try:
        from importlib.metadata import version
        return str(version(name) or "")
    except Exception:
        return ""


def _pypi_latest(pkg: str, timeout: float) -> str:
    try:
        data = _http_json(f"https://pypi.org/pypi/{pkg}/json", timeout=timeout)
        return str((data.get("info") or {}).get("version") or "")
    except Exception:
        return ""


def _engine_entry(key: str, name: str, timeout: float) -> dict:
    pkg = ENGINE_PACKAGES[key]
    installed = installed_package_version(pkg)
    latest = _pypi_latest(pkg, timeout)
    entry = {
        "name": name,
        "package": pkg,
        "installed": installed,
        "latest": latest,
        "engine_newer": bool(latest and installed and is_newer(latest, installed)),
        "ready": False,
        "models_newer": False,
        "files": [],
        "error": "",
    }
    return entry


def _check_kokoro(timeout: float) -> dict:
    entry = _engine_entry("kokoro", "Kokoro", timeout)
    entry["ready"] = KOKORO_MODEL.exists() and KOKORO_VOICES.exists()
    try:
        releases = _http_json(KOKORO_RELEASES_URL, timeout=timeout)
    except Exception as exc:
        entry["error"] = str(exc)[:160]
        return entry
    best, best_ver = None, ()
    for rel in releases if isinstance(releases, list) else []:
        m = _KOKORO_MODEL_TAG.match(str((rel or {}).get("tag_name") or ""))
        if not m:
            continue
        ver = parse_version(m.group(1))
        if best is None or ver > best_ver:
            best, best_ver = rel, ver
    if best is None or not entry["ready"]:
        return entry
    entry["model_version"] = ".".join(str(x) for x in best_ver)
    assets = {str(a.get("name") or ""): a for a in (best.get("assets") or [])}
    local = {KOKORO_MODEL.name: KOKORO_MODEL, KOKORO_VOICES.name: KOKORO_VOICES}
    names = []
    onnx = sorted((n for n in assets if _KOKORO_ONNX.match(n)), key=parse_version)
    if onnx:
        names.append(onnx[-1])
    bins = sorted((n for n in assets if _KOKORO_VOICE_BIN.match(n)), key=parse_version)
    if bins:
        names.append(bins[-1])
    for name in names:
        dest = local.get(name)
        if dest is None or not dest.exists():
            continue
        asset = assets[name]
        size = int(asset.get("size") or 0)
        if size and dest.stat().st_size != size:
            entry["files"].append({
                "engine": "kokoro", "name": name,
                "url": str(asset.get("browser_download_url") or ""),
                "size": size, "dest": str(dest),
            })
    entry["models_newer"] = bool(entry["files"])
    return entry


def _check_piper(timeout: float) -> dict:
    entry = _engine_entry("piper", "Piper", timeout)
    voices = list_piper_voices()
    entry["ready"] = bool(voices)
    entry["voice_count"] = len(voices)
    if not voices:
        return entry
    try:
        data = _http_json(PIPER_HF_API, timeout=max(timeout, 20.0))
    except Exception as exc:
        entry["error"] = str(exc)[:160]
        return entry
    siblings = {}
    for s in (data.get("siblings") or []) if isinstance(data, dict) else []:
        path = str((s or {}).get("rfilename") or "")
        if path:
            siblings[path] = s
    for voice in voices:
        for ext in (".onnx", ".onnx.json"):
            local = PIPER_DIR / (voice + ext)
            if not local.exists():
                continue
            suffix = "/" + voice + ext
            match = next((s for p, s in siblings.items() if p.endswith(suffix)), None)
            if match is None:
                continue
            size = int(match.get("size") or 0)
            if size and local.stat().st_size != size:
                entry["files"].append({
                    "engine": "piper", "name": voice + ext,
                    "url": PIPER_HF_RESOLVE + str(match.get("rfilename") or ""),
                    "size": size, "dest": str(local),
                })
    entry["models_newer"] = bool(entry["files"])
    return entry


def check_tts(timeout: float = 10.0) -> dict:
    """Check Kokoro and Piper engine packages and model files. Never raises."""
    out = {}
    for key, fn in (("kokoro", _check_kokoro), ("piper", _check_piper)):
        try:
            out[key] = fn(timeout)
        except Exception as exc:
            out[key] = {
                "name": key.title(), "package": ENGINE_PACKAGES[key], "installed": "", "latest": "",
                "engine_newer": False, "ready": False, "models_newer": False, "files": [],
                "error": str(exc)[:160],
            }
    return out


def tts_updates_from(info: dict) -> list[dict]:
    """Voice model files to download when an update check found newer model files."""
    files: list[dict] = []
    tts = info.get("tts") or {}
    for key in ("kokoro", "piper"):
        files.extend((tts.get(key) or {}).get("files") or [])
    return files


def describe_tts(tts: dict) -> str:
    """Short lines for a dialog: engine versions and model file status."""
    lines = []
    for key in ("kokoro", "piper"):
        e = tts.get(key) or {}
        if not e:
            continue
        name = str(e.get("name") or key.title())
        inst = str(e.get("installed") or "")
        latest = str(e.get("latest") or "")
        if latest and e.get("engine_newer"):
            engine = f"engine {inst or '?'} (new version {latest} exists; it comes with the next app update)"
        elif latest:
            engine = f"engine {inst or latest} is up to date"
        elif inst:
            engine = f"engine {inst} (version check failed)"
        else:
            engine = "engine version unknown"
        if e.get("error"):
            model = f"model check failed ({e.get('error')})"
        elif not e.get("ready"):
            model = "models not installed"
        elif e.get("models_newer"):
            model = "model update available"
        else:
            model = "models are up to date"
        lines.append(f"{name}: {engine}; {model}.")
    return "\n".join(lines)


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
    folder = installer.parent
    exe_name = Path(restart_exe).name if restart_exe else "impnlee RadioAI Mixer.exe"
    log_path = DATA_DIR / "update.log"
    lines = [
        "@echo off",
        "ping -n 3 127.0.0.1 >nul",
        "rem Wait up to 10 s for the app to close by itself, then kill it. A",
        "rem PyInstaller parent process has no window, so setup cannot close it.",
        "for /l %%I in (1,1,10) do (",
        f'  tasklist /FI "IMAGENAME eq {exe_name}" /NH 2>nul | find /I "{exe_name}" >nul',
        "  if errorlevel 1 goto run",
        "  ping -n 2 127.0.0.1 >nul",
        ")",
        f'taskkill /F /T /IM "{exe_name}" >nul 2>&1',
        "ping -n 2 127.0.0.1 >nul",
        ":run",
        f'"{installer}" /VERYSILENT /SUPPRESSMSGBOXES /NORESTART /CLOSEAPPLICATIONS /FORCECLOSEAPPLICATIONS',
        f'echo %date% %time% setup exit code %ERRORLEVEL%>>"{log_path}"',
        f'for %%F in ("{folder}\\*.exe" "{folder}\\*.part") do del /f /q "%%~fF" >nul 2>&1',
    ]
    if restart_exe:
        lines.append(f'start "" "{restart_exe}"')
    try:
        bat.write_text("\r\n".join(lines) + "\r\n", encoding="utf-8")
        flags = 0
        if os.name == "nt":
            flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "DETACHED_PROCESS", 0)
        subprocess.Popen(["cmd.exe", "/c", str(bat)], creationflags=flags, close_fds=True,
                         env=_helper_env())
        return True
    except Exception:
        try:
            bat.unlink(missing_ok=True)
        except OSError:
            pass
        return False


def _helper_env() -> dict:
    """Environment for the update helper and the restarted app.

    A frozen onefile app runs as a child of the PyInstaller bootloader and has
    _PYI_* variables that point at its own unpacked temp folder. If the helper
    passes them on, the restarted exe thinks it is already unpacked and hangs
    without a window. Remove them so the restarted app extracts and starts.
    """
    env = dict(os.environ)
    for key in list(env):
        if key.startswith("_PYI") or key == "_MEIPASS2":
            env.pop(key, None)
    return env


def updates_dir() -> Path:
    return DATA_DIR / "updates"


def cleanup_updates() -> None:
    """Remove old downloaded installers and partial files from data/updates.

    Called at app start. The helper batch file deletes the installer after a
    successful install; this removes anything left by a failed or stopped update.
    """
    folder = updates_dir()
    try:
        if not folder.is_dir():
            return
        for path in folder.iterdir():
            name = path.name.lower()
            if path.is_file() and (name.endswith(".exe") or name.endswith(".part")):
                try:
                    path.unlink()
                except OSError:
                    pass
    except OSError:
        pass
