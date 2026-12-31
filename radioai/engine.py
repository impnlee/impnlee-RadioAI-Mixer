"""Audio engine: one output stream, 32-bit float mixing, gapless queue playback.

Rules kept here:
- The sounddevice callback only copies pre-decoded buffers and mixes them.
  It never opens files, waits on the network or database, or runs analysis.
- Effects are rendered to a buffer in a background thread before the mix point.
- A voice line is a pre-decoded buffer mixed on top with a ducking envelope.
"""
from __future__ import annotations

import math
import queue
import threading
from concurrent.futures import ThreadPoolExecutor

import numpy as np
import sounddevice as sd

from .analyze import decode_stereo
from .automix import make_riser, render_transition


def list_output_devices() -> list[dict]:
    """All output-capable audio devices with host API name."""
    out = []
    try:
        apis = sd.query_hostapis()
        for idx, dev in enumerate(sd.query_devices()):
            if dev.get("max_output_channels", 0) > 0:
                out.append({
                    "index": idx,
                    "name": dev["name"],
                    "hostapi": apis[dev["hostapi"]]["name"] if dev.get("hostapi") is not None else "",
                    "default_samplerate": dev.get("default_samplerate", 44100),
                })
    except Exception:
        pass
    return out


def default_output_index() -> int | None:
    try:
        dev = sd.default.device[1]
        return int(dev) if dev is not None and int(dev) >= 0 else None
    except Exception:
        return None


