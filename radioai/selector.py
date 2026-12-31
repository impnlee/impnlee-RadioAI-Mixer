"""Song selection and typed request parsing.

Picks fitting songs by tempo, key, energy, mood, genre/subcategory tags,
artist separation and repeat limits. Parses simple typed requests such as
"fill 30 minutes with slow love songs, then lift into 90s dance hits, keep
DJ lines light", "more OPM, less talk", "give me a bump after this song".
"""
from __future__ import annotations

import math
import random
import re
import time

from .library import track_key

KEY_NOTES = ["C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B"]

MOOD_WORDS = {
    "slow": "chill", "love": "chill", "lovesong": "chill", "romantic": "chill", "ballad": "chill",
    "chill": "chill", "lounge": "chill", "mellow": "chill", "sad": "moody", "dark": "dark",
    "upbeat": "upbeat", "dance": "upbeat", "party": "upbeat", "happy": "upbeat",
    "hype": "upbeat", "club": "upbeat", "bump": "upbeat", "energy": "upbeat", "warm": "warm",
}
ENERGY_WORDS = {
    "slow": 0.30, "love": 0.36, "ballad": 0.28, "chill": 0.32, "lounge": 0.34, "mellow": 0.35,
    "dance": 0.78, "party": 0.80, "club": 0.80, "hits": 0.66, "upbeat": 0.72, "hype": 0.82,
    "bump": 0.80, "energy": 0.78, "lift": 0.68,
}
def norm_title(title: str) -> str:
    """Normalise a title for repeat checks (case and spacing only)."""
    return re.sub(r"\s+", " ", (title or "").strip().lower())


TERM_MAP = {
    "opm": ["opm", "filipino", "pinoy"], "filipino": ["opm", "filipino", "pinoy"],
    "pinoy": ["opm", "filipino", "pinoy"], "dance": ["dance", "club", "edm", "house", "disco"],
    "rock": ["rock"], "pop": ["pop"], "rnb": ["rnb", "r&b"], "rap": ["hip hop", "hiphop", "rap"],
    "hiphop": ["hip hop", "hiphop", "rap"], "country": ["country"], "jazz": ["jazz"],
    "reggae": ["reggae"], "disco": ["disco"], "ballad": ["ballad", "slow", "love"],
    "lovesong": ["love", "ballad", "romantic"], "hits": ["hits", "hit", "top"],
    "90s": ["90s", "90's", "1990"], "80s": ["80s", "80's", "1980"], "70s": ["70s", "70's"],
    "2000s": ["2000s", "2k"], "60s": ["60s", "60's"],
}


def _criteria_from_text(text: str) -> dict:
    t = " " + text.lower().strip() + " "
    crit = {"want_mood": None, "want_energy": None, "terms": [], "minutes": None,
            "beat_match": True, "label": text.strip()}
    if re.search(r"\bbeat[-\s]?match(?:ed)?\b|\bbeatmatch\b|\bsame tempo\b|\btempo[-\s]?match(?:ed)?\b", t):
        crit["beat_match"] = True
    for word, mood in MOOD_WORDS.items():
        if re.search(r"\b" + re.escape(word) + r"s?\b", t):
            crit["want_mood"] = mood
            if word == "love":
                crit["terms"].extend(["love", "ballad", "romantic"])
            break
    for word, en in ENERGY_WORDS.items():
        if re.search(r"\b" + re.escape(word) + r"s?\b", t):
            crit["want_energy"] = en
            break
    for word, terms in TERM_MAP.items():
        if re.search(r"\b" + re.escape(word) + r"\b", t) or (word == "lovesong" and "love song" in t):
            for term in terms:
                if term not in crit["terms"]:
                    crit["terms"].append(term)
    return crit


