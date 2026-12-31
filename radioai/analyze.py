"""Background track analysis: tempo, key, energy, mood and coarse structure.

Decoding uses ffmpeg (pipe, no temp files). DSP uses NumPy only, so the app
needs no heavy audio-analysis library. All of this runs once per song in a
small background thread pool and never touches the audio callback thread.
"""
from __future__ import annotations

import math
import queue
import re
import shutil
import subprocess
import threading
from pathlib import Path
from typing import Callable

import numpy as np

from .config import APP_DIR

ANALYSIS_SR = 22050
FFMPEG_FLAGS = 0x08000000  # CREATE_NO_WINDOW on Windows
_TOOL_CACHE: dict[str, str] = {}


def find_tool(name: str) -> str:
    """Locate ffmpeg/ffprobe and return a full path (plain 'ffmpeg' can fail on Windows)."""
    if name in _TOOL_CACHE:
        return _TOOL_CACHE[name]
    candidates: list[str] = []
    for cand in (shutil.which(name), shutil.which(name + '.exe')):
        if cand:
            candidates.append(cand)
    # common install spots and the app folder as fallbacks
    local = Path.home() / 'AppData' / 'Local' / 'Microsoft' / 'WinGet' / 'Links'
    candidates.append(str(local / (name + '.exe')))
    candidates.append(str(APP_DIR / (name + '.exe')))
    candidates.append(str(APP_DIR / 'ffmpeg' / 'bin' / (name + '.exe')))
    for cand in candidates:
        try:
            if Path(cand).exists():
                probe = subprocess.run([cand, '-version'], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                       timeout=10, creationflags=FFMPEG_FLAGS)
                if probe.returncode == 0:
                    _TOOL_CACHE[name] = cand
                    return cand
        except Exception:
            continue
    raise RuntimeError(f"{name} was not found. Put {name}.exe in the ffmpeg/bin folder next to the app, or install ffmpeg on PATH.")


def _run_ffmpeg(args: list[str], timeout: float = 180.0) -> bytes:
    proc = subprocess.run(
        [find_tool("ffmpeg"), "-v", "error", *args],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        creationflags=FFMPEG_FLAGS, timeout=timeout,
    )
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.decode("utf-8", "replace").strip()[:300])
    return proc.stdout

MAJOR = np.array([6.35, 2.23, 3.48, 2.33, 4.38, 4.09, 2.52, 5.19, 2.39, 3.66, 2.29, 2.88])
MINOR = np.array([6.33, 2.68, 3.52, 5.38, 2.60, 3.53, 2.54, 4.75, 3.98, 2.69, 3.34, 3.17])
KEY_NAMES = ["C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B"]


def decode_mono(path: str, sr: int = ANALYSIS_SR, max_seconds: float | None = None) -> np.ndarray:
    args = ["-i", path]
    if max_seconds:
        args += ["-t", f"{max_seconds:.1f}"]
    args += ["-f", "f32le", "-ac", "1", "-ar", str(sr), "-"]
    raw = _run_ffmpeg(args)
    return np.frombuffer(raw, dtype=np.float32).copy()


def decode_stereo(path: str, sr: int) -> np.ndarray:
    """Decode a song to stereo float32 at the output sample rate."""
    raw = _run_ffmpeg(["-i", path, "-f", "f32le", "-ac", "2", "-ar", str(sr), "-"])
    arr = np.frombuffer(raw, dtype=np.float32)
    if arr.size % 2:
        arr = arr[:-1]
    return arr.reshape(-1, 2).copy()


def probe_duration(path: str) -> float:
    """Read only the file header with ffmpeg (no ffprobe needed)."""
    try:
        proc = subprocess.run(
            [find_tool("ffmpeg"), "-hide_banner", "-i", path],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=20,
            creationflags=FFMPEG_FLAGS,
        )
        m = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)",
                      proc.stderr.decode("utf-8", "replace"))
        if m:
            return int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))
    except Exception:
        pass
    return 0.0