class Engine:
    def __init__(self, device_index: int | None = None) -> None:
        self.device_index = device_index
        self.sr = 44100
        self._stream: sd.OutputStream | None = None
        self._lock = threading.RLock()
        self.events: "queue.Queue[tuple]" = queue.Queue()
        self._executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="engine-prep")
        self._gen = 0          # bump when the current deck changes (cancels stale prep jobs)
        self._prep_seq = 0     # bump when a new "next" is requested or cleared
        self._voice_gen = 0    # bump when playback stops (cancels stale voice decodes)
        self.volume = 0.85

        # playback state
        self.deck: dict | None = None            # {"arr", "pos", "track"}
        self.next_deck: dict | None = None       # {"arr", "track"}
        self.plan: dict | None = None
        self.trans_buf: np.ndarray | None = None
        self.trans_pos = 0
        self.trans_active = False
        self.resume_pos = 0
        self.mix_at_frame: int | None = None
        self.voice_buf: np.ndarray | None = None
        self.voice_env: np.ndarray | None = None
        self.voice_pos = 0
        self.voice_active = False
        self.voice_duck = 0.9
        self.voice_gain = 1.0
        self.voice_delay_frames = 0
        self.riser_buf: np.ndarray | None = None
        self.riser_start_frame: int | None = None
        self._peak = 0.0
        # stop fade: when stopping, the mixed output fades to silence first
        self._stopping = False
        self._fade_total = 0
        self._fade_left = 0

        self._resolve_samplerate()

    def _reset_playback_locked(self) -> None:
        """Clear all playback state (call with the engine lock held)."""
        self.deck = None
        self.next_deck = None
        self.trans_buf = None
        self.trans_active = False
        self.trans_pos = 0
        self.plan = None
        self.mix_at_frame = None
        self.voice_active = False
        self.voice_buf = None
        self.voice_env = None
        self.voice_pos = 0
        self.voice_delay_frames = 0
        self.riser_buf = None
        self.riser_start_frame = None
        self._stopping = False
        self._fade_total = 0
        self._fade_left = 0

    def _resolve_samplerate(self) -> None:
        dev = self.device_index if self.device_index is not None else default_output_index()
        try:
            if dev is not None:
                info = sd.query_devices(dev)
                sr = int(round(float(info.get("default_samplerate") or 44100)))
                if 8000 <= sr <= 192000:
                    self.sr = sr
                    return
        except Exception:
            pass
        self.sr = 44100

    # ---- stream ----
    def ensure_stream(self) -> None:
        if self._stream is not None:
            return
        dev = self.device_index if self.device_index is not None else default_output_index()
        errors = []
        for rate in dict.fromkeys((self.sr, 44100, 48000)):
            try:
                stream = sd.OutputStream(
                    device=dev, samplerate=rate, channels=2, dtype="float32",
                    blocksize=1024, latency="high", callback=self._callback,
                )
                self.sr = rate  # decode and render rate must match the open stream
                stream.start()
                self._stream = stream
                return
            except Exception as exc:
                errors.append(f"{rate}: {exc}")
        raise RuntimeError("Cannot open audio output: " + "; ".join(errors))

    def close(self) -> None:
        with self._lock:
            self._reset_playback_locked()
            self._gen += 1
            self._prep_seq += 1
            self._voice_gen += 1
        if self._stream is not None:
            try:
                self._stream.stop()
                self._stream.close()
            except Exception:
                pass
            self._stream = None
        self._executor.shutdown(wait=False, cancel_futures=True)

    # ---- audio callback (audio thread: no I/O, no waiting) ----
    def _callback(self, outdata, frames, time_info, status) -> None:
        with self._lock:
            outdata.fill(0)
            n = frames
            if self.trans_active and self.trans_buf is not None:
                seg = self.trans_buf[self.trans_pos:self.trans_pos + n]
                m = len(seg)
                if m:
                    outdata[:m] = seg
                self.trans_pos += n
                if self.trans_pos >= len(self.trans_buf):
                    leftover = n - m
                    self.trans_active = False
                    self.trans_buf = None
                    self.trans_pos = 0
                    if self.next_deck is not None:
                        self.deck = {"arr": self.next_deck["arr"], "pos": self.resume_pos,
                                     "track": self.next_deck["track"]}
                        self.next_deck = None
                        self.mix_at_frame = None
                        self.riser_buf = None
                        self.riser_start_frame = None
                        self._gen += 1
                        arr = self.deck["arr"]
                        pos = self.deck["pos"]
                        if leftover > 0:
                            tail = arr[pos:pos + leftover]
                            outdata[m:m + len(tail)] = tail
                            self.deck["pos"] = pos + len(tail)
                        self.events.put(("advanced", self.deck["track"]))
                    elif self._stopping:
                        self.deck = None
                        self.riser_buf = None
                        self.riser_start_frame = None
                    else:
                        self.deck = None
                        self.riser_buf = None
                        self.riser_start_frame = None
                        self.events.put(("ended", None))
            elif self.deck is not None:
                arr = self.deck["arr"]
                pos = self.deck["pos"]
                seg = arr[pos:pos + n]
                m = len(seg)
                if m:
                    outdata[:m] = seg
                # Dynamic fade-out before the mix point (no array change).
                if m and self.plan and self.mix_at_frame is not None and not self.trans_active:
                    fb = float(self.plan.get("fade_before", 0.0) or 0.0)
                    fg = float(self.plan.get("fade_before_gain", 1.0) or 1.0)
                    if fb > 0.0 and fg < 1.0 and pos < self.mix_at_frame:
                        fb_frames = max(1, int(fb * self.sr))
                        start = self.mix_at_frame - fb_frames
                        a0 = max(pos, start)
                        a1 = min(pos + m, self.mix_at_frame)
                        if a1 > a0:
                            idx = np.arange(a0, a1, dtype=np.float32)
                            t = np.clip((idx - start) / float(fb_frames), 0.0, 1.0)
                            env = fg + (1.0 - fg) * np.cos(t * (math.pi / 2.0))
                            outdata[a0 - pos:a1 - pos] *= env[:, None].astype(np.float32)
                # Pre-mix riser is kept in its own buffer, so re-planning the
                # next transition never adds it to the decoded song twice.
                if m and self.riser_buf is not None and self.riser_start_frame is not None:
                    r0 = self.riser_start_frame
                    r1 = r0 + len(self.riser_buf)
                    a0 = max(pos, r0)
                    a1 = min(pos + m, r1)
                    if self.mix_at_frame is not None:
                        a1 = min(a1, self.mix_at_frame)
                    if a1 > a0:
                        outdata[a0 - pos:a1 - pos] += self.riser_buf[a0 - r0:a1 - r0]
                pos += n
                if pos >= len(arr):
                    # track ran out before the planned mix point
                    if self._stopping:
                        self.deck = None
                        self.riser_buf = None
                        self.riser_start_frame = None
                    elif self.next_deck is not None and self.trans_buf is not None and self.mix_at_frame is not None:
                        self.deck["pos"] = min(self.mix_at_frame, len(arr))
                        self.trans_active = True
                        self.trans_pos = 0
                        self.riser_buf = None
                        self.riser_start_frame = None
                        self.events.put(("transition", self.plan))
                    elif self.next_deck is not None:
                        self.deck = {"arr": self.next_deck["arr"], "pos": 0, "track": self.next_deck["track"]}
                        self.next_deck = None
                        self.riser_buf = None
                        self.riser_start_frame = None
                        self._gen += 1
                        self.events.put(("advanced", self.deck["track"]))
                    else:
                        self.deck = None
                        self.riser_buf = None
                        self.riser_start_frame = None
                        self.events.put(("ended", None))
                else:
                    self.deck["pos"] = pos
                    if (self.trans_buf is not None and self.mix_at_frame is not None
                            and not self.trans_active and pos >= self.mix_at_frame
                            and not self._stopping):
                        self.trans_active = True
                        self.trans_pos = 0
                        self.riser_buf = None
                        self.riser_start_frame = None
                        self.events.put(("transition", self.plan))

            # DJ voice on top with ducking, optionally delayed to a beat / downbeat
            if self.voice_delay_frames > 0:
                self.voice_delay_frames = max(0, self.voice_delay_frames - n)
            elif (self.voice_buf is not None and not self.voice_active and self.voice_env is not None
                    and not self._stopping):
                self.voice_active = True
                self.events.put(("voice_started", None))
            if self.voice_active and self.voice_buf is not None and self.voice_env is not None:
                v = self.voice_buf[self.voice_pos:self.voice_pos + n]
                m = len(v)
                if m:
                    env = self.voice_env[self.voice_pos:self.voice_pos + m]
                    outdata[:m] *= (1.0 - self.voice_duck * env)[:, None].astype(np.float32)
                    outdata[:m] += v[:m] * self.voice_gain
                self.voice_pos += n
                if self.voice_pos >= len(self.voice_buf):
                    self.voice_active = False
                    self.voice_buf = None
                    self.events.put(("voice_done", None))

            if self._stopping and self._fade_total > 0:
                fade_env = np.clip(
                    (self._fade_left - np.arange(n, dtype=np.float32)) / float(self._fade_total),
                    0.0, 1.0,
                )
                outdata *= fade_env[:, None].astype(np.float32)
                self._fade_left -= n
                if self._fade_left <= 0:
                    self._reset_playback_locked()
                    self.events.put(("stopped", None))
            if self.volume != 1.0:
                outdata *= self.volume
            np.clip(outdata, -1.0, 1.0, out=outdata)
            self._peak = float(np.max(np.abs(outdata))) if outdata.size else 0.0

    # ---- commands (UI thread) ----
    def play_track(self, track: dict, path: str) -> None:
        try:
            self.ensure_stream()
        except Exception as exc:
            self.events.put(("error", str(exc)))
            return
        self._gen += 1
        self._prep_seq += 1
        self._voice_gen += 1
        gen = self._gen
        with self._lock:
            self.deck = None
            self.next_deck = None
            self.trans_buf = None
            self.trans_active = False
            self.mix_at_frame = None
            self.voice_active = False
            self.voice_buf = None
            self.voice_pos = 0
            self.voice_delay_frames = 0
            self.riser_buf = None
            self.riser_start_frame = None
            self._stopping = False
            self._fade_total = 0
            self._fade_left = 0

        def job() -> None:
            try:
                arr = decode_stereo(path, self.sr)
            except Exception as exc:
                self.events.put(("error", f"Cannot decode {path}: {exc}"))
                return
            with self._lock:
                if gen != self._gen:
                    return
                self.deck = {"arr": arr, "pos": 0, "track": track}
                self.events.put(("started", track))

        self._executor.submit(job)

    def prepare_next(self, track: dict, path: str, plan: dict, pre_fx: str = "off", riser_strength: float = 1.0) -> None:
        """Decode the next song and render the transition buffer in the background."""
        with self._lock:
            if self.deck is None:
                return
            gen = self._gen
            self._prep_seq += 1
            seq = self._prep_seq

        def job() -> None:
            try:
                arr_b = decode_stereo(path, self.sr)
            except Exception as exc:
                self.events.put(("error", f"Cannot decode {path}: {exc}"))
                return
            # Read the current deck reference under the lock, then render outside
            # the lock so the audio callback never waits for transition DSP.
            with self._lock:
                if gen != self._gen or seq != self._prep_seq or self.deck is None:
                    return  # a newer plan was requested, or the song changed
                arr_a = self.deck["arr"]
            dur_a = len(arr_a) / self.sr
            safe_plan = dict(plan)
            safe_plan["mix_at"] = max(0.0, min(float(plan["mix_at"]), dur_a - 0.05))
            safe_plan["start_b"] = max(0.0, min(float(plan["start_b"]), len(arr_b) / self.sr - 0.05))
            try:
                buf, resume = render_transition(arr_a, arr_b, safe_plan, self.sr)
            except Exception as exc:
                self.events.put(("error", f"Transition render failed: {exc}"))
                buf, resume = None, 0
            # Dynamic fade-in after the transition: continue from the level
            # the transition buffer ended on, then rise to full volume.
            fade_after = float(safe_plan.get("fade_after", 0.0) or 0.0)
            fade_after_gain = float(safe_plan.get("fade_after_gain", 1.0) or 1.0)
            if fade_after > 0.0 and fade_after_gain < 1.0 and 0 <= resume < len(arr_b):
                n_post = min(len(arr_b) - resume, max(1, int(fade_after * self.sr)))
                t = np.linspace(0.0, 1.0, n_post, endpoint=False, dtype=np.float32)
                env = fade_after_gain + (1.0 - fade_after_gain) * np.sin(t * (math.pi / 2.0))
                arr_b[resume:resume + n_post] *= env[:, None].astype(np.float32)
            # Build the pre-mix riser outside the audio lock and keep it in a
            # separate buffer. The callback mixes it once, without changing the
            # decoded song audio, so a re-plan cannot stack the riser again.
            riser_buf = None
            riser_start = None
            if pre_fx == "riser" and float(riser_strength or 0.0) > 0.0:
                try:
                    mix_frame = int(safe_plan["mix_at"] * self.sr)
                    riser_len = min(1.8, safe_plan["mix_at"])
                    if riser_len >= 0.25 and mix_frame > 0:
                        riser = make_riser(self.sr, riser_len, strength=float(riser_strength))
                        start = mix_frame - len(riser)
                        if start < 0:
                            riser = riser[-start:]
                            start = 0
                        if len(riser):
                            riser_buf, riser_start = riser, start
                except Exception:
                    riser_buf, riser_start = None, None  # pre-effect must not block the next song
            with self._lock:
                if gen != self._gen or seq != self._prep_seq or self.deck is None or self.deck.get("arr") is not arr_a:
                    return  # the song changed while rendering
                self.next_deck = {"arr": arr_b, "track": track}
                self.plan = safe_plan
                self.trans_buf = buf
                self.resume_pos = resume
                self.mix_at_frame = int(safe_plan["mix_at"] * self.sr)
                self.riser_buf = riser_buf
                self.riser_start_frame = riser_start
                self.events.put(("next_ready", track))

        self._executor.submit(job)

    def clear_next(self) -> None:
        with self._lock:
            if self.trans_active:
                return  # a rendered transition is already playing; let it finish
            self._prep_seq += 1
            self.next_deck = None
            self.plan = None
            self.trans_buf = None
            self.mix_at_frame = None
            self.riser_buf = None
            self.riser_start_frame = None

    def mix_now(self) -> None:
        """Start the prepared transition now instead of jumping straight to the next song.

        Plays the rendered transition buffer, then continues into the next song.
        The engine emits the normal 'transition' event so the controller can play
        the DJ voice line for the ending song. If no rendered transition exists,
        it falls back to the old direct jump.
        """
        with self._lock:
            self._prep_seq += 1
            if self.next_deck is None:
                self.deck = None
                self.trans_buf = None
                self.trans_active = False
                self.mix_at_frame = None
                self.riser_buf = None
                self.riser_start_frame = None
                self._gen += 1
                self.events.put(("ended", None))
                return
            if self.trans_buf is not None and len(self.trans_buf) > 0:
                # keep next_deck and trans_buf: the audio callback plays the transition
                # now, then swaps in next_deck at resume_pos and emits 'advanced'
                if self.deck is not None and self.mix_at_frame is not None:
                    self.deck["pos"] = min(self.mix_at_frame, len(self.deck["arr"]))
                self.trans_active = True
                self.trans_pos = 0
                self.riser_buf = None
                self.riser_start_frame = None
                self.events.put(("transition", self.plan))
                return
            # no rendered transition buffer (e.g. render failed): direct jump as before
            self.deck = {"arr": self.next_deck["arr"], "pos": 0, "track": self.next_deck["track"]}
            self.next_deck = None
            self.trans_buf = None
            self.trans_active = False
            self.mix_at_frame = None
            self.riser_buf = None
            self.riser_start_frame = None
            self._gen += 1
            self.events.put(("advanced", self.deck["track"]))

    def stop(self, fade_seconds: float = 1.2) -> None:
        """Stop playback. Fade the music (and any voice) out, then clear the decks."""
        with self._lock:
            has_audio = (self.deck is not None or self.trans_active
                         or self.voice_active or self.voice_buf is not None)
            self._prep_seq += 1
            self._gen += 1
            self._voice_gen += 1
            self.next_deck = None
            self.plan = None
            self.riser_buf = None
            self.riser_start_frame = None
            if not self.trans_active:
                self.trans_buf = None
                self.mix_at_frame = None
            if not has_audio or fade_seconds <= 0:
                self._reset_playback_locked()
                self.events.put(("stopped", None))
                return
            self._stopping = True
            self._fade_total = max(1, int(float(fade_seconds) * self.sr))
            self._fade_left = self._fade_total

    def preview_voice(self, path: str) -> bool:
        """Play a short voice sample for settings preview, even when no song is playing."""
        try:
            self.ensure_stream()
        except Exception as exc:
            self.events.put(("error", str(exc)))
            return False
        sr = self.sr
        with self._lock:
            self._voice_gen += 1
            vgen = self._voice_gen
            self.voice_active = False
            self.voice_buf = None
            self.voice_pos = 0
            self.voice_delay_frames = 0

        def job() -> None:
            try:
                arr = decode_stereo(path, sr)
            except Exception:
                return
            if len(arr) == 0:
                return
            env = np.ones(len(arr), dtype=np.float32)
            ramp = min(len(arr) // 2, int(sr * 0.12))
            if ramp > 0:
                env[:ramp] = np.linspace(0.0, 1.0, ramp, dtype=np.float32)
                env[-ramp:] = np.linspace(1.0, 0.0, ramp, dtype=np.float32)
            peak = float(np.max(np.abs(arr)))
            if 0 < peak < 0.5:
                arr = arr * (0.7 / peak)
            with self._lock:
                if vgen != self._voice_gen:
                    return
                self.voice_buf = arr.astype(np.float32)
                self.voice_env = env
                self.voice_pos = 0
                self.voice_duck = 0.9 if self.deck is not None else 0.0
                self.voice_gain = 1.0
                self.voice_active = True

        self._executor.submit(job)
        return True

    def play_voice(self, path: str, duck: float = 0.9, gain: float = 1.0, start_delay: float = 0.0,
                   echo_tail: bool = False, echo_strength: float = 1.0) -> None:
        """Decode a voice WAV in the background and mix it over the music.

        start_delay waits before the voice begins, so the voice can enter on a
        beat or downbeat. echo_tail adds a short decaying echo after the voice.
        Music is ducked only while the voice (and its echo tail) is active.
        """
        sr = self.sr
        delay_frames = max(0, int(round(max(0.0, float(start_delay or 0.0)) * sr)))
        with self._lock:
            self._voice_gen += 1
            vgen = self._voice_gen
            self.voice_active = False
            self.voice_buf = None
            self.voice_pos = 0
            self.voice_delay_frames = 0

        def job() -> None:
            try:
                arr = decode_stereo(path, sr)
            except Exception:
                return
            if len(arr) == 0:
                return
            env = np.ones(len(arr), dtype=np.float32)
            ramp = min(len(arr) // 2, int(sr * 0.12))
            if ramp > 0:
                env[:ramp] = np.linspace(0.0, 1.0, ramp, dtype=np.float32)
                env[-ramp:] = np.linspace(1.0, 0.0, ramp, dtype=np.float32)
            peak = float(np.max(np.abs(arr)))
            if 0 < peak < 0.5:
                arr = arr * (0.7 / peak)  # lift quiet neural voices to a steady level
            strength = max(0.0, float(echo_strength or 0.0))
            if echo_tail and strength > 0.0:
                tail_len = max(1, int(sr * 0.45))
                src_len = min(len(arr), max(1, int(sr * 0.28)))
                src = arr[-src_len:].astype(np.float32, copy=True)
                tail = np.zeros((tail_len, 2), dtype=np.float32)
                for delay_s, level in ((0.0, 0.45), (0.16, 0.24), (0.30, 0.12)):
                    off = int(sr * delay_s)
                    if off >= tail_len:
                        continue
                    take = min(len(src), tail_len - off)
                    tail[off:off + take] += src[:take] * (level * strength)
                fade = min(tail_len, max(1, int(sr * 0.08)))
                tail[-fade:] *= np.linspace(1.0, 0.0, fade, dtype=np.float32)[:, None]
                arr = np.vstack([arr, tail])
                env = np.ones(len(arr), dtype=np.float32)
                ramp = min(len(arr) // 2, int(sr * 0.12))
                if ramp > 0:
                    env[:ramp] = np.linspace(0.0, 1.0, ramp, dtype=np.float32)
                    env[-ramp:] = np.linspace(1.0, 0.0, ramp, dtype=np.float32)
            with self._lock:
                if vgen != self._voice_gen or self.deck is None:
                    return
                self.voice_buf = arr.astype(np.float32)
                self.voice_env = env
                self.voice_pos = 0
                self.voice_duck = duck
                self.voice_gain = gain
                self.voice_delay_frames = delay_frames

        self._executor.submit(job)

    def transition_elapsed(self) -> float:
        """Seconds already played inside the active transition buffer, or 0."""
        with self._lock:
            return (self.trans_pos / self.sr) if self.trans_active else 0.0

    # ---- status ----
    def snapshot(self) -> dict:
        with self._lock:
            track = self.deck["track"] if self.deck else None
            pos = self.deck["pos"] / self.sr if self.deck else 0.0
            dur = (len(self.deck["arr"]) / self.sr) if self.deck else 0.0
            nxt = self.next_deck["track"] if self.next_deck else None
            plan = self.plan
            return {
                "playing": self.deck is not None,
                "track": track,
                "position": pos,
                "duration": dur,
                "next": nxt,
                "plan": plan,
                "mix_at": (self.mix_at_frame / self.sr) if self.mix_at_frame is not None else None,
                "in_transition": self.trans_active,
                "voice_active": self.voice_active,
                "voice_waiting": bool(self.voice_buf is not None and not self.voice_active),
                "stopping": self._stopping,
                "peak": self._peak,
            }