def parse_request(text: str) -> dict:
    """Turn typed request text into segments plus flags (talk_light, bump, more_terms)."""
    raw = (text or "").strip()
    low = raw.lower()
    out = {"segments": [], "talk_light": False, "bump": False, "ok": True, "text": raw, "count": None}
    count_m = re.search(r"\b(\d{1,2})\s+(?:(?!\d)[a-z&'\-]+\s+){0,4}(?:songs?|tracks?)\b", low)
    if count_m:
        try:
            out["count"] = max(1, min(200, int(count_m.group(1))))
        except ValueError:
            pass

    if "less talk" in low or "keep dj lines light" in low or "keep lines light" in low or "lines light" in low:
        out["talk_light"] = True
    if re.search(r"\bbump\b", low) or "after this song" in low:
        out["bump"] = True

    more = re.findall(r"more\s+([a-z0-9'& ]+?)(?:\s*,\s*|\s+and\s+|$|\s+less\b|\s+keep\b)", low)
    out["more_terms"] = []
    for item in more:
        item = item.strip()
        if item in ("talk", "dj", "ads", "commercials"):
            continue
        for word in item.split():
            out["more_terms"].extend(TERM_MAP.get(word, [word]))

    m = re.search(r"fill\s+(\d+)\s*min(?:ute)?s?\s+with\s+(.+)", low)
    if m:
        minutes = int(m.group(1))
        rest = m.group(2)
        parts = re.split(r",?\s*\bthen\s+", rest, maxsplit=1)
        seg1 = _criteria_from_text(parts[0])
        seg1["minutes"] = minutes
        if out["more_terms"]:
            seg1["terms"] = list(dict.fromkeys(seg1["terms"] + out["more_terms"]))
        out["segments"].append(seg1)
        if len(parts) > 1:
            seg2 = _criteria_from_text(parts[1])
            seg2["minutes"] = 30
            out["segments"].append(seg2)
        return out

    if out["bump"] and not re.search(r"\bmore\b", low):
        seg = _criteria_from_text("upbeat bump")
        seg["minutes"] = None
        seg["single"] = True
        out["segments"].append(seg)
        return out

    crit = _criteria_from_text(raw)
    if out["more_terms"]:
        crit["terms"] = list(dict.fromkeys(crit["terms"] + out["more_terms"]))
    crit["minutes"] = None
    out["segments"].append(crit)
    if not crit["terms"] and not crit["want_mood"] and not crit["want_energy"]:
        out["ok"] = bool(out["talk_light"] or out["bump"] or "less talk" in low)
    return out


def _key_compatible(a_key: str, b_key: str) -> float:
    if not a_key or not b_key:
        return 0.0
    try:
        na = KEY_NOTES.index(a_key[:-3])
        nb = KEY_NOTES.index(b_key[:-3])
        mode_a, mode_b = a_key[-3:], b_key[-3:]
    except ValueError:
        return 0.0
    diff = min((na - nb) % 12, (nb - na) % 12)
    if diff == 0:
        return 1.0 if mode_a == mode_b else 0.8  # same or relative key
    if diff == 1 and mode_a == mode_b:
        return 0.5
    if diff == 7 and mode_a == mode_b:
        return 0.4
    return 0.0


def _track_text(track: dict, tags: dict | None) -> str:
    parts = [track.get("genre") or "", track.get("subcategory") or "", track.get("category") or "",
             track.get("title") or ""]
    if tags:
        parts += [tags.get("genre") or "", tags.get("mood") or "", tags.get("language") or ""]
    return " ".join(parts).lower()


def score_track(track: dict, analysis: dict | None, tags: dict | None, crit: dict,
                current_analysis: dict | None, recent_artists: set[str], played_ids: set[int],
                rng: random.Random) -> float | None:
    """Higher is better. None means the track is not allowed."""
    if track["id"] in played_ids:
        return None
    artist = (track.get("artist") or "").strip().lower()
    if artist and artist in recent_artists:
        return None
    text = _track_text(track, tags)
    score = rng.random() * 0.6
    terms = crit.get("terms") or []
    if terms:
        hits = sum(1.0 for term in terms if term in text)
        if hits == 0:
            score -= 2.0
        else:
            score += 3.0 * min(hits, 2)
    mood = (analysis or {}).get("mood") or (tags or {}).get("mood") or ""
    if crit.get("want_mood") and mood == crit["want_mood"]:
        score += 1.5
    if analysis and analysis.get("energy") is not None:
        e = float(analysis["energy"])
        if crit.get("want_energy") is not None:
            score += 2.5 * math.exp(-((e - crit["want_energy"]) ** 2) / 0.04)
        elif current_analysis and current_analysis.get("energy") is not None:
            ce = float(current_analysis["energy"])
            score += 1.2 * math.exp(-((e - ce) ** 2) / 0.06)
    if crit.get("beat_match", True) and analysis and current_analysis:
        bpm = analysis.get("bpm") or 0.0
        cbpm = current_analysis.get("bpm") or 0.0
        if bpm and cbpm and analysis.get("bpm_conf", 0) > 0.45 and current_analysis.get("bpm_conf", 0) > 0.45:
            score += 3.0 * math.exp(-abs(bpm - cbpm) / 8.0)
        score += 0.9 * _key_compatible(analysis.get("key") or "", current_analysis.get("key") or "")
    return score


def load_pool(library) -> dict:
    """Load the song pool once for a fill/build run (track list is big)."""
    analyses = library.analysis_map()
    tags = library.tags_map()
    items = []
    for tr in library.all_tracks():
        key = track_key(tr["id"], tr.get("path") or "")
        items.append((tr, analyses.get(key), tags.get(key), key,
                      (tr.get("artist") or "").strip().lower(), norm_title(tr.get("title") or "")))
    return {"items": items, "analyses": analyses, "played": library.recent_plays(limit=1000)}


def pick_next(library, settings: dict, crit: dict, current_track: dict | None,
              current_analysis: dict | None, exclude_ids: set[int],
              recent_artists: set[str], played_ids: set[int], rng: random.Random,
              recent_titles: set[str] | None = None, pool: dict | None = None) -> dict | None:
    if pool is None:
        pool = load_pool(library)
    items = pool["items"]
    mixing = settings.get("mixing", {})
    now = time.time()
    # play history windows: track, artist and title each have their own minutes limit
    repeat_minutes = max(0.0, float(mixing.get("repeat_minutes", 60) or 0))
    artist_minutes = max(0.0, float(mixing.get("artist_repeat_minutes", 30) or 0))
    title_minutes = max(0.0, float(mixing.get("title_repeat_minutes", 120) or 0))
    recent_artists = {(a or "").strip().lower() for a in recent_artists if a}
    played_ids = set(played_ids)
    recent_titles = {norm_title(t) for t in (recent_titles or set()) if t}
    max_window = max(repeat_minutes, artist_minutes, title_minutes) * 60.0
    for p in pool["played"]:
        age = now - (p.get("played_at") or 0.0)
        if age > max_window:
            break
        if repeat_minutes and age < repeat_minutes * 60:
            played_ids.add(p["track_id"])
        artist = (p.get("artist") or "").strip().lower()
        if artist_minutes and artist and age < artist_minutes * 60:
            recent_artists.add(artist)
        title = norm_title(p.get("title") or "")
        if title_minutes and title and age < title_minutes * 60:
            recent_titles.add(title)
    if current_track:
        played_ids.add(current_track["id"])
        artist = (current_track.get("artist") or "").strip().lower()
        if artist:
            recent_artists.add(artist)
        title = norm_title(current_track.get("title") or "")
        if title:
            recent_titles.add(title)
    best, best_score = None, None
    allowed = _allowed_filters(crit)
    for tr, an, tg, key, artist, title in items:
        if tr["id"] in exclude_ids or is_station_id_track(tr, settings):
            continue  # music only; IDs, liners and sweepers are handled separately
        if not _filter_ok(tr, allowed):
            continue
        if title in recent_titles:
            continue
        s = score_track(tr, an, tg, crit, current_analysis, recent_artists, played_ids, rng)
        if s is not None and (best_score is None or s > best_score):
            best, best_score = tr, s
    if best is None:
        # relax artist/title history if nothing fits, but still avoid the same track and excluded songs
        for tr, an, tg, key, artist, title in items:
            if tr["id"] in exclude_ids or is_station_id_track(tr, settings) or tr["id"] in played_ids:
                continue
            if not _filter_ok(tr, allowed):
                continue
            s = score_track(tr, an, tg, crit, current_analysis, set(), set(), rng)
            if s is not None and (best_score is None or s > best_score):
                best, best_score = tr, s
    return best


def _norm_set(values) -> set[str]:
    return {str(v).strip().lower() for v in (values or []) if str(v).strip()}


def _allowed_filters(crit: dict) -> tuple[set[str], set[str]]:
    """Return (categories, subcategories) filter sets. Empty set = no limit.

    The old single crit["category"] value is still accepted."""
    cats = _norm_set(crit.get("categories") or [])
    subs = _norm_set(crit.get("subcategories") or [])
    single = str(crit.get("category") or "").strip().lower()
    if single and single != "all categories":
        cats.add(single)
    cats.discard("all categories")
    subs.discard("all subcategories")
    return cats, subs


def _filter_ok(track: dict, allowed: tuple[set[str], set[str]]) -> bool:
    cats, subs = allowed
    cat = (track.get("category") or "").strip().lower()
    sub = (track.get("subcategory") or "").strip().lower()
    if cats and cat not in cats:
        return False
    if subs and sub not in subs:
        return False
    return True


def _station_id_filter(settings: dict | None) -> tuple[set[str], set[str]]:
    cfg = (settings or {}).get("station_ids") or {}
    cats = _norm_set(cfg.get("categories") or [])
    subs = _norm_set(cfg.get("subcategories") or [])
    cats.discard("all categories")
    subs.discard("all subcategories")
    return cats, subs


def _station_id_pre_filter(settings: dict | None) -> set[str]:
    cfg = (settings or {}).get("station_ids") or {}
    return _norm_set(cfg.get("pre_subcategories") or [])


def _is_pre_id_track(track: dict | None, pre_subs: set[str], settings: dict | None = None) -> bool:
    """True for a pre-ID clip: a title in a pre-ID subcategory that is also an ID-type song
    or sits in a selected station ID category. A normal music track with the same
    subcategory name is not treated as a pre-ID clip."""
    if not track or not pre_subs:
        return False
    if (track.get("subcategory") or "").strip().lower() not in pre_subs:
        return False
    if track.get("song_type") not in (0, None):
        return True
    cats, _subs = _station_id_filter(settings)
    if cats:
        return (track.get("category") or "").strip().lower() in cats
    return True


def is_station_id_track(track: dict | None, settings: dict | None = None) -> bool:
    """True for station IDs, liners and sweepers, before or after they play.

    Uses the RadioDJ song type (not a music track), the saved ID category /
    subcategory selection, and the insert flag as a last fallback."""
    if not track:
        return False
    if track.get("song_type") not in (0, None):
        return True
    if track.get("_is_id") or track.get("_added_by") == "id":
        return True
    if _is_pre_id_track(track, _station_id_pre_filter(settings), settings):
        return True
    cats, subs = _station_id_filter(settings)
    if cats or subs:
        return _filter_ok(track, (cats, subs))
    return False


def station_id_candidates(settings: dict, pool: dict) -> tuple[list[dict], list[dict]]:
    """Return (id_tracks, pre_id_tracks) for the saved station ID settings.

    Scans the pool once, so a queue fill does not walk 90,000 songs for each ID.
    """
    cats, subs = _station_id_filter(settings)
    pre_subs = _station_id_pre_filter(settings)
    ids: list[dict] = []
    pres: list[dict] = []
    for tr, _an, _tg, _key, _artist, _title in pool["items"]:
        if _is_pre_id_track(tr, pre_subs, settings):
            pres.append(tr)  # pre-ID clips are only used before a station ID
        elif (cats or subs) and _filter_ok(tr, (cats, subs)):
            ids.append(tr)
    return ids, pres


def _pick_from(cands: list[dict], exclude_ids: set[int], used_ids: list[int],
               rng: random.Random) -> dict | None:
    avail = [t for t in cands if t["id"] not in exclude_ids]
    if not avail:
        return None
    used = set(used_ids)
    fresh = [t for t in avail if t["id"] not in used]
    return rng.choice(fresh or avail)


def pick_station_id(settings: dict, exclude_ids: set[int], used_ids: list[int],
                    pool: dict, rng: random.Random,
                    cands: list[dict] | None = None) -> dict | None:
    """Pick one station ID / liner / sweeper from the selected category/subcategory pool."""
    if cands is None:
        cands = station_id_candidates(settings, pool)[0]
    return _pick_from(cands, exclude_ids, used_ids, rng)


def pick_pre_id(settings: dict, exclude_ids: set[int], used_ids: list[int],
                pool: dict, rng: random.Random,
                cands: list[dict] | None = None) -> dict | None:
    """Pick one clip from the pre-ID subcategories (plays right before a station ID)."""
    if cands is None:
        cands = station_id_candidates(settings, pool)[1]
    return _pick_from(cands, exclude_ids, used_ids, rng)


PRE_ID_CHANCE = 0.5  # default chance that a station ID plays with a pre-ID clip before it


def _pre_id_chance(settings: dict | None) -> float:
    """Chance (0.0 to 1.0) that a station ID pairs with a pre-ID clip, from the saved percent."""
    cfg = (settings or {}).get("station_ids") or {}
    try:
        pct = float(cfg.get("pre_chance", 50))
    except (TypeError, ValueError):
        pct = 50.0
    return max(0.0, min(100.0, pct)) / 100.0


def _append_id_with_pre(out: list[dict], cands: tuple[list[dict], list[dict]], exclude: set[int],
                        used_ids: list[int], rng: random.Random,
                        chance: float = PRE_ID_CHANCE) -> bool:
    """Add one station ID. At random, a pre-ID clip is added right before it.

    `chance` is the probability (0.0 to 1.0) of pairing a pre-ID clip with the ID.
    A pre-ID clip never plays alone and is never used as the station ID itself.
    Returns True when an ID was added.
    """
    id_cands, pre_cands = cands
    sid = _pick_from(id_cands, exclude, used_ids, rng)
    if not sid:
        return False
    pre = _pick_from(pre_cands, exclude, used_ids, rng) if rng.random() < chance else None
    if pre:
        pre_item = dict(pre)
        pre_item["_locked"] = False
        pre_item["_added_by"] = "id"
        pre_item["_is_id"] = True
        pre_item["_is_pre_id"] = True
        out.append(pre_item)
        used_ids.append(pre["id"])
    id_item = dict(sid)
    id_item["_locked"] = False
    id_item["_added_by"] = "id"
    id_item["_is_id"] = True
    out.append(id_item)
    used_ids.append(sid["id"])
    return True


