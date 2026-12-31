"""AutoMix planning and offline transition rendering.

The audio callback never runs effects. A transition is rendered to a float32
buffer in a worker thread before it is needed. The callback only reads it.
"""
from __future__ import annotations

import math

import numpy as np

STYLES = {
    # name: (effect, beats(None=seconds), seconds, curve)
    "smooth":       {"effect": "crossfade",     "beats": None, "seconds": 8.0,  "curve": "equal"},
    "beat_blend":   {"effect": "beat_blend",    "beats": 8,    "seconds": None, "curve": "equal"},
    "bass_swap":    {"effect": "bass_swap",     "beats": 8,    "seconds": None, "curve": "equal"},
    "quick_cut_echo": {"effect": "quick_cut_echo", "beats": 1, "seconds": None, "curve": "cut"},
    "loop_roll":    {"effect": "loop_roll",     "beats": 4,    "seconds": None, "curve": "equal"},
    "club":         {"effect": "crossfade",     "beats": 4,    "seconds": None, "curve": "equal"},
    "radio":        {"effect": "radio",         "beats": 2,    "seconds": None, "curve": "equal"},
    "chill":        {"effect": "crossfade",     "beats": None, "seconds": 12.0, "curve": "linear"},
    "safe_fade":    {"effect": "crossfade",     "beats": None, "seconds": 4.0,  "curve": "equal"},
}
STYLE_LABELS = {
    "auto": "Auto (AI picks)", "smooth": "Smooth crossfade", "beat_blend": "Beat-matched blend",
    "bass_swap": "Bass swap", "quick_cut_echo": "Quick cut + echo", "loop_roll": "Loop roll",
    "club": "Club (short fast blends)", "radio": "Radio (DJ voice up front)",
    "chill": "Chill (slow fade)", "safe_fade": "Safe fade (odd tempo)",
}
BPM_MIN_CONF = 0.45
BPM_MAX_DIFF = 0.08  # 8 percent


def _choose_style(a: dict, b: dict, hour_mood: str) -> str:
    if hour_mood in ("club", "radio", "chill"):
        return hour_mood
    ea, eb = a.get("energy", 0.5) or 0.0, b.get("energy", 0.5) or 0.0
    ma, mb = a.get("mood", "warm"), b.get("mood", "warm")
    if ea >= 0.62 and eb >= 0.62:
        return "bass_swap" if (ma == "dark" or mb == "dark") else "beat_blend"
    if ea >= 0.55 and eb < 0.42:
        return "bass_swap"
    if ea < 0.42 and eb < 0.42:
        return "chill" if (ma in ("chill", "moody") and mb in ("chill", "moody")) else "smooth"
    if ea < 0.42 and eb >= 0.55:
        return "quick_cut_echo"
    return "smooth"


def _snap_to_beat(t: float, bpm: float, offset: float, mode: str = "nearest") -> float:
    beat = 60.0 / bpm
    pos = (t - offset) / beat
    if mode == "down":
        n = math.floor(pos)
    elif mode == "up":
        n = math.ceil(pos)
    else:
        n = round(pos)
    return max(0.0, offset + n * beat)


