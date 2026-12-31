# impnlee RadioAI Mixer — To-Do

Status: v1 core built (M1-M6 and the main risk checks). Items below that say
[NEEDS IAN] stay open until Ian gives the RadioDJ DB name, host and login.

Ordered checklist, tied to PLAN.md milestones.
Tags: [NEEDS IAN] = needs an answer before the step can finish.
      [BUILD] = decide during the build.

## Before building
- [ ] [NEEDS IAN] RadioDJ version and MariaDB/MySQL version, DB name and host.
- [ ] [NEEDS IAN] Output path: speakers only, Icecast, vMix, or all.
- [ ] [NEEDS IAN] Which local AI and TTS to use on the laptop.
- [ ] [NEEDS IAN] UI shape (for example a simple queue with big now-playing
      and transition controls).
- [ ] [BUILD] Pick language and native audio library (low overhead).
- [ ] [BUILD] Pick local cache format for analysis and tags.

## M1 — RadioDJ library link (read-only)
- [ ] Create a read-only DB login for RadioDJ (Ian does this).
- [ ] [BUILD] Read the RadioDJ schema for the installed version (v2 or v3).
- [ ] Setup screen: host, DB name, login, RadioDJ version. Test connection.
- [ ] Read categories, subcategories, genres, and songs.
- [ ] Sync new or changed songs into the local pool.
- [ ] [BUILD] Pick poll interval.
- [ ] Add a guard that blocks any write to the RadioDJ database.
- [ ] Check: add a song in RadioDJ, confirm it shows in the app pool.

## M2 — Audio engine and gapless playback
- [ ] One audio process, 32-bit float mix, full sample rate.
- [ ] Play the queue with no gaps.
- [ ] Lock and swap queued songs at any time.
- [ ] Add and move tracks while playing.
- [ ] Manual transition controls.
- [ ] Check: play a 10-song queue, confirm no gap at each change.

## M3 — Track analysis (background)
- [ ] Analyze tempo/BPM, key, energy, mood, structure (intro, vocal parts,
      drops, outro).
- [ ] Save results in the local cache. Analyze each song only once.
- [ ] Low priority, capped parallel jobs. Never blocks playback.
- [ ] [BUILD] Pick the parallel job cap.
- [ ] Check: analysis of 20 songs does not cause audio dropout.

## M4 — AutoMix engine
- [ ] Pick mix points: beat into beat, clean outro into intro, no vocal
      collisions.
- [ ] Transition styles: smooth crossfade, beat-matched blend, bass swap,
      quick cut with echo, loop roll on last bar, club, radio, chill.
- [ ] Pick a style per song pair. Optional base mood for an hour.
- [ ] Effects: filter sweep, echo out, hard cut, quick loop, reverb/echo,
      bass swap, loop roll. Applied only at transitions.
- [ ] Safe fade fallback for odd-tempo tracks.
- [ ] Check: each style on 3 song pairs. Check odd-tempo fallback.

## M5 — Song selection and requests
- [ ] Tags: genre, mood, language. From metadata, or AI tagging on add.
- [ ] Song picker: tempo, key, energy, mood, artist separation, repeat limits.
- [ ] Typed requests. Then verbal requests.
- [ ] Test the sample requests in the plan.
- [ ] Check: "fill 30 minutes..." gives a fitting queue Ian can edit.

## M6 — AI DJ lines and TTS
- [ ] Write short punny lines from song titles and artist names.
- [ ] Write and voice the line while the current song plays.
      Playback must not be delayed.
- [ ] Show lines on screen and on the ticker.
- [ ] Tune TTS.
- [ ] Switch to turn AI voice off while streaming.
- [ ] Optional: pre-make voice lines for the library.
- [ ] Check: line is ready before the transition, with no playback delay.

## M7 — Outputs and extras
- [ ] Output to the path Ian chose (speakers, Icecast, vMix, or all).
- [ ] Encode only for the Icecast stream. Keep the local mix at full quality.
- [ ] Now-playing title to Icecast stream text.
- [ ] Now-playing title to the DWNX ticker.
- [ ] Check: stream and vMix output run together without dropout.

## M8 — Pre-analyze and polish
- [ ] Optional one-time full library pre-analysis.
- [ ] Check CPU and RAM use while vMix and streaming also run.
- [ ] Tune transitions, line quality, and TTS.
- [ ] Confirm the app is near idle while only playing.

## Risk checks (from PLAN.md)
- [ ] M1: Test the DB link on a copy of the RadioDJ database first.
- [ ] M1: Read table and column names at startup. Do not hard-code one
      RadioDJ layout. Keep v2 and v3 differences in one adapter layer.
- [ ] M1: Confirm the read-only login has no write rights.
- [ ] M1: Keep DB login details in a local settings file, not in code or logs.
- [ ] M1: Check that low-rate polling of new or changed rows keeps
      RadioDJ load low.
- [ ] M2: Keep the audio thread free of files, network, database, AI,
      locks, and memory allocation.
- [ ] M2: Load and decode the next track ahead of time.
- [ ] M2: Use Windows shared audio mode. Check the sample rate at startup.
- [ ] M2: Test on the real laptop with vMix and the streaming software running.
- [ ] M3: Check that analysis, AI lines, and TTS running at the job cap
      cause no audio dropouts. Pause heavy jobs during a live show.
- [ ] M4: Save a confidence score for each analysis result. Low confidence
      gives a safe fade.
- [ ] M4: Let Ian fix a mix point by hand, and keep the fix.
- [ ] M6: Start the line and voice when a song enters the queue. If late,
      show text only or skip.
- [ ] M7: Send the stream from its own buffer and thread. A network stall
      drops stream data only. Local audio keeps playing.
