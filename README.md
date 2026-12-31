# impnlee RadioAI Mixer

Desktop radio automation and AutoMix style DJ mixing app for Windows.
It reads the song library from RadioDJ in read-only mode.
It plays songs without gaps, mixes them with beat-matched transitions, and adds short spoken DJ lines.
DJ voices come from Kokoro and Piper (offline, CPU only).

The window title and the exe name use the impnlee logo and wordmark from impnlee.com.

## Installer

The installer puts the app in `C:\impnlee RadioAI Mixer` by default (the root of the system drive).
You can change this folder in the setup window.
The installer includes the app exe, ffmpeg, the TTS voice models, a Start Menu shortcut and an uninstall entry.
It does not include your settings or your library cache.

To make the installer, install Inno Setup 6 and build the exe first, then run:

```powershell
& "$env:LOCALAPPDATA\Programs\Inno Setup 6\ISCC.exe" .\installer.iss
```

The installer is written to `dist\impnlee-RadioAI-Mixer-Setup-0.3.21.exe`.

## Library, queue and station IDs

- The library view has a Category box and a Subcategory box on their own row. The subcategory list follows the selected category, using the RadioDJ category and subcategory parent ids. For example, choosing "Music SELECT" shows "2021 & Up" and its other subcategories.
- Click a library column heading (Title, Artist, Category / Subcategory / Genre, BPM, Key) to sort the whole library view in ascending order. Click the same heading again to sort in descending order. The arrow shows the current direction.
- "RadioDJ + AI settings" has "Queue fill selection": pick one or more categories and subcategories for Fill queue now and auto fill. Empty selection = all. When you select one category, the subcategory list shows only that category's subcategories. With zero or two or more categories selected, it shows all subcategories.
- "Generate queue..." has the same category and subcategory lists for that build. When you select one category, the subcategory list shows only that category's subcategories. You can select more than one subcategory in it.
- "AI DJ voice lines" can be turned off in the top bar, in settings, or in "Generate queue...". Music transitions and effects still play without the spoken DJ.
- "Station IDs / liners / sweepers" in settings: select one or more categories and/or subcategories (Ctrl/Shift click) and set "every X songs". One item is inserted after every X songs in the queue. IDs play clean without DJ voice. IDs are added only when new songs are added to the queue. Tracks you move, remove, add or lock stay as you set them. IDs are known by RadioDJ song type or by the selected ID categories/subcategories, so a hand-added or moved ID also counts as an ID before it plays. You can also pick "pre-ID subcategories": each station ID is paired at random with one clip from that list before it, or plays alone. Set "Pair a pre-ID clip with a station ID" from 0 to 100 percent of the time (default 50). At 0 the pre-ID clips never play. At 100 every station ID gets a pre-ID clip before it. A pre-ID clip never plays alone and is never used as the station ID itself. If a queue edit removes, replaces or moves the station ID after a pre-ID clip, the app drops that pre-ID clip from the queue so it cannot play alone. A normal music track with the same subcategory name is not treated as a pre-ID clip: the clip must be an ID-type song or sit in a selected station ID category. When you select one station ID category, the station ID and pre-ID subcategory lists show only that category's subcategories. With zero or two or more categories selected, they show all subcategories.
- The auto queue size box takes any value from 1 to 200.
- Analysis runs on the current song and every queued song. Only 2 workers run at a time to keep CPU and memory use low.

## Updates

The app checks the latest GitHub release of `impnlee/impnlee-RadioAI-Mixer` when it starts.
If a newer version is out, the top bar button changes to "Install update vX".
Press it to download the new installer, install it, and start the app again.
Windows asks for admin rights during the install.
The update installs into the folder where the app is installed now.
The same check looks at the voice engines: Kokoro and Piper.
It asks PyPI for the latest engine package version, the Kokoro-ONNX GitHub releases for newer model files, and Hugging Face for newer Piper voice files.
If newer voice model files are out, the button changes to "Update voices".
Press it to download the new files into `data/tts/`, then restart the app.
A newer engine package version is shown in the check result; it comes with the next app update.
You can turn the startup check off in "RadioDJ + AI settings", or check by hand with "Check updates".

## Startup and resources

- Voice models load in the background 8 seconds after the app opens, so the window comes up first with light CPU and memory use. If a DJ line is needed sooner, the model loads on demand.
- The first RadioDJ sync waits 2 seconds after the app opens, so the window and first paint finish first.
- After any queue edit (move, remove or replace), the app re-checks the prepared next song. Removing or moving a station ID can also drop the pre-ID clip at the head of the queue, and the prepared next song is updated to match.