def plan_transition(a: dict | None, b: dict | None, style: str = "auto",
                    hour_mood: str = "auto", dur_a: float | None = None,
                    dur_b: float | None = None, dynamic_fades: bool = True,
                    fade_strength: float = 1.0) -> dict:
    """Decide transition style, mix points and length for one song pair."""
    dur_a = float(dur_a or (a or {}).get("duration") or 0.0)
    dur_b = float(dur_b or (b or {}).get("duration") or 0.0)
    a = a or {}
    b = b or {}
    bpm_a, conf_a = float(a.get("bpm") or 0.0), float(a.get("bpm_conf") or 0.0)
    bpm_b, conf_b = float(b.get("bpm") or 0.0), float(b.get("bpm_conf") or 0.0)

    odd = (
        conf_a < BPM_MIN_CONF or conf_b < BPM_MIN_CONF or bpm_a <= 0 or bpm_b <= 0
        or abs(bpm_a - bpm_b) / max(bpm_a, bpm_b) > BPM_MAX_DIFF
    )
    if odd:
        style = "safe_fade"
    elif style == "auto" or style not in STYLES:
        style = _choose_style(a, b, hour_mood)
    spec = STYLES[style]
    bpm = bpm_a if bpm_a else 120.0
    beat = 60.0 / bpm
    offset = float(a.get("beat_offset") or 0.0)

    if spec["seconds"]:
        length = float(spec["seconds"])
    else:
        length = max(0.5, float(spec["beats"]) * beat)
    if style == "safe_fade" or odd:
        length = min(4.0, max(1.5, dur_a * 0.15 if dur_a else 4.0))

    # Ring buffer safety on very short tracks.
    length = min(length, max(0.5, dur_a - 0.2 if dur_a else length))

    if style == "safe_fade" or odd:
        mix_at = max(0.0, dur_a - length - 0.05)
        start_b = 0.0
    else:
        outro = float(a.get("outro_start") or max(0.0, dur_a - length - 1.0))
        intro_b = float(b.get("intro_end") or 0.0)
        mix_at = _snap_to_beat(outro, bpm, offset, "down")
        # Try to start the incoming track on its first clean beat after the intro.
        start_b = _snap_to_beat(intro_b, bpm_b or bpm, float(b.get("beat_offset") or 0.0), "up")
        if start_b > max(0.0, dur_b - 4.0):
            start_b = max(0.0, min(intro_b, dur_b - 0.5))
        # Keep the whole blend inside the outgoing track.
        tail = 0.0
        if style == "quick_cut_echo":
            tail = 2 * beat
        elif style == "loop_roll":
            tail = length  # one bar of looped audio
        if mix_at + length + tail > dur_a:
            mix_at = max(0.0, dur_a - length - tail - 0.05)
        if mix_at < 0:
            mix_at = 0.0

    effect = spec["effect"] if style != "safe_fade" else "crossfade"
    fade_strength = max(0.0, min(2.0, float(fade_strength or 0.0)))
    if dynamic_fades and fade_strength > 0.0:
        # Fade length follows the tempo and transition length, 0.8 to 3.0 seconds.
        # Strength controls the depth: 100% = 0.7071 (about 71%), 200% = deeper.
        fade_span = min(3.0, max(0.8, max(2.0 * beat, length * 0.35)))
        fade_before = min(fade_span, max(0.0, mix_at))
        fade_after = fade_span
        fade_gain = max(0.15, 1.0 - 0.2929 * fade_strength)
        fade_before_gain = fade_gain if fade_before > 0.05 else 1.0
        fade_after_gain = (fade_gain if start_b + length < dur_b - 0.05 else 1.0)
    else:
        fade_before = fade_after = 0.0
        fade_before_gain = fade_after_gain = 1.0
    return {
        "style": style,
        "effect": effect,
        "curve": spec["curve"],
        "mix_at": round(mix_at, 3),
        "start_b": round(start_b, 3),
        "length": round(length, 3),
        "fade_before": round(fade_before, 3),
        "fade_after": round(fade_after, 3),
        "fade_before_gain": fade_before_gain,
        "fade_after_gain": fade_after_gain,
        "odd_tempo": bool(odd),
        "bpm_a": bpm_a, "bpm_b": bpm_b,
        "beat": round(beat, 4),
        "reason": (
            "Tempo unknown or too far apart: safe fade" if odd
            else f"{STYLE_LABELS.get(style, style)} at {bpm:.0f} BPM"
        ),
    }


# ---------------------------------------------------------------- DSP helpers
def _fft_filter(x: np.ndarray, sr: int, cutoff: float, kind: str) -> np.ndarray:
    """Zero-phase brick-wall-ish filter on a stereo buffer (N,2)."""
    if len(x) == 0:
        return x
    n = 1 << int(math.ceil(math.log2(len(x) + 1)))
    spec = np.fft.rfft(x, n=n, axis=0)
    freqs = np.fft.rfftfreq(n, 1.0 / sr)
    if kind == "low":
        # smooth roll-off around cutoff
        gain = 1.0 / (1.0 + (freqs / max(cutoff, 1.0)) ** 4)
    else:
        gain = 1.0 - 1.0 / (1.0 + (freqs / max(cutoff, 1.0)) ** 4)
    spec *= gain[:, None]
    return np.fft.irfft(spec, n=n, axis=0)[: len(x)].astype(np.float32)


