"""Start impnlee RadioAI Mixer."""
import json
import sys
import time
import traceback
import wave
from pathlib import Path


def _write_error(text: str) -> Path | None:
    try:
        from radioai.config import DATA_DIR
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        path = DATA_DIR / "error.log"
        path.write_text(text, encoding="utf-8")
        return path
    except Exception:
        return None


def _arg_value(flag: str) -> str | None:
    if flag not in sys.argv:
        return None
    i = sys.argv.index(flag)
    if i + 1 < len(sys.argv) and not sys.argv[i + 1].startswith("--"):
        return sys.argv[i + 1]
    return ""


def _voice_check(out_dir: Path, info: dict) -> None:
    """Make one short Kokoro clip and one short Piper clip in the packaged app."""
    from radioai.ai_dj import KOKORO_VOICES_LIST, list_piper_voices, synthesize, tts_status
    from radioai.config import load_settings

    out_dir.mkdir(parents=True, exist_ok=True)
    try:
        ai_cfg = load_settings().get("ai", {})
    except Exception:
        ai_cfg = {}
    status = tts_status()
    kokoro_voice = str(ai_cfg.get("voice_name") or "af_heart")
    if kokoro_voice not in KOKORO_VOICES_LIST:
        kokoro_voice = "af_heart"
    piper_voice = str(ai_cfg.get("piper_voice") or "")
    voices_list = list_piper_voices()
    if piper_voice not in voices_list:
        piper_voice = voices_list[0] if voices_list else ""
    text = "This is X FM Naga. Voice self check passed."
    info["voice_files"] = {
        "kokoro_ready": bool(status.get("kokoro_ready")),
        "piper_voices": int(len(voices_list)),
    }
    results = {}
    for engine, voice in (("kokoro", kokoro_voice), ("piper", piper_voice)):
        out = out_dir / f"{engine}.wav"
        try:
            out.unlink(missing_ok=True)
        except OSError:
            pass
        entry = {"engine": engine, "voice": voice, "path": str(out)}
        t0 = time.perf_counter()
        try:
            if not voice:
                entry["ok"] = False
                entry["error"] = "voice model missing"
            else:
                ok = synthesize(text, out, engine, voice, 1.0)
                entry["seconds"] = round(time.perf_counter() - t0, 2)
                if ok and out.exists() and out.stat().st_size > 1000:
                    with wave.open(str(out), "rb") as wf:
                        entry["duration_s"] = round(wf.getnframes() / float(wf.getframerate()), 2)
                        entry["rate"] = int(wf.getframerate())
                    entry["bytes"] = int(out.stat().st_size)
                    entry["ok"] = float(entry.get("duration_s", 0.0)) > 0.2
                    if not entry["ok"]:
                        entry["error"] = "clip too short"
                else:
                    entry["ok"] = False
                    entry["error"] = "synthesis failed"
        except Exception as exc:
            entry["ok"] = False
            entry["seconds"] = round(time.perf_counter() - t0, 2)
            entry["error"] = f"{type(exc).__name__}: {exc}"
        results[engine] = entry
    info["voices"] = results
    info["voices_ok"] = all(bool(v.get("ok")) for v in results.values())


def _check() -> int:
    """Self check for the built exe: imports, paths, model files and optional voice clips."""
    info = {}
    base_ok = True
    try:
        from radioai.config import APP_DIR, DATA_DIR, DB_FILE, RESOURCE_DIR, SETTINGS_FILE
        from radioai import __version__
        from radioai.update import ENGINE_PACKAGES, installed_package_version
        info.update({
            "version": __version__,
            "frozen": bool(getattr(sys, "frozen", False)),
            "tts_versions": {key: installed_package_version(pkg) for key, pkg in ENGINE_PACKAGES.items()},
            "assets_ok": all((RESOURCE_DIR / "assets" / name).exists()
                             for name in ("impnlee-mark-40.png", "impnlee-wordmark.png", "impnlee.ico", "impnlee-mark.png")),
            "app_dir": str(APP_DIR),
            "data_dir": str(DATA_DIR),
            "settings": str(SETTINGS_FILE),
            "db": str(DB_FILE),
            "settings_exists": SETTINGS_FILE.exists(),
            "db_exists": DB_FILE.exists(),
            "kokoro_model": (DATA_DIR / "tts" / "kokoro" / "kokoro-v1.0.onnx").exists(),
            "kokoro_voices": (DATA_DIR / "tts" / "kokoro" / "voices-v1.0.bin").exists(),
            "piper_voices": len(list((DATA_DIR / "tts" / "piper").glob("*.onnx"))),
        })
        try:
            from radioai.analyze import find_tool
            info["ffmpeg"] = find_tool("ffmpeg")
        except Exception as exc:
            base_ok = False
            info["ffmpeg"] = None
            info["ffmpeg_error"] = f"{type(exc).__name__}: {exc}"
        import numpy  # noqa: F401
        import sounddevice  # noqa: F401
        import soundfile  # noqa: F401
        import pymysql  # noqa: F401
        import onnxruntime  # noqa: F401
        import kokoro_onnx  # noqa: F401
        import piper_tts  # noqa: F401
        from radioai.app import App, Controller  # noqa: F401
        info["imports"] = "ok"
    except Exception as exc:
        base_ok = False
        info["imports"] = "failed"
        info["error"] = f"{type(exc).__name__}: {exc}"
        info["traceback"] = traceback.format_exc()

    voices_arg = _arg_value("--check-voices")
    if voices_arg is not None:
        voice_dir = Path(voices_arg) if voices_arg else (Path.cwd() / "selfcheck_voices")
        try:
            _voice_check(voice_dir, info)
        except Exception as exc:
            info["voices_ok"] = False
            info["voices_error"] = f"{type(exc).__name__}: {exc}"
            info["voices_traceback"] = traceback.format_exc()
        if not base_ok:
            info["voices_ok"] = False
    info["ok"] = bool(base_ok and (voices_arg is None or info.get("voices_ok")))

    out = None
    check_arg = _arg_value("--check")
    if check_arg:
        out = Path(check_arg)
    elif voices_arg is not None:
        out = (Path(voices_arg) if voices_arg else (Path.cwd() / "selfcheck_voices")) / "selfcheck.json"
    if out is not None:
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(info, indent=2), encoding="utf-8")
    else:
        print(json.dumps(info, indent=2))
    return 0 if info.get("ok") else 1


if __name__ == "__main__":
    if "--check" in sys.argv or "--check-voices" in sys.argv:
        sys.exit(_check())
    try:
        from radioai.app import main
        main()
    except Exception:
        err = traceback.format_exc()
        saved = _write_error(err)
        try:
            import tkinter as tk
            from tkinter import messagebox
            r = tk.Tk()
            r.withdraw()
            messagebox.showerror("impnlee RadioAI Mixer", "impnlee RadioAI Mixer stopped due to an error.\n\n"
                                 + err[-1400:] + (f"\n\nSaved to: {saved}" if saved else ""))
            r.destroy()
        except Exception:
            pass
        sys.exit(1)