def _frames(x: np.ndarray, size: int, hop: int) -> np.ndarray:
    """Return frames as a memory-light stride view (no large index matrix copy)."""
    n = 1 + max(0, (len(x) - size) // hop)
    if n <= 0:
        return np.zeros((0, size), dtype=np.float32)
    if len(x) < size:
        return np.zeros((0, size), dtype=x.dtype)
    view = np.lib.stride_tricks.sliding_window_view(x, size)
    return view[::hop][:n]


def _estimate_tempo(x: np.ndarray, sr: int) -> tuple[float, float, float, float]:
    """Return (bpm, confidence 0..1, beat_offset_seconds, duration_seconds)."""
    hop = 512
    size = 1024
    frames = _frames(x, size, hop)
    if len(frames) < 16:
        return 0.0, 0.0, 0.0, len(x) / sr
    window = np.hanning(size).astype(np.float32)
    mag = np.abs(np.fft.rfft(frames * window, axis=1)).astype(np.float32)
    flux = np.maximum(0.0, np.diff(mag, axis=0)).sum(axis=1)
    if flux.max() <= 0:
        return 0.0, 0.0, 0.0, len(x) / sr
    flux = flux - flux.mean()
    env = flux / (flux.std() + 1e-9)
    fps = sr / hop
    ac = np.correlate(env, env, mode="full")[len(env) - 1:]
    if ac[0] <= 0:
        return 0.0, 0.0, 0.0, len(x) / sr
    ac = ac / ac[0]

    min_bpm, max_bpm = 70.0, 180.0
    lo = int(fps * 60.0 / max_bpm)
    hi = min(len(ac) - 1, int(fps * 60.0 / min_bpm))
    if hi <= lo + 2:
        return 0.0, 0.0, 0.0, len(x) / sr
    seg = ac[lo:hi]
    best_lag = int(np.argmax(seg)) + lo
    best = float(ac[best_lag])

    # Prefer the 90-160 BPM octave when the half/double lag is nearly as strong.
    candidates = []
    for lag in (best_lag, best_lag // 2, best_lag * 2, int(round(best_lag / 1.5)), int(round(best_lag * 1.5))):
        if lo <= lag < hi:
            candidates.append((float(ac[lag]), lag))
    if not candidates:
        candidates = [(best, best_lag)]
    top = max(candidates, key=lambda c: c[0] - (0.0 if 90 <= 60.0 * fps / c[1] <= 160 else 0.12))
    peak, lag = top
    bpm = 60.0 * fps / lag

    # Confidence: peak height over the local noise floor.
    noise = float(np.median(seg))
    conf = float(np.clip((peak - noise) / 0.45, 0.0, 1.0))
    if peak < 0.08:
        conf *= 0.3

    # Beat phase: find offset that lines up the strongest flux frames.
    period = lag
    raw_flux = np.maximum(0.0, np.diff(mag, axis=0).sum(axis=1))
    best_phase, best_score = 0.0, -1.0
    for phase in range(int(period)):
        idx = np.round(np.arange(phase, len(raw_flux), period)).astype(int)
        idx = idx[idx < len(raw_flux)]
        if idx.size == 0:
            continue
        score = float(raw_flux[idx].mean())
        if score > best_score:
            best_score, best_phase = score, phase
    offset = best_phase / fps
    return round(bpm, 2), round(conf, 3), round(offset, 3), len(x) / sr


def _estimate_key(x: np.ndarray, sr: int) -> tuple[str, float]:
    take = x[: min(len(x), sr * 90)]
    frames = _frames(take, 4096, 4096)
    if len(frames) == 0:
        return "", 0.0
    spec = np.abs(np.fft.rfft(frames * np.hanning(4096).astype(np.float32), axis=1))
    freqs = np.fft.rfftfreq(4096, 1.0 / sr)
    mask = (freqs >= 65.0) & (freqs <= 2000.0)
    spec = spec[:, mask]
    f = freqs[mask]
    pcs = np.round(12.0 * np.log2(f / 440.0) + 9.0).astype(int) % 12
    chroma = np.zeros(12, dtype=np.float64)
    for pc in range(12):
        chroma[pc] = spec[:, pcs == pc].sum()
    if chroma.sum() <= 0:
        return "", 0.0
    scores = []
    for root in range(12):
        scores.append((float(np.corrcoef(chroma, np.roll(MAJOR, root))[0, 1]), f"{KEY_NAMES[root]}maj"))
        scores.append((float(np.corrcoef(chroma, np.roll(MINOR, root))[0, 1]), f"{KEY_NAMES[root]}min"))
    scores = [(0.0 if math.isnan(s) else s, name) for s, name in scores]
    scores.sort(key=lambda item: item[0], reverse=True)
    best_score, name = scores[0]
    second = scores[1][0] if len(scores) > 1 else 0.0
    conf = float(np.clip((best_score - second) * 4.0 + 0.4, 0.0, 1.0))
    return name, round(conf, 3)


def _energy_and_mood(x: np.ndarray, sr: int, key: str) -> tuple[float, str]:
    if len(x) == 0:
        return 0.0, "warm"
    hop = sr // 2
    frames = _frames(x, hop, hop)
    if len(frames) == 0:
        frames = x.reshape(1, -1)
    rms = np.sqrt(np.mean(frames.astype(np.float64) ** 2, axis=1) + 1e-12)
    db = 20.0 * np.log10(rms + 1e-9)
    level_db = float(np.mean(db))
    energy = float(np.clip((level_db + 32.0) / 27.0, 0.0, 1.0))
    # Brightness via zero-crossing rate (cheap) for a little mood nuance.
    zcr = float(np.mean(np.abs(np.diff(np.signbit(x[::4]).astype(np.int8)))))
    bright = float(np.clip(zcr / 0.35, 0.0, 1.0))
    minor = key.endswith("min") if key else False
    if energy < 0.38:
        mood = "chill" if not bright > 0.6 else "moody"
    elif energy > 0.62:
        mood = "dark" if minor else "upbeat"
    else:
        mood = "moody" if minor else "warm"
    return round(energy, 3), mood


def analyze_file(path: str) -> dict:
    """Analyze one song. Returns a dict ready for Library.save_analysis."""
    sr = ANALYSIS_SR
    x = decode_mono(path, sr)
    if len(x) < sr * 3:
        return {"duration": len(x) / sr, "bpm": 0.0, "bpm_conf": 0.0, "key": "", "key_conf": 0.0,
                "energy": 0.0, "mood": "warm", "intro_end": 0.0, "outro_start": 0.0,
                "drop_at": 0.0, "beat_offset": 0.0, "error": "too short or empty"}
    bpm, bpm_conf, offset, dur = _estimate_tempo(x, sr)
    key, key_conf = _estimate_key(x, sr)
    energy, mood = _energy_and_mood(x, sr, key)

    # Structure: smoothed RMS envelope at 0.5 s steps.
    hop = sr // 2
    frames = _frames(x, hop, hop)
    rms = np.sqrt(np.mean(frames.astype(np.float64) ** 2, axis=1) + 1e-12) if len(frames) else np.array([0.0])
    k = 5
    smooth = np.convolve(rms, np.ones(k) / k, mode="same")
    peak = float(smooth.max()) if len(smooth) else 0.0
    thr = max(peak * 0.35, float(np.median(smooth)) * 0.55, 1e-5)
    active = np.where(smooth > thr)[0]
    if len(active):
        intro_end = float(active[0] * 0.5)
        outro_start = float(min(active[-1] * 0.5, dur - 2.0))
        drop = float(np.argmax(smooth) * 0.5)
    else:
        intro_end, outro_start, drop = 0.0, max(0.0, dur - 6.0), dur / 2
    outro_start = max(outro_start, intro_end + 5.0, dur * 0.55)
    return {
        "duration": round(dur, 2),
        "bpm": bpm, "bpm_conf": bpm_conf, "beat_offset": offset,
        "key": key, "key_conf": key_conf,
        "energy": energy, "mood": mood,
        "intro_end": round(intro_end, 2), "outro_start": round(min(outro_start, dur), 2),
        "drop_at": round(drop, 2),
    }


class AnalysisManager:
    """Background analysis queue with a fixed worker count and pause support."""

    def __init__(self, workers: int = 2, on_update: Callable[[int, str], None] | None = None) -> None:
        self._q: "queue.Queue[tuple[int, str]]" = queue.Queue()
        self._pause = threading.Event()
        self._stop = threading.Event()
        self._on_update = on_update
        self._workers = workers
        self._threads: list[threading.Thread] = []
        self._result_cb: Callable[[int, dict], None] | None = None
        self.pending: set[int] = set()
        self.active: set[int] = set()

    def start(self) -> None:
        for i in range(self._workers):
            t = threading.Thread(target=self._loop, name=f"analyze-{i}", daemon=True)
            t.start()
            self._threads.append(t)

    def stop(self) -> None:
        self._stop.set()

    def pause(self, on: bool) -> None:
        if on:
            self._pause.set()
        else:
            self._pause.clear()

    @property
    def paused(self) -> bool:
        return self._pause.is_set()

    def submit(self, track_id: int, path: str) -> None:
        if track_id in self.pending or track_id in self.active:
            return
        self.pending.add(track_id)
        self._q.put((track_id, path))

    def queue_size(self) -> int:
        return len(self.pending) + len(self.active)

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                track_id, path = self._q.get(timeout=0.5)
            except queue.Empty:
                continue
            self.pending.discard(track_id)
            self.active.add(track_id)
            try:
                while self._pause.is_set() and not self._stop.is_set():
                    threading.Event().wait(0.5)
                result = analyze_file(path)
                if self._on_update:
                    self._on_update(track_id, "done" if "error" not in result else result["error"])
                if self._result_cb:
                    self._result_cb(track_id, result)
            except Exception as exc:  # never let a bad file kill the worker
                if self._on_update:
                    self._on_update(track_id, f"failed: {exc}")
            finally:
                self.active.discard(track_id)
                self._q.task_done()

    def set_result_callback(self, cb: Callable[[int, dict], None]) -> None:
        self._result_cb = cb
