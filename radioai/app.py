"""impnlee RadioAI Mixer - desktop app: controller (glue) and Tkinter UI.

UI shape: a mix of radio automation (queue, categories, rotator feel) and DJ
software (now playing, transition controls, effects). One window, light on
resources, no browser engine.
"""
from __future__ import annotations

import json
import math
import os
import queue as pyqueue
import random
import sys
import tempfile
import threading
import time
import tkinter as tk
from pathlib import Path
from tkinter import messagebox, ttk

from .ai_dj import (AIDJ, ENGINE_LABELS, KOKORO_VOICES_LIST, cached_line, list_piper_voices,
                    resolve_voice, synthesize, tts_status, voice_path_for)
from .analyze import AnalysisManager, probe_duration
from .automix import STYLE_LABELS, plan_transition
from .autostart import is_enabled as autostart_enabled, set_enabled as set_autostart, startup_command
from .config import APP_DIR, RESOURCE_DIR, load_settings, save_settings
from .engine import Engine, default_output_index, list_output_devices
from .library import Library, track_key
from .radiodj import RadioDJError, RadioDJReader
from .selector import (append_with_station_ids, build_queue, is_station_id_track, load_pool,
                       norm_title, parse_request, pick_next, track_length)
from .update import (RELEASES_PAGE, check_latest, cleanup_updates, describe_tts,
                     download as download_update, launch_installer, tts_updates_from, updates_dir)
from . import __version__

# ---- colours (dark radio/DJ look) ----
BG = "#12141a"
PANEL = "#1b1f27"
PANEL_2 = "#232834"
ACCENT = "#ff8a1f"
ACCENT_2 = "#25c2d6"
TEXT = "#e8eaee"
MUTED = "#8b93a3"
GOOD = "#4ade80"
BAD = "#f87171"
VOICE_START_LABELS = {
    "start": "At transition start",
    "beat": "On the next beat",
    "downbeat": "On the next downbeat",
}
VOICE_MODE_LABELS = {
    "always": "Every song transition",
    "chance": "By chance (percent)",
    "every": "Every X songs",
}


def voice_slot(mode: str, chance, every, skipped: int, rng: random.Random) -> tuple[bool, int]:
    """Decide if the DJ voice plays at this song-to-song transition.

    mode "always": every song transition. "chance": chance percent of songs.
    "every": one song in every `every` songs. `skipped` is the number of songs
    since the last voice line. Returns (play, new_skipped).
    """
    m = str(mode or "always").lower()
    try:
        pct = max(0.0, min(100.0, float(chance)))
    except (TypeError, ValueError):
        pct = 50.0
    try:
        n = max(1, int(every))
    except (TypeError, ValueError):
        n = 3
    if m == "chance":
        if rng.random() * 100.0 < pct:
            return True, 0
        return False, skipped + 1
    if m == "every":
        if skipped + 1 >= n:
            return True, 0
        return False, skipped + 1
    return True, 0
PRE_FX_LABELS = {
    "off": "Off",
    "riser": "Riser before the mix",
}
POST_FX_LABELS = {
    "off": "Off",
    "echo_tail": "Echo tail after the DJ voice",
}


def fmt_time(sec: float) -> str:
    sec = max(0, int(sec))
    return f"{sec // 60}:{sec % 60:02d}"


def _make_dark_listbox(parent, height: int = 5):
    """Scrollable dark multi-select listbox. Returns (frame, listbox)."""
    box = tk.Frame(parent, bg=PANEL)
    lb = tk.Listbox(box, selectmode="extended", height=height, bg=PANEL_2, fg=TEXT,
                    selectbackground=ACCENT, selectforeground="#101114", highlightthickness=0,
                    bd=0, exportselection=False, activestyle="none", font=("Segoe UI", 9))
    sb = ttk.Scrollbar(box, orient="vertical", command=lb.yview)
    lb.configure(yscrollcommand=sb.set)
    sb.pack(side="right", fill="y")
    lb.pack(side="left", fill="both", expand=True)
    return box, lb


def _fill_listbox(lb: tk.Listbox, values: list[str], selected: list[str] | None = None) -> None:
    lb.delete(0, "end")
    for v in values:
        lb.insert("end", v)
    wanted = {str(s).strip().lower() for s in (selected or []) if str(s).strip()}
    for i, v in enumerate(values):
        if v.strip().lower() in wanted:
            lb.selection_set(i)


def _listbox_selection(lb: tk.Listbox) -> list[str]:
    return [lb.get(i) for i in lb.curselection()]


def _subs_for_cats(tree: dict[str, list[str]], all_subs: list[str], picked_cats: list[str]) -> list[str]:
    """Subcategories to show: only those of the one picked category, or all for 0 or 2+ categories."""
    if len(picked_cats) == 1:
        return sorted(tree.get(picked_cats[0], []))
    return all_subs


