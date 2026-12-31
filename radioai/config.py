"""Settings and folder paths. All data stays inside the app folder under data/."""
from __future__ import annotations

import copy
import json
import os
import sys
from pathlib import Path

# When frozen as an exe, keep data (settings, DB, TTS models) next to the exe.
if getattr(sys, "frozen", False):
    APP_DIR = Path(sys.executable).resolve().parent
    # bundled read-only files (assets) are unpacked in the onefile temp folder
    RESOURCE_DIR = Path(getattr(sys, "_MEIPASS", APP_DIR))
else:
    APP_DIR = Path(__file__).resolve().parent.parent
    RESOURCE_DIR = APP_DIR
DATA_DIR = APP_DIR / "data"
VOICE_DIR = DATA_DIR / "voice"
SETTINGS_FILE = DATA_DIR / "settings.json"
DB_FILE = DATA_DIR / "mixer.db"

DEFAULTS = {
    "start_with_windows": False,   # add this app to the Windows sign-in startup list
    "updates": {"auto_check": True},  # check GitHub releases for a newer version at startup
    "station_ids": {              # insert station IDs / liners / sweepers into the queue
        "enabled": False,
        "every": 3,               # insert one after every X songs
        "categories": [],         # RadioDJ categories that hold IDs / liners / sweepers
        "subcategories": [],
        "pre_subcategories": [],  # subcategories whose clips play at random before a station ID (never alone)
        "pre_chance": 50,         # percent of station IDs that pair with a pre-ID clip (0-100)
    },
    "radiodj": {
        "host": "127.0.0.1",
        "port": 3306,
        "database": "",
        "user": "",
        "password": "",
        "poll_seconds": 60,      # seconds between full automatic syncs (min 15)
        "realtime_seconds": 5,   # seconds between incremental date_added/date_modified checks (min 2)
        "auto_sync": True,       # run realtime checks and periodic full sync in the background
        "sync_on_start": True,   # run one sync when the app starts
        "categories": [],        # RadioDJ categories to import; empty list = all categories
    },
    "audio": {"device": None, "preview_device": None, "samplerate": 44100},  # preview_device None = same as main
    "streaming": {"nowplaying_file": "data/nowplaying.txt"},  # Omnia encoder now-playing text file
    "ai": {
        "voice_enabled": True,
        "engine": "mix",               # "mix" = random Kokoro/Piper + random voice; or "kokoro" / "piper"
        "voice_name": "af_heart",      # Kokoro voice
        "piper_voice": "en_US-lessac-high",  # Piper voice model name (no .onnx)
        "random_voice": False,         # True = random voice of the chosen engine for each DJ line
        "random_voices_kokoro": [],    # Kokoro voices used for random picks; empty list = all
        "random_voices_piper": [],     # Piper voices used for random picks; empty list = all installed
        "speed": 1.0,                  # 0.8 slow .. 1.3 fast
        "duck": 0.9,                   # music drop under DJ voice (0 .. 0.95; 0.9 = music at 10%)
        "voice_gain": 140,             # DJ voice level percent (100 = old level, 140 = louder)
        "voice_start": "start",        # "start" = at transition start; "beat" = next beat; "downbeat" = next downbeat
        "voice_mode": "always",        # "always" = every song transition; "chance" = by percent; "every" = one line per X songs
        "voice_chance": 50,             # percent chance of a DJ voice per song when voice_mode is "chance"
        "voice_every": 3,               # one DJ voice line every X songs when voice_mode is "every"
        "ollama_url": "http://127.0.0.1:11434",
        "ollama_model": "",
        "lines_light": False,
    },
    "mixing": {
        "base_mood": "auto",
        "base_style": "auto",
        "repeat_minutes": 60,          # avoid the same track for this many minutes (0 = off)
        "artist_repeat_minutes": 30,   # avoid the same artist for this many minutes (0 = off)
        "title_repeat_minutes": 120,   # avoid the same title for this many minutes (0 = off)
        "queue_size": 6,               # auto-fill keeps the queue around this size (1..200)
        "queue_categories": [],        # categories used by auto fill; empty list = all categories
        "queue_subcategories": [],     # subcategories used by auto fill; empty list = all subcategories
        "dj_transitions": True,        # DJ voice lines and ducking during transitions (ai.voice_enabled off = transitions only)
        "effects_enabled": True,       # beat blend, bass swap, echo, loop roll transition effects
        "pre_fx": "off",               # "off" or "riser" before the mix point (used when random_effects is off)
        "post_fx": "off",              # "off" or "echo_tail" after the DJ voice (used when random_effects is off)
        "random_effects": True,        # random effect profile per transition (some on, some off, riser, echo tail)
        "random_effects_chance": 70,   # chance (%) that random effects are on for a transition
        "riser_strength": 100,         # riser level percent (0 = off, 100 = normal, up to 200)
        "echo_strength": 100,          # echo tail level percent (0 = off, 100 = normal, up to 200)
        "fade_strength": 100,          # dynamic fade depth percent (0 = off, 100 = normal, up to 200)
        "dynamic_fades": True,         # tempo-scaled music fade-out before and fade-in after transitions
    },
}


def _merge(base: dict, extra: dict) -> dict:
    out = copy.deepcopy(base)
    for key, value in extra.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _merge(out[key], value)
        else:
            out[key] = value
    return out


def load_settings() -> dict:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    VOICE_DIR.mkdir(parents=True, exist_ok=True)
    if SETTINGS_FILE.exists():
        try:
            saved = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
        except Exception:
            saved = {}
    else:
        saved = {}
    return _merge(DEFAULTS, saved)


def save_settings(settings: dict) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(settings, indent=2, ensure_ascii=False)
    tmp = SETTINGS_FILE.with_name(SETTINGS_FILE.name + f".{os.getpid()}.tmp")
    try:
        tmp.write_text(payload, encoding="utf-8")
        os.replace(tmp, SETTINGS_FILE)
    finally:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass
