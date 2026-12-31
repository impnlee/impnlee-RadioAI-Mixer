"""AI DJ lines and neural text-to-speech.

Line writing: built-in fast punny template generator. If a local Ollama server
is configured and running, it is asked first and the template is the fallback.

TTS engines (both run offline on CPU, no GPU, in the background while the
current song plays):
- Kokoro (kokoro-onnx): best sounding voice, ~80M parameter neural model.
  Loads once (about 1-2 s, ~300 MB RAM), then about 1-3 s per line on CPU.
  Default engine.
- Piper (piper-tts): very fast, small, natural voice. About 0.2-0.5 s per line.
  Good backup and good for weaker machines.

Windows built-in SAPI is not used. If neither engine is ready (model files
missing), the DJ line is shown as text only and no voice is played.
"""
from __future__ import annotations

import hashlib
import io
import json
import queue
import random
import re
import threading
import urllib.request
import wave
from pathlib import Path
from typing import Callable

from .config import DATA_DIR, VOICE_DIR

CACHE_DIR = DATA_DIR / "ai"
TTS_DIR = DATA_DIR / "tts"
KOKORO_DIR = TTS_DIR / "kokoro"
PIPER_DIR = TTS_DIR / "piper"
KOKORO_MODEL = KOKORO_DIR / "kokoro-v1.0.onnx"
KOKORO_VOICES = KOKORO_DIR / "voices-v1.0.bin"

KOKORO_VOICES_LIST = [
    "af_heart", "af_bella", "af_nicole", "af_sarah", "af_sky",
    "am_michael", "am_fenrir", "am_puck", "am_echo",
    "bf_emma", "bf_isabella", "bm_george", "bm_lewis",
]
ENGINE_LABELS = {
    "mix": "Mix Kokoro + Piper (random engine and voice)",
    "kokoro": "Kokoro (best quality)",
    "piper": "Piper (fast, light)",
}

WORDPLAY = {
    "love": ["All you need is {title} — {artist} has plenty to go around!"],
    "night": ["The night is young and {artist} is driving it with {title}!"],
    "heart": ["Take heart — {artist} is here with {title}!"],
    "fire": ["This one is {title} by {artist} — and it's getting hot in here!"],
    "dance": ["Clear the floor, {artist} wants a dance with {title}!"],
    "dream": ["Don't sleep on this one — {artist} with {title}!"],
    "rain": ["Looks like rain, but {artist} brings the sunshine with {title}!"],
    "sun": ["Here comes the sun with {artist} and {title}!"],
    "baby": ["Baby, it's {artist} with {title} — and it sounds so good!"],
    "good": ["Feeling good? {artist} with {title} keeps it going!"],
    "time": ["It's time for {artist} and {title}!"],
    "stay": ["Stay right there — {artist} with {title} on {station}!"],
    "run": ["Don't run away — {artist} with {title} keeps it going!"],
    "fly": ["Let's fly — {artist} takes us up with {title}!"],
    "home": ["Welcome home — here's {artist} with {title}!"],
    "money": ["No money needed for {artist} and {title}!"],
    "back": ["We're back with more — that was {artist} and {title}!"],
    "wild": ["It's getting wild with {artist} and {title}!"],
}
GENERIC = [
    "That was {artist} with {title} — stick around!",
    "You just heard {artist} and {title}, right here on {station}!",
    "{artist} with {title} — thanks for listening to {station}!",
    "That was {title} by {artist} — here's more music on {station}!",
    "You heard {artist} with {title} on {station} — keep it locked!",
    "{artist} and {title} — what a track! Stay with us on {station}!",
    "That was {artist} and {title} — don't go anywhere!",
    "Here's {artist} and {title}, right here on {station}!",
    "{artist} says hello, and {title} says it louder!",
    "Turn it up — {artist} with {title}, here on X FM Naga!",
    "No need to tune around — {artist} brings you {title} right here on X FM Naga!",
    "{title} by {artist} — sounding good on {station}!",
    "Let's keep the good vibes rolling — {artist} with {title}!",
    "Catch {artist} and {title} on X FM Naga!",
]
LOCAL = [
    "Kumusta, Naga City! {artist} with {title}, right here on {station}!",
    "From Naga City to the whole Bicol Region — {artist} and {title} on X FM Naga!",
    "Bicol's soundtrack keeps going — {artist} with {title}, here on X FM Naga!",
    "Whether you're in Naga City or anywhere in Bicol, {artist} with {title} on X FM Naga!",
    "Straight from Naga City, Philippines — {artist} with {title} on {station}!",
    "Here's a shout to our listeners across Bicol — {artist} with {title} on X FM Naga!",
]
LIGHT = [
    "{artist} with {title}, on X FM Naga!",
    "Here's {artist} with {title}.",
    "{title}, by {artist}.",
    "More music — {artist}, {title}.",
]
STATION = "X FM Naga, Philippines"