class Controller:
    """Owns the library, RadioDJ sync, analysis queue, AI lines and audio engine."""

    def __init__(self, settings: dict, ui_events: "pyqueue.Queue") -> None:
        self.settings = settings
        self.ui = ui_events
        self.library = Library()
        try:
            self.last_sync_at: float | None = float(self.library.get_meta("last_sync_at") or 0) or None
        except Exception:
            self.last_sync_at = None
        try:
            self._incremental_epoch: float | None = float(self.library.get_meta("incremental_epoch") or 0) or None
        except Exception:
            self._incremental_epoch = None
        self._incremental_error: str | None = None
        self._preview_engine: Engine | None = None
        self._preview_engine_device: int | None = None
        self._cue_engine: Engine | None = None
        self._cue_engine_device: int | None = None
        self._cue_track: dict | None = None
        self._cue_started = False
        self._cue_ended = False
        self.engine = Engine(device_index=settings.get("audio", {}).get("device"))
        self.queue: list[dict] = []
        self.current: dict | None = None
        self.lock = threading.RLock()
        self._sync_stop = threading.Event()
        self._sync_thread: threading.Thread | None = None
        self._sync_lock = threading.Lock()
        self._preparing_for: int | None = None
        self._planned_next_id: int | None = None  # one plan per next song until the song changes
        self._requested_line_key: str | None = None  # line already asked for the next song
        self._dj_planned_key: str | None = None      # song whose DJ voice slot is already decided
        self._dj_voice_key: str | None = None        # song that gets a DJ voice at its transition
        self._voice_skipped = 0                      # songs since the last DJ voice line
        self._fill_pending = False
        self._autoplay_after_fill = False
        self._pool_cache: dict | None = None
        self._pool_cache_lock = threading.Lock()
        self._plan_lock = threading.RLock()  # serialises next-song planning
        self._plan_timer: threading.Timer | None = None
        self._plan_wait_id: int | None = None
        self.PLAN_WAIT_SECONDS = 4.0  # fallback if analysis does not finish

        self.analysis = AnalysisManager(workers=2, on_update=self._analysis_update)
        self.analysis.set_result_callback(self._analysis_result)
        self.analysis.start()

        self.ai = AIDJ(settings, on_ready=self._ai_ready)
        self.ai.on_tts_ready = lambda engine, voice, ok: self._emit("tts_ready", (engine, voice, ok))
        self.ai.start()

        self.reader: RadioDJReader | None = None
        self._make_reader()
        self._start_sync()

    # ---------- helpers ----------
    def _emit(self, kind: str, data=None) -> None:
        self.ui.put((kind, data))

    def _invalidate_pool(self) -> None:
        with self._pool_cache_lock:
            self._pool_cache = None

    def get_pool(self) -> dict:
        """Load the picker pool once; sync and analysis clear the cache."""
        with self._pool_cache_lock:
            pool = self._pool_cache
        if pool is None:
            pool = load_pool(self.library)
            with self._pool_cache_lock:
                self._pool_cache = pool
        return pool

    def _log_play(self, track: dict) -> None:
        artist = track.get("artist") or ""
        title = track.get("title") or ""
        self.library.log_play(track["id"], artist, title)
        with self._pool_cache_lock:
            if self._pool_cache is not None:
                self._pool_cache["played"].insert(0, {
                    "track_id": track["id"], "artist": artist, "title": title,
                    "played_at": time.time(),
                })

    def _make_reader(self) -> None:
        r = self.settings.get("radiodj", {})
        if r.get("host") and r.get("database") and r.get("user"):
            self.reader = RadioDJReader(r["host"], r.get("port", 3306), r["database"], r["user"], r.get("password", ""))
        else:
            self.reader = None

    def update_settings(self, settings: dict) -> None:
        self.settings = settings
        self.ai.update_settings(settings)
        self._make_reader()
        self._emit("sync_state", self.sync_state())
        self._start_sync()

    def sync_state(self) -> dict:
        """Last successful sync time and the current auto-sync settings."""
        r = self.settings.get("radiodj", {})
        try:
            poll = max(15, int(r.get("poll_seconds", 60)))
        except (TypeError, ValueError):
            poll = 60
        try:
            realtime = max(2, int(r.get("realtime_seconds", 5)))
        except (TypeError, ValueError):
            realtime = 5
        return {
            "last_sync_at": self.last_sync_at,
            "auto_sync": bool(r.get("auto_sync", True)),
            "poll_seconds": poll,
            "realtime_seconds": realtime,
        }

    def analysis_of(self, track: dict | None) -> dict | None:
        if not track:
            return None
        return self.library.get_analysis(track_key(track["id"], track.get("path") or ""))

    def _ensure_analysis(self, track: dict | None) -> None:
        """Queue analysis only for a song the app needs now (current or next), never the whole library."""
        if not track:
            return
        path = track.get("path") or ""
        if not path or not Path(path).exists():
            return
        if self.library.get_analysis(track_key(track["id"], path)) is None:
            self.analysis.submit(track["id"], path)

    def _ensure_queue_analysis(self) -> None:
        """Queue analysis for the current song and every song in the queue.

        AnalysisManager runs only 2 workers, so a long queue decodes two files at a
        time and stays light on CPU and memory. One batch query skips songs that
        already have analysis saved.
        """
        with self.lock:
            tracks = ([self.current] if self.current else []) + list(self.queue)
        if not tracks:
            return
        existing = self.library.analysis_map_for([t["id"] for t in tracks])
        pending = set(self.analysis.pending) | set(self.analysis.active)
        for t in tracks:
            if t["id"] in pending:
                continue
            path = t.get("path") or ""
            if not path or not Path(path).exists():
                continue
            if track_key(t["id"], path) in existing:
                continue
            self.analysis.submit(t["id"], path)
            pending.add(t["id"])

    # ---------- RadioDJ sync ----------
    def _start_sync(self) -> None:
        self._sync_stop.set()
        if self._sync_thread and self._sync_thread.is_alive():
            self._sync_thread.join(timeout=2)
        self._sync_stop = threading.Event()
        if self.reader is None:
            self._emit("sync", "RadioDJ not configured. Open RadioDJ settings.")
            return
        r = self.settings.get("radiodj", {})
        if not r.get("auto_sync", True) and not r.get("sync_on_start", True):
            self._emit("sync", "RadioDJ auto sync is off. Press Sync now to update the library.")
            return
        # each thread gets its own stop event, so an old thread always exits
        stop = self._sync_stop
        self._sync_thread = threading.Thread(target=self._sync_loop, args=(stop,), name="radiodj-sync", daemon=True)
        self._sync_thread.start()

    def sync_now(self) -> None:
        if self.reader is None:
            self._emit("sync", "RadioDJ not configured.")
            return
        threading.Thread(target=self._sync_once, name="radiodj-sync-now", daemon=True).start()

    def _poll_seconds(self) -> int:
        try:
            return max(15, int(self.settings.get("radiodj", {}).get("poll_seconds", 60)))
        except (TypeError, ValueError):
            return 60

    def _realtime_seconds(self) -> int:
        try:
            return max(2, int(self.settings.get("radiodj", {}).get("realtime_seconds", 5)))
        except (TypeError, ValueError):
            return 5

    def _sync_loop(self, stop: threading.Event) -> None:
        r = self.settings.get("radiodj", {})
        auto = bool(r.get("auto_sync", True))
        if r.get("sync_on_start", True):
            # let the window and first paint finish before the first RadioDJ sync
            if stop.wait(2.0):
                return
            self._sync_once()
        if not auto:
            return
        now = time.monotonic()
        next_full = now + self._poll_seconds()
        has_epoch = self._incremental_epoch is not None
        next_incremental = now + self._realtime_seconds() if has_epoch else next_full
        while not stop.is_set():
            now = time.monotonic()
            if now >= next_full:
                self._sync_once()
                now = time.monotonic()
                next_full = now + self._poll_seconds()
                next_incremental = now + self._realtime_seconds()
                continue
            if self._incremental_epoch is not None and now >= next_incremental:
                self._sync_incremental()
                next_incremental = time.monotonic() + self._realtime_seconds()
                continue
            waits = [next_full - now]
            if self._incremental_epoch is not None:
                waits.append(next_incremental - now)
            wait = max(0.1, min(waits))
            if stop.wait(wait):
                break

    def _note_incremental_error(self, msg: str) -> None:
        if msg != self._incremental_error:
            self._incremental_error = msg
            self._emit("sync", msg)

    def _save_radiodj_tree(self, snapshot: dict) -> None:
        """Save category -> subcategory names from RadioDJ parent ids to the cache."""
        try:
            categories = snapshot.get("categories") or {}
            subcats = snapshot.get("subcategories") or {}
            tree: dict[str, set[str]] = {}
            for c in categories.values():
                name = (c.get("name") or "").strip()
                if name:
                    tree.setdefault(name, set())
            for s in subcats.values():
                name = (s.get("name") or "").strip()
                parent = s.get("parent")
                if not name or parent is None:
                    continue
                try:
                    cat = categories.get(int(parent))
                except (TypeError, ValueError):
                    cat = None
                if not cat:
                    continue
                cat_name = (cat.get("name") or "").strip()
                if cat_name:
                    tree.setdefault(cat_name, set()).add(name)
            if tree:
                payload = {c: sorted(subs) for c, subs in sorted(tree.items())}
                self.library.set_meta("radiodj_subcategory_tree", json.dumps(payload))
        except Exception:
            pass

    def _sync_incremental(self) -> None:
        """Check RadioDJ for new or changed songs using date_added/date_modified."""
        if self.reader is None or self._incremental_epoch is None:
            return
        with self._sync_lock:
            since = self._incremental_epoch - 5.0  # small overlap prevents missed rows
            try:
                snapshot = self.reader.fetch_library_incremental(since)
            except RadioDJError as exc:
                self._note_incremental_error(f"RadioDJ realtime check: {exc}")
                return
            except Exception as exc:
                self._note_incremental_error(f"RadioDJ realtime check failed: {exc}")
                return
            self._incremental_error = None
            now_epoch = snapshot.get("now_epoch")
            if now_epoch is not None:
                self._incremental_epoch = float(now_epoch)
            if snapshot.get("unsupported"):
                self._note_incremental_error("RadioDJ realtime check needs date_added/date_modified; full sync will run.")
                return
            songs = snapshot.get("songs") or []
            if not songs:
                return
            selected = [str(c).strip() for c in (self.settings.get("radiodj", {}).get("categories") or [])
                        if str(c).strip()]
            if selected:
                allowed = set(selected)
                songs = [s for s in songs if (s.get("category") or "").strip() in allowed]
            if not songs:
                return
            try:
                added, changed = self.library.upsert_tracks(songs)
            except Exception as exc:
                self._note_incremental_error(f"Realtime cache write failed: {exc}")
                return
            if added or changed:
                self._invalidate_pool()
                self._save_radiodj_tree(snapshot)
                msg = f"Realtime update: {added} new, {changed} changed."
                if selected:
                    msg = f"Realtime update ({', '.join(selected)}): {added} new, {changed} changed."
                self.last_sync_at = time.time()
                try:
                    self.library.set_meta("last_sync_at", str(self.last_sync_at))
                except Exception:
                    pass
                self._emit("sync", msg)
                self._emit("sync_state", self.sync_state())
                self._emit("library_changed", None)

    def _sync_once(self) -> None:
        if self.reader is None:
            return
        with self._sync_lock:
            self._emit("sync", "Reading RadioDJ library...")
            try:
                snapshot = self.reader.fetch_library()
            except RadioDJError as exc:
                self._emit("sync", f"RadioDJ: {exc}")
                return
            except Exception as exc:
                self._emit("sync", f"RadioDJ read failed: {exc}")
                return
            all_songs = snapshot["songs"]
            self._save_radiodj_tree(snapshot)
            # remember all RadioDJ category names so the settings window can list them even after filtering
            try:
                cat_names = sorted({(c.get("name") or "").strip() for c in (snapshot.get("categories") or {}).values()
                                    if (c.get("name") or "").strip()})
                if cat_names:
                    self.library.set_meta("radiodj_categories", json.dumps(cat_names))
            except Exception:
                pass
            selected = [str(c).strip() for c in (self.settings.get("radiodj", {}).get("categories") or [])
                        if str(c).strip()]
            songs = all_songs
            if selected:
                allowed = set(selected)
                songs = [s for s in all_songs if (s.get("category") or "").strip() in allowed]
            try:
                added, changed = self.library.upsert_tracks(songs)
                gone = self.library.mark_absent({s["id"] for s in songs})
            except Exception as exc:
                self._emit("sync", f"Sync cache write failed: {exc}")
                return
            self._invalidate_pool()
            self._incremental_error = None
            self._save_radiodj_tree(snapshot)
            now_epoch = snapshot.get("now_epoch")
            if now_epoch is not None:
                self._incremental_epoch = float(now_epoch)
                try:
                    self.library.set_meta("incremental_epoch", str(self._incremental_epoch))
                except Exception:
                    pass
            self.last_sync_at = time.time()
            try:
                self.library.set_meta("last_sync_at", str(self.last_sync_at))
            except Exception:
                pass
            if selected:
                msg = (f"Synced: {len(songs)} of {len(all_songs)} songs (categories: {', '.join(selected)}), "
                       f"{added} new, {changed} changed, {gone} gone.")
            else:
                msg = f"Synced: {len(songs)} songs, {added} new, {changed} changed, {gone} gone."
            self._emit("sync", msg)
            self._emit("sync_state", self.sync_state())
            if added or changed or gone:
                self._emit("library_changed", None)

    def _analysis_update(self, track_id: int, status: str) -> None:
        self._emit("analysis_status", (track_id, status))

    def _analysis_result(self, track_id: int, result: dict) -> None:
        track = self.library.get_track(track_id)
        if not track:
            return
        key = track_key(track_id, track.get("path") or "")
        self.library.save_analysis(key, track_id, track.get("path") or "", result)
        if track.get("duration") in (None, 0) and result.get("duration"):
            self.library.set_duration(track_id, result["duration"])
        # simple tags from RadioDJ genre/subcategory plus the mood from analysis
        genre = (track.get("genre") or "").strip()
        language = "OPM" if any(t in (genre + " " + (track.get("subcategory") or "")).lower()
                                 for t in ("opm", "filipino", "pinoy")) else ""
        self.library.save_tags(key, genre, result.get("mood", ""), language)
        self._invalidate_pool()
        self._emit("analysis_done", (track_id, result))
        self._after_analysis(track_id)

    def _cancel_replan(self) -> None:
        """Cancel the fallback timer that waits for analysis before planning."""
        with self._plan_lock:
            if self._plan_timer is not None:
                self._plan_timer.cancel()
                self._plan_timer = None
            self._plan_wait_id = None

    def _schedule_plan_timeout(self, next_id: int) -> None:
        """Plan once after a short wait if analysis still is not ready."""
        with self._plan_lock:
            if self._plan_wait_id == next_id:
                return
            if self._plan_timer is not None:
                self._plan_timer.cancel()
            self._plan_wait_id = next_id
            t = threading.Timer(self.PLAN_WAIT_SECONDS, self._run_plan_timeout, args=(next_id,))
            t.daemon = True
            self._plan_timer = t
            t.start()

    def _run_plan_timeout(self, next_id: int) -> None:
        with self._plan_lock:
            if self._plan_wait_id != next_id:
                return
            self._plan_timer = None
            self._plan_wait_id = None
        try:
            self._maybe_prepare_next(fill=False, force=True)
        except Exception:
            pass

    def _analysis_expected(self, track: dict | None) -> bool:
        if not track:
            return False
        path = track.get("path") or ""
        return bool(path) and Path(path).exists()

    def _after_analysis(self, track_id: int) -> None:
        """Plan the next song once when its required analysis result arrives."""
        snap = self.engine.snapshot()
        if not snap["playing"] or snap["in_transition"]:
            return
        involved = {t["id"] for t in (self.current, snap["next"]) if t}
        if snap["next"] is None:
            with self.lock:
                if self.queue:
                    involved.add(self.queue[0]["id"])
        if track_id not in involved:
            return
        self._maybe_prepare_next(fill=False)

    def _ai_ready(self, key: str, line: str, voice_path) -> None:
        self._emit("dj_line", (key, line, str(voice_path) if voice_path else None))

    # ---------- queue / playback ----------
    def _default_crit(self) -> dict:
        mood = self.settings.get("mixing", {}).get("base_mood", "auto")
        crit = {"want_mood": None, "want_energy": None, "terms": [], "minutes": None, "label": mood}
        if mood == "chill":
            crit["want_mood"], crit["want_energy"] = "chill", 0.32
        elif mood in ("club", "radio"):
            crit["want_energy"] = 0.78
        mx = self.settings.get("mixing", {})
        cats = [str(c).strip() for c in (mx.get("queue_categories") or []) if str(c).strip()]
        subs = [str(s).strip() for s in (mx.get("queue_subcategories") or []) if str(s).strip()]
        crit["categories"] = cats
        crit["subcategories"] = subs
        return crit

    def queue_target(self) -> int:
        try:
            return max(1, min(200, int(self.settings.get("mixing", {}).get("queue_size", 6))))
        except (TypeError, ValueError):
            return 6

    def dj_transitions_enabled(self) -> bool:
        return bool(self.settings.get("mixing", {}).get("dj_transitions", True))

    def effects_enabled(self) -> bool:
        return bool(self.settings.get("mixing", {}).get("effects_enabled", True))

    def random_effects_enabled(self) -> bool:
        return bool(self.settings.get("mixing", {}).get("random_effects", True))

    def dynamic_fades_enabled(self) -> bool:
        return bool(self.settings.get("mixing", {}).get("dynamic_fades", True))

    def _percent_setting(self, section: str, key: str, default: float, lo: float, hi: float) -> float:
        try:
            value = float(self.settings.get(section, {}).get(key, default))
        except (TypeError, ValueError):
            value = float(default)
        return max(lo, min(hi, value)) / 100.0

    def voice_gain_scale(self) -> float:
        return self._percent_setting("ai", "voice_gain", 140, 50, 250)

    def random_effects_chance(self) -> float:
        return self._percent_setting("mixing", "random_effects_chance", 70, 0, 100)

    def riser_strength(self) -> float:
        return self._percent_setting("mixing", "riser_strength", 100, 0, 200)

    def echo_strength(self) -> float:
        return self._percent_setting("mixing", "echo_strength", 100, 0, 200)

    def fade_strength(self) -> float:
        return self._percent_setting("mixing", "fade_strength", 100, 0, 200)

    def _fx_profile(self) -> dict:
        """Choose the effect profile for one transition."""
        mx = self.settings.get("mixing", {})
        if not self.effects_enabled():
            return {"effects_enabled": False, "pre_fx": "off", "post_fx": "off"}
        fixed_pre = str(mx.get("pre_fx", "off") or "off").lower()
        fixed_post = str(mx.get("post_fx", "off") or "off").lower()
        if fixed_pre not in PRE_FX_LABELS:
            fixed_pre = "off"
        if fixed_post not in POST_FX_LABELS:
            fixed_post = "off"
        if not self.random_effects_enabled():
            return {"effects_enabled": True, "pre_fx": fixed_pre, "post_fx": fixed_post}
        chance = self.random_effects_chance()
        if chance <= 0.0 or random.random() >= chance:
            return {"effects_enabled": False, "pre_fx": "off", "post_fx": "off"}
        # Effects are on: split them by the same relative mix as before
        # (beat only, riser, echo tail, or both).
        roll = random.random()
        if roll < (25.0 / 70.0):
            return {"effects_enabled": True, "pre_fx": "off", "post_fx": "off"}
        if roll < (45.0 / 70.0):
            return {"effects_enabled": True, "pre_fx": "riser", "post_fx": "off"}
        if roll < (65.0 / 70.0):
            return {"effects_enabled": True, "pre_fx": "off", "post_fx": "echo_tail"}
        return {"effects_enabled": True, "pre_fx": "riser", "post_fx": "echo_tail"}

    def auto_fill(self) -> bool:
        """Top up the queue with fitting, beat-matched songs.

        The slow pool load and scoring run without the controller lock, so the
        UI and playback threads are not blocked. Returns True when songs were added.
        """
        target = self.queue_target()
        with self.lock:
            music_now = sum(1 for t in self.queue if not is_station_id_track(t, self.settings))
            need = max(0, target - music_now)
            if need <= 0:
                return False
            exclude = {t["id"] for t in self.queue}
            cur = self.current
        crit = self._default_crit()
        rng = random.Random()
        pool = self.get_pool()
        cur_an = self.analysis_of(cur) if cur else None
        if cur:
            exclude.add(cur["id"])
        recent_artists: set[str] = set()
        recent_titles: set[str] = set()
        played: set[int] = set()
        picks: list[dict] = []
        for _ in range(need):
            picked = pick_next(self.library, self.settings, crit, cur, cur_an, exclude,
                               recent_artists, played, rng, recent_titles, pool=pool)
            if not picked:
                break
            picked = dict(picked)
            picked["_locked"] = False
            picked["_added_by"] = "auto"
            picks.append(picked)
            exclude.add(picked["id"])
            played.add(picked["id"])
            if picked.get("artist"):
                recent_artists.add(picked["artist"].strip().lower())
            recent_titles.add(norm_title(picked.get("title") or ""))
            cur = picked
            cur_an = self.analysis_of(picked) or cur_an
        if not picks:
            return False
        added = False
        with self.lock:
            # the queue may have changed while picking; merge safely up to the target
            music_now = sum(1 for t in self.queue if not is_station_id_track(t, self.settings))
            room = max(0, self.queue_target() - music_now)
            have = {t["id"] for t in self.queue}
            to_add: list[dict] = []
            for picked in picks:
                if room <= 0:
                    break
                if picked["id"] in have:
                    continue
                to_add.append(picked)
                have.add(picked["id"])
                room -= 1
            if to_add:
                # only append; existing queue order and hand-made edits stay as they are
                self.queue = append_with_station_ids(self.queue, to_add, self.settings, pool, rng)
                added = True
        if added:
            self._emit("queue_changed", None)
            self._ensure_queue_analysis()
        return added

    def request_auto_fill(self) -> None:
        """Start an automatic queue top-up in a background thread (returns at once)."""
        with self.lock:
            if self._fill_pending:
                return
            self._fill_pending = True
        threading.Thread(target=self._auto_fill_worker, name="queue-fill", daemon=True).start()

    def _auto_fill_worker(self) -> None:
        added = False
        try:
            added = self.auto_fill()
        except Exception as exc:
            self._emit("error", f"Queue fill failed: {exc}")
        finally:
            with self.lock:
                self._fill_pending = False
            self._emit("fill_done", added)

    def _drop_orphan_pre_ids(self) -> bool:
        """Remove queued pre-ID clips that are no longer followed by a station ID.

        A pre-ID clip must always play right before a station ID. If a queue edit
        removes or moves the station ID after it, the pre-ID clip is dropped so it
        never plays alone. Call this with the queue lock held. Returns True when
        the queue changed.
        """
        changed = False
        for i in range(len(self.queue) - 1, -1, -1):
            t = self.queue[i]
            if not t.get("_is_pre_id"):
                continue
            nxt = self.queue[i + 1] if i + 1 < len(self.queue) else None
            if (nxt is None or nxt.get("_is_pre_id")
                    or not is_station_id_track(nxt, self.settings)):
                del self.queue[i]
                changed = True
        return changed

    def play_next_manual(self) -> None:
        """Start the first unlocked queued song. If the queue is empty, fill it first."""
        with self.lock:
            self._drop_orphan_pre_ids()
            if self.queue:
                self._autoplay_after_fill = False
                track = self.queue.pop(0)
            else:
                track = None
                self._autoplay_after_fill = True
        if track is None:
            self.request_auto_fill()
            return
        self.start_track(track)

    def start_track(self, track: dict) -> None:
        path = track.get("path") or ""
        if not path or not Path(path).exists():
            self._emit("error", f"File not found: {path}")
            # drop it and try the next one
            with self.lock:
                if self.queue:
                    nxt = self.queue.pop(0)
                else:
                    nxt = None
            if nxt:
                self.start_track(nxt)
            return
        self._cancel_replan()
        self._preparing_for = None
        self._planned_next_id = None
        self._requested_line_key = None
        self._dj_planned_key = None
        self._dj_voice_key = None
        self.current = track
        self._write_now_playing(track)
        self._log_play(track)
        self.engine.play_track(track, path)
        self._ensure_queue_analysis()
        self._emit("queue_changed", None)
        self._emit("now_playing", track)

    def _write_now_playing(self, track: dict | None) -> None:
        """Write 'Artist - Title' as UTF-8 with no newline for the Omnia encoder."""
        if not track:
            return
        raw = str(self.settings.get("streaming", {}).get("nowplaying_file") or "data/nowplaying.txt").strip()
        if not raw:
            raw = "data/nowplaying.txt"
        path = Path(raw)
        if not path.is_absolute():
            path = APP_DIR / path
        artist = str(track.get("artist") or "").strip()
        title = str(track.get("title") or "").strip()
        text = f"{artist} - {title}"
        if not artist and not title:
            return
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_name(path.name + ".tmp")
            tmp.write_text(text, encoding="utf-8", newline="")
            try:
                os.replace(tmp, path)
            except Exception:
                # omnia may hold the file open; fall back to a direct write
                path.write_text(text, encoding="utf-8", newline="")
                tmp.unlink(missing_ok=True)
        except Exception:
            pass

    def close_preview_engine(self) -> None:
        eng = self._preview_engine
        self._preview_engine = None
        self._preview_engine_device = None
        if eng is not None:
            try:
                eng.close()
            except Exception:
                pass

    def play_preview_voice(self, path: str, preview_device: int | None = None) -> bool:
        """Play a voice preview on the cue device, or on the main output when same as main."""
        main_dev = self.settings.get("audio", {}).get("device")
        main_idx = main_dev
        if main_idx is None:
            try:
                main_idx = default_output_index()
            except Exception:
                main_idx = None
        if preview_device is None or preview_device == main_idx:
            self.close_preview_engine()
            return self.engine.preview_voice(path)
        if self._preview_engine is None or self._preview_engine_device != preview_device:
            self.close_preview_engine()
            self._preview_engine = Engine(device_index=preview_device)
            self._preview_engine_device = preview_device
        return self._preview_engine.preview_voice(path)

    def cue_device_index(self) -> int | None:
        """Output device for cue / audition playback. None follows the main output."""
        audio = self.settings.get("audio", {})
        cue = audio.get("preview_device")
        return cue if cue is not None else audio.get("device")

    def close_cue_engine(self) -> None:
        eng = self._cue_engine
        self._cue_engine = None
        self._cue_engine_device = None
        self._cue_track = None
        self._cue_started = False
        self._cue_ended = False
        if eng is not None:
            try:
                eng.stop()
                eng.close()
            except Exception:
                pass

    def play_cue_track(self, track: dict | None) -> bool:
        """Audition one song on the cue output only. The main mix is not changed."""
        if not track:
            return False
        path = track.get("path") or ""
        if not path or not Path(path).exists():
            self._emit("ticker", f"Cue: file not found: {path or track.get('title') or ''}")
            return False
        self.close_cue_engine()
        dev = self.cue_device_index()
        eng = Engine(device_index=dev)
        eng.volume = 0.85
        self._cue_engine = eng
        self._cue_engine_device = dev
        self._cue_track = dict(track)
        self._cue_started = False
        self._cue_ended = False
        eng.play_track(track, path)
        return True

    def stop_cue(self) -> None:
        self.close_cue_engine()

    def cue_snapshot(self) -> dict:
        eng = self._cue_engine
        if eng is None:
            return {"active": False, "playing": False, "track": None, "selected_track": None,
                    "position": 0.0, "duration": 0.0, "peak": 0.0, "started": False, "ended": False, "error": None}
        err = None
        try:
            while True:
                kind, data = eng.events.get_nowait()
                if kind == "started":
                    self._cue_started = True
                elif kind == "ended":
                    self._cue_ended = True
                elif kind == "error":
                    err = str(data)
        except pyqueue.Empty:
            pass
        if err is not None:
            self._emit("ticker", f"Cue error: {err}")
        snap = eng.snapshot()
        snap.update({"active": True, "selected_track": self._cue_track,
                     "started": self._cue_started, "ended": self._cue_ended, "error": err})
        return snap

    def skip(self) -> None:
        self.engine.mix_now()

    def stop(self) -> None:
        self._cancel_replan()
        self._emit("ticker", "Stopping: music fades out...")
        self.engine.stop()
        self.current = None
        self._preparing_for = None
        self._planned_next_id = None
        self._requested_line_key = None
        self._dj_planned_key = None
        self._dj_voice_key = None
        self._autoplay_after_fill = False
        self._emit("now_playing", None)

    def _sync_prepared_next(self) -> None:
        """Re-plan only when the head of the queue really changed."""
        with self._plan_lock:
            snap = self.engine.snapshot()
            if not snap["playing"] or snap["in_transition"]:
                return
            with self.lock:
                head = self.queue[0] if self.queue else None
            have = snap.get("next")
            if head is not None:
                # keep the one plan for this next song (ready, preparing, or waiting for analysis)
                if ((have is not None and have.get("id") == head.get("id"))
                        or self._preparing_for == head["id"]
                        or self._planned_next_id == head["id"]
                        or self._plan_wait_id == head["id"]):
                    return
            self._cancel_replan()
            if have is not None:
                self.engine.clear_next()
            self._preparing_for = None
            self._planned_next_id = None
            self._requested_line_key = None
            self._dj_planned_key = None
            self._dj_voice_key = None
            self._maybe_prepare_next()

    def _maybe_prepare_next(self, fill: bool = True, force: bool = False) -> None:
        """Plan and prepare the first queued song once per next song.

        Analysis for the current and next song is awaited first, so the one plan
        uses real data. A short fallback timer plans with safe defaults if an
        analysis result never arrives. An existing plan or preparation for the
        same next song is never replaced.
        """
        with self._plan_lock:
            snap = self.engine.snapshot()
            if not snap["playing"] or snap["next"] is not None or snap["in_transition"]:
                return
            target = self.queue_target()
            dropped = False
            with self.lock:
                dropped = self._drop_orphan_pre_ids()
                size = len(self.queue)
                nxt = self.queue[0] if self.queue else None
                cur = self.current
            if dropped:
                self._emit("queue_changed", None)
            if fill and size < target:
                self.request_auto_fill()
            if nxt is None or cur is None:
                return
            if self._preparing_for == nxt["id"] or self._planned_next_id == nxt["id"]:
                return
            # analyse the current song and the next few queued songs, not the whole library
            self._ensure_queue_analysis()
            a_info = self.analysis_of(cur)
            b_info = self.analysis_of(nxt)
            if not force:
                a_ready = a_info is not None or not self._analysis_expected(cur)
                b_ready = b_info is not None or not self._analysis_expected(nxt)
                if not (a_ready and b_ready):
                    self._schedule_plan_timeout(nxt["id"])
                    return
            if self._plan_timer is not None:
                self._plan_timer.cancel()
                self._plan_timer = None
            self._plan_wait_id = None
            # fill missing duration so the planner can work before analysis finishes
            a_dur = (a_info or {}).get("duration") or cur.get("duration") or probe_duration(cur.get("path") or "")
            b_dur = (b_info or {}).get("duration") or nxt.get("duration") or 0
            if not a_dur:
                self.analysis.submit(cur["id"], cur.get("path") or "")
                return
            fx = self._fx_profile()
            style = self.settings.get("mixing", {}).get("base_style", "auto")
            if not fx["effects_enabled"]:
                style = "smooth"  # plain crossfade only; no beat blend, bass swap, echo or loop roll
            plan = plan_transition(a_info, b_info, style,
                                   self.settings.get("mixing", {}).get("base_mood", "auto"), dur_a=a_dur, dur_b=b_dur,
                                   dynamic_fades=self.dynamic_fades_enabled(),
                                   fade_strength=self.fade_strength())
            plan["fx"] = fx
            self._preparing_for = nxt["id"]
            self._planned_next_id = nxt["id"]
            self.engine.prepare_next(nxt, nxt.get("path") or "", plan, pre_fx=fx["pre_fx"],
                                     riser_strength=self.riser_strength())
            self._emit("plan_updated", (nxt, plan))

    # ---------- engine events (called on UI thread from poll) ----------
    def handle_engine_event(self, kind: str, data) -> None:
        if kind == "started":
            self._emit("now_playing", data)
            self._queue_dj_line(data)
            self._maybe_prepare_next()
        elif kind == "next_ready":
            self._emit("next_ready", data)
        elif kind == "transition":
            plan = data or {}
            self._on_transition(plan)
        elif kind == "advanced":
            track = data
            with self.lock:
                # the prepared song has now started; drop it from the queue head
                if track and self.queue and self.queue[0].get("id") == track.get("id"):
                    self.queue.pop(0)
                self._drop_orphan_pre_ids()
            self.current = track
            if track:
                self._write_now_playing(track)
                self._log_play(track)
            self._cancel_replan()
            self._preparing_for = None
            self._planned_next_id = None
            self._emit("now_playing", track)
            self._emit("queue_changed", None)
            self._queue_dj_line(track)
            self._ensure_queue_analysis()
            self._maybe_prepare_next()
        elif kind == "ended":
            self._cancel_replan()
            self.current = None
            self._preparing_for = None
            self._planned_next_id = None
            self._emit("now_playing", None)
            self.play_next_manual()
        elif kind == "error":
            self._emit("error", str(data))
        elif kind == "stopped":
            self.current = None
            self._emit("now_playing", None)
        elif kind == "voice_started":
            self._emit("ticker", "DJ voice on air")

    def _voice_start_delay(self, plan: dict | None, cur: dict | None) -> float:
        """Seconds to wait after transition start so the DJ voice enters on a beat or downbeat."""
        mode = str(self.settings.get("ai", {}).get("voice_start", "start") or "start").lower()
        if mode not in ("beat", "downbeat") or not plan or not cur:
            return 0.0
        an = self.analysis_of(cur) or {}
        try:
            bpm = float(an.get("bpm") or 0.0)
            conf = float(an.get("bpm_conf") or 0.0)
            offset = float(an.get("beat_offset") or 0.0)
            mix_at = float(plan.get("mix_at") or 0.0)
        except (TypeError, ValueError):
            return 0.0
        if bpm <= 0 or conf < 0.45 or plan.get("odd_tempo"):
            return 0.0
        beat = 60.0 / bpm
        if beat <= 0.15 or beat > 2.0:
            return 0.0
        phase = (mix_at - offset) / beat
        # First beat strictly after transition start.
        n = math.floor(phase + 1e-4) + 1
        if mode == "downbeat":
            # Downbeats repeat every 4 beats from the detected beat grid.
            n += (4 - (n % 4)) % 4
        total_delay = max(0.0, (n - phase) * beat)
        try:
            elapsed = max(0.0, float(self.engine.transition_elapsed()))
        except Exception:
            elapsed = 0.0
        return max(0.0, total_delay - elapsed)

    def _on_transition(self, plan: dict) -> None:
        cur = self.current
        nxt = self.engine.snapshot().get("next")
        if not cur or not self.dj_transitions_enabled():
            return
        cur_is_id = is_station_id_track(cur, self.settings)
        nxt_is_id = bool(nxt and is_station_id_track(nxt, self.settings))
        key = track_key(cur["id"], cur.get("path") or "")
        line = None if cur_is_id else (self.ai.lines.get(key) or cached_line(key))
        if line:
            self.ai.lines[key] = line
        self._emit("transition_now", (plan, line, cur, nxt))
        ai_cfg = self.settings.get("ai", {})
        # DJ voice: only for a song given a voice slot, and never next to an ID / pre-ID.
        if (line and not cur_is_id and not nxt_is_id
                and self._dj_voice_key == key and ai_cfg.get("voice_enabled", True)):
            engine, voice = self.ai.voice_for(key) or resolve_voice(ai_cfg)
            vp = voice_path_for(key, engine, voice)
            if voice and vp.exists() and vp.stat().st_size > 1000:
                style = (plan or {}).get("style")
                try:
                    duck = max(0.0, min(0.95, float(ai_cfg.get("duck", 0.9))))
                except (TypeError, ValueError):
                    duck = 0.9
                if style == "radio":
                    duck = min(0.95, duck + 0.05)
                gain = (1.0 if style == "radio" else 0.9) * self.voice_gain_scale()
                delay = self._voice_start_delay(plan, cur)
                fx = plan.get("fx") if isinstance(plan, dict) else None
                if isinstance(fx, dict):
                    post_fx = fx.get("post_fx", "off")
                else:
                    post_fx = self.settings.get("mixing", {}).get("post_fx", "off")
                self.engine.play_voice(str(vp), duck=duck, gain=gain, start_delay=delay,
                                       echo_tail=(post_fx == "echo_tail"),
                                       echo_strength=self.echo_strength())
        # pre-write / pre-voice the line for the next song while music still plays
        if nxt and not nxt_is_id:
            with self.lock:
                q = self.queue
                if q and q[0].get("id") == nxt.get("id"):
                    following = q[1] if len(q) > 1 else None
                else:
                    following = q[0] if q else None
            nkey = track_key(nxt["id"], nxt.get("path") or "")
            self._dj_planned_key = nkey
            play_next = self._plan_dj_voice(nxt)
            self._dj_voice_key = nkey if play_next else None
            if play_next:
                nan = self.analysis_of(nxt) or {}
                self.ai.request(nkey, nxt.get("artist") or "", nxt.get("title") or "",
                                following.get("title") if following else "",
                                energy=nan.get("energy"), mood=nan.get("mood") or "",
                                bpm=nan.get("bpm"))
                self._requested_line_key = nkey
            else:
                self._requested_line_key = None
        elif nxt_is_id:
            # a station ID or pre-ID clip plays clean: no DJ voice and no line for it
            self._requested_line_key = None
            self._dj_planned_key = None
            self._dj_voice_key = None

    def _plan_dj_voice(self, track: dict | None) -> bool:
        """Decide once for a song whether its transition gets a DJ voice line."""
        if not track or not self.dj_transitions_enabled():
            return False
        if is_station_id_track(track, self.settings):
            return False
        ai_cfg = self.settings.get("ai", {})
        if not ai_cfg.get("voice_enabled", True):
            return False
        mode = str(ai_cfg.get("voice_mode", "always") or "always").lower()
        play, self._voice_skipped = voice_slot(mode, ai_cfg.get("voice_chance", 50),
                                               ai_cfg.get("voice_every", 3),
                                               self._voice_skipped, random.Random())
        return play

    def _queue_dj_line(self, track: dict | None) -> None:
        if not track or not self.dj_transitions_enabled():
            return
        if is_station_id_track(track, self.settings):
            return
        key = track_key(track["id"], track.get("path") or "")
        if key == self._requested_line_key:
            # the line for this play was already asked for at the previous transition
            self._requested_line_key = None
            return
        if key == self._dj_planned_key:
            return  # the DJ voice slot for this play was already decided
        self._requested_line_key = None
        play = self._plan_dj_voice(track)
        self._dj_planned_key = key
        self._dj_voice_key = key if play else None
        if not play:
            return
        with self.lock:
            nxt_title = self.queue[0].get("title", "") if self.queue else ""
        self.request_line_for(track, nxt_title)

    def request_line_for(self, track: dict | None, next_title: str = "") -> None:
        if not track or not self.dj_transitions_enabled():
            return
        if is_station_id_track(track, self.settings):
            return
        key = track_key(track["id"], track.get("path") or "")
        an = self.analysis_of(track) or {}
        self.ai.request(key, track.get("artist") or "", track.get("title") or "", next_title,
                        energy=an.get("energy"), mood=an.get("mood") or "", bpm=an.get("bpm"))

    # ---------- user queue actions ----------
    def add_to_queue(self, track: dict) -> None:
        with self.lock:
            t = dict(track)
            t["_locked"] = False
            t["_added_by"] = "manual"
            self.queue.append(t)
        self._emit("queue_changed", None)
        self._ensure_queue_analysis()
        self._sync_prepared_next()

    def queue_move(self, index: int, delta: int) -> None:
        with self.lock:
            j = index + delta
            if 0 <= index < len(self.queue) and 0 <= j < len(self.queue):
                if self.queue[index].get("_locked") or self.queue[j].get("_locked"):
                    return
                self.queue[index], self.queue[j] = self.queue[j], self.queue[index]
                self._drop_orphan_pre_ids()
        self._emit("queue_changed", None)
        self._ensure_queue_analysis()
        # removing a station ID can also drop the pre-ID at the head, so always re-check
        self._sync_prepared_next()

    def queue_remove(self, index: int) -> None:
        with self.lock:
            if 0 <= index < len(self.queue) and not self.queue[index].get("_locked"):
                self.queue.pop(index)
                self._drop_orphan_pre_ids()
        self._emit("queue_changed", None)
        self._ensure_queue_analysis()
        # removing a station ID can also drop the pre-ID at the head, so always re-check
        self._sync_prepared_next()

    def queue_clear(self) -> None:
        """Remove every song from the queue and drop the prepared next song."""
        with self.lock:
            self.queue.clear()
        self._cancel_replan()
        self._preparing_for = None
        self._planned_next_id = None
        self._requested_line_key = None
        self._dj_planned_key = None
        self._dj_voice_key = None
        self.engine.clear_next()
        self._emit("queue_changed", None)

    def queue_toggle_lock(self, index: int) -> None:
        with self.lock:
            if 0 <= index < len(self.queue):
                self.queue[index]["_locked"] = not self.queue[index].get("_locked", False)
        self._emit("queue_changed", None)

    def queue_replace(self, index: int) -> None:
        """Swap a queued song for another fitting one, keeping the same slot."""
        with self.lock:
            if not (0 <= index < len(self.queue)) or self.queue[index].get("_locked"):
                return
            old = self.queue[index]
            cur = self.current
            cur_an = self.analysis_of(cur)
            exclude = {old["id"]} | {t["id"] for t in self.queue}
        # pick without the lock held: scoring the pool can take a moment
        crit = self._default_crit()
        picked = pick_next(self.library, self.settings, crit, cur, cur_an, exclude,
                           set(), set(), random.Random(), set(), pool=self.get_pool())
        if picked:
            with self.lock:
                # the queue may have changed while picking; only replace the same slot
                if (0 <= index < len(self.queue) and not self.queue[index].get("_locked")
                        and self.queue[index].get("id") == old.get("id")):
                    p = dict(picked)
                    p["_locked"] = False
                    p["_added_by"] = "swap"
                    self.queue[index] = p
                    self._drop_orphan_pre_ids()
        self._emit("queue_changed", None)
        self._ensure_queue_analysis()
        # replacing a station ID can also drop the pre-ID at the head, so always re-check
        self._sync_prepared_next()

    def build_from_request(self, text: str, replace: bool = False) -> None:
        parsed = parse_request(text)
        self.settings["ai"]["lines_light"] = bool(parsed.get("talk_light")) or bool(
            self.settings.get("ai", {}).get("lines_light"))
        save_settings(self.settings)
        if parsed.get("bump"):
            with self.lock:
                base = {t["id"] for t in self.queue}
                if self.current:
                    base.add(self.current["id"])
                picked = pick_next(self.library, self.settings, parsed["segments"][0], self.current,
                                   self.analysis_of(self.current), base, set(), set(),
                                   random.Random(), set(), pool=self.get_pool())
                if picked:
                    p = dict(picked)
                    p["_locked"] = False
                    p["_added_by"] = "bump"
                    self.queue.insert(0, p)
            self._emit("queue_changed", None)
            self._emit("ticker", "Bump added after this song")
            self._ensure_queue_analysis()
            self._sync_prepared_next()
            return
        if not parsed.get("ok"):
            self._emit("ticker", "Request not understood. Try: fill 30 minutes with slow love songs, then 90s dance hits")
            return
        pool = self.get_pool()
        tracks = build_queue(self.library, self.settings, parsed, self.current,
                             self.analysis_of(self.current),
                             exclude_ids={t["id"] for t in self.queue} if not replace else set(),
                             pool=pool)
        new_tracks: list[dict] = []
        for t in tracks:
            t = dict(t)
            t["_locked"] = False
            t["_added_by"] = "request"
            new_tracks.append(t)
        with self.lock:
            if replace:
                base = [t for t in self.queue if t.get("_locked")]
            else:
                base = list(self.queue)
            if new_tracks:
                self.queue = append_with_station_ids(base, new_tracks, self.settings, pool)
            elif replace:
                self.queue = base
        if not tracks:
            self._emit("ticker", "No songs matched. Check RadioDJ categories/tags or sync the library.")
        else:
            total = sum(track_length(t, self.analysis_of(t)) for t in tracks)
            self._emit("ticker", f"Queued {len(tracks)} songs ({int(total // 60)} min): {text}")
        self._emit("queue_changed", None)
        self._ensure_queue_analysis()
        self._sync_prepared_next()

    def generate_queue(self, prompt: str = "", count: int = 6, category: str = "All categories",
                       beat_match: bool = True, dj_transitions: bool = True,
                       effects_enabled: bool = True, replace: bool = False,
                       play: bool = False, duck_percent: float | None = None,
                       voice_start: str | None = None, pre_fx: str | None = None,
                       post_fx: str | None = None, random_effects: bool | None = None,
                       dynamic_fades: bool | None = None, voice_gain_pct: float | None = None,
                       random_effects_chance: int | None = None,
                       voice_enabled: bool | None = None,
                       categories: list[str] | None = None,
                       subcategories: list[str] | None = None) -> int:
        """Generate a queue from a prompt, category and beat-match setting.

        Saves the DJ transition and effect options, then fills or replaces the queue.
        Returns the number of songs added.
        """
        try:
            n = max(1, min(200, int(count)))
        except (TypeError, ValueError):
            n = 6
        category = (category or "All categories").strip() or "All categories"
        prompt = (prompt or "").strip()
        old_dj, old_eff = self.dj_transitions_enabled(), self.effects_enabled()
        old_rand = self.random_effects_enabled()
        old_dynfade = self.dynamic_fades_enabled()
        old_voice = bool(self.settings.get("ai", {}).get("voice_enabled", True))
        old_chance = self.settings.get("mixing", {}).get("random_effects_chance", 70)
        old_pre = self.settings.get("mixing", {}).get("pre_fx", "off")
        old_post = self.settings.get("mixing", {}).get("post_fx", "off")
        options_changed = (old_dj != bool(dj_transitions) or old_eff != bool(effects_enabled)
                           or (voice_enabled is not None and bool(voice_enabled) != old_voice)
                           or (random_effects is not None and bool(random_effects) != old_rand)
                           or (dynamic_fades is not None and bool(dynamic_fades) != old_dynfade)
                           or (random_effects_chance is not None and int(random_effects_chance) != int(old_chance or 0))
                           or (pre_fx is not None and pre_fx != old_pre)
                           or (post_fx is not None and post_fx != old_post))
        self.settings.setdefault("mixing", {})["dj_transitions"] = bool(dj_transitions)
        self.settings["mixing"]["effects_enabled"] = bool(effects_enabled)
        if voice_enabled is not None:
            self.settings.setdefault("ai", {})["voice_enabled"] = bool(voice_enabled)
        if duck_percent is not None:
            try:
                pct = max(0.0, min(95.0, float(duck_percent)))
                self.settings.setdefault("ai", {})["duck"] = pct / 100.0
            except (TypeError, ValueError):
                pass
        if voice_start is not None and str(voice_start).lower() in VOICE_START_LABELS:
            self.settings.setdefault("ai", {})["voice_start"] = str(voice_start).lower()
        if pre_fx is not None and str(pre_fx).lower() in PRE_FX_LABELS:
            self.settings.setdefault("mixing", {})["pre_fx"] = str(pre_fx).lower()
        if post_fx is not None and str(post_fx).lower() in POST_FX_LABELS:
            self.settings.setdefault("mixing", {})["post_fx"] = str(post_fx).lower()
        if random_effects is not None:
            self.settings.setdefault("mixing", {})["random_effects"] = bool(random_effects)
        if dynamic_fades is not None:
            self.settings.setdefault("mixing", {})["dynamic_fades"] = bool(dynamic_fades)
        if voice_gain_pct is not None:
            try:
                self.settings.setdefault("ai", {})["voice_gain"] = max(50.0, min(250.0, float(voice_gain_pct)))
            except (TypeError, ValueError):
                pass
        if random_effects_chance is not None:
            try:
                self.settings.setdefault("mixing", {})["random_effects_chance"] = max(0, min(100, int(round(float(random_effects_chance)))))
            except (TypeError, ValueError):
                pass
        save_settings(self.settings)
        if prompt:
            parsed = parse_request(prompt)
            if not parsed.get("ok"):
                self._emit("ticker", "Request not understood. Try: love songs from the 90s, or beat-matched upbeat OPM songs")
                return 0
            if parsed.get("talk_light"):
                self.settings.setdefault("ai", {})["lines_light"] = True
                save_settings(self.settings)
        else:
            parsed = {"segments": [], "talk_light": False, "bump": False, "ok": True, "text": "", "count": n}
        segment = dict(parsed["segments"][0]) if parsed.get("segments") else {}
        if not segment:
            segment = {"want_mood": None, "want_energy": None, "terms": [], "minutes": None, "label": ""}
        segment["minutes"] = None  # the song count controls the queue size here
        cat_list = [str(c).strip() for c in (categories or []) if str(c).strip()]
        if not cat_list and category.lower() != "all categories":
            cat_list = [category]
        segment["categories"] = cat_list
        segment["subcategories"] = [str(s).strip() for s in (subcategories or []) if str(s).strip()]
        segment["category"] = None
        segment["beat_match"] = bool(beat_match)
        parsed = dict(parsed)
        parsed["segments"] = [segment]
        parsed["count"] = n
        with self.lock:
            locked_ids = {t["id"] for t in self.queue if t.get("_locked")}
            exclude = locked_ids if replace else ({t["id"] for t in self.queue} | locked_ids)
        pool = self.get_pool()
        tracks = build_queue(self.library, self.settings, parsed, self.current,
                             self.analysis_of(self.current), exclude_ids=exclude,
                             max_songs=n, count=n, pool=pool)
        new_tracks = []
        for tr in tracks:
            t = dict(tr)
            t["_locked"] = False
            t["_added_by"] = "generated"
            new_tracks.append(t)
        with self.lock:
            if replace:
                base = [t for t in self.queue if t.get("_locked")]
            else:
                base = list(self.queue)
            if new_tracks:
                self.queue = append_with_station_ids(base, new_tracks, self.settings, pool)
            elif replace:
                self.queue = base
        if not tracks:
            self._emit("ticker", "No songs matched. Check RadioDJ categories/tags or sync the library.")
        else:
            total = sum(track_length(t, self.analysis_of(t)) for t in tracks)
            voice_now = bool(self.settings.get("ai", {}).get("voice_enabled", True))
            opts = (f"AI DJ voice {'on' if voice_now else 'off'}, transitions "
                    f"{'on' if dj_transitions else 'off'}, effects {'on' if effects_enabled else 'off'}")
            label = prompt or (", ".join(cat_list) if cat_list else category)
            self._emit("ticker", f"Queued {len(tracks)} songs ({int(total // 60)} min; {opts}): {label}")
        self._emit("queue_changed", None)
        self._ensure_queue_analysis()
        self.ai.update_settings(self.settings)
        if options_changed and self.current and self.queue:
            with self._plan_lock:
                self._cancel_replan()
                self._preparing_for = None
                self._planned_next_id = None
                self._requested_line_key = None
                self._dj_planned_key = None
                self._dj_voice_key = None
                self.engine.clear_next()
                self._maybe_prepare_next(force=True)
        else:
            self._sync_prepared_next()
        if play and tracks and not self.engine.snapshot().get("playing"):
            self.play_next_manual()
        return len(tracks)

    def play_request(self, text: str) -> None:
        self.build_from_request(text, replace=True)
        if not self.engine.snapshot()["playing"]:
            self.play_next_manual()


