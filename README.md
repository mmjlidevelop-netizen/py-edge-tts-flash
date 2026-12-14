# Xiaoxiao TTS Reader Demo

A simple Python desktop demo that uses Microsoft Edge's **Microsoft 晓晓 Online (Natural)** neural voice (`zh-CN-XiaoxiaoNeural`) via `edge-tts` to read aloud paragraphs pasted into the UI.

## Features

- Paste or type any Chinese / mixed-language paragraph into the editor
- **Low-latency streaming playback**: splits text by sentence, starts speaking the opening sentence in ~0.4s while prefetching upcoming chunks concurrently in memory
- **Speed slider** from Slow (`-50%`, 0.5x) to Normal (`+0%`, 1.0x) to Fast (`+100%`, 2.0x)
- **Extensible Voice selector** backed by `voices.json`, plus an in-app **+ Add Voice...** browser for all 300+ Microsoft Edge neural voices
- **Read Aloud**, **Pause / Resume**, **Stop**, and **Save MP3...** controls (with in-memory caching for instant replay and export)

## Setup & Run

Dependencies are listed in `requirements.txt` (already installed in `.venv`):

```powershell
.\.venv\Scripts\pip.exe install -r requirements.txt
.\.venv\Scripts\python.exe app.py
```

> **Note:** An active internet connection is required because `edge-tts` streams audio from Microsoft's online neural TTS service.

## Adding Voices

### Option 1: From the App UI (Recommended for Users)

1. Click **`+ Add Voice...`** next to the voice dropdown.
2. Search or filter Microsoft Edge's 300+ online neural voices by name, language/locale (e.g., `zh-TW`, `zh-HK`, `en-US`, `ja-JP`), or gender.
3. Click **Preview** to listen to a sample, then click **Add Voice** (or **Remove** for previously added voices).

Voices added through the UI are saved to `voices.local.json` (gitignored), so pulling updates from GitHub will never overwrite or conflict with your personal voices.

### Option 2: Editing `voices.json` (For GitHub Contributors / Pull Requests)

To contribute a default voice to the repository, add an object to `voices.json`:

```json
{
  "label": "Microsoft 曉臻 Online (Natural) - Chinese (Taiwan)",
  "id": "zh-TW-HsiaoChenNeural"
}
```

You can list all official Microsoft Edge voice IDs (`ShortName`) with:

```powershell
.\.venv\Scripts\edge-tts.exe --list-voices
```
