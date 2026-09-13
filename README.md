# Discord Music Bot

Discord music bot written in Python. It searches and extracts audio with `yt-dlp`, plays it through FFmpeg/Discord voice, provides persistent Discord controls, caches audio locally, and attempts to recover from transient YouTube and voice-connection failures.

> **Repository status — important:** `main.py` is the supported entry point. The application is split into lifecycle (`main.py`), shared runtime (`core.py`), command declarations (`command_handlers.py`), and command registration (`music_cog.py`).

## Quick start

Prerequisites:

- Python 3.10 or newer
- FFmpeg available on `PATH`, or its path in `FFMPEG_PATH`
- A Discord application/bot with the **Guilds** and **Voice States** gateway intents enabled

Install the Python dependencies:

```powershell
py -m pip install -U discord.py yt-dlp aiohttp PyNaCl
```

Create a `.env` file next to the source code:

```dotenv
DISCORD_TOKEN=replace-with-a-new-bot-token
# FFMPEG_PATH=C:\\ffmpeg\\bin\\ffmpeg.exe
```

Run the supported modular entry point:

```powershell
py main.py
```

Never commit `.env`, `cookies.txt`, or the generated `data/` directory. If a token is exposed, reset it in the Discord Developer Portal immediately.

## What is included

- Slash-command playback, queue management, search, history, filters, lyrics/sing-along, volume, autoplay, sleep timer, and guild settings.
- YouTube extraction resilience: cookie runtime jar, optional Deno/EJS support, client fallbacks, stream probing, retries, and a circuit breaker.
- FFmpeg DSP pipelines and filters, Opus tuning, local LRU audio cache, and next-track prefetch.
- Persistent control panel, per-guild state, metrics, shutdown snapshots, and voice/playback recovery.

## Documentation

- [Codebase map and runtime architecture](docs/CODEBASE.md)
- [Configuration, files, and operational guidance](docs/CONFIGURATION.md)
- [Existing architecture/risk assessment (legacy encoding)](PROJECT_CONTEXT.md)
- [Existing weaknesses analysis (legacy encoding)](WEAKNESSES_ANALYSIS.md)

## Source layout

| Path | Role |
| --- | --- |
| `core.py` | Extracted shared domain, extraction, playback, UI, cache, and configuration code. |
| `main.py` | Application bootstrap, lifecycle, persistence, and cog loader; supported entry point. |
| `command_handlers.py` | Slash-command handlers and command-specific operational helpers. |
| `music_cog.py` | Registers the extracted command declarations on the active bot. |