# Filipino (Tagalog) lines. Used when the chosen voice is a Filipino voice.
GENERIC_FIL = [
    "Ang {artist} kasama ang {title} — dito lang sa {station}!",
    "Bagong kanta mula sa {artist} — {title}, dito sa {station}!",
    "{artist} at {title} — salamat sa pakikinig sa {station}!",
    "{title} mula sa {artist} — pakinggan mo 'yan sa {station}!",
    "Tumugtog ang {artist} ng {title} — huwag kang aalis, ha!",
    "Isa pang magandang kanta — {artist}, {title}, dito sa {station}!",
    "Kumusta? Ang {artist} ang may handog na {title} ngayon!",
    "Tara, pakinggan natin ang {artist} at ang {title} dito sa X FM Naga!",
    "Lakasan mo na ang volume — {artist} at {title}, dito sa {station}!",
    "Narito na ang {artist} at ang {title} — dito lang sa {station}!",
    "Heto na ang {title} mula sa {artist} — itodo na natin!",
    "Walang tulugan — {artist} at {title} sa {station}!",
    "Una sa lista natin ngayon — {artist} at {title}!",
    "Pakinggan natin muli ang {artist} — {title}, dito sa {station}!",
    "Ang galing ng {artist}, ano? Heto pa ang {title}!",
    "Para sa inyong lahat — {artist} at {title} sa {station}!",
    "Heto na ang kasunod — {title} ng {artist}!",
    "Tugtog na ng {artist} — {title}, dito sa {station}!",
    "Bago mag-break, heto muna ang {artist} at {title}!",
    "Hindi mawawala ang {artist} — {title} sa {station}!",
    "Sino ang mahilig sa {artist}? Heto ang {title}!",
    "Ang {title} ng {artist} — isa sa mga paborito natin!",
    "Tara't sumabay sa {artist} at {title}!",
    "Pasok na ang {artist} — {title}, dito sa {station}!",
    "Isang solid na kanta — {artist}, {title}, dito sa {station}!",
    "Huwag lumipat ng istasyon — {artist} at {title} ang kasunod!",
    "Ang {artist} muna — {title}, dito sa {station}!",
    "Napakaganda ng {title} ng {artist} — pakinggan natin!",
    "Mula sa {artist} — {title}, para sa inyo!",
    "Eto na, {artist} at {title} — dito sa {station}!",
]
LOCAL_FIL = [
    "Kumusta, Naga City! Ang {artist} kasama ang {title}, dito sa {station}!",
    "Mula sa Naga City hanggang buong Bicol Region — {artist} at {title} sa X FM Naga!",
    "Tuloy lang ang saya sa Bicol — {artist} at {title}, dito sa X FM Naga!",
    "Mapa-Naga City ka man o saanman sa Bicol, {artist} at {title} ang tugtog ngayon sa X FM Naga!",
    "Direkta mula sa Naga City, Pilipinas — {artist} at {title} sa {station}!",
    "Para sa lahat ng tagapakinig sa Bicol — {artist} at {title} sa X FM Naga!",
    "Naga City, ito ang {artist} at {title} para sa inyo!",
    "Bicol pride! Pakinggan ang {artist} at {title} dito sa X FM Naga!",
    "Sa mga taga-Naga at buong Bicol — {artist} at {title} ang handog namin!",
    "Umaga, hapon, o gabi man sa Naga City — {artist} at {title} sa X FM Naga!",
    "Salamat sa lahat ng nakikinig sa Naga City — {artist} at {title} ang kasunod!",
    "Mula Naga hanggang Legazpi — {artist} at {title} sa X FM Naga!",
]
LIGHT_FIL = [
    "{artist}, {title}, dito sa X FM Naga!",
    "Narito ang {artist} kasama ang {title}.",
    "{title}, ng {artist}.",
    "Isa pang kanta — {artist}, {title}.",
    "Ang {artist} — {title}!",
    "{title} — {artist}, sa X FM Naga!",
    "Heto ang {artist}, {title}.",
    "Tugtog: {artist}, {title}.",
]