def _curve(n: int, kind: str, fade_in: bool) -> np.ndarray:
    if n <= 0:
        return np.zeros(0, dtype=np.float32)
    t = np.linspace(0.0, 1.0, n, endpoint=False, dtype=np.float32)
    p = t if fade_in else 1.0 - t
    if kind == "linear":
        return p
    if kind == "cut":
        return (p > 0.5).astype(np.float32) * 0.999 + 0.001
    # equal power
    return np.sin(p * (math.pi / 2)).astype(np.float32)


def _add_at(dst: np.ndarray, src: np.ndarray, at: int, gain: float = 1.0) -> None:
    if at >= len(dst) or len(src) == 0:
        return
    end = min(len(dst), at + len(src))
    dst[at:end] += src[: end - at] * gain


def _echo(x: np.ndarray, delay_frames: int, feedback: float, repeats: int) -> np.ndarray:
    if delay_frames <= 0:
        return x.copy()
    out = np.zeros((len(x) + delay_frames * repeats, x.shape[1]), dtype=np.float32)
    _add_at(out, x, 0)
    g = 1.0
    for k in range(1, repeats + 1):
        g *= feedback
        _add_at(out, x, delay_frames * k, g)
    return out


def _reverb(x: np.ndarray, sr: int) -> np.ndarray:
    tail = int(sr * 0.25)
    out = np.zeros((len(x) + tail, x.shape[1]), dtype=np.float32)
    _add_at(out, x, 0)
    for ms, g in ((29, 0.22), (47, 0.16), (71, 0.11)):
        _add_at(out, x, int(sr * ms / 1000.0), g)
    return out


def make_riser(sr: int, duration: float = 1.8, strength: float = 1.0) -> np.ndarray:
    """Make a short rising noise whoosh (stereo float32) for the seconds before a mix."""
    n = max(1, int(sr * max(0.2, duration)))
    rng = np.random.default_rng(20261231)
    noise = rng.standard_normal((n, 2)).astype(np.float32)
    low = _fft_filter(noise, sr, 650.0, "low")
    high = noise - _fft_filter(noise, sr, 1800.0, "low")
    t = np.linspace(0.0, 1.0, n, endpoint=False, dtype=np.float32)
    env = t ** 2.2
    whoosh = (low * (1.0 - t)[:, None] + high * t[:, None]) * env[:, None]
    # faint rising tone under the noise
    freq = 180.0 + 620.0 * (t ** 1.6)
    phase = np.cumsum(2.0 * math.pi * freq / max(1, sr)).astype(np.float32)
    tone = (np.sin(phase) * (t ** 2.4) * 0.16)[:, None] * np.array([0.8, 1.0], dtype=np.float32)[None, :]
    buf = whoosh + tone
    peak = float(np.max(np.abs(buf))) if len(buf) else 0.0
    level = 0.30 * max(0.0, float(strength))
    if peak > 0:
        buf *= level / peak
    else:
        buf *= 0.0
    fade_in = min(n, max(1, int(sr * 0.02)))
    fade_out = min(n, max(1, int(sr * 0.04)))
    buf[:fade_in] *= np.linspace(0.0, 1.0, fade_in, dtype=np.float32)[:, None]
    buf[-fade_out:] *= np.linspace(1.0, 0.0, fade_out, dtype=np.float32)[:, None]
    return buf.astype(np.float32, copy=False)