# ===================================================================== UI
class App:
    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.settings = load_settings()
        self.ui_events: "pyqueue.Queue" = pyqueue.Queue()
        self.ctl = Controller(self.settings, self.ui_events)
        self.devices = list_output_devices()
        self._last_tick = 0.0
        self._last_analysis_count = -1
        self._lib_state_lock = threading.Lock()
        self._lib_request = None
        self._lib_generation = 0
        self._lib_busy = False
        self._lib_after_id = None
        self._lib_insert_after_id = None
        self._lib_insert_rows: list[dict] = []
        self._lib_insert_pos = 0
        self._lib_insert_gen = 0
        self._preview_status = None
        self._cue_source: str | None = None
        self._cue_note = ""
        self._cue_note_until = 0.0
        self._update_info: dict | None = None
        self._update_checking = False
        self._update_downloading = False
        self._update_manual = False
        self._tts_updates: list[dict] = []
        cleanup_updates()
        self._build_style()
        self._build_ui()
        self._refresh_queue()
        self._refresh_sync_label()
        # load the library view in the background after the window is up
        self.root.after(0, self._load_library_view)
        self.root.after(100, self._poll)
        if self.settings.get("updates", {}).get("auto_check", True):
            self.root.after(3000, lambda: self._check_updates(manual=False))
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)

    # ---------- style ----------
    def _build_style(self) -> None:
        st = ttk.Style()
        try:
            st.theme_use("clam")
        except tk.TclError:
            pass
        st.configure(".", background=BG, foreground=TEXT, fieldbackground=PANEL_2, bordercolor=PANEL_2, font=("Segoe UI", 10))
        st.configure("TFrame", background=BG)
        st.configure("Panel.TFrame", background=PANEL, relief="flat")
        st.configure("TLabel", background=BG, foreground=TEXT)
        st.configure("Panel.TLabel", background=PANEL, foreground=TEXT)
        st.configure("Muted.TLabel", background=PANEL, foreground=MUTED, font=("Segoe UI", 9))
        st.configure("Head.TLabel", background=PANEL, foreground=ACCENT, font=("Segoe UI Semibold", 10))
        st.configure("Title.TLabel", background=PANEL, foreground=TEXT, font=("Segoe UI Semibold", 16))
        st.configure("Big.TLabel", background=PANEL, foreground=ACCENT, font=("Segoe UI Semibold", 12))
        st.configure("TButton", background=PANEL_2, foreground=TEXT, borderwidth=0, padding=(10, 6))
        st.map("TButton", background=[("active", "#2f3644"), ("disabled", PANEL)])
        st.configure("Accent.TButton", background=ACCENT, foreground="#101114", font=("Segoe UI Semibold", 10))
        st.map("Accent.TButton", background=[("active", "#ffa04d")])
        st.configure("Cyan.TButton", background=ACCENT_2, foreground="#101114", font=("Segoe UI Semibold", 10))
        st.map("Cyan.TButton", background=[("active", "#55d6e6")])
        st.configure("TCombobox", fieldbackground=PANEL_2, background=PANEL_2, foreground=TEXT,
                     arrowcolor=TEXT, selectbackground=PANEL_2, selectforeground=TEXT)
        st.map("TCombobox", fieldbackground=[("readonly", PANEL_2)], foreground=[("readonly", TEXT)])
        st.configure("Treeview", background=PANEL_2, fieldbackground=PANEL_2, foreground=TEXT,
                     rowheight=26, borderwidth=0)
        st.configure("Treeview.Heading", background=PANEL, foreground=MUTED, relief="flat", font=("Segoe UI Semibold", 9))
        st.map("Treeview", background=[("selected", "#3a4254")], foreground=[("selected", TEXT)])
        st.configure("TEntry", fieldbackground=PANEL_2, foreground=TEXT, insertcolor=TEXT, padding=6)
        st.configure("TCheckbutton", background=PANEL, foreground=TEXT)
        st.map("TCheckbutton", background=[("active", PANEL)])
        st.configure("Horizontal.TProgressbar", troughcolor=PANEL_2, background=ACCENT, borderwidth=0, thickness=8)
        st.configure("TScrollbar", background=PANEL_2, troughcolor=PANEL, arrowcolor=TEXT)

    # ---------- layout ----------
    def _load_brand_assets(self) -> None:
        """Load the impnlee logo, wordmark and window icon bundled from impnlee.com."""
        self._logo_img = None
        self._wordmark_img = None
        assets = RESOURCE_DIR / "assets"
        try:
            path = assets / "impnlee-mark-40.png"
            if path.exists():
                self._logo_img = tk.PhotoImage(file=str(path))
        except tk.TclError:
            self._logo_img = None
        try:
            path = assets / "impnlee-wordmark.png"
            if path.exists():
                self._wordmark_img = tk.PhotoImage(file=str(path))
        except tk.TclError:
            self._wordmark_img = None
        try:
            icon = assets / "impnlee.ico"
            if icon.exists():
                self.root.iconbitmap(str(icon))
        except tk.TclError:
            pass

    def _build_ui(self) -> None:
        root = self.root
        root.title("impnlee RadioAI Mixer — X FM Naga")
        root.configure(bg=BG)
        root.geometry("1440x860")
        root.minsize(1280, 760)
        self._load_brand_assets()

        # ---- top bar ----
        top = ttk.Frame(root, padding=(14, 10, 14, 8))
        top.pack(fill="x")
        if self._logo_img is not None:
            tk.Label(top, image=self._logo_img, bg=BG, borderwidth=0).pack(side="left", padx=(0, 8))
        if self._wordmark_img is not None:
            tk.Label(top, image=self._wordmark_img, bg=BG, borderwidth=0).pack(side="left", padx=(0, 10))
        else:
            ttk.Label(top, text="impnlee", foreground=TEXT, font=("Segoe UI Semibold", 15)).pack(side="left", padx=(0, 10))
        ttk.Label(top, text="RadioAI Mixer", foreground=ACCENT, font=("Segoe UI Semibold", 14)).pack(side="left")
        ttk.Label(top, text="  X FM Naga", foreground=MUTED).pack(side="left")
        ttk.Button(top, text="RadioDJ + AI settings", command=self._open_settings).pack(side="right", padx=(6, 0))
        self.update_btn = ttk.Button(top, text="Check updates", command=self._on_update_click)
        self.update_btn.pack(side="right", padx=(6, 0))
        ttk.Button(top, text="Sync now", command=self.ctl.sync_now).pack(side="right", padx=(6, 0))
        self.voice_var = tk.BooleanVar(value=bool(self.settings["ai"].get("voice_enabled", True)))
        ttk.Checkbutton(top, text="AI voice", variable=self.voice_var, command=self._toggle_voice).pack(side="right", padx=(12, 0))
        ttk.Label(top, text="Output:", foreground=MUTED).pack(side="right", padx=(16, 6))
        self.device_var = tk.StringVar()
        self.device_combo = ttk.Combobox(top, textvariable=self.device_var, state="readonly", width=46)
        self.device_combo.pack(side="right")
        self.device_combo["values"] = self._device_labels()
        self.device_combo.bind("<<ComboboxSelected>>", lambda e: self._apply_device_from_combo())
        self._select_default_device_label()

        # ---- main columns ----
        main = ttk.Frame(root, padding=(14, 4, 14, 6))
        main.pack(fill="both", expand=True)
        main.columnconfigure(0, weight=0, minsize=380)
        main.columnconfigure(1, weight=1)
        main.columnconfigure(2, weight=0, minsize=340)
        main.rowconfigure(0, weight=1)

        self._build_now_playing(main)
        self._build_queue(main)
        self._build_transition(main)

        # ---- cue audition bar ----
        cuebar = ttk.Frame(root, padding=(14, 0, 14, 4))
        cuebar.pack(fill="x")
        ttk.Label(cuebar, text="CUE", foreground=ACCENT_2,
                  font=("Segoe UI Semibold", 9)).pack(side="left")
        ttk.Button(cuebar, text="▶ Play cue", style="Cyan.TButton", command=self._cue_play).pack(side="left", padx=(8, 0))
        ttk.Button(cuebar, text="■ Stop cue", command=self._cue_stop).pack(side="left", padx=(4, 0))
        self.cue_var = tk.StringVar(value="Select a library or queue song, then press Play cue.")
        ttk.Label(cuebar, textvariable=self.cue_var, foreground=MUTED).pack(side="left", padx=(12, 0))

        # ---- bottom status bar ----
        bottom = ttk.Frame(root, padding=(14, 4, 14, 8))
        bottom.pack(fill="x")
        self.ticker_var = tk.StringVar(value="Ready. Build a queue from the Request box or press Play queue.")
        tk.Label(bottom, textvariable=self.ticker_var, bg="#0c0e12", fg=ACCENT_2, anchor="w",
                 font=("Consolas", 11), padx=10, pady=6).pack(fill="x")
        status = ttk.Frame(root, padding=(14, 0, 14, 8))
        status.pack(fill="x")
        self.status_var = tk.StringVar(value="RadioDJ: not synced yet")
        ttk.Label(status, textvariable=self.status_var, foreground=MUTED).pack(side="left")
        ttk.Label(status, text=f"v{__version__}", foreground=MUTED).pack(side="right", padx=(0, 12))
        self.sync_info_var = tk.StringVar(value="")
        ttk.Label(status, textvariable=self.sync_info_var, foreground=MUTED).pack(side="left", padx=(18, 0))
        self.queue_info_var = tk.StringVar(value="")
        ttk.Label(status, textvariable=self.queue_info_var, foreground=MUTED).pack(side="right")

    def _build_now_playing(self, parent) -> None:
        f = ttk.Frame(parent, style="Panel.TFrame", padding=16)
        f.grid(row=0, column=0, sticky="nsew", padx=(0, 10))
        f.columnconfigure(0, weight=1)
        ttk.Label(f, text="NOW PLAYING", style="Head.TLabel").grid(row=0, column=0, sticky="w")
        self.np_title = tk.StringVar(value="Nothing playing")
        self.np_artist = tk.StringVar(value="Press Play to start the queue")
        ttk.Label(f, textvariable=self.np_title, style="Title.TLabel", wraplength=340).grid(row=1, column=0, sticky="w", pady=(8, 2))
        ttk.Label(f, textvariable=self.np_artist, style="Panel.TLabel", foreground=ACCENT_2,
                  font=("Segoe UI", 11)).grid(row=2, column=0, sticky="w")
        self.np_meta = tk.StringVar(value="")
        ttk.Label(f, textvariable=self.np_meta, style="Muted.TLabel", wraplength=340).grid(row=3, column=0, sticky="w", pady=(8, 0))

        self.progress = tk.Canvas(f, height=46, bg=PANEL, highlightthickness=0)
        self.progress.grid(row=4, column=0, sticky="ew", pady=(12, 2))
        self.progress.bind("<Configure>", lambda e: self._draw_progress())
        self.time_var = tk.StringVar(value="0:00 / 0:00")
        ttk.Label(f, textvariable=self.time_var, style="Muted.TLabel").grid(row=5, column=0, sticky="w")
        self.state_var = tk.StringVar(value="IDLE")
        ttk.Label(f, textvariable=self.state_var, style="Big.TLabel").grid(row=6, column=0, sticky="w", pady=(6, 0))

        btns = ttk.Frame(f, style="Panel.TFrame")
        btns.grid(row=7, column=0, sticky="ew", pady=(14, 0))
        ttk.Button(btns, text="▶ Play queue", style="Accent.TButton", command=self._play).pack(side="left")
        ttk.Button(btns, text="■ Stop", command=self._stop).pack(side="left", padx=(6, 0))
        ttk.Button(btns, text="Mix now ▶▶", style="Cyan.TButton", command=self.ctl.skip).pack(side="left", padx=(6, 0))

        ttk.Separator(f).grid(row=8, column=0, sticky="ew", pady=(16, 10))
        ttk.Label(f, text="UP NEXT / TRANSITION", style="Head.TLabel").grid(row=9, column=0, sticky="w")
        self.next_title = tk.StringVar(value="—")
        self.next_plan = tk.StringVar(value="The app picks the next song and mix plan.")
        ttk.Label(f, textvariable=self.next_title, style="Panel.TLabel", wraplength=340,
                  font=("Segoe UI Semibold", 11)).grid(row=10, column=0, sticky="w", pady=(6, 2))
        ttk.Label(f, textvariable=self.next_plan, style="Muted.TLabel", wraplength=340).grid(row=11, column=0, sticky="w")
        ttk.Label(f, text="DJ LINE", style="Head.TLabel").grid(row=12, column=0, sticky="w", pady=(14, 0))
        self.dj_line_var = tk.StringVar(value="—")
        ttk.Label(f, textvariable=self.dj_line_var, style="Panel.TLabel", wraplength=340,
                  font=("Segoe UI", 11, "italic")).grid(row=13, column=0, sticky="w", pady=(4, 0))
        self.analysis_var = tk.StringVar(value="Analysis: —")
        ttk.Label(f, textvariable=self.analysis_var, style="Muted.TLabel", wraplength=340).grid(row=14, column=0, sticky="w", pady=(14, 0))

    def _build_queue(self, parent) -> None:
        f = ttk.Frame(parent, style="Panel.TFrame", padding=12)
        f.grid(row=0, column=1, sticky="nsew", padx=(0, 10))
        f.columnconfigure(0, weight=1)
        f.rowconfigure(1, weight=1)
        head = ttk.Frame(f, style="Panel.TFrame")
        head.grid(row=0, column=0, sticky="ew", pady=(0, 8))
        ttk.Label(head, text="QUEUE", style="Head.TLabel").pack(side="left")
        self.queue_count = ttk.Label(head, text="0 songs", style="Muted.TLabel")
        self.queue_count.pack(side="left", padx=(8, 0))
        ttk.Button(head, text="Clear queue", command=self._queue_clear).pack(side="right")

        cols = ("pos", "title", "artist", "len", "bpm", "key", "mood", "cat", "src")
        self.tree = ttk.Treeview(f, columns=cols, show="headings", selectmode="browse")
        widths = {"pos": 34, "title": 230, "artist": 150, "len": 52, "bpm": 56, "key": 56, "mood": 62, "cat": 130, "src": 52}
        heads = {"pos": "#", "title": "Title", "artist": "Artist", "len": "Len", "bpm": "BPM", "key": "Key",
                 "mood": "Mood", "cat": "Category / Sub / Genre", "src": "Source"}
        for c in cols:
            self.tree.heading(c, text=heads[c], anchor="w")
            self.tree.column(c, width=widths[c], anchor="w", stretch=(c in ("title", "artist", "cat")))
        self.tree.grid(row=1, column=0, sticky="nsew")
        sb = ttk.Scrollbar(f, orient="vertical", command=self.tree.yview)
        sb.grid(row=1, column=1, sticky="ns")
        self.tree.configure(yscrollcommand=sb.set)
        self.tree.bind("<Double-1>", lambda e: self._queue_lock())
        self.tree.bind("<Button-1>", lambda e: self._mark_cue_source("queue"), add="+")
        self.tree.bind("<<TreeviewSelect>>", lambda e: self._on_cue_select("queue"))

        # queue controls
        qb = ttk.Frame(f, style="Panel.TFrame")
        qb.grid(row=2, column=0, columnspan=2, sticky="ew", pady=(8, 6))
        ttk.Button(qb, text="▲ Up", command=lambda: self._queue_move(-1)).pack(side="left")
        ttk.Button(qb, text="▼ Down", command=lambda: self._queue_move(1)).pack(side="left", padx=(4, 0))
        ttk.Button(qb, text="Lock / unlock", command=self._queue_lock).pack(side="left", padx=(4, 0))
        ttk.Button(qb, text="Swap song", command=self._queue_swap).pack(side="left", padx=(4, 0))
        ttk.Button(qb, text="Remove", command=self._queue_remove).pack(side="left", padx=(4, 0))
        ttk.Button(qb, text="Bump next", style="Cyan.TButton",
                   command=lambda: self.ctl.build_from_request("bump after this song")).pack(side="right")

        # library search / add
        ttk.Separator(f).grid(row=3, column=0, columnspan=2, sticky="ew", pady=(4, 8))
        srow = ttk.Frame(f, style="Panel.TFrame")
        srow.grid(row=4, column=0, columnspan=2, sticky="ew")
        ttk.Label(srow, text="Library", style="Head.TLabel").pack(side="left")
        self.search_var = tk.StringVar()
        ent = ttk.Entry(srow, textvariable=self.search_var, width=24)
        ent.pack(side="left", fill="x", expand=True, padx=(8, 6))
        ent.bind("<KeyRelease>", lambda e: self._schedule_library_view(180))
        ttk.Button(srow, text="Add to queue", style="Accent.TButton", command=self._add_selected_library).pack(side="right")
        frow = ttk.Frame(f, style="Panel.TFrame")
        frow.grid(row=5, column=0, columnspan=2, sticky="ew", pady=(6, 0))
        frow.columnconfigure(1, weight=1)
        frow.columnconfigure(3, weight=1)
        ttk.Label(frow, text="Category", style="Muted.TLabel").grid(row=0, column=0, sticky="w")
        self.cat_filter_var = tk.StringVar(value="All categories")
        self.cat_filter = ttk.Combobox(frow, textvariable=self.cat_filter_var, state="readonly", width=12)
        self.cat_filter.grid(row=0, column=1, sticky="ew", padx=(6, 10))
        self.cat_filter.bind("<<ComboboxSelected>>", self._on_cat_filter_changed)
        ttk.Label(frow, text="Subcategory", style="Muted.TLabel").grid(row=0, column=2, sticky="w")
        self.subcat_filter_var = tk.StringVar(value="All subcategories")
        self.subcat_filter = ttk.Combobox(frow, textvariable=self.subcat_filter_var, state="readonly", width=12)
        self.subcat_filter.grid(row=0, column=3, sticky="ew", padx=(6, 0))
        self.subcat_filter.bind("<<ComboboxSelected>>", lambda e: self._load_library_view())
        self._lib_sort = ("artist", False)
        self._lib_head_names = {"title": "Title", "artist": "Artist",
                                "cat": "Category / Subcategory / Genre", "bpm": "BPM", "key": "Key"}
        self._lib_col_widths = {"title": 210, "artist": 140, "cat": 200, "bpm": 52, "key": 48}
        self.lib_tree = ttk.Treeview(f, columns=("title", "artist", "cat", "bpm", "key"), show="headings", height=7)
        for c in ("title", "artist", "cat", "bpm", "key"):
            self.lib_tree.heading(c, text=self._lib_head_names[c], anchor="w",
                                  command=lambda col=c: self._sort_library(col))
            self.lib_tree.column(c, width=self._lib_col_widths[c], anchor="w",
                                 stretch=(c in ("title", "artist", "cat")))
        self.lib_tree.grid(row=6, column=0, sticky="nsew", pady=(6, 0))
        self.lib_tree.bind("<Double-1>", lambda e: self._add_selected_library())
        self.lib_tree.bind("<Button-1>", lambda e: self._mark_cue_source("library"), add="+")
        self.lib_tree.bind("<<TreeviewSelect>>", lambda e: self._on_cue_select("library"))
        lsb = ttk.Scrollbar(f, orient="vertical", command=self.lib_tree.yview)
        lsb.grid(row=6, column=1, sticky="ns", pady=(6, 0))
        self.lib_tree.configure(yscrollcommand=lsb.set)
        self.lib_count_var = tk.StringVar(value="Loading library...")
        ttk.Label(f, textvariable=self.lib_count_var, style="Muted.TLabel").grid(row=7, column=0, sticky="w", pady=(4, 0))
        self._update_library_headings()

    def _build_transition(self, parent) -> None:
        f = ttk.Frame(parent, style="Panel.TFrame", padding=16)
        f.grid(row=0, column=2, sticky="nsew")
        f.columnconfigure(0, weight=1)

        ttk.Label(f, text="TRANSITION CONTROLS", style="Head.TLabel").grid(row=0, column=0, sticky="w")
        ttk.Label(f, text="Style for the next mix", style="Muted.TLabel").grid(row=1, column=0, sticky="w", pady=(8, 2))
        self.style_var = tk.StringVar(value=STYLE_LABELS.get(self.settings["mixing"].get("base_style", "auto"), "Auto (AI picks)"))
        self.style_combo = ttk.Combobox(f, textvariable=self.style_var, state="readonly",
                                        values=[STYLE_LABELS[k] for k in ("auto", "smooth", "beat_blend", "bass_swap",
                                                                           "quick_cut_echo", "loop_roll", "club", "radio", "chill")])
        self.style_combo.grid(row=2, column=0, sticky="ew")
        self.style_combo.bind("<<ComboboxSelected>>", lambda e: self._apply_mixing_settings())

        ttk.Label(f, text="Hour mood / base style (optional)", style="Muted.TLabel").grid(row=3, column=0, sticky="w", pady=(10, 2))
        self.mood_var = tk.StringVar(value=self.settings["mixing"].get("base_mood", "auto"))
        mood_combo = ttk.Combobox(f, textvariable=self.mood_var, state="readonly",
                                  values=["auto", "club", "radio", "chill"])
        mood_combo.grid(row=4, column=0, sticky="ew")
        mood_combo.bind("<<ComboboxSelected>>", lambda e: self._apply_mixing_settings())

        self.lines_light_var = tk.BooleanVar(value=bool(self.settings["ai"].get("lines_light", False)))
        ttk.Checkbutton(f, text="Keep DJ lines light (short, fewer)", variable=self.lines_light_var,
                        command=self._apply_mixing_settings).grid(row=5, column=0, sticky="w", pady=(10, 0))
        ttk.Button(f, text="Re-plan next transition", command=self._replan_next).grid(row=6, column=0, sticky="ew", pady=(10, 0))

        ttk.Label(f, text="Auto queue size (songs)", style="Muted.TLabel").grid(row=7, column=0, sticky="w", pady=(10, 2))
        qrow = ttk.Frame(f, style="Panel.TFrame")
        qrow.grid(row=8, column=0, sticky="ew")
        try:
            qsize0 = max(1, min(200, int(self.settings["mixing"].get("queue_size", 6))))
        except (TypeError, ValueError):
            qsize0 = 6
        self.queue_size_var = tk.StringVar(value=str(qsize0))
        self.queue_size_spin = ttk.Spinbox(qrow, from_=1, to=200, increment=1, width=5,
                                           textvariable=self.queue_size_var, command=self._apply_queue_size)
        self.queue_size_spin.pack(side="left")
        self.queue_size_spin.bind("<Return>", lambda e: self._apply_queue_size())
        self.queue_size_spin.bind("<FocusOut>", lambda e: self._apply_queue_size(False))
        ttk.Button(qrow, text="Fill queue now", command=self._fill_queue).pack(side="left", padx=(6, 0))

        ttk.Separator(f).grid(row=9, column=0, sticky="ew", pady=(14, 10))
        ttk.Label(f, text="PLANNED MIX", style="Head.TLabel").grid(row=10, column=0, sticky="w")
        self.plan_detail = tk.StringVar(value="No transition planned yet.")
        ttk.Label(f, textvariable=self.plan_detail, style="Panel.TLabel", wraplength=300, justify="left").grid(row=11, column=0, sticky="w", pady=(6, 0))
        self.effect_var = tk.StringVar(value="Effects (applied at transitions only): filter sweep, echo out, bass swap, loop roll, reverb, hard cut")
        ttk.Label(f, textvariable=self.effect_var, style="Muted.TLabel", wraplength=300, justify="left").grid(row=12, column=0, sticky="w", pady=(8, 0))

        ttk.Separator(f).grid(row=13, column=0, sticky="ew", pady=(14, 10))
        ttk.Label(f, text="REQUEST (TYPE OR SPEAK)", style="Head.TLabel").grid(row=14, column=0, sticky="w")
        self.request_var = tk.StringVar()
        req = ttk.Entry(f, textvariable=self.request_var)
        req.grid(row=15, column=0, sticky="ew", pady=(6, 6))
        req.bind("<Return>", lambda e: self._do_request(False))
        rb = ttk.Frame(f, style="Panel.TFrame")
        rb.grid(row=16, column=0, sticky="ew")
        ttk.Button(rb, text="Add to queue", command=lambda: self._do_request(False)).pack(side="left")
        ttk.Button(rb, text="Replace & play", style="Accent.TButton", command=lambda: self._do_request(True)).pack(side="left", padx=(6, 0))
        ttk.Button(f, text="Generate queue...", command=self._open_queue_generator).grid(row=17, column=0, sticky="ew", pady=(6, 0))
        ttk.Label(f, text='Try: "fill 30 minutes with slow love songs, then lift into 90s dance hits, keep DJ lines light" '
                          'or "more OPM, less talk" or "give me a bump after this song".',
                  style="Muted.TLabel", wraplength=300, justify="left").grid(row=18, column=0, sticky="w", pady=(8, 0))

        ttk.Separator(f).grid(row=19, column=0, sticky="ew", pady=(14, 10))
        ttk.Label(f, text="STATION NOTES", style="Head.TLabel").grid(row=20, column=0, sticky="w")
        self.notes_var = tk.StringVar(value="No DJ line yet.")
        ttk.Label(f, textvariable=self.notes_var, style="Muted.TLabel", wraplength=300, justify="left").grid(row=21, column=0, sticky="w", pady=(6, 0))

    # ---------- device ----------
    def _device_labels(self) -> list[str]:
        labels = []
        for d in self.devices:
            labels.append(f"{d['index']:>3}  {d['name']}  ({d['hostapi']}, {int(round(d['default_samplerate']))} Hz)")
        return labels

    def _device_label_for_index(self, idx: int | None) -> str:
        if idx is None:
            return ""
        for label in self._device_labels():
            if label.startswith(f"{idx:>3} "):
                return label
        return ""

    def _select_default_device_label(self) -> None:
        idx = self.settings.get("audio", {}).get("device")
        if idx is None:
            idx = default_output_index()
        for label in self._device_labels():
            if label.startswith(f"{idx:>3} "):
                self.device_var.set(label)
                return
        if self.device_combo["values"]:
            self.device_var.set(self.device_combo["values"][0])

    def _apply_device_from_combo(self) -> None:
        label = self.device_var.get()
        try:
            idx = int(label.split()[0])
        except Exception:
            return
        was_playing = self.ctl.engine.snapshot()["playing"]
        self.ctl.engine.close()
        self.settings["audio"]["device"] = idx
        save_settings(self.settings)
        self.ctl.engine = Engine(device_index=idx)
        self.ctl._preparing_for = None  # noqa: SLF001
        self.ctl.close_preview_engine()
        self.ctl.close_cue_engine()
        self.status(self.status_var.get() + f"  |  Output: {label.split('  ', 1)[-1]} @ {self.ctl.engine.sr} Hz")
        if was_playing:
            self.ctl.play_next_manual()

    # ---------- settings dialog ----------
    def _open_settings(self) -> None:
        win = tk.Toplevel(self.root)
        win.title("RadioDJ + AI settings")
        win.configure(bg=BG)
        win.geometry("560x760")
        win.minsize(540, 520)
        win.transient(self.root)
        win.grab_set()
        body = ttk.Frame(win)
        canvas = tk.Canvas(body, bg=BG, highlightthickness=0)
        vbar = ttk.Scrollbar(body, orient="vertical", command=canvas.yview)
        canvas.configure(yscrollcommand=vbar.set)
        vbar.pack(side="right", fill="y")
        canvas.pack(side="left", fill="both", expand=True)
        page = ttk.Frame(canvas)
        page_id = canvas.create_window((0, 0), window=page, anchor="nw")
        page.bind("<Configure>", lambda e: canvas.configure(scrollregion=canvas.bbox("all")))
        canvas.bind("<Configure>", lambda e: canvas.itemconfigure(page_id, width=e.width))

        def _wheel(e):
            canvas.yview_scroll(-int(e.delta / 120), "units")
        canvas.bind("<Enter>", lambda e: canvas.bind_all("<MouseWheel>", _wheel))
        canvas.bind("<Leave>", lambda e: canvas.unbind_all("<MouseWheel>"))
        r = self.settings["radiodj"]
        a = self.settings["ai"]
        vars_: dict[str, tk.StringVar] = {}

        def field(parent, label: str, key: str, value: str, show: str | None = None) -> None:
            ttk.Label(parent, text=label, foreground=MUTED).pack(anchor="w", pady=(8, 2))
            v = tk.StringVar(value=value)
            vars_[key] = v
            e = ttk.Entry(parent, textvariable=v, show=show or "")
            e.pack(fill="x")

        ttk.Label(page, text="RadioDJ database (read-only login)", foreground=ACCENT,
                  font=("Segoe UI Semibold", 11)).pack(anchor="w", padx=16, pady=(14, 0))
        ttk.Label(page, text="The mixer only reads. Use a MariaDB/MySQL user with SELECT rights on the RadioDJ database.",
                  foreground=MUTED, wraplength=480).pack(anchor="w", padx=16)
        field(page, "Host", "host", r.get("host", "127.0.0.1"))
        field(page, "Port", "port", str(r.get("port", 3306)))
        field(page, "Database name", "database", r.get("database", ""))
        field(page, "Read-only user", "user", r.get("user", ""))
        field(page, "Password", "password", r.get("password", ""), show="•")
        field(page, "Full sync interval (seconds)", "poll", str(r.get("poll_seconds", 60)))
        field(page, "Realtime check interval (seconds)", "realtime", str(r.get("realtime_seconds", 5)))
        ttk.Label(page, text="Realtime checks read only new or changed songs. Full sync removes deleted songs and fixes category changes.",
                  foreground=MUTED, wraplength=480, justify="left").pack(anchor="w", padx=16, pady=(4, 0))
        sync_opts = ttk.Frame(page)
        sync_opts.pack(fill="x", padx=16, pady=(8, 0))
        auto_sync_var = tk.BooleanVar(value=bool(r.get("auto_sync", True)))
        ttk.Checkbutton(sync_opts, text="Auto sync in background", variable=auto_sync_var).pack(side="left")
        sync_start_var = tk.BooleanVar(value=bool(r.get("sync_on_start", True)))
        ttk.Checkbutton(sync_opts, text="Sync on start", variable=sync_start_var).pack(side="left", padx=(12, 0))
        ttk.Label(page, text="RadioDJ categories to import", foreground=ACCENT,
                  font=("Segoe UI Semibold", 11)).pack(anchor="w", padx=16, pady=(12, 0))
        ttk.Label(page, text="Tick the categories to import. Leave all unticked to import every category. "
                             "Save & sync to apply.",
                  foreground=MUTED, wraplength=480, justify="left").pack(anchor="w", padx=16)
        selected_cats = {str(c).strip() for c in (r.get("categories") or []) if str(c).strip()}
        cat_options = self._sync_category_options(selected_cats)
        cat_vars: dict[str, tk.BooleanVar] = {}
        if cat_options:
            cats_frame = ttk.Frame(page)
            cats_frame.pack(fill="x", padx=16, pady=(4, 0))
            for i, name in enumerate(cat_options):
                v = tk.BooleanVar(value=name in selected_cats)
                cat_vars[name] = v
                ttk.Checkbutton(cats_frame, text=name, variable=v).grid(
                    row=i // 2, column=i % 2, sticky="w", padx=(0 if i % 2 == 0 else 14, 0), pady=1)
        else:
            ttk.Label(page, text="No categories known yet. Save & sync once to load the RadioDJ category list.",
                      foreground=MUTED, wraplength=480, justify="left").pack(anchor="w", padx=16, pady=(4, 0))
        ttk.Label(page, text="Audio outputs", foreground=ACCENT,
                  font=("Segoe UI Semibold", 11)).pack(anchor="w", padx=16, pady=(12, 0))
        ttk.Label(page, text="Main mix goes to the broadcast output. Cue / preview sends voice previews "
                             "to a second device, such as headphones.",
                  foreground=MUTED, wraplength=480, justify="left").pack(anchor="w", padx=16)
        dev_labels = self._device_labels()
        main_dev_idx = self.settings.get("audio", {}).get("device")
        if main_dev_idx is None:
            try:
                main_dev_idx = default_output_index()
            except Exception:
                main_dev_idx = None
        main_dev_var = tk.StringVar(value=self._device_label_for_index(main_dev_idx) or
                                   (dev_labels[0] if dev_labels else ""))
        ttk.Label(page, text="Main mix output", foreground=MUTED).pack(anchor="w", pady=(8, 2))
        ttk.Combobox(page, textvariable=main_dev_var, values=dev_labels, state="readonly").pack(fill="x")
        cue_idx = self.settings.get("audio", {}).get("preview_device")
        cue_options = ["Same as main mix"] + dev_labels
        cue_label = "Same as main mix" if cue_idx is None else (self._device_label_for_index(cue_idx) or "Same as main mix")
        cue_dev_var = tk.StringVar(value=cue_label)
        ttk.Label(page, text="Cue / preview output", foreground=MUTED).pack(anchor="w", pady=(8, 2))
        ttk.Combobox(page, textvariable=cue_dev_var, values=cue_options, state="readonly").pack(fill="x")
        ttk.Label(page, text="Streaming / Omnia now-playing text file", foreground=ACCENT,
                  font=("Segoe UI Semibold", 11)).pack(anchor="w", padx=16, pady=(12, 0))
        ttk.Label(page, text="Writes artist - title in UTF-8 with no newline when each song starts. "
                             "Relative paths are inside the app folder. Default: data/nowplaying.txt",
                  foreground=MUTED, wraplength=480, justify="left").pack(anchor="w", padx=16)
        field(page, "Now-playing text file path", "nowplaying_file",
              str(self.settings.get("streaming", {}).get("nowplaying_file") or "data/nowplaying.txt"))
        ttk.Label(page, text="Play history limits (minutes; 0 = off)", foreground=ACCENT,
                  font=("Segoe UI Semibold", 11)).pack(anchor="w", padx=16, pady=(12, 0))
        lim = ttk.Frame(page)
        lim.pack(fill="x", padx=16, pady=(4, 0))
        mix = self.settings["mixing"]
        for i, (lab, key, default) in enumerate((("Avoid same track", "repeat_minutes", 60),
                                                 ("Avoid artist", "artist_repeat_minutes", 30),
                                                 ("Avoid same title", "title_repeat_minutes", 120))):
            lim.columnconfigure(i, weight=1)
            col = ttk.Frame(lim)
            col.grid(row=0, column=i, sticky="ew", padx=(0 if i == 0 else 8, 0))
            ttk.Label(col, text=lab, foreground=MUTED).pack(anchor="w")
            v = tk.StringVar(value=str(mix.get(key, default)))
            vars_[key] = v
            ttk.Entry(col, textvariable=v, width=6).pack(fill="x")
        ttk.Label(page, text="AI line writer (optional local Ollama; templates are used if empty or off)",
                  foreground=ACCENT, font=("Segoe UI Semibold", 11)).pack(anchor="w", padx=16, pady=(14, 0))
        field(page, "Ollama URL", "ollama_url", a.get("ollama_url", ""))
        field(page, "Ollama model (empty = built-in punny templates)", "ollama_model", a.get("ollama_model", ""))

        st = tts_status()
        ttk.Label(page, text="DJ voice (offline neural TTS; Windows SAPI is not used)",
                  foreground=ACCENT, font=("Segoe UI Semibold", 11)).pack(anchor="w", padx=16, pady=(12, 0))
        ttk.Label(page, text=f"Kokoro model: {'installed' if st['kokoro_ready'] else 'MISSING'}  |  "
                            f"Piper voices: {', '.join(st['piper_voices']) or 'none'}",
                  foreground=MUTED, wraplength=480).pack(anchor="w", padx=16)
        ai_voice_enabled_var = tk.BooleanVar(value=bool(a.get("voice_enabled", True)))
        ttk.Checkbutton(page, text="Enable AI DJ voice lines (off = keep music transitions, no spoken DJ)",
                        variable=ai_voice_enabled_var).pack(anchor="w", pady=(8, 0))
        cur_vm = str(a.get("voice_mode", "always") or "always").lower()
        if cur_vm not in VOICE_MODE_LABELS:
            cur_vm = "always"
        voice_mode_var = tk.StringVar(value=VOICE_MODE_LABELS[cur_vm])
        ttk.Label(page, text="When the DJ voice plays (song to song only; never at a station ID or pre-ID clip)",
                  foreground=MUTED, wraplength=480, justify="left").pack(anchor="w", pady=(8, 2))
        ttk.Combobox(page, textvariable=voice_mode_var, state="readonly",
                     values=list(VOICE_MODE_LABELS.values())).pack(fill="x")
        try:
            v_chance0 = max(0, min(100, int(round(float(a.get("voice_chance", 50))))))
        except (TypeError, ValueError):
            v_chance0 = 50
        try:
            v_every0 = max(1, min(50, int(float(a.get("voice_every", 3)))))
        except (TypeError, ValueError):
            v_every0 = 3
        vm_row = ttk.Frame(page)
        vm_row.pack(anchor="w", fill="x", pady=(4, 0))
        ttk.Label(vm_row, text="Chance per song", foreground=MUTED).pack(side="left")
        voice_chance_var = tk.StringVar(value=str(v_chance0))
        ttk.Spinbox(vm_row, from_=0, to=100, increment=5, textvariable=voice_chance_var, width=5).pack(side="left", padx=(8, 4))
        ttk.Label(vm_row, text="%", foreground=MUTED).pack(side="left")
        ttk.Label(vm_row, text="      Every", foreground=MUTED).pack(side="left")
        voice_every_var = tk.StringVar(value=str(v_every0))
        ttk.Spinbox(vm_row, from_=1, to=50, increment=1, textvariable=voice_every_var, width=5).pack(side="left", padx=(8, 4))
        ttk.Label(vm_row, text="songs", foreground=MUTED).pack(side="left")
        ttk.Label(page, text="By chance: each song transition gets a DJ voice with this percent chance. "
                             "Every X songs: one DJ voice line per X songs. "
                             "At a station ID or pre-ID clip, the voice never plays and the ID stays clean.",
                  foreground=MUTED, wraplength=480, justify="left").pack(anchor="w", pady=(2, 0))
        engine_var = tk.StringVar(value=ENGINE_LABELS.get(str(a.get("engine", "mix")).lower(), ENGINE_LABELS["mix"]))
        ttk.Label(page, text="TTS engine", foreground=MUTED).pack(anchor="w", pady=(8, 2))
        ttk.Combobox(page, textvariable=engine_var, state="readonly",
                     values=[ENGINE_LABELS["mix"], ENGINE_LABELS["kokoro"], ENGINE_LABELS["piper"]]).pack(fill="x")
        ttk.Label(page, text="Mix picks Kokoro or Piper at random for each DJ line, and a random installed voice for that engine. "
                             "In Kokoro-only or Piper-only mode, tick the box below to pick a random voice of that engine.",
                  foreground=MUTED, wraplength=480, justify="left").pack(anchor="w", pady=(4, 0))
        random_voice_var = tk.BooleanVar(value=bool(a.get("random_voice", False)))
        ttk.Checkbutton(page, text="Random voice each DJ line (Kokoro-only or Piper-only mode: random voice of that engine)",
                        variable=random_voice_var).pack(anchor="w", pady=(6, 0))
        ttk.Label(page, text="When random voice is on, the two voice boxes below are only used for Preview and for preloading.",
                  foreground=MUTED, wraplength=480, justify="left").pack(anchor="w", pady=(2, 0))
        kokoro_var = tk.StringVar(value=a.get("voice_name", "af_heart"))
        ttk.Label(page, text="Kokoro voice (best quality)",
                  foreground=MUTED).pack(anchor="w", pady=(8, 2))
        krow = ttk.Frame(page)
        krow.pack(fill="x")
        ttk.Combobox(krow, textvariable=kokoro_var, values=KOKORO_VOICES_LIST).pack(side="left", fill="x", expand=True)
        ttk.Button(krow, text="Preview", command=lambda: preview_voice("kokoro")).pack(side="left", padx=(6, 0))
        piper_voices = list_piper_voices() or [a.get("piper_voice", "en_US-lessac-high")]
        piper_var = tk.StringVar(value=a.get("piper_voice", "en_US-lessac-high"))
        ttk.Label(page, text="Piper voice (fast, light)", foreground=MUTED).pack(anchor="w", pady=(8, 2))
        prow = ttk.Frame(page)
        prow.pack(fill="x")
        ttk.Combobox(prow, textvariable=piper_var, values=piper_voices).pack(side="left", fill="x", expand=True)
        ttk.Button(prow, text="Preview", command=lambda: preview_voice("piper")).pack(side="left", padx=(6, 0))
        ttk.Label(page, text="Preview plays a short sample through the chosen output device. "
                             "Pick a voice in the box, then press its Preview button.",
                  foreground=MUTED, wraplength=480, justify="left").pack(anchor="w", pady=(4, 0))
        ttk.Label(page, text="Random voice picks from these (Ctrl/Shift click for more than one; "
                             "none selected = all voices of that engine). Used when random voice is on and in Mix mode.",
                  foreground=MUTED, wraplength=480, justify="left").pack(anchor="w", pady=(8, 0))
        ttk.Label(page, text="Kokoro voices for random pick", foreground=MUTED).pack(anchor="w", pady=(4, 0))
        rv_kokoro_frame, rv_kokoro_lb = _make_dark_listbox(page, 4)
        rv_kokoro_frame.pack(fill="x", pady=(2, 4))
        _fill_listbox(rv_kokoro_lb, KOKORO_VOICES_LIST, a.get("random_voices_kokoro"))
        ttk.Label(page, text="Piper voices for random pick", foreground=MUTED).pack(anchor="w")
        rv_piper_frame, rv_piper_lb = _make_dark_listbox(page, 4)
        rv_piper_frame.pack(fill="x", pady=(2, 4))
        _fill_listbox(rv_piper_lb, piper_voices, a.get("random_voices_piper"))
        speed_var = tk.StringVar(value=str(a.get("speed", 1.0)))
        ttk.Label(page, text="Speech speed (0.8 slow .. 1.3 fast)", foreground=MUTED).pack(anchor="w", pady=(8, 2))
        ttk.Entry(page, textvariable=speed_var).pack(fill="x")
        try:
            duck_pct = max(0.0, min(95.0, float(a.get("duck", 0.9)) * 100.0))
        except (TypeError, ValueError):
            duck_pct = 90.0
        duck_var = tk.StringVar(value=f"{duck_pct:g}")
        ttk.Label(page, text="Music duck during DJ voice (%) (0..95; 90 = music at 10%)",
                  foreground=MUTED).pack(anchor="w", pady=(8, 2))
        ttk.Entry(page, textvariable=duck_var).pack(fill="x")
        try:
            voice_gain_pct0 = max(50.0, min(250.0, float(a.get("voice_gain", 140))))
        except (TypeError, ValueError):
            voice_gain_pct0 = 140.0
        voice_gain_var = tk.StringVar(value=f"{voice_gain_pct0:g}")
        ttk.Label(page, text="DJ voice level (%) (100 = old level, 140 = louder)",
                  foreground=MUTED).pack(anchor="w", pady=(8, 2))
        ttk.Spinbox(page, from_=50, to=250, increment=5, textvariable=voice_gain_var).pack(fill="x")
        current_vs = str(a.get("voice_start", "start") or "start").lower()
        if current_vs not in VOICE_START_LABELS:
            current_vs = "start"
        voice_start_var = tk.StringVar(value=VOICE_START_LABELS[current_vs])
        ttk.Label(page, text="DJ voice start timing", foreground=MUTED).pack(anchor="w", pady=(8, 2))
        ttk.Combobox(page, textvariable=voice_start_var, state="readonly",
                     values=list(VOICE_START_LABELS.values())).pack(fill="x")
        mx = self.settings.get("mixing", {})
        cur_pre = str(mx.get("pre_fx", "off") or "off").lower()
        if cur_pre not in PRE_FX_LABELS:
            cur_pre = "off"
        pre_fx_var = tk.StringVar(value=PRE_FX_LABELS[cur_pre])
        ttk.Label(page, text="Effect before the mix", foreground=MUTED).pack(anchor="w", pady=(8, 2))
        ttk.Combobox(page, textvariable=pre_fx_var, state="readonly",
                     values=list(PRE_FX_LABELS.values())).pack(fill="x")
        cur_post = str(mx.get("post_fx", "off") or "off").lower()
        if cur_post not in POST_FX_LABELS:
            cur_post = "off"
        post_fx_var = tk.StringVar(value=POST_FX_LABELS[cur_post])
        ttk.Label(page, text="Effect after the DJ voice", foreground=MUTED).pack(anchor="w", pady=(8, 2))
        ttk.Combobox(page, textvariable=post_fx_var, state="readonly",
                     values=list(POST_FX_LABELS.values())).pack(fill="x")
        random_fx_var = tk.BooleanVar(value=bool(mx.get("random_effects", True)))
        ttk.Checkbutton(page, text="Randomize effects per transition (some on, some off)",
                        variable=random_fx_var).pack(anchor="w", pady=(10, 0))
        ttk.Label(page, text="When on, each transition randomly gets no effects, beat effects only, "
                             "a riser, an echo tail, or both. The fixed before/after choices above are "
                             "used when this is off.",
                  foreground=MUTED, wraplength=480, justify="left").pack(anchor="w", pady=(2, 0))
        dyn_fade_var = tk.BooleanVar(value=bool(mx.get("dynamic_fades", True)))
        ttk.Checkbutton(page, text="Dynamic music fades before and after transitions",
                        variable=dyn_fade_var).pack(anchor="w", pady=(10, 0))
        ttk.Label(page, text="Fade time follows the tempo and transition length (0.8 to 3.0 seconds). "
                             "The old song fades down before the mix; the new song fades up after the transition.",
                  foreground=MUTED, wraplength=480, justify="left").pack(anchor="w", pady=(2, 0))
        ttk.Label(page, text="Effect tuning: 0% = off, 100% = normal, up to 200% = stronger",
                  foreground=MUTED, wraplength=480, justify="left").pack(anchor="w", pady=(8, 0))
        tune = ttk.Frame(page)
        tune.pack(fill="x", pady=(2, 0))
        tune.columnconfigure(0, weight=1)
        tune_rows = (
            ("Random effects on chance", "random_effects_chance", 70, 0, 100),
            ("Riser strength", "riser_strength", 100, 0, 200),
            ("Echo tail strength", "echo_strength", 100, 0, 200),
            ("Dynamic fade strength", "fade_strength", 100, 0, 200),
        )
        for row, (lab, key, default, lo, hi) in enumerate(tune_rows):
            ttk.Label(tune, text=lab, foreground=MUTED).grid(row=row, column=0, sticky="w", pady=2)
            try:
                val = max(lo, min(hi, float(mix.get(key, default))))
            except (TypeError, ValueError):
                val = float(default)
            v = tk.StringVar(value=f"{val:g}")
            vars_[key] = v
            ttk.Spinbox(tune, from_=lo, to=hi, increment=5, textvariable=v, width=6).grid(
                row=row, column=1, sticky="e", padx=(10, 2), pady=2)
            ttk.Label(tune, text="%", foreground=MUTED).grid(row=row, column=2, sticky="w", pady=2)
        tree = self.ctl.library.category_tree()
        all_cats = list(tree.keys())
        all_subs = sorted({s for subs in tree.values() for s in subs})
        ttk.Label(page, text="Queue fill selection", foreground=ACCENT,
                  font=("Segoe UI Semibold", 11)).pack(anchor="w", padx=16, pady=(12, 0))
        ttk.Label(page, text="Used by Fill queue now and auto fill. Ctrl/Shift click to pick more than one. "
                             "Leave empty to use all categories and all subcategories.",
                  foreground=MUTED, wraplength=480, justify="left").pack(anchor="w", padx=16, pady=(2, 4))
        ttk.Label(page, text="Categories for fill queue", foreground=MUTED).pack(anchor="w", padx=16)
        fill_cat_frame, fill_cat_lb = _make_dark_listbox(page, 5)
        fill_cat_frame.pack(fill="x", padx=16, pady=(2, 4))
        _fill_listbox(fill_cat_lb, all_cats, mx.get("queue_categories"))
        fill_sub_label = ttk.Label(page, text="Subcategories for fill queue (Ctrl/Shift click for more than one)",
                                   foreground=MUTED, wraplength=480, justify="left")
        fill_sub_label.pack(anchor="w", padx=16)
        fill_sub_frame, fill_sub_lb = _make_dark_listbox(page, 5)
        fill_sub_frame.pack(fill="x", padx=16, pady=(2, 4))
        _fill_listbox(fill_sub_lb, all_subs, mx.get("queue_subcategories"))

        def refresh_fill_subs(_event=None) -> None:
            """Show only the subcategories of the one selected category, or all for 0 or 2+ categories."""
            picked_cats = _listbox_selection(fill_cat_lb)
            if len(picked_cats) == 1:
                fill_sub_label.configure(
                    text=f"Subcategories in {picked_cats[0]} (Ctrl/Shift click for more than one; none selected = all in this category)")
            else:
                fill_sub_label.configure(text="Subcategories for fill queue (Ctrl/Shift click for more than one; none selected = all)")
            keep = _listbox_selection(fill_sub_lb)
            _fill_listbox(fill_sub_lb, _subs_for_cats(tree, all_subs, picked_cats), keep)

        fill_cat_lb.bind("<<ListboxSelect>>", refresh_fill_subs)
        refresh_fill_subs()
        ids_cfg = self.settings.get("station_ids") or {}
        ttk.Label(page, text="Station IDs / liners / sweepers", foreground=ACCENT,
                  font=("Segoe UI Semibold", 11)).pack(anchor="w", padx=16, pady=(12, 0))
        id_enabled_var = tk.BooleanVar(value=bool(ids_cfg.get("enabled", False)))
        ttk.Checkbutton(page, text="Insert station IDs / liners / sweepers into the queue",
                        variable=id_enabled_var).pack(anchor="w", padx=16, pady=(4, 0))
        id_row = ttk.Frame(page)
        id_row.pack(anchor="w", fill="x", padx=16, pady=(4, 0))
        ttk.Label(id_row, text="Insert one after every", foreground=MUTED).pack(side="left")
        try:
            every0 = max(1, min(100, int(ids_cfg.get("every", 3))))
        except (TypeError, ValueError):
            every0 = 3
        id_every_var = tk.StringVar(value=str(every0))
        ttk.Spinbox(id_row, from_=1, to=100, increment=1, textvariable=id_every_var, width=5).pack(side="left", padx=(8, 4))
        ttk.Label(id_row, text="songs", foreground=MUTED).pack(side="left")
        ttk.Label(page, text="Categories that hold IDs / liners / sweepers (Ctrl/Shift click for more than one)", foreground=MUTED).pack(anchor="w", padx=16, pady=(6, 0))
        id_cat_frame, id_cat_lb = _make_dark_listbox(page, 5)
        id_cat_frame.pack(fill="x", padx=16, pady=(2, 4))
        _fill_listbox(id_cat_lb, all_cats, ids_cfg.get("categories"))
        id_sub_label = ttk.Label(page, text="Subcategories that hold IDs / liners / sweepers (Ctrl/Shift click for more than one)",
                                 foreground=MUTED, wraplength=480, justify="left")
        id_sub_label.pack(anchor="w", padx=16)
        id_sub_frame, id_sub_lb = _make_dark_listbox(page, 5)
        id_sub_frame.pack(fill="x", padx=16, pady=(2, 4))
        _fill_listbox(id_sub_lb, all_subs, ids_cfg.get("subcategories"))
        id_pre_label = ttk.Label(page, text="Pre-ID subcategories: at random, one can play right before a station ID (optional; Ctrl/Shift click for more)", foreground=MUTED, wraplength=480, justify="left")
        id_pre_label.pack(anchor="w", padx=16, pady=(4, 0))
        id_pre_frame, id_pre_lb = _make_dark_listbox(page, 4)
        id_pre_frame.pack(fill="x", padx=16, pady=(2, 4))
        _fill_listbox(id_pre_lb, all_subs, ids_cfg.get("pre_subcategories"))

        def refresh_id_subs(_event=None) -> None:
            """Show only the subcategories of the one selected ID category, or all for 0 or 2+ categories."""
            picked_cats = _listbox_selection(id_cat_lb)
            if len(picked_cats) == 1:
                values = _subs_for_cats(tree, all_subs, picked_cats)
                note = f"in {picked_cats[0]} (none selected = all in this category)"
                id_sub_label.configure(
                    text=f"Subcategories that hold IDs / liners / sweepers {note}; Ctrl/Shift click for more")
                id_pre_label.configure(
                    text=f"Pre-ID subcategories {note}: at random, one can play right before a station ID (optional; Ctrl/Shift click for more)")
            else:
                values = all_subs
                id_sub_label.configure(
                    text="Subcategories that hold IDs / liners / sweepers (Ctrl/Shift click for more than one)")
                id_pre_label.configure(
                    text="Pre-ID subcategories: at random, one can play right before a station ID (optional; Ctrl/Shift click for more)")
            keep_ids = _listbox_selection(id_sub_lb)
            _fill_listbox(id_sub_lb, values, keep_ids)
            keep_pre = _listbox_selection(id_pre_lb)
            _fill_listbox(id_pre_lb, values, keep_pre)

        id_cat_lb.bind("<<ListboxSelect>>", refresh_id_subs)
        refresh_id_subs()
        pre_row = ttk.Frame(page, style="TFrame")
        pre_row.pack(anchor="w", fill="x", padx=16, pady=(0, 2))
        ttk.Label(pre_row, text="Pair a pre-ID clip with a station ID", foreground=MUTED).pack(side="left")
        try:
            pre_chance0 = max(0, min(100, int(round(float(ids_cfg.get("pre_chance", 50))))))
        except (TypeError, ValueError):
            pre_chance0 = 50
        id_pre_chance_var = tk.StringVar(value=str(pre_chance0))
        ttk.Spinbox(pre_row, from_=0, to=100, increment=5, textvariable=id_pre_chance_var, width=5).pack(side="left", padx=(8, 4))
        ttk.Label(pre_row, text="% of the time", foreground=MUTED).pack(side="left")
        ttk.Label(page, text="IDs play clean (no DJ voice over them) and repeat the pattern every X songs. "
                             "Each station ID plays either with a pre-ID clip before it or alone, picked at random. "
                             "Tracks in the pre-ID list never play alone and are never used as the ID itself.",
                  foreground=MUTED, wraplength=480, justify="left").pack(anchor="w", padx=16, pady=(0, 4))
        ttk.Label(page, text="Windows startup", foreground=ACCENT,
                  font=("Segoe UI Semibold", 11)).pack(anchor="w", padx=16, pady=(12, 0))
        autostart_var = tk.BooleanVar(value=bool(autostart_enabled()))
        ttk.Checkbutton(page, text="Start impnlee RadioAI Mixer when I sign in to Windows",
                        variable=autostart_var).pack(anchor="w", padx=16, pady=(4, 0))
        ttk.Label(page, text=f"Startup command: {startup_command()}",
                  foreground=MUTED, wraplength=480, justify="left").pack(anchor="w", padx=16, pady=(2, 0))
        ttk.Label(page, text="Updates", foreground=ACCENT,
                  font=("Segoe UI Semibold", 11)).pack(anchor="w", padx=16, pady=(12, 0))
        auto_update_var = tk.BooleanVar(value=bool(self.settings.get("updates", {}).get("auto_check", True)))
        ttk.Checkbutton(page, text="Check GitHub for app, Kokoro and Piper updates when the app starts",
                        variable=auto_update_var).pack(anchor="w", padx=16, pady=(4, 0))
        ttk.Label(page, text=f"Version {__version__}. The installer updates the app in its current folder.",
                  foreground=MUTED, wraplength=480, justify="left").pack(anchor="w", padx=16, pady=(2, 0))

        status = tk.StringVar(value="")
        ttk.Label(win, textvariable=status, foreground=ACCENT_2, wraplength=480).pack(side="bottom", anchor="w", padx=16, pady=(4, 0))

        dialog_state = {"seq": 0, "closed": False}

        def set_preview_status(text: str) -> None:
            try:
                if win.winfo_exists():
                    status.set(text)
            except Exception:
                pass
        self._preview_status = set_preview_status

        def on_destroy(e) -> None:
            if e.widget is win:
                dialog_state["closed"] = True
                dialog_state["seq"] += 1
                if self._preview_status is set_preview_status:
                    self._preview_status = None
        win.bind("<Destroy>", on_destroy)

        def preview_voice(engine_name: str) -> None:
            if dialog_state["closed"]:
                return
            st_now = tts_status()
            if engine_name == "kokoro":
                label = "Kokoro"
                voice = kokoro_var.get().strip() or "af_heart"
                if not st_now["kokoro_ready"]:
                    set_preview_status("Kokoro model files are missing. Check data/tts/kokoro.")
                    return
                if voice not in KOKORO_VOICES_LIST:
                    voice = KOKORO_VOICES_LIST[0]
            else:
                label = "Piper"
                voices = st_now["piper_voices"]
                if not voices:
                    set_preview_status("No Piper voices found. Check data/tts/piper.")
                    return
                voice = piper_var.get().strip()
                if voice not in voices:
                    voice = voices[0]
            try:
                speed = max(0.7, min(1.5, float(speed_var.get() or 1.0)))
            except ValueError:
                speed = 1.0
            dialog_state["seq"] += 1
            seq = dialog_state["seq"]
            cue_choice = cue_dev_var.get()
            try:
                dialog_cue_device = None if cue_choice == "Same as main mix" else int(cue_choice.split()[0])
            except Exception:
                dialog_cue_device = None
            set_preview_status(f"Making {label} preview: {voice}...")

            def job() -> None:
                preview_dir = Path(tempfile.gettempdir()) / "radioai_voice_preview"
                out = preview_dir / f"preview_{engine_name}_{seq}.wav"
                try:
                    preview_dir.mkdir(parents=True, exist_ok=True)
                    ok = synthesize("This is X FM Naga. Here is how this voice sounds on air.",
                                    out, engine_name, voice, speed)
                    if dialog_state["closed"] or seq != dialog_state["seq"]:
                        out.unlink(missing_ok=True)
                        return
                    if not ok or not out.exists():
                        self.ui_events.put(("preview_status", f"Could not make the {label} preview: {voice}."))
                        return
                    started = self.ctl.play_preview_voice(str(out), dialog_cue_device)
                    if started:
                        self.ui_events.put(("preview_status", f"Playing {label} preview: {voice}."))
                    else:
                        self.ui_events.put(("preview_status", "Could not open the audio output for the preview."))

                    def cleanup() -> None:
                        out.unlink(missing_ok=True)
                    timer = threading.Timer(20.0, cleanup)
                    timer.daemon = True
                    timer.start()
                except Exception as exc:
                    out.unlink(missing_ok=True)
                    self.ui_events.put(("preview_status", f"Preview failed: {exc}"))

            threading.Thread(target=job, name="voice-preview", daemon=True).start()

        label_to_engine = {v: k for k, v in ENGINE_LABELS.items()}
        voice_label_to_key = {v: k for k, v in VOICE_START_LABELS.items()}
        voice_mode_label_to_key = {v: k for k, v in VOICE_MODE_LABELS.items()}
        pre_label_to_key = {v: k for k, v in PRE_FX_LABELS.items()}
        post_label_to_key = {v: k for k, v in POST_FX_LABELS.items()}

        def collect() -> dict:
            try:
                speed = max(0.7, min(1.5, float(speed_var.get() or 1.0)))
            except ValueError:
                speed = 1.0
            try:
                duck = max(0.0, min(95.0, float(duck_var.get() or 90.0))) / 100.0
            except ValueError:
                duck = 0.9
            try:
                voice_gain_pct = max(50.0, min(250.0, float(voice_gain_var.get() or 140.0)))
            except ValueError:
                voice_gain_pct = 140.0
            def percent(key: str, default: float, lo: float, hi: float) -> float:
                try:
                    return max(lo, min(hi, float(vars_[key].get() or default)))
                except ValueError:
                    return default
            try:
                poll = max(15, int(float(vars_["poll"].get() or 60)))
            except ValueError:
                poll = 60
            try:
                realtime = max(2, int(float(vars_["realtime"].get() or 5)))
            except ValueError:
                realtime = 5
            try:
                port = int(float(vars_["port"].get() or 3306))
            except ValueError:
                port = 3306
            def minutes(key: str, default: int) -> int:
                try:
                    return max(0, int(float(vars_[key].get() or default)))
                except ValueError:
                    return default
            def device_index(label: str) -> int | None:
                try:
                    return int(label.split()[0])
                except Exception:
                    return None
            try:
                id_every = max(1, min(100, int(float(id_every_var.get() or every0))))
            except (TypeError, ValueError):
                id_every = every0
            new = load_settings()
            new.setdefault("mixing", {})["queue_categories"] = _listbox_selection(fill_cat_lb)
            new["mixing"]["queue_subcategories"] = _listbox_selection(fill_sub_lb)
            try:
                id_pre_chance = max(0, min(100, int(round(float(id_pre_chance_var.get() or pre_chance0)))))
            except (TypeError, ValueError):
                id_pre_chance = pre_chance0
            new["station_ids"] = {"enabled": bool(id_enabled_var.get()), "every": id_every,
                                  "categories": _listbox_selection(id_cat_lb),
                                  "subcategories": _listbox_selection(id_sub_lb),
                                  "pre_subcategories": _listbox_selection(id_pre_lb),
                                  "pre_chance": id_pre_chance}
            new.setdefault("streaming", {})["nowplaying_file"] = (
                vars_["nowplaying_file"].get().strip() or "data/nowplaying.txt")
            new.setdefault("audio", {})
            new["audio"]["device"] = device_index(main_dev_var.get())
            cue_choice = cue_dev_var.get()
            new["audio"]["preview_device"] = None if cue_choice == "Same as main mix" else device_index(cue_choice)
            new["mixing"].update({"repeat_minutes": minutes("repeat_minutes", 60),
                                  "artist_repeat_minutes": minutes("artist_repeat_minutes", 30),
                                  "title_repeat_minutes": minutes("title_repeat_minutes", 120),
                                  "pre_fx": pre_label_to_key.get(pre_fx_var.get(), "off"),
                                  "post_fx": post_label_to_key.get(post_fx_var.get(), "off"),
                                  "random_effects": bool(random_fx_var.get()),
                                  "random_effects_chance": int(round(percent("random_effects_chance", 70, 0, 100))),
                                  "riser_strength": percent("riser_strength", 100, 0, 200),
                                  "echo_strength": percent("echo_strength", 100, 0, 200),
                                  "fade_strength": percent("fade_strength", 100, 0, 200),
                                  "dynamic_fades": bool(dyn_fade_var.get())})
            new["start_with_windows"] = bool(autostart_var.get())
            new.setdefault("updates", {})["auto_check"] = bool(auto_update_var.get())
            new["radiodj"].update({"host": vars_["host"].get().strip(),
                                   "port": port,
                                   "database": vars_["database"].get().strip(),
                                   "user": vars_["user"].get().strip(),
                                   "password": vars_["password"].get(),
                                   "poll_seconds": poll,
                                   "realtime_seconds": realtime,
                                   "categories": [name for name, v in cat_vars.items() if v.get()],
                                   "auto_sync": bool(auto_sync_var.get()),
                                   "sync_on_start": bool(sync_start_var.get())})
            try:
                v_chance = max(0, min(100, int(round(float(voice_chance_var.get() or v_chance0)))))
            except (TypeError, ValueError):
                v_chance = v_chance0
            try:
                v_every = max(1, min(50, int(float(voice_every_var.get() or v_every0))))
            except (TypeError, ValueError):
                v_every = v_every0
            new["ai"].update({"ollama_url": vars_["ollama_url"].get().strip(), "ollama_model": vars_["ollama_model"].get().strip(),
                              "voice_enabled": bool(ai_voice_enabled_var.get()),
                              "voice_mode": voice_mode_label_to_key.get(voice_mode_var.get(), "always"),
                              "voice_chance": v_chance,
                              "voice_every": v_every,
                              "engine": label_to_engine.get(engine_var.get(), "kokoro"),
                              "voice_name": kokoro_var.get().strip() or "af_heart",
                              "piper_voice": piper_var.get().strip() or "en_US-lessac-high",
                              "random_voice": bool(random_voice_var.get()),
                              "random_voices_kokoro": _listbox_selection(rv_kokoro_lb),
                              "random_voices_piper": _listbox_selection(rv_piper_lb),
                              "speed": speed, "duck": duck, "voice_gain": voice_gain_pct,
                              "voice_start": voice_label_to_key.get(voice_start_var.get(), "start")})
            return new

        def test() -> None:
            cfg = collect()["radiodj"]
            status.set("Testing connection...")
            win.update_idletasks()
            try:
                reader = RadioDJReader(cfg["host"], cfg["port"], cfg["database"], cfg["user"], cfg["password"])
                info = reader.test_connection()
                status.set(f"OK: server {info['server_version']}. Songs table '{info['songs_table']}' "
                           f"({len(info['song_columns'])} columns). Tables: {', '.join(info['tables'][:14])}")
            except Exception as exc:
                status.set(f"Failed: {exc}")

        def save() -> None:
            new = collect()
            old_audio = dict(self.settings.get("audio", {}))
            new_audio = dict(new.get("audio", {}))
            main_changed = old_audio.get("device") != new_audio.get("device")
            cue_changed = old_audio.get("preview_device") != new_audio.get("preview_device")
            was_playing = self.ctl.engine.snapshot().get("playing") if main_changed else False
            try:
                set_autostart(bool(autostart_var.get()))
            except Exception as exc:
                status.set(f"Windows startup setting failed: {exc}")
                return
            save_settings(new)
            self.settings = new
            self.ctl.update_settings(new)
            self.ctl.ai.update_settings(new)
            self.voice_var.set(bool(new.get("ai", {}).get("voice_enabled", True)))
            if main_changed:
                self.ctl.engine.close()
                self.ctl.engine = Engine(device_index=new_audio.get("device"))
                self.ctl._preparing_for = None  # noqa: SLF001
                self.ctl._planned_next_id = None  # noqa: SLF001
                label = self._device_label_for_index(new_audio.get("device"))
                if label:
                    self.device_var.set(label)
                self.status(self.status_var.get() + f"  |  Output: {label.split('  ', 1)[-1] if label else 'default'} @ {self.ctl.engine.sr} Hz")
            if main_changed or cue_changed:
                self.ctl.close_preview_engine()
                self.ctl.close_cue_engine()
            if main_changed and was_playing:
                self.ctl.play_next_manual()
            if not main_changed:
                try:
                    self._replan_next()
                except Exception:
                    pass
            self.ctl.sync_now()
            status.set("Saved. Sync started in the background.")
            self.root.after(900, win.destroy)

        bar = ttk.Frame(win)
        bar.pack(side="bottom", fill="x", padx=16, pady=12)
        ttk.Button(bar, text="Test connection", command=test).pack(side="left")
        ttk.Button(bar, text="Save & sync", style="Accent.TButton", command=save).pack(side="right")
        body.pack(side="top", fill="both", expand=True)

    def _sync_category_options(self, selected: set[str]) -> list[str]:
        """Category names for the settings check boxes: cached RadioDJ list, local cache and current picks."""
        names: set[str] = set(selected)
        try:
            raw = self.ctl.library.get_meta("radiodj_categories")
            if raw:
                names.update(str(x).strip() for x in json.loads(raw) if str(x).strip())
        except Exception:
            pass
        try:
            names.update(self.ctl.library.category_names())
        except Exception:
            pass
        return sorted(names)

    # ---------- handlers ----------
    def _toggle_voice(self) -> None:
        self.settings["ai"]["voice_enabled"] = bool(self.voice_var.get())
        save_settings(self.settings)
        self.ctl.ai.update_settings(self.settings)

    def _apply_mixing_settings(self) -> None:
        label_to_key = {v: k for k, v in STYLE_LABELS.items()}
        self.settings["mixing"]["base_style"] = label_to_key.get(self.style_var.get(), "auto")
        self.settings["mixing"]["base_mood"] = self.mood_var.get()
        self.settings["ai"]["lines_light"] = bool(self.lines_light_var.get())
        save_settings(self.settings)
        self.ctl.ai.update_settings(self.settings)
        self._replan_next()

    def _replan_next(self) -> None:
        with self.ctl._plan_lock:  # noqa: SLF001
            self.ctl._cancel_replan()  # noqa: SLF001
            self.ctl._preparing_for = None  # noqa: SLF001
            self.ctl._planned_next_id = None  # noqa: SLF001
            self.ctl._requested_line_key = None  # noqa: SLF001
            self.ctl._dj_planned_key = None  # noqa: SLF001
            self.ctl._dj_voice_key = None  # noqa: SLF001
            self.ctl.engine.clear_next()
            self.ctl._maybe_prepare_next(force=True)  # noqa: SLF001

    def _apply_queue_size(self, refill: bool = True) -> None:
        try:
            n = max(1, min(200, int(float(self.queue_size_var.get()))))
        except (TypeError, ValueError):
            n = 6
        try:
            old = int(self.settings.get("mixing", {}).get("queue_size", 6))
        except (TypeError, ValueError):
            old = 6
        if self.queue_size_var.get() != str(n):
            self.queue_size_var.set(str(n))
        if n == old:
            return
        self.settings["mixing"]["queue_size"] = n
        save_settings(self.settings)
        if refill:
            self._fill_queue()

    def _on_cat_filter_changed(self, _event=None) -> None:
        self.subcat_filter_var.set("All subcategories")
        self._load_library_view()

    def _fill_queue(self) -> None:
        self.ctl.request_auto_fill()
        with self.ctl.lock:
            n = len(self.ctl.queue)
        self.ticker_var.set(f"Filling queue in the background... {n} songs now (target {self.ctl.queue_target()})")

    def _on_fill_done(self, added: bool) -> None:
        with self.ctl.lock:
            n = len(self.ctl.queue)
            autoplay = self.ctl._autoplay_after_fill and n > 0  # noqa: SLF001
            if not n or autoplay:
                self.ctl._autoplay_after_fill = False  # noqa: SLF001
        if autoplay and not self.ctl.engine.snapshot()["playing"]:
            self.ctl.play_next_manual()
        elif n:
            self.ctl._maybe_prepare_next(fill=False)  # noqa: SLF001
        with self.ctl.lock:
            n = len(self.ctl.queue)
        self.ticker_var.set(f"Queue: {n} songs (auto-fill target {self.ctl.queue_target()})")

    def _play(self) -> None:
        snap = self.ctl.engine.snapshot()
        if snap["playing"] and not snap.get("stopping"):
            return
        self.ctl.play_next_manual()

    def _stop(self) -> None:
        self.ctl.stop()

    def _open_queue_generator(self) -> None:
        win = tk.Toplevel(self.root)
        win.title("Generate queue")
        win.configure(bg=BG)
        win.geometry("600x680")
        win.minsize(540, 480)
        win.transient(self.root)
        win.grab_set()

        state = {"busy": False, "closed": False, "win": win,
                 "status": tk.StringVar(value="Ready. Generation runs in the background."),
                 "buttons": []}
        status_var = state["status"]

        # The button bar is packed before the scrollable body, so it is never cut off.
        bar = ttk.Frame(win, padding=(16, 8, 16, 12))
        bar.pack(side="bottom", fill="x")
        ttk.Label(bar, textvariable=status_var, foreground=ACCENT_2, wraplength=540,
                  justify="left").pack(anchor="w", pady=(0, 8))
        btn_row = ttk.Frame(bar)
        btn_row.pack(fill="x")
        ttk.Button(btn_row, text="Cancel", command=lambda: close_dialog()).pack(side="left")
        add_btn = ttk.Button(btn_row, text="Add to queue", command=lambda: run(False, False))
        add_btn.pack(side="right", padx=(6, 0))
        play_btn = ttk.Button(btn_row, text="Replace queue & play", style="Accent.TButton",
                              command=lambda: run(True, True))
        play_btn.pack(side="right")

        body = ttk.Frame(win)
        body.pack(side="top", fill="both", expand=True)
        canvas = tk.Canvas(body, bg=BG, highlightthickness=0)
        vbar = ttk.Scrollbar(body, orient="vertical", command=canvas.yview)
        canvas.configure(yscrollcommand=vbar.set)
        vbar.pack(side="right", fill="y")
        canvas.pack(side="left", fill="both", expand=True)
        page = ttk.Frame(canvas, padding=16)
        page_id = canvas.create_window((0, 0), window=page, anchor="nw")
        page.bind("<Configure>", lambda e: canvas.configure(scrollregion=canvas.bbox("all")))
        canvas.bind("<Configure>", lambda e: canvas.itemconfigure(page_id, width=e.width))

        def _wheel(e):
            canvas.yview_scroll(-int(e.delta / 120), "units")
        canvas.bind("<Enter>", lambda e: canvas.bind_all("<MouseWheel>", _wheel))
        canvas.bind("<Leave>", lambda e: canvas.unbind_all("<MouseWheel>"))
        ttk.Label(page, text="Generate queue", foreground=ACCENT,
                  font=("Segoe UI Semibold", 13)).pack(anchor="w")
        ttk.Label(page, text="Build a queue from a written prompt, a RadioDJ category, or beat-matched songs. "
                             "You can use the same request words as the Request box.",
                  foreground=MUTED, wraplength=500, justify="left").pack(anchor="w", pady=(2, 10))

        prompt_var = tk.StringVar(value=self.request_var.get().strip())
        ttk.Label(page, text="Written prompt (optional)", foreground=MUTED).pack(anchor="w")
        ttk.Entry(page, textvariable=prompt_var).pack(fill="x", pady=(2, 2))
        ttk.Label(page, text='Examples: "love songs from the 90s", "beat-matched upbeat OPM songs", '
                             '"slow love songs".',
                  foreground=MUTED, wraplength=500, justify="left").pack(anchor="w", pady=(0, 10))

        row = ttk.Frame(page)
        row.pack(fill="x")
        ttk.Label(row, text="Number of songs", foreground=MUTED).pack(side="left")
        count_var = tk.StringVar(value=str(self.ctl.queue_target()))
        ttk.Spinbox(row, from_=1, to=200, textvariable=count_var, width=6).pack(side="left", padx=(8, 0))
        ttk.Label(row, text="(1 to 200)", foreground=MUTED).pack(side="left", padx=(6, 0))

        tree = self.ctl.library.category_tree()
        cats = list(tree.keys())
        subs = sorted({s for values in tree.values() for s in values})
        ttk.Label(page, text="Categories to pick (Ctrl/Shift click for more than one; none selected = all)",
                  foreground=MUTED).pack(anchor="w", pady=(10, 2))
        gen_cat_frame, gen_cat_lb = _make_dark_listbox(page, 5)
        gen_cat_frame.pack(fill="x")
        _fill_listbox(gen_cat_lb, cats, self.settings.get("mixing", {}).get("queue_categories"))
        gen_sub_label = ttk.Label(page, text="Subcategories to pick (none selected = all)", foreground=MUTED)
        gen_sub_label.pack(anchor="w", pady=(8, 2))
        gen_sub_frame, gen_sub_lb = _make_dark_listbox(page, 5)
        gen_sub_frame.pack(fill="x")
        _fill_listbox(gen_sub_lb, subs, self.settings.get("mixing", {}).get("queue_subcategories"))

        def refresh_gen_subs(_event=None) -> None:
            """Show only the subcategories of the one selected category, or all for 0 or 2+ categories."""
            picked_cats = _listbox_selection(gen_cat_lb)
            if len(picked_cats) == 1:
                values = sorted(tree.get(picked_cats[0], []))
                gen_sub_label.configure(
                    text=f"Subcategories in {picked_cats[0]} (Ctrl/Shift click for more than one; none selected = all in this category)")
            else:
                values = subs
                gen_sub_label.configure(text="Subcategories to pick (none selected = all)")
            keep = _listbox_selection(gen_sub_lb)
            _fill_listbox(gen_sub_lb, values, keep)

        gen_cat_lb.bind("<<ListboxSelect>>", refresh_gen_subs)
        refresh_gen_subs()

        beat_var = tk.BooleanVar(value=True)
        dj_var = tk.BooleanVar(value=bool(self.settings.get("mixing", {}).get("dj_transitions", True)))
        gen_voice_var = tk.BooleanVar(value=bool(self.settings.get("ai", {}).get("voice_enabled", True)))
        eff_var = tk.BooleanVar(value=bool(self.settings.get("mixing", {}).get("effects_enabled", True)))
        ttk.Checkbutton(page, text="Beat-match songs (tempo and key)", variable=beat_var).pack(anchor="w", pady=(12, 0))
        ttk.Checkbutton(page, text="DJ transitions (music mixing and ducking under the DJ voice)", variable=dj_var).pack(anchor="w", pady=(4, 0))
        ttk.Checkbutton(page, text="AI DJ voice lines (off = keep music transitions, no spoken DJ)",
                        variable=gen_voice_var).pack(anchor="w", pady=(4, 0))
        duck_row = ttk.Frame(page)
        duck_row.pack(anchor="w", fill="x", pady=(4, 0))
        ttk.Label(duck_row, text="Music duck during DJ voice (%)", foreground=MUTED).pack(side="left")
        try:
            _duck_pct0 = max(0.0, min(95.0, float(self.settings.get("ai", {}).get("duck", 0.9)) * 100.0))
        except (TypeError, ValueError):
            _duck_pct0 = 90.0
        gen_duck_var = tk.StringVar(value=f"{_duck_pct0:g}")
        ttk.Spinbox(duck_row, from_=0, to=95, increment=5, textvariable=gen_duck_var, width=6).pack(side="left", padx=(8, 4))
        ttk.Label(duck_row, text="(90 = music at 10%)", foreground=MUTED).pack(side="left")
        vg_row = ttk.Frame(page)
        vg_row.pack(anchor="w", fill="x", pady=(4, 0))
        ttk.Label(vg_row, text="DJ voice level (%)", foreground=MUTED).pack(side="left")
        try:
            _vg_pct0 = max(50.0, min(250.0, float(self.settings.get("ai", {}).get("voice_gain", 140))))
        except (TypeError, ValueError):
            _vg_pct0 = 140.0
        gen_vg_var = tk.StringVar(value=f"{_vg_pct0:g}")
        ttk.Spinbox(vg_row, from_=50, to=250, increment=5, textvariable=gen_vg_var, width=6).pack(side="left", padx=(8, 4))
        ttk.Label(vg_row, text="(100 = old, 140 = louder)", foreground=MUTED).pack(side="left")
        vs_row = ttk.Frame(page)
        vs_row.pack(anchor="w", fill="x", pady=(6, 0))
        ttk.Label(vs_row, text="DJ voice starts", foreground=MUTED).pack(side="left")
        _cur_vs = str(self.settings.get("ai", {}).get("voice_start", "start") or "start").lower()
        if _cur_vs not in VOICE_START_LABELS:
            _cur_vs = "start"
        gen_vs_var = tk.StringVar(value=VOICE_START_LABELS[_cur_vs])
        ttk.Combobox(vs_row, textvariable=gen_vs_var, state="readonly",
                     values=list(VOICE_START_LABELS.values()), width=28).pack(side="left", padx=(8, 0))
        _mx0 = self.settings.get("mixing", {})
        _pre0 = str(_mx0.get("pre_fx", "off") or "off").lower()
        _post0 = str(_mx0.get("post_fx", "off") or "off").lower()
        gen_pre_var = tk.StringVar(value=PRE_FX_LABELS.get(_pre0, PRE_FX_LABELS["off"]))
        gen_post_var = tk.StringVar(value=POST_FX_LABELS.get(_post0, POST_FX_LABELS["off"]))
        pre_row = ttk.Frame(page)
        pre_row.pack(anchor="w", fill="x", pady=(6, 0))
        ttk.Label(pre_row, text="Effect before mix", foreground=MUTED).pack(side="left")
        ttk.Combobox(pre_row, textvariable=gen_pre_var, state="readonly",
                     values=list(PRE_FX_LABELS.values()), width=28).pack(side="left", padx=(8, 0))
        post_row = ttk.Frame(page)
        post_row.pack(anchor="w", fill="x", pady=(4, 0))
        ttk.Label(post_row, text="Effect after voice", foreground=MUTED).pack(side="left")
        ttk.Combobox(post_row, textvariable=gen_post_var, state="readonly",
                     values=list(POST_FX_LABELS.values()), width=27).pack(side="left", padx=(8, 0))
        gen_rand_var = tk.BooleanVar(value=bool(self.settings.get("mixing", {}).get("random_effects", True)))
        rand_row = ttk.Frame(page)
        rand_row.pack(anchor="w", fill="x", pady=(6, 0))
        ttk.Checkbutton(rand_row, text="Randomize effects per transition (some on, some off)",
                        variable=gen_rand_var).pack(side="left")
        chance_row = ttk.Frame(page)
        chance_row.pack(anchor="w", fill="x", pady=(4, 0))
        ttk.Label(chance_row, text="Random effects on chance (%)", foreground=MUTED).pack(side="left")
        try:
            _chance0 = int(round(max(0.0, min(100.0, float(_mx0.get("random_effects_chance", 70))))))
        except (TypeError, ValueError):
            _chance0 = 70
        gen_chance_var = tk.StringVar(value=str(_chance0))
        ttk.Spinbox(chance_row, from_=0, to=100, increment=5, textvariable=gen_chance_var, width=5).pack(side="left", padx=(8, 0))
        gen_dynfade_var = tk.BooleanVar(value=bool(self.settings.get("mixing", {}).get("dynamic_fades", True)))
        ttk.Checkbutton(page, text="Dynamic music fades before and after transitions",
                        variable=gen_dynfade_var).pack(anchor="w", pady=(6, 0))
        ttk.Checkbutton(page, text="Transition effects (beat blend, bass swap, echo, loop roll)",
                        variable=eff_var).pack(anchor="w", pady=(6, 0))
        def close_dialog() -> None:
            state["closed"] = True
            try:
                win.destroy()
            except tk.TclError:
                pass

        def run(replace: bool, play: bool) -> None:
            if state["busy"]:
                return
            try:
                n = max(1, min(200, int(float(count_var.get() or self.ctl.queue_target()))))
            except ValueError:
                n = self.ctl.queue_target()
            prompt = prompt_var.get().strip()
            categories = _listbox_selection(gen_cat_lb)
            subcategories = _listbox_selection(gen_sub_lb)
            beat = bool(beat_var.get())
            dj = bool(dj_var.get())
            voice_on = bool(gen_voice_var.get())
            eff = bool(eff_var.get())
            try:
                duck_pct = max(0.0, min(95.0, float(gen_duck_var.get() or 90)))
            except ValueError:
                duck_pct = 90.0
            voice_start = next((k for k, v in VOICE_START_LABELS.items() if v == gen_vs_var.get()), "start")
            pre_fx = next((k for k, v in PRE_FX_LABELS.items() if v == gen_pre_var.get()), "off")
            post_fx = next((k for k, v in POST_FX_LABELS.items() if v == gen_post_var.get()), "off")
            rand_fx = bool(gen_rand_var.get())
            dyn_fades = bool(gen_dynfade_var.get())
            try:
                voice_gain_pct = max(50.0, min(250.0, float(gen_vg_var.get() or 140)))
            except ValueError:
                voice_gain_pct = 140.0
            try:
                fx_chance = max(0, min(100, int(round(float(gen_chance_var.get() or 70)))))
            except ValueError:
                fx_chance = 70
            state["busy"] = True
            for b in state["buttons"]:
                b.configure(state="disabled")
            status_var.set("Generating queue...")

            def job() -> None:
                try:
                    added = self.ctl.generate_queue(prompt, count=n, beat_match=beat,
                                                    dj_transitions=dj, voice_enabled=voice_on,
                                                    categories=categories, subcategories=subcategories,
                                                    effects_enabled=eff, replace=replace, play=play,
                                                    duck_percent=duck_pct, voice_start=voice_start,
                                                    pre_fx=pre_fx, post_fx=post_fx,
                                                    random_effects=rand_fx, dynamic_fades=dyn_fades,
                                                    voice_gain_pct=voice_gain_pct,
                                                    random_effects_chance=fx_chance)
                    msg = f"Queued {added} songs." if added else "No songs matched."
                    self.ui_events.put(("generator_done", (state, msg, added > 0)))
                except Exception as exc:
                    self.ui_events.put(("generator_done", (state, f"Generate failed: {exc}", False)))

            threading.Thread(target=job, name="queue-generator", daemon=True).start()

        state["buttons"] = [add_btn, play_btn]
        win.protocol("WM_DELETE_WINDOW", close_dialog)

    def _do_request(self, replace: bool) -> None:
        text = self.request_var.get().strip()
        if not text:
            return
        if replace:
            self.ctl.play_request(text)
            self.request_var.set("")
        else:
            self.ctl.build_from_request(text, replace=False)
            self.request_var.set("")

    # queue actions
    def _selected_queue_index(self) -> int | None:
        sel = self.tree.selection()
        if not sel:
            return None
        try:
            return int(sel[0])
        except ValueError:
            return None

    def _queue_move(self, delta: int) -> None:
        i = self._selected_queue_index()
        if i is not None:
            self.ctl.queue_move(i, delta)

    def _queue_remove(self) -> None:
        i = self._selected_queue_index()
        if i is not None:
            self.ctl.queue_remove(i)

    def _queue_clear(self) -> None:
        with self.ctl.lock:
            n = len(self.ctl.queue)
        if not n:
            return
        if not messagebox.askyesno("Clear queue", f"Remove all {n} songs from the queue?", parent=self.root):
            return
        self.ctl.queue_clear()
        self.ticker_var.set("Queue cleared.")

    def _queue_lock(self) -> None:
        i = self._selected_queue_index()
        if i is not None:
            self.ctl.queue_toggle_lock(i)

    def _queue_swap(self) -> None:
        i = self._selected_queue_index()
        if i is not None:
            self.ctl.queue_replace(i)

    def _add_selected_library(self) -> None:
        # the library tree iid is the RadioDJ track id
        sel = self.lib_tree.selection()
        if not sel:
            return
        try:
            tid = int(sel[0])
        except ValueError:
            return
        t = self.ctl.library.get_track(tid)
        if t:
            self.ctl.add_to_queue(t)

    # ---------- cue audition ----------
    def _mark_cue_source(self, source: str) -> None:
        self._cue_source = source

    def _on_cue_select(self, source: str) -> None:
        has_sel = bool(self.tree.selection() if source == "queue" else self.lib_tree.selection())
        if has_sel:
            self._cue_source = source
        self._update_cue_status()

    def _selected_library_track(self) -> dict | None:
        sel = self.lib_tree.selection()
        if not sel:
            return None
        try:
            tid = int(sel[0])
        except ValueError:
            return None
        return self.ctl.library.get_track(tid)

    def _selected_queue_track(self) -> dict | None:
        i = self._selected_queue_index()
        if i is None:
            return None
        with self.ctl.lock:
            if 0 <= i < len(self.ctl.queue):
                return dict(self.ctl.queue[i])
        return None

    def _selected_cue_track(self) -> dict | None:
        if self._cue_source == "queue":
            return self._selected_queue_track() or self._selected_library_track()
        return self._selected_library_track() or self._selected_queue_track()

    def _cue_play(self) -> None:
        track = self._selected_cue_track()
        if not track:
            self.cue_var.set("Select a library or queue song first.")
            return
        self._cue_note = ""
        self._cue_note_until = 0.0
        if self.ctl.play_cue_track(track):
            self.cue_var.set(f"Cue loading: {track.get('artist') or ''} - {track.get('title') or ''}")
        else:
            self.cue_var.set("Could not play cue: file not found.")

    def _cue_stop(self) -> None:
        self.ctl.stop_cue()
        self._cue_note = "Cue stopped. Main mix is unchanged."
        self._cue_note_until = time.time() + 2.0
        self.cue_var.set(self._cue_note)
        self.ticker_var.set("Cue stopped. Main mix is unchanged.")

    def _update_cue_status(self) -> None:
        try:
            snap = self.ctl.cue_snapshot()
        except Exception as exc:
            self.cue_var.set(f"Cue error: {exc}")
            return
        track = snap.get("track") or snap.get("selected_track")
        if snap.get("active"):
            name = f"{track.get('artist') or ''} - {track.get('title') or ''}" if track else ""
            if snap.get("error"):
                self.cue_var.set(f"Cue error: {snap['error']}")
            elif snap.get("playing"):
                dur = snap.get("duration") or (track or {}).get("duration") or 0
                self.cue_var.set(f"Cue output: {name}  {fmt_time(snap.get('position') or 0)} / {fmt_time(dur)}")
            elif snap.get("ended"):
                self.cue_var.set(f"Cue finished: {name} (main mix unchanged)")
            else:
                self.cue_var.set(f"Cue loading: {name}")
            return
        if time.time() < self._cue_note_until and self._cue_note:
            self.cue_var.set(self._cue_note)
            return
        sel = self._selected_cue_track()
        if sel:
            self.cue_var.set(f"Cue ready: {sel.get('artist') or ''} - {sel.get('title') or ''} (press Play cue)")
        else:
            self.cue_var.set("Select a library or queue song, then press Play cue.")

    # ---------- view refresh ----------
    def _schedule_library_view(self, delay_ms: int = 0) -> None:
        if self._lib_after_id is not None:
            try:
                self.root.after_cancel(self._lib_after_id)
            except Exception:
                pass
            self._lib_after_id = None
        if delay_ms > 0:
            self._lib_after_id = self.root.after(delay_ms, self._load_library_view)
        else:
            self._load_library_view()

    def _update_library_headings(self) -> None:
        sort_col, desc = self._lib_sort
        for c, base in self._lib_head_names.items():
            mark = (" ▼" if desc else " ▲") if c == sort_col else ""
            self.lib_tree.heading(c, text=base + mark)

    def _sort_library(self, col: str) -> None:
        """Sort the library by the clicked heading; click again to flip the order."""
        if col not in self._lib_head_names:
            return
        cur_col, cur_desc = self._lib_sort
        if col == cur_col:
            self._lib_sort = (col, not cur_desc)
        else:
            self._lib_sort = (col, False)
        self._update_library_headings()
        self._load_library_view()

    def _load_library_view(self) -> None:
        """Ask a background worker for only the first 400 matching rows."""
        self._lib_after_id = None
        query = self.search_var.get()
        category = self.cat_filter_var.get()
        subcategory = self.subcat_filter_var.get()
        sort_col, desc = getattr(self, "_lib_sort", ("artist", False))
        with self._lib_state_lock:
            self._lib_generation += 1
            gen = self._lib_generation
            self._lib_request = (gen, query, category, subcategory, sort_col, desc)
            if self._lib_busy:
                return
            self._lib_busy = True
        threading.Thread(target=self._library_worker, name="library-view", daemon=True).start()

    def _library_worker(self) -> None:
        while True:
            with self._lib_state_lock:
                req = self._lib_request
                self._lib_request = None
                if req is None:
                    self._lib_busy = False
                    return
            gen, query, category, subcategory, sort_col, desc = req
            try:
                data = self.ctl.library.library_page(query, category, subcategory, limit=400,
                                                     sort=sort_col, desc=desc)
            except Exception as exc:
                data = {"error": str(exc)}
            self.ctl._emit("library_rows",  # noqa: SLF001
                           (gen, query, category, subcategory, sort_col, desc, data))

    def _apply_library_rows(self, data) -> None:
        gen, query, category, subcategory, sort_col, desc, payload = data
        if gen != self._lib_generation:
            return
        if payload.get("error"):
            self.lib_count_var.set(f"Library view error: {payload['error']}")
            return
        values = ["All categories"] + [c for c in payload.get("categories", []) if c != "All categories"]
        self.cat_filter["values"] = values
        if self.cat_filter_var.get() not in values:
            self.cat_filter_var.set("All categories")
        sub_values = ["All subcategories"] + [s for s in payload.get("subcategories", []) if s]
        self.subcat_filter["values"] = sub_values
        if self.subcat_filter_var.get() not in sub_values:
            self.subcat_filter_var.set("All subcategories")
        rows = payload.get("rows") or []
        if self._lib_insert_after_id is not None:
            try:
                self.root.after_cancel(self._lib_insert_after_id)
            except Exception:
                pass
            self._lib_insert_after_id = None
        self._lib_insert_gen = gen
        self._lib_insert_rows = rows
        self._lib_insert_pos = 0
        self.lib_tree.delete(*self.lib_tree.get_children())
        self.lib_count_var.set(f"{len(rows)} shown of {payload.get('total', 0)} songs available")
        self._insert_library_chunk(gen)

    def _insert_library_chunk(self, gen: int) -> None:
        """Insert a small batch of rows so a 400-row view never freezes the UI."""
        self._lib_insert_after_id = None
        if gen != self._lib_insert_gen:
            return
        rows = self._lib_insert_rows
        start = self._lib_insert_pos
        end = min(start + 50, len(rows))
        for r in rows[start:end]:
            bpm = r.get("bpm")
            self.lib_tree.insert("", "end", iid=str(r["id"]), values=(
                r.get("title") or "", r.get("artist") or "", r.get("cat") or "",
                f"{float(bpm):.0f}" if bpm else "", r.get("key") or ""))
        self._lib_insert_pos = end
        if end < len(rows):
            self._lib_insert_after_id = self.root.after(1, lambda: self._insert_library_chunk(gen))

    def _refresh_queue(self) -> None:
        sel = self.tree.selection()
        self.tree.delete(*self.tree.get_children())
        with self.ctl.lock:
            q = list(self.ctl.queue)
        analyses = self.ctl.library.analysis_map_for([t["id"] for t in q])
        for i, t in enumerate(q):
            key = track_key(t["id"], t.get("path") or "")
            an = analyses.get(key)
            bpm = (an or {}).get("bpm") or t.get("radiodj_bpm") or ""
            dur = track_length(t, an)
            lock = "🔒 " if t.get("_locked") else ""
            self.tree.insert("", "end", iid=str(i), values=(
                i + 1, lock + (t.get("title") or ""), t.get("artist") or "", fmt_time(dur),
                f"{float(bpm):.0f}" if bpm else "", (an or {}).get("key") or "",
                (an or {}).get("mood") or "",
                " / ".join(x for x in (t.get("category"), t.get("subcategory"), t.get("genre")) if x),
                t.get("_added_by") or ("id" if is_station_id_track(t, self.settings) else "")))
        self.queue_count.configure(text=f"{len(q)} songs")
        self._refresh_status_info()
        # restore selection
        for s in sel:
            if self.tree.exists(s):
                self.tree.selection_set(s)
                break

    def _refresh_status_info(self) -> None:
        with self.ctl.lock:
            q = list(self.ctl.queue)
        analyses = self.ctl.library.analysis_map_for([t["id"] for t in q])
        total = sum(track_length(t, analyses.get(track_key(t["id"], t.get("path") or ""))) for t in q)
        n = self.ctl.analysis.queue_size()
        if n == 0:
            analysis_txt = "idle"
        elif n == 1:
            analysis_txt = "1 song in progress"
        else:
            analysis_txt = f"{n} songs in progress"
        self.queue_info_var.set(f"Queue: {len(q)} songs, {fmt_time(total)}  |  Analysis: {analysis_txt}  |  Output {self.ctl.engine.sr} Hz")
        self._last_analysis_count = n

    # ---------- polling engine / events ----------
    def _poll(self) -> None:
        for src_queue in (self.ctl.engine.events, self.ui_events):
            try:
                while True:
                    kind, data = src_queue.get_nowait()
                    try:
                        if src_queue is self.ctl.engine.events:
                            self.ctl.handle_engine_event(kind, data)
                        else:
                            self._handle_ui_event(kind, data)
                    except Exception as exc:
                        self.ticker_var.set(f"Event error ({kind}): {exc}")
            except pyqueue.Empty:
                pass
        try:
            now = time.time()
            if now - self._last_tick > 0.1:
                self._last_tick = now
                self._draw_progress()
                self._update_now_playing()
                self._update_cue_status()
                if self.ctl.analysis.queue_size() != self._last_analysis_count:
                    self._refresh_status_info()
        except Exception as exc:
            self.ticker_var.set(f"UI error: {exc}")
        self.root.after(100, self._poll)

    def _refresh_sync_label(self) -> None:
        st = self.ctl.sync_state()
        ts = st.get("last_sync_at")
        if ts:
            lt = time.localtime(ts)
            if time.strftime("%Y-%m-%d", lt) == time.strftime("%Y-%m-%d"):
                last = time.strftime("%H:%M:%S", lt)
            else:
                last = time.strftime("%Y-%m-%d %H:%M", lt)
            last_txt = f"Last sync: {last}"
        else:
            last_txt = "Last sync: never"
        if st.get("auto_sync"):
            auto_txt = (f"Auto sync: on, realtime {st.get('realtime_seconds', 5)} s, "
                        f"full {st.get('poll_seconds', 60)} s")
        else:
            auto_txt = "Auto sync: off"
        self.sync_info_var.set(f"{last_txt}  |  {auto_txt}")

    def _handle_ui_event(self, kind: str, data) -> None:
        if kind == "sync":
            self.status_var.set(str(data))
        elif kind == "sync_state":
            self._refresh_sync_label()
        elif kind == "library_changed":
            self._load_library_view()
        elif kind == "library_rows":
            self._apply_library_rows(data)
        elif kind == "queue_changed":
            self._refresh_queue()
        elif kind == "fill_done":
            self._on_fill_done(bool(data))
        elif kind == "now_playing":
            self._refresh_now_playing(data)
        elif kind == "plan_updated":
            self._show_plan(data)
        elif kind == "next_ready":
            self._show_next(data)
        elif kind == "analysis_done":
            tid, result = data
            if self.ctl.current and self.ctl.current.get("id") == tid:
                self._update_now_playing()
            self._refresh_queue()
        elif kind == "dj_line":
            key, line, voice = data
            self.ctl.ai.lines[key] = line
            self.notes_var.set(line)
            if self.ctl.current and track_key(self.ctl.current["id"], self.ctl.current.get("path") or "") == key:
                self.dj_line_var.set(line)
            self.ticker_var.set(f"DJ line ready{' (voiced)' if voice else ' (text)'}: {line}")
        elif kind == "tts_ready":
            engine, voice, ok = data
            label = "Kokoro" if engine == "kokoro" else "Piper"
            if ok:
                self.status_var.set(f"DJ voice ready: {label} / {voice} (pre-loaded in background)")
            else:
                self.ticker_var.set(f"DJ voice model failed to load: {label} / {voice}. Check data/tts.")
        elif kind == "ticker":
            self.ticker_var.set(str(data))
        elif kind == "transition_now":
            plan, line, cur, nxt = data
            style = (plan or {}).get("style", "")
            if line:
                self.ticker_var.set(f"[{style}] {line}")
                self.notes_var.set(line)
        elif kind == "preview_status":
            if self._preview_status is not None:
                self._preview_status(str(data))
        elif kind == "generator_done":
            state, msg, ok = data
            if state.get("closed"):
                return
            try:
                state["status"].set(msg)
                state["busy"] = False
                for b in state["buttons"]:
                    b.configure(state="normal")
                if ok:
                    state["win"].after(700, state["win"].destroy)
            except tk.TclError:
                pass
        elif kind == "update_checked":
            self._handle_update_checked(data)
        elif kind == "update_progress":
            self.ticker_var.set(f"Downloading update... {int(data)}%")
        elif kind == "update_ready":
            self._update_downloading = False
            self._install_update(str(data))
        elif kind == "update_failed":
            self._update_downloading = False
            self.update_btn.configure(text="Check updates", state="normal")
            self.ticker_var.set(f"Update download failed: {data}")
            messagebox.showerror("Install update", f"Download failed.\n\n{data}\n\nYou can download it from {RELEASES_PAGE}", parent=self.root)
        elif kind == "tts_update_progress":
            self.ticker_var.set(f"Downloading voice model update... {int(data)}%")
        elif kind == "tts_update_done":
            self._update_downloading = False
            self._tts_updates = []
            self.update_btn.configure(text="Check updates", state="normal")
            self.ticker_var.set("Voice model updates installed. Restart the app to use them.")
            messagebox.showinfo("Update voices", "Voice model updates are installed.\nRestart the app to use the new files.", parent=self.root)
        elif kind == "tts_update_failed":
            self._update_downloading = False
            self.update_btn.configure(text="Update voices" if self._tts_updates else "Check updates", state="normal")
            self.ticker_var.set(f"Voice model update failed: {data}")
            messagebox.showerror(
                "Update voices",
                f"Voice model update failed.\n\n{data}\n\nClose the app, start it again, "
                "then run the update again. A model in use can block the file replace.",
                parent=self.root)
        elif kind == "error":
            self.ticker_var.set(str(data))
        elif kind == "analysis_status":
            tid, status = data
            if status != "done":
                track = self.ctl.library.get_track(tid)
                name = f"{track.get('artist', '')} - {track.get('title', '')}".strip(" -") if track else f"track {tid}"
                self.ticker_var.set(f"Could not analyse {name}: {status}")

    def _refresh_now_playing(self, track: dict | None) -> None:
        if not track:
            self.np_title.set("Nothing playing")
            self.np_artist.set("Press Play to start the queue")
            self.np_meta.set("")
            self.state_var.set("IDLE")
            self.next_title.set("—")
            self.next_plan.set("The app picks the next song and mix plan.")
            self.dj_line_var.set("—")
            self.analysis_var.set("Analysis: —")
            self._draw_progress()
            return
        self.np_title.set(track.get("title") or "(no title)")
        self.np_artist.set(track.get("artist") or "(no artist)")
        an = self.ctl.analysis_of(track)
        if an:
            self.np_meta.set(f"{track.get('category','')} / {track.get('subcategory','')} / {track.get('genre','')}")
            self.analysis_var.set(
                f"Analysis: {an.get('bpm', 0):.0f} BPM (conf {an.get('bpm_conf', 0):.2f})  |  key {an.get('key') or '?'}  |  "
                f"energy {an.get('energy', 0):.2f}  |  mood {an.get('mood') or '?'}  |  intro {an.get('intro_end', 0):.1f}s  "
                f"outro {an.get('outro_start', 0):.1f}s")
        else:
            self.np_meta.set("Analysing this song — a safe fade is used until it is ready.")
            self.analysis_var.set("Analysis: in progress")
        key = track_key(track["id"], track.get("path") or "")
        self.dj_line_var.set(self.ctl.ai.lines.get(key) or cached_line(key) or "…")

    def _show_plan(self, data) -> None:
        nxt, plan = data
        self.next_title.set(f"{nxt.get('title') or ''} — {nxt.get('artist') or ''}")
        self.next_plan.set(f"{plan['style']} · {plan['length']:.1f}s · mix at {fmt_time(plan['mix_at'])} · {plan['reason']}")
        self.plan_detail.set(
            f"Style: {plan['style']}\nEffect: {plan['effect']} ({plan['curve']} curve)\n"
            f"Mix point in current song: {fmt_time(plan['mix_at'])} ({plan['mix_at']:.2f}s)\n"
            f"Incoming starts at: {fmt_time(plan['start_b'])} ({plan['start_b']:.2f}s)\n"
            f"Overlap: {plan['length']:.2f}s\nTempo: {plan['bpm_a']:.0f} → {plan['bpm_b']:.0f} BPM"
            + ("\nOdd tempo / missing analysis: safe fade." if plan.get("odd_tempo") else ""))

    def _show_next(self, track: dict) -> None:
        self.next_title.set(f"{track.get('title') or ''} — {track.get('artist') or ''}")

    def _update_now_playing(self) -> None:
        snap = self.ctl.engine.snapshot()
        track = snap.get("track")
        if track:
            dur = snap["duration"] or track.get("duration") or 0
            self.time_var.set(f"{fmt_time(snap['position'])} / {fmt_time(dur)}")
            if snap.get("voice_active"):
                self.state_var.set("ON AIR · DJ VOICE")
            elif snap.get("in_transition"):
                style = (snap.get("plan") or {}).get("style", "")
                self.state_var.set(f"ON AIR · TRANSITION ({style})")
            else:
                self.state_var.set("ON AIR")
            if snap.get("mix_at") is not None and not snap.get("in_transition"):
                remain = snap["mix_at"] - snap["position"]
                if 0 < remain <= 30:
                    plan = snap.get("plan") or {}
                    self.state_var.set(f"ON AIR · next mix in {remain:.1f}s ({plan.get('style','')})")
            if snap.get("plan") and not snap.get("in_transition"):
                self._show_plan((snap.get("next") or track, snap["plan"]))
        self._draw_progress()

    def _draw_progress(self) -> None:
        c = self.progress
        w = max(10, c.winfo_width())
        c.delete("all")
        snap = self.ctl.engine.snapshot()
        dur = snap.get("duration") or 0
        pos = snap.get("position") or 0
        bar_y0, bar_y1 = 12, 30
        # track bar
        c.create_rectangle(0, bar_y0, w, bar_y1, fill=PANEL_2, outline="")
        # structure zones from analysis
        track = snap.get("track")
        an = self.ctl.analysis_of(track) if track else None
        if dur > 0 and an:
            for t_sec, color, label in ((an.get("intro_end") or 0, "#2e3a4a", "intro"),
                                        (an.get("drop_at") or 0, "#4a3a2a", "drop"),
                                        (an.get("outro_start") or 0, "#2e4a3a", "outro")):
                if t_sec and 0 < t_sec < dur:
                    x = int(w * t_sec / dur)
                    c.create_line(x, bar_y0, x, bar_y1, fill=color if label != "outro" else "#3a7a5a", width=2)
        if dur > 0:
            x = int(w * min(1.0, pos / dur))
            c.create_rectangle(0, bar_y0, x, bar_y1, fill=ACCENT, outline="")
        mix_at = snap.get("mix_at")
        if dur > 0 and mix_at is not None:
            mx = int(w * min(1.0, mix_at / dur))
            c.create_polygon(mx - 5, 4, mx + 5, 4, mx, 12, fill=ACCENT_2, outline="")
            c.create_line(mx, bar_y0, mx, bar_y1, fill=ACCENT_2, width=2)
            c.create_text(min(mx + 8, w - 60), 4, text="MIX", fill=ACCENT_2, anchor="w", font=("Segoe UI", 7, "bold"))
        # peak meter strip
        peak = min(1.0, snap.get("peak") or 0)
        c.create_rectangle(0, 38, w, 42, fill=PANEL_2, outline="")
        c.create_rectangle(0, 38, int(w * peak), 42, fill=GOOD if peak < 0.9 else BAD, outline="")

    # ---------- updates ----------
    def _check_updates(self, manual: bool = False) -> None:
        if self._update_checking or self._update_downloading:
            return
        self._update_checking = True
        self._update_manual = bool(manual)
        if manual:
            self.update_btn.configure(text="Checking...", state="disabled")
            self.ticker_var.set("Checking GitHub and voice engines (Kokoro, Piper) for updates...")

        def job() -> None:
            info = check_latest()
            self.ui_events.put(("update_checked", info))

        threading.Thread(target=job, name="update-check", daemon=True).start()

    def _on_update_click(self) -> None:
        info = self._update_info
        if info and info.get("newer") and info.get("asset_url"):
            self._ask_install_update(info)
            return
        if self._tts_updates:
            self._ask_tts_update()
            return
        self._check_updates(manual=True)

    def _handle_update_checked(self, info: dict) -> None:
        self._update_checking = False
        manual = self._update_manual
        self._update_manual = False
        if not info.get("ok"):
            self.update_btn.configure(text="Check updates", state="normal")
            if manual:
                messagebox.showinfo("Check updates", f"Could not check for updates.\n\n{info.get('error', '')}\n\nRelease page: {RELEASES_PAGE}", parent=self.root)
            return
        tts_text = describe_tts(info.get("tts") or {})
        tts_updates = tts_updates_from(info)
        if info.get("newer") and info.get("asset_url"):
            self._update_info = info
            self._tts_updates = []
            self.update_btn.configure(text=f"Install update v{info.get('version')}", state="normal")
            self.ticker_var.set(f"Update available: v{info.get('version')} (you have v{__version__}). Press Install update.")
            if manual:
                self._ask_install_update(info)
            return
        self._update_info = None
        self._tts_updates = tts_updates
        if tts_updates:
            names = sorted({str(f.get("name") or "") for f in tts_updates})
            self.update_btn.configure(text="Update voices", state="normal")
            self.ticker_var.set(f"Voice model updates available: {', '.join(names)}. Press Update voices.")
            if manual:
                self._ask_tts_update(header=f"You have the latest app version (v{__version__}).\n\n{tts_text}")
            return
        self.update_btn.configure(text="Check updates", state="normal")
        if manual:
            extra = f"\n\n{tts_text}" if tts_text else ""
            messagebox.showinfo("Check updates", f"You have the latest version (v{__version__}).{extra}", parent=self.root)

    def _ask_tts_update(self, header: str = "") -> None:
        if self._update_downloading or not self._tts_updates:
            return
        total = sum(int(f.get("size") or 0) for f in self._tts_updates)
        engines = sorted({str(f.get("engine") or "").title() for f in self._tts_updates})
        names = ", ".join(str(f.get("name") or "") for f in self._tts_updates)
        text = (header + "\n\n" if header else "") + (
            f"Voice model update available for {' and '.join(engines)}:\n{names}\n\n"
            f"Download size: about {total / (1024 * 1024):.0f} MB.\n\n"
            "Download and install now? Restart the app after the update to use the new files.")
        if not messagebox.askyesno("Update voices", text, parent=self.root):
            return
        self._start_tts_update()

    def _start_tts_update(self) -> None:
        if self._update_downloading or not self._tts_updates:
            return
        self._update_downloading = True
        self.update_btn.configure(text="Downloading...", state="disabled")
        self.ticker_var.set("Downloading voice model updates...")
        files = list(self._tts_updates)
        total = sum(int(f.get("size") or 0) for f in files)

        def job() -> None:
            done_before = 0
            last = [-1]
            try:
                for f in files:
                    size = int(f.get("size") or 0)
                    base = done_before

                    def progress(done: int, _tot: int, base: int = base) -> None:
                        if total <= 0:
                            return
                        pct = min(100, int((base + done) * 100 / total))
                        if pct >= last[0] + 2 or pct == 100:
                            last[0] = pct
                            self.ui_events.put(("tts_update_progress", pct))

                    download_update(str(f["url"]), Path(str(f["dest"])), progress=progress, timeout=120.0)
                    done_before += size
                self.ui_events.put(("tts_update_done", len(files)))
            except Exception as exc:
                self.ui_events.put(("tts_update_failed", str(exc)))

        threading.Thread(target=job, name="tts-download", daemon=True).start()

    def _ask_install_update(self, info: dict) -> None:
        if self._update_downloading:
            return
        name = info.get("asset_name") or "the installer"
        notes = (info.get("notes") or "").strip()
        if len(notes) > 500:
            notes = notes[:500] + "..."
        text = (f"A new version is available: v{info.get('version')} (you have v{__version__}).\n\n"
                f"Download and install now?\n{name}\n\n"
                "The app will close, install, then start again. Windows may ask for admin rights.")
        if notes:
            text += f"\n\nWhat is new:\n{notes}"
        if not messagebox.askyesno("Install update", text, parent=self.root):
            return
        self._start_update_download(info)

    def _start_update_download(self, info: dict) -> None:
        self._update_downloading = True
        self.update_btn.configure(text="Downloading...", state="disabled")
        self.ticker_var.set(f"Downloading update v{info.get('version')}...")
        dest = updates_dir() / (info.get("asset_name") or "update-setup.exe")
        url = info["asset_url"]

        def job() -> None:
            last = [-1]

            def progress(done: int, total: int) -> None:
                if total <= 0:
                    return
                pct = int(done * 100 / total)
                if pct >= last[0] + 5 or pct == 100:
                    last[0] = pct
                    self.ui_events.put(("update_progress", pct))

            try:
                path = download_update(url, dest, progress=progress)
                self.ui_events.put(("update_ready", str(path)))
            except Exception as exc:
                self.ui_events.put(("update_failed", str(exc)))

        threading.Thread(target=job, name="update-download", daemon=True).start()

    def _install_update(self, installer_path: str) -> None:
        restart_exe = str(Path(sys.executable).resolve()) if getattr(sys, "frozen", False) else None
        if not launch_installer(installer_path, restart_exe=restart_exe):
            self._update_downloading = False
            self.update_btn.configure(text="Check updates", state="normal")
            messagebox.showerror("Install update", f"Could not start the installer:\n{installer_path}", parent=self.root)
            return
        self.ticker_var.set("Installing update. The app closes now and starts again after setup.")
        self.root.after(300, self._on_close)

    def status(self, text: str) -> None:
        self.status_var.set(text)

    def _on_close(self) -> None:
        try:
            if self._lib_after_id is not None:
                self.root.after_cancel(self._lib_after_id)
                self._lib_after_id = None
            if self._lib_insert_after_id is not None:
                self.root.after_cancel(self._lib_insert_after_id)
                self._lib_insert_after_id = None
            self.ctl._sync_stop.set()  # noqa: SLF001
            self.ctl.engine.close()
            self.ctl.close_preview_engine()
            self.ctl.close_cue_engine()
            self.ctl.analysis.stop()
            self.ctl.ai.stop()
            try:
                self.ctl.library.close()
            except Exception:
                pass
        finally:
            self.root.destroy()


def main() -> None:
    try:
        from .autostart import sync_setting
        sync_setting(bool(load_settings().get("start_with_windows", False)))
    except Exception:
        pass  # a registry problem must never stop the app from starting
    root = tk.Tk()
    App(root)
    root.mainloop()