# Filipino puns on song titles and artist names (wordplay, not a direct translation).
FIL_TITLE_PUNS = {
    "puso": ["Pusong nasaktan? Ang {artist} at {title} ang gamot — dito sa {station}!",
             "Puso para sa puso — {artist} at {title}, dito sa {station}!"],
    "pagibig": ["Pag-ibig nga naman! {artist} at {title} ang sagot ng {station}.",
                "Pag-ibig ang tema — {artist} at {title}, dito sa {station}!"],
    "ibig": ["Ibig sabihin, mahal ka namin — heto ang {artist} at {title}!",
             "Ibig mo bang malaman? {artist} at {title} ang sagot!"],
    "mahal": ["Mahal na mahal namin kayo — {artist} at {title}, dito sa {station}!",
              "Mahal? Mura lang ang pagmamahal — {artist} at {title} ang handog namin!"],
    "sinta": ["Sinta, ito ang {artist} at {title} para sa 'yo!",
              "O sinta, pakinggan mo ang {title} ng {artist}!"],
    "gabi": ["Gabing gising ang {station} — {artist} at {title}!",
             "Magandang gabi! {artist} at {title}, dito sa {station}!"],
    "araw": ["Araw-araw, may {artist} at {title} sa {station}!",
             "Buong araw na saya — {artist} at {title}!"],
    "ulan": ["Kahit umulan, tuloy ang {artist} at {title} sa {station}!",
             "Ulan man o init, {artist} at {title} ang kasama ninyo!"],
    "init": ["Init na init — {artist} at {title} ang pampalamig... o pampainit?",
             "Ang init! {artist} at {title} ang sagot sa {station}!"],
    "lamig": ["Lamig ng gabi — {artist} at {title} ang yakap sa inyo!"],
    "sayaw": ["Sayaw na, walang mahiyain — {artist} at {title}!",
              "Sayaw tayo! {artist} at {title}, dito sa {station}!"],
    "kanta": ["Kantang tatak sa puso — {artist} at {title}!",
              "Isang kanta para sa inyo — {artist}, {title}!"],
    "buhay": ["Buhay nga naman — {artist} at {title}, dito sa {station}!",
              "Buhay at kanta — {artist} at {title} ang tema natin ngayon!"],
    "luha": ["Tuyuin na ang luha — {artist} at {title} ang kasama mo!",
             "May luha man, tuloy ang kanta — {artist} at {title}!"],
    "ngiti": ["Ngiti lang, ha! {artist} at {title} ang hatid namin!",
              "Ngiti ngayon, kanta mamaya — {title} ng {artist}!"],
    "pangarap": ["Pangarap mo rin ba? {artist} at {title} ang kasama mo!",
                 "Pangarap lang? Gawin nating totoo — {artist} at {title}!"],
    "tulog": ["Wag ka pang matulog — {artist} at {title} muna!",
              "Tulog na? Hindi pa! {artist} at {title} sa {station}!"],
    "gising": ["Gising na, gising na! {artist} at {title} ang tawag sa 'yo!",
               "Gising pa? Heto ang {artist} at {title}!"],
    "hangin": ["Parang hangin ang {artist} at {title} — dito sa {station}!",
               "Hangin sa gabi — {artist} at {title}!"],
    "dagat": ["Parang dagat ang alon ng {title} ng {artist}!",
              "Dagat ng emosyon — {artist} at {title}!"],
    "bituin": ["Makinang na bituin — {artist} at {title}, dito sa {station}!",
               "Bituin ka, {artist} — {title}, dito sa {station}!"],
    "pasko": ["Pasko na naman! Regalo namin sa inyo — {artist} at {title}!",
              "Paskong saya — {artist} at {title}, dito sa {station}!"],
    "saya": ["Saya ng gabi! {artist} at {title}, dito sa {station}!",
             "Saya lang ang usapan — {artist} at {title}!"],
    "lungkot": ["Lungkot? Ipagpag mo 'yan sa {artist} at {title}!",
                "Lungkot man, may kanta — {artist} at {title}!"],
    "bahay": ["Sa bahay lang? {artist} at {title} ang kasama mo!",
              "Uwi na sa bahay, dala ang {artist} at {title}!"],
    "daan": ["Sa daan, kasama ang {artist} at {title}!",
             "Daan-daan na, {title} ng {artist} pa rin ang paborito!"],
    "paalam": ["Paalam na? Hindi pa! {artist} at {title} sa {station}!",
               "Paalam muna sa lungkot — {artist} at {title} ang kasunod!"],
    "bakit": ["Bakit nga ba? Tanong ng {artist} sa {title} — sagot: dahil maganda!",
              "Bakit? E, kasi maganda ang {title} ng {artist}!"],
    # English title words sung by the Filipino voice still get Filipino wordplay.
    "love": ["Love? Pag-ibig! {artist} at {title} ang kanta ng puso.",
             "Love na love namin kayo — {artist} at {title} sa {station}!"],
    "heart": ["Heart na heart ang {artist} at {title} — dito sa {station}!",
              "Pusong malambing — {artist} at {title}!"],
    "night": ["Night na, gabi na — {artist} at {title} ang kasama mo!",
              "Walang tulugan tonight — {artist} at {title} sa {station}!"],
    "rain": ["Ulan pa rin? Tuloy ang {artist} at {title} sa {station}!"],
    "fire": ["Apoy! Init na init ang {artist} at {title}!"],
    "dance": ["Sayaw na! {artist} at {title}, dito sa {station}!"],
    "dream": ["Pangarap lang? Heto na ang {artist} at {title}!"],
    "baby": ["Baby, pakinggan mo ang {artist} at {title}!",
             "Baby pa ba o bata? Heto ang {artist} at {title}!"],
    "sun": ["Araw ng saya — {artist} at {title} ang pampasigla!"],
    # Common OPM and English title words.
    "ikaw": ["Ikaw? Ikaw talaga ang tema ng {artist} sa {title} — dito sa {station}!",
             "Ikaw ang dahilan — {artist} at {title}, dito sa {station}!"],
    "ako": ["Ako naman ang bahala — {artist} at {title} ang tugtog!"],
    "tayo": ["Tayo lang? Tayo nang lahat — {artist} at {title}, dito sa {station}!"],
    "sana": ["Sana? Sana all — {artist} at {title} ang handog namin!"],
    "buwan": ["Buwan ng gabi — {artist} at {title}, dito sa {station}!"],
    "muli": ["Muli nating pakinggan — {artist} at {title}!"],
    "kahit": ["Kahit ano pa, {artist} at {title} ang kasama mo!"],
    "hindi": ["Hindi ka nag-iisa — {artist} at {title}, dito sa {station}!"],
    "dahil": ["Dahil sa {artist}, heto ang {title}!"],
    "habang": ["Habang may kanta, may {artist} at {title}!"],
    "tanging": ["Tanging ikaw? Tanging kanta — {artist} at {title}!"],
    "sandali": ["Isang sandali lang — {artist} at {title}!"],
    "panahon": ["Panahon ng kanta — {artist} at {title} sa {station}!"],
    "alala": ["Alaala ng nakaraan — {artist} at {title}!"],
    "memory": ["Memory na memory — {artist} at {title} sa {station}!"],
    "girl": ["Girl, pakinggan mo ang {artist} at {title}!"],
    "time": ["Time na para sa {artist} at {title} — dito sa {station}!"],
    "life": ["Life na life — {artist} at {title} sa {station}!"],
    "song": ["Song na song — {artist} at {title}!"],
    "world": ["World ng kanta — {artist} at {title}!"],
    "again": ["Again? Muli! {artist} at {title}, dito sa {station}!"],
    "eyes": ["Mata sa mata — {artist} at {title}!"],
    "good": ["Good na good — {artist} at {title} sa {station}!"],
    "slow": ["Slow lang tayo — {artist} at {title}!"],
}

