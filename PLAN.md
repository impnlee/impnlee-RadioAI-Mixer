# impnlee RadioAI Mixer — Plan

## Goal
A Windows PC radio automation and DJ mixing app for RMN DWNX Naga / X FM Naga.
It plays the queue without gaps and makes Spotify-AutoMix style transitions.
It reads the song library from RadioDJ (read-only) and never writes to RadioDJ.
It adds AI-chosen mix points, effects, and short spoken DJ lines.

## Target machine
- Ian's Windows laptop: Intel i7-11700 class CPU, 32 GB RAM.
- Shared with vMix, streaming software, and other broadcast programs.
- No GPU. Low resource use matters, but audio quality must not drop.

## Constraints
- RadioDJ stays the boss. Read its MySQL/MariaDB library with a read-only login.
  Use the same categories, subcategories, and genres.
  New songs added to a RadioDJ category must appear in the app pool and be
  analyzed in the background. Ian never enters a library twice.
- RadioDJ v3 uses InnoDB and a different table layout from v2. Support the
  version Ian uses. Read the schema at setup, do not hard-code one layout.
- Native low-overhead app. No heavy web container.
- Live path is light: one audio process. Effects run only at transitions.
- Heavy work (beat/section analysis, AI lines, TTS) runs once per song in the
  background at low priority. Limit parallel jobs. Never block playback.
- Full sample rate, 32-bit float mixing. Encode only for the Icecast stream.
- Small queue buffer. Near idle while only playing.
- No GPU needed. AI voice can be turned off while streaming.
- Odd-tempo tracks fall back to a simple safe fade.
- Optional extras (vMix output, Icecast stream, DWNX ticker text) come later.

## Milestones (in order)

### M1 — RadioDJ library link (read-only)
- Setup screen: DB host, DB name, read-only login, RadioDJ version.
- Detect v2 or v3 table layout. Read categories, subcategories, genres, songs.
- Sync new or changed RadioDJ songs into the local pool. Poll on a timer or
  watch for changes. No writes to RadioDJ.

### M2 — Audio engine and gapless playback
- One audio process. 32-bit float mix, full sample rate.
- Queue playback with no gaps. Lock and swap queued songs at any time.
- Live queueing: add and move tracks while playing.
- Manual transition controls.

### M3 — Track analysis (background)
- Analyze each song once: tempo/BPM, key, energy, mood, structure (intro,
  vocal parts, drops, outro). Save results in a local cache.
- Low priority, capped parallel jobs. Never blocks playback.

### M4 — AutoMix engine
- Choose mix points per song pair: beat into beat, clean outro into intro,
  no vocal collisions.
- Transition styles: smooth crossfade, beat-matched blend, bass swap,
  quick cut with echo, loop roll on last bar, club, radio, chill.
  Pick a style per pair, with an optional base mood for an hour.
- Effects: filter sweep, echo out, hard cut, quick loop, reverb/echo,
  bass swap, loop roll.
- Safe fade fallback for odd-tempo tracks.

### M5 — Song selection and requests
- Pick fitting songs by tempo, key, energy, mood, artist separation,
  repeat limits.
- Tags: genre, mood, language. From file metadata, or AI tagging on add.
- Typed or verbal playlist requests. Examples: "fill 30 minutes with slow
  love songs, then lift into 90s dance hits, keep DJ lines light",
  "more OPM, less talk", "give me a bump after this song".

### M6 — AI DJ lines and TTS
- Short punny lines from song titles and artist names.
- Write and voice the line while the current song plays.
  Playback must not be delayed.
- Show lines on screen and on the ticker.
- Tune TTS. Allow AI voice to be turned off while streaming.
- Optional: pre-make voice lines for the library in advance.

### M7 — Outputs and extras
- Speakers, Icecast stream, vMix, or all (Ian to choose).
- Now-playing title to Icecast stream text and the DWNX ticker.