def append_with_station_ids(queue: list[dict], new_tracks: list[dict], settings: dict,
                            pool: dict, rng: random.Random | None = None) -> list[dict]:
    """Append new songs and add station IDs every X songs.

    Existing queue tracks keep their order and state: locked songs, hand-added
    or moved IDs, and removed IDs are left as they are. The count continues
    from the songs after the last station ID already in the queue.
    """
    rng = rng or random.Random()
    cfg = settings.get("station_ids") or {}
    try:
        every = max(1, min(100, int(cfg.get("every", 3))))
    except (TypeError, ValueError):
        every = 3
    enabled = bool(cfg.get("enabled"))
    out = list(queue)
    since = 0
    for t in reversed(out):
        if is_station_id_track(t, settings):
            break
        since += 1
    exclude = {t["id"] for t in out}
    used_ids = [t["id"] for t in out if is_station_id_track(t, settings)]
    if not new_tracks:
        return out
    cands: tuple[list[dict], list[dict]] | None = None
    pre_chance = _pre_id_chance(settings)

    def add_id() -> bool:
        nonlocal cands
        if cands is None:
            cands = station_id_candidates(settings, pool)
        return _append_id_with_pre(out, cands, exclude, used_ids, rng, chance=pre_chance)

    # the songs at the tail already have X songs since the last ID (for example
    # after a manual ID removal): put the ID right after them, before new songs
    if enabled and since >= every:
        if add_id():
            since = 0
    for tr in new_tracks:
        item = dict(tr)
        out.append(item)
        if is_station_id_track(item, settings):
            since = 0
            continue
        since += 1
        if enabled and since >= every:
            if add_id():
                since = 0
    return out


def track_length(track: dict, analysis: dict | None) -> float:
    for v in ((analysis or {}).get("duration"), track.get("duration")):
        if v:
            return float(v)
    return 210.0


def build_queue(library, settings: dict, parsed: dict, current_track: dict | None,
                current_analysis: dict | None, exclude_ids: set[int] | None = None,
                max_songs: int = 200, count: int | None = None,
                pool: dict | None = None) -> list[dict]:
    """Pick songs for the parsed request. Returns track dicts in play order."""
    rng = random.Random()
    if pool is None:
        pool = load_pool(library)
    analyses = pool["analyses"]
    exclude = set(exclude_ids or set())
    queue: list[dict] = []
    recent_artists: set[str] = set()
    recent_titles: set[str] = set()
    played_ids: set[int] = set()
    current = current_track
    cur_an = current_analysis
    if current:
        played_ids.add(current["id"])
    segments = parsed.get("segments") or []
    total_target = count if count is not None else parsed.get("count")
    try:
        total_target = max(1, min(200, int(total_target))) if total_target is not None else None
    except (TypeError, ValueError):
        total_target = None
    for seg in segments:
        minutes = seg.get("minutes")
        budget = (minutes or 30) * 60.0
        used = 0.0
        single = bool(seg.get("single"))
        seg_target = seg.get("songs")
        if seg_target is None and total_target is not None and len(segments) == 1:
            seg_target = total_target
        if seg_target is not None:
            try:
                seg_target = max(1, min(200, int(seg_target)))
            except (TypeError, ValueError):
                seg_target = None
        picked_for_seg = 0
        while len(queue) < max_songs:
            if seg_target is not None and picked_for_seg >= seg_target:
                break
            tr = pick_next(library, settings, seg, current, cur_an, exclude, recent_artists,
                           played_ids, rng, recent_titles, pool=pool)
            if tr is None:
                break
            queue.append(tr)
            picked_for_seg += 1
            exclude.add(tr["id"])
            played_ids.add(tr["id"])
            artist = (tr.get("artist") or "").strip().lower()
            recent_artists.add(artist)
            recent_titles.add(norm_title(tr.get("title") or ""))
            key = track_key(tr["id"], tr["path"])
            cur_an = analyses.get(key) or cur_an
            current = tr
            dur = track_length(tr, analyses.get(key))
            used += dur
            if single or (seg_target is None and used >= budget):
                break
    return queue