# Filipino puns on artist names. Keys are lowercase parts of the artist name.
FIL_ARTIST_PUNS = {
    "eraserheads": ["Eraserheads? Eraser mo na ang lungkot — heto ang {title}!",
                    "Eraserheads — parang lapis, may {title} na pantanggal ng lungkot!"],
    "apo hiking society": ["Apo Hiking Society? Apo sa pagmamahal — {title} ang alay!",
                           "Apo? Kami ang humihiling — pakinggan ang {title}!"],
    "parokya ni edgar": ["Parokya ni Edgar? Parokya namin kayo sa {station} — heto ang {title}!",
                         "Parokya ni Edgar — eksena na ng {title}!"],
    "kamikazee": ["Kamikazee? Muntik nang sumabog sa saya — {title}!"],
    "bamboo": ["Bamboo? Tuhod-kay-bamboo, tuwid ang tugtog — {title}!"],
    "rivermaya": ["Rivermaya? Ilog ng musika — heto ang {title}!"],
    "ben&ben": ["Ben&Ben? Benepisyo ng lahat ang {title}!"],
    "sb19": ["SB19? A't S na, B at 19 — heto ang {title}!"],
    "moira": ["Moira? Moira nang pag-ibig — pakinggan ang {title}!"],
    "regine": ["Regine? Regine talaga ang boses — heto ang {title}!"],
    "sarah g": ["Sarah G? Sarah lahat ng galing — {title} na!"],
    "gary v": ["Gary V? Gary V na, Gary V pa — heto ang {title}!"],
    "jose mari chan": ["Jose Mari Chan? Pasko na naman — heto ang {title}!"],
    "silent sanctuary": ["Silent Sanctuary? Tahimik pero malakas ang dating — {title}!"],
    "december avenue": ["December Avenue? Disyembre na, {title} na!"],
    "this band": ["This Band? Ito na ang banda — {title}!"],
    "sugarfree": ["Sugarfree? Matamis pa rin ang {title}, walang asukal!"],
    "gloc-9": ["Gloc-9? Gloc na, 9 pa — heto ang {title}!"],
    "up dharma down": ["Up Dharma Down? Pataas ang tugtog — {title}!"],
    "sponge cola": ["Sponge Cola? Sobrang lambot ng {title}!"],
    "moonstar88": ["Moonstar88? Buwan at bituin — heto ang {title}!"],
    "juan karlos": ["Juan Karlos? Juan lang ang tanging — {title}!"],
    "lola amour": ["Lola Amour? Lola, may pag-ibig pa! — {title}!"],
    "kz tandingan": ["KZ? KZ ang galing — heto ang {title}!"],
}


def filipino_puns(artist: str, title: str) -> list[str]:
    """Filipino pun lines that fit words in the song title or the artist name."""
    out: list[str] = []
    words = set(re.findall(r"[a-z]+", (title or "").lower()))
    for key, lines in FIL_TITLE_PUNS.items():
        if key in words:
            out.extend(lines)
    artist_low = (artist or "").lower()
    for key, lines in FIL_ARTIST_PUNS.items():
        if key in artist_low:
            out.extend(lines)
    return list(dict.fromkeys(out))