### M8 — Pre-analyze and polish
- Optional one-time full library pre-analysis.
- Resource check on the shared laptop while vMix and streaming run.
- Tuning of transitions, line quality, and TTS.

## Risks and how to handle them

1. **RadioDJ v3 schema is unknown and can change.**
   Read the table and column names from the database at startup.
   Do not hard-code one layout. Put the v2 and v3 differences in one small
   adapter layer. Test against a copy of the real database first.

2. **Heavy or frequent reads slow RadioDJ.**
   Use only a read-only login with no write rights. Make short queries.
   Poll at a low rate and fetch only new or changed rows by ID or date.
   Do a full scan only at startup or in pre-analysis mode.

3. **Background work causes audio dropouts.**
   The audio thread must never wait on files, the network, the database,
   or AI. Keep it free of locks and memory allocation. Load and decode the
   next track ahead of time. Run analysis and AI jobs at low priority with
   a fixed job cap. Pause heavy jobs during a live show.

4. **AI line or TTS is not ready before the transition.**
   Start the line and voice as soon as a song enters the queue, not at the
   transition. If it is not ready, show the text only, or skip the line.
   Pre-made lines remove this risk for common songs.

5. **Analysis gets tempo, key, or structure wrong.**
   Save a confidence score with each result. Low confidence means a simple
   safe fade. Let Ian fix a mix point by hand, and keep the manual fix.

6. **Audio device conflict with vMix or streaming software.**
   Use the Windows shared audio mode, not exclusive mode. Check the sample
   rate at startup and resample only when needed. Test on the real laptop
   with vMix and the streaming software running.

7. **A stream or network problem stops playback.**
   Send the stream from its own buffer and thread. If the network stalls,
   drop stream data only. The local audio must keep playing.

8. **Database password or rules get in the way.**
   Keep the login details in a local settings file, not in the code or in
   logs. Limit the login to the read-only rights it needs.

## Decisions taken for v1 (built)
- Stack: Python 3 (3.14 on this laptop), Tkinter desktop UI, NumPy DSP,
  sounddevice for audio (WASAPI/MME shared mode), ffmpeg for decoding.
- RadioDJ: 3.0.0.5 on MariaDB 12.3. The reader checks the schema at connect
  time (SHOW TABLES / SHOW COLUMNS), uses a read-only login, and only reads.
- Output: speakers by default; a device list in the top bar selects any
  output (Realtek, Voicemeeter, virtual cables, etc.). Full device rate,
  float32 mixing. Icecast and vMix outputs stay in M7.
- AI lines: built-in punny template writer by default (no model, no GPU).
  Optional local Ollama model if Ian runs one; the template is the fallback.
  Ollama was not installed on the laptop, so templates are the safe pick.
- TTS: offline neural voices only, no Windows SAPI. Kokoro (kokoro-onnx,
  voice af_heart) is the default for best quality; Piper (en_US-lessac-high)
  is the fast, light backup. Both load once in the background and make a
  line in about 1-4 seconds on CPU. Voice changes re-voice automatically.
- UI: one dark window that combines radio automation and DJ software:
  now playing (medium size) with structure/mix-marker bar, queue with
  lock / swap / move / bump, transition controls (style, hour mood, lines
  light, re-plan), request box, library browser, ticker bar.

## Open questions for Ian
1. RadioDJ database name, host and the read-only user login.
2. Output path: speakers only for now. Confirm if Icecast or vMix is
   needed later (M7).
3. AI and TTS: templates + Kokoro and Piper voices are in place. Confirm
   if you want Ollama lines, or another voice.
4. UI shape: simple queue with medium now-playing and transition controls
   is built. Confirm after you look at it.

## Decide during the build
- Programming language and audio library (native, low overhead).
- Local cache format for analysis results and tags.
- How often to poll RadioDJ for new songs.
- Exact cap on background jobs.
- How to trigger typed or verbal requests.