## Data folder

All data stays in `data/` next to the app or exe:
- `data/settings.json` — settings
- `data/mixer.db` — local library cache and play log
- `data/tts/` — Kokoro and Piper voice models. This includes the Piper Filipino voice `tl_PH-filipino-medium` (language tl_PH, medium quality, male). It comes from `IhorShevchuk/piper-voice-tl-filipino` on Hugging Face and uses the CC BY-NC-SA 4.0 license (no commercial use).
- DJ lines speak common music abbreviations in full: "ft.", "ft", "feat.", "feat" and "f/" become "featuring"; "&" becomes "and"; "w/" becomes "with"; "w/o" becomes "without"; "vs." becomes "versus"; "RMX" becomes "remix"; "prod. by" becomes "produced by"; "Vol." before a number becomes "Volume"; "Pt." before a number becomes "Part"; "No." before a number becomes "Number"; "Inst." becomes "instrumental". This applies to the spoken line only; the now-playing text and the library keep the original names. Text inside brackets such as "(feat. Guest)" is still dropped from the line.
- DJ lines: the app writes the line in Filipino (Tagalog) when the chosen voice is a Filipino voice (for example `tl_PH-filipino-medium`). Kokoro and English Piper voices get English lines. In random voice mode each line follows the voice picked for it. In settings you can pick which Kokoro voices and which Piper voices the random pick may use; leave a list empty to use all voices of that engine, and if none of the picked voices are installed, the app falls back to all installed voices. The same lists also apply in Mix mode. If Ollama is used, it is asked for a Filipino line for a Filipino voice.
- "When the DJ voice plays" in settings has three modes: every song transition (default), by chance (a percent chance for each song), or every X songs (one DJ voice line per X songs). In every mode the voice plays only between two songs. It never plays at a station ID or a pre-ID clip: the ID plays clean, and the line for the next song is prepared during the ID transition. Station ID clips do not use up the "every X songs" count.
- DJ lines talk about the song that just played, because the voice plays at the transition after the song. English lines say "That was ..." or "You just heard ...". Filipino lines say "Iyon ay ..." or "Narinig ninyo ...". Lines never say "Here is" or "Coming up" about the old song. The way a line names the artist and the title changes at random from line to line. English lines use "artist with title", "title by artist", "artist and title" or "title from artist". Filipino lines use "artist at title", "artist kasama ang title", "title ng artist" or "title mula kay artist".
- DJ lines follow the song mood: upbeat songs get energetic lines, slow songs get slow and relaxed lines. The app uses the song analysis (energy, mood, tempo). When the song is not analyzed yet, it uses the general lines.
- Filipino lines have more variety and Filipino puns (wordplay) on song title words and artist names. For example a title with "tulog" gets a joke about sleep, and a title with "puso" gets a heart joke. About 45% of Filipino lines use a pun when one fits the song. A pun line replaces a direct translation.
- `data/ai/` and `data/voice/` — DJ line and voice caches
- `data/updates/` — downloaded installer while an update installs; old files are removed after install and on the next start

## Run from source

You need Python 3.14 on 64-bit Windows and Tkinter (included with the standard Python installer).
The versions in `requirements.txt` are pinned to the versions used for the release.

```bash
py -m pip install -r requirements.txt
py run.py
```

Self-check from source:

```bash
py run.py --check check.json
```

## ffmpeg folder

The app uses ffmpeg to decode audio and to read song lengths.
Put `ffmpeg.exe` here, next to the project files (and next to the exe when you use the built app):

```
ffmpeg/bin/ffmpeg.exe
```

Download a Windows build from https://ffmpeg.org/download.html and copy `ffmpeg.exe` into `ffmpeg/bin/`.
The app finds this folder by itself; you do not need to add ffmpeg to PATH.

## Build the exe

Install the pinned build tool first:

```bash
py -m pip install pyinstaller==6.22.3
```

Build from the project folder with the PowerShell script:

```powershell
.\build.ps1
```

The script fills in the full paths to the `assets` files.
It needs `py` on PATH. To use another Python command, run `.\build.ps1 -Python python`.
Run the script from the project folder.
The build puts `impnlee RadioAI Mixer.exe` in the project folder.
Keep the `ffmpeg/` folder and the `data/` folder next to the exe.

Check the built exe:

```powershell
".\impnlee RadioAI Mixer.exe" --check check.json
```