# Mood lines: energetic lines for upbeat songs, soft lines for slow songs.
ENERGY = [
    "Turn it up! {artist} with {title}, here on {station}!",
    "Let's go! {artist} is bringing the heat with {title}!",
    "Get on your feet — {artist} and {title} on {station}!",
    "This one is loud and proud — {artist} with {title}!",
    "Feel the beat! {artist} with {title}, right here on {station}!",
    "Wake up the speakers — {artist} and {title} on {station}!",
    "Hands up! {artist} and {title}, keeping the party going on {station}!",
    "More energy coming — {artist} with {title}!",
    "Let's keep it pumping — {artist} and {title}, here on {station}!",
    "Feel-good and full of energy — {artist} with {title} on {station}!",
]
CHILL = [
    "Take it slow — {artist} with {title}, here on {station}.",
    "Relax and unwind with {artist} and {title} on {station}.",
    "Ease into the night — {artist} and {title}, right here on {station}.",
    "Soft and smooth — {artist} with {title}, here on {station}.",
    "Breathe easy and enjoy {artist} with {title}.",
    "A little calm for your day — {artist} and {title} on {station}.",
    "Let the music soothe you — {artist} with {title}.",
    "Slow down and stay a while — {artist} and {title} on {station}.",
    "Easy does it — {artist} with {title}, here on {station}.",
    "Peaceful and gentle — {artist} and {title} on {station}.",
]
ENERGY_FIL = [
    "Tara na, gisingin natin ang gabi! Ang {artist} kasama ang {title}, dito sa {station}!",
    "Itodo na natin — {artist} at {title}, dito sa {station}!",
    "Lakasan pa natin ang volume — {artist} at {title} sa {station}!",
    "Sige, sayaw na! Ang {artist} ang may {title}, dito sa {station}!",
    "Init na init — {artist} at {title}, dito sa {station}!",
    "Heto na ang malakas na tugtog — {artist} kasama ang {title} sa {station}!",
    "Boom! {artist} at {title} — pumailanlang ang bahay!",
    "Nakakahiya naman kung uupo ka lang — {artist} at {title} na!",
    "Birit na 'to — {artist} at {title} sa {station}!",
    "Party party! {artist} at {title}, dito sa {station}!",
    "Huwag mahiya, sumayaw na sa {artist} at {title}!",
    "Buong lakas! {artist} at {title} sa {station}!",
]
CHILL_FIL = [
    "Dahan-dahan lang — ang {artist} kasama ang {title}, dito sa {station}.",
    "Relax lang tayo — pakinggan natin ang {artist} at ang {title} sa {station}.",
    "Isang malambing na kanta — {artist} at {title}, dito sa {station}.",
    "Pahinga muna — ang {artist} ang may {title} para sa iyo.",
    "Kalmado lang — {artist} at {title}, dito sa {station}.",
    "Humanda sa isang banayad na tugtog — {artist} kasama ang {title} sa {station}.",
    "Tahimik na gabi, {artist} at {title} — dito sa {station}.",
    "Tikman natin ang lungkot at saya — {artist}, {title}.",
    "Banayad lang, parang hangin — {artist} at {title}.",
    "Sakit sa puso? {artist} at {title} ang yakap sa iyo.",
    "Lambing ng gabi — {artist} at {title}, dito sa {station}.",
    "Slow motion muna — {artist} at {title} sa {station}.",
]


def line_mood(energy=None, mood: str = "", bpm=None) -> str:
    """Return 'energy' for upbeat songs, 'chill' for slow songs, '' when not clear."""
    e = None
    try:
        if energy is not None and energy != "":
            e = max(0.0, min(1.0, float(energy)))
    except (TypeError, ValueError):
        e = None
    m = str(mood or "").strip().lower()
    try:
        b = float(bpm) if bpm not in (None, "") else None
    except (TypeError, ValueError):
        b = None
    if e is not None:
        if e >= 0.62:
            return "energy"
        if e <= 0.40:
            return "chill"
    if m == "upbeat":
        return "energy"
    if m in ("chill", "moody"):
        return "chill"
    if b is not None and b > 0:
        if b >= 118:
            return "energy"
        if b <= 90:
            return "chill"
    return ""


def is_filipino_voice(engine: str, voice: str) -> bool:
    """True when the voice is a Filipino / Tagalog voice (Piper tl_PH or fil / tagalog names)."""
    if str(engine or "").lower() == "kokoro":
        return False
    v = str(voice or "").strip().lower()
    return v.startswith(("tl_", "fil_")) or "filipino" in v or "tagalog" in v


