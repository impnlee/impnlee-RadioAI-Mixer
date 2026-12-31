# impnlee RadioAI Mixer

Desktop radio automation and AutoMix style DJ mixing app for Windows.
It reads the song library from RadioDJ in read-only mode.
It plays songs without gaps, mixes them with beat-matched transitions, and adds short spoken DJ lines.
DJ voices come from Kokoro and Piper (offline, CPU only).

The window title and the exe name use the impnlee logo and wordmark from impnlee.com.

## Data folder

All data stays in `data/` next to the app or exe:
- `data/settings.json` — settings
- `data/mixer.db` — local library cache and play log
- `data/tts/` — Kokoro and Piper voice models
- `data/ai/` and `data/voice/` — DJ line and voice caches

## Run from source

You need Python 3.14 on 64-bit Windows and Tkinter (included with the standard Python installer).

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

Install PyInstaller first:

```bash
py -m pip install pyinstaller
```

Build from the project folder. Use the full path to the `assets` folder in `--add-data`,
because PyInstaller reads relative paths from the `build` folder:

```bash
py -m PyInstaller --noconfirm --clean --onefile --windowed ^
  --name "impnlee RadioAI Mixer" ^
  --icon "C:\path\to\RadioAI Mixer\assets\impnlee.ico" ^
  --add-data "C:\path\to\RadioAI Mixer\assets\impnlee-mark-40.png;assets" ^
  --add-data "C:\path\to\RadioAI Mixer\assets\impnlee-wordmark.png;assets" ^
  --add-data "C:\path\to\RadioAI Mixer\assets\impnlee.ico;assets" ^
  --add-data "C:\path\to\RadioAI Mixer\assets\impnlee-mark.png;assets" ^
  --distpath . --workpath build --specpath build ^
  --collect-all kokoro_onnx --collect-all piper_tts --collect-all espeakng_loader ^
  --collect-all phonemizer --collect-all onnxruntime ^
  --hidden-import soundfile --hidden-import sounddevice --hidden-import pymysql ^
  run.py
```

Replace `C:\path\to\RadioAI Mixer` with your project folder.
The build puts `impnlee RadioAI Mixer.exe` in the project folder.
Keep the `ffmpeg/` folder and the `data/` folder next to the exe.

Check the built exe:

```powershell
".\impnlee RadioAI Mixer.exe" --check check.json
```