def render_transition(audio_a: np.ndarray, audio_b: np.ndarray, plan: dict, sr: int) -> tuple[np.ndarray, int]:
    """Render the overlap between track A and track B into one stereo buffer.

    Returns (buffer, resume_b_frame). After the buffer ends the engine jumps to
    audio_b at resume_b_frame.
    """
    style = plan["style"]
    effect = plan["effect"]
    curve = plan.get("curve", "equal")
    mix_at = int(plan["mix_at"] * sr)
    start_b = int(plan["start_b"] * sr)
    length = int(plan["length"] * sr)
    beat = int(plan.get("beat", 0.5) * sr)

    mix_at = max(0, min(mix_at, len(audio_a)))
    start_b = max(0, min(start_b, len(audio_b)))
    seg_a = audio_a[mix_at: mix_at + length].astype(np.float32, copy=True)
    seg_b = audio_b[start_b: start_b + length].astype(np.float32, copy=True)
    if len(seg_a) < length:
        pad = np.zeros((length - len(seg_a), 2), dtype=np.float32)
        seg_a = np.vstack([seg_a, pad])
    if len(seg_b) < length:
        pad = np.zeros((length - len(seg_b), 2), dtype=np.float32)
        seg_b = np.vstack([seg_b, pad])

    # Dynamic fades: the deck faded to this level before the mix, and the
    # deck fades from this level back to full after the transition.
    fade_a = float(plan.get("fade_before_gain", 1.0) or 1.0)
    fade_b = float(plan.get("fade_after_gain", 1.0) or 1.0)
    if fade_a != 1.0:
        seg_a *= fade_a
    if fade_b != 1.0:
        seg_b *= fade_b

    g_out = _curve(length, curve, fade_in=False)
    g_in = _curve(length, curve, fade_in=True)

    if effect == "beat_blend":
        out = seg_a * g_out[:, None] + seg_b * g_in[:, None]
        out = _reverb(out, sr) if style == "chill" else out
        buf = out
    elif effect == "crossfade":
        out = seg_a * g_out[:, None] + seg_b * g_in[:, None]
        if style == "safe_fade":
            # subtle bass swap so the fade stays clean
            low_b = _fft_filter(seg_b, sr, 180.0, "low")
            low_a = _fft_filter(seg_a, sr, 180.0, "low")
            out = (seg_a - low_a) * g_out[:, None] + (seg_b - low_b) * g_in[:, None] + low_a * g_out[:, None] + low_b * g_in[:, None]
        buf = out
    elif effect == "bass_swap":
        low_a = _fft_filter(seg_a, sr, 180.0, "low")
        low_b = _fft_filter(seg_b, sr, 180.0, "low")
        hi_a, hi_b = seg_a - low_a, seg_b - low_b
        t = np.linspace(0.0, 1.0, length, dtype=np.float32)
        # outgoing loses bass by the middle; incoming gains bass after the middle
        low_a_gain = np.clip(1.0 - t * 2.0, 0.0, 1.0)
        low_b_gain = np.clip((t - 0.5) * 2.0, 0.0, 1.0)
        out = (hi_a * g_out[:, None] + low_a * (g_out * low_a_gain)[:, None]
               + hi_b * g_in[:, None] + low_b * (g_in * low_b_gain)[:, None])
        buf = out
    elif effect == "quick_cut_echo":
        cut = max(1, length // 2)
        # outgoing dry sound stops at the cut; only its echo tail continues
        buf = _echo(seg_a[:cut], max(1, beat // 2), 0.55, 3)
        g_in2 = _curve(length, "linear", fade_in=True)
        _add_at(buf, seg_b[:length] * g_in2[:, None], cut, 1.0)
    elif effect == "loop_roll":
        bar = max(1, beat * 4)
        loop_src = audio_a[max(0, mix_at - bar): mix_at].astype(np.float32, copy=True)
        if len(loop_src) < 8:
            loop_src = seg_a[: min(length, bar)]
        elif fade_a != 1.0:
            loop_src *= fade_a
        n_roll = length  # one bar of loop roll over the incoming fade
        buf = np.zeros((length, 2), dtype=np.float32)
        pos = 0
        while pos < n_roll and len(loop_src):
            take = min(len(loop_src), n_roll - pos)
            fade = np.linspace(1.0, 0.55, len(loop_src), dtype=np.float32)[:take]
            buf[pos:pos + take] += loop_src[:take] * fade[:, None]
            pos += take
        buf *= g_out[:, None]
        buf += seg_b * g_in[:, None]
    elif effect == "radio":
        # short blend, voice sits on top: duck music a little more under the voice
        out = seg_a * g_out[:, None] + seg_b * g_in[:, None]
        buf = out
    else:
        buf = seg_a * g_out[:, None] + seg_b * g_in[:, None]

    # soft limiter to keep peaks under control
    peak = float(np.max(np.abs(buf))) if len(buf) else 0.0
    if peak > 0.98:
        buf *= 0.98 / peak
    return buf.astype(np.float32), start_b + length