def _clean(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").strip())


def _strip_parenthetical(text: str) -> str:
    """Remove spoken asides such as '(Outro)', '[Live]' or '(Remix)' from names."""
    text = re.sub(r"\([^)]*\)|\[[^\]]*\]", " ", text or "")
    text = re.sub(r"\s+", " ", text).strip(" -–—:,;")
    return text


def template_line_ex(artist: str, title: str, light: bool = False, rng: random.Random | None = None,
                     avoid: str | None = None, avoid_template: str | None = None,
                     lang: str = "en", vibe: str = "") -> tuple[str, str]:
    """Make a DJ line and return (line, template). Avoids the last template when possible.

    lang "fil" gives Filipino (Tagalog) lines; anything else gives English lines.
    vibe "energy" gives energetic lines for upbeat songs, "chill" gives slow,
    relaxed lines for slow songs, "" uses the general lines.
    """
    filipino = str(lang or "en").lower() in ("fil", "tl", "filipino", "tagalog")
    vibe = str(vibe or "").strip().lower()
    artist = _strip_parenthetical(_clean(artist)) or ("paborito mong artist" if filipino else "your favourite artist")
    title = _strip_parenthetical(_clean(title)) or ("itong kanta" if filipino else "this track")
    rng = rng or random
    mood_pool = None
    if vibe == "energy":
        mood_pool = ENERGY_FIL if filipino else ENERGY
    elif vibe == "chill":
        mood_pool = CHILL_FIL if filipino else CHILL
    if filipino:
        if light:
            pool = LIGHT_FIL
        else:
            puns = filipino_puns(artist, title)
            pick = rng.random()
            if pick < 0.25:
                pool = LOCAL_FIL
            elif puns and pick < 0.70:
                pool = puns  # Filipino title / artist puns when the song gives us one
            else:
                pool = mood_pool or GENERIC_FIL
    elif light:
        pool = LIGHT
    elif rng.random() < 0.25:
        pool = LOCAL  # about every fourth line has a Naga City / Bicol Region shout-out
    elif mood_pool:
        pool = mood_pool
    else:
        words = re.findall(r"[a-z]+", title.lower())
        matched = [line for w in words if w in WORDPLAY for line in WORDPLAY[w]]
        pool = matched or GENERIC
    choices = [tpl for tpl in pool if tpl != avoid_template] or pool
    line = ""
    chosen = choices[0]
    station = "X FM Naga" if filipino else STATION
    for _ in range(6):
        chosen = rng.choice(choices)
        line = chosen.format(artist=artist, title=title, station=station)
        if line != avoid:
            break
    return line, chosen


def template_line(artist: str, title: str, light: bool = False, rng: random.Random | None = None,
                  avoid: str | None = None, avoid_template: str | None = None,
                  lang: str = "en", vibe: str = "") -> str:
    """Make a DJ line. Each call picks a new phrase; avoid is the previous line if any."""
    return template_line_ex(artist, title, light, rng, avoid, avoid_template, lang, vibe)[0]


def ollama_line(artist: str, title: str, next_title: str, url: str, model: str, timeout: float = 6.0,
                lang: str = "en", vibe: str = "") -> str | None:
    """Ask a local Ollama model for a short DJ line. Returns None on any failure."""
    if not url or not model:
        return None
    artist = _strip_parenthetical(_clean(artist)) or "your favourite artist"
    title = _strip_parenthetical(_clean(title)) or "this track"
    next_title = _strip_parenthetical(_clean(next_title)) or "this track"
    filipino_line = str(lang or "en").lower() in ("fil", "tl", "filipino", "tagalog")
    language = ("Write the line in Filipino (Tagalog or Taglish), natural for a radio DJ in Naga City, "
                "not a direct translation. Use a playful Filipino pun (wordplay) on the song title "
                "or artist name. "
                if filipino_line else "")
    vibe_key = str(vibe or "").strip().lower()
    feel = ("The song is upbeat: make the line energetic, lively and full of energy. "
            if vibe_key == "energy" else
            "The song is slow: make the line calm, slow, relaxed and chill. "
            if vibe_key == "chill" else "")
    prompt = (
        "You are a fun radio DJ on X FM Naga, Philippines. Write one short spoken DJ line, "
        "maximum 18 words, with a light pun on the song title or artist name. "
        f"Song just played: {artist} - {title}. Next song: {next_title}. "
        "Name the station only as 'X FM Naga' (or 'X FM Naga, Philippines'); "
        "never mention other stations or brands. "
        "About every fourth line, add a warm mention of Naga City or the Bicol Region. "
        + language + feel +
        "Reply with the spoken line only, no quotes, no slogan."
    )
    body = json.dumps({"model": model, "prompt": prompt, "stream": False, "options": {"temperature": 0.8}}).encode()
    req = urllib.request.Request(f"{url.rstrip('/')}/api/generate", data=body, headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8", "replace"))
        line = _clean(data.get("response", "")).strip('"\' ')
        return line if 3 <= len(line) <= 220 else None
    except Exception:
        return None


# ---------------------------------------------------------------- TTS engines
def list_piper_voices() -> list[str]:
    try:
        return sorted(p.stem for p in PIPER_DIR.glob("*.onnx"))
    except Exception:
        return []


def tts_status() -> dict:
    """Which engines and voices are installed on disk."""
    return {
        "kokoro_ready": KOKORO_MODEL.exists() and KOKORO_VOICES.exists(),
        "piper_ready": len(list_piper_voices()) > 0,
        "piper_voices": list_piper_voices(),
    }


def resolve_voice(cfg: dict) -> tuple[str, str]:
    """Return the fixed (engine, voice) from settings, falling back to an installed engine."""
    st = tts_status()
    engine = str(cfg.get("engine", "kokoro") or "kokoro").lower()
    if engine == "mix":
        # deterministic fallback for old cached lines or previews; new lines use pick_voice()
        engine = "kokoro" if st["kokoro_ready"] else "piper"
    voice = (cfg.get("voice_name") if engine == "kokoro" else cfg.get("piper_voice")) or ""
    if engine == "kokoro" and not st["kokoro_ready"]:
        if st["piper_ready"]:
            engine = "piper"
        else:
            return engine, ""
    if engine == "piper":
        voices = st["piper_voices"]
        if not voices:
            if st["kokoro_ready"]:
                engine = "kokoro"
            else:
                return engine, ""
        elif voice not in voices:
            voice = voices[0]
    if engine == "kokoro" and voice not in KOKORO_VOICES_LIST:
        voice = "af_heart"
    return engine, voice


def pick_voice(cfg: dict, rng: random.Random | None = None) -> tuple[str, str]:
    """Pick (engine, voice) for one DJ line.

    In mix mode Kokoro and Piper are chosen at random (50/50 when both are
    installed), then a random installed voice for that engine. In Kokoro-only
    or Piper-only mode a random voice of that engine is used when the
    random_voice setting is on; otherwise the fixed voice from settings is used.
    """
    rng = rng or random
    engine = str(cfg.get("engine", "kokoro") or "kokoro").lower()
    if engine != "mix":
        if cfg.get("random_voice"):
            st = tts_status()
            if engine == "kokoro" and st["kokoro_ready"]:
                return "kokoro", rng.choice(KOKORO_VOICES_LIST)
            if engine == "piper" and st["piper_voices"]:
                return "piper", rng.choice(st["piper_voices"])
        return resolve_voice(cfg)
    st = tts_status()
    engines = []
    if st["kokoro_ready"]:
        engines.append("kokoro")
    if st["piper_voices"]:
        engines.append("piper")
    if not engines:
        return "kokoro", ""
    chosen = rng.choice(engines)
    if chosen == "kokoro":
        return "kokoro", rng.choice(KOKORO_VOICES_LIST)
    return "piper", rng.choice(st["piper_voices"])


class _TTS:
    """Holds loaded models in the worker thread; loads each model once."""

    def __init__(self) -> None:
        self._kokoro = None
        self._piper = None
        self._piper_name: str | None = None
        self._lock = threading.RLock()
        self.loaded: tuple[str, str] | None = None

    def _load_kokoro(self):
        if self._kokoro is None:
            from kokoro_onnx import Kokoro  # lazy import: keeps startup light
            self._kokoro = Kokoro(str(KOKORO_MODEL), str(KOKORO_VOICES))
        return self._kokoro

    def _load_piper(self, voice: str):
        if self._piper is None or self._piper_name != voice:
            from piper_tts import PiperVoice
            model = PIPER_DIR / f"{voice}.onnx"
            if not model.exists():
                raise FileNotFoundError(f"Piper voice not found: {model}")
            self._piper = PiperVoice.load(model)
            self._piper_name = voice
        return self._piper

    def preload(self, engine: str, voice: str) -> bool:
        """Load the model and run a tiny warm-up line so the first real DJ line is fast."""
        with self._lock:
            try:
                if engine == "kokoro":
                    if not (KOKORO_MODEL.exists() and KOKORO_VOICES.exists()):
                        return False
                    k = self._load_kokoro()
                    k.create("Welcome to the station.", voice=voice or "af_heart", speed=1.0, lang="en-us")
                elif engine == "piper":
                    model = PIPER_DIR / f"{voice}.onnx"
                    if not model.exists():
                        return False
                    p = self._load_piper(voice)
                    with wave.open(io.BytesIO(), "wb") as wf:
                        p.synthesize_wav("Welcome to the station.", wf)
                else:
                    return False
                self.loaded = (engine, voice)
                return True
            except Exception:
                return False

    def synthesize(self, text: str, out_wav: Path, engine: str, voice: str, speed: float = 1.0) -> bool:
        with self._lock:
            return self._synthesize_locked(text, out_wav, engine, voice, speed)

    def _synthesize_locked(self, text: str, out_wav: Path, engine: str, voice: str, speed: float = 1.0) -> bool:
        tmp = out_wav.with_suffix(".tmp.wav")
        try:
            out_wav.parent.mkdir(parents=True, exist_ok=True)
            speed = max(0.7, min(1.5, float(speed or 1.0)))
            if engine == "kokoro":
                import soundfile as sf
                k = self._load_kokoro()
                audio, sr = k.create(text, voice=voice or "af_heart", speed=speed, lang="en-us")
                if audio is None or len(audio) == 0:
                    return False
                sf.write(str(tmp), audio, sr, subtype="PCM_16")
            elif engine == "piper":
                from piper_tts import SynthesisConfig
                p = self._load_piper(voice)
                cfg = SynthesisConfig(length_scale=1.0 / speed, sentence_silence=0.05)
                with wave.open(str(tmp), "wb") as wf:
                    p.synthesize_wav(text, wf, syn_config=cfg)
            else:
                return False
            if not tmp.exists() or tmp.stat().st_size < 1000:
                tmp.unlink(missing_ok=True)
                return False
            tmp.replace(out_wav)
            return True
        except Exception:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
            return False


_TTS_SINGLETON = _TTS()


def synthesize(text: str, out_wav: Path, engine: str = "kokoro", voice: str = "af_heart", speed: float = 1.0) -> bool:
    """Speak text to a WAV file with Kokoro or Piper. Returns True on success."""
    return _TTS_SINGLETON.synthesize(text, out_wav, engine, voice, speed)


def preload(engine: str, voice: str) -> bool:
    """Load a TTS engine + voice now (call from a background thread)."""
    return _TTS_SINGLETON.preload(engine, voice)


def voice_path_for(track_key: str, engine: str = "kokoro", voice: str = "af_heart") -> Path:
    """One cached voice file per song, engine and voice (so a voice change re-voices)."""
    h = hashlib.sha1(f"{track_key}|{engine}|{voice}".encode("utf-8")).hexdigest()[:16]
    return VOICE_DIR / f"{h}.wav"


def _line_file_for(track_key: str) -> Path:
    return CACHE_DIR / (hashlib.sha1(track_key.encode("utf-8")).hexdigest()[:16] + ".txt")


def _voice_meta_file_for(track_key: str) -> Path:
    return CACHE_DIR / (hashlib.sha1(track_key.encode("utf-8")).hexdigest()[:16] + ".voice")


def _read_voice_meta(track_key: str) -> tuple[str, str] | None:
    f = _voice_meta_file_for(track_key)
    try:
        if not f.exists():
            return None
        parts = f.read_text(encoding="utf-8").splitlines()
        if len(parts) >= 2 and parts[0] and parts[1]:
            return parts[0].strip(), parts[1].strip()
    except Exception:
        pass
    return None


def _write_voice_meta(track_key: str, engine: str, voice: str) -> None:
    f = _voice_meta_file_for(track_key)
    try:
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(f"{engine}\n{voice}\n", encoding="utf-8")
    except Exception:
        pass


def cached_line(track_key: str) -> str | None:
    """Read a previously written DJ line from the cache, if it exists."""
    f = _line_file_for(track_key)
    try:
        return f.read_text(encoding="utf-8").strip() or None if f.exists() else None
    except Exception:
        return None


class AIDJ:
    """Background worker: write a line and make the voice for a song pair."""

    def __init__(self, settings: dict, on_ready: Callable[[str, str, Path | None], None] | None = None) -> None:
        self.settings = settings
        self._q: "queue.Queue[dict]" = queue.Queue()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.on_ready = on_ready
        self.on_tts_ready: Callable[[str, str, bool], None] | None = None
        self.lines: dict[str, str] = {}
        self.voices: dict[str, tuple[str, str]] = {}
        self._preload_lock = threading.Lock()
        self._preload_target: tuple[tuple[str, str], ...] | None = None
        self._preload_thread: threading.Thread | None = None
        self._last_template: str | None = None

    def start(self) -> None:
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        if not self._thread:
            self._thread = threading.Thread(target=self._loop, name="ai-dj", daemon=True)
            self._thread.start()
        self._start_preload()

    def stop(self) -> None:
        self._stop.set()

    def update_settings(self, settings: dict) -> None:
        self.settings = settings
        self._start_preload()

    def _start_preload(self) -> None:
        """Load the configured TTS model(s) in its own daemon thread; never blocks UI or audio."""
        cfg = self.settings.get("ai", {})
        if not cfg.get("voice_enabled", True):
            return
        raw_engine = str(cfg.get("engine", "kokoro") or "kokoro").lower()
        targets: list[tuple[str, str]] = []
        if raw_engine == "mix":
            st = tts_status()
            if st["kokoro_ready"]:
                kvoice = cfg.get("voice_name") or "af_heart"
                targets.append(("kokoro", kvoice if kvoice in KOKORO_VOICES_LIST else "af_heart"))
            if st["piper_voices"]:
                targets.append(("piper", st["piper_voices"][0]))
        else:
            engine, voice = resolve_voice(cfg)
            if voice:
                targets.append((engine, voice))
        if not targets:
            return
        target_key = tuple(targets)
        with self._preload_lock:
            if self._preload_target == target_key and (
                _TTS_SINGLETON.loaded in targets
                or (self._preload_thread is not None and self._preload_thread.is_alive())
            ):
                return
            self._preload_target = target_key

        def job() -> None:
            for t_engine, t_voice in targets:
                ok = preload(t_engine, t_voice)
                if self.on_tts_ready:
                    try:
                        self.on_tts_ready(t_engine, t_voice, ok)
                    except Exception:
                        pass

        self._preload_thread = threading.Thread(target=job, name="tts-preload", daemon=True)
        self._preload_thread.start()

    def voice_for(self, key: str) -> tuple[str, str] | None:
        """Return the engine and voice used for this song's current DJ line voice."""
        if key in self.voices:
            return self.voices[key]
        meta = _read_voice_meta(key)
        if meta:
            self.voices[key] = meta
        return meta

    def request(self, track_key: str, artist: str, title: str, next_title: str = "",
                energy=None, mood: str = "", bpm=None) -> None:
        self._q.put({"key": track_key, "artist": artist, "title": title, "next": next_title,
                     "energy": energy, "mood": mood, "bpm": bpm})

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                job = self._q.get(timeout=0.5)
            except queue.Empty:
                continue
            try:
                self._process(job)
            except Exception:
                pass
            finally:
                self._q.task_done()

    def _process(self, job: dict) -> None:
        cfg = self.settings.get("ai", {})
        key = job["key"]
        line_file = _line_file_for(key)
        engine, voice = pick_voice(cfg)
        voice_file = voice_path_for(key, engine, voice)
        old_voice_meta = self.voice_for(key)
        old_line: str | None = None
        if line_file.exists():
            try:
                old_line = line_file.read_text(encoding="utf-8").strip() or None
            except Exception:
                old_line = None
        light = bool(cfg.get("lines_light"))
        # Filipino voices get Filipino lines; Kokoro and English Piper voices get English lines
        line_lang = "fil" if is_filipino_voice(engine, voice) else "en"
        # Upbeat songs get energetic lines; slow songs get slow, relaxed lines
        line_vibe = line_mood(job.get("energy"), job.get("mood") or "", job.get("bpm"))
        line: str | None = None
        if not light and cfg.get("ollama_model"):
            line = ollama_line(job["artist"], job["title"], job["next"],
                               cfg.get("ollama_url", ""), cfg["ollama_model"], lang=line_lang, vibe=line_vibe)
        if not line:
            line, template = template_line_ex(job["artist"], job["title"], light, avoid=old_line,
                                              avoid_template=self._last_template, lang=line_lang,
                                              vibe=line_vibe)
            self._last_template = template
        want_voice = bool(cfg.get("voice_enabled", True) and voice)
        if want_voice:
            # remove old voice audio before the new line becomes visible, so old audio never pairs with it
            voice_file.unlink(missing_ok=True)
            if old_voice_meta and old_voice_meta != (engine, voice):
                voice_path_for(key, old_voice_meta[0], old_voice_meta[1]).unlink(missing_ok=True)
            _voice_meta_file_for(key).unlink(missing_ok=True)
            self.voices.pop(key, None)
        line_file.parent.mkdir(parents=True, exist_ok=True)
        line_file.write_text(line, encoding="utf-8")
        self.lines[key] = line
        voice_ok = False
        if want_voice:
            voice_ok = synthesize(line, voice_file, engine, voice, float(cfg.get("speed", 1.0) or 1.0))
            if voice_ok:
                _write_voice_meta(key, engine, voice)
                self.voices[key] = (engine, voice)
        if self.on_ready:
            self.on_ready(key, line, voice_file if voice_ok else None)
