# ultimate_music_bot.py
# Discord Music Bot (discord.py 2.x)
# - Premium-like persistent control panel (buttons + multi-filter select)
# - Fast/robust yt-dlp streaming (always re-extract fresh stream URL)
# - Queue / history / search picker / playlist support / seek / move / remove / clear / jump
# - Per-guild settings persisted to disk (DJ role, request channel, default volume/filter, leave timeout, autoplay, 24/7)
#
# Requirements:
#   pip install -U discord.py yt-dlp aiohttp PyNaCl
#   FFmpeg installed and in PATH
#
# Security:
#   Set DISCORD_TOKEN as environment variable.
#   If you ever leaked your token, RESET it in Discord Developer Portal immediately.

from __future__ import annotations

import os
import re
import json
import time
import copy
import shlex
import shutil
import uuid
import math
import bisect
import asyncio
import threading
import tempfile
import logging
from dataclasses import dataclass, asdict, field
from collections import deque
from typing import Deque, Dict, Optional, List, Tuple, Any

import discord
from discord import app_commands
from discord.ext import commands, tasks
from discord.voice_state import VoiceConnectionState

import aiohttp
from urllib.parse import parse_qs, quote, urlsplit
import yt_dlp
import sys
import subprocess
import hashlib
from pathlib import Path
import platform
import zipfile
import urllib.request
import urllib.error
import unicodedata
import signal
import atexit
from concurrent.futures import ThreadPoolExecutor


# -------------------------
# Optional .env loader (no dependency)
# -------------------------
def _load_dotenv() -> None:
    """Tiny .env loader (KEY=VALUE).

    - Ignores blank lines and lines starting with '#'
    - Strips optional surrounding quotes
    - Does NOT override existing environment variables
    """
    candidates: List[str] = []
    try:
        candidates.append(os.path.join(os.getcwd(), ".env"))
    except Exception:
        pass
    try:
        candidates.append(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"))
    except Exception:
        pass
    # Common panel/persistent volume
    candidates.append(os.path.join("./data", ".env"))

    seen: set[str] = set()
    for p in candidates:
        if not p or p in seen or not os.path.exists(p):
            continue
        seen.add(p)
        try:
            with open(p, "r", encoding="utf-8", errors="ignore") as f:
                for line in f:
                    s = line.strip()
                    if not s or s.startswith("#") or "=" not in s:
                        continue
                    k, v = s.split("=", 1)
                    k = k.strip()
                    v = v.strip().strip('"').strip("'")
                    if k and k not in os.environ:
                        os.environ[k] = v
        except Exception:
            continue

_load_dotenv()


# -------------------------
# Env parsing helpers
# -------------------------
# Parsing numbers straight from os.getenv() with int()/float() makes a typo in .env a hard
# startup crash, which on a VPS looks like "the bot just doesn't boot". These fall back to the
# default and keep going instead.
def _env_int(name: str, default: int) -> int:
    try:
        raw = (os.getenv(name) or "").strip()
        return int(raw) if raw else default
    except Exception:
        return default


def _env_float(name: str, default: float) -> float:
    try:
        raw = (os.getenv(name) or "").strip()
        return float(raw) if raw else default
    except Exception:
        return default


def _env_bool(name: str, default: bool) -> bool:
    raw = (os.getenv(name) or "").strip().lower()
    if not raw:
        return default
    if raw in ("1", "true", "yes", "on", "y"):
        return True
    if raw in ("0", "false", "no", "off", "n"):
        return False
    return default


# -------------------------
# Logging
# -------------------------
def _force_utf8_streams() -> None:
    """Make stdout/stderr able to carry Vietnamese text.

    On Windows a *redirected* stderr (pipe, file, hosting-panel console) falls back to
    the ANSI code page -- cp1252 on this machine -- and the first accented character
    raises UnicodeEncodeError inside logging, which prints a multi-line
    "--- Logging error ---" traceback instead of the log line. An interactive console is
    fine (CPython writes it through WriteConsoleW), so the breakage only shows up once
    output is captured, which is exactly how the bot runs in production.

    Note: passing `encoding=` to logging.basicConfig does NOT fix this. CPython pops that
    kwarg unconditionally but only forwards it to FileHandler; with no `filename` it
    builds a plain StreamHandler and the encoding is silently discarded.
    """
    for stream in (sys.stdout, sys.stderr):
        enc = (getattr(stream, "encoding", "") or "").lower().replace("-", "")
        if enc == "utf8":
            continue
        try:
            # errors="replace" as well: a stray un-encodable byte should degrade to "?",
            # never take down a log call.
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass  # not a TextIOWrapper (pytest capture, embedded host, ...) -- leave it


_force_utf8_streams()

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
)
log = logging.getLogger("ultimate_music_bot")

# -------------------------
# Env / Paths
# -------------------------
def get_discord_token() -> str:
    """Read bot token from environment.

    Supports: DISCORD_TOKEN, BOT_TOKEN, TOKEN
    """
    return os.getenv("DISCORD_TOKEN", os.getenv("BOT_TOKEN", os.getenv("TOKEN", ""))).strip()

DISCORD_TOKEN = get_discord_token()
# NOTE: Token is validated in main() at the bottom so this file can be imported safely.

DATA_DIR = os.getenv("MUSICBOT_DATA_DIR", "./data")
os.makedirs(DATA_DIR, exist_ok=True)

# Optional: log to a rotating file (set LOG_TO_FILE=1)
if os.getenv("LOG_TO_FILE", "").strip().lower() in ("1", "true", "yes", "on"):
    try:
        from logging.handlers import RotatingFileHandler
        log_path = os.path.join(DATA_DIR, "bot.log")
        fh = RotatingFileHandler(log_path, maxBytes=5 * 1024 * 1024, backupCount=3, encoding="utf-8")
        fh.setFormatter(logging.Formatter("%(asctime)s | %(levelname)s | %(name)s | %(message)s"))
        logging.getLogger().addHandler(fh)
        log.info("File logging enabled: %s", log_path)
    except Exception as e:
        log.warning("Cannot enable file logging: %s", e)


DATA_PATH = Path(DATA_DIR)

# FFmpeg executable (override via env: FFMPEG_PATH="/path/to/ffmpeg")
FFMPEG_PATH = (os.getenv("FFMPEG_PATH", "ffmpeg") or "ffmpeg").strip() or "ffmpeg"

# -------------------------
# Host OS detection & auto CPU/thread config
# -------------------------
_HOST_OS = platform.system().lower()  # 'windows', 'linux', 'darwin'
_HOST_ARCH = platform.machine().lower()
# Visible logical CPUs. On a container the cgroup quota may be lower; we detect that below.
_VISIBLE_CPUS = max(1, os.cpu_count() or 1)

def _detect_cpu_limit() -> int:
    """Return the real CPU ceiling, accounting for container limits.

    On Linux, read /sys/fs/cgroup/cpu.max (cgroup v2) or /sys/fs/cgroup/cpu/cpu.cfs_quota_us
    (cgroup v1) to find the quota. A quota of 200000 with period 100000 means 2 CPUs,
    regardless of what os.cpu_count() reports. Falls back to visible CPU count.
    """
    try:
        if _HOST_OS == "linux":
            # cgroup v2
            try:
                with open("/sys/fs/cgroup/cpu.max", "r", encoding="utf-8", errors="ignore") as f:
                    parts = f.read().strip().split()
                    if len(parts) >= 2 and parts[0] != "max":
                        quota, period = int(parts[0]), int(parts[1])
                        if period > 0 and quota > 0:
                            return max(1, quota // period)
            except Exception:
                pass
            # cgroup v1
            try:
                with open("/sys/fs/cgroup/cpu/cpu.cfs_quota_us", "r", encoding="utf-8", errors="ignore") as f:
                    quota = int(f.read().strip())
                with open("/sys/fs/cgroup/cpu/cpu.cfs_period_us", "r", encoding="utf-8", errors="ignore") as f:
                    period = int(f.read().strip())
                if period > 0 and quota > 0:
                    return max(1, quota // period)
            except Exception:
                pass
    except Exception:
        pass
    return _VISIBLE_CPUS

# Real CPU ceiling for the container/process. Everything thread-pool / concurrency config
# below is derived from this, so on a 1-vCore VPS that reports 8 CPUs the bot sees 1.
EFFECTIVE_CPUS = _detect_cpu_limit()

def _auto_ffmpeg_threads() -> int:
    """FFmpeg thread count for audio.

    The audio filter chain is serial (one-in, one-out), so extra threads only add scheduler
    contention -- measured: 1 thread is faster AND cheaper than auto even on 4 cores. The
    long-song slowdown users reported was partly this contention compounding over hours.
    BUT: on a multi-core bare host the *decoder* can still benefit from 2 threads for format
    negotiation on very large (1h+) segments. We cap at 2 to get that decode parallelism
    without the filter-graph contention.
    """
    env = os.getenv("FFMPEG_THREADS", "").strip()
    if env:
        try:
            return max(0, int(env))
        except ValueError:
            pass
    # Auto: 1 thread is optimal for serial chains; allow 2 if we have headroom and the user
    # hasn't already constrained with FFMPEG_THREADS in .env.
    return min(2, EFFECTIVE_CPUS)

def _auto_ffmpeg_filter_threads() -> int:
    """FFmpeg filter graph threads.

    Filter chains here are serial, so 1 is optimal. On long streams (1h+), a stalled
    multi-thread filter graph accumulates scheduling drift; 1 thread keeps timing tight.
    """
    env = os.getenv("FFMPEG_FILTER_THREADS", "").strip()
    if env:
        try:
            return max(0, int(env))
        except ValueError:
            pass
    return 1  # always 1 for serial audio chains

FFMPEG_THREADS = _auto_ffmpeg_threads()
FFMPEG_FILTER_THREADS = _auto_ffmpeg_filter_threads()


# -------------------------
# Disk Audio Cache (fast replay)
# -------------------------
AUDIO_CACHE_DIR = DATA_PATH / "audio_cache"
AUDIO_CACHE_DIR.mkdir(parents=True, exist_ok=True)
MAX_CACHE_SIZE_GB = float(os.getenv("AUDIO_CACHE_MAX_GB", "5"))
CACHE_ENABLE = os.getenv("AUDIO_CACHE_ENABLE", "1") == "1"
# If "1", the first play will wait until the track is cached before playing (slower start, best for replay).
CACHE_BLOCKING_FIRST = os.getenv("AUDIO_CACHE_BLOCKING_FIRST", "0") == "1"
AUDIO_CACHE_MIN_FILE_BYTES = int(os.getenv("AUDIO_CACHE_MIN_FILE_BYTES", "30000"))
# Hard ceiling on one cache remux. A stream copy of a normal song finishes in seconds; this
# only ever fires on a CDN socket that stalled without closing, which would otherwise hold an
# executor thread for the lifetime of the process.
CACHE_DL_TIMEOUT = float(os.getenv("CACHE_DL_TIMEOUT", "900"))

# Lyrics fetch policy:
# - legal: only YouTube CC, LRClib, Musixmatch snippet
# - links: if no legal lyrics found, show trusted links and ask user to paste lyrics (user responsibility)
LYRICS_MODE = os.getenv("LYRICS_MODE", "legal").strip().lower()  # legal | links

# If "1", prefetch the next track in queue while current track is playing.
CACHE_PREFETCH = os.getenv("AUDIO_CACHE_PREFETCH", "1") == "1"

# Volume safety: cap max volume to reduce distortion/clipping.
VOLUME_MAX_PERCENT = int(os.getenv("VOLUME_MAX_PERCENT", "150"))
VOLUME_MAX_PERCENT = max(50, min(200, VOLUME_MAX_PERCENT))
VOLUME_MAX = VOLUME_MAX_PERCENT / 100.0

CACHE_FILE = os.path.join(DATA_DIR, "track_cache.json")
STATE_FILE = os.path.join(DATA_DIR, "guild_state.json")
# Written on shutdown, read once on the next boot, then cleared. Separate from guild_state.json
# on purpose: settings must survive forever, a resume snapshot must expire.
RESUME_FILE = os.path.join(DATA_DIR, "resume_state.json")
METRICS_FILE = os.path.join(DATA_DIR, "metrics.json")

YTDLP_COOKIES_FILE = os.getenv("YTDLP_COOKIES_FILE", "cookies.txt")  # optional
COOKIE_BACKUP_FILE = os.path.join(DATA_DIR, "cookies_source_backup.txt")

def _resolve_cookie_path() -> Optional[str]:
    """Resolve cookie file path robustly across panels/working directories."""
    p = (YTDLP_COOKIES_FILE or "").strip()
    if not p:
        return None
    # 1) As-is
    if os.path.exists(p):
        return p
    # 2) Relative to script dir
    try:
        here = os.path.dirname(os.path.abspath(__file__))
        cand = os.path.join(here, p)
        if os.path.exists(cand):
            return cand
    except Exception:
        pass
    # 3) Relative to DATA_DIR
    cand = os.path.join(DATA_DIR, os.path.basename(p))
    if os.path.exists(cand):
        return cand
    return None

def _cookiefile_is_probably_valid(path: str) -> bool:
    """Accept complete Netscape exports containing at least one relevant cookie."""
    relevant = False
    try:
        with open(path, encoding="utf-8-sig", errors="replace") as stream:
            for line in stream:
                if not line.strip() or (line.startswith("#") and not line.startswith(_HTTPONLY_PREFIX)):
                    continue
                fields = _split_cookie_row(line)
                if not fields or not fields[5]:
                    return False
                relevant |= _cookie_domain_allowed(fields[0])
    except OSError:
        return False
    return relevant


def _file_sha256(path: str) -> Optional[str]:
    """Content hash of a file, or None if unreadable."""
    try:
        h = hashlib.sha256()
        with open(path, "rb") as fh:
            for chunk in iter(lambda: fh.read(65536), b""):
                h.update(chunk)
        return h.hexdigest()
    except Exception:
        return None


def _make_writable(path: str) -> None:
    """Clear the read-only bit so we can copy onto this file.

    Earlier versions chmod'ed both the backup and the user's cookies.txt to 0o444, which made
    every later refresh fail with PermissionError (and on Windows set the read-only attribute,
    blocking the user's own re-export). We now always restore write permission first.
    """
    try:
        if os.path.exists(path):
            os.chmod(path, 0o644)
    except Exception:
        pass


def _sync_cookie_backup() -> Optional[str]:
    """Read the user's export and publish only complete snapshots to the backup."""
    if not (YTDLP_COOKIES_FILE or "").strip():
        return None
    source = _resolve_cookie_path()
    fallback = COOKIE_BACKUP_FILE if _cookiefile_is_probably_valid(COOKIE_BACKUP_FILE) else None
    if not source or not os.path.isfile(source):
        return fallback
    digest = _file_sha256(source)
    if fallback and digest == _file_sha256(fallback):
        return fallback

    staging = None
    try:
        with tempfile.NamedTemporaryFile(dir=DATA_DIR, delete=False) as snapshot:
            staging = Path(snapshot.name)
            with open(source, "rb") as stream:
                shutil.copyfileobj(stream, snapshot)
        if _file_sha256(staging) != digest or not _cookiefile_is_probably_valid(staging):
            return fallback
        os.replace(staging, COOKIE_BACKUP_FILE)
        return COOKIE_BACKUP_FILE
    except OSError as exc:
        log.warning("Could not refresh cookie backup: %s", exc)
        return fallback or (source if _cookiefile_is_probably_valid(source) else None)
    finally:
        if staging is not None:
            staging.unlink(missing_ok=True)


# ---------------------------------------------------------------------------
# Runtime cookie jar (persistent — this is what keeps a YouTube session alive)
# ---------------------------------------------------------------------------
# yt-dlp writes the cookie jar back to `cookiefile` when the YoutubeDL context exits:
#   YoutubeDL.__exit__ -> close() -> save_cookies() -> YoutubeDLCookieJar.save()
#
# That write-back is not an optimisation, it is how the session survives. YouTube rotates
# the cookies that actually carry the login -- __Secure-3PSIDTS, SIDCC,
# __Secure-3PSIDCC -- and hands the new values back as Set-Cookie on ordinary Innertube
# calls. Whoever holds the jar must keep them.
#
# The previous design gave yt-dlp a fresh temp copy per call and deleted it in a `finally`
# block, so the refreshed values were discarded every single time and every extraction
# replayed the same original snapshot. Once YouTube rotated that snapshot out, the account
# was permanently unauthenticated ("The provided YouTube account cookies are no longer
# valid ... likely been rotated"), yt-dlp fell back to its anonymous client set, and an
# unauthenticated datacenter IP is precisely what YouTube blocks. Locally it looked fine
# because a desktop IP is not blocked when anonymous; on a VPS it is.
#
# Fix: keep ONE long-lived jar that yt-dlp owns and is allowed to update in place, seeded
# from the user's cookies.txt and re-seeded only when the user uploads a new export. The
# user's own file is still never handed to yt-dlp.
COOKIE_RUNTIME_FILE = os.path.join(DATA_DIR, "cookies_runtime.txt")
COOKIE_SEED_STAMP_FILE = os.path.join(DATA_DIR, "cookies_runtime.seed")

# Only these domains are copied into the runtime jar. A browser export is usually a few
# thousand rows of unrelated ad-tech cookies, none of which the YouTube extractor reads
# (_youtube_cookies is just _get_cookies('https://www.youtube.com')). Dropping them keeps
# the jar small and avoids shipping unrelated sessions to Google. YTDLP_COOKIE_FILTER=0
# seeds the export verbatim.
COOKIE_KEEP_DOMAIN_SUFFIXES = (
    "youtube.com", "youtu.be", "google.com", "googlevideo.com", "ytimg.com",
    "youtube-nocookie.com", "googleapis.com", "gstatic.com", "googleusercontent.com",
)

# yt-dlp reads the jar when YoutubeDL() is constructed and writes it at close(). Two
# overlapping instances sharing one path would race and the loser's rotation update would
# be lost -- the very bug above. Writable users are serialised here for the whole
# YoutubeDL lifetime; every other caller gets a read-only snapshot instead.
_COOKIE_JAR_LOCK = threading.Lock()
COOKIE_JAR_LOCK_TIMEOUT = 30.0

# Mirrors yt-dlp's YoutubeBaseInfoExtractor._has_auth_cookies: LOGIN_INFO must be present
# together with at least one of these. A cookies.txt that satisfies neither is not an
# authenticated export, no matter how large it is.
COOKIE_AUTH_SID_NAMES = ("SAPISID", "__Secure-1PAPISID", "__Secure-3PAPISID")

_NETSCAPE_HEADER = "# Netscape HTTP Cookie File\n"
# Netscape files mark HttpOnly cookies by prefixing the domain field. It looks like a
# comment but it is a real row, and LOGIN_INFO / __Secure-* are HttpOnly, so a parser that
# skips every '#' line concludes an authenticated jar has no auth cookies. yt-dlp writes
# this prefix on save even when the browser export omitted it.
_HTTPONLY_PREFIX = "#HttpOnly_"


def _cookie_domain_allowed(domain: str) -> bool:
    d = (domain or "").lstrip(".").lower()
    return any(d == suffix or d.endswith("." + suffix) for suffix in COOKIE_KEEP_DOMAIN_SUFFIXES)


def _split_cookie_row(line: str) -> Optional[List[str]]:
    """Return the 7 Netscape fields of a cookie row, or None if the line is not one."""
    s = line.rstrip("\n").rstrip("\r")
    if s.startswith(_HTTPONLY_PREFIX):
        s = s[len(_HTTPONLY_PREFIX):]
    elif s.startswith("#") or not s.strip():
        return None
    parts = s.split("\t")
    return parts if len(parts) >= 7 else None


def scan_cookiefile(path: str) -> Dict[str, Any]:
    """Answer 'would yt-dlp consider these authenticated YouTube cookies?'.

    Deliberately reproduces yt-dlp's own predicate rather than guessing from file size:
    a 150 KB export whose extension stripped the HttpOnly rows has no LOGIN_INFO and is
    silently anonymous, which is the failure that is hardest to see from the outside.
    """
    out: Dict[str, Any] = {
        "exists": False, "rows": 0, "kept": 0, "youtube_rows": 0,
        "names": set(), "has_login_info": False, "has_sapisid": False,
        "authenticated": False, "expired_auth": 0,
    }
    try:
        if not os.path.exists(path):
            return out
        out["exists"] = True
        now = time.time()
        with open(path, "r", encoding="utf-8", errors="ignore") as f:
            for line in f:
                parts = _split_cookie_row(line)
                if not parts:
                    continue
                out["rows"] += 1
                domain, expires, name = parts[0], parts[4], parts[5]
                if not _cookie_domain_allowed(domain):
                    continue
                out["kept"] += 1
                if "youtube.com" not in domain.lower():
                    continue
                out["youtube_rows"] += 1
                out["names"].add(name)
                # expires == "0" means a session cookie, which yt-dlp keeps (ignore_expires).
                if name == "LOGIN_INFO" or name in COOKIE_AUTH_SID_NAMES:
                    try:
                        exp = float(expires)
                    except Exception:
                        exp = 0.0
                    if exp and exp < now:
                        out["expired_auth"] += 1
    except Exception:
        return out
    out["has_login_info"] = "LOGIN_INFO" in out["names"]
    out["has_sapisid"] = any(n in out["names"] for n in COOKIE_AUTH_SID_NAMES)
    out["authenticated"] = bool(out["has_login_info"] and out["has_sapisid"])
    return out


def _write_seeded_jar(src: str, dst: str) -> int:
    """Copy src -> dst as a Netscape jar, keeping only Google/YouTube rows.

    Rows are copied verbatim (including any #HttpOnly_ prefix) so nothing about a cookie
    changes on the way in; only the set of rows is narrowed.
    """
    keep_all = os.getenv("YTDLP_COOKIE_FILTER", "1").strip().lower() in ("0", "false", "no")
    tmp = f"{dst}.tmp-{os.getpid()}-{uuid.uuid4().hex[:8]}"
    written = 0
    with open(src, "r", encoding="utf-8", errors="ignore") as fin, \
            open(tmp, "w", encoding="utf-8", newline="\n") as fout:
        fout.write(_NETSCAPE_HEADER)
        fout.write("# Generated by the music bot. yt-dlp owns this file and rewrites it.\n")
        for line in fin:
            parts = _split_cookie_row(line)
            if not parts:
                continue
            if keep_all or _cookie_domain_allowed(parts[0]):
                fout.write(line if line.endswith("\n") else line + "\n")
                written += 1
    _make_writable(dst)
    os.replace(tmp, dst)
    return written


def _seed_runtime_cookiejar() -> Optional[str]:
    """Create or re-seed the long-lived runtime jar. Caller must hold _COOKIE_JAR_LOCK."""
    src = _sync_cookie_backup()
    if not src or not os.path.exists(src):
        return None

    src_hash = _file_sha256(src)
    stamp = None
    try:
        with open(COOKIE_SEED_STAMP_FILE, "r", encoding="utf-8") as f:
            stamp = (f.read().strip() or None)
    except Exception:
        stamp = None

    if os.path.exists(COOKIE_RUNTIME_FILE) and src_hash and stamp == src_hash:
        # Already seeded from this export. Keep the live jar untouched: it holds the
        # rotated cookies YouTube has since issued, which are NEWER than the export.
        # Re-seeding here would be the old bug in slow motion.
        #
        # One exception, and it is not hypothetical: if the jar has lost its login while the
        # export still has one, keeping it means running anonymously forever. _release()
        # normally catches that transition and drops the stamp, but it only sees it inside the
        # process where it happened -- a crash, a kill, or a jar left behind by an older build
        # leaves the stamp in place and the bot permanently de-authenticated with no signal.
        # Comparing the two files is cheap and makes the stuck state self-healing.
        live = scan_cookiefile(COOKIE_RUNTIME_FILE)
        if live["authenticated"] or not scan_cookiefile(src)["authenticated"]:
            return COOKIE_RUNTIME_FILE
        log.warning(
            "Runtime cookie jar lost its YouTube login (LOGIN_INFO=%s, SAPISID-family=%s, "
            "%d rows) while cookies.txt still has one. Re-seeding from cookies.txt. If this "
            "keeps happening, the export is stale: re-export from a logged-in tab and close "
            "that tab WITHOUT logging out.",
            live["has_login_info"], live["has_sapisid"], live["rows"],
        )

    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        kept = _write_seeded_jar(src, COOKIE_RUNTIME_FILE)
        if src_hash:
            with open(COOKIE_SEED_STAMP_FILE, "w", encoding="utf-8") as f:
                f.write(src_hash)
        scan = scan_cookiefile(COOKIE_RUNTIME_FILE)
        log.info(
            "Seeded runtime cookie jar: %s (%d rows kept, authenticated=%s)",
            COOKIE_RUNTIME_FILE, kept, scan["authenticated"],
        )
        if not scan["authenticated"]:
            log.warning(
                "cookies.txt has no usable YouTube login (LOGIN_INFO=%s, SAPISID-family=%s). "
                "yt-dlp will run ANONYMOUSLY, which YouTube blocks on server IPs. Re-export "
                "cookies.txt from a logged-in YouTube tab with an extension that keeps "
                "HttpOnly cookies.",
                scan["has_login_info"], scan["has_sapisid"],
            )
        elif scan["expired_auth"]:
            log.warning(
                "%d YouTube auth cookie(s) in cookies.txt are already expired. Re-export.",
                scan["expired_auth"],
            )
        # Reset the deauth timestamp on successful reseed - this fixes the issue where
        # the bot still reports "YouTube đã đăng xuất" even after a fresh cookies.txt is loaded.
        global _COOKIE_DEAUTH_AT
        _COOKIE_DEAUTH_AT = 0.0
        return COOKIE_RUNTIME_FILE
    except Exception as e:
        log.warning("Could not seed runtime cookie jar: %s", e)
        return COOKIE_RUNTIME_FILE if os.path.exists(COOKIE_RUNTIME_FILE) else None


def _snapshot_runtime_cookiejar(path: str) -> Tuple[Optional[str], Any]:
    """Disposable read-only copy, for callers that must not hold the writable jar."""
    tmp = os.path.join(
        DATA_DIR,
        f"cookies_snapshot_{int(time.time()*1000)}_{os.getpid()}_{uuid.uuid4().hex[:8]}.txt",
    )
    try:
        shutil.copyfile(path, tmp)
    except Exception as e:
        log.warning("Failed to snapshot cookie jar: %s", e)
        return None, (lambda: None)

    def _cleanup():
        try:
            os.remove(tmp)
        except Exception:
            pass

    return tmp, _cleanup


def acquire_runtime_cookiejar(*, writable: bool = True, wait_for_snapshot: bool = True) -> Tuple[Optional[str], Any]:
    """Return (cookiefile_path, release) for one yt-dlp run.

    `writable=True` hands over the shared jar and holds a lock for the caller's whole
    YoutubeDL lifetime, so yt-dlp's save-on-close lands before the next reader opens it.
    Release MUST be called after the YoutubeDL context has exited, never before.

    `writable=False` returns a throwaway snapshot: correct for search/autocomplete, which
    are the concurrent paths and have no rotation worth keeping.
    """
    if not writable:
        if not _COOKIE_JAR_LOCK.acquire(blocking=wait_for_snapshot):
            return None, (lambda: None)
        try:
            path = _seed_runtime_cookiejar()
            return _snapshot_runtime_cookiejar(path) if path else (None, (lambda: None))
        finally:
            _COOKIE_JAR_LOCK.release()

    if not _COOKIE_JAR_LOCK.acquire(timeout=COOKIE_JAR_LOCK_TIMEOUT):
        # Another extraction is mid-flight. Degrade to a snapshot rather than block a
        # player thread: we lose this run's rotation update, not the session.
        log.warning("Cookie jar busy for %.0fs; using a read-only snapshot for this run.",
                    COOKIE_JAR_LOCK_TIMEOUT)
        with _COOKIE_JAR_LOCK:
            path = _seed_runtime_cookiejar()
        return _snapshot_runtime_cookiejar(path) if path else (None, (lambda: None))

    try:
        path = _seed_runtime_cookiejar()
    except Exception:
        path = None
    if not path:
        try:
            _COOKIE_JAR_LOCK.release()
        except Exception:
            pass
        return None, (lambda: None)

    released = False
    was_authenticated = scan_cookiefile(path)["authenticated"]

    def _release():
        nonlocal released
        if released:
            return
        released = True
        # yt-dlp has just written the jar. If the session came in authenticated and went out
        # anonymous, YouTube did not merely rotate the cookies -- it cleared LOGIN_INFO, i.e.
        # it logged this session out (see YoutubeBaseInfoExtractor._request_webpage, which
        # reports "cookies are no longer valid" on exactly that transition).
        #
        # Left alone, that logged-out jar is now permanent: the seed stamp still matches the
        # user's export, so _seed_runtime_cookiejar() would keep it and every later call would
        # be anonymous with no way back short of deleting files by hand. Dropping the stamp
        # sends the next call back to the user's export, which is no worse than a fresh boot
        # and recovers from a one-off clear.
        try:
            if was_authenticated and not scan_cookiefile(path)["authenticated"]:
                global _COOKIE_DEAUTH_AT
                _COOKIE_DEAUTH_AT = time.time()
                try:
                    os.remove(COOKIE_SEED_STAMP_FILE)
                except Exception:
                    pass
                log.error(
                    "YouTube logged this cookie session out (LOGIN_INFO was cleared during the "
                    "request). The runtime jar has been invalidated and will be re-seeded from "
                    "cookies.txt. If this repeats, the export is stale: re-export from a "
                    "logged-in tab, then close that tab WITHOUT logging out -- logging out, or "
                    "letting the browser keep using the session, invalidates the cookies you "
                    "exported."
                )
        except Exception:
            pass
        try:
            _COOKIE_JAR_LOCK.release()
        except Exception:
            pass

    return path, _release


# Set when YouTube last cleared the session's login during a request, so /cookies can say so.
_COOKIE_DEAUTH_AT: float = 0.0

SPOTIFY_OEMBED = "https://open.spotify.com/oembed"

def _sweep_orphan_cookie_temps() -> int:
    """Delete leftover per-call cookie copies in DATA_DIR.

    The previous design created one `cookies_runtime_<ts>_<pid>_<rand>.txt` per extraction and
    deleted it in a finally block; anything that died mid-call left the file behind, so a
    long-lived install can hold hundreds of full copies of the user's cookie export on disk.
    Snapshots from the read-only path leak the same way if the process is killed. Both are
    disposable by definition, so sweeping at startup is safe -- COOKIE_RUNTIME_FILE has no
    suffix and is never matched.
    """
    removed = 0
    try:
        for name in os.listdir(DATA_DIR):
            if not name.endswith(".txt"):
                continue
            if not (name.startswith("cookies_snapshot_") or name.startswith("cookies_runtime_")):
                continue
            try:
                os.remove(os.path.join(DATA_DIR, name))
                removed += 1
            except Exception:
                pass
    except Exception:
        pass
    return removed


# Log cookies status once at startup
try:
    _orphans = _sweep_orphan_cookie_temps()
    if _orphans:
        log.info("Removed %d orphaned cookie temp file(s) from %s", _orphans, DATA_DIR)
    _cookie_src = _resolve_cookie_path()
    if _cookie_src and os.path.isfile(_cookie_src):
        log.info("YouTube cookies source: %s (size=%d bytes)", _cookie_src, os.path.getsize(_cookie_src))
    with _COOKIE_JAR_LOCK:
        _startup_cookie_jar = _seed_runtime_cookiejar()
    if _startup_cookie_jar and not _cookie_src:
        log.info("YouTube cookie export missing; using backup: %s", COOKIE_BACKUP_FILE)
    if not _startup_cookie_jar and (YTDLP_COOKIES_FILE or "").strip():
        # Name every path that was tried. "I uploaded cookies.txt and it still says not
        # found" is almost always a path mismatch -- the panel's working directory is not
        # the script directory -- and without this line there is nothing to compare against.
        _tried = [YTDLP_COOKIES_FILE or "(YTDLP_COOKIES_FILE is empty)"]
        try:
            _tried.append(os.path.join(os.path.dirname(os.path.abspath(__file__)), YTDLP_COOKIES_FILE or "cookies.txt"))
        except Exception:
            pass
        _tried.append(os.path.join(DATA_DIR, os.path.basename(YTDLP_COOKIES_FILE or "cookies.txt")))
        log.info(
            "No usable YouTube cookie file; public videos will be tried anonymously. "
            "Looked for: %s | cwd=%s. Set YTDLP_COOKIES_FILE if you use an export.",
            " ; ".join(_tried), os.getcwd(),
        )
except Exception:
    pass

# -------------------------
# yt-dlp YouTube readiness (EJS + JS runtime)
# -------------------------
# As of yt-dlp 2025.11+ YouTube extraction increasingly requires:
#   - yt-dlp-ejs (ships with yt-dlp[default] and official binaries)
#   - an external JS runtime (Deno recommended/enabled by default)
# We auto-install/prepare these when possible on hosts without apt-get.

_YT_STACK_READY: Optional[bool] = None
_JS_RUNTIME_PATH: Optional[str] = None
DENO_BIN_DIR = os.path.join(DATA_DIR, "bin")
_IS_WINDOWS = platform.system().lower() == "windows"
_DENO_EXE_NAME = "deno.exe" if _IS_WINDOWS else "deno"
DENO_BIN_PATH = os.path.join(DENO_BIN_DIR, _DENO_EXE_NAME)

# platform/arch -> Deno release asset suffix. Keys are (system, normalized_arch).
_DENO_ASSETS = {
    ("linux", "x86_64"): "x86_64-unknown-linux-gnu.zip",
    ("linux", "aarch64"): "aarch64-unknown-linux-gnu.zip",
    ("windows", "x86_64"): "x86_64-pc-windows-msvc.zip",
    ("darwin", "x86_64"): "x86_64-apple-darwin.zip",
    ("darwin", "aarch64"): "aarch64-apple-darwin.zip",
}

def _deno_asset_suffix() -> Optional[str]:
    """Pick the Deno release asset for this host, or None if unsupported."""
    system = platform.system().lower()
    machine = platform.machine().lower()
    if machine in ("x86_64", "amd64"):
        arch = "x86_64"
    elif machine in ("aarch64", "arm64"):
        arch = "aarch64"
    else:
        return None
    return _DENO_ASSETS.get((system, arch))

def _prepend_path(dirpath: str) -> None:
    try:
        cur = os.environ.get("PATH", "")
        if dirpath and dirpath not in cur.split(os.pathsep):
            os.environ["PATH"] = dirpath + os.pathsep + cur
    except Exception:
        pass

def _have_ejs() -> bool:
    # yt-dlp checks yt_dlp.dependencies.yt_dlp_ejs
    try:
        from yt_dlp.dependencies import yt_dlp_ejs as _has_ejs  # type: ignore
        return bool(_has_ejs)
    except Exception:
        pass
    # some environments expose it as a top-level module
    try:
        import yt_dlp_ejs  # type: ignore  # noqa: F401
        return True
    except Exception:
        return False

def _pip_install(spec: str) -> bool:
    try:
        subprocess.check_call([sys.executable, "-m", "pip", "install", "-U", spec])
        return True
    except Exception as e:
        log.warning("pip install failed for %s: %s", spec, e)
        return False

def ensure_ytdlp_ejs() -> bool:
    if _have_ejs():
        return True
    # Most reliable: install yt-dlp default extras (includes yt-dlp-ejs)
    if os.getenv("AUTO_INSTALL_EJS", "1").strip().lower() in ("1", "true", "yes"):
        log.warning("yt-dlp-ejs not found. Attempting to install yt-dlp[default] ...")
        if _pip_install("yt-dlp[default]"):
            return _have_ejs()
    return False

def ensure_deno() -> Optional[str]:
    # If deno exists in PATH, use it
    try:
        p = shutil.which("deno")
        if p:
            return p
    except Exception:
        pass

    # If we already downloaded it, use it
    if os.path.exists(DENO_BIN_PATH):
        if not _IS_WINDOWS:
            try:
                os.chmod(DENO_BIN_PATH, 0o755)
            except Exception:
                pass
        _prepend_path(DENO_BIN_DIR)
        return DENO_BIN_PATH

    # Auto-download Deno into ./data/bin (Linux / Windows / macOS)
    if os.getenv("AUTO_INSTALL_DENO", "1").strip().lower() not in ("1", "true", "yes"):
        return None

    asset_suffix = _deno_asset_suffix()
    if not asset_suffix:
        log.warning(
            "No prebuilt Deno asset for this host (%s/%s). Install deno manually and ensure it is on PATH.",
            platform.system(), platform.machine(),
        )
        return None

    try:
        os.makedirs(DENO_BIN_DIR, exist_ok=True)

        # Query GitHub for latest release
        api = "https://api.github.com/repos/denoland/deno/releases/latest"
        req = urllib.request.Request(api, headers={"User-Agent": "music-bot"})
        with urllib.request.urlopen(req, timeout=20) as resp:
            data = json.loads(resp.read().decode("utf-8", "replace"))

        assets = data.get("assets") or []
        url = None
        for a in assets:
            name = (a.get("name") or "")
            if name.endswith(asset_suffix):
                url = a.get("browser_download_url")
                break

        if not url:
            log.warning("Could not find Deno release asset for %s", asset_suffix)
            return None

        zpath = os.path.join(DENO_BIN_DIR, "deno_download.zip")
        log.info("Downloading Deno runtime from GitHub (asset=%s) ...", asset_suffix)
        # urlretrieve has no timeout and would hang startup forever on a stalled connection.
        dl_req = urllib.request.Request(url, headers={"User-Agent": "music-bot"})
        with urllib.request.urlopen(dl_req, timeout=60) as resp, open(zpath, "wb") as fh:
            shutil.copyfileobj(resp, fh)

        # Extract binary
        with zipfile.ZipFile(zpath) as zf:
            members = zf.namelist()
            deno_member = None
            for m in members:
                if m.endswith("/" + _DENO_EXE_NAME) or m == _DENO_EXE_NAME:
                    deno_member = m
                    break
            if not deno_member:
                # fallback: first file whose basename matches
                for m in members:
                    if m.split("/")[-1] == _DENO_EXE_NAME:
                        deno_member = m
                        break
            if not deno_member:
                log.warning("Downloaded Deno zip but could not locate %s inside.", _DENO_EXE_NAME)
                return None

            zf.extract(deno_member, DENO_BIN_DIR)
            extracted = os.path.join(DENO_BIN_DIR, deno_member)
            # If extracted into subdir, move it
            if extracted != DENO_BIN_PATH:
                try:
                    os.replace(extracted, DENO_BIN_PATH)
                except Exception:
                    shutil.copyfile(extracted, DENO_BIN_PATH)

        try:
            os.remove(zpath)
        except Exception:
            pass

        if not _IS_WINDOWS:
            os.chmod(DENO_BIN_PATH, 0o755)
        _prepend_path(DENO_BIN_DIR)
        log.info("Deno installed at %s", DENO_BIN_PATH)
        return DENO_BIN_PATH

    except Exception as e:
        log.warning("Could not auto-install Deno: %s", e)
        return None

def _ytdlp_version_tuple() -> Optional[Tuple[int, int, int]]:
    """yt-dlp's version as (year, month, day). It has no top-level __version__."""
    try:
        from yt_dlp.version import __version__ as v
        parts = [int(x) for x in str(v).split(".")[:3]]
        while len(parts) < 3:
            parts.append(1)
        return (parts[0], parts[1], parts[2])
    except Exception:
        return None


def warn_if_ytdlp_stale() -> Optional[int]:
    """Log how old the installed yt-dlp is. Returns age in days, or None if unknown.

    Worth its own check because staleness is the most common cause of "YouTube suddenly
    blocks my bot": YouTube changes its player and client attestation continuously, and each
    change is patched upstream within days. A build a few months old loses whole client
    families at once -- it stops being able to produce audio-only formats and silently drops
    to itag 18, or fails outright with "The page needs to be reloaded". No amount of correct
    cookie handling compensates for that, so it must be visible in the boot log.
    """
    ver = _ytdlp_version_tuple()
    if not ver:
        return None
    try:
        released = time.mktime((ver[0], ver[1], ver[2], 12, 0, 0, 0, 1, -1))
        age = int((time.time() - released) // 86400)
    except Exception:
        return None

    label = ".".join(str(x) for x in ver)
    if age >= 45:
        log.error(
            "yt-dlp %s is %d days old. YouTube extraction breaks routinely and is fixed "
            "upstream within days, so this is very likely why playback fails or is stuck on "
            "low quality. Fix: pip install -U \"yt-dlp[default]\"",
            label, age,
        )
    elif age >= 21:
        log.warning("yt-dlp %s is %d days old; consider pip install -U \"yt-dlp[default]\".", label, age)
    else:
        log.info("yt-dlp %s (%d days old).", label, age)
    return age


def ensure_youtube_stack() -> bool:
    global _YT_STACK_READY, _JS_RUNTIME_PATH
    if _YT_STACK_READY is not None:
        return _YT_STACK_READY

    warn_if_ytdlp_stale()
    ejs_ok = ensure_ytdlp_ejs()
    deno_path = ensure_deno()
    _JS_RUNTIME_PATH = deno_path or shutil.which("node") or shutil.which("nodejs")
    deno_ok = bool(deno_path)

    if not ejs_ok:
        log.warning("YouTube playback may fail: missing yt-dlp-ejs. Fix: set requirements to yt-dlp[default].")
    if not deno_ok:
        if _JS_RUNTIME_PATH:
            log.warning("Deno unavailable; falling back to JS runtime at %s.", _JS_RUNTIME_PATH)
        else:
            log.error(
                "NO JavaScript runtime available -> YouTube extraction WILL fail with 403/SABR/"
                "'did not return formats'. Fix: install Deno (https://deno.com) so it is on PATH, "
                "or set AUTO_INSTALL_DENO=1 on a supported platform."
            )

    _YT_STACK_READY = bool(ejs_ok and _JS_RUNTIME_PATH)
    return _YT_STACK_READY


# -------------------------
# Filters (FFmpeg audio filters)
# (FFmpeg audio filters)
# Notes:
# - Stacking is allowed but can be heavy; we cap selections.
# - "karaoke" is vocal reduction (center-cancel). Not perfect.
# -------------------------
# -------------------------
# Base HQ audio chain (always on)
# - Resample to 48k (Discord native) with soxr for cleaner output
# - High/low pass to remove rumble/hiss
# - Dynamic normalizer to keep volume consistent (less "rè" & sudden loudness)
# - Mild compressor to improve clarity (no harsh clipping)
# NOTE: Final gain + limiter are appended at runtime so you can safely boost volume.
# -------------------------
# -------------------------
# Disk Audio Cache
# -------------------------
class AudioCache:
    """
    Cache downloaded audio to disk for fast replay.

    Design goals:
    - Never modify the user's cookies.txt
    - Safe for concurrent calls (per-key locks)
    - Size-limited LRU eviction
    """

    def __init__(self, cache_dir: Path, max_size_gb: float):
        self.cache_dir = cache_dir
        self.max_size_bytes = int(max_size_gb * 1024 * 1024 * 1024)
        self.index_file = cache_dir / "index.json"
        self._lock = asyncio.Lock()
        self._key_locks: Dict[str, asyncio.Lock] = {}
        self.index: Dict[str, dict] = self._load_index()
        # Avoid excessive disk writes: only flush index occasionally.
        self._last_index_save = 0.0
        self._index_save_min_interval = float(os.getenv("AUDIO_CACHE_INDEX_SAVE_INTERVAL", "30"))

    def _load_index(self) -> Dict[str, dict]:
        try:
            if self.index_file.exists():
                return json.loads(self.index_file.read_text(encoding="utf-8"))
        except Exception as e:
            log.warning("Failed to load audio cache index: %s", e)
        return {}

    def _save_index(self) -> None:
        try:
            tmp = self.index_file.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.index, indent=2), encoding="utf-8")
            tmp.replace(self.index_file)
            self._last_index_save = time.time()
        except Exception as e:
            log.warning("Failed to save audio cache index: %s", e)

    def _maybe_save_index(self, *, force: bool = False) -> None:
        now = time.time()
        if force or (now - self._last_index_save) >= self._index_save_min_interval:
            self._save_index()

    def _key(self, url: str) -> str:
        return hashlib.sha256(url.encode("utf-8")).hexdigest()[:16]

    def _path(self, key: str) -> Path:
        return self.cache_dir / f"{key}.mka"

    def _get_total_size(self) -> int:
        total = 0
        for entry in self.index.values():
            try:
                p = Path(entry.get("path", ""))
                if p.exists():
                    total += p.stat().st_size
            except Exception:
                continue
        return total

    def _evict_if_needed(self) -> None:
        total = self._get_total_size()
        if total <= self.max_size_bytes:
            return

        # LRU eviction: remove oldest last_access until under limit
        items = sorted(self.index.items(), key=lambda kv: kv[1].get("last_access", 0))
        for key, entry in items:
            try:
                p = Path(entry.get("path", ""))
                sz = p.stat().st_size if p.exists() else 0
                if p.exists():
                    p.unlink()
                self.index.pop(key, None)
                total -= sz
                log.info("Evicted cached audio key=%s size=%s", key, sz)
                if total <= self.max_size_bytes:
                    break
            except Exception as e:
                log.warning("Failed to evict cache key=%s: %s", key, e)

        self._maybe_save_index(force=True)

    async def get(self, url: str) -> Optional[dict]:
        """Return cache entry dict if available (contains 'path' and optional metadata)."""
        key = self._key(url)
        async with self._lock:
            entry = self.index.get(key)
            if not entry:
                return None

            p = Path(entry.get("path", ""))
            if not p.exists():
                self.index.pop(key, None)
                self._maybe_save_index(force=True)
                return None

            entry["last_access"] = time.time()
            self._maybe_save_index()
            return dict(entry)

    async def ensure_cached(self, url: str, *, stream_url: Optional[str] = None, info: Optional[dict] = None) -> Optional[str]:
        """Background-friendly caching. Returns path if cached or successfully cached."""
        entry = await self.get(url)
        if entry:
            return entry.get("path")

        key = self._key(url)
        lock = self._key_locks.setdefault(key, asyncio.Lock())
        async with lock:
            # Re-check after acquiring lock
            entry = await self.get(url)
            if entry:
                return entry.get("path")
            try:
                return await self.download_and_cache(url, stream_url=stream_url, info=info)
            except Exception:
                return None

    async def download_and_cache(self, webpage_url: str, *, stream_url: Optional[str] = None, info: Optional[dict] = None) -> str:
        """Download audio and store to disk cache. Returns cached file path."""
        key = self._key(webpage_url)
        cache_path = self._path(key)

        # If file exists already, index it
        if cache_path.exists():
            async with self._lock:
                self.index[key] = {
                    "url": webpage_url,
                    "path": str(cache_path),
                    "cached_at": self.index.get(key, {}).get("cached_at", time.time()),
                    "last_access": time.time(),
                    "size": cache_path.stat().st_size,
                }
                self._maybe_save_index(force=True)
            return str(cache_path)

        # Resolve stream url (yt-dlp) only if caller didn't provide it
        if stream_url is None or info is None:
            stream_url, info = await ytdlp_get_stream_url(webpage_url)

        # Skip live streams for caching
        if info.get("is_live") or info.get("live_status") in ("is_live", "is_upcoming"):
            raise RuntimeError("Live streams are not cached")

        # Download to a temp path then atomically move
        tmp_path = cache_path.with_suffix(".tmp.mka")

        is_remote = str(stream_url).startswith(("http://", "https://"))
        ffmpeg_cmd = [
            # FFMPEG_PATH, not a bare "ffmpeg": this is the same binary the player uses, and
            # on hosts where ffmpeg is not on PATH the hardcoded name made caching fail
            # silently while playback (which does honour FFMPEG_PATH) kept working.
            FFMPEG_PATH,
            "-hide_banner",
            "-nostdin",
            "-loglevel", "error",
            "-y",
            # This one runs *while a track is playing*, so on a single-vCore host its thread
            # budget is taken straight out of the player's. -c:a copy below means there is no
            # decode to parallelise anyway.
            *ffmpeg_cpu_args(),
            *(shlex.split(ffmpeg_http_reconnect_flags()) if is_remote else []),
            # Same headers the URL was probed with -- see ffmpeg_header_args().
            *(ffmpeg_header_args((info or {}).get("http_headers")) if is_remote else []),
            "-rw_timeout", "20000000",
            "-i", stream_url,
            "-vn",
            # Stream copy: no re-encode, so the cache keeps the original opus/aac bits and
            # costs almost no CPU.
            "-c:a", "copy",
            "-f", "matroska",
            str(tmp_path),
        ]

        loop = asyncio.get_running_loop()
        try:
            await loop.run_in_executor(
                None,
                lambda: subprocess.run(
                    ffmpeg_cmd,
                    check=True,
                    capture_output=True,
                    # Without a timeout a stalled CDN socket pins an executor thread forever.
                    # The thread pool is shared, so a few of those starve every other job.
                    timeout=CACHE_DL_TIMEOUT,
                ),
            )
        except subprocess.TimeoutExpired:
            log.warning("FFmpeg cache download timed out after %ss: %s", CACHE_DL_TIMEOUT, cache_path.name)
            try:
                if tmp_path.exists():
                    tmp_path.unlink()
            except Exception:
                pass
            raise
        except subprocess.CalledProcessError as e:
            err = (e.stderr or b"").decode("utf-8", "ignore")
            log.warning("FFmpeg cache download failed: %s", err[-4000:])
            try:
                if tmp_path.exists():
                    tmp_path.unlink()
            except Exception:
                pass
            raise

        # Basic integrity check: avoid caching truncated/broken files.
        try:
            if (not tmp_path.exists()) or tmp_path.stat().st_size < AUDIO_CACHE_MIN_FILE_BYTES:
                raise RuntimeError(f"Cached file too small ({tmp_path.stat().st_size if tmp_path.exists() else 0} bytes)")
        except Exception as e:
            try:
                if tmp_path.exists():
                    tmp_path.unlink()
            except Exception:
                pass
            raise

        tmp_path.replace(cache_path)

        async with self._lock:
            self.index[key] = {
                "url": webpage_url,
                "path": str(cache_path),
                "cached_at": time.time(),
                "last_access": time.time(),
                "size": cache_path.stat().st_size,
                "title": info.get("title") or "",
                "duration": info.get("duration"),
                "thumbnail": info.get("thumbnail") or "",
                "channel": track_channel(info),
            }
            self._maybe_save_index(force=True)
            self._evict_if_needed()

        log.info("Cached audio key=%s size=%s", key, cache_path.stat().st_size)
        return str(cache_path)

    async def clear(self) -> None:
        async with self._lock:
            for entry in list(self.index.values()):
                try:
                    p = Path(entry.get("path", ""))
                    if p.exists():
                        p.unlink()
                except Exception:
                    pass
            self.index = {}
            self._save_index()

    async def stats(self) -> dict:
        async with self._lock:
            return {
                "enabled": True,
                "items": len(self.index),
                "size_bytes": self._get_total_size(),
                "max_bytes": self.max_size_bytes,
                "dir": str(self.cache_dir),
            }


audio_cache: Optional[AudioCache] = AudioCache(AUDIO_CACHE_DIR, MAX_CACHE_SIZE_GB) if CACHE_ENABLE else None

# ---------------------------------------------------------------------------- resampling
# Every base chain starts by resampling to 48 kHz (Discord's Opus rate). The *spec* for that
# stage is not hardcoded, because `resampler=soxr` needs ffmpeg to be built --with-libsoxr and
# many popular Windows builds are not -- including the "essentials" builds from gyan.dev.
# ffmpeg does not degrade gracefully there: it rejects the whole filtergraph, so a single soxr
# option turned the entire pipeline invalid and validate_audio_pipeline() fell all the way
# through to a bare resampler with no limiter at all.
#
# So chains carry a token here and validate_audio_pipeline() swaps in the best spec this
# binary actually accepts. The import-time value is deliberately the plainest one that every
# build supports: main() wraps the audio preflight in try/except, so an unresolved or
# unprobed token must never be able to produce a broken graph.
_RESAMPLE_TOKEN = "@RESAMPLE@"

# Per-pipeline preference, best first. The LAST entry of each list must need no optional
# library -- it is what gets used when the probe is skipped or everything else fails.
_RESAMPLE_CANDIDATES: Dict[str, Tuple[str, ...]] = {
    "legacy": (
        "aresample=48000:resampler=soxr:precision=28:async=1:first_pts=0",
        "aresample=48000:async=1:first_pts=0",
    ),
    "hq": (
        "aresample=48000:resampler=soxr:precision=33:cheby=1:dither_method=triangular",
        "aresample=48000:dither_method=triangular",
    ),
    "transparent": (
        "aresample=48000:resampler=soxr:precision=28",
        "aresample=48000",
    ),
    "cinematic": (
        "aresample=48000:resampler=soxr:precision=28",
        "aresample=48000",
    ),
}

BASE_AUDIO_CHAIN_LEGACY = _RESAMPLE_TOKEN + ",highpass=f=40,lowpass=f=18000"

# Kept byte-for-byte so AUDIO_PIPELINE=hq still reproduces the pre-2026-08-26 sound exactly.
# It is no longer the default, because for *music* it does three things that cost quality:
#   1. agate at -50 dBFS gates reverb tails, fade-ins and quiet intros -- that threshold sits
#      inside the dynamic range of real music, not just noise.
#   2. dynaudnorm(maxgain=10, targetrms=0.15) -> acompressor(makeup=2, i.e. x2 = +6 dB)
#      -> alimiter with auto-level on = three gain stages feeding a limiter. That is what
#      pumping and "everything sounds equally loud and flat" comes from.
#   3. equalizer=f=7000:g=-3 with width=2 octaves scoops ~3.5-14 kHz (all the presence and
#      air), while +2 @ 4k and +1 @ 10k push back against its own skirts.
BASE_AUDIO_CHAIN_HQ = ",".join([
    _RESAMPLE_TOKEN,
    "agate=threshold=-50dB:ratio=10:attack=5:release=50:makeup=1",
    "highpass=f=35:poles=2:width_type=q:width=0.707",
    "lowpass=f=19000:poles=2:width_type=q:width=0.707",
    "equalizer=f=7000:width_type=o:width=2:g=-3",
    "equalizer=f=80:width_type=o:width=1.5:g=1",
    "equalizer=f=250:width_type=o:width=2:g=-1",
    "equalizer=f=1500:width_type=o:width=2:g=1",
    "equalizer=f=4000:width_type=o:width=1.5:g=2",
    "equalizer=f=10000:width_type=o:width=2:g=1",
    "dynaudnorm=framelen=500:gausssize=15:peak=0.95:maxgain=10:targetrms=0.15:coupling=1",
    "acompressor=threshold=-20dB:ratio=2.5:attack=10:release=100:knee=6:makeup=2",
])

# Kept as the transparency reference: it fixes what is genuinely wrong with arbitrary YouTube
# uploads -- inconsistent loudness and subsonic rumble -- and otherwise leaves the music alone.
# `cinematic` is the default instead, because "leave it alone" is the right goal for a mastering
# chain and the wrong one for a Discord bot: what arrives here is already a lossy 44.1 kHz AAC
# stream that will be re-encoded to Opus at 64-128 kbps, so some of what was lost is worth
# putting back. Pick this one if you want the least processing possible.
BASE_AUDIO_CHAIN_TRANSPARENT = ",".join([
    # YouTube opus is already 48 kHz, so this is normally a pass-through. soxr precision=28
    # is transparent; the old precision=33:cheby=1 only bought CPU. dither_method is dropped
    # on purpose: dithering applies when the *resampler* outputs an integer format, but the
    # filters downstream negotiate float and the real 16-bit conversion happens later in
    # discord.py's `-f s16le`, which re-quantizes and throws that dither away.
    _RESAMPLE_TOKEN,
    # Rumble and DC offset are inaudible over Discord but still consume Opus bitrate and
    # limiter headroom. 22 Hz is below A0 (~27.5 Hz), so no musical fundamental is touched.
    "highpass=f=22:poles=1",
    # Loudness matching is the one process worth keeping for a queue of random uploads, which
    # routinely differ by more than 15 dB. Tuned for transparency, unlike the hq settings:
    #   targetrms=0  -> peak-based, not RMS-based. RMS mode chases a fixed level and so
    #                   deliberately flattens quiet passages; that is the wrong goal here.
    #   gausssize=31 -> FFmpeg's default smoothing window. hq used 15, reacting twice as
    #                   fast, which is audible as pumping on dynamic material.
    #   maxgain=4    -> caps the lift at +12 dB rather than +20 dB, so a quiet master gets
    #                   raised without dragging up its noise floor too.
    "dynaudnorm=framelen=500:gausssize=31:peak=0.95:maxgain=4:targetrms=0:coupling=1",
])

# The default. Goal: "cinematic" -- wide, weighted, every element distinct -- without the
# flattening that made `hq` sound loud and lifeless. Every stage below was measured against
# the real ffmpeg binary rather than picked by ear-free guesswork; the dB figures in the
# comments are from those runs (pink noise + tone beds, steady state, fixed seeds).
#
# Measured against `transparent` on the same material:
#   RMS         +0.26 dB normal / +6.17 dB quiet upload / +0.81 dB hot master
#   crest       14.36 dB vs 13.94 (input 11.19) -- transients survive BETTER, not worse
#   width       side-minus-mid +2.12 dB vs -0.01
#   loudness    I -9.6 LUFS vs -10.5, true peak -1.00 dBFS vs -0.80 (safer for Opus)
#
# Two things are deliberately absent:
#   * acompressor. Any setting that moved the needle cost 1-4 dB of level and bought no crest
#     factor at all (measured: 14.24 dB with a gentle compressor vs 14.29 without). A
#     compressor works against both halves of the brief -- dynamics and transients.
#   * loudnorm. Normalising to an absolute I=-14 lifts quiet uploads by +25 dB but makes
#     ordinary material 3.37 dB *quieter*, and it cannot adapt within a track.
BASE_AUDIO_CHAIN_CINEMATIC = ",".join([
    _RESAMPLE_TOKEN,
    # 24 Hz, 2 poles: -4.54 dB at 20 Hz, nothing at 30. Steeper than transparent's single
    # pole because the low shelf below adds energy right above this corner.
    "highpass=f=24:poles=2",
    # --- tone. Small moves, and each one measured, because the skirts of neighbouring bands
    # cancel each other: an earlier revision asked for -1.5 dB at 6.5 kHz and got -0.10.
    "equalizer=f=60:width_type=q:width=0.8:g=2.0",       # +1.78 @ 60 Hz   weight, not boom
    "equalizer=f=300:width_type=o:width=1.4:g=-2.2",     # -2.02 @ 300 Hz  unmask the mids
    "equalizer=f=1200:width_type=o:width=1.2:g=0.8",     # +0.85           body
    "equalizer=f=3200:width_type=o:width=1.0:g=2.0",     # +2.06           definition
    "equalizer=f=6500:width_type=o:width=0.7:g=-2.6",    # -1.29           de-harsh
    "equalizer=f=11000:width_type=o:width=1.4:g=1.8",    # +1.52           air
    # YouTube without cookies serves itag 18 -- 44.1 kHz AAC, nothing above ~15 kHz. No EQ can
    # lift a band that holds no signal, so this regenerates one from harmonics of 7.5 kHz and
    # up: measured -57.89 -> -53.93 dBFS above 16 kHz. ceil keeps the generated content below
    # Nyquist so it cannot alias back down. amount=2.0 gave -49.92 dBFS and reads as grit.
    "aexciter=level_in=1:level_out=1:amount=0.9:drive=6:blend=0:freq=7500:ceil=15500",
    # +28% on the side signal only; the mid (vocals, bass, kick) is untouched at mlev=1, so
    # this widens without hollowing out the centre or breaking mono compatibility.
    "stereotools=mlev=1:slev=1.28",
    # dynaudnorm buffers gausssize * framelen before emitting audio on a live input.
    # A five-frame window keeps peak normalization while limiting that buffer to two seconds.
    "dynaudnorm=framelen=400:gausssize=5:peak=0.92:maxgain=7:targetrms=0:coupling=1",
])

# alimiter's `level` option defaults to ENABLED, which normalizes the output back up to
# `limit` -- so the "safety limiter" was silently acting as yet another makeup-gain stage.
# For the new pipeline it does only its actual job: catch peaks. asc=1 uses the smoother
# average-cross release, which is less audible on dense material.
FINAL_LIMITER_SAFETY = "alimiter=limit=0.97:attack=5:release=50:asc=1:level=disabled"
# The original, auto-level and all, so legacy/hq keep their exact loudness.
FINAL_LIMITER_LEGACY = "alimiter=limit=0.97:level_in=1:level_out=1"
# Paired with dynaudnorm's peak=0.92 above. The pair was chosen by measuring true peak, not
# sample peak: at limit=0.97 the chain measured -0.80 dBFS TRUE, and inter-sample overshoot
# that close to full scale is what clips *after* Opus decoding. 0.92/0.87 lands on -1.00 dBTP
# -- the standard ceiling for lossy delivery -- while still coming out 0.9 dB louder than
# transparent, because dynaudnorm does the loudness work and the limiter only catches peaks.
# The longer release (60 ms vs 50) is less audible on the denser material this chain produces.
FINAL_LIMITER_CINEMATIC = "alimiter=limit=0.87:attack=5:release=60:asc=1:level=disabled"

# name -> (base chain template, final limiter). Base templates still contain _RESAMPLE_TOKEN.
_AUDIO_PIPELINE_TEMPLATES: Dict[str, Tuple[str, str]] = {
    "legacy": (BASE_AUDIO_CHAIN_LEGACY, FINAL_LIMITER_LEGACY),
    "hq": (BASE_AUDIO_CHAIN_HQ, FINAL_LIMITER_LEGACY),
    "transparent": (BASE_AUDIO_CHAIN_TRANSPARENT, FINAL_LIMITER_SAFETY),
    "cinematic": (BASE_AUDIO_CHAIN_CINEMATIC, FINAL_LIMITER_CINEMATIC),
}


def _expand_pipelines(picked: Dict[str, str]) -> Dict[str, Tuple[str, str]]:
    """Substitute each pipeline's resampler spec into its base-chain template."""
    return {
        name: (base.replace(_RESAMPLE_TOKEN, picked.get(name) or _RESAMPLE_CANDIDATES[name][-1]), lim)
        for name, (base, lim) in _AUDIO_PIPELINE_TEMPLATES.items()
    }


# Start every pipeline on the always-valid spec. validate_audio_pipeline() upgrades these
# once it has asked the binary what it supports; until then nothing can be invalid.
_RESAMPLERS: Dict[str, str] = {name: cands[-1] for name, cands in _RESAMPLE_CANDIDATES.items()}
_AUDIO_PIPELINES: Dict[str, Tuple[str, str]] = _expand_pipelines(_RESAMPLERS)

_AUDIO_PIPELINE_ALIASES = {
    "old": "legacy",
    "clean": "transparent",
    "flat": "transparent",
    "default": "cinematic",
    "cinema": "cinematic",
    "film": "cinematic",
}

AUDIO_PIPELINE = os.getenv("AUDIO_PIPELINE", "cinematic").lower().strip()
AUDIO_PIPELINE = _AUDIO_PIPELINE_ALIASES.get(AUDIO_PIPELINE, AUDIO_PIPELINE)
if AUDIO_PIPELINE not in _AUDIO_PIPELINES:
    log.warning(
        "Unknown AUDIO_PIPELINE=%r; falling back to 'cinematic'. Valid: %s",
        AUDIO_PIPELINE, ", ".join(sorted(_AUDIO_PIPELINES)),
    )
    AUDIO_PIPELINE = "cinematic"
BASE_AUDIO_CHAIN, FINAL_LIMITER = _AUDIO_PIPELINES[AUDIO_PIPELINE]


# ------------------------------------------------------------------------------ output dither
# discord.py appends `-f s16le -ar 48000 -ac 2` after our -af, and the filter graph runs in
# 64-bit float (verified: `ffmpeg -v verbose` shows dbl/dblp through every stage). So the last
# thing that happens to the audio is a float -> s16 conversion that ffmpeg auto-inserts with
# swresample's DEFAULT dither method, which is *none*: plain truncation.
#
# Truncation error is correlated with the signal, so it shows up as discrete harmonics rather
# than noise. Measured on a 997 Hz tone at -70 dBFS, quantised to s16 (RMS in a 40 Hz band,
# analysed in float so nothing rounds to zero):
#
#   dither          2nd harm    3rd harm    5th harm    noise @15 kHz
#   none            -129.99     -116.50     -105.49     -130.88      <- 5th harmonic is 25 dB
#   triangular      -121.86     -122.18     -122.53     -125.44         above the noise floor
#   triangular_hp   -125.73     -126.93     -127.04     -124.44      <- no harmonic structure
#
# `triangular_hp` (high-pass-shaped TPDF) is the pick: it drops the 5th harmonic by 21.6 dB and
# flattens the error into noise, paying for it with 6.4 dB more noise at 15 kHz -- where the ear
# is least sensitive and where Opus is going to spend the fewest bits anyway.
#
# Doing it here also means discord.py's own `-f s16le` becomes a passthrough instead of a second,
# undithered conversion. Set AUDIO_OUTPUT_DITHER= (empty) to go back to plain truncation.
AUDIO_OUTPUT_DITHER = os.getenv("AUDIO_OUTPUT_DITHER", "triangular_hp").strip()
OUTPUT_STAGE = (
    f"aresample=48000:out_sample_fmt=s16:dither_method={AUDIO_OUTPUT_DITHER}"
    if AUDIO_OUTPUT_DITHER
    else ""
)


# ------------------------------------------------------------------------- Opus encoder config
# The single largest audio defect this bot had, and it was never in the filter chain at all.
#
# `VoiceClient.play()` builds the Opus encoder from its own defaults unless you pass overrides,
# and those defaults are bitrate=128, fec=True, expected_packet_loss=0.15. Measured cost of that
# combination -- 48 kHz stereo tonal bed, RMS -27.97 dBFS, error = round-trip minus reference:
#
#   bitrate  fec  loss%   error RMS   SNR
#   128k      1     15     -36.38     +8.41   <- discord.py's defaults (what was being sent)
#   128k      1      3     -46.34    +18.37
#   128k      1      2     -46.34    +18.37
#   128k      0      -     -48.45    +20.48
#   192k      1     15     -36.45     +8.48   <- extra bitrate is ENTIRELY wasted while loss=15
#   192k      0      -     -50.14    +22.17
#   256k      0      -     -51.29    +23.31
#   384k      0      -     -51.50    +23.52
#   510k      0      -     -51.63    +23.66   <- +0.34 dB over 256k; not worth the bandwidth
#
# Two conclusions. (1) expected_packet_loss=0.15 costs 12.07 dB; libopus spends the bits on
# robustness instead of fidelity. (2) Raising the bitrate does nothing until that is fixed --
# 192k/loss=15 measured the same as 128k/loss=15. Past 256 kbps the curve is flat.
#
# In-band FEC is a SILK/hybrid-mode feature; fullband stereo music at these bitrates encodes in
# CELT-only mode, where there is no LBRR to carry. So for this bot FEC is close to all cost and
# no benefit -- but "close to" is not "none", and the benefit only appears under real packet
# loss, which cannot be reproduced here. Hence: off by default, one env var to bring it back.
OPUS_FEC = os.getenv("OPUS_FEC", "0") == "1"
# min/max rather than clamp() -- clamp() is defined much further down the file than this.
OPUS_PACKET_LOSS_PERCENT = min(max(float(os.getenv("OPUS_PACKET_LOSS_PERCENT", "2") or 2), 0.1), 100.0)
# 'music' instead of discord.py's 'auto' so libopus stops guessing between speech and music
# tuning on a bot that only ever plays music. 'full' pins the 20 kHz fullband mode.
OPUS_SIGNAL_TYPE = os.getenv("OPUS_SIGNAL_TYPE", "music").strip().lower()
OPUS_BANDWIDTH = os.getenv("OPUS_BANDWIDTH", "full").strip().lower()
# 0 = derive from the voice channel's own bitrate, which is the only number Discord will
# actually carry. Anything above it is throttled, so a hardcoded 510 would be a placebo.
OPUS_BITRATE_KBPS = int(os.getenv("OPUS_BITRATE_KBPS", "0") or 0)
# Encoding above ~256 kbps bought +0.34 dB total, so that is where the ladder stops unless
# somebody raises it deliberately.
OPUS_BITRATE_CAP_KBPS = min(max(int(os.getenv("OPUS_BITRATE_CAP_KBPS", "256") or 256), 16), 512)

# Whether to raise the voice channel's own bitrate on connect (needs Manage Channel).
VOICE_BITRATE_BOOST = os.getenv("VOICE_BITRATE_BOOST", "1") == "1"
# 0 = go all the way to guild.bitrate_limit, i.e. whatever this guild's boost tier allows.
VOICE_BITRATE_TARGET = int(os.getenv("VOICE_BITRATE_TARGET", "0") or 0)


def _run_ffmpeg(args: List[str], *, timeout: float = 20.0) -> Tuple[int, str]:
    """Run ffmpeg with `args`; return (returncode, stdout+stderr). Never raises.

    Both streams are combined because ffmpeg splits its output inconsistently: errors go to
    stderr, but `-h protocol=...` prints its option table to stdout.
    """
    try:
        p = subprocess.run(
            [FFMPEG_PATH, "-hide_banner", "-nostdin", *args],
            capture_output=True,
            timeout=timeout,
        )
        out = (p.stdout or b"").decode("utf-8", "replace")
        err = (p.stderr or b"").decode("utf-8", "replace")
        return p.returncode, (out + err)
    except FileNotFoundError:
        return 127, f"ffmpeg not found at {FFMPEG_PATH!r}"
    except subprocess.TimeoutExpired:
        return 124, "ffmpeg probe timed out"
    except Exception as e:  # pragma: no cover - defensive
        return 1, f"{type(e).__name__}: {e}"


_HTTP_RECONNECT_FLAGS: Optional[str] = None

# What we would like on every http(s) input, in the order ffmpeg should see them. Probed
# individually because availability differs by build and by ffmpeg version.
_WANTED_RECONNECT_OPTS: List[Tuple[str, str]] = [
    ("reconnect", "1"),
    ("reconnect_streamed", "1"),
    ("reconnect_on_network_error", "1"),
    ("reconnect_delay_max", "5"),
]


def ffmpeg_http_reconnect_flags() -> str:
    """The subset of -reconnect* flags this ffmpeg build actually understands.

    These belong to the http/https *protocol*, not to ffmpeg itself, which is why they cannot
    be probed with a synthetic input -- passing them next to a non-http input is exactly what
    produces the "Option reconnect not found." error that made a previous author disable them
    outright. Asking the protocol to list its own options is offline, cheap and accurate.

    Without these, a single transient TCP hiccup makes ffmpeg reach EOF and the track just
    ends early, looking to the user like a random skip.
    """
    global _HTTP_RECONNECT_FLAGS
    if _HTTP_RECONNECT_FLAGS is not None:
        return _HTTP_RECONNECT_FLAGS

    rc, out = _run_ffmpeg(["-loglevel", "quiet", "-h", "protocol=https"], timeout=15.0)
    if rc != 0 or not out.strip():
        log.warning("Could not probe ffmpeg https options; running without -reconnect flags.")
        _HTTP_RECONNECT_FLAGS = ""
        return _HTTP_RECONNECT_FLAGS

    parts: List[str] = []
    for name, value in _WANTED_RECONNECT_OPTS:
        # Match the option as ffmpeg prints it in the AVOptions table: "  -reconnect  <boolean>"
        if re.search(rf"^\s*-{re.escape(name)}\s", out, re.MULTILINE):
            parts.append(f"-{name} {value}")
    _HTTP_RECONNECT_FLAGS = " ".join(parts)
    if parts:
        log.info("FFmpeg http reconnect enabled: %s", _HTTP_RECONNECT_FLAGS)
    else:
        log.warning("This ffmpeg build exposes no -reconnect* options; streams won't auto-recover.")
    return _HTTP_RECONNECT_FLAGS


# Headers ffmpeg must NOT be told to send. Range would fight input seeking (-ss becomes its own
# Range request); Host/Accept-Encoding/Connection belong to the protocol, and a forced gzip
# breaks a raw stream copy. Cookie/Authorization are excluded on purpose: argv is readable by
# any local process, and googlevideo URLs are signed by IP + expiry, not by cookie.
_FFMPEG_HEADER_SKIP = {
    "range", "host", "accept-encoding", "connection", "cookie", "authorization", "content-length",
}


def ffmpeg_header_args(headers: Optional[Dict[str, str]]) -> List[str]:
    """`-user_agent` / `-headers` tokens for the headers yt-dlp attached to the chosen format.

    The stream URL is probed with these headers but ffmpeg used to fetch the same URL bare.
    For most googlevideo URLs that is harmless, but when a client's URL is tied to the
    User-Agent that requested it, the probe passes and ffmpeg gets a 403 -- which reaches the
    user as silence with nothing in the log. Sending what yt-dlp itself would send removes
    that whole class of mismatch.
    """
    if not headers:
        return []
    ua = ""
    extra: List[str] = []
    for key, value in headers.items():
        if not key or value is None:
            continue
        low = str(key).strip().lower()
        if low in _FFMPEG_HEADER_SKIP:
            continue
        if low == "user-agent":
            ua = str(value)
            continue
        extra.append(f"{key}: {value}")
    args: List[str] = []
    if ua:
        args += ["-user_agent", ua]
    if extra:
        # ffmpeg takes every remaining header as one blob, CRLF-separated and CRLF-terminated.
        args += ["-headers", "".join(f"{h}\r\n" for h in extra)]
    return args


def ffmpeg_header_flags(headers: Optional[Dict[str, str]]) -> str:
    """ffmpeg_header_args() as one shell-quoted string.

    discord.py hands `before_options` to shlex.split in POSIX mode, so quoting here is what
    keeps a UA with spaces (every real UA) from being split into separate arguments.
    """
    return " ".join(shlex.quote(a) for a in ffmpeg_header_args(headers))


# --------------------------------------------------------------------------- ffmpeg CPU budget
# FFMPEG_THREADS and FFMPEG_FILTER_THREADS are now auto-configured at the top of this file
# based on detected host CPU (including container cgroup limits). The old hardcoded values here
# have been removed to avoid double-definition. See _auto_ffmpeg_threads() for the rationale:
# the audio filter chain is serial (one-in, one-out), so extra threads add scheduler contention
# rather than parallel speedup -- measured: 1 thread is faster AND cheaper, even on 4 cores.
#
# For 1h+ streams, excessive thread contention compounds over time as scheduling drift; the
# auto-configured value (1, or 2 on multi-core hosts for decoder parallelism) keeps timing
# tight. Set FFMPEG_THREADS=0 in .env to restore ffmpeg's native "one per CPU" behaviour.


def ffmpeg_cpu_args() -> List[str]:
    """Thread-count flags for every ffmpeg we spawn. Must sit before -i (they are input/global)."""
    args: List[str] = []
    if FFMPEG_THREADS:
        args += ["-threads", str(FFMPEG_THREADS)]
    if FFMPEG_FILTER_THREADS:
        # -filter_threads covers -af graphs; -filter_complex_threads is the -filter_complex twin.
        # We only ever build -af chains, but a stray one costs nothing and removes a footgun.
        args += ["-filter_threads", str(FFMPEG_FILTER_THREADS)]
    return args


def ffmpeg_cpu_flags() -> str:
    """ffmpeg_cpu_args() as one string, for discord.py's `before_options`."""
    return " ".join(ffmpeg_cpu_args())


def probe_filter_chain(chain: str, *, timeout: float = 20.0) -> Optional[str]:
    """Push a fraction of a second of silence through `chain`.

    Returns None when the chain is accepted, otherwise ffmpeg's error text. This exists
    because a single unsupported filter option is not a degraded-audio bug -- ffmpeg exits
    immediately and the bot plays *nothing*, with the reason buried in a subprocess whose
    stderr nobody reads.
    """
    if not chain:
        return None
    rc, err = _run_ffmpeg([
        "-loglevel", "error",
        "-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo",
        "-af", chain,
        "-t", "0.05",
        "-f", "null", "-",
    ], timeout=timeout)
    if rc == 0:
        return None
    return (err.strip() or f"ffmpeg exited {rc}")[-1500:]


def _resolve_resamplers() -> None:
    """Ask this ffmpeg which resampler spec each pipeline can actually use.

    Called once, before the pipeline is validated. `resampler=soxr` needs a build made
    --with-libsoxr, and ffmpeg rejects the whole filtergraph rather than ignoring the option,
    so on a build without it EVERY preset was invalid and the bot ended up playing unprocessed
    audio with no limiter. Probing means soxr is used where it exists and quietly dropped
    where it does not.
    """
    global _RESAMPLERS, _AUDIO_PIPELINES, BASE_AUDIO_CHAIN, FINAL_LIMITER

    probed: Dict[str, bool] = {}
    picked: Dict[str, str] = {}
    for name, cands in _RESAMPLE_CANDIDATES.items():
        for spec in cands:
            ok = probed.get(spec)
            if ok is None:
                ok = probe_filter_chain(spec) is None
                probed[spec] = ok
            if ok:
                picked[name] = spec
                break
        else:
            # Nothing passed. Keep the plain spec; the full-chain probe below will report it.
            picked[name] = cands[-1]

    downgraded = sorted(n for n, c in _RESAMPLE_CANDIDATES.items() if picked[n] != c[0])
    if downgraded:
        log.warning(
            "Preferred resampler not supported by this ffmpeg (usually a build without "
            "libsoxr); %s fall back to the built-in converter. Audible difference is nil; "
            "the point is that the presets stay valid.", ", ".join(downgraded),
        )

    _RESAMPLERS = picked
    _AUDIO_PIPELINES = _expand_pipelines(picked)
    BASE_AUDIO_CHAIN, FINAL_LIMITER = _AUDIO_PIPELINES[AUDIO_PIPELINE]


# Tried in this order when the configured pipeline is rejected. Ordered by how much is likely
# to survive on an unusual build: cinematic and transparent share the same short option set,
# legacy uses only filters that have existed for a decade, hq has the most exotic options.
_AUDIO_FALLBACK_ORDER = ("cinematic", "transparent", "legacy", "hq")


def validate_audio_pipeline() -> None:
    """Verify the active chain against the real ffmpeg; degrade rather than play silence.

    Runs once at startup. Costs one ~100 ms ffmpeg spawn and converts "the bot is silent and
    I don't know why" into a log line plus a working fallback.

    Set AUDIO_SELFTEST=1 to additionally validate every AUDIO_FILTERS preset (one spawn each,
    so a few seconds) -- worth doing after editing the filter table.
    """
    global BASE_AUDIO_CHAIN, FINAL_LIMITER, AUDIO_PIPELINE, OUTPUT_STAGE

    _resolve_resamplers()

    # The dither stage is validated first and separately, because it is appended to every graph
    # build_filter_chain() produces. A bad AUDIO_OUTPUT_DITHER value would otherwise make every
    # preset look broken and send the fallback ladder chasing the wrong problem.
    if OUTPUT_STAGE:
        out_err = probe_filter_chain(",".join(("aresample=48000", OUTPUT_STAGE)))
        if out_err:
            log.error(
                "AUDIO_OUTPUT_DITHER=%r rejected by ffmpeg (%s); falling back to undithered "
                "truncation. Valid values come from `ffmpeg -h filter=aresample`.",
                AUDIO_OUTPUT_DITHER, out_err,
            )
            OUTPUT_STAGE = ""

    active = ",".join(p for p in (BASE_AUDIO_CHAIN, FINAL_LIMITER, OUTPUT_STAGE) if p)
    err = probe_filter_chain(active)
    if err:
        log.error("AUDIO_PIPELINE=%s was rejected by ffmpeg: %s", AUDIO_PIPELINE, err)
        for name in _AUDIO_FALLBACK_ORDER:
            if name == AUDIO_PIPELINE:
                continue
            cand_base, cand_lim = _AUDIO_PIPELINES[name]
            if probe_filter_chain(",".join(p for p in (cand_base, cand_lim, OUTPUT_STAGE) if p)) is None:
                log.warning("Falling back to AUDIO_PIPELINE=%s.", name)
                BASE_AUDIO_CHAIN, FINAL_LIMITER, AUDIO_PIPELINE = cand_base, cand_lim, name
                break
        else:
            # Last resort: the one filter every build has. Better quiet processing than none.
            log.error("No preset works on this ffmpeg; using a bare resampler.")
            BASE_AUDIO_CHAIN, FINAL_LIMITER, AUDIO_PIPELINE = "aresample=48000", "", "minimal"
    else:
        log.info(
            "Audio pipeline OK: AUDIO_PIPELINE=%s, output dither=%s",
            AUDIO_PIPELINE, AUDIO_OUTPUT_DITHER or "none",
        )

    if os.getenv("AUDIO_SELFTEST", "").strip().lower() in ("1", "true", "yes", "on"):
        bad: List[str] = []
        for name, f in AUDIO_FILTERS.items():
            if not f:
                continue
            if probe_filter_chain(",".join(p for p in (BASE_AUDIO_CHAIN, f, FINAL_LIMITER, OUTPUT_STAGE) if p)) is not None:
                bad.append(name)
        if bad:
            log.error("AUDIO_SELFTEST: %d preset(s) rejected by this ffmpeg: %s", len(bad), ", ".join(bad))
        else:
            log.info("AUDIO_SELFTEST: all %d presets OK.", sum(1 for v in AUDIO_FILTERS.values() if v))

AUDIO_FILTERS: Dict[str, str] = {
    "none": "",

    # Loudness / clarity
    "loudnorm": "loudnorm=I=-14:TP=-1.5:LRA=11",
    "compress": "acompressor=threshold=-18dB:ratio=3:attack=5:release=50",
    "crystal": "highpass=f=80,lowpass=f=14000,acompressor=threshold=-20dB:ratio=2.5",
    "clarity_hq": "equalizer=f=250:width_type=o:width=2:g=-2,equalizer=f=3500:width_type=o:width=2:g=2",
    "denoise": "afftdn=nf=-25",
    "boost": "volume=1.6",
    "smart_hq": "dynaudnorm=f=200:g=8,acompressor=threshold=-18dB:ratio=2.5:attack=5:release=80",


    # Bass
    "bassboost": "bass=g=12",
    "bassboost_plus": "bass=g=18",
    "subboost": "equalizer=f=60:width_type=o:width=2:g=8",

    # Vibes
    # asetrate REINTERPRETS the incoming sample rate, so the pitch ratio is
    # (asetrate value / actual rate of the stream at that point). BASE_AUDIO_CHAIN
    # resamples to 48000 before any of these run, so a 44100 base silently gave
    # 44100*1.25/48000 = 1.148x instead of the intended 1.25x -- audibly flat, and the
    # atempo correction was then tuned against the wrong number. Must be 48000 to match
    # the chain (see 'nightcore_clean', which already had it right).
    "nightcore": "asetrate=48000*1.25,atempo=1.05",
    "vaporwave": "asetrate=48000*0.9,atempo=1.0",
    "chipmunk": "asetrate=48000*1.35,atempo=1.10",
    "slow": "atempo=0.90",
    "fast": "atempo=1.15",

    # Spatial
    "8d": "apulsator=hz=0.08",
    "stereo_wide": "stereotools=mlev=0.9:slev=1.1",

    # Fun FX
    "echo": "aecho=0.8:0.9:1000:0.3",
    "reverb": "aecho=0.8:0.9:60:0.4,aecho=0.8:0.9:120:0.3",
    "chorus": "chorus=0.5:0.9:50|60|40:0.4|0.32|0.3:0.25|0.2|0.15:2|2.3|1.3",
    "flanger": "flanger",
    "phaser": "aphaser=type=t:decay=0.6:speed=2",
    "tremolo": "tremolo=f=10:d=0.5",
    "vibrato": "vibrato=f=6:d=0.5",

    # Lo-fi / radio
    "lofi": "lowpass=f=7000,highpass=f=120,acompressor=threshold=-22dB:ratio=4",
    "radio": "highpass=f=200,lowpass=f=3000,acompressor=threshold=-18dB:ratio=4",

    # Karaoke / vocal reduction
    "karaoke": "pan=stereo|c0=c0-c1|c1=c1-c0,highpass=f=100,lowpass=f=12000",
    "karaoke_strong": "pan=stereo|c0=c0-0.85*c1|c1=c1-0.85*c0,highpass=f=120,lowpass=f=10000,acompressor=threshold=-20dB:ratio=3",
    "sing": "pan=stereo|c0=c0-0.85*c1|c1=c1-0.85*c0,highpass=f=120,lowpass=f=10000,acompressor=threshold=-20dB:ratio=3,equalizer=f=3500:width_type=o:width=2:g=2,volume=1.2",


    # Mono
    "mono": "pan=mono|c0=0.5*c0+0.5*c1",

    # EQ presets (lightweight)
    "eq_pop": "equalizer=f=100:width_type=o:width=2:g=2,equalizer=f=1000:width_type=o:width=2:g=1,equalizer=f=8000:width_type=o:width=2:g=2",
    "eq_rock": "equalizer=f=100:width_type=o:width=2:g=3,equalizer=f=1000:width_type=o:width=2:g=2,equalizer=f=5000:width_type=o:width=2:g=3",
    "eq_jazz": "equalizer=f=200:width_type=o:width=2:g=2,equalizer=f=800:width_type=o:width=2:g=1,equalizer=f=6000:width_type=o:width=2:g=2",
}

# HQ filter pack (adds/overrides)
AUDIO_FILTERS.update({'loudnorm': 'loudnorm=I=-14:TP=-1.5:LRA=11:dual_mono=true', 'crystal_plus': 'highpass=f=100:poles=2,lowpass=f=16000:poles=2,equalizer=f=3500:width_type=o:width=2:g=3,acompressor=threshold=-22dB:ratio=3:attack=8:release=80:knee=4,dynaudnorm=framelen=500:gausssize=15:peak=0.95', 'clarity_ultra': 'equalizer=f=250:width_type=o:width=2:g=-2,equalizer=f=1500:width_type=o:width=2:g=2,equalizer=f=4500:width_type=o:width=1.5:g=3,equalizer=f=10000:width_type=o:width=2:g=2,acompressor=threshold=-18dB:ratio=2.5:attack=5:release=80', 'denoise_strong': 'afftdn=nf=-30:tn=1,highpass=f=80,agate=threshold=-45dB:ratio=15:attack=3:release=30', 'broadcast': 'agate=threshold=-48dB:ratio=10:attack=5:release=50,acompressor=threshold=-18dB:ratio=4:attack=5:release=100:knee=3:makeup=2,equalizer=f=3000:width_type=o:width=2:g=2,alimiter=limit=0.95:attack=5:release=50', 'bassboost_clean': 'equalizer=f=60:width_type=o:width=2:g=10,equalizer=f=120:width_type=o:width=1.5:g=6,acompressor=threshold=-20dB:ratio=3:attack=10:release=100', 'subboost_tight': 'equalizer=f=40:width_type=o:width=1.5:g=8,equalizer=f=80:width_type=o:width=1.5:g=6,highpass=f=30', 'stereo_ultra': 'stereotools=mlev=0.85:slev=1.25:balance_in=0:balance_out=0:softclip=1', 'surround': 'stereotools=mlev=0.7:slev=1.5,haas=level_in=0.9:level_out=1.0:side_gain=1.2:middle_source=mid:middle_phase=0', 'karaoke_ai': 'pan=stereo|c0=c0-0.9*c1|c1=c1-0.9*c0,highpass=f=150,lowpass=f=12000,equalizer=f=3500:width_type=o:width=2:g=4,acompressor=threshold=-22dB:ratio=3:attack=5:release=80', 'sing_pro': 'pan=stereo|c0=c0-0.85*c1|c1=c1-0.85*c0,highpass=f=120,lowpass=f=11000,equalizer=f=1000:width_type=o:width=2:g=-2,equalizer=f=3500:width_type=o:width=2:g=5,equalizer=f=7000:width_type=o:width=1.5:g=-2,acompressor=threshold=-20dB:ratio=2.8:attack=5:release=80:makeup=4,volume=1.3', 'nightcore_clean': 'asetrate=48000*1.23,atempo=1.06,equalizer=f=4000:width_type=o:width=2:g=2', 'lofi_authentic': 'lowpass=f=6000,highpass=f=150,acompressor=threshold=-24dB:ratio=6:attack=15:release=200,equalizer=f=400:width_type=o:width=2:g=3,aphaser=type=t:speed=0.8:decay=0.6', 'reverb_hall': 'aecho=0.8:0.88:100:0.4,aecho=0.8:0.88:200:0.35,aecho=0.8:0.88:400:0.25,acompressor=threshold=-20dB:ratio=2.5', 'chorus_lush': 'chorus=0.6:0.9:55|65|45:0.4|0.35|0.3:0.25|0.2|0.15:2.2|2.5|1.8', 'telephone': 'highpass=f=300:poles=2,lowpass=f=3000:poles=2,acompressor=threshold=-15dB:ratio=6:attack=3:release=30,equalizer=f=1500:width_type=o:width=2:g=4'})

FILTER_HELP = {
    "none": "Tắt hết filter",
    "loudnorm": "Chuẩn hoá âm lượng (nghe đều hơn)",
    "compress": "Nén động (giảm chênh lệch nhỏ/lớn)",
    "crystal": "Tăng độ rõ + nén nhẹ",
    "clarity_hq": "EQ tăng rõ (giọng/nhạc rõ hơn)",
    "denoise": "Giảm nhiễu nhẹ (CPU cao hơn)",
    "boost": "Tăng âm lượng an toàn (dùng kèm limiter)",
    "smart_hq": "Tự cân bằng âm lượng + nén nhẹ (rõ, ít rè)",

    "bassboost": "Bass +12dB",
    "bassboost_plus": "Bass +18dB",
    "subboost": "Sub + nhẹ",
    "nightcore": "Nhanh + pitch cao",
    "vaporwave": "Chậm + trầm",
    "chipmunk": "Pitch cao rõ",
    "slow": "Chậm",
    "fast": "Nhanh",
    "8d": "8D (xoay không gian)",
    "stereo_wide": "Mở rộng stereo",
    "echo": "Vang echo",
    "reverb": "Reverb",
    "chorus": "Chorus",
    "flanger": "Flanger",
    "phaser": "Phaser",
    "tremolo": "Tremolo",
    "vibrato": "Vibrato",
    "lofi": "Lo-fi",
    "radio": "Radio / điện thoại",
    "karaoke": "Giảm vocal (karaoke)",
    "karaoke_strong": "Giảm vocal mạnh (karaoke mạnh)",
    "sing": "Giảm vocal + tăng rõ để hát (sing)",
    "mono": "Mono",
    "eq_pop": "EQ Pop",
    "eq_rock": "EQ Rock",
    "eq_jazz": "EQ Jazz",
}

# HQ filter help (adds/overrides)
FILTER_HELP.update({'loudnorm': 'Chuẩn hóa âm lượng pro (EBU R128)', 'crystal_plus': 'Siêu rõ + compressor mượt', 'clarity_ultra': 'Rõ tối đa (vocal/instrument)', 'denoise_strong': 'Giảm nhiễu mạnh + noise gate', 'broadcast': 'Chain pro broadcast (radio-quality)', 'bassboost_clean': 'Bass mạnh + control dynamics', 'subboost_tight': 'Sub-bass sâu + chặt', 'stereo_ultra': 'Stereo siêu rộng', 'surround': 'Surround/3D effect', 'karaoke_ai': 'Giảm vocal (center-cancel mạnh)', 'sing_pro': 'Karaoke pro (rõ giọng, bớt nhạc)', 'nightcore_clean': 'Nightcore sạch (pitch + EQ)', 'lofi_authentic': 'Lo-fi authentic', 'reverb_hall': 'Reverb hall lớn', 'chorus_lush': 'Chorus dày + lush', 'telephone': 'Telephone/radio effect'})

# English descriptions for the same keys, so /language actually changes the filter menu
# instead of only the handful of strings in TRANSLATIONS. Keys with no entry here fall back
# to Vietnamese via filter_help(), which is the honest degradation -- an untranslated label
# beats a missing one.
FILTER_HELP_EN = {
    "none": "Turn off all filters",
    "loudnorm": "Pro loudness normalisation (EBU R128)",
    "compress": "Dynamic compression (evens out loud/quiet)",
    "crystal": "More clarity + light compression",
    "clarity_hq": "Clarity EQ (clearer vocals/instruments)",
    "denoise": "Light noise reduction (higher CPU)",
    "boost": "Safe volume boost (paired with a limiter)",
    "smart_hq": "Auto level + light compression (clear, low distortion)",

    "bassboost": "Bass +12dB",
    "bassboost_plus": "Bass +18dB",
    "subboost": "Gentle sub boost",
    "nightcore": "Faster + higher pitch",
    "vaporwave": "Slower + deeper",
    "chipmunk": "High pitch",
    "slow": "Slower",
    "fast": "Faster",
    "8d": "8D (rotating space)",
    "stereo_wide": "Wider stereo",
    "echo": "Echo",
    "reverb": "Reverb",
    "chorus": "Chorus",
    "flanger": "Flanger",
    "phaser": "Phaser",
    "tremolo": "Tremolo",
    "vibrato": "Vibrato",
    "lofi": "Lo-fi",
    "radio": "Radio / telephone",
    "karaoke": "Reduce vocals (karaoke)",
    "karaoke_strong": "Strong vocal reduction",
    "sing": "Reduce vocals + boost clarity for singing",
    "mono": "Mono",
    "eq_pop": "EQ Pop",
    "eq_rock": "EQ Rock",
    "eq_jazz": "EQ Jazz",

    "crystal_plus": "Ultra clear + smooth compressor",
    "clarity_ultra": "Maximum clarity (vocal/instrument)",
    "denoise_strong": "Strong noise reduction + gate",
    "broadcast": "Pro broadcast chain (radio quality)",
    "bassboost_clean": "Strong bass + dynamics control",
    "subboost_tight": "Deep, tight sub-bass",
    "stereo_ultra": "Ultra wide stereo",
    "surround": "Surround / 3D effect",
    "karaoke_ai": "Reduce vocals (strong center-cancel)",
    "sing_pro": "Karaoke pro (clear voice, quieter music)",
    "nightcore_clean": "Clean nightcore (pitch + EQ)",
    "lofi_authentic": "Authentic lo-fi",
    "reverb_hall": "Large hall reverb",
    "chorus_lush": "Thick, lush chorus",
    "telephone": "Telephone / radio effect",
}

FILTER_HELP_BY_LANG: Dict[str, Dict[str, str]] = {"vi": FILTER_HELP, "en": FILTER_HELP_EN}


def filter_help(guild_id: Optional[int], name: str, *, default: str = "") -> str:
    """Description for filter `name` in this guild's language, falling back to Vietnamese."""
    lang = DEFAULT_LANG
    if guild_id is not None:
        try:
            lang = getattr(GuildSettings.get(guild_id), "language", DEFAULT_LANG) or DEFAULT_LANG
        except Exception:
            lang = DEFAULT_LANG
    table = FILTER_HELP_BY_LANG.get(lang) or FILTER_HELP
    return table.get(name) or FILTER_HELP.get(name) or default

# Filter groups for Discord selects (each select must have 1..25 options)
FILTER_GROUPS: Dict[str, List[str]] = {
    "utility": ["none", "loudnorm", "compress", "crystal", "clarity_hq", "denoise", "boost", "smart_hq", "mono", "eq_pop", "eq_rock", "eq_jazz"],
    "bass_vibe": ["none", "bassboost", "bassboost_plus", "subboost", "lofi", "radio", "nightcore", "vaporwave", "chipmunk", "slow", "fast", "stereo_wide", "8d"],
    "fx_karaoke": ["none", "echo", "reverb", "chorus", "flanger", "phaser", "tremolo", "vibrato", "karaoke", "karaoke_strong", "sing"],
}

# HQ filter groups (replaces defaults)
FILTER_GROUPS_HQ = {'utility': ['none', 'loudnorm', 'crystal_plus', 'clarity_ultra', 'denoise_strong', 'broadcast', 'compress', 'boost', 'smart_hq', 'mono', 'eq_pop', 'eq_rock', 'eq_jazz'], 'bass_vibe': ['none', 'bassboost_clean', 'subboost_tight', 'bassboost', 'bassboost_plus', 'subboost', 'nightcore_clean', 'nightcore', 'lofi_authentic', 'lofi', 'stereo_ultra', 'stereo_wide', 'surround', '8d', 'vaporwave', 'slow', 'fast'], 'fx_karaoke': ['none', 'reverb_hall', 'reverb', 'chorus_lush', 'chorus', 'echo', 'telephone', 'radio', 'karaoke_ai', 'karaoke', 'karaoke_strong', 'sing_pro', 'sing', 'flanger', 'phaser', 'tremolo', 'vibrato']}
FILTER_GROUPS = FILTER_GROUPS_HQ

FILTER_GROUP_ORDER: List[str] = ["utility", "bass_vibe", "fx_karaoke"]
FILTER_STACK_MAX = 5  # Max total stacked filters (excluding "none")


def _filters_to_groups(filters: List[str]) -> Dict[str, List[str]]:
    groups = {g: [] for g in FILTER_GROUPS.keys()}
    for f in filters:
        for g, keys in FILTER_GROUPS.items():
            if f in keys and f != "none":
                groups[g].append(f)
    return groups


def _groups_to_filters(groups: Dict[str, List[str]]) -> List[str]:
    out: List[str] = []
    for g in FILTER_GROUP_ORDER:
        out.extend([f for f in (groups.get(g) or []) if f and f != "none"])
    # De-dup preserving order
    seen = set()
    dedup = []
    for f in out:
        if f not in seen:
            seen.add(f)
            dedup.append(f)
    if not dedup:
        return ["none"]
    return dedup[:FILTER_STACK_MAX]


# -------------------------
# i18n (minimal but expandable)
# -------------------------
TRANSLATIONS = {
    "vi": {
        "panel_title": "Phòng nhạc",
        "panel_idle": "Chưa phát bài nào. Dùng /play để chọn nhạc.",
        "panel_playing": "Đang phát",
        "panel_paused": "Tạm dừng",
        "panel_loading": "Đang tải",
        "panel_error": "Lỗi phát nhạc",
        "panel_requested": "Yêu cầu bởi {member}",
        "panel_queue_count": "Hàng đợi · {count}",
        "panel_volume": "Âm lượng · {volume}%",
        "panel_modes": "Chế độ",
        "panel_repeat_one": "Lặp bài",
        "panel_repeat_all": "Lặp hàng",
        "panel_shuffle": "Trộn",
        "panel_autoplay": "Tự phát",
        "panel_filters": "Bộ lọc",
        "panel_play_url": "Thử lại bài",
        "panel_btn_restart": "Từ đầu",
        "panel_btn_pause_resume": "Tạm dừng",
        "panel_btn_resume": "Tiếp tục",
        "panel_btn_skip": "Bỏ qua",
        "panel_btn_stop": "Dừng",
        "panel_btn_open_filters": "Bộ lọc",
        "panel_btn_repeat": "Lặp",
        "panel_btn_shuffle": "Trộn",
        "panel_btn_queue": "Hàng đợi",
        "panel_btn_lyrics_modal": "Lời bài",
        "panel_btn_nowplaying": "Bài này",
        "panel_btn_refresh": "Làm mới",
        "panel_btn_spawn_panel": "Gửi panel",
        "search_results": "Kết quả YouTube",
        "search_count": "{count} video",
        "search_placeholder": "Chọn video để thêm vào hàng đợi",
        "search_expired": "Danh sách đã hết hạn. Dùng `/play` để tìm lại.",
        "search_fallback": "{query} · Tìm trên YouTube",
        "need_voice": "❌ Bạn phải ở trong voice channel để dùng lệnh này.",
        "need_same_voice": "❌ Bạn phải ở cùng voice với bot để dùng nút/lệnh này.",
        "no_permission": "❌ Bạn không có quyền DJ/Manage Server để làm việc này.",
        "joined": "✅ Đã vào voice: **{channel}**",
        "queued": "➕ Đã thêm vào hàng đợi: **{title}**",
        "queued_many": "➕ Đã thêm **{count}** bài vào hàng đợi.",
        "now_playing": "🎵 Đang phát: **{title}**",
        "nothing_playing": "❌ Không có bài nào đang phát.",
        "not_connected": "❌ Bot chưa vào voice channel.",
        "paused": "⏸️ Đã tạm dừng.",
        "resumed": "▶️ Đã tiếp tục.",
        "skipped": "⏭️ Đã skip.",
        "stopped": "⏹️ Đã dừng và rời voice.",
        "queue_empty": "📭 Hàng đợi trống.",
        "repeat_set": "🔁 Repeat: **{mode}**",
        "shuffle_on": "🔀 Đã bật shuffle.",
        "shuffle_off": "🔀 Đã tắt shuffle.",
        "filters_set": "🎛️ Filters: **{filters}** (áp dụng bằng restart bài hiện tại hoặc bài tiếp theo)",
        "volume_set": "🔊 Volume: **{vol}%**",
        "seek_ok": "⏩ Seek tới **{sec}s**",
        "restart_ok": "🔁 Restart bài hiện tại.",
        "removed_ok": "🗑️ Đã xoá: **{title}**",
        "moved_ok": "🔀 Đã chuyển vị trí bài.",
        "cleared_ok": "🧹 Đã xoá hàng đợi.",
        "autoplay_on": "📻 Autoplay: **ON**",
        "autoplay_off": "📻 Autoplay: **OFF**",
        "stay_on": "🟢 24/7: **ON**",
        "stay_off": "🔴 24/7: **OFF**",
        "panel_sent": "✅ Đã gửi panel.",
        "settings_saved": "✅ Đã lưu settings.",
        # Filter menu
        "filter_pick_max": "chọn tối đa 3",
        "filter_group_none": "Tắt filter trong nhóm này",
        # Player errors / recovery
        "voice_connect_timeout": "❌ Kết nối kênh thoại Discord hết thời gian chờ. Vui lòng thử lại sau.",
        "voice_encryption_failed": "Discord chưa thiết lập được mã hóa giọng nói. Thử lại bài bằng lệnh bên dưới.",
        "voice_output_muted": "🔇 Bot đang bị mute hoặc đang ở hàng khán giả của kênh sân khấu.",
        "voice_output_no_speak": "🔇 Bot thiếu quyền **Nói** trong kênh thoại.",
        "player_err_voice": "❌ Bot bị **mất kết nối voice**. Hãy vào lại kênh thoại rồi dùng `/play` để tiếp tục.",
        "player_err_generic": "⚠️ Không phát được bài này (`{err}`). Đang chuyển sang bài tiếp theo.",
        "player_err_timeout": "⏱️ Tải bài quá lâu nên đã bỏ qua. Có thể YouTube đang giới hạn tốc độ, thử lại sau ít phút.",
        "player_stalled": "⚠️ Luồng âm thanh bị treo giữa bài, bot đã tự khôi phục và chuyển bài.",
        # Voice resilience / graceful restart (B1)
        "voice_moved": "🔀 Bot vừa được chuyển sang **{channel}** — vẫn tiếp tục phát bình thường.",
        "voice_resumed": "🔌 Kết nối voice bị ngắt. Bot đã tự vào lại và tiếp tục từ `{pos}`.",
        "voice_resume_failed": "🔌 Kết nối voice bị ngắt và bot chưa vào lại được. Dùng `/play` để tiếp tục.",
        "resumed_after_restart": "♻️ Đã khôi phục sau khi restart: tiếp tục **{title}** từ `{pos}` (còn **{count}** bài trong hàng đợi).",
        "resumed_queue_only": "♻️ Đã khôi phục **{count}** bài trong hàng đợi sau khi restart. Dùng `/play` hoặc panel để phát tiếp.",
        # yt-dlp circuit breaker (B1)
        "ytdlp_breaker_open": "🛑 YouTube đang liên tục từ chối ({fails} lỗi liên tiếp) nên bot tạm nghỉ **{sec}s** để tránh bị chặn nặng hơn. Bot tự thử lại, **không cần restart**.",
        # /health (B1)
        "health_owner_only": "❌ Chỉ chủ bot mới dùng được `/health`. Đặt `BOT_OWNER_ID` trong `.env` nếu bạn là chủ.",
        "health_title": "🩺 Health check",
        "health_uptime": "⏱️ Uptime",
        "health_memory": "🧠 RAM (RSS)",
        "health_voice": "🔊 Kết nối voice",
        "health_ytdlp": "📦 yt-dlp",
        "health_cookies": "🍪 Cookies",
        "health_cache": "💾 Cache audio",
        "health_playback": "🎵 Phát nhạc",
        "health_recovery": "🛟 Tự khôi phục",
        "health_extraction": "🌐 Trích xuất (yt-dlp)",
        "health_ok": "Mọi thứ bình thường.",
        "health_warn": "Có mục cần chú ý.",
    },
    "en": {
        "panel_title": "Music Room",
        "panel_idle": "Nothing is playing. Use /play to choose music.",
        "panel_playing": "Playing",
        "panel_paused": "Paused",
        "panel_loading": "Loading",
        "panel_error": "Playback error",
        "panel_requested": "Requested by {member}",
        "panel_queue_count": "Queue · {count}",
        "panel_volume": "Volume · {volume}%",
        "panel_modes": "Modes",
        "panel_repeat_one": "Repeat track",
        "panel_repeat_all": "Repeat queue",
        "panel_shuffle": "Shuffle",
        "panel_autoplay": "Autoplay",
        "panel_filters": "Filters",
        "panel_play_url": "Retry track",
        "panel_btn_restart": "Restart",
        "panel_btn_pause_resume": "Pause",
        "panel_btn_resume": "Resume",
        "panel_btn_skip": "Skip",
        "panel_btn_stop": "Stop",
        "panel_btn_open_filters": "Filters",
        "panel_btn_repeat": "Repeat",
        "panel_btn_shuffle": "Shuffle",
        "panel_btn_queue": "Queue",
        "panel_btn_lyrics_modal": "Lyrics",
        "panel_btn_nowplaying": "Now",
        "panel_btn_refresh": "Refresh",
        "panel_btn_spawn_panel": "Post panel",
        "search_results": "YouTube results",
        "search_count": "{count} videos",
        "search_placeholder": "Choose a video to queue",
        "search_expired": "This list expired. Use `/play` to search again.",
        "search_fallback": "{query} · Search YouTube",
        "need_voice": "❌ You must be in a voice channel.",
        "need_same_voice": "❌ You must be in the same voice channel as the bot.",
        "no_permission": "❌ You don't have DJ/Manage Server permission.",
        "joined": "✅ Joined voice: **{channel}**",
        "queued": "➕ Queued: **{title}**",
        "queued_many": "➕ Queued **{count}** tracks.",
        "now_playing": "🎵 Now playing: **{title}**",
        "nothing_playing": "❌ Nothing is playing.",
        "not_connected": "❌ Bot is not connected.",
        "paused": "⏸️ Paused.",
        "resumed": "▶️ Resumed.",
        "skipped": "⏭️ Skipped.",
        "stopped": "⏹️ Stopped and left voice.",
        "queue_empty": "📭 Queue is empty.",
        "repeat_set": "🔁 Repeat: **{mode}**",
        "shuffle_on": "🔀 Shuffle **ON**",
        "shuffle_off": "🔀 Shuffle **OFF**",
        "filters_set": "🎛️ Filters: **{filters}** (apply by restarting current track or next track)",
        "volume_set": "🔊 Volume: **{vol}%**",
        "seek_ok": "⏩ Seek to **{sec}s**",
        "restart_ok": "🔁 Restarted current track.",
        "removed_ok": "🗑️ Removed: **{title}**",
        "moved_ok": "🔀 Moved track.",
        "cleared_ok": "🧹 Cleared queue.",
        "autoplay_on": "📻 Autoplay: **ON**",
        "autoplay_off": "📻 Autoplay: **OFF**",
        "stay_on": "🟢 24/7: **ON**",
        "stay_off": "🔴 24/7: **OFF**",
        "panel_sent": "✅ Panel sent.",
        "settings_saved": "✅ Settings saved.",
        # Filter menu
        "filter_pick_max": "pick up to 3",
        "filter_group_none": "Turn off filters in this group",
        # Player errors / recovery
        "voice_connect_timeout": "❌ The Discord voice connection timed out. Please try again later.",
        "voice_encryption_failed": "Discord voice encryption could not start. Retry the track with the command below.",
        "voice_output_muted": "🔇 The bot is muted or in the Stage audience.",
        "voice_output_no_speak": "🔇 The bot lacks **Speak** permission in the voice channel.",
        "player_err_voice": "❌ The bot **lost its voice connection**. Rejoin the voice channel, then use `/play` to continue.",
        "player_err_generic": "⚠️ Could not play this track (`{err}`). Moving on to the next one.",
        "player_err_timeout": "⏱️ Loading this track took too long, so it was skipped. YouTube may be rate-limiting; try again in a few minutes.",
        "player_stalled": "⚠️ The audio stream froze mid-track; the bot recovered on its own and moved on.",
        # Voice resilience / graceful restart (B1)
        "voice_moved": "🔀 The bot was moved to **{channel}** — playback continues.",
        "voice_resumed": "🔌 The voice connection dropped. The bot rejoined and resumed at `{pos}`.",
        "voice_resume_failed": "🔌 The voice connection dropped and the bot could not rejoin. Use `/play` to continue.",
        "resumed_after_restart": "♻️ Restored after a restart: resuming **{title}** at `{pos}` (**{count}** tracks still queued).",
        "resumed_queue_only": "♻️ Restored **{count}** queued tracks after a restart. Use `/play` or the panel to keep going.",
        # yt-dlp circuit breaker (B1)
        "ytdlp_breaker_open": "🛑 YouTube keeps refusing requests ({fails} in a row), so the bot is pausing for **{sec}s** to avoid a harder block. It retries by itself — **no restart needed**.",
        # /health (B1)
        "health_owner_only": "❌ `/health` is owner-only. Set `BOT_OWNER_ID` in `.env` if that is you.",
        "health_title": "🩺 Health check",
        "health_uptime": "⏱️ Uptime",
        "health_memory": "🧠 Memory (RSS)",
        "health_voice": "🔊 Voice connections",
        "health_ytdlp": "📦 yt-dlp",
        "health_cookies": "🍪 Cookies",
        "health_cache": "💾 Audio cache",
        "health_playback": "🎵 Playback",
        "health_recovery": "🛟 Self-healing",
        "health_extraction": "🌐 Extraction (yt-dlp)",
        "health_ok": "Everything looks fine.",
        "health_warn": "Some items need attention.",
    },
}


DEFAULT_LANG = "vi"
# Keys already reported missing, so a hot path logs the gap once instead of every call.
_TR_MISSING_WARNED: set = set()


def tr(guild_id: int, key: str, **kwargs) -> str:
    """Look up a user-facing string for this guild's language.

    Two failure modes used to reach users verbatim:

    * A key missing from the selected language returned the *key itself*, so an English
      guild saw "queued_many" printed in chat. Now it falls back to Vietnamese (the
      complete catalogue) before giving up, and logs the gap once per key.
    * `.format(**kwargs)` raised KeyError/IndexError whenever a translation's placeholders
      did not match the call site -- which is exactly the kind of typo translation work
      introduces, and it turned a cosmetic problem into a failed command.
    """
    lang = getattr(GuildSettings.get(guild_id), "language", DEFAULT_LANG) or DEFAULT_LANG
    base = TRANSLATIONS.get(lang) or TRANSLATIONS[DEFAULT_LANG]

    txt = base.get(key)
    if txt is None:
        txt = TRANSLATIONS[DEFAULT_LANG].get(key)
        if txt is None:
            if key not in _TR_MISSING_WARNED:
                _TR_MISSING_WARNED.add(key)
                log.warning("Missing translation key %r (lang=%s)", key, lang)
            return key
        if lang != DEFAULT_LANG and key not in _TR_MISSING_WARNED:
            _TR_MISSING_WARNED.add(key)
            log.warning("Translation key %r missing for lang=%s; using %s", key, lang, DEFAULT_LANG)

    if not kwargs:
        return txt
    try:
        return txt.format(**kwargs)
    except Exception as e:
        log.warning("Bad placeholders in translation %r (lang=%s): %s", key, lang, e)
        return txt


# -------------------------
# Storage helpers
# -------------------------
class JsonStore:
    def __init__(self, path: str, default: Optional[dict] = None):
        self.path = path
        self.data: dict = default or {}
        self.load()

    def load(self) -> None:
        try:
            if os.path.exists(self.path):
                with open(self.path, "r", encoding="utf-8") as f:
                    self.data = json.load(f)
        except Exception as e:
            log.warning("Failed to load %s: %s", self.path, e)
            self.data = {}

    def save(self) -> None:
        tmp = self.path + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self.data, f, ensure_ascii=False, indent=2)
            os.replace(tmp, self.path)
        except Exception as e:
            log.warning("Failed to save %s: %s", self.path, e)


track_cache_store = JsonStore(CACHE_FILE, default={})
state_store = JsonStore(STATE_FILE, default={"guilds": {}})
resume_store = JsonStore(RESUME_FILE, default={"saved_at": 0, "guilds": {}})
metrics_store = JsonStore(METRICS_FILE, default={"boots": 0, "totals": {}})


# -------------------------
# Metrics (B1)
# -------------------------
class BotMetrics:
    """Counters that answer "is this bot healthy?" without anyone reading the log file.

    Two lifetimes are kept side by side. `totals` is cumulative across restarts (rehydrated from
    metrics.json), `session` covers only the current process. Collapsing them would hide the one
    event the owner most wants to see the effect of -- a restart.

    Every counter is a plain float mutated from the event loop thread, so there is no lock here.
    `bump()` on an unknown field is a no-op rather than a KeyError: these calls sit in playback
    hot paths, and a typo in a metric name must never be able to break audio.
    """

    FIELDS: Tuple[str, ...] = (
        "tracks_played",       # vc.play() actually started
        "tracks_failed",       # a track was discarded after exhausting retries
        "extraction_errors",   # yt-dlp raised for a non-per-video reason
        "playback_seconds",    # audio delivered, measured by the frame clock
        "recoveries",          # watchdog / supervisor interventions
        "cache_hits",          # audio cache served a local file
        "cache_misses",        # audio cache had nothing, so we streamed
        "breaker_trips",       # yt-dlp circuit breaker opened
        "panel_edits",         # panel edits actually sent to Discord
        "panel_edits_saved",   # panel edits coalesced away by the rate-limit guard
        "voice_resumes",       # reconnected mid-track and resumed at position
        "restart_resumes",     # queues restored from resume_state.json after a restart
    )

    def __init__(self, store: JsonStore) -> None:
        self.store = store
        self.started_at = time.time()
        raw = store.data if isinstance(store.data, dict) else {}
        prev = raw.get("totals")
        prev = prev if isinstance(prev, dict) else {}
        self.totals: Dict[str, float] = {}
        self.session: Dict[str, float] = {}
        for key in self.FIELDS:
            try:
                self.totals[key] = float(prev.get(key, 0) or 0)
            except (TypeError, ValueError):
                self.totals[key] = 0.0
            self.session[key] = 0.0
        try:
            self.boots = int(raw.get("boots", 0) or 0) + 1
        except (TypeError, ValueError):
            self.boots = 1

    def bump(self, field: str, amount: float = 1.0) -> None:
        if field not in self.session:
            return
        self.session[field] += amount
        self.totals[field] += amount

    def cache_hit_rate(self) -> Optional[float]:
        """Fraction of playbacks served from the audio cache, or None with no data yet."""
        hits = self.totals["cache_hits"]
        total = hits + self.totals["cache_misses"]
        if total <= 0:
            return None
        return hits / total

    def snapshot(self) -> dict:
        return {
            "boots": self.boots,
            "totals": {k: round(v, 2) for k, v in self.totals.items()},
            "last_session": {k: round(v, 2) for k, v in self.session.items()},
            "session_started_at": int(self.started_at),
            "updated_at": int(time.time()),
        }

    def save(self) -> None:
        self.store.data = self.snapshot()
        self.store.save()


metrics = BotMetrics(metrics_store)



# -------------------------
# Models
# -------------------------
@dataclass
class CachedTrack:
    id: str
    title: str
    webpage_url: str
    duration: Optional[int] = None
    thumbnail: Optional[str] = None
    extracted_at: float = field(default_factory=lambda: time.time())
    channel: Optional[str] = None

    def is_fresh(self, max_age_sec: int = 60 * 60 * 24 * 7) -> bool:
        return (time.time() - self.extracted_at) < max_age_sec

    @staticmethod
    def from_dict(d: dict) -> "CachedTrack":
        return CachedTrack(
            id=d.get("id", ""),
            title=d.get("title", "Unknown Title"),
            webpage_url=d.get("webpage_url", ""),
            duration=d.get("duration"),
            thumbnail=d.get("thumbnail"),
            extracted_at=d.get("extracted_at", time.time()),
            channel=track_channel(d),
        )


# -------------------------
# Lyrics Fetcher (opt-in)
# -------------------------
# -------------------------
# Legal Lyrics Fetcher
# -------------------------
"""
LEGAL lyrics sources (no scraping copyrighted sites):
1) YouTube captions (public CC / auto-captions)  ✅ full + synced (when available)
2) LRClib.net (open, community LRC database)     ✅ full + synced (when available)
3) Musixmatch official API snippet               ✅ legal but **30% snippet only**
4) User-provided lyrics                          ✅ user responsibility

We explicitly DO NOT scrape Genius/AZLyrics/etc to respect copyright and Terms of Service.
"""

import os
import re
import hashlib
import aiohttp
from typing import Optional, List, Tuple, Dict, Any

# In-memory cache to reduce API calls (no persistent lyrics DB).
_LYRICS_CACHE_TTL_SEC = int(os.getenv("LYRICS_CACHE_TTL_SEC", "3600"))  # 1h
_LYRICS_FETCH_TIMEOUT = float(os.getenv("LYRICS_FETCH_TIMEOUT", "10"))
_MUSIXMATCH_ENABLE = os.getenv("MUSIXMATCH_ENABLE", "1") == "1"

# ------------------------------------------------------------------------------ lyrics latency
# Captions get their own, much tighter timeout than the 10 s chain budget. Measured on this
# machine the fast caption path costs ~200 ms and the library's stock path ~1.3 s, so 6 s is
# already ~4x the slow path -- a fetch still running at that point is stuck, not slow, and
# waiting the full 10 s only delays the LRClib fallback.
_CAPTION_FETCH_TIMEOUT = min(max(float(os.getenv("CAPTION_FETCH_TIMEOUT", "6") or 6), 1.0), 30.0)
# ...but that budget only fits the *warm* path. Measured, same machine and video:
#
#   caption index already cached  ->  550 ms  (139 ytdlp_options + 144 YoutubeDL + 249 GET)
#   caption index NOT cached      -> 7282 ms  (a full yt-dlp extraction dominates)
#
# 7282 > 6000, so a cold fetch was guaranteed to be cancelled a second before it succeeded --
# and because every failure path logged at debug, /sing then rendered nothing with no explanation
# while playback of the same video worked. That is the bug, and it is a timeout bug, not a
# captions bug: the worker thread went on to finish and log "46 cues" *after* the caller gave up.
#
# So the budget is now two-tier: the warm path keeps the tight one (a GET that misses 6 s really
# is stuck), and a cold fetch gets enough room to finish the extraction it has to do. Nothing
# waits on the cold case in the common flow -- ytdlp_get_stream_url caches the index when the
# track starts, so /sing on the playing track is always the 550 ms path.
_CAPTION_FETCH_TIMEOUT_COLD = min(
    max(float(os.getenv("CAPTION_FETCH_TIMEOUT_COLD", "18") or 18), _CAPTION_FETCH_TIMEOUT), 60.0
)
# Prefer the caption track in the language the video is actually in, over a translation into
# LYRICS_LANGS/LYRICS_TRANSLATE_TO. See _pick_caption_track: the translated tracks are re-chunked,
# so their cue boundaries do not fall on sung lines (measured: 160 ms out on cue one, and it
# grows). Set to 0 to read the panel in your own language and accept the looser sync.
LYRICS_PREFER_ORIGINAL = os.getenv("LYRICS_PREFER_ORIGINAL", "1") == "1"
# Captions and LRClib are raced against each other instead of tried in sequence. Captions are
# the better source (synced *and* complete), so when LRClib answers first we still give captions
# this much extra time to land before settling for the LRC.
_LYRICS_RACE_GRACE = min(max(float(os.getenv("LYRICS_RACE_GRACE", "0.6") or 0.6), 0.0), 5.0)
# ...but 0.6 s is calibrated for the cold caption path, where waiting longer would be a visible
# stall for no likely gain. When the caption index is already cached the caption fetch is one GET
# (550 ms measured), and it is worth holding LRClib's answer for, because the two sources are not
# interchangeable: captions belong to *this* video, while LRClib is matched by title/artist string
# and can hand back a different release whose timeline is shifted. Measured on one track, the same
# three opening lines: YouTube 18640/22640/27040 vs LRClib 19320/23210/27620, ~600 ms apart, and
# YouTube had 60 cues where LRClib had 44. Without this, every warm /sing settled for LRClib at
# 0.6 s and the caption result -- 80 ms later -- was thrown away.
_LYRICS_RACE_GRACE_WARM = min(
    max(float(os.getenv("LYRICS_RACE_GRACE_WARM", "2.0") or 2.0), _LYRICS_RACE_GRACE), 10.0
)
# YouTube's public InnerTube API key. See _fetch_captions_blocking for why hardcoding this is
# both safe and the single biggest latency win in the lyrics path. Override only if YouTube
# rotates it and the automatic re-scrape somehow picks up the wrong value.
_YT_INNERTUBE_KEY_SEED = os.getenv("YT_INNERTUBE_KEY", "AIzaSyAO_FJ2SlqU8Q4STEHLGCilw_Y9_11qcW8").strip()

# ------------------------------------------------------------------------------ lyrics timing
# Every timestamp in the lyrics path is an integer number of MILLISECONDS. It used to be whole
# seconds, and that was not a rounding detail -- it was the dominant source of sync error.
# YouTube caption cues do not land on second boundaries: measured on a real transcript,
# start=1.36 and start=18.64 were truncated by int() to 1 and 18, i.e. 360 ms and 640 ms early.
# LRC files carry centiseconds and _parse_lrc was throwing them away outright.
#
# Sub-second accuracy is exactly what a sing-along needs, so ms is the unit end to end:
# producers (_parse_lrc, _parse_lyrics, captions, _auto_time_unsynced) emit ms, the store is
# _sing_lines_ms, and the consumer compares against estimate_position_ms().

# Language ladder for YouTube captions. Vietnamese first: this is a Vietnamese-language bot,
# and youtube-transcript-api reports is_translatable=True on effectively every track, so a
# Vietnamese rendering is reachable even for songs that only ship English captions.
LYRICS_LANGS = [
    s.strip() for s in os.getenv("LYRICS_LANGS", "vi,en").split(",") if s.strip()
] or ["vi", "en"]
# Ask YouTube to machine-translate into this language when no track in LYRICS_LANGS exists.
# Set LYRICS_TRANSLATE_TO= (empty) to disable translation and take the original captions.
LYRICS_TRANSLATE_TO = os.getenv("LYRICS_TRANSLATE_TO", "vi").strip()
# Prefetch lyrics in the background as soon as a track starts, so /sing is instant instead of
# spending 1-3 s on network I/O while the user waits.
LYRICS_PREFETCH = os.getenv("LYRICS_PREFETCH", "1") == "1"
# Minimum seconds between sing-along message edits. Auto-generated captions run 60-200 cues per
# song; without a floor here that is 60-200 message edits and a guaranteed 429.
#
# 2.0 s was too conservative and became the dominant *visible* lag once the timestamps were
# accurate to the millisecond. Measured against a real 60-cue transcript (min gap 1.76 s, median
# 2.76 s), dropping to 1.0 s takes the worst render lag from 241 ms to 100 ms and the mean from
# 25 ms to 14 ms, while the busiest rolling 5 s window stays at 3 edits -- inside Discord's
# ~5-edits-per-5-s per-message bucket.
SING_EDIT_MIN_INTERVAL = min(max(float(os.getenv("SING_EDIT_MIN_INTERVAL", "1.0") or 1.0), 0.5), 15.0)
# Token-bucket capacity: how many edits may fire back-to-back after a quiet stretch.
#
# Default 1 -- i.e. a plain minimum gap -- and that is a measured result, not caution. Refilling
# one token per SING_EDIT_MIN_INTERVAL (1 s) already spends Discord's entire ~5-per-5-s edit
# budget, so *any* capacity above 1 overdraws it: simulated against a dense 400 ms-cue chorus,
# capacity 2 puts 6 edits in a 5 s window and capacity 3 puts 7. Raise this only if you accept
# discord.py queueing the overflow, which delays the very lines the burst was meant to speed up.
SING_EDIT_BURST = min(max(int(os.getenv("SING_EDIT_BURST", "1") or 1), 1), 3)
# Floor on how long the sing-along loop may sleep between checks. It no longer polls on a fixed
# tick -- it sleeps until the next cue's deadline (see _runner), capped at 1 s so pause/resume and
# /seek stay responsive -- so this is the busy-loop guard, not the detection latency. Detection is
# now bounded by the cue timestamps themselves rather than by a polling rate.
SING_POLL_INTERVAL = min(max(float(os.getenv("SING_POLL_INTERVAL", "0.10") or 0.10), 0.02), 2.0)
# Constant shift applied to the playback position before cues are looked up, in milliseconds.
# Positive = lyrics advance earlier (compensating for the listener hearing the audio later).
#
# Everything the bot can observe ends at "the frame has been handed to Discord's voice socket".
# What happens after that -- Discord's own relay plus the *receiving* client's jitter buffer,
# typically 40-100 ms -- is not measurable from here at any price, so it is a calibration
# constant rather than something to compute. 0 is honest by default; a user who says the words
# land slightly late should raise this by 50-100.
SING_SYNC_OFFSET_MS = min(max(int(os.getenv("SING_SYNC_OFFSET_MS", "0") or 0), -5000), 5000)
# Trust discord.py's frame counter as the playback clock instead of the wall clock. See
# estimate_position_ms() for the measurements; set to 0 only to compare against the old
# behaviour.
SING_FRAME_CLOCK = os.getenv("SING_FRAME_CLOCK", "1") == "1"

# Milliseconds of audio per Opus frame, i.e. per AudioPlayer.loops tick. Taken from discord.py
# rather than hardcoded as 20 so the two can never disagree if it ever changes upstream.
try:  # pragma: no cover - depends on the installed discord.py
    _FRAME_MS = int(discord.opus.Encoder.FRAME_LENGTH)
except Exception:  # pragma: no cover
    _FRAME_MS = 20

# Cue text that carries no lyric. Kept as module constants so the caption path and any future
# producer filter identically.
_LYRIC_GARBAGE_EXACT = {"[Music]", "[Applause]", "♪", "[♪]"}
_LYRIC_GARBAGE_RE = tuple(
    re.compile(p, re.IGNORECASE)
    for p in (
        r'^\[.*\]$',
        r'^[♪♫♬♩\s]+$',
        r'^(uh|um|ah|oh|yeah|uh huh|mmm)$',
    )
)


def _is_lyric_garbage(txt: str) -> bool:
    if not txt or len(txt) < 2:
        return True
    # Normalize unicode to catch different representations of same character
    import unicodedata
    normalized = unicodedata.normalize("NFC", txt).strip()
    if normalized in _LYRIC_GARBAGE_EXACT:
        return True
    if any(p.match(normalized) for p in _LYRIC_GARBAGE_RE):
        return True
    return False


def _clean_lyric_text(txt: str) -> str:
    """Strip the decoration YouTube's caption authors wrap sung lines in.

    Real example from a live fetch: "♪ We're no strangers to love ♪". The note glyphs are
    not part of the lyric and just eat width in an embed, so they come off the ends -- while a
    line made *only* of notes is still caught by _is_lyric_garbage.

    Also normalizes Unicode to NFC form to fix spelling issues where combining characters
    or different encoding forms could produce garbled text.
    """
    import unicodedata
    # Normalize to NFC form to handle combining characters properly
    txt = unicodedata.normalize("NFC", txt or "")
    txt = re.sub(r'\s+', ' ', txt.replace("\n", " ")).strip()
    # Strip note characters from ends
    txt = txt.strip('♪♫♬♩ \t').strip()
    # Fix common HTML/URL encoding artifacts
    txt = txt.replace("&amp;", "&").replace("&lt;", "<").replace("&gt;", ">").replace("&quot;", '"').replace("&apos;", "'")
    txt = txt.replace("&#39;", "'").replace("&#x27;", "'").replace("&nbsp;", " ")
    return txt.strip()


def _fmt_ms(ms: Optional[int]) -> str:
    """mm:ss.d for the sing-along panel -- one decimal, so the sub-second sync is visible.

    fmt_duration_mmss() takes seconds and is right for queue/track lengths; showing whole
    seconds here would hide exactly the precision this path was rebuilt to get.
    """
    if ms is None:
        return "--:--.-"
    ms = max(0, int(ms))
    m, rem = divmod(ms, 60_000)
    return f"{m:02d}:{rem // 1000:02d}.{(rem % 1000) // 100}"


# ------------------------------------------------------------------ caption tracks from yt-dlp
# Every extraction yt-dlp performs for playback *already* returns the full caption index --
# `subtitles` (author-uploaded) and `automatic_captions` (ASR, plus ~940 machine translations of
# it), each offering the same track in several formats. The bot used to throw all of that away
# and then go and ask YouTube for captions a second time over a bare `requests` session with no
# cookies, no PO token and no client fingerprint. On a residential IP that mostly works; from a
# datacentre IP it is the request most likely to be refused, which is why /sing could fail on a
# VPS where playback was fine.
#
# Keeping the index costs one dict slice and no network at all, and the caption fetch then needs
# only the small timedtext GET.
#
# Format choice is json3, which carries **integer milliseconds** natively:
#
#   {"events":[{"tStartMs":18640,"dDurationMs":3240,"segs":[{"utf8":"..."}]}, ...]}
#
# so there is no float-seconds -> ms conversion in this path and therefore no rounding error to
# reason about. srv1/vtt/ttml all render the same instants as text and have to be parsed back.
_CAPTION_TRACKS: "Dict[str, Dict[str, Any]]" = {}
_CAPTION_TRACKS_ORDER: Deque[str] = deque()
_CAPTION_TRACKS_LOCK = threading.Lock()
_CAPTION_TRACKS_MAX = 64
_CAPTION_TRACKS_TTL = 3600.0  # timedtext URLs are signed with an `expire` param (~6 h observed)


def _caption_index_from_info(info: Optional[dict]) -> Optional[Dict[str, Any]]:
    """Reduce a yt-dlp info dict to {"manual": {lang: url}, "auto": {lang: url}}, json3 only.

    Also records `orig`: the language actually spoken/sung in the video. This is the single most
    important field for picking a track, because "manual vs automatic" does NOT mean "original vs
    translated" -- an author-uploaded track can be a human *translation* (measured on one video:
    manual = de-DE, en, es-419, ja, pt-BR) while `automatic_captions` contains both the ASR of the
    real audio and ~160 machine translations of it. Only the original-language track carries the
    words that are being sung, on cue boundaries that match how they are sung.

    Two sources for it, in order of trustworthiness:
      * `info["language"]`, which yt-dlp fills from the player response;
      * the `<lang>-orig` key yt-dlp synthesises in `automatic_captions` for the ASR source track.
    """
    if not isinstance(info, dict):
        return None
    out: Dict[str, Any] = {"manual": {}, "auto": {}}
    for key, bucket in (("subtitles", "manual"), ("automatic_captions", "auto")):
        for lang, tracks in (info.get(key) or {}).items():
            if not isinstance(tracks, list):
                continue
            for t in tracks:
                if isinstance(t, dict) and t.get("ext") == "json3" and t.get("url"):
                    out[bucket][str(lang)] = str(t["url"])
                    break
    if not out["manual"] and not out["auto"]:
        return None
    orig = info.get("language")
    if not orig:
        for lang in out["auto"]:
            if lang.lower().endswith("-orig"):
                orig = lang[:-5]
                break
    out["orig"] = str(orig).lower() if orig else None
    out["at"] = time.time()
    return out


def _remember_caption_tracks(video_id: Optional[str], info: Optional[dict]) -> None:
    """Cache the caption index from an extraction that has already happened. Never raises."""
    if not video_id:
        return
    try:
        idx = _caption_index_from_info(info)
        if idx is None:
            return
        with _CAPTION_TRACKS_LOCK:
            if video_id not in _CAPTION_TRACKS:
                _CAPTION_TRACKS_ORDER.append(video_id)
            _CAPTION_TRACKS[video_id] = idx
            while len(_CAPTION_TRACKS_ORDER) > _CAPTION_TRACKS_MAX:
                _CAPTION_TRACKS.pop(_CAPTION_TRACKS_ORDER.popleft(), None)
    except Exception:
        pass


def _cached_caption_tracks(video_id: Optional[str]) -> Optional[Dict[str, Any]]:
    """The cached caption index for a video, or None when absent or past its TTL."""
    if not video_id:
        return None
    with _CAPTION_TRACKS_LOCK:
        idx = _CAPTION_TRACKS.get(video_id)
        if idx is None:
            return None
        if time.time() - float(idx.get("at") or 0) > _CAPTION_TRACKS_TTL:
            _CAPTION_TRACKS.pop(video_id, None)
            try:
                _CAPTION_TRACKS_ORDER.remove(video_id)
            except ValueError:
                pass
            return None
        return idx


def _pick_caption_track(idx: Dict[str, Any]) -> Optional[Tuple[str, str, str]]:
    """Choose one track from a caption index. Returns (url, lang, kind) or None.

    The ladder is built around one measured fact rather than around language preference. On
    `dQw4w9WgXcQ` the two candidate tracks are:

        manual / en   -> cues at 18640, 22640, 27040 ms   (human, phrase-aligned)
        auto   / vi   -> cues at 18800, 21800, 25960 ms   (machine translation, re-segmented)

    They are not the same timeline. The translation is produced by re-chunking the ASR output, so
    its boundaries fall where a sentence ends in Vietnamese, not where a line is sung. Picking it
    costs ~160 ms of offset on cue one and much more later, which no amount of clock accuracy
    downstream can undo -- so for a sing-along panel the original-language track wins first, and
    translations are a fallback for when there is nothing in the original language.

    Priority:
      1. author-uploaded, original language  -- human transcription, human cue boundaries;
      2. ASR, original language              -- right words, machine boundaries;
      3. author-uploaded, a LYRICS_LANGS language (a human translation beats a machine one);
      4. ASR/translation into a LYRICS_LANGS language, then into LYRICS_TRANSLATE_TO;
      5. anything at all, English first, so a video with only Japanese captions still syncs.

    Set LYRICS_PREFER_ORIGINAL=0 to swap 1-2 with 3-4, i.e. to read the panel in your own
    language and accept the coarser timing.

    Language matching is prefix-based on purpose: YouTube ships "en", "en-orig", "en-US" and "vi"
    alongside "vi-VN", and an exact-match ladder silently skips the regional variants.
    """
    manual, auto = idx.get("manual") or {}, idx.get("auto") or {}
    orig = idx.get("orig")

    def find(pool: Dict[str, str], want: str) -> Optional[str]:
        want = want.lower()
        # Shortest first, so a bare "en" is preferred over "en-US"/"en-orig" when both exist.
        for lang in sorted(pool, key=lambda s: (len(s), s)):
            low = lang.lower()
            if low == want or low.startswith(want + "-") or low.startswith(want + "_"):
                return lang
        return None

    def in_original() -> Optional[Tuple[str, str, str]]:
        if not orig:
            return None
        for pool, kind in ((manual, "manual"), (auto, "asr")):
            lang = find(pool, orig)
            if lang:
                return pool[lang], lang, kind
        return None

    def in_wanted() -> Optional[Tuple[str, str, str]]:
        for wanted in LYRICS_LANGS:
            lang = find(manual, wanted)
            if lang:
                return manual[lang], lang, "manual"
        for wanted in LYRICS_LANGS:
            lang = find(auto, wanted)
            if lang:
                return auto[lang], lang, "auto"
        if LYRICS_TRANSLATE_TO:
            for pool, kind in ((manual, "manual"), (auto, "translated")):
                lang = find(pool, LYRICS_TRANSLATE_TO)
                if lang:
                    return pool[lang], lang, kind
        return None

    order = (in_original, in_wanted) if LYRICS_PREFER_ORIGINAL else (in_wanted, in_original)
    for step in order:
        got = step()
        if got:
            return got

    for pool, kind in ((manual, "manual"), (auto, "auto")):
        lang = find(pool, "en") or (sorted(pool)[0] if pool else None)
        if lang:
            return pool[lang], lang, kind
    return None


_CAPTION_EXTRACT_LOCKS: "Dict[str, threading.Lock]" = {}


def _caption_extract_lock(video_id: str) -> threading.Lock:
    """One lock per video for the cold caption extraction.

    A cold fetch costs a full yt-dlp extraction (7.3 s measured). Without this, a lyrics prefetch
    for the next track and a /sing on it -- or two people running /sing at once -- each start their
    own, and on a single-vCore VPS those extractions fight each other and the ffmpeg that is
    currently decoding audio. The second caller waits and then finds the index in the cache.
    """
    with _CAPTION_TRACKS_LOCK:
        lock = _CAPTION_EXTRACT_LOCKS.get(video_id)
        if lock is None:
            lock = _CAPTION_EXTRACT_LOCKS[video_id] = threading.Lock()
            # Bounded alongside the index itself; these are 40-byte objects but the dict is not
            # allowed to grow without limit either.
            if len(_CAPTION_EXTRACT_LOCKS) > _CAPTION_TRACKS_MAX * 2:
                for stale in [k for k in _CAPTION_EXTRACT_LOCKS if k not in _CAPTION_TRACKS][:32]:
                    if stale != video_id:
                        _CAPTION_EXTRACT_LOCKS.pop(stale, None)
        return lock


def _parse_json3_captions(payload: bytes) -> List[Tuple[int, str]]:
    """json3 caption bytes -> [(start_ms, text)], sorted, garbage cues dropped.

    `tStartMs` is already an integer number of milliseconds as YouTube publishes it, so this
    function does no arithmetic on timestamps whatsoever -- the value that reaches the sync loop
    is byte-for-byte the one in YouTube's own timing data.

    A cue's text is split across `segs` (ASR tracks put one word per seg, each with its own
    `tOffsetMs`). They are joined rather than emitted separately: a per-word panel would need a
    message edit per word, and Discord's edit budget is ~5 per 5 s.
    """
    data = json.loads(payload.decode("utf-8", "replace"))
    lines: List[Tuple[int, str]] = []
    for ev in data.get("events") or []:
        segs = ev.get("segs")
        if not segs:
            continue  # window/positioning events carry no text
        try:
            start_ms = max(0, int(ev.get("tStartMs") or 0))
        except (TypeError, ValueError):
            continue
        txt = _clean_lyric_text("".join(str(s.get("utf8") or "") for s in segs))
        if _is_lyric_garbage(txt):
            continue
        lines.append((start_ms, txt))
    lines.sort(key=lambda x: x[0])
    return lines


# Lyrics fetches get their own small thread pool rather than sharing _YTDLP_EXECUTOR. The
# transcript library is synchronous `requests`, and asyncio.wait_for cancels the *future* but
# cannot kill the thread -- so a hung fetch keeps its worker past the timeout. Sharing would let
# a few stuck lyric fetches starve yt-dlp extraction of workers.
#
# 4 workers, not 2: captions and LRClib are now raced concurrently, and the current track, the
# next track and a manual /sing can all be in flight at once. With 2 the race would serialise
# against the prefetch, which is the opposite of the point.
#
# On a single-vCore host that reasoning still holds -- these threads are waiting on sockets, not
# burning CPU -- but 4 of them plus 2 yt-dlp workers is a lot of runnable threads for one core to
# interleave with a 20 ms-deadline audio thread, so the default now scales with the CPU count and
# keeps a floor of 2 so the captions/LRClib race is never serialised.
_LYRICS_EXECUTOR = ThreadPoolExecutor(
    max_workers=min(
        max(int(os.getenv("LYRICS_WORKERS", "0") or 0) or max(2, os.cpu_count() or 2), 1),
        8,
    ),
    thread_name_prefix="lyrics",
)


def _lyrics_cache_key(track_title: str, artist: Optional[str], duration: Optional[int], video_id: Optional[str]) -> str:
    base = f"{(track_title or '').strip().lower()}|{(artist or '').strip().lower()}|{duration or 0}|{video_id or ''}"
    return hashlib.sha256(base.encode("utf-8", "ignore")).hexdigest()[:20]


def _auto_time_unsynced(lines: List[Tuple[Optional[int], str]], duration: Optional[int]) -> List[Tuple[int, str]]:
    """Assign approximate MILLISECOND timestamps to unsynced lyrics so sing-along still works."""
    # Keep only non-empty text
    plain = [t for (ts, t) in lines if t and t.strip()]
    if not plain:
        return []
    dur = int(duration or 0)
    # Fallback duration: assume ~3 minutes if unknown
    if dur <= 0:
        dur = 180
    # Ensure minimum duration to avoid division issues
    dur = max(dur, 10)  # At least 10 seconds
    n = len(plain)
    
    # Spread lines evenly across the song duration
    # First line at 3 seconds, last line at (duration - 3) seconds
    start_ms = 3_000
    end_ms = max(dur * 1000 - 3_000, start_ms + 5_000)  # End at dur-3s, with minimum span
    
    span = end_ms - start_ms
    # Use floating point division for even spacing, then convert to int
    if n == 1:
        step = span
    else:
        step = span / (n - 1) if n > 1 else span
    
    out: List[Tuple[int, str]] = []
    for i, txt in enumerate(plain):
        # Calculate timestamp with proper rounding
        t = int(start_ms + i * step)
        # Ensure we don't exceed the end time
        t = min(t, end_ms)
        out.append((t, txt.strip()))
    return out


class LegalLyricsFetcher:
    """Fetch lyrics only from legal sources."""

    LRCLIB_API = "https://lrclib.net/api/search"
    MUSIXMATCH_API = "https://api.musixmatch.com/ws/1.1"

    # key -> {exp, result}. Bounded, because prefetching means an entry is now created for every
    # track played rather than only for tracks someone ran /sing on.
    _cache: Dict[str, Dict[str, Any]] = {}
    _CACHE_MAX = min(max(int(os.getenv("LYRICS_CACHE_MAX", "300") or 300), 16), 5000)

    # Per-key locks so the background prefetch and a user pressing 🎤 a second later do one
    # network round trip between them instead of two. Refcounted and popped when the last waiter
    # leaves, so unlike the other lock maps in this file this one cannot grow without bound.
    _locks: Dict[str, asyncio.Lock] = {}
    _lock_users: Dict[str, int] = {}

    # One-shot latch for the missing-dependency warning in _get_yt_api. Not per-thread: the
    # answer is a property of the interpreter, so one line in the log is the right amount.
    _warned_no_transcript_api: bool = False

    @classmethod
    def _cache_put(cls, key: str, result: Dict[str, Any], ttl: float) -> None:
        if len(cls._cache) >= cls._CACHE_MAX:
            now = time.time()
            for k in [k for k, v in cls._cache.items() if v.get("exp", 0) <= now]:
                cls._cache.pop(k, None)
            while len(cls._cache) >= cls._CACHE_MAX:
                try:
                    cls._cache.pop(next(iter(cls._cache)))  # dicts are insertion-ordered: oldest first
                except StopIteration:
                    break
        cls._cache[key] = {"exp": time.time() + ttl, "result": result}

    @staticmethod
    def _extract_artist_title(full_title: str) -> Tuple[Optional[str], str]:
        """Extract artist and title from common formats."""
        full_title = (full_title or "").strip()
        # Artist - Title
        m = re.match(r'^(.+?)\s*[-–—]\s*(.+)$', full_title)
        if m:
            return m.group(1).strip(), m.group(2).strip()
        # Artist: Title
        m = re.match(r'^(.+?):\s*(.+)$', full_title)
        if m:
            return m.group(1).strip(), m.group(2).strip()
        # Title (Artist)
        m = re.match(r'^(.+?)\s*\(([^)]+)\)$', full_title)
        if m:
            return m.group(2).strip(), m.group(1).strip()
        return None, full_title

    @staticmethod
    def _clean_title(track_title: str) -> str:
        """Clean track title for searching lyrics.

        Removes bracketed parts, feat/ft credits, and normalizes whitespace.
        This ensures better matching with lyrics databases.
        """
        import unicodedata
        # Normalize unicode first
        title = unicodedata.normalize("NFC", track_title or "").strip()
        # Remove bracketed parts (including parentheses, square brackets)
        title = re.sub(r'\(.*?\)|\[.*?\]', '', title)
        # Remove feat/ft credits
        title = re.sub(r'\s+(feat\.|ft\.)\s+.*$', '', title, flags=re.IGNORECASE)
        # Remove common noise words
        title = re.sub(r'\s+', ' ', title).strip()
        return title

    @staticmethod
    def _parse_lrc(lrc_text: str) -> List[Tuple[int, str]]:
        """Parse synced LRC -> [(ms, text), ...].

        The fractional field is the whole point of the LRC format and the old version dropped
        it (`mm, ss, _cs, txt = m.groups()`), quantising every cue to a whole second. LRC uses
        centiseconds by convention but 1- and 3-digit fractions both occur in the wild, so the
        digits are scaled by their position rather than assumed to be hundredths.
        """
        out: List[Tuple[int, str]] = []
        if not lrc_text:
            return out
        for line in lrc_text.splitlines():
            line = line.strip()
            if not line:
                continue
            # [mm:ss.xx] text
            m = re.match(r'^\[(\d{1,3}):(\d{2})(?:[.:](\d{1,3}))?\](.*)$', line)
            if not m:
                continue
            mm, ss, frac, txt = m.groups()
            txt = (txt or "").strip()
            # Skip metadata tags like [ar:], [ti:]
            if not txt or txt.startswith('['):
                continue
            ts = (int(mm) * 60 + int(ss)) * 1000
            if frac:
                # "5" -> 500 ms (1 digit = centiseconds * 10), "05" -> 50 ms, "005" -> 5 ms
                # LRC centisecond convention: 1 digit = 10ms, 2 digits = 1ms, 3 digits = 0.1ms
                frac_len = len(frac)
                if frac_len == 1:
                    ts += int(frac) * 100  # 5 -> 500ms
                elif frac_len == 2:
                    ts += int(frac) * 10   # 05 -> 50ms
                else:
                    ts += int(frac)        # 005 -> 5ms
            out.append((ts, txt))
        # de-dup consecutive identical lines
        dedup: List[Tuple[int, str]] = []
        last_txt = None
        for ts, txt in out:
            if txt == last_txt:
                continue
            dedup.append((ts, txt))
            last_txt = txt
        return dedup

    # ---------------------------------------------------------------- transcript API plumbing
    # One YouTubeTranscriptApi instance PER THREAD, over a per-thread requests.Session.
    #
    # The previous single shared instance was a latent bug: the library's own docstring says
    # "As this class will initialize a `requests.Session` object, it is not thread-safe. Make
    # sure to initialize an instance of YouTubeTranscriptApi per thread, if used in a
    # multi-threading scenario!" -- and _LYRICS_EXECUTOR has several workers. threading.local
    # keeps the keep-alive benefit (each worker reuses its own warm connection across songs)
    # without sharing a Session's connection pool and cookie jar across threads.
    _yt_tls = threading.local()

    # The InnerTube API key, cached process-wide. See _captions_json_fast.
    _yt_key: Optional[str] = _YT_INNERTUBE_KEY_SEED or None
    _yt_key_lock = threading.Lock()

    @staticmethod
    def _get_yt_session() -> Any:
        """This thread's requests.Session, with a connection pool sized for the fast path."""
        sess = getattr(LegalLyricsFetcher._yt_tls, "session", None)
        if sess is not None:
            return sess
        try:
            import requests
            from requests.adapters import HTTPAdapter
        except Exception as e:
            log.debug("requests not available: %s", e)
            return None
        sess = requests.Session()
        # Both the InnerTube POST and the timedtext GET hit www.youtube.com, so a single pooled
        # connection serves an entire fetch -- no TLS handshake per request.
        try:
            adapter = HTTPAdapter(pool_connections=4, pool_maxsize=4, max_retries=0)
            sess.mount("https://", adapter)
            sess.mount("http://", adapter)
        except Exception:
            pass
        sess.headers.update({"Accept-Language": "en-US,en;q=0.9"})
        LegalLyricsFetcher._yt_tls.session = sess
        return sess

    @staticmethod
    def _get_yt_api() -> Any:
        """This thread's transcript-API instance, or None when the package is not installed."""
        api = getattr(LegalLyricsFetcher._yt_tls, "api", None)
        if api is not None:
            return api
        try:
            from youtube_transcript_api import YouTubeTranscriptApi
        except Exception as e:
            # log.debug was wrong here: this is a *missing dependency*, and at the default
            # LOG_LEVEL=INFO it made the fallback caption source vanish with no trace at all.
            # Warn once -- once, because this runs per lyrics fetch and the answer never
            # changes within a process.
            if not LegalLyricsFetcher._warned_no_transcript_api:
                LegalLyricsFetcher._warned_no_transcript_api = True
                log.warning(
                    "youtube-transcript-api is not installed (%s), so the fallback caption "
                    "source is unavailable; /sing relies on yt-dlp captions alone. Install it "
                    "with the SAME interpreter that runs the bot: "
                    "python -m pip install -U youtube-transcript-api defusedxml",
                    e,
                )
            return None
        try:
            # Hand it our pooled Session so the fallback path reuses the same warm connection
            # the fast path already opened.
            sess = LegalLyricsFetcher._get_yt_session()
            api = YouTubeTranscriptApi(http_client=sess) if sess is not None else YouTubeTranscriptApi()
        except Exception as e:
            log.warning("Could not construct YouTubeTranscriptApi: %s", e)
            return None
        LegalLyricsFetcher._yt_tls.api = api
        return api

    @staticmethod
    def _captions_json_fast(video_id: str) -> Any:
        """Get a TranscriptList without paying for YouTube's watch page.

        This is the single biggest latency win in the lyrics path. Measured on this machine,
        a stock `api.list()` costs ~1.3 s, split like this:

            GET  /watch?v=...            ~1050 ms   1.4 MB   <-- 83% of the fetch
            POST /youtubei/v1/player      ~130 ms   240 KB
            GET  /api/timedtext            ~50 ms   4.7 KB   <-- the actual lyrics

        The library downloads that 1.4 MB watch page for one reason only: to regex
        `"INNERTUBE_API_KEY":"..."` out of it. But that key is a public, static, client-wide
        constant -- not per-video and not per-session. Verified by scraping it from one video
        and successfully reusing it on three unrelated ones. Measured further: the endpoint
        returns HTTP 200 and a fully usable payload even for a deliberately bogus key, so it is
        not actually enforced on this client -- the seeded constant carries no real risk, and the
        rotation handling below is belt-and-braces rather than a path that fires today.

        Skipping the watch page takes the fetch from ~1300 ms to ~200 ms, and the cue list it
        produces is byte-identical to the library's (verified: same 60 cues, same timestamps).

        What the watch page *does* buy is YouTube's EU consent-interstitial flow, which
        _fetch_video_html handles by setting a CONSENT cookie and retrying. If that ever applies
        here the InnerTube POST fails and _fetch_captions_blocking falls back to api.list(),
        which still handles it -- so the consent case costs latency, not lyrics.

        Returns None to mean "no usable captions, don't bother with the slow path"; raises to
        mean "fall back to api.list()".
        """
        sess = LegalLyricsFetcher._get_yt_session()
        if sess is None:
            raise RuntimeError("no requests session")
        from youtube_transcript_api._transcripts import (
            TranscriptList, INNERTUBE_API_URL, INNERTUBE_CONTEXT,
        )

        key = LegalLyricsFetcher._yt_key
        if not key:
            raise RuntimeError("no innertube key")

        resp = sess.post(
            INNERTUBE_API_URL.format(api_key=key),
            json={"context": INNERTUBE_CONTEXT, "videoId": video_id},
            timeout=_CAPTION_FETCH_TIMEOUT,
        )
        if resp.status_code != 200:
            # Most likely the key rotated. Drop it so the next call re-scrapes, and let the
            # library's own path handle this one.
            with LegalLyricsFetcher._yt_key_lock:
                if LegalLyricsFetcher._yt_key == key:
                    LegalLyricsFetcher._yt_key = None
            raise RuntimeError(f"innertube HTTP {resp.status_code}")

        data = resp.json()
        status = (data.get("playabilityStatus") or {}).get("status")
        if status is not None and status != "OK":
            # Age-gated, bot-detected, region-blocked, unavailable... The library turns each of
            # these into a specific, loggable exception, which is worth the slow path here.
            raise RuntimeError(f"playabilityStatus={status}")

        cj = (data.get("captions") or {}).get("playerCaptionsTracklistRenderer")
        if not cj or "captionTracks" not in cj:
            return None  # genuinely no captions -- the slow path would say the same, slower
        return TranscriptList.build(sess, video_id, cj)

    @staticmethod
    def _refresh_innertube_key() -> None:
        """Re-scrape the InnerTube key from a watch page. Only on fast-path rejection."""
        sess = LegalLyricsFetcher._get_yt_session()
        if sess is None:
            return
        try:
            from youtube_transcript_api._settings import WATCH_URL
            html = sess.get(WATCH_URL.format(video_id="dQw4w9WgXcQ"), timeout=_CAPTION_FETCH_TIMEOUT).text
            m = re.search(r'"INNERTUBE_API_KEY":\s*"([a-zA-Z0-9_-]+)"', html)
            if m:
                with LegalLyricsFetcher._yt_key_lock:
                    LegalLyricsFetcher._yt_key = m.group(1)
                log.info("Refreshed InnerTube API key for captions")
        except Exception as e:
            log.debug("InnerTube key refresh failed: %s", e)

    @staticmethod
    def _select_transcript(transcript_list: Any) -> Any:
        """Pick the best track: manual in LYRICS_LANGS, else generated, else translated."""
        # Manual captions are human-written and properly time-aligned; generated ones are ASR
        # output. Prefer manual, walking LYRICS_LANGS in order, before falling back.
        for finder in ("find_manually_created_transcript", "find_generated_transcript"):
            try:
                return getattr(transcript_list, finder)(LYRICS_LANGS)
            except Exception:
                continue

        # Nothing in our languages: take any track and let YouTube translate it. Measured on
        # real videos every transcript reported is_translatable=True, so this is the path that
        # actually delivers Vietnamese for songs shipping English-only captions.
        if LYRICS_TRANSLATE_TO:
            try:
                for cand in transcript_list:
                    if getattr(cand, "is_translatable", False):
                        return cand.translate(LYRICS_TRANSLATE_TO)
            except Exception as e:
                log.debug("Caption translation to %s failed: %s", LYRICS_TRANSLATE_TO, e)
        return None

    @staticmethod
    def _fetch_captions_blocking(video_id: str) -> Optional[List[Tuple[int, str]]]:
        """Blocking half of the caption fetch. MUST be run in an executor.

        Every call in youtube-transcript-api goes through synchronous `requests`, so running
        this on the event loop stalls playback, heartbeats and every other guild for its whole
        duration -- which is exactly what the old code did.

        Two independent sources, tried in this order:

        1. **yt-dlp** (`_captions_via_ytdlp`). Uses the same cookie jar, JS runtime, client
           ladder and PO-token handling that playback uses, and reads json3, whose timestamps
           are integer milliseconds. Normally it costs one small HTTP GET, because the caption
           index was already cached from the extraction that started the track.
        2. **youtube-transcript-api** (below). A bare `requests` session with none of that
           hardening, and an optional dependency on top -- so it is the fallback, not the
           primary. It stays because it can still answer when yt-dlp's index is stale.

        On the API itself: version 1.0 removed the v0.x classmethods this used to call.
        `YouTubeTranscriptApi.list_transcripts(video_id)` no longer exists at all (verified:
        `hasattr(YouTubeTranscriptApi, "list_transcripts")` is False) -- it is now the instance
        method `api.list(video_id)`. And cues come back as FetchedTranscriptSnippet dataclasses
        with `.text` / `.start` / `.duration` attributes, so `cap.get("start")` is gone too.

        Two ways to get the track list: _captions_json_fast (~200 ms) and the library's own
        api.list() (~1300 ms). The fast one is tried first and the slow one is the safety net,
        so a library upgrade that moves the internals it borrows costs latency, not lyrics.
        """
        lines = LegalLyricsFetcher._captions_via_ytdlp(video_id)
        if lines:
            return lines

        transcript_list = None
        try:
            transcript_list = LegalLyricsFetcher._captions_json_fast(video_id)
            if transcript_list is None:
                return None  # no caption tracks at all; authoritative
        except Exception as e:
            log.debug("Fast caption path failed for %s (%s); using api.list()", video_id, e)
            if LegalLyricsFetcher._yt_key is None:
                # The key was rejected, so _captions_json_fast cleared it. Re-scrape and retry
                # the fast path once rather than falling straight through: api.list() would
                # fetch the same 1.4 MB watch page a second time for the same key.
                LegalLyricsFetcher._refresh_innertube_key()
                try:
                    transcript_list = LegalLyricsFetcher._captions_json_fast(video_id)
                    if transcript_list is None:
                        return None
                except Exception as e2:
                    log.debug("Fast caption path failed again for %s: %s", video_id, e2)

        if transcript_list is None:
            api = LegalLyricsFetcher._get_yt_api()
            if api is None:
                return None
            try:
                transcript_list = api.list(video_id)
            except Exception as e:
                log.debug("No transcript list for %s: %s", video_id, e)
                return None

        transcript = LegalLyricsFetcher._select_transcript(transcript_list)
        if transcript is None:
            return None

        try:
            fetched = transcript.fetch()
        except Exception as e:
            log.debug("Transcript fetch failed for %s: %s", video_id, e)
            return None

        lines: List[Tuple[int, str]] = []
        for cap in fetched:
            # Attribute access for v1.x snippets, .get() for the legacy dict shape that
            # to_raw_data() and pre-1.0 versions produce. Supporting both costs four lines.
            if isinstance(cap, dict):
                raw_start, raw_text = cap.get("start", 0), cap.get("text") or ""
            else:
                raw_start, raw_text = getattr(cap, "start", 0), getattr(cap, "text", "") or ""
            try:
                # round(), not int(): int() truncates, so a cue at 1.998 s would land at 1.0 s.
                start_ms = max(0, int(round(float(raw_start) * 1000)))
            except (TypeError, ValueError):
                continue
            txt = _clean_lyric_text(str(raw_text))
            if _is_lyric_garbage(txt):
                continue
            lines.append((start_ms, txt))

        lines.sort(key=lambda x: x[0])
        return lines or None

    @staticmethod
    def _captions_via_ytdlp(video_id: str) -> Optional[List[Tuple[int, str]]]:
        """Captions through yt-dlp's own HTTP stack. Blocking; run in an executor.

        This is the primary caption source. What it buys over youtube-transcript-api:

        * the runtime cookie jar, the Deno JS runtime, the client ladder and
          `formats=missing_pot` -- i.e. every hardening added for playback applies here too,
          instead of a naked `requests.Session` that a datacentre IP gets challenged on;
        * json3, so cue starts arrive as integer milliseconds and are used verbatim;
        * usually no extraction at all, because the caption index was cached by
          ytdlp_get_stream_url when the track started.

        The jar is opened read-only (`writable_cookies=False`): a caption fetch races the
        prefetch for the *next* track, and two writers on one jar is how rotated cookies get
        lost. Reading cannot rotate anything, so there is nothing to save.
        """
        idx = _cached_caption_tracks(video_id)
        cleanup = None
        try:
            if idx is None:
                # Cache miss: /sing on a track queued before this process started, or an entry
                # aged past its TTL. Paying one extraction is still better than failing -- but
                # only one, hence the per-video lock. Whoever gets it extracts; the others come
                # out of the wait and find the index already cached.
                with _caption_extract_lock(video_id):
                    idx = _cached_caption_tracks(video_id)
                    if idx is None:
                        opts, cleanup = ytdlp_options(
                            clients=None, use_cookies=True, writable_cookies=False
                        )
                        opts["skip_download"] = True
                        with yt_dlp.YoutubeDL(opts) as ydl:
                            info = ydl.extract_info(
                                f"https://www.youtube.com/watch?v={video_id}", download=False
                            )
                        idx = _caption_index_from_info(info)
                        if idx is None:
                            log.info("No caption tracks for %s (video has no CC).", video_id)
                            return None
                        _remember_caption_tracks(video_id, info)

            picked = _pick_caption_track(idx)
            if picked is None:
                return None
            url, lang, kind = picked
            if cleanup is None:
                opts, cleanup = ytdlp_options(
                    clients=None, use_cookies=True, writable_cookies=False
                )
            with yt_dlp.YoutubeDL(opts) as ydl:
                payload = ydl.urlopen(url).read()

            lines = _parse_json3_captions(payload)
            if not lines:
                log.info("Caption track %s/%s for %s held no usable lyric lines.",
                         kind, lang, video_id)
                return None
            log.info("Captions via yt-dlp for %s: %d cues (%s, %s, original=%s).",
                     video_id, len(lines), kind, lang, idx.get("orig"))
            return lines
        except Exception as e:
            # Visible, because a silent caption failure is the whole reason /sing looked broken
            # while playback worked. INFO not WARNING: youtube-transcript-api is tried next, so
            # this is not yet a user-facing failure.
            log.info("yt-dlp caption path failed for %s (%s: %s); trying youtube-transcript-api.",
                     video_id, type(e).__name__, e)
            return None
        finally:
            if cleanup is not None:
                try:
                    cleanup()
                except Exception:
                    pass

    @staticmethod
    async def fetch_youtube_captions(video_id: str) -> Optional[List[Tuple[int, str]]]:
        """YouTube captions as [(ms, text)] -- original language preferred, else translated.

        The timeout depends on whether the caption index is already cached, because the two cases
        differ by more than an order of magnitude (550 ms vs 7.3 s measured). Deciding it here,
        outside the executor, keeps the blocking half free of timing policy.
        """
        loop = asyncio.get_running_loop()
        warm = _cached_caption_tracks(video_id) is not None
        timeout = _CAPTION_FETCH_TIMEOUT if warm else _CAPTION_FETCH_TIMEOUT_COLD
        try:
            return await asyncio.wait_for(
                loop.run_in_executor(
                    _LYRICS_EXECUTOR, LegalLyricsFetcher._fetch_captions_blocking, video_id
                ),
                timeout=timeout,
            )
        except asyncio.TimeoutError:
            # WARNING, not debug: this is the exact failure that made /sing look broken while
            # playback worked, and it is actionable (raise CAPTION_FETCH_TIMEOUT_COLD).
            log.warning(
                "YouTube captions timed out for %s after %.1fs (%s path). The fetch keeps running "
                "and will cache its caption index, so the next attempt should be fast.",
                video_id, timeout, "warm" if warm else "cold",
            )
            return None
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log.debug("YouTube captions failed: %s", e)
            return None

    @staticmethod
    async def fetch_lrclib(track_title: str, artist: Optional[str] = None, duration: Optional[int] = None) -> Optional[List[Tuple[int, str]]]:
        """LRClib synced lyrics (LRC). Legal: open community database."""
        try:
            clean_title = LegalLyricsFetcher._clean_title(track_title)
            if not clean_title:
                return None
            params: Dict[str, str] = {"track_name": clean_title}
            if artist:
                params["artist_name"] = artist

            timeout = aiohttp.ClientTimeout(total=_LYRICS_FETCH_TIMEOUT)
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.get(LegalLyricsFetcher.LRCLIB_API, params=params) as resp:
                    if resp.status != 200:
                        return None
                    results = await resp.json()
                    if not results:
                        return None

            # Choose best result
            best = results[0]
            if duration:
                for r in results[:10]:
                    try:
                        rd = int(r.get("duration") or 0)
                    except Exception:
                        rd = 0
                    if rd and abs(rd - int(duration)) <= 5 and r.get("syncedLyrics"):
                        best = r
                        break

            synced = best.get("syncedLyrics")
            if not synced:
                return None
            parsed = LegalLyricsFetcher._parse_lrc(synced)
            return parsed or None

        except Exception as e:
            log.debug("LRClib fetch failed: %s", e)
            return None

    @staticmethod
    async def fetch_musixmatch_snippet(track_title: str, artist: Optional[str] = None, api_key: Optional[str] = None) -> Optional[Dict[str, Any]]:
        """Musixmatch official API snippet (legal). Returns snippet only (not full lyrics)."""
        if not _MUSIXMATCH_ENABLE:
            return None
        api_key = api_key or os.getenv("MUSIXMATCH_API_KEY")
        if not api_key:
            return None

        try:
            timeout = aiohttp.ClientTimeout(total=_LYRICS_FETCH_TIMEOUT)
            async with aiohttp.ClientSession(timeout=timeout) as session:
                # 1) search track
                search_params: Dict[str, Any] = {
                    "apikey": api_key,
                    "q_track": track_title,
                    "page_size": 1,
                    "s_track_rating": "desc",
                }
                if artist:
                    search_params["q_artist"] = artist

                async with session.get(f"{LegalLyricsFetcher.MUSIXMATCH_API}/track.search", params=search_params) as resp:
                    if resp.status != 200:
                        return None
                    data = await resp.json()
                    track_list = data.get("message", {}).get("body", {}).get("track_list", [])
                    if not track_list:
                        return None
                    track_id = track_list[0]["track"]["track_id"]

                # 2) get snippet
                sn_params = {"apikey": api_key, "track_id": track_id}
                async with session.get(f"{LegalLyricsFetcher.MUSIXMATCH_API}/track.snippet.get", params=sn_params) as resp:
                    if resp.status != 200:
                        return None
                    data = await resp.json()
                    snippet = data.get("message", {}).get("body", {}).get("snippet", {}) or {}
                    body = (snippet.get("snippet_body") or "").strip()
                    if not body:
                        return None

                return {
                    "snippet": body,
                    "copyright": (snippet.get("snippet_copyright") or "").strip(),
                    "language": (snippet.get("snippet_language") or "").strip(),
                    # note: this is not an official deep-link format, but still a safe attribution destination:
                    "attribution": f"https://www.musixmatch.com/search/{quote((artist+' ' if artist else '') + track_title)}",
                }
        except Exception as e:
            log.debug("Musixmatch snippet fetch failed: %s", e)
            return None

    async def fetch_legal(self, track: "Track") -> Dict[str, Any]:
        """Fetch with legal fallback chain. Returns a dict describing source + lines.

        Safe to call twice for the same track concurrently -- which is now the normal case, since
        _prefetch_lyrics fires when the song starts and the user may press 🎤 while it is still in
        flight. The second caller waits on the per-key lock and then reads the cache the first one
        filled, so the fallback chain (captions -> LRClib -> Musixmatch) runs once.
        """
        none_res = {"source": "none", "lines": None, "is_full": False, "is_synced": False, "attribution": None}
        try:
            artist, title = self._extract_artist_title(getattr(track, "title", "") or "")
            video_id = getattr(track, "id", None)
            duration = getattr(track, "duration", None)
            key = _lyrics_cache_key(title or "", artist, duration, video_id)

            cached = self._cache.get(key)
            if cached and cached.get("exp", 0) > time.time():
                return cached["result"]

            lock = self._locks.get(key)
            if lock is None:
                lock = self._locks[key] = asyncio.Lock()
            self._lock_users[key] = self._lock_users.get(key, 0) + 1
            try:
                async with lock:
                    # Re-check: whoever held the lock has almost certainly just filled the cache.
                    cached = self._cache.get(key)
                    if cached and cached.get("exp", 0) > time.time():
                        return cached["result"]
                    return await self._fetch_legal_locked(key, track, title, artist, duration, video_id)
            finally:
                # Refcount rather than `if not lock.locked()`: release() clears the flag before the
                # woken waiter resumes, so there is a window where the lock looks free while a
                # waiter is still queued -- popping there would hand the next caller a different
                # lock object and let two fetches run at once.
                n = self._lock_users.get(key, 1) - 1
                if n <= 0:
                    self._lock_users.pop(key, None)
                    if self._locks.get(key) is lock:
                        self._locks.pop(key, None)
                else:
                    self._lock_users[key] = n

        except Exception as e:
            log.debug("fetch_legal failed: %s", e)
            return none_res

    async def _fetch_legal_locked(
        self,
        key: str,
        track: "Track",
        title: Optional[str],
        artist: Optional[str],
        duration: Optional[int],
        video_id: Optional[str],
    ) -> Dict[str, Any]:
        """The fallback chain itself. Callers must hold the per-key lock from fetch_legal().

        Captions and LRClib are RACED, not tried in sequence. Sequentially, a video with no
        captions paid the whole caption timeout before LRClib was even asked -- the worst case
        for the most common miss. Racing them makes the wall time the *faster* of the two.

        Captions still win on quality (synced and complete, and matched to this exact video
        rather than to a title string), so a caption result is preferred whenever it arrives;
        when LRClib answers first, captions get _LYRICS_RACE_GRACE more seconds to land.
        Musixmatch stays strictly last: it is an unsynced partial snippet, only worth having
        when nothing else exists.
        """

        def _res(t: Optional["asyncio.Task"]) -> Any:
            """Result of a finished task, or None -- never raises, never blocks."""
            if t is None or not t.done() or t.cancelled():
                return None
            exc = t.exception()
            if exc is not None:
                log.debug("lyrics source failed: %s", exc)
                return None
            return t.result()

        yt_task: Optional[asyncio.Task] = None
        lrc_task: Optional[asyncio.Task] = None
        try:
            if isinstance(video_id, str) and len(video_id) == 11:
                yt_task = asyncio.create_task(self.fetch_youtube_captions(video_id))
            lrc_task = asyncio.create_task(
                self.fetch_lrclib(title or track.title, artist=artist, duration=duration)
            )

            # A warm caption index means the caption fetch is one cheap GET, so hold LRClib's
            # answer long enough for it to land; a cold one means a full extraction, and waiting
            # that out would be a visible stall for a result that may not even be better.
            grace = (
                _LYRICS_RACE_GRACE_WARM
                if _cached_caption_tracks(video_id) is not None
                else _LYRICS_RACE_GRACE
            )

            yt = lrc = None
            pending = {t for t in (yt_task, lrc_task) if t is not None}
            while pending:
                done, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
                if yt_task in done:
                    yt = _res(yt_task)
                if lrc_task in done:
                    lrc = _res(lrc_task)
                if yt:
                    break                      # captions win outright
                if lrc and pending:
                    # LRClib first. Wait out the grace window in case captions are close.
                    await asyncio.wait(pending, timeout=grace)
                    yt = _res(yt_task)
                    break
                if lrc:
                    break

            # 1) YouTube CC (best: synced + full)
            if yt:
                res = {
                    "source": "youtube",
                    "lines": yt,
                    "is_full": True,
                    "is_synced": True,
                    "attribution": f"https://youtube.com/watch?v={video_id}",
                }
                self._cache_put(key, res, _LYRICS_CACHE_TTL_SEC)
                return res

            # 2) LRClib (synced + full when available)
            if lrc:
                res = {
                    "source": "lrclib",
                    "lines": lrc,
                    "is_full": True,
                    "is_synced": True,
                    "attribution": "https://lrclib.net",
                }
                self._cache_put(key, res, _LYRICS_CACHE_TTL_SEC)
                return res

            # 3) Musixmatch snippet (unsynced, partial)
            mm = await self.fetch_musixmatch_snippet(title or track.title, artist=artist)
            if mm:
                # unsynced lines (None ts)
                mm_lines: List[Tuple[Optional[int], str]] = [(None, ln.strip()) for ln in (mm["snippet"] or "").splitlines() if ln.strip()]
                res = {
                    "source": "musixmatch",
                    "lines": mm_lines,
                    "is_full": False,
                    "is_synced": False,
                    "attribution": mm.get("attribution"),
                    "copyright": mm.get("copyright"),
                }
                self._cache_put(key, res, _LYRICS_CACHE_TTL_SEC)
                return res

            res = {"source": "none", "lines": None, "is_full": False, "is_synced": False, "attribution": None}
            self._cache_put(key, res, 300)  # short negative cache
            return res

        except asyncio.CancelledError:
            # A cancelled prefetch must not poison the cache -- /sing should retry, not be told
            # "no lyrics" for the next 30 minutes.
            raise
        except Exception as e:
            log.debug("lyrics fallback chain failed: %s", e)
            return {"source": "none", "lines": None, "is_full": False, "is_synced": False, "attribution": None}
        finally:
            # Whoever lost the race is no longer needed. (This cancels the awaiting future; the
            # executor thread behind a caption fetch finishes on its own, as documented on
            # _LYRICS_EXECUTOR -- which is why that pool is separate from yt-dlp's.)
            for t in (yt_task, lrc_task):
                if t is not None and not t.done():
                    t.cancel()


async def fetch_auto(track: "Track") -> Optional[List[Tuple[int, str]]]:
    """Backward-compatible helper: return only lines (synced if possible), timestamps in ms.

    Convenience wrapper around the global `lyrics_fetcher.fetch_legal()`.
    """
    res = await lyrics_fetcher.fetch_legal(track)
    lines = (res or {}).get("lines")
    if not lines:
        return None
    if not (res or {}).get("is_synced"):
        lines = _auto_time_unsynced(lines, getattr(track, "duration", None))
    out: List[Tuple[int, str]] = []
    for ts, txt in lines:
        if ts is None:
            continue
        out.append((int(ts), str(txt)))
    return out or None


# Global instance (kept name for backward compatibility)
lyrics_fetcher = LegalLyricsFetcher()
LYRICS_AUTO_ENABLE = os.getenv("LYRICS_AUTO_ENABLE", "0") == "1"

def track_channel(info: dict) -> Optional[str]:
    for key in ("channel", "uploader"):
        value = info.get(key)
        if isinstance(value, str) and value.strip():
            return " ".join(value.split())
    return None


@dataclass
class Track:
    id: str
    title: str
    webpage_url: str
    duration: Optional[int] = None
    thumbnail: Optional[str] = None
    requester_id: Optional[int] = None
    channel: Optional[str] = None

    @staticmethod
    def from_ytdlp_info(info: dict, requester_id: Optional[int]) -> "Track":
        # yt-dlp sometimes returns only an ID in `url` when using extract_flat; canonicalize it.
        url = (info.get("webpage_url") or info.get("original_url") or info.get("url") or "")
        url = str(url).strip()

        if url and not url.startswith("http"):
            vid = (info.get("id") or url or "").strip()
            extractor = str(info.get("extractor") or info.get("ie_key") or "").lower()
            if len(vid) == 11 and ("youtube" in extractor or extractor in ("", "youtube")):
                url = f"https://www.youtube.com/watch?v={vid}"

        if not url:
            vid = str(info.get("id") or "").strip()
            extractor = str(info.get("extractor") or info.get("ie_key") or "").lower()
            if vid and len(vid) == 11 and "youtube" in extractor:
                url = f"https://www.youtube.com/watch?v={vid}"

        return Track(
            id=info.get("id", "") or "",
            title=info.get("title") or "Unknown Title",
            webpage_url=url,
            duration=info.get("duration"),
            thumbnail=info.get("thumbnail"),
            requester_id=requester_id,
            channel=track_channel(info),
        )

    def to_dict(self) -> dict:
        """JSON-able form for the restart resume snapshot (B1).

        Only stable track metadata is written. googlevideo URLs are
        IP-and-time bound and dead within hours, so persisting one would guarantee a failed
        resume; the webpage_url is re-extracted on restore instead.
        """
        return {
            "id": self.id,
            "title": self.title,
            "webpage_url": self.webpage_url,
            "duration": self.duration,
            "thumbnail": self.thumbnail,
            "requester_id": self.requester_id,
            "channel": self.channel,
        }

    @staticmethod
    def from_dict(raw: Any) -> Optional["Track"]:
        """Inverse of to_dict(). Returns None for anything unusable rather than raising.

        The snapshot is a file on disk that a previous version of the bot wrote; a partial or
        hand-edited entry must cost that one track, not the whole restore.
        """
        if not isinstance(raw, dict):
            return None
        url = str(raw.get("webpage_url") or "").strip()
        if not url:
            return None
        dur = raw.get("duration")
        req = raw.get("requester_id")
        try:
            dur = int(dur) if dur is not None else None
        except (TypeError, ValueError):
            dur = None
        try:
            req = int(req) if req is not None else None
        except (TypeError, ValueError):
            req = None
        return Track(
            id=str(raw.get("id") or ""),
            title=str(raw.get("title") or "Unknown Title"),
            webpage_url=url,
            duration=dur,
            thumbnail=(str(raw["thumbnail"]) if raw.get("thumbnail") else None),
            requester_id=req,
            channel=track_channel(raw),
        )


class RepeatMode:
    NONE = "none"
    ONE = "song"
    ALL = "queue"


class GuildSettings:
    _settings: Dict[int, "GuildSettings"] = {}

    def __init__(self, guild_id: int):
        self.guild_id = guild_id

        # defaults
        self.language: str = "vi"
        self.stay_247: bool = False
        self.autoplay: bool = False

        # permissions / moderation
        self.dj_role_id: Optional[int] = None  # if set, only members with this role can control (unless manage_guild)
        self.request_channel_id: Optional[int] = None  # if set, bot will announce in that channel
        self.leave_timeout_sec: int = 180  # auto-leave after queue empty (if not 24/7)

        # audio defaults
        self.default_volume: int = 100  # percent
        self.default_filters: List[str] = ["none"]  # stacked filters

    @classmethod
    def get(cls, guild_id: int) -> "GuildSettings":
        if guild_id not in cls._settings:
            gs = GuildSettings(guild_id)
            # hydrate from state_store
            try:
                raw = state_store.data.get("guilds", {}).get(str(guild_id), {})
                if isinstance(raw, dict):
                    for k, v in raw.items():
                        if hasattr(gs, k):
                            setattr(gs, k, v)
            except Exception:
                pass
            cls._settings[guild_id] = gs
        return cls._settings[guild_id]

    def persist(self) -> None:
        state_store.data.setdefault("guilds", {})
        state_store.data["guilds"][str(self.guild_id)] = {
            "language": self.language,
            "stay_247": self.stay_247,
            "autoplay": self.autoplay,
            "dj_role_id": self.dj_role_id,
            "request_channel_id": self.request_channel_id,
            "leave_timeout_sec": self.leave_timeout_sec,
            "default_volume": self.default_volume,
            "default_filters": self.default_filters,
        }
        state_store.save()


# -------------------------
# yt-dlp helpers
# -------------------------

class YtdlpExtractionError(RuntimeError):
    """Raised when yt-dlp fails in a user-actionable way.

    `raw_error` keeps yt-dlp's own text even when the message shown to the user is a friendly
    hint. The circuit breaker classifies on the raw text: a hint is written in Vietnamese, so
    matching English markers against it would silently mis-file every categorised failure.
    """

    def __init__(self, message: str, *, raw: Optional[str] = None) -> None:
        super().__init__(message)
        self.raw_error: str = raw if raw is not None else str(message)


class YtdlpCircuitOpenError(YtdlpExtractionError):
    """Raised while the yt-dlp circuit breaker is open, instead of calling YouTube again.

    Carries the numbers the user-facing message needs. It subclasses YtdlpExtractionError so
    every existing `except YtdlpExtractionError` path keeps working unchanged; only
    MusicState._describe_play_error looks at the extra fields, to render the bilingual
    `ytdlp_breaker_open` string.
    """

    def __init__(self, retry_after: float, failures: int) -> None:
        self.retry_after = max(0.0, float(retry_after))
        self.failures = int(failures)
        super().__init__(
            "yt-dlp tạm nghỉ %.0fs sau %d lỗi liên tiếp (circuit breaker)"
            % (self.retry_after, self.failures)
        )


# Per-video refusals: the video itself is private, geo-blocked or age-gated. These are checked
# BEFORE the infrastructure buckets below because their error text overlaps -- "Sign in to
# confirm your age" matches the anti-bot branch, which then hands the user a wall of
# cookie-export instructions for a video no cookie jar can fix. They are also the failures the
# circuit breaker must ignore (see _ytdlp_error_is_per_video): one dead entry in a playlist is
# not YouTube throttling the bot.
_YTDLP_PER_VIDEO_MARKERS: Tuple[Tuple[str, Tuple[str, ...]], ...] = (
    ("age", (
        "confirm your age",
        "age-restricted",
        "age restricted",
        "inappropriate for some users",
    )),
    ("private", (
        "private video",
        "video is private",
        "join this channel to get access",
        "members-only",
        "members only content",
    )),
    ("region", (
        "not available in your country",
        # yt-dlp's actual wording for a geo-block is "The uploader has not made this video
        # available in your country", which does *not* contain the phrase above.
        "made this video available in your country",
        "blocked it in your country",
        "not available from your location",
        "geo restricted",
        "geo-restricted",
        "unavailable in your location",
    )),
)


def _ytdlp_per_video_reason(err_text: str) -> Optional[str]:
    """Which per-video category this error belongs to, or None if it is not one."""
    t = (err_text or "").lower()
    for reason, markers in _YTDLP_PER_VIDEO_MARKERS:
        if any(m in t for m in markers):
            return reason
    return None


def _ytdlp_error_is_per_video(err_text: str) -> bool:
    """True when the failure is about THIS video, not about the bot's access to YouTube.

    The circuit breaker exists to stop hammering YouTube when YouTube is refusing *us*. A
    private or geo-blocked video is a permanent property of that one video: counting it would
    trip the breaker on a playlist with a few dead entries and take the bot offline for a
    minute for no reason.
    """
    return _ytdlp_per_video_reason(err_text) is not None


def _ytdlp_user_hint_from_error(err_text: str) -> Optional[str]:
    t = (err_text or "").lower()

    per_video = _ytdlp_per_video_reason(t)
    if per_video == "age":
        return (
            "Video này **giới hạn tuổi** nên YouTube đòi đăng nhập.\n"
            "✅ Cần `cookies.txt` của một tài khoản đã đủ tuổi và đã xác minh (xem `/cookies`). "
            "Không có cookie hợp lệ thì không cách nào phát được video này — đây là giới hạn "
            "của YouTube, không phải lỗi bot.\n"
            "ℹ️ Các bài khác vẫn phát bình thường."
        )
    if per_video == "private":
        return (
            "Video này **riêng tư / chỉ dành cho thành viên** nên bot không xem được.\n"
            "✅ Hãy chọn một link công khai khác. Nếu bạn có quyền xem, cần `cookies.txt` của "
            "đúng tài khoản đó (xem `/cookies`).\n"
            "ℹ️ Đây là giới hạn quyền truy cập, không phải lỗi bot."
        )
    if per_video == "region":
        return (
            "Video này bị **chặn theo khu vực** (không phát được từ IP của server).\n"
            "✅ Thử một bản upload khác của cùng bài hát, hoặc đổi server/IP sang vùng được phép.\n"
            "ℹ️ `cookies.txt` thường **không** vượt được chặn khu vực."
        )

    if "po token" in t or "gvs po token" in t:
        return (
            "YouTube đang yêu cầu **PO Token** cho client này.\n"
            "✅ Bot đã bật `YTDLP_ALLOW_MISSING_POT=1` nên vẫn giữ được stream audio-only "
            "(opus 48 kHz) thay vì tụt xuống itag 18 (AAC 44.1 kHz), và tự kiểm tra URL "
            "trước khi phát.\n"
            "Nếu vẫn 403 liên tục: chạy **bgutil-ytdlp-pot-provider** (cách bền nhất) hoặc "
            "đặt `YTDLP_PO_TOKEN=\"web.gvs+<TOKEN>\"` (token tĩnh chỉ sống vài giờ)."
        )

    if "sign in to confirm" in t or "not a bot" in t or "use --cookies" in t or "cookies-from-browser" in t:
        return (
            "YouTube đang bật **anti-bot** (thường xảy ra trên IP datacenter/VPS).\n\n"
            "✅ Cách fix — export `cookies.txt` cho **đúng**:\n"
            "1) Mở một **profile browser riêng** (đừng dùng profile bạn đang dùng hằng ngày)\n"
            "2) Đăng nhập YouTube, mở `youtube.com/robots.txt`\n"
            "3) Export cookies bằng extension **giữ được cookie HttpOnly** "
            "(`LOGIN_INFO`, `__Secure-*` đều là HttpOnly — nhiều extension âm thầm bỏ chúng)\n"
            "4) **Đóng tab, KHÔNG bấm đăng xuất** — đăng xuất sẽ vô hiệu hoá luôn cookie vừa export\n"
            "5) Đừng tiếp tục dùng profile đó: browser rotate cookie sẽ làm file export chết\n\n"
            "Upload `cookies.txt` cạnh file bot, rồi chạy `/cookies refresh:True` để kiểm tra. "
            "Bot **không ghi đè** cookies gốc, chỉ dùng runtime jar riêng."
        )

    if "account cookies are no longer valid" in t or "rotated" in t:
        return (
            "YouTube đã **đăng xuất** phiên cookie này (nó xoá `LOGIN_INFO` giữa request) — "
            "nghĩa là file export đã cũ, không phải bot sai.\n"
            "✅ Export lại theo đúng 5 bước ở trên (quan trọng nhất: đóng tab mà **không đăng "
            "xuất**, và không dùng tiếp profile đó), rồi `/cookies refresh:True`.\n"
            "ℹ️ Không có cookies bot vẫn phát được opus 48 kHz (itag 251), chỉ mất khả năng "
            "xem nội dung giới hạn tuổi/riêng tư và mức Premium 256 kbps."
        )

    if "http error 403" in t or "forbidden" in t:
        return (
            "YouTube trả về **403 Forbidden** (hạn chế client/IP hoặc thiếu PO Token/cookie).\n"
            "✅ Thử: `cookies.txt` còn hiệu lực, chạy POT provider, hoặc đổi IP/server."
        )

    if "http error 429" in t or "too many requests" in t:
        return "YouTube rate-limit (**429**). Hãy giảm spam lệnh /play hoặc đổi IP."

    if "sabr streaming" in t or "missing a url" in t:
        return (
            "YouTube đang ép **SABR streaming** cho client này nên thiếu URL stream.\n"
            "✅ Bot sẽ tự thử lại bằng nhóm client khác (visionos/tv/... khi không có cookie, "
            "tv_downgraded/web_embedded/... khi có cookie)."
        )

    if "no player clients have been requested" in t:
        return (
            "Tất cả client được yêu cầu đều bị yt-dlp loại vì **không hỗ trợ cookie** "
            "(android/ios/visionos/tv_simply không hỗ trợ).\n"
            "✅ Bỏ `YTDLP_YT_CLIENTS` trong `.env` để bot tự chọn theo trạng thái đăng nhập, "
            "hoặc chỉ liệt kê client có cookie: `tv_downgraded,web_embedded,tv,web_safari,web,mweb`."
        )

    if "deno" in t or "js runtime" in t or "jsc" in t or "javascript" in t:
        return (
            "Thiếu **JS runtime** nên yt-dlp không giải được thử thách player của YouTube; nó sẽ "
            "rơi về nhóm client không hỗ trợ cookie và bỏ qua `cookies.txt`.\n"
            "✅ Cài Deno hoặc Node vào PATH, hoặc đặt `AUTO_INSTALL_DENO=1` trong `.env`."
        )

    # YouTube's client-attestation refusal. Means the player client was rejected outright,
    # NOT that the video is gone: the same ID extracts fine via another client.
    if "page needs to be reloaded" in t or "video unavailable" in t or "this video is unavailable" in t:
        return (
            "YouTube **từ chối client** đang dùng (lỗi *The page needs to be reloaded* / "
            "*Video unavailable*). Video thường vẫn còn — chỉ là client bị chặn trên IP này.\n"
            "✅ Bot đã tự thử lại qua nhóm client dự phòng.\n"
            "Nếu vẫn lỗi: cập nhật yt-dlp (`pip install -U \"yt-dlp[default]\"` — bản cũ hơn "
            "~1 tháng thường là nguyên nhân), upload `cookies.txt` còn hiệu lực, hoặc đổi IP."
        )

    return None

def _default_http_headers() -> Dict[str, str]:
    """Base HTTP headers for yt-dlp — deliberately WITHOUT a pinned User-Agent.

    yt-dlp gives each YouTube client the UA that client is supposed to send, from
    INNERTUBE_CLIENTS[client]['INNERTUBE_CONTEXT']['client']['userAgent']. For the clients
    that define none -- 'web' among them -- generate_api_headers() emits User-Agent=None
    and filter_dict() drops the key, so the request falls through to whatever sits in
    http_headers. Pinning a UA there can therefore only replace a correct value with a
    wrong one.

    The old default pinned Chrome/120 (December 2023) while the extractor announced
    clientVersion 2.2026xxxx -- a pairing no real browser produces and a cheap bot signal
    -- and it also masked web_safari's whole reason to exist (its Safari UA). Leaving the
    key unset lets yt-dlp use its own current std_headers UA.

    Set YTDLP_USER_AGENT only to match the exact browser cookies.txt was exported from.
    """
    headers = {"Accept-Language": os.getenv("YTDLP_ACCEPT_LANGUAGE", "en-US,en;q=0.9,vi;q=0.8")}
    ua = os.getenv("YTDLP_USER_AGENT", "").strip()
    if ua:
        headers["User-Agent"] = ua
    return headers


# YouTube client ladders. 'default' asks yt-dlp to pick, which is what we want as the first
# choice because its own selection is the only one that reacts to the account: see
# YoutubeIE._get_requested_clients -> (yt-dlp 2026.08.19)
#   _DEFAULT_PREMIUM_CLIENTS = ('web_creator', 'tv_downgraded', 'web')  # Premium cookies
#   _DEFAULT_AUTHED_CLIENTS  = ('web_embedded', 'tv_downgraded', 'web') # normal cookies
#   _DEFAULT_CLIENTS         = ('visionos', 'web')                      # anonymous
#   _DEFAULT_JSLESS_CLIENTS  = ('visionos',)                            # no JS runtime found
# Hardcoding a list, as this bot used to, throws that adaptation away -- including the
# Premium path, which is the only way to reach the 256 kbps Opus format.
#
# These tuples move between yt-dlp releases (the whole set above changed between 2026.03 and
# 2026.08, and 'visionos' did not exist before), which is the other reason to prefer
# 'default': it tracks upstream instead of pinning a snapshot that silently rots.
#
# Every AUTHED fallback entry has SUPPORTS_COOKIES=True. That is not cosmetic: when yt-dlp is
# authenticated it REMOVES each requested client without it ("Skipping client X since it
# does not support cookies"), so a cookie-less client in a cookie run is dead weight, and a
# ladder made only of them raises "No player clients have been requested".
# Cookie-capable as of 2026.08.19: mweb, tv, tv_downgraded, web, web_creator, web_embedded,
# web_music, web_safari.
YT_CLIENTS_AUTHED_PRIMARY = ["default"]
# web_embedded bị bỏ khỏi ladder: nó luôn phát URL c=WEB_EMBEDDED_PLAYER cần GVS PO Token
# -> 403 trên mọi itag (kể cả 18). tv/tv_downgraded là 2 client authed không cần PO Token.
YT_CLIENTS_AUTHED_FALLBACK = ["tv", "tv_downgraded", "web_safari", "mweb", "web"]
# Ladder cuối cùng khi mọi URL đều 403: client không cookie, không cần PO Token.
YT_CLIENTS_403_RESCUE = ["android_vr", "ios", "tv_simply", "android"]
# Anonymous: no cookies to lose, so PO-Token-free clients come first. 'visionos' leads because
# it is what actually serves audio-only Opus (itag 251) without a token on current yt-dlp.
YT_CLIENTS_ANON_PRIMARY = ["default"]
YT_CLIENTS_ANON_FALLBACK = ["visionos", "tv", "android_vr", "ios", "android", "tv_simply"]


YTDLP_BASE_OPTS = {
    # Audio-only, highest bitrate available. The previous comment here claimed it preferred
    # opus, but "bestaudio/best" expresses no codec preference at all -- format_sort is what
    # actually does that, and it was missing.
    "format": os.getenv("YTDLP_FORMAT", "bestaudio/best"),
    # Codec preference, applied in order. Opus is what we genuinely want:
    #   - it is YouTube's own native audio codec, so no transcode has happened upstream;
    #   - it is 48 kHz, matching both BASE_AUDIO_CHAIN and Discord's output, so the resampler
    #     is a pass-through instead of a real conversion;
    #   - Discord re-encodes to Opus anyway, and opus->opus avoids stacking a second lossy
    #     generation on top of an AAC intermediate;
    #   - the disk cache remuxes with `-c:a copy`, so it stores the original bits for free.
    # `abr` first still picks the highest bitrate; acodec only breaks ties between formats of
    # equal bitrate. Override with YTDLP_FORMAT_SORT if a site behaves badly.
    "format_sort": [
        s.strip() for s in os.getenv("YTDLP_FORMAT_SORT", "abr,acodec:opus,asr,size").split(",")
        if s.strip()
    ],
    "noplaylist": True,
    # Keep retries conservative to avoid hammering YouTube on HTTP 429.
    "retries": _env_int("YTDLP_RETRIES", 2),
    "extractor_retries": _env_int("YTDLP_EXTRACTOR_RETRIES", 2),
    "fragment_retries": _env_int("YTDLP_FRAGMENT_RETRIES", 2),
    "concurrent_fragment_downloads": 1,
    "socket_timeout": _env_int("YTDLP_SOCKET_TIMEOUT", 10),
    "quiet": True,
    "no_warnings": True,
    # MUST stay False: with ignoreerrors=True yt-dlp returns None instead of raising, which
    # destroys the real error text that _ytdlp_user_hint_from_error() needs to map to a hint.
    # Call sites that genuinely want partial results opt in locally.
    "ignoreerrors": False,
    "default_search": "ytsearch",
    "source_address": "0.0.0.0",

    # Some hosts are stricter; a realistic lang header often reduces friction. See
    # _default_http_headers() for why User-Agent is intentionally absent by default.
    "http_headers": _default_http_headers(),

    # Client choice is decided per attempt in ytdlp_options(); see the ladders above.
    # Kept here only so the key exists for callers that inspect the base dict.
    "extractor_args": {
        "youtube": {
            "player_client": list(YT_CLIENTS_AUTHED_PRIMARY),
        }
    },

    # External JS challenge solving for YouTube.
    # If these components are missing, ensure_youtube_stack() will warn and try to self-heal.
    "remote_components": ["ejs:github"],
    # NOTE: deliberately NOT setting "js_runtimes" here. yt-dlp does
    #   params.get('js_runtimes', {'deno': {}})
    # so an explicit {} would SUPPRESS its own deno default and disable JS challenge
    # solving entirely. ytdlp_options() injects a runtime map only when one is found.
}


def ytdlp_options(
    *,
    clients: Optional[List[str]] = None,
    use_cookies: bool = True,
    writable_cookies: bool = True,
    prepare_runtime: bool = True,
    wait_for_cookie_snapshot: bool = True,
) -> Tuple[dict, Any]:
    """Build yt-dlp options and a cleanup callback.

    Key goals:
    - Never hand yt-dlp the user's original cookies.txt; give it the runtime jar instead.
    - Let yt-dlp keep that jar current, because YouTube rotates the session cookies.
    - Pick a client ladder that is legal for the auth state we are actually in.

    IMPORTANT: the returned cleanup releases the cookie-jar lock. Call it only AFTER the
    `with yt_dlp.YoutubeDL(opts)` block has exited, so yt-dlp's save-on-close completes
    while we still hold the jar.
    """
    # Flat metadata search does not solve player challenges or need a JS runtime.
    if prepare_runtime:
        try:
            ensure_youtube_stack()
        except Exception:
            pass

    # Deep copy: dict() alone is a SHALLOW copy, so the nested "extractor_args" /
    # "http_headers" dicts would be shared with the module-level base. The per-attempt
    # player_client ladder below would then mutate YTDLP_BASE_OPTS itself and leak into
    # every later call (searches, autocomplete, cache downloads).
    opts = copy.deepcopy(YTDLP_BASE_OPTS)

    # Optional: force IPv4 (common fix for some hosts).
    # NOTE: "force_ipv4" is not a yt-dlp option; source_address is the real mechanism
    # and is already set unconditionally in YTDLP_BASE_OPTS.
    if os.getenv("YTDLP_FORCE_IPV4", "").strip() in ("1", "true", "yes"):
        opts["source_address"] = "0.0.0.0"

    class _YTDLPLogger:
        def debug(self, msg):
            if os.getenv("YTDLP_DEBUG", "").strip() in ("1", "true", "yes"):
                log.debug("[yt-dlp] %s", msg)
        def warning(self, msg):
            log.warning("[yt-dlp] %s", msg)
        def error(self, msg):
            log.error("[yt-dlp] %s", msg)

    opts["logger"] = _YTDLPLogger()

    cookie_path, cleanup = (None, (lambda: None))
    if use_cookies:
        cookie_path, cleanup = acquire_runtime_cookiejar(
            writable=writable_cookies, wait_for_snapshot=wait_for_cookie_snapshot,
        )
        if cookie_path and os.path.exists(cookie_path):
            opts["cookiefile"] = cookie_path
            # If cookies exist but yt-dlp can't read them, we WANT the warning. This is also
            # how "The provided YouTube account cookies are no longer valid" reaches the log.
            opts["no_warnings"] = False
            log.debug("yt-dlp cookiefile: %s (writable=%s, size=%d bytes)",
                      cookie_path, writable_cookies, os.path.getsize(cookie_path))
        else:
            cookie_path = None


    # Configure JS runtimes for yt-dlp.
    # yt-dlp expects a dict: {runtime: {config}} (NOT a list). We keep config empty and rely
    # on PATH; ensure_deno() prepends ./data/bin when auto-downloaded.
    # IMPORTANT: only set the key when we actually found a runtime, or when the user asked to
    # disable it. Setting {} unconditionally would suppress yt-dlp's own {'deno': {}} default.
    env_js = os.getenv("YTDLP_JS_RUNTIMES", "").strip().lower()
    if env_js in ("none", "0", "false", "off"):
        # Explicit opt-out: an empty dict is exactly how you tell yt-dlp "no runtimes".
        opts["js_runtimes"] = {}
    else:
        jsr: Dict[str, dict] = {}
        if shutil.which("deno"):
            jsr["deno"] = {}
        if shutil.which("node") or shutil.which("nodejs"):
            jsr["node"] = {}

        # If user provided a list, restrict to it (e.g., "deno,node")
        if env_js:
            wanted = [x.strip() for x in env_js.split(",") if x.strip()]
            if wanted:
                jsr = {k: v for k, v in jsr.items() if k in wanted}

        if jsr:
            opts["js_runtimes"] = jsr
        # else: leave the key absent so yt-dlp falls back to its own deno default.

    # Choose the YouTube client ladder. Defaults to 'default', i.e. we ask yt-dlp to decide,
    # because only its own choice adapts to the account: Premium cookies select
    # ('tv_downgraded', 'web_creator', 'web'), which is the only route to the 256 kbps Opus
    # format, and normal cookies select ('tv_downgraded', 'web', 'web_safari').
    if clients:
        yt_clients = list(clients)
    elif cookie_path:
        yt_clients = list(YT_CLIENTS_AUTHED_PRIMARY)
    else:
        yt_clients = list(YT_CLIENTS_ANON_PRIMARY)

    # Allow users to override YouTube client choice via env var:
    #   YTDLP_YT_CLIENTS="tv,web_safari,web"
    env_clients = os.getenv("YTDLP_YT_CLIENTS", "").strip()
    if env_clients:
        try:
            arr = [c.strip() for c in env_clients.split(",") if c.strip()]
            if arr:
                yt_clients = arr
        except Exception:
            pass

    # Safe because opts is a deep copy — this no longer mutates YTDLP_BASE_OPTS.
    yt_args = opts.setdefault("extractor_args", {}).setdefault("youtube", {})
    yt_args["player_client"] = list(yt_clients)

    # Keep formats whose GVS PO Token is missing instead of dropping them.
    #
    # Without this, a non-Premium account on the web/web_safari clients loses every
    # audio-only stream: WEB_PO_TOKEN_POLICIES marks GVS tokens required=True for HTTPS and
    # DASH, and _extract_formats skips a format when the token is absent -- except itag 18,
    # which is explicitly exempted (`stream_id[0] not in ['18']`). Itag 18 is the 44.1 kHz
    # muxed AAC stream, so "no PO token" silently degrades to the worst format YouTube
    # offers, which is exactly the symptom this bot has been showing.
    #
    # Keeping them is safe here because ytdlp_get_stream_url() probes the URL it picked and
    # falls back to the next candidate on 403 -- the failure these formats are skipped for.
    if os.getenv("YTDLP_ALLOW_MISSING_POT", "1").strip().lower() not in ("0", "false", "no"):
        fmt_args = yt_args.setdefault("formats", [])
        if "missing_pot" not in fmt_args:
            fmt_args.append("missing_pot")

    # Optional PO Token (GVS) for clients that require it (web/mweb).
    # Example: export from browser tools then set:
    #   YTDLP_PO_TOKEN="web.gvs+<TOKEN>"
    # yt-dlp does list(value) on this arg, so a bare string would be iterated CHARACTER BY
    # CHARACTER and silently discarded. It must be a list of "<client>.<context>+<token>".
    # A static token expires within hours; bgutil-ytdlp-pot-provider mints them on demand
    # and is the only maintainable answer for a long-running bot on a non-Premium account.
    po_token = os.getenv("YTDLP_PO_TOKEN", "").strip()
    if po_token:
        try:
            tokens = [t.strip() for t in po_token.split(",") if t.strip()]
            if tokens:
                yt_args["po_token"] = tokens
        except Exception:
            pass

    return opts, cleanup

# -------------------------
# In-memory TTL cache + yt-dlp backoff helpers
# -------------------------
# NOTE: This cache is intentionally short-lived (stream URLs can expire).
# It exists to reduce duplicate yt-dlp calls when users spam skip/seek.
from typing import Callable, Awaitable
import random

# Cache maps key -> (expires_at_epoch, value)
_ytdlp_stream_cache: Dict[str, Tuple[float, Any]] = {}
_ytdlp_stream_locks: Dict[str, asyncio.Lock] = {}

# Tuning via environment variables (safe defaults)
YTDLP_STREAM_CACHE_TTL = _env_int("YTDLP_STREAM_CACHE_TTL", 45)  # seconds
YTDLP_CONCURRENCY = _env_int("YTDLP_CONCURRENCY", 1)  # yt-dlp extraction concurrency (avoid 429; increase carefully)
# Pool size for yt-dlp extraction threads.
#
# The old default was `max(4, cpu*2)`, whose floor of 4 ignored the CPU count entirely -- a
# single-vCore VPS got the same four workers as a 16-core box. That floor is expensive here:
# one extraction measured **1375 ms of CPU** (JS challenge solving, signature/nsig, JSON
# parsing), so four of them on one vCore is ~5.5 s of demand while the discord.py AudioPlayer
# thread needs a 20 ms slice every 20 ms. When that thread misses its slice the listener hears
# a gap, and -- before the frame-based clock in estimate_position_ms() -- the lyrics drifted
# permanently ahead by however long the stall lasted.
#
# `cpu * 2` with a floor of 2 keeps the concurrency that autocomplete needs (it is I/O-bound
# for most of its wall time) without letting the CPU-bound part outnumber the cores.
YTDLP_WORKERS = _env_int("YTDLP_WORKERS", min(32, max(2, (os.cpu_count() or 2) * 2)))
_YTDLP_EXECUTOR = ThreadPoolExecutor(max_workers=YTDLP_WORKERS)
YTDLP_429_TRIES = _env_int("YTDLP_429_TRIES", 4)
YTDLP_429_BASE_DELAY = _env_float("YTDLP_429_BASE_DELAY", 2.0)
YTDLP_429_MAX_DELAY = _env_float("YTDLP_429_MAX_DELAY", 60.0)

# Global cooldown to avoid hammering YouTube when rate-limited
_ytdlp_global_cooldown_until: float = 0.0

# -------------------------
# yt-dlp circuit breaker (B1)
# -------------------------
# The 429 backoff above reacts to one call at a time. It cannot see the shape that actually
# matters: *every* extraction failing, over and over, because YouTube has decided to refuse this
# IP or the cookie jar just died. In that state each new /play spends a minute of backoff and
# then fails anyway, and the retries are what escalate a soft throttle into a hard block.
#
# The breaker watches consecutive infrastructure failures (per-video refusals are excluded) and,
# past a threshold, stops calling YouTube at all for a cooldown. Repeated trips lengthen the
# cooldown; one success clears the count. The bot recovers by itself -- the whole point is that
# the owner never has to restart it.
YTDLP_BREAKER_THRESHOLD = _env_int("YTDLP_BREAKER_THRESHOLD", 5)
YTDLP_BREAKER_COOLDOWN = _env_float("YTDLP_BREAKER_COOLDOWN", 60.0)
YTDLP_BREAKER_MAX_COOLDOWN = _env_float("YTDLP_BREAKER_MAX_COOLDOWN", 600.0)
# A failure older than this does not count towards "consecutive", and a success this long after
# the last trip forgets the escalation. Without decay a bot up for weeks would eventually sit on
# the maximum cooldown because of unrelated failures hours apart.
YTDLP_BREAKER_DECAY = _env_float("YTDLP_BREAKER_DECAY", 300.0)


class YtdlpCircuitBreaker:
    """Consecutive-failure breaker in front of every yt-dlp extraction.

    Deliberately global rather than per-guild: the failure it protects against (YouTube
    refusing this IP, or an invalid cookie jar) is a property of the process, not of a guild.
    """

    def __init__(self) -> None:
        self.consecutive = 0
        self.trips = 0
        self.open_until = 0.0          # time.monotonic() deadline
        self.last_failure_at = 0.0     # time.monotonic()
        self.last_trip_at = 0.0        # time.monotonic()
        self.last_error: str = ""

    # ---- queries ----
    def retry_after(self) -> float:
        """Seconds until extraction is allowed again. 0.0 when the breaker is closed."""
        return max(0.0, self.open_until - time.monotonic())

    def is_open(self) -> bool:
        return self.retry_after() > 0.0

    def check(self) -> None:
        """Raise instead of calling YouTube while the breaker is open."""
        remaining = self.retry_after()
        if remaining > 0.0:
            raise YtdlpCircuitOpenError(remaining, max(self.consecutive, YTDLP_BREAKER_THRESHOLD))

    def status(self) -> dict:
        return {
            "open": self.is_open(),
            "retry_after": round(self.retry_after(), 1),
            "consecutive": self.consecutive,
            "trips": self.trips,
            "last_error": self.last_error[:200],
        }

    # ---- transitions ----
    def record_success(self) -> None:
        self.consecutive = 0
        if self.trips and (time.monotonic() - self.last_trip_at) > YTDLP_BREAKER_DECAY:
            self.trips = 0

    def record_failure(self, err_text: str) -> None:
        """Count one extraction failure. Per-video refusals are not the breaker's business."""
        global _ytdlp_global_cooldown_until

        text = str(err_text or "")
        if _ytdlp_error_is_per_video(text):
            return

        now = time.monotonic()
        if self.last_failure_at and (now - self.last_failure_at) > YTDLP_BREAKER_DECAY:
            self.consecutive = 0
        self.last_failure_at = now
        self.last_error = text
        self.consecutive += 1
        metrics.bump("extraction_errors")

        if self.consecutive < max(1, YTDLP_BREAKER_THRESHOLD):
            return

        cooldown = min(
            YTDLP_BREAKER_MAX_COOLDOWN,
            YTDLP_BREAKER_COOLDOWN * (2 ** min(self.trips, 4)),
        )
        self.open_until = now + cooldown
        self.last_trip_at = now
        self.trips += 1
        metrics.bump("breaker_trips")
        # Reuse the existing global cooldown so search/autocomplete backs off too -- that is the
        # highest-volume caller and it has its own entry point (_run_ytdlp_search).
        _ytdlp_global_cooldown_until = max(_ytdlp_global_cooldown_until, time.time() + cooldown)
        log.error(
            "yt-dlp circuit breaker OPEN for %.0fs after %d consecutive failures "
            "(trip #%d). Last error: %s",
            cooldown, self.consecutive, self.trips, text[:300],
        )
        self.consecutive = 0

    def record_exception(self, exc: BaseException) -> None:
        """record_failure() for an exception, ignoring cancellation and its own open state."""
        if isinstance(exc, (asyncio.CancelledError, YtdlpCircuitOpenError)):
            return
        self.record_failure(getattr(exc, "raw_error", None) or str(exc))


ytdlp_breaker = YtdlpCircuitBreaker()


# Global semaphore to limit concurrent extraction
_YTDLP_SEM = asyncio.Semaphore(max(1, YTDLP_CONCURRENCY))

# Keep metadata search responsive while playback extraction occupies its own workers.
YTDLP_SEARCH_CONCURRENCY = max(1, _env_int("YTDLP_SEARCH_CONCURRENCY", _env_int("YTDLP_AUTOCOMPLETE_CONCURRENCY", 2)))
_YTDLP_SEARCH_SEM = asyncio.Semaphore(YTDLP_SEARCH_CONCURRENCY)
_YTDLP_SEARCH_EXECUTOR = ThreadPoolExecutor(max_workers=YTDLP_SEARCH_CONCURRENCY, thread_name_prefix="yt-search")


async def _run_ytdlp_search(blocking_fn):
    """Reserve a worker until the live lookup finishes, even if Discord stops waiting."""
    # Respect global cooldown triggered by 429 backoff (avoid hammering when rate-limited)
    if time.time() < _ytdlp_global_cooldown_until and os.getenv("YTDLP_SEARCH_IGNORE_COOLDOWN", "").strip().lower() not in ("1", "true", "yes"):
        raise RuntimeError("yt-dlp cooldown active")

    loop = asyncio.get_running_loop()
    slots = _YTDLP_SEARCH_SEM
    await slots.acquire()
    try:
        future = loop.run_in_executor(_YTDLP_SEARCH_EXECUTOR, blocking_fn)
    except BaseException:
        slots.release()
        raise

    def release_slot(completed):
        slots.release()
        if not completed.cancelled():
            completed.exception()

    future.add_done_callback(release_slot)
    return await asyncio.shield(future)


async def _run_ytdlp(blocking_fn):
    """Run a blocking yt-dlp operation safely in the shared executor.

    yt-dlp runs in threads and cannot be truly cancelled once started. Discord autocomplete
    may time out (<3s) and cancel our coroutine; if we released the semaphore immediately
    we'd accidentally allow *many* yt-dlp threads to pile up -> HTTP 429 / lag.

    This helper keeps the semaphore slot reserved until the underlying thread finishes,
    even if the awaiting task is cancelled.
    """
    loop = asyncio.get_running_loop()
    await _YTDLP_SEM.acquire()
    fut = loop.run_in_executor(_YTDLP_EXECUTOR, blocking_fn)
    released = False
    try:
        return await fut
    except asyncio.CancelledError:
        async def _release_when_done():
            try:
                await asyncio.shield(fut)
            except Exception:
                pass
            finally:
                _YTDLP_SEM.release()
        asyncio.create_task(_release_when_done())
        released = True
        raise
    finally:
        if not released:
            _YTDLP_SEM.release()



def _cache_get(cache: Dict[str, Tuple[float, Any]], key: str) -> Optional[Any]:
    """Get a cached value if not expired."""
    try:
        exp, val = cache.get(key, (0.0, None))
    except Exception:
        return None
    if not exp:
        return val
    if exp > time.time():
        return val
    # expired
    cache.pop(key, None)
    return None


def _cache_set(cache: Dict[str, Tuple[float, Any]], key: str, value: Any, *, ttl: float) -> None:
    """Set cache value with TTL seconds."""
    try:
        exp = time.time() + float(ttl) if ttl and ttl > 0 else 0.0
        cache[key] = (exp, value)
    except Exception:
        return


async def _ytdlp_with_backoff(fn: Callable[[], Awaitable[Any]], *, tries: int, base_delay: float) -> Any:
    """Retry wrapper for yt-dlp calls when encountering HTTP 429 / Too Many Requests."""
    global _ytdlp_global_cooldown_until

    last_exc: Optional[BaseException] = None
    tries = max(1, int(tries))
    base_delay = max(0.5, float(base_delay))

    for attempt in range(1, tries + 1):
        # Respect global cooldown if set
        now = time.time()
        if _ytdlp_global_cooldown_until and now < _ytdlp_global_cooldown_until:
            await asyncio.sleep(max(0.0, _ytdlp_global_cooldown_until - now))

        try:
            return await fn()
        except asyncio.CancelledError:
            raise
        except Exception as e:
            last_exc = e
            msg = str(e).lower()
            is_429 = (
                ("http error 429" in msg)
                or ("too many requests" in msg)
                or ("status code: 429" in msg)
                or ("status code 429" in msg)
                # When we re-raise a friendly YtdlpExtractionError, it may not contain the raw HTTP string.
                or ("429" in msg and ("rate" in msg or "limit" in msg))
            )
            if not is_429:
                raise

            # Exponential backoff + jitter
            delay = min(YTDLP_429_MAX_DELAY, base_delay * (2 ** (attempt - 1)))
            delay = delay * random.uniform(0.7, 1.3)
            _ytdlp_global_cooldown_until = time.time() + delay

            log.warning(
                "[yt-dlp] HTTP 429 (Too Many Requests). Backing off %.1fs (attempt %d/%d)",
                delay,
                attempt,
                tries,
            )
            await asyncio.sleep(delay)

    # Exhausted retries
    if last_exc:
        raise last_exc
    raise RuntimeError("yt-dlp backoff failed unexpectedly")




def _normalize_url(url: str) -> str:
    return url.strip().strip("<>").strip()


def _is_probably_url(s: str) -> bool:
    return s.startswith(("http://", "https://"))


async def ytdlp_extract(query: str, *, limit: int = 1, allow_playlist: bool = True) -> dict:
    """Extract using yt-dlp.

    - If query is not URL => ytsearch{limit}:query
    - If it's URL and playlist => may return playlist entries
    """
    ytdlp_breaker.check()  # B1: fail fast instead of adding to a pile-up YouTube is refusing
    loop = asyncio.get_running_loop()
    q = _normalize_url(query)
    if not _is_probably_url(q):
        q = f"ytsearch{limit}:{q}"

    def _blocking() -> dict:
        opts, cleanup = ytdlp_options()
        try:
            opts = dict(opts)
            # Only allow playlist extraction when the URL looks like a playlist.
            if allow_playlist and _is_probably_url(q) and re.search(r"(?:[?&]list=|/playlist|/sets/|soundcloud\.com/.+/sets/)", q, re.IGNORECASE):
                opts["noplaylist"] = False
                # Playlist listing is the one case where partial results beat failing hard:
                # a single deleted/private entry should not kill the whole playlist.
                opts["ignoreerrors"] = True
            else:
                opts["noplaylist"] = True
                # Single item: keep ignoreerrors False so the real error reaches the hint mapper.

            with yt_dlp.YoutubeDL(opts) as ydl:
                try:
                    info = ydl.extract_info(q, download=False)
                except Exception as e:
                    # Fallback: if YouTube blocks anti-bot for keyword searches, try SoundCloud search.
                    msg = str(e)
                    if (not _is_probably_url(query)) and _ytdlp_user_hint_from_error(msg):
                        sc_q = f"scsearch{limit}:{query}"
                        info = ydl.extract_info(sc_q, download=False)
                    else:
                        raise
                if not info:
                    raise YtdlpExtractionError("yt-dlp returned no info")
                return info
        except Exception as e:
            msg = str(e)
            hint = _ytdlp_user_hint_from_error(msg)
            if hint:
                raise YtdlpExtractionError(hint, raw=msg) from e
            raise
        finally:
            cleanup()

    try:
        info = await _run_ytdlp(_blocking)
    except asyncio.CancelledError:
        raise
    except YtdlpExtractionError as e:
        ytdlp_breaker.record_exception(e)
        raise
    except Exception as e:
        ytdlp_breaker.record_exception(e)
        raise YtdlpExtractionError(str(e)) from e
    ytdlp_breaker.record_success()

    if not allow_playlist and isinstance(info, dict) and info.get("entries"):
        for e in info["entries"]:
            if e:
                return e
        raise YtdlpExtractionError("Playlist had no valid entries")

    return info



# yt-dlp's short_client_name() markers, as they appear in format_note. They are only added
# when the extractor runs verbose or with all_formats, so this is a best-effort read: absent
# does not mean "no client", it means yt-dlp did not label it.
_YT_CLIENT_MARKERS = {
    "TV": "tv", "TVD": "tv_downgraded", "TVS": "tv_simply", "WEB": "web", "WEBS": "web_safari",
    "WEBC": "web_creator", "WEBE": "web_embedded", "WEBM": "web_music", "MWEB": "mweb",
    "ANDR": "android", "ANDRV": "android_vr", "IOS": "ios", "VISI": "visionos",
}


def _format_client_hint(fmt: dict) -> Optional[str]:
    note = (fmt.get("format_note") or "").upper()
    if not note:
        return None
    for token in re.split(r"[\s,()\[\]/]+", note):
        if token in _YT_CLIENT_MARKERS:
            return _YT_CLIENT_MARKERS[token]
    return None


def _format_is_missing_pot(fmt: dict) -> bool:
    """True when yt-dlp flagged this format as lacking its GVS PO Token.

    yt-dlp marks them in format_note ('MISSING POT') rather than dropping them once
    extractor_args youtube:formats=missing_pot is set. Such a URL may answer 403, so we rank
    it below a clean one and probe before use — but it is still preferable to itag 18,
    because it is the audio-only Opus stream and itag 18 is 44.1 kHz muxed AAC.
    """
    return "MISSING POT" in (fmt.get("format_note") or "").upper()


# Last audio format the extractor actually settled on, so /cookies can report the real, current
# quality instead of what the config asks for. Those two diverge constantly: YouTube silently
# downgrades an unauthenticated session to itag 18, and nothing else in the bot surfaces it.
_LAST_AUDIO_SELECTION: Dict[str, Any] = {}


# YouTube's Premium-only audio itags. Their presence in a format list is the only signal the
# bot can see for "this account is a Premium subscriber": yt-dlp knows it internally (it swaps
# in _DEFAULT_PREMIUM_CLIENTS) but only records the flag on the raw streamingData, not on the
# formats it yields. This is what answers "why am I not getting 256 kbps Opus" -- itag 774 is
# Premium-gated, so a free account's ceiling is itag 251 at ~128-160 kbps.
_YT_PREMIUM_AUDIO_ITAGS = {"774"}


def _remember_audio_selection(fmt: dict, client_name: str, formats: Optional[List[dict]] = None) -> None:
    try:
        premium_seen = None
        if formats is not None:
            premium_seen = any(
                str(f.get("format_id")) in _YT_PREMIUM_AUDIO_ITAGS for f in formats
            )
        _LAST_AUDIO_SELECTION.clear()
        _LAST_AUDIO_SELECTION.update({
            "format_id": fmt.get("format_id"),
            "acodec": fmt.get("acodec"),
            "abr": fmt.get("abr"),
            "asr": fmt.get("asr"),
            "audio_only": fmt.get("vcodec") == "none",
            "missing_pot": _format_is_missing_pot(fmt),
            "client": client_name,
            "premium_audio_offered": premium_seen,
            "at": time.time(),
        })
    except Exception:
        pass


def _probe_stream_url(url: str, headers: Optional[Dict[str, str]] = None,
                      timeout: float = 6.0) -> Optional[int]:
    """Ask for the first byte of a stream URL. Returns the HTTP status, or None on error.

    A one-byte ranged GET is enough to learn whether YouTube will actually serve this URL to
    us. It matters because the failures we are guarding against are silent downstream:
    ffmpeg handed a 403 URL produces an empty PCM stream, so the track "plays" as silence
    and there is nothing in the log to explain it.
    """
    try:
        req = urllib.request.Request(url, method="GET")
        for k, v in (headers or {}).items():
            if k.lower() == "range":
                continue
            req.add_header(k, v)
        req.add_header("Range", "bytes=0-0")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return int(getattr(resp, "status", 0) or resp.getcode() or 0)
    except urllib.error.HTTPError as e:
        return int(e.code)
    except Exception:
        # Network hiccup / DNS / timeout tells us nothing about the URL's validity.
        return None


async def _cached_stream_usable(stream_url: str, info: dict) -> bool:
    parsed = urlsplit(stream_url)
    host = (parsed.hostname or "").lower()
    if host != "googlevideo.com" and not host.endswith(".googlevideo.com"):
        return True
    expiry = parse_qs(parsed.query).get("expire")
    if expiry:
        try:
            if int(expiry[0]) <= time.time() + 10:
                return False
        except ValueError:
            return False
    if not _env_bool("YTDLP_PROBE_STREAM", True):
        return True
    status = await asyncio.to_thread(
        _probe_stream_url, stream_url, info.get("http_headers"), _env_float("YTDLP_PROBE_TIMEOUT", 6.0)
    )
    return status not in (401, 403, 404, 410)


async def ytdlp_get_stream_url(webpage_url: str) -> Tuple[str, dict]:
    """Always re-extract a fresh direct stream URL (YouTube signed URLs expire).

    Returns (direct_audio_url, full_info).

    Strategy:
    - Let yt-dlp choose the client ladder ('default'), because only its choice adapts to the
      account: Premium cookies get ('tv_downgraded', 'web_creator', 'web') and with it the
      256 kbps Opus format; normal cookies get ('tv_downgraded', 'web', 'web_safari').
    - Hand yt-dlp the persistent runtime cookie jar so YouTube's rotated session cookies are
      kept instead of thrown away after every call.
    - On SABR / attestation refusal, retry with an explicit ladder the first pass did not
      try, chosen to match whether cookies are in play.
    - Verify the chosen URL with a one-byte ranged GET and fall back to the next candidate on
      403, so a PO-Token-less format degrades instead of playing silence.
    - Protect against 429 storms with global semaphore + exponential backoff.
    """
    loop = asyncio.get_running_loop()
    url = _normalize_url(webpage_url)

    # Stream URLs are short-lived but caching them briefly can save repeated extraction when users spam
    # skip/seek/queue. We also dedupe concurrent extraction per-URL using a lock.
    cache_key = f"stream:{url}"
    lock = _ytdlp_stream_locks.setdefault(cache_key, asyncio.Lock())

    async with lock:
        cached = _cache_get(_ytdlp_stream_cache, cache_key)
        if cached is not None:
            if await _cached_stream_usable(*cached):
                return cached
            _ytdlp_stream_cache.pop(cache_key, None)
            log.info("Refreshing expired or rejected Google Video stream URL")
        # Checked after the cache read on purpose: a URL we already resolved costs YouTube
        # nothing, so an open breaker must not block a replay of a cached stream.
        ytdlp_breaker.check()

        def _attempt(*, clients: Optional[List[str]], use_cookies: bool) -> Tuple[str, dict]:
            opts, cleanup = ytdlp_options(clients=clients, use_cookies=use_cookies)
            requested_clients = list(
                (opts.get("extractor_args") or {}).get("youtube", {}).get("player_client") or ["default"]
            )
            try:
                with yt_dlp.YoutubeDL(opts) as ydl:
                    info = ydl.extract_info(url, download=False)

                # Handle playlists (pick first entry)
                if isinstance(info, dict) and info.get("_type") == "playlist":
                    first = next((e for e in (info.get("entries") or []) if e), None)
                    if first is None:
                        # ytsearch1:<query> không có kết quả -> báo rõ, KHÔNG để rơi vào
                        # "did not return formats" rồi đổi client 3 lần vô ích.
                        raise YtdlpExtractionError(
                            f"Không tìm thấy kết quả YouTube cho: {url.split(':', 1)[-1][:80]}"
                        )
                    info = first

                formats = info.get("formats") if isinstance(info, dict) else None
                if not formats:
                    raise RuntimeError("yt-dlp did not return formats")

                # Pick the best audio-bearing format that has a direct URL.
                # Order: audio-only > has its PO token > bitrate > codec > total bitrate.
                # The codec term prefers Opus over AAC because it is YouTube's native audio
                # codec (no upstream transcode), it is 48 kHz so BASE_AUDIO_CHAIN's resampler
                # becomes a pass-through, and Discord re-encodes to Opus anyway, so opus->opus
                # avoids stacking a second lossy generation.
                _ACODEC_RANK = ("opus", "vorbis", "mp4a", "aac", "mp3")

                def _codec_rank(fmt: dict) -> int:
                    ac = (fmt.get("acodec") or "").lower()
                    for i, name in enumerate(_ACODEC_RANK):
                        if name in ac:
                            return len(_ACODEC_RANK) - i
                    return 0

                # YouTube's audio ladder has distinct rungs (~48, ~64, ~128-140, ~160, ~256
                # kbps), and the codecs inside one rung are within a few kbps of each other:
                # itag 140 is AAC at 129.5 and itag 251 is Opus at 128.9. Comparing raw abr
                # therefore lets a 0.5 kbps rounding artefact decide the codec, which is how
                # this bot ended up on 44.1 kHz AAC while a 48 kHz Opus stream sat right next
                # to it. Bucketing by rung makes bitrate win across rungs and codec win within
                # one -- so 129 kbps AAC still beats 46 kbps Opus.
                def _abr_tier(fmt: dict) -> int:
                    abr = float(fmt.get("abr") or 0)
                    for i, ceiling in enumerate((56.0, 96.0, 150.0, 200.0)):
                        if abr < ceiling:
                            return i
                    return 4

                def _score(fmt: dict) -> Tuple[int, int, int, int, float, float]:
                    # audio-only outranks everything: a muxed format means itag 18 (44.1 kHz
                    # AAC), which is the quality floor. Among audio-only formats a clean one
                    # beats a MISSING-POT one, since the latter may 403.
                    is_audio = 1 if fmt.get("vcodec") == "none" else 0
                    has_pot = 0 if _format_is_missing_pot(fmt) else 1
                    return (
                        is_audio, has_pot, _abr_tier(fmt), _codec_rank(fmt),
                        float(fmt.get("abr") or 0), float(fmt.get("tbr") or 0),
                    )

                candidates: List[dict] = []
                for f in formats:
                    if not f.get("url"):
                        continue
                    # Ignore images/storyboards
                    if (f.get("ext") or "").lower() in {"mhtml", "jpg", "jpeg", "png", "webp"}:
                        continue
                    # Skip video-only formats outright. Without this, a video-only format could
                    # win simply by being the only one with a URL, and `-vn` would then hand
                    # discord.py an empty PCM stream -- playback "works" but is silent, which is
                    # far harder to diagnose than an explicit failure.
                    if (f.get("acodec") or "none") == "none":
                        continue
                    # DRM streams cannot be decoded; picking one is a guaranteed silent track.
                    if f.get("has_drm"):
                        continue
                    candidates.append(f)

                if not candidates:
                    raise RuntimeError("No playable audio format URL found")

                candidates.sort(key=_score, reverse=True)

                probe_enabled = _env_bool("YTDLP_PROBE_STREAM", True)
                probe_timeout = _env_float("YTDLP_PROBE_TIMEOUT", 6.0)
                max_probes = max(1, _env_int("YTDLP_PROBE_MAX", 4))

                best = None
                probed_403 = 0
                for idx, f in enumerate(candidates):
                    if not probe_enabled:
                        best = f
                        break
                    if idx >= max_probes:
                        # Hết ngân sách probe: KHÔNG nhận bừa 1 URL chưa kiểm tra (trước đây
                        # chính chỗ này chọn itag 18 chưa probe rồi ffmpeg 403 và bài bị bỏ qua).
                        break
                    status = _probe_stream_url(f["url"], f.get("http_headers"), probe_timeout)
                    if status == 403:
                        probed_403 += 1
                    if status is None or status in (200, 206, 416):
                        # None = our own network blip, not a verdict on the URL. 416 means the
                        # server rejected the range but the URL itself is live.
                        best = f
                        break
                    log.warning(
                        "Stream URL for format %s (%s %s kbps%s) answered HTTP %s; trying next best.",
                        f.get("format_id"), f.get("acodec"), f.get("abr") or "?",
                        ", MISSING POT" if _format_is_missing_pot(f) else "", status,
                    )

                if best is None:
                    # Mọi URL đã probe đều bị từ chối -> raise để _blocking() thử client khác
                    # (thay vì "using anyway" rồi ffmpeg chết với return code 8).
                    log.error("All probed stream URLs were rejected by YouTube (client=%s, 403=%d/%d); "
                              "retrying with another player client.",
                              ",".join(requested_clients), probed_403, min(len(candidates), max_probes))
                    raise RuntimeError("all probed stream urls answered http 403")

                # Report what quality actually got selected, and which client produced it.
                # This is the single biggest factor in how the bot sounds, and it is invisible
                # otherwise. yt-dlp only tags the winning client in format_note under
                # verbose/all_formats, so fall back to naming the ladder we asked for.
                client_name = _format_client_hint(best) or ("requested:" + ",".join(requested_clients))
                if best.get("vcodec") != "none":
                    log.warning(
                        "No audio-only format available; falling back to muxed %s (%s %s kbps @ %s Hz, client=%s). "
                        "Audio quality is capped by this. It normally means the account is not "
                        "authenticated (so YouTube served only itag 18) or every audio-only "
                        "format needed a GVS PO Token. Check /cookies.",
                        best.get("format_id"), best.get("acodec"), best.get("abr") or "?",
                        best.get("asr") or "?", client_name,
                    )
                else:
                    log.info(
                        "Audio format: %s (%s, %s kbps @ %s Hz, client=%s%s)",
                        best.get("format_id"), best.get("acodec"), best.get("abr") or "?",
                        best.get("asr") or "?", client_name,
                        ", MISSING POT" if _format_is_missing_pot(best) else "",
                    )
                _remember_audio_selection(best, client_name, formats)

                # Hand the winning format's request headers up with the URL. The top-level
                # info dict carries the *extraction* headers, which are not necessarily the
                # ones this format's CDN URL was issued for; ffmpeg needs the latter.
                if isinstance(info, dict) and isinstance(best.get("http_headers"), dict):
                    info["http_headers"] = dict(best["http_headers"])

                # Keep the caption index from this extraction. Free (a dict slice, no network)
                # and it turns /sing's caption fetch into a single small GET instead of a second
                # full extraction -- which on a single-vCore host is 1375 ms of CPU that would
                # otherwise be taken out of the audio thread's budget. See _captions_via_ytdlp.
                _remember_caption_tracks(info.get("id") if isinstance(info, dict) else None, info)

                return best["url"], info

            finally:
                try:
                    if cleanup:
                        cleanup()
                except Exception:
                    pass

        def _blocking() -> Tuple[str, dict]:
            have_cookies = bool((YTDLP_COOKIES_FILE or "").strip()) and (
                bool(_resolve_cookie_path()) or _cookiefile_is_probably_valid(COOKIE_BACKUP_FILE)
            )

            # Attempt 1: let yt-dlp pick the client ladder for the auth state we are in.
            try:
                return _attempt(clients=None, use_cookies=True)
            except Exception as e1:
                msg1 = str(e1)

                # SABR / missing-url / attestation refusal: retry with an explicit ladder the
                # first pass did not try.
                #
                # The old fallback here was ["android", "tv_simply", "ios"] with cookies still
                # on, which could never work: none of those three has SUPPORTS_COOKIES, so an
                # authenticated yt-dlp strips all of them ("Skipping client X since it does not
                # support cookies") and then raises "No player clients have been requested".
                # The ladder has to match the auth state, so pick it from `have_cookies`.
                if any(k in msg1.lower() for k in [
                    "sabr", "missing a url", "only images", "requested format is not available",
                    "page needs to be reloaded", "video unavailable",
                    "no player clients have been requested", "did not return formats",
                    "http 403", "403 forbidden",
                ]):
                    fallback = (YT_CLIENTS_AUTHED_FALLBACK if have_cookies
                                else YT_CLIENTS_ANON_FALLBACK)
                    try:
                        return _attempt(clients=fallback, use_cookies=have_cookies)
                    except Exception as e2:
                        # If cookies are the problem, fall through to cookie-less retry.
                        msg1 = str(e2)
                        e1 = e2

                # Vẫn 403 sau ladder authed -> thử client KHÔNG cookie, không cần PO Token
                # (android_vr/ios). Đây là đường cứu cuối khi cookie/IP bị YouTube soi.
                if "403" in msg1.lower():
                    try:
                        return _attempt(clients=YT_CLIENTS_403_RESCUE, use_cookies=False)
                    except Exception as e2b:
                        msg1 = str(e2b)
                        e1 = e2b

                # Cookies invalid/rotated or anti-bot: retry WITHOUT cookies. This is a last
                # resort -- on a datacenter IP an anonymous request is the case YouTube blocks
                # hardest -- but it is still worth one shot before giving up.
                if any(k in msg1.lower() for k in ["cookies are no longer valid", "rotated", "sign in to confirm", "not a bot", "use --cookies", "cookies-from-browser"]):
                    try:
                        return _attempt(clients=YT_CLIENTS_ANON_FALLBACK, use_cookies=False)
                    except Exception as e3:
                        msg1 = str(e3)
                        e1 = e3

                hint = _ytdlp_user_hint_from_error(msg1)
                if hint:
                    raise YtdlpExtractionError(hint, raw=msg1) from e1
                raise YtdlpExtractionError(msg1) from e1

        async def _run_once() -> Tuple[str, dict]:
            return await _run_ytdlp(_blocking)

        try:
            result = await _ytdlp_with_backoff(_run_once, tries=YTDLP_429_TRIES, base_delay=YTDLP_429_BASE_DELAY)
            if YTDLP_STREAM_CACHE_TTL > 0:
                _cache_set(_ytdlp_stream_cache, cache_key, result, ttl=YTDLP_STREAM_CACHE_TTL)
        except asyncio.CancelledError:
            raise
        except YtdlpExtractionError as e:
            ytdlp_breaker.record_exception(e)
            raise
        except Exception as e:
            ytdlp_breaker.record_exception(e)
            raise YtdlpExtractionError(str(e)) from e
        ytdlp_breaker.record_success()
        return result


async def spotify_to_search_query(url: str) -> Optional[str]:
    """
    Best-effort: Convert Spotify URL into "artist - title" using oEmbed (no token required).
    Works for track/playlist/album pages; for playlist/album it returns a generic title.
    """
    url = _normalize_url(url)
    if "open.spotify.com" not in url:
        return None
    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(SPOTIFY_OEMBED, params={"url": url}, timeout=aiohttp.ClientTimeout(total=10)) as resp:
                if resp.status != 200:
                    return None
                data = await resp.json()
        title = (data.get("title") or "").strip()
        author = (data.get("author_name") or "").strip()
        if title and author:
            return f"{author} - {title}"
        return title or None
    except Exception:
        return None


def cache_put_track(ct: CachedTrack) -> None:
    track_cache_store.data[ct.id] = asdict(ct)
    # small cache control
    if len(track_cache_store.data) > 5000:
        # drop oldest ~10%
        items = list(track_cache_store.data.items())
        items.sort(key=lambda kv: kv[1].get("extracted_at", 0))
        for k, _ in items[: max(1, len(items) // 10)]:
            track_cache_store.data.pop(k, None)
    track_cache_store.save()


def cache_find(query: str) -> Optional[CachedTrack]:
    raw = track_cache_store.data or {}
    q = query.strip().lower()

    # direct id
    if q in raw:
        ct = CachedTrack.from_dict(raw[q])
        return ct if ct.is_fresh() else None

    # title contains
    for _, v in raw.items():
        ct = CachedTrack.from_dict(v)
        if ct.is_fresh() and ct.title and q in ct.title.lower():
            return ct
    return None


# -------------------------
# Fast search helpers (cache + yt-dlp flat search)
# -------------------------
SEARCH_CACHE_TTL = float(os.getenv("SEARCH_CACHE_TTL", "300"))  # seconds
_search_cache: Dict[str, Tuple[float, List[dict]]] = {}

# Recent search keys (for fast prefix autocomplete without scanning whole cache)
_search_cache_keys = deque(maxlen=int(os.getenv("SEARCH_CACHE_KEYS_MAX", "600")))

# Autocomplete tuning (Discord requires < 3s)
AUTOCOMPLETE_TIMEOUT = float(os.getenv("AUTOCOMPLETE_TIMEOUT", "2.4"))      # hard budget for yt-dlp call
AUTOCOMPLETE_DEBOUNCE = float(os.getenv("AUTOCOMPLETE_DEBOUNCE", "0.8"))    # per-user debounce
AUTOCOMPLETE_MIN_CHARS = int(os.getenv("AUTOCOMPLETE_MIN_CHARS", "2"))
AUTOCOMPLETE_NET_MIN_CHARS = int(os.getenv("AUTOCOMPLETE_NET_MIN_CHARS", "3"))

# /play autocomplete: typing debounce (giảm spam yt-dlp mỗi phím gõ nhưng vẫn trả kết quả trong 1 interaction)
PLAY_AUTOCOMPLETE_DEBOUNCE_SEC = float(os.getenv("PLAY_AUTOCOMPLETE_DEBOUNCE_SEC", "0.20"))
# (user_id, guild_id) -> (norm_query, asyncio.Task)
_play_ac_tasks: Dict[Tuple[int, int], Tuple[str, asyncio.Task]] = {}


# (user_id, guild_id) -> last network search monotonic()
_ac_last_net: Dict[Tuple[int, int], float] = {}

_search_locks: Dict[str, asyncio.Lock] = {}


# Vietnamese letters that NFKD does NOT decompose. U+0111/U+0110 are distinct letters in
# Unicode, not "d + stroke", so there is no combining mark for the accent filter to drop --
# "Đường" normalized to "đuong" would never match a user typing "duong".
# Also fold the two Vietnamese quote characters people paste from lyric sites.
_VN_FOLD_MAP = str.maketrans({
    "đ": "d", "Đ": "d",
    "‘": "'", "’": "'", "“": '"', "”": '"',
})


def _norm_text(s: str) -> str:
    """Casefold + strip Vietnamese diacritics, for forgiving search/autocomplete matching.

    Used by cache_search, the search-cache key, and autocomplete, so all three stay
    consistent: whatever normalization happens here applies to both sides of every
    comparison.
    """
    # casefold() rather than lower(): it is the Unicode-correct fold and handles the
    # precomposed/decomposed forms the same way.
    s = (s or "").strip().casefold()
    s = s.translate(_VN_FOLD_MAP)
    # remove Vietnamese accents for more forgiving cache search
    try:
        s = unicodedata.normalize("NFKD", s)
        s = "".join(ch for ch in s if not unicodedata.combining(ch))
    except Exception:
        pass
    s = re.sub(r"\s+", " ", s)
    return s


def cache_search(query: str, *, limit: int = 10) -> List[CachedTrack]:
    """Search local track cache by (accent-insensitive) title contains."""
    raw = track_cache_store.data or {}
    qn = _norm_text(query)
    if not qn:
        return []
    scored: List[Tuple[int, CachedTrack]] = []
    for v in raw.values():
        try:
            ct = CachedTrack.from_dict(v)
            if not ct.is_fresh():
                continue
            title = ct.title or ""
            tn = _norm_text(title)
            if not tn:
                continue
            idx = tn.find(qn)
            if idx == -1:
                continue
            # simple score: startswith > contains, shorter titles slightly higher
            score = 0
            if idx == 0:
                score += 200
            score += max(0, 80 - idx)
            score += max(0, 40 - len(tn))
            scored.append((score, ct))
        except Exception:
            continue
    scored.sort(key=lambda x: x[0], reverse=True)
    return [ct for _, ct in scored[: max(1, limit)]]


def _search_cache_get(key: str) -> Optional[List[dict]]:
    item = _search_cache.get(key)
    if not item:
        return None
    exp, data = item
    if time.time() > exp:
        _search_cache.pop(key, None)
        return None
    return data



def _search_cache_get_prefix(prefix_key: str) -> Optional[List[dict]]:
    """Try to reuse recent yt-dlp search cache for prefixes (fast autocomplete)."""
    pk = (prefix_key or "").strip()
    if not pk:
        return None

    # Scan recent keys only (bounded by deque maxlen)
    best: Optional[List[dict]] = None
    best_len = 0
    # iterate newest first
    for k in reversed(_search_cache_keys):
        if not isinstance(k, str) or k == pk:
            continue
        if pk.startswith(k) or k.startswith(pk):
            cached = _search_cache_get(k)
            if cached:
                l = min(len(k), len(pk))
                if l > best_len:
                    best = cached
                    best_len = l
                    # perfect match on length -> stop early
                    if best_len >= len(pk):
                        break
    return best

def _search_cache_set(key: str, tracks: List[Track]) -> None:
    # Store without requester_id (per-user)
    payload = []
    for t in tracks:
        payload.append(
            {
                "id": t.id,
                "title": t.title,
                "webpage_url": t.webpage_url,
                "duration": t.duration,
                "thumbnail": t.thumbnail,
                "channel": t.channel,
            }
        )
    _search_cache[key] = (time.time() + SEARCH_CACHE_TTL, payload)
    _search_cache_keys.append(key)


async def ytdlp_search_flat(
    query: str, *, limit: int = 10, engine: str = "yt", quick: bool = False, strict: bool = False
) -> List[dict]:
    """Fast keyword search using yt-dlp with extract_flat to reduce requests."""
    q = query.strip()
    if not q:
        return []

    if engine == "sc":
        search_q = f"scsearch{limit}:{q}"
    else:
        # default to YouTube
        search_q = f"ytsearch{limit}:{q}"

    def _blocking() -> List[dict]:
        # Search runs authenticated too, but against a read-only SNAPSHOT of the runtime jar.
        # Both halves matter. Authenticated, because on a VPS an anonymous `ytsearch` is the
        # request YouTube blocks hardest ("Sign in to confirm you're not a bot"), which would
        # break /play and autocomplete even with playback fully fixed. Read-only, because this
        # path fires on every autocomplete keystroke: taking the writable jar would serialise
        # search behind playback extraction, and a search has nothing worth writing back.
        opts, cleanup = ytdlp_options(
            use_cookies=_env_bool("YTDLP_SEARCH_COOKIES", True),
            writable_cookies=False,
            prepare_runtime=False,
            wait_for_cookie_snapshot=not quick,
        )
        try:
            opts = dict(opts)
            # Make autocomplete/search fail fast (avoid "Tải lựa chọn thất bại" + reduce 429 storms)
            opts["socket_timeout"] = _env_int("YTDLP_SEARCH_SOCKET_TIMEOUT", _env_int("YTDLP_SOCKET_TIMEOUT", 3))
            opts["retries"] = _env_int("YTDLP_SEARCH_RETRIES", _env_int("YTDLP_RETRIES", 1))
            opts["extractor_retries"] = _env_int("YTDLP_SEARCH_EXTRACTOR_RETRIES", 1)
            opts["fragment_retries"] = _env_int("YTDLP_SEARCH_FRAGMENT_RETRIES", 1)
            if quick and engine == "yt":
                # Search metadata comes from the API response. Skip the separate client
                # configuration page and leave retrying to the submitted /search command.
                opts.setdefault("extractor_args", {}).setdefault("youtubetab", {})["skip"] = ["webpage"]
                opts["socket_timeout"] = min(2.0, opts["socket_timeout"])
                opts["retries"] = 0
                opts["extractor_retries"] = 0
            opts["noplaylist"] = True
            opts["extract_flat"] = "in_playlist"
            opts["skip_download"] = True
            opts["quiet"] = True
            opts["no_warnings"] = True
            # Pickers report network errors separately from an empty result list.
            opts["ignoreerrors"] = not strict
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(search_q, download=False)
            if not info:
                return []
            entries = info.get("entries") if isinstance(info, dict) else None
            if not entries:
                return []
            return [e for e in entries if e]
        finally:
            cleanup()

    return await _run_ytdlp_search(_blocking)


async def search_tracks(
    query: str,
    *,
    limit: int = 10,
    requester_id: Optional[int] = None,
    allow_cache_fallback: bool = True,
) -> List[Track]:
    """Tìm bài nhạc (ưu tiên yt-dlp search).

    Thứ tự:
    1) In-memory search cache (kết quả từ yt-dlp, TTL ngắn)
    2) yt-dlp flat search (YouTube, + SoundCloud fallback khi cần)
    3) (tuỳ chọn) fallback sang local track cache nếu bị block/429

    Lưu ý: mục tiêu là *hiện kết quả từ yt-dlp* (giống autocomplete), không phải trả về bài trong cache.
    """
    q = (query or "").strip()
    if not q:
        return []

    key = _norm_text(q)

    cached_payload = _search_cache_get(key)
    if cached_payload:
        return [Track(**d, requester_id=requester_id) for d in cached_payload[:limit]]

    lock = _search_locks.setdefault(key, asyncio.Lock())
    async with lock:
        cached_payload = _search_cache_get(key)
        if cached_payload:
            return [Track(**d, requester_id=requester_id) for d in cached_payload[:limit]]

        # (A) Network search first (yt-dlp flat)
        results: List[Track] = []
        seen: set[str] = set()

        yt_entries: List[dict] = []
        sc_entries: List[dict] = []
        yt_err: Optional[Exception] = None

        try:
            yt_entries = await ytdlp_search_flat(q, limit=limit, engine="yt")
        except Exception as e:
            yt_err = e
            yt_entries = []

        # SoundCloud as fallback (or as complement if yt blocked / ít kết quả)
        if yt_err or len(yt_entries) < max(1, limit // 2):
            try:
                sc_entries = await ytdlp_search_flat(q, limit=limit, engine="sc")
            except Exception:
                sc_entries = []

        for entry in (yt_entries + sc_entries):
            try:
                t = Track.from_ytdlp_info(entry, requester_id=requester_id)
                url = (t.webpage_url or "").strip()
                if not url or url in seen:
                    continue
                seen.add(url)
                results.append(t)
                if len(results) >= limit:
                    break
            except Exception:
                continue

        # Cache ONLY network results (to keep autocomplete fast & consistent)
        if results:
            _search_cache_set(key, results)
            return results[:limit]

        # (B) Optional fallback: local track cache (khi bị block)
        if allow_cache_fallback:
            for ct in cache_search(q, limit=limit):
                url = (ct.webpage_url or "").strip()
                if not url or url in seen:
                    continue
                seen.add(url)
                results.append(
                    Track(
                        id=ct.id,
                        title=ct.title,
                        webpage_url=url,
                        duration=ct.duration,
                        thumbnail=ct.thumbnail,
                        requester_id=requester_id,
                        channel=ct.channel,
                    )
                )
                if len(results) >= limit:
                    break

        return results[:limit]
# -------------------------
# Music state + playback
# -------------------------
def fmt_duration(sec: Optional[int]) -> str:
    if not sec:
        return "?"
    m, s = divmod(int(sec), 60)
    h, m = divmod(m, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"



def fmt_duration_mmss(sec: Optional[int]) -> str:
    """Format duration for autocomplete: always mm:ss (or h:mm:ss)."""
    if sec is None:
        return "??:??"
    try:
        sec_i = int(sec)
    except Exception:
        return "??:??"
    if sec_i < 0:
        sec_i = 0
    m, s = divmod(sec_i, 60)
    h, m = divmod(m, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"

def clamp(n: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, n))


def build_filter_chain(filters: List[str], *, pre_gain: float = 1.0) -> str:
    """Build ffmpeg filter chain.

    - Always applies BASE_AUDIO_CHAIN for cleaner/clearer output.
    - Applies selected user filters (stackable).
    - Applies pre_gain (for >100% volume) BEFORE limiter to avoid clipping.
    - Always ends with FINAL_LIMITER to reduce distortion/crackling when boosting.
    - Then OUTPUT_STAGE, which dithers the float->s16 handoff to discord.py.
    """
    chain: List[str] = []

    # Base HQ processing
    chain.append(BASE_AUDIO_CHAIN)

    # User-selected filters
    for f in filters:
        f = (f or "").lower().strip()
        if not f or f == "none":
            continue
        val = AUDIO_FILTERS.get(f)
        if val:
            chain.append(val)

    # Safe boost (pre_gain) + limiter last
    # clamp pre_gain to a sane range to avoid extreme distortion
    pg = clamp(pre_gain, 0.2, 2.5)
    if abs(pg - 1.0) > 1e-3:
        chain.append(f"volume={pg:.3f}")

    chain.append(FINAL_LIMITER)
    # Strictly last: quantisation is the one thing that must happen after the limiter, and it
    # has to be ours or ffmpeg silently inserts an undithered one. See OUTPUT_STAGE.
    if OUTPUT_STAGE:
        chain.append(OUTPUT_STAGE)
    return ",".join(p for p in chain if p)



PANEL_BANNER = Path(__file__).resolve().parent / "assets" / "music-panel.webp"


def panel_text(value: str, limit: int) -> str:
    text = " ".join(value.split())
    if len(text) > limit:
        text = text[:limit-1].rstrip() + "…"
    return discord.utils.escape_mentions(discord.utils.escape_markdown(text))


def panel_track_link(track: Track) -> str:
    title = panel_text(track.title, 180)
    url = track.webpage_url
    if url.startswith(("https://", "http://")) and not any(c.isspace() for c in url):
        # Keep parentheses within the URL from closing Discord's Markdown link.
        url = url.replace("(", "%28").replace(")", "%29")
        return f"[{title}]({url})"
    return title


def build_now_playing_embed(state: "MusicState") -> discord.Embed:
    gid = state.guild.id
    track = state.current
    vc = state.voice()
    position = state.estimate_position() if track else None
    paused = bool(vc and vc.is_paused())
    failure = state.last_voice_failure if not track or state.player_state == PlayerLoopState.FAILED else None
    if failure:
        status, color = "panel_error", 0xEF4444
    elif paused and track:
        status, color = "panel_paused", 0xF59E0B
    elif track:
        status, color = ("panel_playing", 0x2DD4BF) if position is not None else ("panel_loading", 0x38BDF8)
    else:
        status, color = None, 0x64748B

    embed = discord.Embed(title=tr(gid, "panel_title"), color=color)
    if failure:
        failed_track, reason = failure
        embed.description = (
            f"**{tr(gid, status)}**\n{reason}\n"
            f"{tr(gid, 'panel_play_url')} · {panel_track_link(failed_track)} · `/play`"
        )
    elif track:
        lines = [f"**{tr(gid, status)}**", f"**{panel_track_link(track)}**"]
        metadata = []
        if track.channel:
            metadata.append(panel_text(track.channel, 56))
        if track.requester_id:
            metadata.append(tr(gid, "panel_requested", member=f"<@{track.requester_id}>"))
        if metadata:
            lines.append(" · ".join(metadata))
        duration = fmt_duration_mmss(track.duration)
        if duration not in ("??:??", "00:00"):
            if position is None:
                lines.append(f"`{duration}`")
            else:
                elapsed = max(0, min(position, int(track.duration)))
                filled = elapsed * 10 // int(track.duration)
                bar = "▰" * filled + "▱" * (10 - filled)
                lines.append(f"{bar}  `{fmt_duration_mmss(elapsed)} / {duration}`")
        elif position is not None:
            lines.append(f"`{fmt_duration_mmss(position)}`")
        embed.description = "\n".join(lines)
        if track.thumbnail and track.thumbnail.startswith(("https://", "http://")):
            embed.set_thumbnail(url=track.thumbnail)
    else:
        embed.description = tr(gid, "panel_idle")

    stats = [
        tr(gid, "panel_queue_count", count=len(state.queue)),
        tr(gid, "panel_volume", volume=round(state.volume * 100)),
    ]
    if vc and vc.channel:
        stats.insert(0, vc.channel.mention)
    embed.description += "\n\n" + "  •  ".join(stats)
    settings = GuildSettings.get(gid)
    modes = []
    if state.repeat_mode == RepeatMode.ONE:
        modes.append(tr(gid, "panel_repeat_one"))
    elif state.repeat_mode == RepeatMode.ALL:
        modes.append(tr(gid, "panel_repeat_all"))
    if state.shuffle:
        modes.append(tr(gid, "panel_shuffle"))
    if settings.autoplay:
        modes.append(tr(gid, "panel_autoplay"))
    if settings.stay_247:
        modes.append("24/7")
    if modes:
        embed.add_field(name=tr(gid, "panel_modes"), value=" · ".join(modes), inline=False)
    filters = [name for name in state.filters if name != "none"]
    if filters:
        embed.add_field(name=tr(gid, "panel_filters"), value=" · ".join(filters), inline=False)
    return embed


async def deliver_music_panel(deliver, state: "MusicState", *, message=None, controls=True, **kwargs):
    """Send or edit a panel, reusing the banner attachment on subsequent edits."""
    embed = build_now_playing_embed(state)
    if controls:
        kwargs["view"] = PersistentMusicView(state)

    attachments = message.attachments if message is not None else []
    has_banner = any(attachment.filename == PANEL_BANNER.name for attachment in attachments)
    if has_banner:
        embed.set_image(url=f"attachment://{PANEL_BANNER.name}")
        return await deliver(embed=embed, **kwargs)

    try:
        banner = discord.File(PANEL_BANNER, description="3D hi-fi amplifier")
    except FileNotFoundError:
        return await deliver(embed=embed, **kwargs)

    embed.set_image(url=f"attachment://{banner.filename}")
    upload = {"file": banner} if message is None else {"attachments": [*attachments, banner]}
    try:
        return await deliver(embed=embed, **kwargs, **upload)
    except discord.Forbidden as exc:
        if exc.code != 50013:
            raise
        embed.set_image(url=None)
        return await deliver(embed=embed, **kwargs)
    finally:
        banner.close()


# ============================================================================================
#                     Player loop: state machine, watchdog, self-healing
# ============================================================================================
# The loop this replaces inferred its state from `self.current` + `vc.is_playing()`, and slept
# on a bare asyncio.Event that only the `after=` callback of a *successful* `vc.play()` could
# ever set. Any exception between "pick a track" and "the first Opus frame" -- an aiohttp
# timeout, a 429 on the panel edit, ffmpeg failing to spawn, voice websocket 4006/4014 -- left
# `self.current` pointing at a track that was not playing. The next iteration then took the
# "already playing, nothing to do until it ends" branch and blocked on an Event nobody would
# ever set. That is the deadlock, and it was unreachable from the outside: /stop only called
# vc.stop() when `is_playing() or is_paused()` (both False while wedged) and never touched the
# Event, while /play merely appended to a queue nobody was reading.
#
# Three mechanisms replace it, each closing one of the doors:
#
#   1. An explicit state machine, IDLE -> RESOLVING -> PLAYING -> ENDED/FAILED. The state is
#      *stored*, not inferred, so "we believe we are playing" and "audio is actually flowing"
#      become two separate facts that can be compared -- which is exactly what the watchdog
#      does. The loop's outermost handler can no longer `continue` into a lie: on any unexpected
#      exception it forces IDLE with the audio killed and the track dropped.
#
#   2. A generation counter, `_playback_id`. Every vc.play() gets an id; the after-callback
#      carries the id it was created with and drops the event if the counter has moved on. A
#      callback from a track that was seeked, skipped or killed can no longer end the *next*
#      track, and clearing the event is only ever done together with a bump -- which is what
#      makes it safe (the old bare `clear()` at the top of each iteration could swallow a
#      delayed set(), or let the previous track's set() leak into the new one).
#
#   3. An asyncio.Queue of commands instead of boolean flags. /stop, /skip, /seek and /restart
#      post a command and the loop is always either waiting on that queue or racing it against
#      something else, so there is no state in which a user command is unreachable. The old
#      `_stop_requested = True ... = False` inside a single function could not possibly be
#      observed by a loop parked in wait(): a flag nobody can read is not a signal.
#
# Nothing in here waits forever. Every wait has a timeout and every timeout has a recovery path.


class PlayerLoopState:
    """Where `player_loop` is, as a stored fact rather than an inference."""

    IDLE = "idle"            # no track; waiting for a command or for the queue to fill
    RESOLVING = "resolving"  # extracting + spawning ffmpeg for self.current
    PLAYING = "playing"      # vc.play() succeeded; waiting for the track to end
    ENDED = "ended"          # track finished (naturally, skipped, or force-ended)
    FAILED = "failed"        # could not be played, retries exhausted


class PlayerCmd:
    """Commands the loop accepts. Posted through MusicState._submit()."""

    PLAY = "play"        # the queue gained something / generic wake-up
    SKIP = "skip"
    STOP = "stop"
    SEEK = "seek"        # payload: absolute position in seconds
    REPLAY = "replay"    # payload: absolute position in seconds (0 for /restart)


@dataclass
class PlayerCommand:
    kind: str
    payload: Any = None
    # Playback session this command was issued against, or None for "always valid". A SKIP
    # aimed at playback #7 must not skip playback #8 just because it arrived a tick late --
    # that is the same stale-signal bug as a leaking after-callback, one layer up.
    playback_id: Optional[int] = None


# How long the loop may sit in PLAYING without hearing anything before it looks around. Also
# the polling interval for livestreams and tracks with unknown duration.
PLAYER_WATCHDOG_TICK = _env_float("PLAYER_WATCHDOG_TICK", 30.0)
# Frames static for this long, while not paused, means the track is dead: recover.
PLAYER_STALL_SECONDS = _env_float("PLAYER_STALL_SECONDS", 45.0)
# Allowance on top of a track's declared duration before the loop calls it an overrun.
PLAYER_END_GRACE_SEC = _env_float("PLAYER_END_GRACE_SEC", 60.0)
# Extra _play() attempts for the same track before it is discarded.
PLAYER_PLAY_RETRIES = _env_int("PLAYER_PLAY_RETRIES", 2)
PLAYER_RETRY_BASE_DELAY = _env_float("PLAYER_RETRY_BASE_DELAY", 1.5)
# Hard cap on one _play() attempt. yt-dlp's own 429 backoff can legitimately take minutes, so
# this is generous -- it exists to bound a hang, not to cut short a slow extraction.
PLAYER_RESOLVE_TIMEOUT = _env_float("PLAYER_RESOLVE_TIMEOUT", 180.0)
# Autoplay ("radio") seed lookup. Shorter than a real track resolve: nobody is waiting on it.
PLAYER_AUTOPLAY_TIMEOUT = _env_float("PLAYER_AUTOPLAY_TIMEOUT", 45.0)
# Cooldown after a failed autoplay lookup. The old loop retried the extraction on every
# one-second iteration, which hammered yt-dlp straight into HTTP 429.
PLAYER_AUTOPLAY_COOLDOWN = _env_float("PLAYER_AUTOPLAY_COOLDOWN", 20.0)
# Idle poll interval. Only a fallback -- /play wakes the loop through the command queue.
PLAYER_IDLE_TICK = _env_float("PLAYER_IDLE_TICK", 1.0)
# Self-healing sweep (see player_supervisor).
PLAYER_SUPERVISOR_INTERVAL = _env_float("PLAYER_SUPERVISOR_INTERVAL", 30.0)
# If the loop is somehow still RESOLVING after this long, the task itself is wedged: restart it.
PLAYER_RESOLVE_HARD_LIMIT = _env_float("PLAYER_RESOLVE_HARD_LIMIT", 300.0)

# -------- B1: voice resilience + panel rate-limit guard --------
# Minimum wall time between two edits of the same panel message. Discord's per-route bucket for
# message edits is 5 requests / 5 s; a burst of /volume, /filter, /seek and a track change can
# easily post four edits in under a second, and the 429 that follows delays *every* later edit on
# that channel. Edits inside the window are coalesced into one, so the panel still ends up
# showing the final state -- it just gets there in one request instead of four.
PANEL_EDIT_MIN_INTERVAL = _env_float("PANEL_EDIT_MIN_INTERVAL", 1.5)
# How long after an intentional disconnect (stop / idle-leave / guild-remove) a voice-state
# update is still attributed to the bot's own action rather than to a moderator or a 4014.
VOICE_INTENTIONAL_GRACE = _env_float("VOICE_INTENTIONAL_GRACE", 5.0)
# A voice drop mid-track is re-attempted this many times before the player gives up on the
# track. Each attempt reconnects and seeks back to the frame-clock position.
VOICE_RESUME_ATTEMPTS = _env_int("VOICE_RESUME_ATTEMPTS", 2)
# How long a resume attempt is remembered. Past this, the consecutive-drop counter is reset, so
# the limit above means "N drops in a row *now*", not "N drops ever since the bot booted".
VOICE_RESUME_DECAY = _env_float("VOICE_RESUME_DECAY", 180.0)
# Grace period before a reconnect is attempted. discord.py's own voice keepalive already retries a
# 4014/4006 internally; jumping in immediately would fight it and burn one of our attempts.
VOICE_RESUME_DELAY = _env_float("VOICE_RESUME_DELAY", 1.5)
# Resume snapshots older than this are ignored on boot. A restart minutes later should pick the
# queue back up; a restart the next morning must not make the bot join a channel and start
# playing at somebody unrelated.
RESUME_MAX_AGE_SEC = _env_float("RESUME_MAX_AGE_SEC", 1800.0)
RESUME_ENABLE = _env_bool("RESUME_ENABLE", True)
# Seconds to wait after on_ready before restoring: voice connects fail while the gateway is
# still handing out guild data.
RESUME_DELAY_SEC = _env_float("RESUME_DELAY_SEC", 3.0)
# Cap on how much queue is written per guild. A 500-track playlist would make the snapshot bigger
# than the state file it sits next to, and re-extraction on restore costs one yt-dlp call each.
RESUME_MAX_TRACKS = _env_int("RESUME_MAX_TRACKS", 50)
# Positions below this are treated as "start of the track". Restoring at 0:02 is noise, and it
# costs a seek that ffmpeg would have to satisfy anyway.
RESUME_MIN_POSITION = _env_int("RESUME_MIN_POSITION", 5)

# Owner of this instance, for /health. 0 means "ask Discord": bot.is_owner() resolves the
# application owner (or team members) on its own, so a self-hosted bot works with no config --
# the env var exists for the case where the token belongs to a team and only one human should
# see RSS numbers and cookie state.
BOT_OWNER_ID = _env_int("BOT_OWNER_ID", 0)


# Strong references for fire-and-forget tasks. asyncio only holds a weak reference to the task
# returned by create_task(), so a task nobody keeps can be collected mid-await (finding H2).
_BG_TASKS: "set[asyncio.Task]" = set()


def spawn_bg(coro: Any, *, name: str) -> Optional["asyncio.Task"]:
    """Fire-and-forget a coroutine without losing it to the garbage collector.

    The done-callback both drops the reference and logs whatever the task raised. An unretrieved
    exception in a fire-and-forget task is otherwise reported by the loop's default handler at
    shutdown -- hours after the moment it mattered.
    """
    try:
        task = asyncio.create_task(coro, name=name)
    except RuntimeError:
        # No running loop (import time, or shutdown). Close the coroutine so Python does not
        # warn that it was never awaited.
        try:
            coro.close()
        except Exception:
            pass
        return None

    _BG_TASKS.add(task)

    def _done(t: "asyncio.Task") -> None:
        _BG_TASKS.discard(t)
        if t.cancelled():
            return
        exc = t.exception()
        if exc is not None:
            log.warning("Background task %s failed: %r", name, exc)

    task.add_done_callback(_done)
    return task


class MusicVoiceConnection(VoiceConnectionState):
    """Observe UDP sends before discord.py catches socket errors."""

    def __init__(self, voice_client: discord.VoiceClient) -> None:
        super().__init__(voice_client)
        self.packets_sent = 0
        self.send_failure_since: Optional[float] = None
        self.last_send_error: Optional[OSError] = None

    def send_packet(self, packet: bytes) -> None:
        try:
            super().send_packet(packet)
        except OSError as exc:
            if self.send_failure_since is None:
                self.send_failure_since = time.monotonic()
            self.last_send_error = exc
            raise
        self.packets_sent += 1
        self.send_failure_since = None
        self.last_send_error = None


class MusicVoiceClient(discord.VoiceClient):
    audio_packets_sent = 0

    def create_connection_state(self) -> MusicVoiceConnection:
        return MusicVoiceConnection(self)

    def send_audio_packet(self, data: bytes, *, encode: bool = True) -> None:
        connection = self._connection
        before = connection.packets_sent
        super().send_audio_packet(data, encode=encode)
        # This player provides PCM. Discord also sends its own Opus silence frames,
        # which must not count as proof that the song started.
        if encode and connection.packets_sent != before:
            self.audio_packets_sent += 1


class VoiceOutputBlocked(RuntimeError):
    """Playback requires a channel permission or voice-state change."""


class VoiceEncryptionTimeout(VoiceOutputBlocked):
    """Negotiated DAVE session did not become ready before playback."""


class MusicState:
    def __init__(self, bot: commands.Bot, guild: discord.Guild):
        self.bot = bot
        self.guild = guild

        gs = GuildSettings.get(guild.id)
        self.volume: float = clamp(gs.default_volume / 100.0, 0.05, VOLUME_MAX)
        self.filters: List[str] = list(gs.default_filters or ["none"])
        # Track per-select filter selections so multiple menus can combine safely
        self.filter_groups: Dict[str, List[str]] = _filters_to_groups(self.filters)

        self.queue: Deque[Track] = deque()
        self.history: Deque[Track] = deque(maxlen=30)

        self.current: Optional[Track] = None
        self.repeat_mode: str = RepeatMode.NONE
        self.shuffle: bool = False

        self.last_text_channel_id: Optional[int] = None
        self.last_voice_channel_id: Optional[int] = None
        self.panel_channel_id: Optional[int] = None
        self.panel_message_id: Optional[int] = None

        # Cached Message for the panel above, so update_panel_message() can edit
        # directly instead of paying a fetch_message() on every single refresh.
        # Dropped back to None whenever Discord tells us the message is gone.
        self._panel_message: Optional[discord.Message] = None

        # The auto "now playing" announcement is tracked separately from the panel:
        # /panel may deliberately live in another channel, and we must not steal
        # that pointer. Kept so each new track edits this message in place rather
        # than posting a fresh one and burying whatever the user was looking at.
        self._np_message: Optional[discord.Message] = None
        self._np_channel_id: Optional[int] = None

        # --- Player loop plumbing (see the PlayerLoopState block above) --------------------
        # Set only by the after-callback of the *current* playback session, and cleared only
        # together with a session bump, so neither a delayed set() nor a leaked one from the
        # previous track can be observed here.
        self._next_event = asyncio.Event()
        # Commands from /stop, /skip, /seek, /restart and "the queue gained a track". The loop
        # is always either waiting on this or racing it, so a command is never unreachable.
        self._cmd_queue: "asyncio.Queue[PlayerCommand]" = asyncio.Queue()
        self._player_task: Optional[asyncio.Task] = None
        # Guards queue/current mutations only. Deliberately NOT held across _play(): extraction
        # can take minutes on a 429 backoff, and the old code blocked /stop and /seek on this
        # lock for exactly that long (finding C1).
        self._lock = asyncio.Lock()

        # Generation counter for playback sessions. Incremented for every vc.play() and again
        # whenever a session is retired, so a late after-callback or a late SKIP can be told
        # apart from a live one by comparing ids rather than guessing from vc.is_playing().
        self._playback_id: int = 0
        self.player_state: str = PlayerLoopState.IDLE
        self._state_since: float = time.monotonic()
        self._end_reason: Optional[str] = None

        # Watchdog bookkeeping: the last frame count observed, and when it last moved.
        self._stall_frames: Optional[int] = None
        self._stall_since: float = time.monotonic()
        # Consecutive _play() failures for the current track, for retry/backoff accounting.
        self.last_voice_failure: Optional[Tuple[Track, str]] = None
        self._play_failures: int = 0
        # Human-readable message for the pending failure, handed from _fail_current to
        # _state_failed (which is the only place allowed to announce it to the channel).
        self._play_error: Optional[str] = None
        # Seek offset the current resolve attempt used, so a retry resumes at the same position.
        self._resolve_seek: int = 0
        # Set by skip() so the end of the track is classified as a skip even when the
        # after-callback wins the race against the SKIP command. Without it, repeat-one saw
        # reason="finished" and replayed the very track the user was trying to escape.
        self._skip_requested: bool = False
        # Earliest monotonic time autoplay may be attempted again after a failed lookup.
        self._autoplay_retry_at: float = 0.0
        # How many times the loop had to force its way out of a bad state. Surfaced in logs.
        self.recovered_count: int = 0

        # --- B1: panel edit rate-limit guard ---------------------------------------------
        # An edit is pending but has not been sent yet, and when the last one actually went out.
        self._panel_dirty: bool = False
        self._panel_last_edit: float = 0.0
        self._panel_flush_task: Optional[asyncio.Task] = None

        # --- B1: voice resilience --------------------------------------------------------
        # Monotonic deadline during which a voice-state drop is the bot's own doing (stop,
        # idle-leave, guild-remove) and must not trigger a resume.
        self._intentional_disconnect_until: float = 0.0
        # Consecutive mid-track voice drops, and when the last one happened. The counter decays
        # (see VOICE_RESUME_DECAY) so an outage this afternoon cannot veto a resume tonight.
        self._voice_resume_tries: int = 0
        self._voice_resume_last: float = 0.0
        # A watchdog tick and a voice-state event can both react to the same drop; the lock makes
        # the loser observe the already-restored connection instead of reconnecting twice.
        self._voice_resume_lock = asyncio.Lock()

        # Prevent races between /play, panel buttons, and voice reconnect
        self._voice_lock = asyncio.Lock()
        self._play_lock = asyncio.Lock()

        # position tracking for /seek (approx)
        self._track_started_monotonic: Optional[float] = None
        self._paused_at_monotonic: Optional[float] = None
        self._paused_total: float = 0.0
        self._seek_offset: int = 0  # seconds offset at start

        # Frame-counter clock -- the primary position source, see estimate_position_ms().
        # _frames_base banks the count from before a mid-track voice reconnect (discord.py
        # zeroes AudioPlayer.loops there), _frames_last is the last value we saw, and
        # _frames_at_monotonic is when we saw it change, for sub-frame interpolation.
        self._frames_base: int = 0
        self._frames_last: int = 0
        self._frames_at_monotonic: float = time.monotonic()

        # control flags
        # _manual_replay / _manual_seek_to carry a pending "restart the current track at N
        # seconds" across a state transition (used by /seek, /restart, repeat-one and retries).
        # _stop_requested is set by stop() and cleared by player_loop *after* it has acted on
        # the stop -- the old code set and cleared it inside stop() itself, where no parked loop
        # could ever observe it.
        self._manual_replay: bool = False
        self._manual_seek_to: Optional[int] = None
        self._stop_requested: bool = False

        # Gain that was compiled into the currently-running ffmpeg filter chain. See _play
        # for why the gain is split, and set_volume for why this has to be remembered.
        self._baked_pre_gain: float = 1.0

        # idle timer
        self._idle_since: Optional[float] = None


        # sleep timer (auto stop after N minutes)
        self._sleep_task: Optional[asyncio.Task] = None

        # sing-along / karaoke lyrics
        self._sing_task: Optional[asyncio.Task] = None
        self._sing_message: Optional[discord.Message] = None
        # [(timestamp_ms|None, line)] -- MILLISECONDS. The name carries the unit on purpose: this
        # list used to hold whole seconds and the only thing distinguishing 5 from 5000 is which
        # variable you happen to be looking at.
        self._sing_lines_ms: List[Tuple[Optional[int], str]] = []
        self._sing_running: bool = False

        # Lyrics prefetched in the background by _play, keyed by track so a stale result from the
        # previous song can never be shown against the current one. See _prefetch_lyrics.
        self._lyrics_prefetch: Optional[asyncio.Task] = None
        self._lyrics_prefetch_key: Optional[str] = None
        # Separate slot for the *upcoming* track's warm-up, so it holds a strong reference (a
        # bare create_task can be garbage-collected mid-flight) without contending with the
        # current track's prefetch above.
        self._lyrics_prefetch_next: Optional[asyncio.Task] = None

    def voice(self) -> Optional[discord.VoiceClient]:
        return self.guild.voice_client

    def ensure_player(self) -> None:
        """Start the player loop if it is not running. Safe to call from every command.

        The loop is also watched by player_supervisor(): if the task ever dies -- and an
        exception escaping a state handler is exactly how the old loop died silently -- the
        supervisor restarts it within PLAYER_SUPERVISOR_INTERVAL seconds, so the server owner
        never has to restart the bot to get playback back.
        """
        task = self._player_task
        if task is not None and not task.done():
            return
        if task is not None and not task.cancelled():
            # Say why the previous loop stopped instead of quietly replacing it.
            try:
                exc = task.exception()
            except asyncio.InvalidStateError:
                exc = None
            if exc is not None:
                log.error("Player loop guild=%s had died: %r -- restarting", self.guild.id, exc)
        try:
            self._player_task = asyncio.create_task(
                self.player_loop(), name=f"player_loop:{self.guild.id}"
            )
        except RuntimeError:
            # Called from outside a running loop (should not happen; cheap insurance).
            self._player_task = self.bot.loop.create_task(self.player_loop())

    # ---- command plumbing ---------------------------------------------------------------

    def _submit(self, kind: str, payload: Any = None, *, tag_session: bool = False) -> None:
        """Post a command to the player loop. Never blocks, never raises.

        `tag_session=True` stamps the command with the current playback id, which makes it
        expire the moment that session ends: a SKIP the user pressed while track #7 was already
        finishing must not silently skip track #8 as well.
        """
        cmd = PlayerCommand(kind, payload, self._playback_id if tag_session else None)
        try:
            self._cmd_queue.put_nowait(cmd)
        except Exception as e:  # the queue is unbounded; only a broken loop can get here
            log.warning("Cannot queue player command %s guild=%s: %r", kind, self.guild.id, e)

    def wake(self) -> None:
        """Tell the loop the queue changed. Called by every path that enqueues a track.

        This is the other half of the /play bug: appending to self.queue is invisible to a loop
        that is asleep. Now every enqueue posts a command, so a queued track is picked up on the
        next tick of the loop instead of whenever something else happens to wake it.
        """
        self._submit(PlayerCmd.PLAY)

    async def _next_command(self, timeout: Optional[float]) -> Optional[PlayerCommand]:
        """Next command, or None if `timeout` elapsed first. timeout=0 polls."""
        if timeout is not None and timeout <= 0:
            try:
                return self._cmd_queue.get_nowait()
            except asyncio.QueueEmpty:
                return None
        try:
            return await asyncio.wait_for(self._cmd_queue.get(), timeout=timeout)
        except asyncio.TimeoutError:
            return None

    def _discard_getter(self, getter: "asyncio.Task") -> None:
        """Drop a command getter without losing a command that already landed in it.

        Cancelling a pending asyncio.Queue.get() does not consume an item, but a getter that
        completed in the same tick we decided to discard it *has* one -- so it goes back on the
        queue rather than into the void.
        """
        if getter.done():
            if not getter.cancelled() and getter.exception() is None:
                try:
                    self._cmd_queue.put_nowait(getter.result())
                except Exception:
                    pass
            return
        getter.cancel()

    async def _race_command(self, task: "asyncio.Task", *, timeout: float) -> Optional[PlayerCommand]:
        """Wait until `task` finishes, a command arrives, or `timeout` elapses.

        Returns the command if one arrived, else None. `task` is never cancelled here -- the
        caller owns it. This is what keeps /stop responsive while _play() is off doing minutes
        of yt-dlp backoff, and what replaces the untimed `await self._next_event.wait()`.
        """
        getter = asyncio.create_task(self._cmd_queue.get(), name=f"cmd:{self.guild.id}")
        try:
            await asyncio.wait({task, getter}, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
        except BaseException:
            self._discard_getter(getter)
            raise
        if getter.done():
            if not getter.cancelled() and getter.exception() is None:
                return getter.result()
            return None
        getter.cancel()
        return None

    def _command_is_stale(self, cmd: PlayerCommand) -> bool:
        return cmd.playback_id is not None and cmd.playback_id != self._playback_id

    @staticmethod
    async def _cancel_task(task: Optional["asyncio.Task"]) -> None:
        """Cancel and *await* a task, so it cannot land a side effect after we move on."""
        if task is None or task.done():
            return
        task.cancel()
        try:
            await task
        except (asyncio.CancelledError, Exception):
            pass

    # ---- playback session bookkeeping ---------------------------------------------------

    def _set_state(self, state: str, *, reason: Optional[str] = None) -> None:
        if state != self.player_state:
            log.debug(
                "guild=%s player %s -> %s (%s)",
                self.guild.id, self.player_state, state, reason or "-",
            )
        self.player_state = state
        self._state_since = time.monotonic()

    def _invalidate_playback(self) -> int:
        """Retire the current playback session and return the new id.

        Bumping the id and clearing the event happen together, on the event loop. That pairing
        is what makes clearing safe: the after-callback compares ids *inside* its loop callback
        before it sets the event, so a callback belonging to the retired session can neither
        survive this clear nor sneak a set() in afterwards. Those were the two failure modes of
        the old bare `_next_event.clear()` at the top of each iteration.
        """
        self._track_started_monotonic = None
        self._playback_id += 1
        self._next_event.clear()
        self._end_reason = None
        self._stall_frames = None
        self._stall_since = time.monotonic()
        return self._playback_id

    def _kill_audio(self) -> None:
        """Stop whatever the voice client is doing, unconditionally.

        Deliberately not gated on is_playing()/is_paused(). During the deadlock this fix is for,
        both were False while an AudioPlayer thread was still alive -- which is precisely why the
        old stop() could not reach it. vc.stop() with no player is a no-op in discord.py, so
        calling it unconditionally costs nothing.
        """
        vc = self.voice()
        if vc is None:
            return
        try:
            vc.stop()
        except Exception as e:
            log.debug("vc.stop() failed guild=%s: %r", self.guild.id, e)

    def _frames_advanced(self) -> bool:
        """True if the voice client delivered new audio frames since the last check.

        This is the only honest answer to "is audio actually playing". vc.is_playing() reports
        that an AudioPlayer thread exists, not that it is producing anything: an ffmpeg wedged on
        a dead googlevideo socket keeps is_playing() True indefinitely, which is why the old loop
        had no way to notice a silent track.
        """
        frames = self._frames_played()
        if frames is None:
            return False
        if self._stall_frames is None or frames != self._stall_frames:
            self._stall_frames = frames
            self._stall_since = time.monotonic()
            return True
        return False

    # ---- fire-and-forget UI wrappers ----------------------------------------------------

    async def _safe_panel_update(self) -> None:
        try:
            await self.update_panel_message()
        except Exception as e:
            log.debug("panel update failed guild=%s: %r", self.guild.id, e)

    async def _publish_now_playing(self) -> None:
        """Panel edit + now-playing announcement, off the playback critical path.

        Sequential rather than two tasks, because _announce_now_playing() edits the panel too
        when they share a channel; running them concurrently would double-edit it.
        """
        try:
            await self.update_panel_message()
        except Exception as e:
            log.debug("panel update failed guild=%s: %r", self.guild.id, e)
        try:
            await self._announce_now_playing()
        except Exception as e:
            log.debug("now-playing announce failed guild=%s: %r", self.guild.id, e)

    async def _safe_announce_error(self, message: str) -> None:
        try:
            await self._announce_error(message)
        except Exception as e:
            log.debug("error announce failed guild=%s: %r", self.guild.id, e)

    def estimate_position_ms(self) -> Optional[int]:
        """Playback position in MILLISECONDS. The single source of truth for both callers.

        Lyric sync needs sub-second resolution -- caption cues land on arbitrary fractions of a
        second (measured: 18.640 s, 27.040 s), so a whole-second position can be up to 999 ms
        off on its own, before the cue's own timestamp is even considered.

        The position is read from **discord.py's frame counter**, not from the wall clock. That
        is the difference between a number that describes the audio and a number that merely
        describes elapsed time:

        * `AudioPlayer.loops` counts 20 ms Opus frames actually handed to the voice socket, so
          `loops * 20 ms` *is* how much audio the listener has received. Nothing else the bot
          can observe is closer to what they hear.
        * The wall clock keeps running when the audio does not. Every ffmpeg stall -- a TCP
          hiccup on a googlevideo URL, or the single-vCore case where the player thread simply
          misses its 20 ms deadline because yt-dlp is solving a JS challenge on the only core --
          makes `time.monotonic()` over-report the position by the length of the stall, **and
          the error never comes back**. Cues after that point fire early by the accumulated
          drift, which is precisely the "lyrics are not in sync" symptom. `loops` cannot drift
          this way: no frame, no increment.
        * Both clocks start reporting only after a song packet reaches the UDP socket.
        * Pause needs no bookkeeping: discord.py parks the player thread inside
          `self._resumed.wait()` without touching `loops`, so `_paused_total` and its
          accumulating rounding error are not in this path at all.

        Frames quantise to 20 ms, which is the physical grain of Discord audio -- there is no
        finer truth to be had about what is currently playing. The remainder is interpolated
        from a monotonic clock since the last observed increment, clamped to one frame so the
        interpolation can never invent audio that a stalled ffmpeg has not produced. That puts
        the reported position within a millisecond of the frame boundary while keeping the
        stall-immunity that made the frame counter worth using.

        `SING_SYNC_OFFSET_MS` is added last: it is the one part of the chain (Discord's relay and
        the receiving client's jitter buffer) that cannot be observed from this process.
        """
        vc = self.voice()
        if not vc or not self.current or self._track_started_monotonic is None:
            return None

        base_ms = int(self._seek_offset) * 1000

        if SING_FRAME_CLOCK:
            frames = self._frames_played()
            if frames is not None:
                pos = base_ms + frames * _FRAME_MS
                if not vc.is_paused():
                    # Sub-frame interpolation, capped at one frame: never claim audio that the
                    # next increment has not confirmed.
                    since = time.monotonic() - self._frames_at_monotonic
                    pos += int(min(max(since, 0.0), _FRAME_MS / 1000.0) * 1000)
                return pos + SING_SYNC_OFFSET_MS

        # No player yet (the first frames are still in flight), or the frame clock is disabled.
        if self._track_started_monotonic is None:
            return None
        if vc.is_paused():
            if self._paused_at_monotonic is None:
                return base_ms + SING_SYNC_OFFSET_MS
            elapsed = self._paused_at_monotonic - self._track_started_monotonic - self._paused_total
        else:
            elapsed = time.monotonic() - self._track_started_monotonic - self._paused_total
        return base_ms + int(elapsed * 1000) + SING_SYNC_OFFSET_MS

    def _frames_played(self) -> Optional[int]:
        """20 ms frames delivered to the voice socket for the current track, or None.

        `AudioPlayer.loops` is private and resets to 0 when discord.py re-establishes a voice
        connection mid-track (player.py: `self.loops = 0` after `wait_until_connected`), which
        would teleport the lyrics back to the start of the song. `_frames_base` carries the
        frames from before each reset so the count this returns only ever moves forward.

        Reading `loops` without a lock is safe: it is a plain int attribute rebound by the
        player thread, and CPython's own bytecode makes that read atomic. A torn value is not
        possible; a value one frame stale is, and 20 ms stale is exactly what interpolation in
        estimate_position_ms() is for.
        """
        player = getattr(self.voice(), "_player", None)
        loops = getattr(player, "loops", None)
        if player is None or not isinstance(loops, int):
            return None
        if loops < self._frames_last:
            # Voice reconnected and restarted the counter: bank what we had.
            self._frames_base += self._frames_last
        if loops != self._frames_last:
            self._frames_last = loops
            self._frames_at_monotonic = time.monotonic()
        return self._frames_base + loops

    def _reset_frame_clock(self) -> None:
        """Forget the previous track's frame counter. Called for every new source."""
        self._frames_base = 0
        self._frames_last = 0
        self._frames_at_monotonic = time.monotonic()

    def played_seconds(self) -> float:
        """Audio actually delivered for the current source, in seconds (B1 metrics).

        Unlike estimate_position_ms() this does NOT go through self.voice(): it reads only the
        banked frame counters, which survive the voice client being torn down. That matters
        because the one caller -- the ENDED handler -- runs *after* the source is gone, when
        `_frames_played()` would already return None. `_seek_offset` is excluded on purpose:
        seeking to 3:00 does not mean three minutes of audio were streamed.
        """
        return max(0.0, (self._frames_base + self._frames_last) * _FRAME_MS / 1000.0)

    # ---------- B1: voice resilience ----------
    def mark_intentional_disconnect(self, grace: Optional[float] = None) -> None:
        """Announce "the next voice drop is ours" before every deliberate disconnect.

        Discord reports a bot-initiated leave through exactly the same voice-state event as a
        node failover or a moderator dragging the bot out, so on_voice_state_update cannot tell
        them apart on its own. Without this window, /stop would immediately be followed by an
        auto-resume that rejoins the channel the user just asked the bot to leave.

        The window is a monotonic deadline rather than a boolean because the gateway event can
        arrive a beat after the disconnect() call returns, and because a flag that a lost event
        never clears would disable resumption for the rest of the process's life.
        """
        window = VOICE_INTENTIONAL_GRACE if grace is None else grace
        self._intentional_disconnect_until = time.monotonic() + max(0.0, window)

    def is_intentional_disconnect(self) -> bool:
        """True while a deliberate disconnect is still expected to produce a voice event."""
        return time.monotonic() < self._intentional_disconnect_until

    def clear_intentional_disconnect(self) -> None:
        """Close the window early -- used once the expected event has been consumed."""
        self._intentional_disconnect_until = 0.0

    def estimate_position(self) -> Optional[int]:
        """Playback position in whole seconds. Derived from estimate_position_ms()."""
        ms = self.estimate_position_ms()
        return None if ms is None else ms // 1000

    
    def _parse_lyrics(self, text: str) -> List[Tuple[Optional[int], str]]:
        """Parse manually-pasted lyrics into [(ms|None, line)].

        Supports:
        - Timed format: [mm:ss] line  (or [m:ss.xx] -- the fraction is kept, in ms)
        - Plain format: each non-empty line is one lyric line (auto-timed later)
        """
        import unicodedata
        lines: List[Tuple[Optional[int], str]] = []
        for raw in (text or "").splitlines():
            s = unicodedata.normalize("NFC", raw.strip())
            if not s:
                continue
            m = re.match(r"^\[(\d{1,3}):(\d{2})(?:[.:](\d{1,3}))?\]\s*(.+)$", s)
            if m:
                mm, ss, frac, line = m.groups()
                ms = (int(mm) * 60 + int(ss)) * 1000
                if frac:
                    # "5" -> 500 ms (1 digit = centiseconds * 10), "05" -> 50 ms, "005" -> 5 ms
                    frac_len = len(frac)
                    if frac_len == 1:
                        ms += int(frac) * 100  # 5 -> 500ms
                    elif frac_len == 2:
                        ms += int(frac) * 10   # 05 -> 50ms
                    else:
                        ms += int(frac)        # 005 -> 5ms
                line = line.strip()
                if line and not line.startswith('['):
                    # Fix common HTML/URL encoding artifacts
                    line = line.replace("&amp;", "&").replace("&lt;", "<").replace("&gt;", ">")
                    line = line.replace("&quot;", '"').replace("&apos;", "'").replace("&#39;", "'")
                    line = line.replace("&#x27;", "'").replace("&nbsp;", " ")
                    if line:
                        lines.append((ms, line))
            else:
                lines.append((None, s))
        return lines

    async def stop_sing(self) -> None:
        self._sing_running = False
        task, self._sing_task = self._sing_task, None
        if task and not task.done():
            task.cancel()
            # Await the cancellation instead of just requesting it. create_task's cancel() only
            # *schedules* the CancelledError, so returning here leaves the old runner alive until
            # its next await point -- long enough to land one more edit on the message the new
            # sing-along is about to take over, showing the previous song's lyric.
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass

    async def start_sing(
        self,
        interaction: discord.Interaction,
        lyrics_text: Optional[str] = None,
        *,
        auto_karaoke: bool = True,
        auto_fetch: Optional[bool] = None,
    ) -> None:
        """
        Start sing-along panel.

        - If lyrics_text is provided: use manual lyrics (recommended).
        - If lyrics_text missing and auto_fetch enabled: try auto-fetch (YouTube captions -> LRCLib).

        Auto-fetch is OFF by default. Enable via env: LYRICS_AUTO_ENABLE=1 or pass auto_fetch=True.
        """
        await self.stop_sing()
        if not self.current:
            raise ValueError("No track playing")

        want_auto = (not lyrics_text or not lyrics_text.strip()) and (auto_fetch if auto_fetch is not None else LYRICS_AUTO_ENABLE)

        if want_auto:
            status = await interaction.followup.send("🔎 Đang tìm lyrics từ nguồn hợp pháp...", ephemeral=True, wait=True)
            result = await lyrics_fetcher.fetch_legal(self.current)

            if not result or result.get("source") == "none" or not result.get("lines"):
                await status.edit(
                    content=(
                        "❌ **Không tìm thấy lyrics từ nguồn hợp pháp.**\n\n"
                        "**Các nguồn đã thử:**\n"
                        "• ✅ YouTube captions (nếu video có CC)\n"
                        "• ✅ LRClib.net (cộng đồng đóng góp)\n"
                        "• ✅ Musixmatch API (30% snippet)\n\n"
                        "**Cách khắc phục:**\n"
                        "1) Bấm 🎤 trên panel hoặc dùng `/sing start lyrics:...` để dán lyrics thủ công\n"
                        "2) Hoặc đóng góp lyrics lên LRClib.net để giúp cộng đồng\n\n"
                        "⚖️ Bot **không scrape** Genius/AZLyrics để tránh vi phạm bản quyền."
                    )
                )
                raise ValueError("No legal lyrics found")

            lines = result["lines"]
            # If source is unsynced (e.g., Musixmatch snippet), approximate timestamps
            if not result.get("is_synced"):
                lines = _auto_time_unsynced(lines, getattr(self.current, "duration", None))

            self._sing_lines_ms = lines

            source_info = {
                "youtube": "✅ YouTube Captions",
                "lrclib": "✅ LRClib.net (community)",
                "musixmatch": "✅ Musixmatch (30% snippet)",
            }
            parts = [
                f"✅ Tìm thấy {len(lines)} dòng lyrics!",
                f"📍 Nguồn: {source_info.get(result.get('source'), 'Nguồn hợp pháp')}",
                ("⏱️ Có timestamp (synced)" if result.get("is_synced") else "⚠️ Không có timestamp (bot sẽ tự canh thời gian)"),
            ]
            if not result.get("is_full", True):
                parts.append("⚠️ Chỉ có 30% lyrics (giới hạn hợp pháp của Musixmatch)")
            if result.get("attribution"):
                parts.append(f"🔗 {result['attribution']}")
            if result.get("copyright"):
                parts.append(f"©️ {result['copyright']}")
            await status.edit(content="\n".join(parts))
        else:
            if not lyrics_text:
                raise ValueError("Missing lyrics")
            parsed = self._parse_lyrics(lyrics_text)
            if not parsed:
                raise ValueError("Empty lyrics")
            # Plain pasted lyrics carry no timestamps at all, and the runner can only display a
            # line once it has one -- so before this, pasting plain text left the panel stuck on
            # "(đang chuẩn bị...)" for the whole song. Spread them over the track the same way
            # an unsynced Musixmatch snippet is handled.
            if not any(t is not None for t, _ in parsed):
                parsed = _auto_time_unsynced(parsed, getattr(self.current, "duration", None))
            self._sing_lines_ms = parsed

        self._sing_running = True

        # Auto enable karaoke-ish filter preset
        if auto_karaoke:
            eq = next((f for f in self.filters if f.startswith("eq_")), None)
            base = [f for f in self.filters if not f.startswith("eq_") and f != "none"]
            # Prefer "sing_pro" if available, else fallback to "sing"
            preferred = "sing_pro" if "sing_pro" in AUDIO_FILTERS else "sing"
            if preferred not in base:
                base = [preferred] + [x for x in base if x not in ("karaoke", "karaoke_strong", "sing", "sing_pro")]
            self.filters = base[:3] + ([eq] if eq else [])
            self.filter_groups = _filters_to_groups(self.filters)

            gs = GuildSettings.get(self.guild.id)
            gs.default_filters = self.filters
            gs.persist()

        # Choose channel to post panel
        gs = GuildSettings.get(self.guild.id)
        msg_channel: Optional[discord.abc.Messageable] = None
        if gs.request_channel_id:
            ch = self.guild.get_channel(gs.request_channel_id)
            if ch:
                msg_channel = ch
        if msg_channel is None:
            msg_channel = interaction.channel  # type: ignore
        if msg_channel is None:
            raise RuntimeError("No channel to post lyrics")

        # Build the timeline BEFORE the first send. Two payoffs: the opening message can show a
        # real lyric instead of "(đang chuẩn bị...)" -- which cost a whole extra Discord round
        # trip (~150-400 ms) before anything readable appeared, because the runner's first edit
        # was the second request -- and the runner no longer re-sorts a list we already have.
        timed = sorted(
            ((t, s) for t, s in self._sing_lines_ms if t is not None),
            key=lambda kv: kv[0],
        )
        starts = [t for t, _ in timed]
        total = len(timed)

        def _sing_embed(i: Optional[int], pos: Optional[int]) -> discord.Embed:
            """One renderer for the first paint and every later edit, so they cannot drift."""
            if not timed:
                return discord.Embed(
                    title="🎤 Sing-along",
                    description="⚠️ Lyrics không có timestamp nên không thể canh theo nhạc.",
                )
            if i is None or i < 0:
                # Before the first cue: show what is coming rather than an empty panel.
                desc = f"*Next:* {timed[0][1]}"
            else:
                nxt = timed[i + 1][1] if i + 1 < total else ""
                desc = f"**{timed[i][1]}**\n\n*Next:* {nxt}" if nxt else f"**{timed[i][1]}**"
            e = discord.Embed(title="🎤 Sing-along", description=desc)
            if self.current:
                e.add_field(name="Track", value=self.current.title, inline=False)
            e.add_field(name="Time", value=_fmt_ms(pos), inline=True)
            shown_no = (i + 1) if (i is not None and i >= 0) else 0
            e.add_field(name="Dòng", value=f"{shown_no}/{total}", inline=True)
            e.add_field(
                name="Filters",
                value=", ".join(self.filters) if self.filters else "none",
                inline=True,
            )
            e.set_footer(text="Auto lyrics" if want_auto else "Manual lyrics")
            return e

        pos0 = self.estimate_position_ms()
        idx0 = (bisect.bisect_right(starts, pos0) - 1) if (starts and pos0 is not None) else -1

        try:
            self._sing_message = await msg_channel.send(  # type: ignore
                embed=_sing_embed(idx0 if idx0 >= 0 else None, pos0)
            )
        except Exception:
            self._sing_message = None

        async def _runner():
            """Consumer side of the lyrics timeline: match cue timestamps against playback position.

            This is the synchronisation half of the two-track design -- the fetch runs on its own
            executor and produces a millisecond timeline, and this loop is the timer that walks it
            against `estimate_position_ms()`.

            Three things it has to get right that the previous version did not:

            * **Edit throttling.** It edited the message every time the current line changed, with
              only 0.7 s between checks. Auto-generated captions run 60-200 cues per song
              (measured: 60 on dQw4w9WgXcQ, 79 on kJQP7kiw5Fk) and they cluster in choruses, so
              that was 60-200 edits on one message -- a guaranteed 429. The throttle is a token
              bucket, which at the default capacity of 1 behaves as a plain minimum gap; see
              SING_EDIT_BURST for the measurement showing why a larger burst overdraws Discord's
              edit budget rather than helping. Halving the gap from 2.0 s to 1.0 s is what pays
              off: on a real transcript the 1.76 s minimum cue gap no longer collides with it.
              Lines superseded while the bucket is empty are dropped rather than queued, because
              a queued lyric arrives after the singer has moved on.
            * **Detection latency.** The loop no longer ticks on a fixed interval; it sleeps until
              the next cue's own deadline. A fixed tick puts an average error of half the interval
              on every line (0.7 s tick -> up to 700 ms late, larger than the truncation error the
              millisecond conversion removed). Sleeping to the deadline makes detection near-exact
              *and* uses fewer wakeups, since far-apart cues no longer wake the loop 10x for
              nothing.
            * **Finding the next line.** `idx` used to be looked up *by timestamp value*, so two
              cues sharing a timestamp -- routine in LRC files with repeated lines -- resolved to
              the first one and "Next:" showed the line already on screen. bisect over the sorted
              starts gives the real index, in O(log n), and handles /seek backwards for free.
            """
            try:
                # Untimed entries cannot be placed on the timeline; both producers auto-time when
                # they have nothing, so anything still None here is genuinely unplaceable. The
                # sorted timeline (`timed`/`starts`/`total`) is built by start_sing above, so the
                # opening message and this loop render from exactly the same data.
                if not timed:
                    if self._sing_message:
                        try:
                            await self._sing_message.edit(embed=_sing_embed(None, None))
                        except Exception:
                            pass
                    return

                shown = idx0                   # the opening message already painted this line
                pending: Optional[int] = None  # index waiting for the throttle to open
                tokens = float(SING_EDIT_BURST)
                last_refill = time.monotonic()

                while self._sing_running:
                    pos = self.estimate_position_ms()
                    if pos is None:
                        # Not playing yet, or between tracks. Re-check on the poll floor rather
                        # than the old flat 0.5 s, which was up to half a second of dead time
                        # right at the start -- precisely when the first cue lands.
                        await asyncio.sleep(SING_POLL_INTERVAL)
                        continue

                    # bisect_right - 1 == index of the last cue that has already started.
                    idx = bisect.bisect_right(starts, pos) - 1
                    if idx >= 0 and idx != shown:
                        pending = idx

                    now = time.monotonic()
                    if now > last_refill:
                        # Refill one token per SING_EDIT_MIN_INTERVAL, capped at SING_EDIT_BURST.
                        tokens = min(
                            float(SING_EDIT_BURST),
                            tokens + (now - last_refill) / SING_EDIT_MIN_INTERVAL,
                        )
                        last_refill = now

                    if pending is not None and tokens >= 1.0:
                        i, pending = pending, None
                        shown = i
                        tokens -= 1.0
                        if self._sing_message:
                            try:
                                await self._sing_message.edit(embed=_sing_embed(i, pos))
                            except discord.HTTPException as e:
                                # 429/5xx: empty the bucket so the next attempt is a full
                                # interval away instead of retrying on the next tick and
                                # deepening the rate limit.
                                log.debug("sing-along edit failed (%s); backing off", e)
                                tokens = 0.0
                                last_refill = time.monotonic()
                            except Exception:
                                pass

                    # Sleep to the next cue's deadline. Clamped below by SING_POLL_INTERVAL so a
                    # cluster of same-timestamp cues cannot spin, and above by 1 s so /seek,
                    # /pause and a track change are still noticed promptly.
                    nxt_i = bisect.bisect_right(starts, pos)
                    wait = ((starts[nxt_i] - pos) / 1000.0) if nxt_i < total else 1.0
                    if pending is not None:
                        # A line is already waiting on the throttle: wake when a token is due.
                        wait = min(wait, max(0.0, (1.0 - tokens) * SING_EDIT_MIN_INTERVAL))
                    await asyncio.sleep(min(max(wait, SING_POLL_INTERVAL), 1.0))
            except asyncio.CancelledError:
                return
            except Exception:
                log.debug("sing-along runner stopped", exc_info=True)
                return

        self._sing_task = asyncio.create_task(_runner())
    async def connect(self, channel: discord.VoiceChannel) -> discord.VoiceClient:
        """Connect (or move) to voice and try to raise the channel bitrate when possible."""
        async with self._voice_lock:
            self.last_voice_channel_id = channel.id
            vc = self.voice()

            # The channel bitrate is a hard ceiling on what Discord will carry, so it also caps
            # what the Opus encoder can usefully be set to (see _opus_kwargs). Requires Manage
            # Channel; VOICE_BITRATE_BOOST=0 leaves the user's channel alone entirely.
            if VOICE_BITRATE_BOOST:
                try:
                    limit = channel.guild.bitrate_limit
                    want = VOICE_BITRATE_TARGET or limit
                    target = int(min(max(channel.bitrate, want), limit))
                    if target != channel.bitrate:
                        await channel.edit(bitrate=target)
                        log.info(
                            "Raised voice bitrate %s -> %s bps (guild limit %s)",
                            channel.bitrate, target, limit,
                        )
                except discord.Forbidden:
                    log.debug("No permission to raise voice bitrate")
                except Exception as e:
                    log.debug("Bitrate raise failed: %s", e)

            if vc and vc.channel and vc.channel.id == channel.id and vc.is_connected():
                return vc
            if vc and vc.is_connected():
                await vc.move_to(channel)
                return vc
            return await channel.connect(cls=MusicVoiceClient, self_deaf=True)

    def _check_voice_output(self, vc: discord.VoiceClient) -> None:
        member = self.guild.me
        if member is None:
            return
        channel = vc.channel
        voice = member.voice
        if voice and voice.channel == channel and (voice.mute or voice.self_mute or voice.suppress):
            raise VoiceOutputBlocked(tr(self.guild.id, "voice_output_muted"))
        if not channel.permissions_for(member).speak:
            raise VoiceOutputBlocked(tr(self.guild.id, "voice_output_no_speak"))

    async def _ready_voice_connection(self, vc: MusicVoiceClient) -> MusicVoiceConnection:
        self._check_voice_output(vc)
        connection = vc._connection
        # The voice handshake can finish before Discord's end-to-end encryption is ready.
        deadline = time.monotonic() + 5.0
        while connection.dave_protocol_version and not connection.can_encrypt:
            if time.monotonic() >= deadline:
                async with self._voice_lock:
                    if connection.can_encrypt or not connection.dave_protocol_version:
                        return connection
                    if vc is self.voice():
                        log.warning("Discord voice encryption did not become ready (protocol=%s); reconnecting on retry",
                                    connection.dave_protocol_version)
                        self.mark_intentional_disconnect()
                        await vc.disconnect(force=True)
                raise VoiceEncryptionTimeout("Discord voice encryption did not become ready")
            await asyncio.sleep(0.05)
        return connection

    def _opus_kwargs(self, vc: discord.VoiceClient) -> Dict[str, Any]:
        """Encoder settings for VoiceClient.play().

        Without these, discord.py builds the encoder from its own defaults -- bitrate=128,
        fec=True, expected_packet_loss=0.15 -- and that last pair measured 12.07 dB worse than
        the same bitrate with loss robustness off. See the OPUS_* block near the audio config
        for the full measurement table.

        The bitrate is taken from the voice channel rather than hardcoded, because the channel
        bitrate is what Discord will actually carry: asking the encoder for 510 kbps on a 64 kbps
        channel just produces packets that get dropped.
        """
        kbps = OPUS_BITRATE_KBPS
        if kbps <= 0:
            ch = getattr(vc, "channel", None)
            ch_bps = getattr(ch, "bitrate", None)
            kbps = int(ch_bps // 1000) if isinstance(ch_bps, int) and ch_bps > 0 else 128
            kbps = min(kbps, OPUS_BITRATE_CAP_KBPS)
        kbps = int(clamp(kbps, 16, 512))  # discord.py raises outside this range

        kw: Dict[str, Any] = {
            "application": "audio",
            "bitrate": kbps,
            "bandwidth": OPUS_BANDWIDTH,
            "signal_type": OPUS_SIGNAL_TYPE,
            "fec": OPUS_FEC,
        }
        # discord.py only forwards expected_packet_loss when fec is on, and rejects 0.
        if OPUS_FEC:
            kw["expected_packet_loss"] = OPUS_PACKET_LOSS_PERCENT / 100.0
        return kw

    def _play_source(self, vc: discord.VoiceClient, source: discord.AudioSource, after) -> None:
        """vc.play() with our encoder settings, degrading to plain play() if they are refused.

        The encoder kwargs are validated by discord.py (bitrate range, signal-type name), and a
        bad OPUS_* env value would otherwise turn into "the bot never plays anything".
        """
        try:
            vc.play(source, after=after, **self._opus_kwargs(vc))
            return
        except (ValueError, TypeError) as e:
            log.error("Opus encoder settings rejected (%s); playing with discord.py defaults.", e)
        vc.play(source, after=after)

    def _ffmpeg_before_opts(self, seek: int = 0, headers: Optional[Dict[str, str]] = None) -> str:
        """FFmpeg *input* options. Only used for http(s) sources (see _play).

        The -reconnect* flags come from ffmpeg_http_reconnect_flags(), which asks the build
        which ones it actually has. They used to be disabled outright to dodge "Option
        reconnect not found." -- but that error only happens when they are handed to a
        non-http input, and the cost of leaving them off is that any momentary TCP stall ends
        the track early and looks like a spontaneous skip.

        `headers` are the ones yt-dlp attached to the format it picked; passing them keeps
        ffmpeg's request identical to the one that was probed.

        For long streams (1h+), the previous -analyzeduration 5M -probesize 10M caused
        progressively worse latency and memory buildup: ffmpeg buffers and scans up to those
        byte counts at startup. Keep these options valid for ordinary HTTP audio as well as
        manifests: HLS demuxer and MP4 muxer options do not belong to this common input path.
        """
        parts: List[str] = []
        cpu = ffmpeg_cpu_flags()
        if cpu:
            parts.append(cpu)
        reconnect = ffmpeg_http_reconnect_flags()
        if reconnect:
            parts.append(reconnect)
        header_flags = ffmpeg_header_flags(headers)
        if header_flags:
            parts.append(header_flags)
        parts += [
            # Cap on a stalled read, so a dead socket surfaces as an error the reconnect
            # logic can act on instead of hanging the track forever.
            "-rw_timeout 20000000",
            # Reduced from 5M/10M: for 1h+ streams the high analyze limits caused memory
            # buildup and gradual slowdown. 2M/2M probes just enough for format detection
            # without buffering megabytes of long segments.
            "-analyzeduration 2M",
            "-probesize 2M",
            # Limit the packet queue for long streams.
            "-thread_queue_size 4096",
            "-fflags +genpts+igndts",
        ]
        base = " ".join(parts)
        if seek and seek > 0:
            # -ss before -i is the fast (input) seek; ffmpeg turns it into a Range request.
            return f"-ss {seek} {base}"
        return base

    def _ffmpeg_opts(self, *, pre_gain: float = 1.0) -> str:
        chain = build_filter_chain(self.filters, pre_gain=pre_gain)
        # discord.py expects raw PCM on stdout. It already appends `-loglevel warning`
        # itself, so we deliberately do not repeat it here.
        return f'-vn -af "{chain}"'
    async def _play(self, track: Track, *, seek: int = 0, playback_id: Optional[int] = None) -> None:
        """Resolve `track` and start audio. Raises if audio could not be started.

        `playback_id` is the session token minted by player_loop before it called us; the
        after-callback carries it so only the callback of *this* source can report the end of
        *this* track. When called without one (defensive; the loop always passes it) a fresh
        session is minted here.

        Contract with player_loop: either audio is playing when this returns, or it raises.
        The old version had a third outcome -- returning normally with nothing playing -- which
        is what parked the loop forever.
        """

        async with self._play_lock:
            vc = self.voice()
            if not vc or not vc.is_connected():
                # Try reconnect...
                ch_id = getattr(self, "last_voice_channel_id", None)
                if ch_id and self.guild:
                    ch = self.guild.get_channel(ch_id)
                    if isinstance(ch, discord.VoiceChannel):
                        try:
                            await self.connect(ch)
                        except Exception:
                            pass
                vc = self.voice()
            if not vc or not vc.is_connected():
                raise RuntimeError("Not connected")

            self._check_voice_output(vc)

            # Decide audio input: cache (fast) -> stream (fallback)
            audio_input: Optional[str] = None
            cache_entry: Optional[dict] = None
            # Headers for the remote branch only; a cache hit is a local file.
            stream_headers: Optional[Dict[str, str]] = None

            # Retry with the stream if the previous attempt failed to start from disk.
            if audio_cache and self._play_failures == 0:
                try:
                    cache_entry = await audio_cache.get(track.webpage_url)
                    if cache_entry:
                        audio_input = cache_entry.get("path")
                        log.info("Cache hit: %s", track.title)
                        metrics.bump("cache_hits")
                except Exception as e:
                    log.debug("Audio cache get failed: %s", e)

                # Cache miss: either block for cache or cache in background
                if not audio_input:
                    metrics.bump("cache_misses")
                    if CACHE_BLOCKING_FIRST:
                        try:
                            audio_input = await audio_cache.ensure_cached(track.webpage_url)
                        except Exception:
                            audio_input = None
                    else:
                        # Do NOT prefetch here (would trigger extra yt-dlp calls).
                        # We'll prefetch after we already resolved a stream URL.
                        pass

            if audio_input and cache_entry:
                # Fill missing metadata from cache index
                if not track.channel:
                    track.channel = track_channel(cache_entry)
                if not track.thumbnail and cache_entry.get("thumbnail"):
                    track.thumbnail = cache_entry.get("thumbnail")
                if not track.duration and cache_entry.get("duration"):
                    track.duration = cache_entry.get("duration")

            # Stream fallback (original behavior)
            if not audio_input:
                stream_url, info = await ytdlp_get_stream_url(track.webpage_url)

                # Update metadata when resolving from a keyword query / flat result
                try:
                    if info:
                        if not track.channel:
                            track.channel = track_channel(info)
                        if (not track.id) and info.get("id"):
                            track.id = info.get("id")
                        if info.get("title") and (not track.title or str(track.title).startswith("🔎") or str(track.title).strip().lower() in ("unknown title", "unknown")):
                            track.title = info.get("title")

                        cur_url = str(track.webpage_url or "")
                        new_url = info.get("webpage_url") or info.get("original_url") or None
                        if new_url and (not cur_url.startswith(("http://", "https://")) or cur_url.startswith(("ytsearch", "scsearch", "soundcloud:"))):
                            track.webpage_url = str(new_url)

                        if not track.thumbnail and info.get("thumbnail"):
                            track.thumbnail = info.get("thumbnail")
                        if not track.duration and info.get("duration"):
                            track.duration = info.get("duration")

                        # Save to local cache for faster future lookups
                        if track.id and track.title and track.webpage_url:
                            try:
                                cache_put_track(
                                    CachedTrack(
                                        id=track.id,
                                        title=track.title,
                                        webpage_url=track.webpage_url,
                                        duration=track.duration,
                                        thumbnail=track.thumbnail,
                                        channel=track.channel,
                                    )
                                )
                            except Exception:
                                pass
                except Exception:
                    # non-fatal; keep going
                    if not track.thumbnail and isinstance(info, dict) and info.get("thumbnail"):
                        track.thumbnail = info.get("thumbnail")
                    if not track.duration and isinstance(info, dict) and info.get("duration"):
                        track.duration = info.get("duration")

                audio_input = stream_url
                if isinstance(info, dict):
                    hdrs = info.get("http_headers")
                    if isinstance(hdrs, dict):
                        stream_headers = hdrs

                # Background cache after we already have the stream URL (avoids
                # doubling yt-dlp requests and helps prevent HTTP 429).
                if audio_cache and seek == 0 and not CACHE_BLOCKING_FIRST and os.getenv("AUDIO_CACHE_BG", "1") == "1":
                    spawn_bg(
                        audio_cache.ensure_cached(track.webpage_url, stream_url=stream_url, info=info),
                        name=f"cache_bg:{self.guild.id}",
                    )

            # Keep the resolved local path or HTTP input across DAVE recovery.
            channel = vc.channel
            reconnected = False
            try:
                connection = await self._ready_voice_connection(vc)
            except VoiceEncryptionTimeout:
                try:
                    vc = await self.connect(channel)
                    reconnected = True
                except (discord.DiscordException, OSError, asyncio.TimeoutError) as exc:
                    raise VoiceEncryptionTimeout("Discord voice reconnect failed") from exc
                connection = await self._ready_voice_connection(vc)
            packets_before_start = vc.audio_packets_sent

            # FFmpeg opts (seek/reconnect)
            is_remote = bool(audio_input and audio_input.startswith(("http://", "https://")))
            if is_remote:
                before_opts = self._ffmpeg_before_opts(seek, headers=stream_headers)
            else:
                # A cache hit is a local file: no reconnect/header flags apply, but the thread
                # budget does -- this is the branch that runs most often once the cache warms.
                local = [f"-ss {seek}"] if (seek and seek > 0) else []
                local += ffmpeg_cpu_args()
                before_opts = " ".join(local)

            # Split the requested gain between the two places it can be applied.
            #
            # Boost (>100%) must happen INSIDE the ffmpeg graph, ahead of FINAL_LIMITER, so
            # the limiter can catch the peaks it creates. PCMVolumeTransformer sits after the
            # graph and scales 16-bit samples with nothing downstream to stop them wrapping.
            # Attenuation (<=100%) is free either way, so it goes to the transformer, which
            # can be changed live without re-spawning ffmpeg.
            #
            # _baked_pre_gain records what actually went into the chain, because it cannot be
            # changed afterwards. set_volume() needs it to work out the residual factor -- see
            # the double-gain note there.
            pre_gain = self.volume if self.volume > 1.0 else 1.0
            post_vol = self.volume if self.volume <= 1.0 else 1.0
            self._baked_pre_gain = pre_gain

            source = discord.PCMVolumeTransformer(
                discord.FFmpegPCMAudio(
                    audio_input,
                    executable=FFMPEG_PATH,
                    before_options=before_opts,
                    options=self._ffmpeg_opts(pre_gain=pre_gain),
                ),
                volume=post_vol,
            )

            self._seek_offset = int(seek or 0)
            self._track_started_monotonic = None
            self._paused_at_monotonic = None
            self._paused_total = 0.0
            # A new source means a new AudioPlayer, whose loops counter starts at 0. Clearing
            # this before _play_source, not after, keeps the window where the old track's frame
            # count could still be read closed.
            self._reset_frame_clock()

            # Mint (or adopt) the playback session token. Everything downstream compares against
            # self._playback_id, so retiring a session is a single atomic act on the event loop.
            pid = playback_id if playback_id is not None else self._invalidate_playback()

            def _after(err: Optional[Exception]) -> None:
                # PCMVolumeTransformer does not expose the wrapped FFmpeg process error.
                err = err or getattr(source.original, "_current_error", None)
                # Runs on the AudioPlayer *thread*, so nothing here may touch loop state
                # directly. The id comparison is deferred into the loop callback together with
                # the set(), which makes check-and-set atomic with respect to
                # _invalidate_playback(): a callback from a retired source can neither race a
                # clear() nor set the event afterwards. Those two windows are how the old code
                # both lost end-of-track signals and leaked them into the following track.
                if err:
                    log.warning("Playback error guild=%s: %s", self.guild.id, err)

                def _signal() -> None:
                    if pid != self._playback_id:
                        log.debug(
                            "guild=%s dropping after-callback of retired session %s (now %s)",
                            self.guild.id, pid, self._playback_id,
                        )
                        return
                    self._end_reason = "error" if err else "finished"
                    self._next_event.set()

                try:
                    self.bot.loop.call_soon_threadsafe(_signal)
                except RuntimeError:
                    pass  # event loop already closed (shutdown) -- nothing left to notify

            started = False
            try:
                self._play_source(vc, source, _after)
                started = True
            except Exception as e:
                if reconnected:
                    source.cleanup()
                    raise VoiceOutputBlocked(tr(self.guild.id, "player_err_voice")) from e
                # Voice may be in a weird state; attempt reconnect once
                log.warning("play_source failed guild=%s: %r -- trying to reconnect", self.guild.id, e)
                try:
                    if vc.is_connected():
                        # We are about to rejoin ourselves two lines below; the auto-resume in
                        # on_voice_state_update must not race this path.
                        self.mark_intentional_disconnect()
                        await vc.disconnect(force=True)
                except Exception:
                    pass
                ch_id = getattr(self, "last_voice_channel_id", None)
                ch = self.guild.get_channel(ch_id) if (ch_id and self.guild) else None
                if isinstance(ch, discord.VoiceChannel):
                    try:
                        await self.connect(ch)
                    except Exception as e2:
                        log.warning("voice reconnect failed guild=%s: %r", self.guild.id, e2)
                    vc = self.voice()
                    if vc and vc.is_connected():
                        try:
                            connection = await self._ready_voice_connection(vc)
                            packets_before_start = vc.audio_packets_sent
                            self._play_source(vc, source, _after)
                            started = True
                        except (Exception, asyncio.CancelledError):
                            source.cleanup()
                            raise

            if not started:
                # This is the branch the old code did not have. When last_voice_channel_id was
                # unset (or pointed at a deleted channel) it fell out of the except block having
                # neither started audio nor raised, and player_loop then waited forever for an
                # after-callback that could never come. Raising hands control to the state
                # machine, which reports the failure and moves to the next track.
                try:
                    source.cleanup()
                except Exception:
                    pass
                raise RuntimeError("Not connected")

            # VoiceClient.play() only starts a thread. Verify the local UDP socket
            # accepted a song packet before announcing playback.
            deadline = time.monotonic() + 25.0
            try:
                while vc.audio_packets_sent == packets_before_start:
                    ended = self._next_event.is_set()
                    if ended or time.monotonic() >= deadline:
                        if connection.last_send_error:
                            raise RuntimeError(
                                "Could not send audio packets to Discord over UDP"
                            ) from connection.last_send_error
                        if ended:
                            raise RuntimeError("Audio ended before Discord voice playback started")
                        raise RuntimeError("Discord voice playback did not start within 25 seconds")
                    await asyncio.sleep(0.05)
            except (RuntimeError, asyncio.CancelledError):
                if pid == self._playback_id:
                    self._invalidate_playback()
                    self._kill_audio()
                raise
            self._track_started_monotonic = time.monotonic()
            self.last_voice_failure = None
            log.info("Audio started guild=%s source=%s", self.guild.id, "HTTP" if is_remote else "local")
            metrics.bump("tracks_played")
            self.note_voice_healthy()

            # The lyrics half of the two-track design: fetch runs concurrently with playback so
            # /sing has an answer waiting instead of blocking the user on network I/O.
            self._prefetch_lyrics(track)

            # Panel edit + now-playing announcement are Discord API round-trips, and they are
            # now fire-and-forget. Awaiting them here is what turned a transient 429/5xx from
            # Discord into a "playback failed" for a track that was already audible: the
            # HTTPException propagated out of _play(), player_loop logged it and continued with
            # self.current still set, and from then on the loop was parked. UI problems must
            # never be able to interrupt audio.
            spawn_bg(self._publish_now_playing(), name=f"nowplaying:{self.guild.id}")

            # Prefetch next track while current is playing (optional)
            if audio_cache and CACHE_PREFETCH:
                nxt = self.queue[0] if self.queue else None
                if nxt and getattr(nxt, "webpage_url", None):
                    spawn_bg(
                        audio_cache.ensure_cached(nxt.webpage_url),
                        name=f"cache_prefetch:{self.guild.id}",
                    )

            # Warm the *next* track's lyrics too, mirroring the audio prefetch above. Without
            # this, /sing straight after /skip pays the full fetch -- the one moment the user is
            # most likely to be waiting on it.
            if LYRICS_PREFETCH:
                try:
                    prev_next = self._lyrics_prefetch_next
                    if prev_next and not prev_next.done():
                        prev_next.cancel()
                    nxt = self.queue[0] if self.queue else None
                    self._lyrics_prefetch_next = (
                        spawn_bg(self._prefetch_lyrics_next(nxt), name=f"lyrics_next:{self.guild.id}")
                        if nxt is not None else None
                    )
                except Exception:
                    pass

    async def _prefetch_lyrics_next(self, track: Track) -> None:
        """Warm the lyrics cache for the *upcoming* track. Never raises.

        Separate from _prefetch_lyrics because that one owns the `_lyrics_prefetch` slot and
        cancels whatever was there -- pointing it at the next track would cancel the current
        track's fetch, which is the one /sing needs first. This is fire-and-forget with no slot,
        and it runs after the current track's fetch has already been given a head start.
        """
        try:
            await lyrics_fetcher.fetch_legal(track)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log.debug("next-track lyrics prefetch failed: %s", e)

    def _prefetch_lyrics(self, track: Track) -> None:
        """Warm the lyrics cache for `track` in the background. Never raises.

        This is the "second thread" of the split: audio extraction and playback are already
        running by the time this is called, and the caption fetch (measured ~200 ms on the fast
        path, ~1.3 s when it has to fall back to the library's watch-page scrape) proceeds
        alongside them on _LYRICS_EXECUTOR. By the time anyone presses 🎤, fetch_legal() is a
        dict lookup.

        There is deliberately no result attribute to read: the task writes into
        LegalLyricsFetcher._cache, which is keyed by track identity, so a slow fetch that lands
        after the song changed cannot be picked up as the *next* song's lyrics. _lyrics_prefetch
        exists only so the previous track's in-flight fetch can be cancelled.
        """
        if not LYRICS_PREFETCH:
            return
        key = getattr(track, "id", None) or getattr(track, "webpage_url", None) or getattr(track, "title", None)
        if not key:
            return
        prev = self._lyrics_prefetch
        if prev and not prev.done():
            if self._lyrics_prefetch_key == key:
                return  # same track (repeat-one, seek, filter change) -- already in flight
            prev.cancel()

        async def _run() -> None:
            try:
                res = await lyrics_fetcher.fetch_legal(track)
                n = len((res or {}).get("lines") or [])
                log.debug("Lyrics prefetch %s: source=%s lines=%d",
                          key, (res or {}).get("source"), n)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                log.debug("Lyrics prefetch failed for %s: %s", key, e)

        self._lyrics_prefetch_key = key
        self._lyrics_prefetch = asyncio.create_task(_run())
    async def _announce_now_playing(self) -> None:
        gs = GuildSettings.get(self.guild.id)
        ch = None
        if gs.request_channel_id:
            c = self.guild.get_channel(gs.request_channel_id)
            if isinstance(c, (discord.TextChannel, discord.Thread)):
                ch = c
        if not ch and self.last_text_channel_id:
            c = self.guild.get_channel(self.last_text_channel_id)
            if isinstance(c, (discord.TextChannel, discord.Thread)):
                ch = c
        if not ch:
            return
        if not self.current:
            return

        # If the panel already lives in this channel, that *is* the announcement:
        # editing it is enough, and a second message would only bury it.
        if self.panel_message_id and self.panel_channel_id == ch.id:
            await self.update_panel_message()
            if self.panel_message_id:
                return

        # Otherwise reuse our own previous announcement in this channel. _play runs
        # again on seek / restart / filter change / every repeat-one iteration, so
        # sending a new message here is what used to push the old one out of view.
        if self._np_message is not None and self._np_channel_id == ch.id:
            try:
                self._np_message = await deliver_music_panel(
                    self._np_message.edit, self, message=self._np_message,
                )
                return
            except discord.NotFound:
                self._np_message = None
                self._np_channel_id = None
            except Exception:
                # Transient failure: keep the pointer, skip this update. Spamming a
                # replacement message on every hiccup is the thing we are avoiding.
                return

        try:
            msg = await deliver_music_panel(ch.send, self)
        except Exception:
            return
        self._np_message = msg
        self._np_channel_id = msg.channel.id


    async def _announce_error(self, message: str) -> None:
        """Send a user-facing playback error to the request channel / last channel."""
        gs = GuildSettings.get(self.guild.id)
        ch = None
        if gs.request_channel_id:
            c = self.guild.get_channel(gs.request_channel_id)
            if isinstance(c, (discord.TextChannel, discord.Thread)):
                ch = c
        if not ch and self.last_text_channel_id:
            c = self.guild.get_channel(self.last_text_channel_id)
            if isinstance(c, (discord.TextChannel, discord.Thread)):
                ch = c
        if not ch:
            return

        # Keep it short; logs contain full detail
        e = discord.Embed(title="⚠️ Không thể phát bài này", description=message[:1800], color=discord.Color.orange())

        # Extra hint when cookies are missing
        if "cookies.txt" in message.lower() or "anti-bot" in message.lower() or "xác thực" in message.lower():
            e.add_field(
                name="Cách xử lý nhanh",
                value=(
                    "1) Xuất **cookies.txt** từ trình duyệt (YouTube đăng nhập) và upload lên server (cùng thư mục bot)\n"
                    "2) Đặt biến môi trường `YTDLP_COOKIES_FILE=cookies.txt` (nếu cần)\n"
                    "3) Nếu vẫn lỗi: đổi IP/server hoặc tắt VPN"
                ),
                inline=False,
            )
        try:
            await ch.send(embed=e)
        except Exception:
            pass

    def _notice_channel(self) -> Optional[Any]:
        """The text channel status messages belong in: request channel, else last used."""
        gs = GuildSettings.get(self.guild.id)
        if gs.request_channel_id:
            c = self.guild.get_channel(gs.request_channel_id)
            if isinstance(c, (discord.TextChannel, discord.Thread)):
                return c
        if self.last_text_channel_id:
            c = self.guild.get_channel(self.last_text_channel_id)
            if isinstance(c, (discord.TextChannel, discord.Thread)):
                return c
        return None

    async def _announce_notice(
        self, message: str, *, color: Optional[discord.Color] = None
    ) -> None:
        """Send a neutral status message (B1). Never raises.

        Separate from _announce_error because that one is titled "Không thể phát bài này" and
        appends the cookie how-to whenever it spots the word "xác thực". A successful resume is
        not a playback failure, and telling the owner to export cookies because voice blipped
        would be actively misleading.
        """
        ch = self._notice_channel()
        if ch is None:
            return
        e = discord.Embed(
            description=message[:1800],
            color=color if color is not None else discord.Color.blurple(),
        )
        try:
            await ch.send(embed=e)
        except Exception as ex:
            log.debug("notice send failed guild=%s: %r", self.guild.id, ex)

    async def _safe_announce_notice(
        self, message: str, *, color: Optional[discord.Color] = None
    ) -> None:
        try:
            await self._announce_notice(message, color=color)
        except Exception as e:
            log.debug("notice announce failed guild=%s: %r", self.guild.id, e)

    def remember_panel(self, msg: discord.Message) -> None:
        """Point the panel at `msg`. Every place that creates a panel goes through here."""
        self._panel_message = msg
        self.panel_channel_id = msg.channel.id
        self.panel_message_id = msg.id

    def forget_panel(self) -> None:
        """Called when Discord says the panel message no longer exists (404)."""
        self._panel_message = None
        self.panel_channel_id = None
        self.panel_message_id = None

    def adopt_panel(self, msg: discord.Message) -> None:
        """Make `msg` the live panel unless it already has a role.

        A panel posted before the last restart is not in any of our pointers, so
        pressing a button on it would refresh it once and then go stale again.
        Adopting it on first interaction keeps the message the user is actually
        looking at as the one that receives updates.
        """
        if msg.flags.ephemeral:
            return
        if self._np_message is not None and msg.id == self._np_message.id:
            self._np_message = msg
            return
        self.remember_panel(msg)

    async def update_panel_message(self, *, force: bool = False) -> None:
        """Request a panel refresh, coalescing bursts into one Discord edit (B1).

        Every caller keeps the same `await st.update_panel_message()` shape, but this no longer
        maps 1:1 onto an HTTP request. Discord's edit bucket is 5 requests / 5 s per channel and
        the bot has ~30 call sites, several of which fire together: a track change alone triggers
        one from the player loop and one from the now-playing announcement. A 429 there is not
        cosmetic -- it delays every later edit on that channel, so the panel freezes exactly when
        the user is pressing buttons.

        The first edit in a quiet period goes out immediately (the common case, and the one the
        user is watching). Anything within PANEL_EDIT_MIN_INTERVAL of it sets the dirty flag and
        leaves; a single flusher task sends one edit at the end of the window with whatever the
        final state is. Callers do not wait for that -- the panel is UI, and the deadlock this
        whole part is about was caused by awaiting Discord on the playback path.

        `force=True` bypasses the guard for the rare caller that must see the edit applied
        before it returns.
        """
        if not (self.panel_channel_id and self.panel_message_id):
            return

        self._panel_dirty = True

        if force or PANEL_EDIT_MIN_INTERVAL <= 0:
            await self._flush_panel()
            return

        wait = PANEL_EDIT_MIN_INTERVAL - (time.monotonic() - self._panel_last_edit)
        if wait <= 0:
            await self._flush_panel()
            return

        if self._panel_flush_task is not None and not self._panel_flush_task.done():
            # A flusher is already scheduled; it will pick up the dirty flag we just set.
            metrics.bump("panel_edits_saved")
            return
        self._panel_flush_task = spawn_bg(
            self._panel_flush_later(wait), name=f"panel_flush:{self.guild.id}"
        )
        if self._panel_flush_task is None:
            # No running loop (only reachable outside the bot, e.g. in tests): do it inline
            # rather than dropping the update.
            await self._flush_panel()

    async def _panel_flush_later(self, delay: float) -> None:
        try:
            await asyncio.sleep(delay)
        except asyncio.CancelledError:
            return
        if self._panel_dirty:
            await self._flush_panel()

    async def _flush_panel(self) -> None:
        """Send one panel edit now. Stamps the clock first so a slow edit still spaces them."""
        self._panel_dirty = False
        self._panel_last_edit = time.monotonic()
        metrics.bump("panel_edits")
        await self._edit_panel_message()

    async def _edit_panel_message(self) -> None:
        # edit pinned panel message if we have one
        if not (self.panel_channel_id and self.panel_message_id):
            return
        msg = self._panel_message
        if msg is None or msg.id != self.panel_message_id:
            ch = self.guild.get_channel(self.panel_channel_id)
            if not isinstance(ch, (discord.TextChannel, discord.Thread)):
                return
            try:
                msg = await ch.fetch_message(self.panel_message_id)
            except discord.NotFound:
                # Deleted. Clear the pointer so a later announce can post a fresh
                # panel instead of this failing silently forever.
                self.forget_panel()
                return
            except Exception:
                return
            self._panel_message = msg
        try:
            updated = await deliver_music_panel(msg.edit, self, message=msg)
            if self.panel_message_id == msg.id:
                self._panel_message = updated
        except discord.NotFound:
            self.forget_panel()
        except discord.HTTPException as e:
            if getattr(e, "status", None) == 429:
                # We lost the race anyway. Push the window into the future so the next flush does
                # not walk straight back into the same bucket, and re-arm: the panel must still
                # end up showing the current state.
                retry = min(30.0, max(0.5, float(getattr(e, "retry_after", 0.0) or PANEL_EDIT_MIN_INTERVAL)))
                self._panel_last_edit = time.monotonic() + retry
                self._panel_dirty = True
                self._panel_flush_task = spawn_bg(
                    self._panel_flush_later(retry), name=f"panel_retry:{self.guild.id}"
                )
                log.warning("Panel edit rate-limited guild=%s; retrying in %.1fs", self.guild.id, retry)
        except Exception:
            pass

    async def set_sleep(self, minutes: int) -> None:
        # minutes=0 to cancel
        if self._sleep_task and not self._sleep_task.done():
            self._sleep_task.cancel()
        self._sleep_task = None
        if minutes <= 0:
            return

        async def _job():
            try:
                await asyncio.sleep(minutes * 60)
                await self.stop()
            except asyncio.CancelledError:
                return
            except Exception:
                return

        self._sleep_task = self.bot.loop.create_task(_job())

    async def stop(self) -> None:
        """Stop playback, clear the queue and leave the voice channel.

        Four differences from the version that could not break the deadlock:
        * the audio is killed unconditionally (see _kill_audio) instead of only when
          vc.is_playing()/is_paused() -- during the deadlock both were False, which is exactly
          why /stop appeared to do nothing;
        * a STOP command is posted, so a loop parked in PLAYING (or mid-resolve) wakes up and
          acts on it instead of sleeping on an event nobody will ever set;
        * _stop_requested is no longer set *and* cleared inside this function. It is cleared by
          player_loop once it has acted, so a parked loop can actually observe it;
        * self._lock is not taken, so /stop stays responsive even while _play() is deep in a
          yt-dlp 429 backoff that can last minutes (review finding C1).
        """
        self._stop_requested = True
        self.queue.clear()
        self._manual_replay = False
        self._manual_seek_to = None
        self._skip_requested = False
        # Retire the session before killing the audio: the dying source's callback must not be
        # read as "the track finished normally".
        self._invalidate_playback()
        self._kill_audio()
        self._submit(PlayerCmd.STOP)
        try:
            await self.stop_sing()
        except Exception as e:
            log.debug("stop_sing failed guild=%s: %r", self.guild.id, e)
        vc = self.voice()
        if vc and vc.is_connected():
            self.mark_intentional_disconnect()
            try:
                await vc.disconnect(force=True)
            except Exception as e:
                log.debug("disconnect failed guild=%s: %r", self.guild.id, e)
        self.current = None
        await self._safe_panel_update()

    async def skip(self) -> None:
        """Skip the current track.

        vc.stop() remains the fast path -- the after-callback fires within about 20 ms and the
        loop advances -- but a SKIP command is posted as a backstop for the case that broke the
        bot: no live audio player, so no callback will ever arrive.

        The command is tagged with the current session id, so if the callback wins the race the
        now-redundant SKIP expires instead of skipping the *following* track as well. Because the
        callback can win, the *intent* is recorded separately in _skip_requested: otherwise the
        end would be classified as "finished" and repeat-one would replay the track the user was
        trying to escape.
        """
        self._skip_requested = True
        self._submit(PlayerCmd.SKIP, tag_session=True)
        self._kill_audio()


    async def cycle_repeat(self) -> None:
        """Cycle repeat mode: none -> one -> all -> none."""
        if self.repeat_mode == RepeatMode.NONE:
            self.repeat_mode = RepeatMode.ONE
        elif self.repeat_mode == RepeatMode.ONE:
            self.repeat_mode = RepeatMode.ALL
        else:
            self.repeat_mode = RepeatMode.NONE

    async def pause(self) -> None:
        vc = self.voice()
        if vc and vc.is_playing():
            vc.pause()
            self._paused_at_monotonic = time.monotonic()
        await self.update_panel_message()

    async def resume(self) -> None:
        vc = self.voice()
        if vc and vc.is_paused():
            vc.resume()
            if self._paused_at_monotonic is not None:
                self._paused_total += time.monotonic() - self._paused_at_monotonic
            self._paused_at_monotonic = None
        await self.update_panel_message()

    async def _replay_at(self, seconds: int) -> None:
        """Restart the current track at `seconds`. Shared by /seek, /restart and set_volume.

        The session is invalidated *before* the audio is killed. Otherwise the dying source's
        after-callback arrives looking like a normal end-of-track and the loop advances the
        queue instead of honouring the replay -- which is how seeking near the end of a song
        used to skip it.

        self._lock is gone here too (finding C1): these methods only set flags and stop the
        voice client, and taking the lock made them hang behind an in-flight extraction.
        """
        if not self.current:
            return
        seconds = max(0, int(seconds))
        self._manual_replay = True
        self._manual_seek_to = seconds
        self._invalidate_playback()
        self._kill_audio()
        self._submit(PlayerCmd.REPLAY, seconds)

    async def restart(self) -> None:
        await self._replay_at(0)

    async def set_volume(self, target: float) -> None:
        """Change playback volume, keeping exactly one effective gain stage.

        The bug this replaces: _play bakes `volume=<pre_gain>` into the ffmpeg chain for
        anything above 100%, and the old call sites then *also* assigned
        `source.volume = st.volume`. Both gains multiply, so a track started at 150% and
        nudged to 160% actually played at 1.5 x 1.6 = 2.4x -- past FINAL_LIMITER, in 16-bit
        PCM, so it clipped instead of being limited. The baked value cannot be edited while
        ffmpeg runs, so the transformer has to supply the *residual* factor, not the total.

        When the target needs more gain than the running chain baked in, no residual factor
        can produce it safely, so the track is re-started at its current position to compile a
        fresh chain. That costs a short gap, and only happens when crossing above the boost
        threshold mid-song.
        """
        target = clamp(float(target), 0.05, VOLUME_MAX)
        self.volume = target

        vc = self.voice()
        src = getattr(vc, "source", None) if vc else None
        if not isinstance(src, discord.PCMVolumeTransformer):
            return  # nothing playing; the value is stored and _play will bake it

        baked = self._baked_pre_gain if self._baked_pre_gain > 0 else 1.0
        residual = target / baked
        if residual <= 1.0:
            src.volume = residual
            return

        # residual > 1.0: would amplify after the limiter. Re-bake instead.
        pos = self.estimate_position()
        src.volume = 1.0  # keep it sane for the moment before the restart lands
        await self.seek(int(pos or 0))

    async def seek(self, seconds: int) -> None:
        await self._replay_at(seconds)

    # ======================================================================================
    # Player loop -- explicit state machine
    # ======================================================================================
    #
    # The old loop inferred its state from `self.current` and `vc.is_playing()`, and its only
    # way forward was `await self._next_event.wait()` with no timeout. Any exception it did not
    # explicitly catch (aiohttp, discord.HTTPException from the panel edit, an FFmpeg spawn
    # failure, voice websocket 4006/4014) landed in the outer `except Exception`, was logged,
    # and the loop continued -- with `self.current` still set and no audio playing. From then on
    # it took the "already playing, nothing to do" branch and waited forever for a callback that
    # no longer existed. /stop could not reach it, /play only appended to a list nobody read.
    #
    # Now the state is explicit, every wait has a timeout, and every transition is driven by one
    # of: a command from the queue, an end-of-track signal carrying a matching session id, or the
    # watchdog. There is no path that waits indefinitely.
    async def player_loop(self) -> None:
        await self.bot.wait_until_ready()
        self._set_state(PlayerLoopState.IDLE, reason="loop started")
        handlers = {
            PlayerLoopState.IDLE: self._state_idle,
            PlayerLoopState.RESOLVING: self._state_resolving,
            PlayerLoopState.PLAYING: self._state_playing,
            PlayerLoopState.ENDED: self._state_ended,
            PlayerLoopState.FAILED: self._state_failed,
        }
        while not self.bot.is_closed():
            handler = handlers.get(self.player_state)
            try:
                if handler is None:
                    log.error("Unknown player state %r guild=%s", self.player_state, self.guild.id)
                    self._set_state(PlayerLoopState.IDLE, reason="unknown state")
                    continue
                await handler()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                # Last line of defence. Unlike the old handler this does not leave the machine
                # believing a track is playing: it drops back to IDLE, so the next queued track
                # (or /play) still works instead of the bot needing a restart.
                log.exception(
                    "Player loop error guild=%s state=%s: %s", self.guild.id, self.player_state, e
                )
                await self._recover_to_idle("loop error")
                await asyncio.sleep(1.0)

    # ---- IDLE ---------------------------------------------------------------------------

    async def _state_idle(self) -> None:
        """Nothing is playing. Wait for work, honour commands, run the leave timer.

        The wait is on the command queue rather than asyncio.sleep(1.0), so /play starts a track
        immediately instead of up to a second later.
        """
        cmd = await self._next_command(PLAYER_IDLE_TICK)
        if cmd is not None:
            await self._handle_idle_command(cmd)
            if self.player_state != PlayerLoopState.IDLE:
                return

        if self._stop_requested:
            # A stop that landed while we were somewhere else; consume it here.
            await self._apply_stop()
            return

        if self._manual_replay and self.current:
            self._set_state(PlayerLoopState.RESOLVING, reason="pending replay")
            return

        vc = self.voice()
        connected = bool(vc and vc.is_connected())

        nxt = self._pick_from_queue()
        if nxt is None:
            # Autoplay only while connected -- matching the old behaviour, where the
            # "not connected and queue empty" guard kept /stop from immediately starting radio.
            if connected:
                nxt = await self._autoplay_pick()
        if nxt is None:
            await self._idle_tick()
            return

        self.current = nxt
        self._manual_replay = False
        self._manual_seek_to = None
        self._skip_requested = False
        self._idle_since = None
        self._play_failures = 0
        self._set_state(PlayerLoopState.RESOLVING, reason="next track")

    async def _handle_idle_command(self, cmd: PlayerCommand) -> None:
        if self._command_is_stale(cmd):
            return
        if cmd.kind == PlayerCmd.STOP:
            await self._apply_stop()
        elif cmd.kind in (PlayerCmd.SEEK, PlayerCmd.REPLAY):
            if self.current:
                self._manual_replay = True
                if cmd.payload is not None:
                    self._manual_seek_to = max(0, int(cmd.payload))
        elif cmd.kind == PlayerCmd.SKIP:
            # Nothing is playing, so a skip means "drop the replay we were about to do".
            self._manual_replay = False
            self._manual_seek_to = None
            self._skip_requested = False
            self.current = None
        # PlayerCmd.PLAY needs nothing: _state_idle checks the queue right after this.

    def _pick_from_queue(self) -> Optional[Track]:
        if not self.queue:
            return None
        if self.shuffle and len(self.queue) > 1:
            idx = random.randrange(len(self.queue))
            nxt = self.queue[idx]
            del self.queue[idx]
            return nxt
        return self.queue.popleft()

    async def _autoplay_pick(self) -> Optional[Track]:
        """Radio pick. Timed out and rate-limited, unlike the original.

        The old code re-ran this extraction on every one-second loop iteration whenever autoplay
        was on and the queue was empty, and awaited it with no timeout -- a hung lookup parked
        the loop. B2 replaces the seed with the real YouTube Mix playlist; this keeps the
        existing behaviour but bounded.
        """
        gs = GuildSettings.get(self.guild.id)
        if not (gs.autoplay and self.history):
            return None
        now = time.monotonic()
        if now < self._autoplay_retry_at:
            return None
        seed = self.history[-1].title
        try:
            info = await asyncio.wait_for(
                ytdlp_extract(f"{seed} mix", limit=1, allow_playlist=False),
                timeout=PLAYER_AUTOPLAY_TIMEOUT,
            )
            return Track.from_ytdlp_info(info, requester_id=None)
        except asyncio.TimeoutError:
            log.warning("Autoplay lookup timed out guild=%s", self.guild.id)
        except Exception as e:
            log.debug("Autoplay lookup failed guild=%s: %r", self.guild.id, e)
        self._autoplay_retry_at = time.monotonic() + PLAYER_AUTOPLAY_COOLDOWN
        return None

    async def _idle_tick(self) -> None:
        """Leave-timeout bookkeeping. The pacing is done by the queue wait in _state_idle."""
        gs = GuildSettings.get(self.guild.id)
        if gs.stay_247:
            self._idle_since = None
            return
        if self._idle_since is None:
            self._idle_since = time.time()
        if time.time() - self._idle_since <= gs.leave_timeout_sec:
            return
        vc = self.voice()
        if vc and vc.is_connected():
            self.mark_intentional_disconnect()
            try:
                await vc.disconnect(force=True)
            except Exception as e:
                log.debug("idle disconnect failed guild=%s: %r", self.guild.id, e)

    # ---- RESOLVING ----------------------------------------------------------------------

    async def _state_resolving(self) -> None:
        """Start `self.current`. _play() runs as a task so commands stay responsive.

        This is the fix for review finding C1 as well: the old loop held self._lock across
        `await self._play(...)`, and /stop, /seek and /restart all wanted the same lock, so they
        blocked for as long as extraction took -- up to minutes with yt-dlp's 429 backoff.
        Nothing is locked here; instead the play task is raced against the command queue.
        """
        track = self.current
        if track is None:
            self._set_state(PlayerLoopState.IDLE, reason="nothing to resolve")
            return

        seek_to = int(self._manual_seek_to or 0) if self._manual_replay else 0
        self._manual_replay = False
        self._manual_seek_to = None
        self._resolve_seek = seek_to

        pid = self._invalidate_playback()
        task = asyncio.create_task(
            self._play(track, seek=seek_to, playback_id=pid), name=f"play:{self.guild.id}"
        )
        if self.panel_message_id:
            spawn_bg(self._safe_panel_update(), name=f"panel_loading:{self.guild.id}")
        deadline = time.monotonic() + PLAYER_RESOLVE_HARD_LIMIT

        try:
            while not task.done():
                cmd = await self._race_command(task, timeout=PLAYER_RESOLVE_TIMEOUT)
                if cmd is not None:
                    if self._command_is_stale(cmd):
                        continue
                    if await self._handle_resolving_command(cmd, task):
                        return  # the handler owns the state now
                    continue
                if task.done():
                    break
                if time.monotonic() >= deadline:
                    log.error(
                        "Resolve exceeded %.0fs guild=%s track=%s -- abandoning",
                        PLAYER_RESOLVE_HARD_LIMIT, self.guild.id, getattr(track, "title", "?"),
                    )
                    await self._cancel_task(task)
                    await self._fail_current(asyncio.TimeoutError(), reason="resolve timeout")
                    return
        except asyncio.CancelledError:
            await self._cancel_task(task)
            raise

        if task.cancelled():
            await self._recover_to_idle("play task cancelled")
            return
        exc = task.exception()
        if exc is not None:
            await self._fail_current(exc)
            return

        # _play() returns after the first audio frame is handed to the voice client.
        self._play_failures = 0
        self._set_state(PlayerLoopState.PLAYING, reason="audio started")

    async def _handle_resolving_command(self, cmd: PlayerCommand, task: "asyncio.Task") -> bool:
        """Apply a command that arrived while resolving. True if the state was changed."""
        if cmd.kind == PlayerCmd.STOP:
            await self._cancel_task(task)
            await self._apply_stop()
            return True
        if cmd.kind == PlayerCmd.SKIP:
            await self._cancel_task(task)
            log.info("Skip during resolve guild=%s", self.guild.id)
            self._invalidate_playback()
            self._kill_audio()
            self.current = None
            self._skip_requested = False
            self._play_failures = 0
            self._set_state(PlayerLoopState.IDLE, reason="skipped while resolving")
            return True
        if cmd.kind in (PlayerCmd.SEEK, PlayerCmd.REPLAY):
            await self._cancel_task(task)
            self._manual_replay = True
            self._manual_seek_to = (
                max(0, int(cmd.payload)) if cmd.payload is not None else self._resolve_seek
            )
            self._skip_requested = False
            self._invalidate_playback()
            self._kill_audio()
            self._set_state(PlayerLoopState.RESOLVING, reason="seek while resolving")
            return True
        return False  # PLAY: already resolving, keep waiting

    # ---- PLAYING ------------------------------------------------------------------------

    async def _state_playing(self) -> None:
        """Wait for the track to end, for a command, or for the watchdog tick.

        This replaces the unbounded `await self._next_event.wait()`. Even if the end signal is
        lost entirely -- no AudioPlayer, no callback, a dead socket -- the wait returns after
        PLAYER_WATCHDOG_TICK seconds and the watchdog decides what to do.

        FIX for "stuck on old song": The previous race condition between the after-callback
        and a SKIP command could lose the SKIP. Now, after processing any state change, we
        drain any commands that arrived during the transition -- so a SKIP that arrived while
        the after-callback was firing is never dropped.
        """
        pid = self._playback_id
        waiter = asyncio.create_task(self._next_event.wait(), name=f"end_wait:{self.guild.id}")
        try:
            cmd = await self._race_command(waiter, timeout=PLAYER_WATCHDOG_TICK)
        finally:
            if not waiter.done():
                waiter.cancel()

        ended = self._next_event.is_set()

        # Drain any commands that arrived while the end-of-track signal was firing.
        # This is the key fix: previously a SKIP command arriving at the same instant as
        # the after-callback would be put back into the queue but then silently ignored
        # because the state machine transitioned to ENDED without re-reading it.
        if ended and cmd is not None:
            # The command arrived alongside the end signal. Put it back so it is processed
            # in the ENDED state (e.g., a SKIP during a finished track should advance,
            # not replay).
            try:
                self._cmd_queue.put_nowait(cmd)
            except Exception:
                pass

        if ended:
            self._set_state(PlayerLoopState.ENDED, reason=self._end_reason or "finished")
            return

        if cmd is not None:
            await self._handle_playing_command(cmd)
            return

        await self._watchdog_tick(pid)


    async def _handle_playing_command(self, cmd: PlayerCommand) -> None:
        if self._command_is_stale(cmd):
            log.debug("Dropping stale %s guild=%s", cmd.kind, self.guild.id)
            return
        if cmd.kind == PlayerCmd.STOP:
            await self._apply_stop()
        elif cmd.kind == PlayerCmd.SKIP:
            self._force_end("skip")
        elif cmd.kind in (PlayerCmd.SEEK, PlayerCmd.REPLAY):
            self._manual_replay = True
            if cmd.payload is not None:
                self._manual_seek_to = max(0, int(cmd.payload))
            # A seek supersedes a skip the user asked for microseconds earlier; without this the
            # restarted track would be treated as "skipped" when it later ends.
            self._skip_requested = False
            self._invalidate_playback()
            self._kill_audio()
            self._set_state(PlayerLoopState.RESOLVING, reason="seek")
        # PLAY while playing: the track is queued, nothing to do now.

    async def _watchdog_tick(self, pid: int) -> None:
        """Decide whether the audio we believe is playing is actually alive.

        Order matters: voice loss, then pause, then a missing audio player, then a frozen frame
        counter, then an overrun. The frame counter is the only honest signal -- vc.is_playing()
        stays True for an FFmpeg wedged on a dead googlevideo socket, which is exactly the state
        the bot used to get stuck in.
        """
        if pid != self._playback_id:
            return  # session was retired while we waited; re-read the state next iteration

        vc = self.voice()
        if vc is None or not vc.is_connected():
            log.warning("Voice connection lost while playing guild=%s", self.guild.id)
            outcome, resume_at = await self._reconnect_for_resume(
                reason="watchdog", wait=VOICE_RESUME_DELAY
            )
            if outcome == "resume":
                self._manual_replay = True
                self._manual_seek_to = resume_at
                self._invalidate_playback()
                self._set_state(PlayerLoopState.RESOLVING, reason="voice lost, resuming")
            elif outcome == "giveup":
                self._force_end("voice_lost")
            # "noop": on_voice_state_update is already handling it, or we are stopping.
            return

        if vc.is_paused():
            # A pause is not a stall. Re-arm the stall clock so the watchdog cannot kill a track
            # somebody left paused.
            self._stall_frames = None
            self._stall_since = time.monotonic()
            return

        if not vc.is_playing():
            # No audio player at all, yet no end signal arrived: the after-callback was lost.
            # This is the deadlock's signature, and it is now recoverable.
            log.warning("No audio player but no end signal guild=%s -- recovering", self.guild.id)
            self.note_recovery()
            self._force_end("after_callback_lost")
            return

        try:
            self._check_voice_output(vc)
        except VoiceOutputBlocked as exc:
            await self._fail_current(exc)
            return
        connection = vc._connection
        failure_since = connection.send_failure_since
        if failure_since is not None and time.monotonic() - failure_since >= PLAYER_STALL_SECONDS:
            log.warning("Discord voice UDP send stalled guild=%s: %r", self.guild.id, connection.last_send_error)
            self._resolve_seek = int(self._seek_offset + self.played_seconds())
            await self._fail_current(RuntimeError("Could not send audio packets to Discord over UDP"))
            return

        if not self._frames_advanced():
            stalled_for = time.monotonic() - self._stall_since
            if stalled_for >= PLAYER_STALL_SECONDS:
                log.warning(
                    "Audio stalled %.0fs guild=%s track=%s -- recovering",
                    stalled_for, self.guild.id, getattr(self.current, "title", "?"),
                )
                self.note_recovery()
                spawn_bg(
                    self._safe_announce_error(tr(self.guild.id, "player_stalled")),
                    name=f"stall_notice:{self.guild.id}",
                )
                self._force_end("stalled")
            return

        # Frames are still flowing but the frame clock says we are long past the end: the
        # callback is late or gone. Frame-derived position is used here (not wall clock) so
        # pauses and stalls cannot trigger this branch.
        dur = int(getattr(self.current, "duration", 0) or 0)
        if dur > 0:
            pos = (self.estimate_position_ms() or 0) / 1000.0
            if pos > dur + PLAYER_END_GRACE_SEC:
                log.warning(
                    "Track overran (pos=%.0fs dur=%ss) guild=%s -- forcing end",
                    pos, dur, self.guild.id,
                )
                self.note_recovery()
                self._force_end("overrun")

    # ---- ENDED / FAILED -----------------------------------------------------------------

    def _force_end(self, reason: str) -> None:
        """End the current track without waiting for an after-callback.

        FIX: The previous version did not clear pending skip/seek flags or drain
        the command queue. When a SKIP arrived just before _force_end (from the
        watchdog or a racing after-callback), the command sat in the queue and
        was processed in the next IDLE iteration -- where _handle_idle_command
        for SKIP sets self.current = None, which then causes _pick_from_queue
        to return None (queue was already consumed by the ENDED handler),
        silently dropping the next track. Now we explicitly drain stale SKIP
        commands and mark _end_reason so _state_ended processes repeats correctly.
        """
        self._invalidate_playback()  # resets _end_reason, so set it afterwards
        self._kill_audio()
        # Drain any pending SKIP/SEEK/REPLAY commands that arrived just before
        # the forced end. These are stale: the track is already ending, and
        # re-applying them in the next state (IDLE or RESOLVING) would skip the
        # *next* track or seek a track that was never started.
        try:
            while True:
                stale = self._cmd_queue.get_nowait()
                if stale.kind in (PlayerCmd.SKIP, PlayerCmd.SEEK, PlayerCmd.REPLAY):
                    if stale.kind == PlayerCmd.SKIP:
                        self._skip_requested = True
                    log.debug(
                        "guild=%s draining stale %s command during _force_end",
                        self.guild.id, stale.kind,
                    )
                    continue
                # STOP/PAUSE/PLAY: put them back, they may still be valid
                self._cmd_queue.put_nowait(stale)
                break
        except asyncio.QueueEmpty:
            pass
        self._end_reason = reason
        self._set_state(PlayerLoopState.ENDED, reason=reason)

    async def _state_ended(self) -> None:
        # A skip that raced the after-callback still counts as a skip.
        reason = "skip" if self._skip_requested else (self._end_reason or "finished")
        self._skip_requested = False
        ended = self.current
        # Audio delivered by this source, read before _invalidate_playback() tears the session
        # down. Frame-derived, so a pause or a stall does not inflate it (see played_seconds()).
        if ended is not None:
            metrics.bump("playback_seconds", self.played_seconds())
        # Retire the session before touching the queue: no late callback may be mistaken for the
        # end of the *next* track.
        self._invalidate_playback()
        self._kill_audio()

        if self._stop_requested:
            await self._apply_stop()
            return

        if self._manual_replay and ended is not None:
            self._set_state(PlayerLoopState.RESOLVING, reason="replay after end")
            return

        if ended is not None:
            self.history.append(ended)

        if self.repeat_mode == RepeatMode.ONE and ended is not None and reason != "skip":
            # Deliberate change: /skip now escapes repeat-one instead of replaying the same
            # track, where pressing skip looked like the button did nothing.
            self.current = ended
            self._manual_replay = True
            self._manual_seek_to = 0
            self._play_failures = 0
            self._set_state(PlayerLoopState.RESOLVING, reason="repeat one")
        else:
            if self.repeat_mode == RepeatMode.ALL and ended is not None:
                self.queue.append(ended)
            self.current = None
            self._play_failures = 0
            self._set_state(PlayerLoopState.IDLE, reason=f"ended ({reason})")
            # Drain commands put back by _state_playing's end-of-track race so they
            # aren't processed stale in the next IDLE iteration. A SKIP here means
            # "advance to next now" -- consume it so it doesn't carry forward and
            # skip the following track.
            if not self._cmd_queue.empty():
                cmd = self._cmd_queue.get_nowait()
                if cmd.kind == PlayerCmd.SKIP:
                    self._skip_requested = False
                    # Don't put it back -- it was consumed
                elif cmd.kind == PlayerCmd.PLAY:
                    # Queue signal -- put it back so IDLE picks it up naturally
                    self._cmd_queue.put_nowait(cmd)
                elif cmd.kind not in (PlayerCmd.SEEK, PlayerCmd.REPLAY):
                    # STOP: put back for _apply_stop
                    self._cmd_queue.put_nowait(cmd)
                # SEEK/REPLAY during end: discard (the track already ended, seeking is moot)
        await self._safe_panel_update()


    async def _fail_current(self, exc: Optional[BaseException], *, reason: str = "play failed") -> None:
        """Record a start failure and hand over to _state_failed.

        Every exception from _play() ends up here -- not just YtdlpExtractionError and
        RuntimeError("Not connected") as before. That is the core of the fix: an unexpected error
        can no longer leave self.current set with nothing playing.
        """
        log.warning(
            "Playback start failed guild=%s track=%s: %r",
            self.guild.id, getattr(self.current, "title", "?"), exc,
        )
        if isinstance(exc, VoiceOutputBlocked):
            self._play_failures = PLAYER_PLAY_RETRIES + 1
        else:
            self._play_failures += 1
        self._play_error = self._describe_play_error(exc)
        if isinstance(exc, VoiceOutputBlocked) and self.current:
            self.last_voice_failure = (self.current, self._play_error)
            self._play_error += f"\n/play {self.current.webpage_url}"
        self._set_state(PlayerLoopState.FAILED, reason=reason)

    def _describe_play_error(self, exc: Optional[BaseException]) -> str:
        # Most specific first. YtdlpCircuitOpenError subclasses YtdlpExtractionError, which
        # subclasses RuntimeError, so the order of these branches *is* the routing logic.
        if isinstance(exc, YtdlpCircuitOpenError):
            return tr(
                self.guild.id, "ytdlp_breaker_open",
                fails=exc.failures, sec=int(round(exc.retry_after)),
            )
        # YtdlpExtractionError's message already carries the friendly, categorised hint built by
        # _ytdlp_user_hint_from_error.
        if isinstance(exc, VoiceEncryptionTimeout):
            return tr(self.guild.id, "voice_encryption_failed")
        if isinstance(exc, VoiceOutputBlocked):
            return str(exc)
        if isinstance(exc, YtdlpExtractionError):
            msg = str(exc).strip()
            if msg:
                return msg
        elif isinstance(exc, RuntimeError) and "Not connected" in str(exc):
            return tr(self.guild.id, "player_err_voice")
        elif isinstance(exc, asyncio.TimeoutError):
            return tr(self.guild.id, "player_err_timeout")
        detail = (str(exc) or type(exc).__name__) if exc is not None else "unknown"
        return tr(self.guild.id, "player_err_generic", err=detail[:180])

    async def _state_failed(self) -> None:
        """Retry the failed track a couple of times, then report it and move on."""
        track = self.current
        message = self._play_error or tr(self.guild.id, "player_err_generic", err="unknown")
        self._play_error = None
        self._invalidate_playback()
        self._kill_audio()

        if track is not None and self._play_failures <= PLAYER_PLAY_RETRIES and not self._stop_requested:
            delay = PLAYER_RETRY_BASE_DELAY * (2 ** (self._play_failures - 1))
            log.info(
                "Retry %s/%s for %r guild=%s in %.1fs",
                self._play_failures, PLAYER_PLAY_RETRIES,
                getattr(track, "title", "?"), self.guild.id, delay,
            )
            # The backoff waits on the queue, so /stop and /skip are honoured during it.
            cmd = await self._next_command(delay)
            if cmd is not None:
                await self._handle_idle_command(cmd)
                if self.player_state != PlayerLoopState.FAILED or self.current is None:
                    return
            self._manual_replay = True
            if self._manual_seek_to is None:
                # _state_resolving clears _manual_seek_to on entry, so a value here can only have
                # come from a /seek issued during this backoff -- that wins over the retry offset.
                self._manual_seek_to = self._resolve_seek
            self._set_state(PlayerLoopState.RESOLVING, reason="retry after failure")
            return

        if track is not None:
            # Counted where the bot gives up, not at every retry: one unplayable track must read
            # as one failure, otherwise PLAYER_PLAY_RETRIES triples the number.
            metrics.bump("tracks_failed")
            await self._safe_announce_error(message)
        self.current = None
        self._manual_replay = False
        self._manual_seek_to = None
        self._play_failures = 0
        self._set_state(PlayerLoopState.IDLE, reason="giving up on track")
        await self._safe_panel_update()

    # ---- shared recovery helpers --------------------------------------------------------

    async def _apply_stop(self) -> None:
        """Consume a STOP. This -- not stop() -- is where _stop_requested is cleared.

        The flag is also the idempotence guard. One /stop both sets the flag and posts a STOP
        command, and either can be observed first; without this check the second observation
        would clear a queue that a /play issued in between had already refilled.
        """
        if not self._stop_requested:
            self._set_state(PlayerLoopState.IDLE, reason="stop (already applied)")
            return
        self.queue.clear()
        self.last_voice_failure = None
        self.current = None
        self._manual_replay = False
        self._manual_seek_to = None
        self._skip_requested = False
        self._play_failures = 0
        self._play_error = None
        self._invalidate_playback()
        self._kill_audio()
        self._stop_requested = False
        self._idle_since = None
        self._set_state(PlayerLoopState.IDLE, reason="stop")
        await self._safe_panel_update()

    async def _recover_to_idle(self, reason: str) -> None:
        """Force the machine back to a known-good state after an unexpected error."""
        try:
            self._invalidate_playback()
            self._kill_audio()
        except Exception:
            pass
        self.current = None
        self._manual_replay = False
        self._manual_seek_to = None
        self._skip_requested = False
        self._play_error = None
        self._play_failures = 0
        self.note_recovery()
        self._set_state(PlayerLoopState.IDLE, reason=reason)

    async def _try_reconnect_voice(self) -> bool:
        ch_id = getattr(self, "last_voice_channel_id", None)
        ch = self.guild.get_channel(ch_id) if (ch_id and self.guild) else None
        if not isinstance(ch, discord.VoiceChannel):
            return False
        try:
            await self.connect(ch)
        except Exception as e:
            log.warning("Voice reconnect failed guild=%s: %r", self.guild.id, e)
            return False
        vc = self.voice()
        return bool(vc and vc.is_connected())

    # ---- B1: smart voice resumption ------------------------------------------------------

    def resume_position_seconds(self) -> int:
        """Where the current track should restart after a voice drop, in whole seconds.

        estimate_position_ms() returns None once the voice client is gone -- it reads
        `vc._player`, and a 4014 takes the whole client with it. The old voice-lost branch used
        `(estimate_position_ms() or 0) // 1000`, so exactly in the case it existed for it
        resumed the track from 0:00. The banked frame counters need no voice client, so they are
        the fallback: `_seek_offset` is where this source started, `played_seconds()` is how much
        audio it actually delivered.
        """
        live = self.estimate_position_ms()
        if live is not None:
            return max(0, live // 1000)
        return max(0, int(self._seek_offset + self.played_seconds()))

    def _note_voice_resume_attempt(self) -> int:
        """Count this attempt and return the number of *consecutive* recent ones."""
        now = time.monotonic()
        if self._voice_resume_last and (now - self._voice_resume_last) > VOICE_RESUME_DECAY:
            self._voice_resume_tries = 0
        self._voice_resume_last = now
        self._voice_resume_tries += 1
        return self._voice_resume_tries

    def note_voice_healthy(self) -> None:
        """Called when a track starts cleanly: the previous drops are no longer consecutive."""
        self._voice_resume_tries = 0
        self._voice_resume_last = 0.0

    def note_recovery(self) -> None:
        """One forced recovery from a bad playback state (B1 metrics).

        `recovered_count` stays a per-guild counter for the logs and /stats; the metric is the
        cross-restart total, which is what answers "is this getting worse?".
        """
        self.recovered_count += 1
        metrics.bump("recoveries")

    async def _reconnect_for_resume(self, *, reason: str, wait: float) -> Tuple[str, int]:
        """Get voice back for the current track.

        Returns one of:
          ("resume", pos) -- reconnected; the caller must restart the track at `pos` seconds.
          ("noop", 0)     -- nothing to do (no track, stopping, our own disconnect, or another
                             resume already handled it while we waited).
          ("giveup", 0)   -- out of attempts or the channel is gone; the caller ends the track.

        The position is read *first*, before any awaiting: every millisecond spent reconnecting
        is a millisecond the listener did not hear, so it must not be counted as played.
        """
        if not self.current or self._stop_requested:
            return ("noop", 0)
        if self.is_intentional_disconnect():
            return ("noop", 0)

        resume_at = self.resume_position_seconds()

        async with self._voice_resume_lock:
            # Re-check under the lock: a concurrent watchdog tick and voice-state event both aim
            # at this branch, and the loser must not reconnect a second time.
            if not self.current or self._stop_requested:
                return ("noop", 0)
            vc = self.voice()
            if vc and vc.is_connected() and vc.is_playing():
                return ("noop", 0)

            tries = self._note_voice_resume_attempt()
            if tries > max(1, VOICE_RESUME_ATTEMPTS):
                log.warning(
                    "Voice resume gave up after %d attempts guild=%s reason=%s",
                    tries - 1, self.guild.id, reason,
                )
                spawn_bg(
                    self._safe_announce_notice(
                        tr(self.guild.id, "voice_resume_failed"), color=discord.Color.orange()
                    ),
                    name=f"voice_giveup:{self.guild.id}",
                )
                return ("giveup", 0)

            # Give discord.py's own voice keepalive a moment: it retries a 4006/4014 internally,
            # and a reconnect fired on top of that fights it. Polled rather than slept so /stop
            # stays responsive and so a self-healed connection is noticed immediately.
            deadline = time.monotonic() + max(0.0, wait)
            while time.monotonic() < deadline:
                if self._stop_requested:
                    return ("noop", 0)
                vc = self.voice()
                if vc and vc.is_connected():
                    break
                await asyncio.sleep(0.25)

            vc = self.voice()
            if not (vc and vc.is_connected()) and not await self._try_reconnect_voice():
                log.warning("Voice resume failed guild=%s reason=%s", self.guild.id, reason)
                spawn_bg(
                    self._safe_announce_notice(
                        tr(self.guild.id, "voice_resume_failed"), color=discord.Color.orange()
                    ),
                    name=f"voice_failed:{self.guild.id}",
                )
                return ("giveup", 0)

        metrics.bump("voice_resumes")
        log.info(
            "Voice resumed guild=%s reason=%s at=%ss track=%s",
            self.guild.id, reason, resume_at, getattr(self.current, "title", "?"),
        )
        spawn_bg(
            self._safe_announce_notice(
                tr(self.guild.id, "voice_resumed", pos=fmt_duration(resume_at))
            ),
            name=f"voice_resumed:{self.guild.id}",
        )
        return ("resume", resume_at)

    async def resume_voice_playback(self, *, reason: str) -> bool:
        """Reconnect and restart the current track, driven from outside the player loop.

        Used by on_voice_state_update, which sees a drop up to PLAYER_WATCHDOG_TICK earlier than
        the watchdog would. It does not mutate the state machine directly: it posts a REPLAY
        command, so the loop performs the transition itself and every existing invariant about
        who owns `player_state` still holds.
        """
        if self.player_state not in (PlayerLoopState.PLAYING, PlayerLoopState.RESOLVING):
            return False
        outcome, resume_at = await self._reconnect_for_resume(
            reason=reason, wait=VOICE_RESUME_DELAY
        )
        if outcome == "resume":
            self._submit(PlayerCmd.REPLAY, resume_at)
            return True
        if outcome == "giveup":
            self._force_end("voice_lost")
            self.wake()  # the loop is parked in PLAYING; make it re-read the state now
        return False

    # ---- B1: restart resume snapshot -----------------------------------------------------

    def resume_snapshot(self) -> Optional[dict]:
        """Everything needed to pick this guild back up after a restart, or None.

        None means "nothing worth restoring", so the snapshot file only lists guilds that were
        actually busy -- an idle bot in fifty guilds writes one empty dict, not fifty.

        Stream URLs are deliberately absent (see Track.to_dict): googlevideo links are bound to
        the requesting IP and expire in hours, so a restored one would fail in a way that looks
        like the video was removed. The tracks are re-resolved from webpage_url instead.
        """
        current = self.current
        queue = list(self.queue)[:RESUME_MAX_TRACKS]
        if current is None and not queue:
            return None
        position = self.resume_position_seconds() if current is not None else 0
        return {
            "voice_channel_id": self.last_voice_channel_id,
            "text_channel_id": self.last_text_channel_id,
            "panel_channel_id": self.panel_channel_id,
            "panel_message_id": self.panel_message_id,
            "current": current.to_dict() if current is not None else None,
            "position": int(position) if position >= RESUME_MIN_POSITION else 0,
            "queue": [t.to_dict() for t in queue],
            "queue_truncated": max(0, len(self.queue) - len(queue)),
            "repeat_mode": self.repeat_mode,
            "shuffle": bool(self.shuffle),
            "volume": round(float(self.volume), 4),
            "filters": list(self.filters or []),
        }

    def apply_resume_snapshot(self, raw: dict) -> Tuple[Optional[Track], int, int]:
        """Rebuild queue and playback settings from a snapshot.

        Returns (track_to_resume, position_seconds, queued_count). Nothing here connects to voice
        or starts audio: that is the caller's job, so this half stays trivially testable and a
        failure to connect cannot lose the queue.
        """
        tracks = [t for t in (Track.from_dict(r) for r in (raw.get("queue") or [])) if t]
        current = Track.from_dict(raw.get("current"))
        position = max(0, int(raw.get("position") or 0))

        # Prepend rather than replace: a track someone queued during RESUME_DELAY_SEC was
        # requested *after* the restart and must not be dropped by the restore.
        if tracks:
            self.queue.extendleft(reversed(tracks))

        mode = str(raw.get("repeat_mode") or RepeatMode.NONE)
        if mode in (RepeatMode.NONE, RepeatMode.ONE, RepeatMode.ALL):
            self.repeat_mode = mode
        self.shuffle = bool(raw.get("shuffle"))

        try:
            vol = float(raw.get("volume") or self.volume)
            self.volume = clamp(vol, 0.05, VOLUME_MAX)
        except (TypeError, ValueError):
            pass

        filters = raw.get("filters")
        if isinstance(filters, list) and filters:
            self.filters = [str(f) for f in filters]
            self.filter_groups = _filters_to_groups(self.filters)

        for key, attr in (
            ("text_channel_id", "last_text_channel_id"),
            ("voice_channel_id", "last_voice_channel_id"),
            ("panel_channel_id", "panel_channel_id"),
            ("panel_message_id", "panel_message_id"),
        ):
            val = raw.get(key)
            if isinstance(val, int) and val > 0:
                setattr(self, attr, val)

        return (current, position, len(tracks))


class MusicManager:
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self._states: Dict[int, MusicState] = {}

    def state(self, guild: discord.Guild) -> MusicState:
        if guild.id not in self._states:
            self._states[guild.id] = MusicState(self.bot, guild)
        return self._states[guild.id]

    def get(self, guild_id: int) -> Optional[MusicState]:
        return self._states.get(guild_id)


# -------------------------
# Permission helpers
# -------------------------
def user_is_dj(interaction: discord.Interaction) -> bool:
    if not interaction.guild or not isinstance(interaction.user, discord.Member):
        return False
    # manage_guild always allowed
    if interaction.user.guild_permissions.manage_guild:
        return True
    gs = GuildSettings.get(interaction.guild.id)
    if gs.dj_role_id:
        role = interaction.guild.get_role(gs.dj_role_id)
        if role and role in interaction.user.roles:
            return True
        return False
    return True  # if no dj role set, everyone in voice can control


async def ensure_in_voice(interaction: discord.Interaction) -> Optional[discord.VoiceChannel]:
    if not interaction.guild or not isinstance(interaction.user, discord.Member):
        return None
    if not interaction.user.voice or not interaction.user.voice.channel:
        await interaction.followup.send(tr(interaction.guild.id, "need_voice"), ephemeral=True)
        return None
    return interaction.user.voice.channel


async def connect_for_playback(
    interaction: discord.Interaction, state: MusicState, channel: discord.VoiceChannel
) -> bool:
    try:
        await state.connect(channel)
    except asyncio.TimeoutError:
        log.warning("Discord voice connection timed out for channel=%s", channel.id)
        await interaction.followup.send(tr(channel.guild.id, "voice_connect_timeout"), ephemeral=True)
        return False
    return True


async def ensure_same_voice(interaction: discord.Interaction, state: MusicState) -> bool:
    if not interaction.guild or not isinstance(interaction.user, discord.Member):
        return False
    user_vc = interaction.user.voice.channel if interaction.user.voice else None
    bot_vc = state.voice().channel if state.voice() else None
    if not user_vc or not bot_vc or user_vc.id != bot_vc.id:
        message = tr(interaction.guild.id, "need_same_voice")
        if interaction.response.is_done():
            await interaction.followup.send(message, ephemeral=True)
        else:
            await interaction.response.send_message(message, ephemeral=True)
        return False
    return True


# -------------------------
# UI Views
# -------------------------

class _BaseGroupFilterSelect(discord.ui.Select):
    GROUP_KEY: str = ""
    # Label shown on the select. The "(max 3)" suffix is appended in the guild's language,
    # since the count comes from max_values rather than from the label text.
    PLACEHOLDER: str = "🎛️"

    def __init__(self, *, defaults: Optional[List[str]] = None, guild_id: Optional[int] = None):
        keys = FILTER_GROUPS[self.GROUP_KEY]
        # Build options (Discord requires 1..25 options)
        options = []
        for k in keys:
            if k == "none":
                options.append(discord.SelectOption(
                    label="(None)", value="none",
                    description=tr(guild_id, "filter_group_none") if guild_id is not None
                    else TRANSLATIONS[DEFAULT_LANG]["filter_group_none"],
                ))
            else:
                desc = filter_help(guild_id, k, default=k)[:100]
                options.append(discord.SelectOption(label=k, value=k, description=desc))
        # Default selections (best-effort; not required)
        selected = set(defaults or [])
        # If nothing selected for this group, show (None) as default
        if not selected:
            selected = {"none"}
        # Do not show 'none' together with other selections
        if "none" in selected and len(selected) > 1:
            selected.discard("none")
        for opt in options:
            if opt.value in selected:
                opt.default = True

        super().__init__(
            placeholder=f"{self.PLACEHOLDER} ({tr(guild_id, 'filter_pick_max') if guild_id is not None else TRANSLATIONS[DEFAULT_LANG]['filter_pick_max']})",
            min_values=1,
            max_values=3,
            options=options[:25],
            custom_id=f"music:filters:{self.GROUP_KEY}",
        )

    async def callback(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        if not interaction.guild:
            return
        bot: UltimateMusicBot = interaction.client  # type: ignore
        st = bot.music.state(interaction.guild)
        if not st:
            return
        if not user_is_dj(interaction):
            await interaction.followup.send(tr(interaction.guild.id, "no_permission"), ephemeral=True)
            return
        if not await ensure_same_voice(interaction, st):
            return

        chosen = [v for v in (self.values or []) if v]
        # If user selected (None) together with others, ignore (None)
        if "none" in chosen and len(chosen) > 1:
            chosen = [v for v in chosen if v != "none"]
        if "none" in chosen:
            st.filter_groups.setdefault(self.GROUP_KEY, [])
            st.filter_groups[self.GROUP_KEY] = []
            st.filters = _groups_to_filters(st.filter_groups)
            if not st.filters:
                st.filters = ["none"]
        else:
            st.filter_groups.setdefault(self.GROUP_KEY, [])
            st.filter_groups[self.GROUP_KEY] = chosen[:3]
            st.filters = _groups_to_filters(st.filter_groups)

        gs = GuildSettings.get(interaction.guild.id)
        gs.default_filters = st.filters
        gs.persist()


        # Apply immediately by restarting current track at the same position (best-effort).
        # Discord/FFmpeg can't hot-swap filters on the same stream, so we seek-restart.
        try:
            pos = st.estimate_position()
            if pos is not None and st.current is not None:
                await st.seek(pos)
        except Exception:
            pass

        await st.update_panel_message()
        await interaction.followup.send(
            tr(interaction.guild.id, "filters_set", filters=", ".join(st.filters) if st.filters else "none"),
            ephemeral=True,
        )


class UtilityFilterSelect(_BaseGroupFilterSelect):
    GROUP_KEY = "utility"
    PLACEHOLDER = "🎛️ Utility / Clarity / EQ"


class BassVibeFilterSelect(_BaseGroupFilterSelect):
    GROUP_KEY = "bass_vibe"
    PLACEHOLDER = "🎚️ Bass / Vibe / Tempo"


class FxKaraokeFilterSelect(_BaseGroupFilterSelect):
    GROUP_KEY = "fx_karaoke"
    PLACEHOLDER = "✨ FX / Karaoke / Sing"


class LyricsModal(discord.ui.Modal, title="🎤 Sing-along lyrics"):
    lyrics = discord.ui.TextInput(
        label="Paste lyrics (you provide)",
        style=discord.TextStyle.paragraph,
        placeholder="Bạn có thể dán dạng thường hoặc dạng có timestamp: [01:23] câu hát...",
        required=True,
        max_length=4000,
    )

    auto_karaoke = discord.ui.TextInput(
        label="Auto karaoke filter? (yes/no)",
        style=discord.TextStyle.short,
        default="yes",
        required=True,
        max_length=5,
    )

    async def on_submit(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        if not interaction.guild:
            return
        bot: UltimateMusicBot = interaction.client  # type: ignore
        st = bot.music.state(interaction.guild)
        if not user_is_dj(interaction):
            await interaction.followup.send(tr(interaction.guild.id, "no_permission"), ephemeral=True)
            return
        if not await ensure_same_voice(interaction, st):
            return

        auto = (str(self.auto_karaoke.value).strip().lower() not in ("no", "n", "0", "false"))
        try:
            await st.start_sing(interaction, str(self.lyrics.value), auto_karaoke=auto)
            await st.update_panel_message()
            await interaction.followup.send("✅ Sing-along started. (Lyrics are user-provided.)", ephemeral=True)
        except Exception as e:
            await interaction.followup.send(f"❌ Can't start sing-along: {e}", ephemeral=True)


class FilterMenuView(discord.ui.View):
    """Ephemeral filter menu (3 grouped selects)."""
    def __init__(self, state: MusicState):
        super().__init__(timeout=180)
        self.guild_id = state.guild.id

        # Defaults per group (best-effort)
        if getattr(state, "filter_groups", None):
            defaults = dict(state.filter_groups)
        else:
            defaults = _filters_to_groups(state.filters if state.filters else ["none"])

        # Put selects on fixed rows to avoid layout errors
        util = UtilityFilterSelect(defaults=defaults.get("utility") or ["none"], guild_id=self.guild_id)
        util.row = 0
        bass = BassVibeFilterSelect(defaults=defaults.get("bass_vibe") or ["none"], guild_id=self.guild_id)
        bass.row = 1
        fx = FxKaraokeFilterSelect(defaults=defaults.get("fx_karaoke") or ["none"], guild_id=self.guild_id)
        fx.row = 2

        self.add_item(util)
        self.add_item(bass)
        self.add_item(fx)

    @discord.ui.button(label="🧹 Clear all", style=discord.ButtonStyle.secondary, row=3)
    async def clear_all(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer(ephemeral=True)
        if not interaction.guild:
            return
        bot: UltimateMusicBot = interaction.client  # type: ignore
        st = bot.music.state(interaction.guild)
        if not st:
            return
        if not user_is_dj(interaction):
            await interaction.followup.send(tr(interaction.guild.id, "no_permission"), ephemeral=True)
            return
        if not await ensure_same_voice(interaction, st):
            return

        st.filter_groups = {k: [] for k in FILTER_GROUPS.keys()}
        st.filters = ["none"]

        gs = GuildSettings.get(interaction.guild.id)
        gs.default_filters = st.filters
        gs.persist()

        # Restart at same position if playing
        try:
            pos = st.estimate_position()
            if pos is not None and st.current is not None:
                await st.seek(pos)
        except Exception:
            pass

        await st.update_panel_message()
        await interaction.followup.send("✅ Cleared all filters.", ephemeral=True)

    @discord.ui.button(label="✖ Close", style=discord.ButtonStyle.danger, row=3)
    async def close(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer(ephemeral=True)
        try:
            await interaction.message.delete()
        except Exception:
            pass


class PersistentMusicView(discord.ui.View):
    """Music Room controls shared by new and previously posted panels."""
    def __init__(self, state: Optional[MusicState] = None):
        super().__init__(timeout=None)
        if state is None:
            return
        gid = state.guild.id
        voice = state.voice()
        for button in self.children:
            if button.custom_id not in {"music:vol_down", "music:vol_up", "music:seek_+15"}:
                button.label = tr(gid, "panel_btn_" + button.custom_id.removeprefix("music:"))
        if voice and voice.is_paused():
            self.pause_resume.label = tr(gid, "panel_btn_resume")
        if state.repeat_mode != RepeatMode.NONE:
            self.repeat.label = tr(gid, "panel_repeat_one" if state.repeat_mode == RepeatMode.ONE else "panel_repeat_all")
            self.repeat.style = discord.ButtonStyle.success
        if state.shuffle:
            self.shuffle.style = discord.ButtonStyle.success

    def _state(self, interaction: discord.Interaction) -> Optional[MusicState]:
        if not interaction.guild:
            return None
        bot: UltimateMusicBot = interaction.client  # type: ignore
        return bot.music.state(interaction.guild)

    @discord.ui.button(label="Từ đầu", style=discord.ButtonStyle.secondary, custom_id="music:restart", row=0)
    async def restart_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer(ephemeral=True)
        st = self._state(interaction)
        if not st or not interaction.guild:
            return
        if not user_is_dj(interaction):
            await interaction.followup.send(tr(interaction.guild.id, "no_permission"), ephemeral=True)
            return
        if not await ensure_same_voice(interaction, st):
            return
        await st.restart()
        await interaction.followup.send("⏮️ Restarted.", ephemeral=True)

    @discord.ui.button(label="Tạm dừng", style=discord.ButtonStyle.primary, custom_id="music:pause_resume", row=0)
    async def pause_resume(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer(ephemeral=True)
        st = self._state(interaction)
        if not st or not interaction.guild:
            return
        if not user_is_dj(interaction):
            await interaction.followup.send(tr(interaction.guild.id, "no_permission"), ephemeral=True)
            return
        if not await ensure_same_voice(interaction, st):
            return
        vc = st.voice()
        if not vc:
            await interaction.followup.send(tr(interaction.guild.id, "not_connected"), ephemeral=True)
            return
        if vc.is_paused():
            await st.resume()
            await interaction.followup.send(tr(interaction.guild.id, "resumed"), ephemeral=True)
        else:
            await st.pause()
            await interaction.followup.send(tr(interaction.guild.id, "paused"), ephemeral=True)

    @discord.ui.button(label="Bỏ qua", style=discord.ButtonStyle.secondary, custom_id="music:skip", row=0)
    async def skip(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer(ephemeral=True)
        st = self._state(interaction)
        if not st or not interaction.guild:
            return
        if not user_is_dj(interaction):
            await interaction.followup.send(tr(interaction.guild.id, "no_permission"), ephemeral=True)
            return
        if not await ensure_same_voice(interaction, st):
            return
        await st.skip()
        await interaction.followup.send(tr(interaction.guild.id, "skipped"), ephemeral=True)

    @discord.ui.button(label="Dừng", style=discord.ButtonStyle.danger, custom_id="music:stop", row=0)
    async def stop(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer(ephemeral=True)
        st = self._state(interaction)
        if not st or not interaction.guild:
            return
        if not user_is_dj(interaction):
            await interaction.followup.send(tr(interaction.guild.id, "no_permission"), ephemeral=True)
            return
        if not await ensure_same_voice(interaction, st):
            return
        await st.stop()
        await interaction.followup.send(tr(interaction.guild.id, "stopped"), ephemeral=True)

    @discord.ui.button(label="−10%", style=discord.ButtonStyle.secondary, custom_id="music:vol_down", row=1)
    async def vol_down(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer(ephemeral=True)
        st = self._state(interaction)
        if not st or not interaction.guild:
            return
        if not user_is_dj(interaction):
            await interaction.followup.send(tr(interaction.guild.id, "no_permission"), ephemeral=True)
            return
        newp = max(10, int(st.volume * 100) - 10)
        await st.set_volume(newp / 100.0)
        gs = GuildSettings.get(interaction.guild.id)
        gs.default_volume = int(st.volume * 100)
        gs.persist()
        await st.update_panel_message()
        await interaction.followup.send(f"🔉 Volume: {int(st.volume*100)}%", ephemeral=True)

    @discord.ui.button(label="+10%", style=discord.ButtonStyle.secondary, custom_id="music:vol_up", row=1)
    async def vol_up(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer(ephemeral=True)
        st = self._state(interaction)
        if not st or not interaction.guild:
            return
        if not user_is_dj(interaction):
            await interaction.followup.send(tr(interaction.guild.id, "no_permission"), ephemeral=True)
            return
        newp = min(VOLUME_MAX_PERCENT, int(st.volume * 100) + 10)
        await st.set_volume(newp / 100.0)
        gs = GuildSettings.get(interaction.guild.id)
        gs.default_volume = int(st.volume * 100)
        gs.persist()
        await st.update_panel_message()
        await interaction.followup.send(f"🔊 Volume: {int(st.volume*100)}%", ephemeral=True)

    @discord.ui.button(label="+15s", style=discord.ButtonStyle.secondary, custom_id="music:seek_+15", row=1)
    async def seek_plus_15(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer(ephemeral=True)
        st = self._state(interaction)
        if not st or not interaction.guild:
            return
        if not user_is_dj(interaction):
            await interaction.followup.send(tr(interaction.guild.id, "no_permission"), ephemeral=True)
            return
        if not await ensure_same_voice(interaction, st):
            return
        pos = st.estimate_position() or 0
        await st.seek(pos + 15)
        await interaction.followup.send("⏩ +15s", ephemeral=True)

    @discord.ui.button(label="Bộ lọc", style=discord.ButtonStyle.secondary, custom_id="music:open_filters", row=1)
    async def open_filters(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer(ephemeral=True)
        st = self._state(interaction)
        if not st or not interaction.guild:
            return
        if not user_is_dj(interaction):
            await interaction.followup.send(tr(interaction.guild.id, "no_permission"), ephemeral=True)
            return
        if not await ensure_same_voice(interaction, st):
            return
        embed = discord.Embed(title="🎚️ Filters", description="Chọn filter theo nhóm (mỗi nhóm tối đa 3). Đổi filter sẽ restart track tại đúng vị trí (best-effort).")
        embed.add_field(name="Current", value=", ".join(st.filters) if st.filters else "none", inline=False)
        await interaction.followup.send(embed=embed, view=FilterMenuView(st), ephemeral=True)

    @discord.ui.button(label="Lặp", style=discord.ButtonStyle.secondary, custom_id="music:repeat", row=2)
    async def repeat(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer(ephemeral=True)
        st = self._state(interaction)
        if not st or not interaction.guild:
            return
        if not user_is_dj(interaction):
            await interaction.followup.send(tr(interaction.guild.id, "no_permission"), ephemeral=True)
            return
        if not await ensure_same_voice(interaction, st):
            return
        await st.cycle_repeat()
        await st.update_panel_message()
        await interaction.followup.send("✅ Repeat mode changed.", ephemeral=True)

    @discord.ui.button(label="Trộn", style=discord.ButtonStyle.secondary, custom_id="music:shuffle", row=2)
    async def shuffle(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer(ephemeral=True)
        st = self._state(interaction)
        if not st or not interaction.guild:
            return
        if not user_is_dj(interaction):
            await interaction.followup.send(tr(interaction.guild.id, "no_permission"), ephemeral=True)
            return
        if not await ensure_same_voice(interaction, st):
            return
        st.shuffle = not st.shuffle
        await st.update_panel_message()
        await interaction.followup.send(f"✅ Shuffle: {'ON' if st.shuffle else 'OFF'}", ephemeral=True)

    @discord.ui.button(label="Hàng đợi", style=discord.ButtonStyle.secondary, custom_id="music:queue", row=2)
    async def queue_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer(ephemeral=True)
        if not interaction.guild:
            return
        bot: UltimateMusicBot = interaction.client  # type: ignore
        st = bot.music.state(interaction.guild)
        if not st:
            return
        await interaction.followup.send(embed=build_queue_embed(st, page=0, per_page=10), view=QueueView(st, page=0, per_page=10), ephemeral=True)

    @discord.ui.button(label="Lời bài", style=discord.ButtonStyle.secondary, custom_id="music:lyrics_modal", row=3)
    async def lyrics_modal(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not interaction.guild:
            return
        st = self._state(interaction)
        if not st:
            await interaction.response.send_message("Bot not ready.", ephemeral=True)
            return
        if not user_is_dj(interaction):
            await interaction.response.send_message(tr(interaction.guild.id, "no_permission"), ephemeral=True)
            return
        if not await ensure_same_voice(interaction, st):
            return
        await interaction.response.send_modal(LyricsModal())

    @discord.ui.button(label="Bài này", style=discord.ButtonStyle.secondary, custom_id="music:nowplaying", row=3)
    async def now_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer(ephemeral=True)
        st = self._state(interaction)
        if not st or not interaction.guild:
            return
        await deliver_music_panel(interaction.followup.send, st, controls=False, ephemeral=True)

    @discord.ui.button(label="Làm mới", style=discord.ButtonStyle.secondary, custom_id="music:refresh", row=3)
    async def refresh(self, interaction: discord.Interaction, button: discord.ui.Button):
        st = self._state(interaction)
        if not st or not interaction.guild:
            try:
                await interaction.response.defer(ephemeral=True)
            except Exception:
                pass
            return

        # Edit the message this button lives on, in place. edit_message answers the
        # interaction *with* the new panel, so it costs one API call and posts
        # nothing new -- the panel stays exactly where it is in the channel instead
        # of a replacement appearing below and burying it.
        try:
            callback = await deliver_music_panel(
                interaction.response.edit_message, st, message=interaction.message,
            )
        except Exception:
            # Interaction already consumed, or this message is not editable by us.
            # Fall back to editing whatever we have registered as the panel.
            try:
                if not interaction.response.is_done():
                    await interaction.response.defer(ephemeral=True)
                await st.update_panel_message()
                await interaction.followup.send("✅ Đã làm mới panel.", ephemeral=True)
            except Exception:
                pass
            return

        # Keep later updates aimed at this same message.
        if interaction.message is not None:
            updated = callback.resource if callback else None
            st.adopt_panel(updated if isinstance(updated, discord.Message) else interaction.message)

    @discord.ui.button(label="Gửi panel", style=discord.ButtonStyle.secondary, custom_id="music:spawn_panel", row=3)
    async def spawn_panel(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer(ephemeral=True)
        if not interaction.guild:
            return
        bot: UltimateMusicBot = interaction.client  # type: ignore
        st = bot.music.state(interaction.guild)
        if not st:
            return
        # Re-send panel in current channel
        if isinstance(interaction.channel, (discord.TextChannel, discord.Thread)):
            msg = await deliver_music_panel(interaction.channel.send, st)
            # The embed above is already current, so no follow-up edit is needed.
            st.remember_panel(msg)
            await interaction.followup.send("✅ Panel sent.", ephemeral=True)
        else:
            await interaction.followup.send("❌ Not a text channel.", ephemeral=True)


class QueueView(discord.ui.View):
    def __init__(self, state: MusicState, page: int, per_page: int = 10):
        super().__init__(timeout=120)
        self.guild_id = state.guild.id
        self.page = page
        self.per_page = per_page

    def _state(self, interaction: discord.Interaction) -> Optional[MusicState]:
        if not interaction.guild:
            return None
        bot: UltimateMusicBot = interaction.client  # type: ignore
        return bot.music.state(interaction.guild)

    async def _render(self, interaction: discord.Interaction):
        st = self._state(interaction)
        if not st:
            return
        total = len(st.queue)
        max_page = max(0, math.ceil(total / self.per_page) - 1)
        self.page = max(0, min(self.page, max_page))
        embed = build_queue_embed(st, self.page, self.per_page)
        await interaction.response.edit_message(embed=embed, view=self)

    @discord.ui.button(label="⬅️", style=discord.ButtonStyle.secondary)
    async def prev(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.page -= 1
        await self._render(interaction)

    @discord.ui.button(label="➡️", style=discord.ButtonStyle.secondary)
    async def next(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.page += 1
        await self._render(interaction)

    @discord.ui.button(label="🗑️ Clear", style=discord.ButtonStyle.danger)
    async def clear(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer(ephemeral=True)
        if not interaction.guild:
            return
        bot: UltimateMusicBot = interaction.client  # type: ignore
        st = bot.music.state(interaction.guild)
        if not user_is_dj(interaction):
            await interaction.followup.send(tr(interaction.guild.id, "no_permission"), ephemeral=True)
            return
        if not await ensure_same_voice(interaction, st):
            return
        st.queue.clear()
        await st.update_panel_message()
        await interaction.followup.send(tr(interaction.guild.id, "cleared_ok"), ephemeral=True)


class SearchPickView(discord.ui.View):
    def __init__(
        self, picks: List[Track], *, guild_id: int, user_id: int,
        descriptions: Optional[List[str]] = None, play_next: bool = False,
    ):
        super().__init__(timeout=60)
        self.picks = picks
        self.guild_id = guild_id
        self.user_id = user_id
        self.play_next = play_next
        self._selection_lock = asyncio.Lock()
        self.message: Optional[discord.WebhookMessage] = None

        opts = []
        for i, track in enumerate(picks[:25]):
            title = " ".join(track.title.split())
            if len(title) > 80:
                title = title[:79].rstrip() + "…"
            description = descriptions[i] if descriptions else None
            opts.append(discord.SelectOption(label=title, value=str(i), description=description or None))
        self.select = discord.ui.Select(
            placeholder=tr(guild_id, "search_placeholder"),
            options=opts,
        )
        self.select.callback = self._on_select  # type: ignore
        self.add_item(self.select)

    async def on_timeout(self) -> None:
        async with self._selection_lock:
            if self.message is None:
                return
            try:
                await self.message.edit(content=tr(self.guild_id, "search_expired"), embed=None, view=None)
            except discord.HTTPException:
                log.debug("Could not clear expired search picker", exc_info=True)

    async def _on_select(self, interaction: discord.Interaction):
        if not interaction.guild or interaction.guild.id != self.guild_id or interaction.user.id != self.user_id:
            await interaction.response.send_message("❌ Danh sách này không phải của bạn.", ephemeral=True)
            return
        track = self.picks[int(self.select.values[0])]
        await interaction.response.defer()
        async with self._selection_lock:
            if self.is_finished():
                return
            vc_ch = await ensure_in_voice(interaction)
            if not vc_ch:
                return
            st = interaction.client.music.state(interaction.guild)
            if not await connect_for_playback(interaction, st, vc_ch):
                return
            st.last_text_channel_id = interaction.channel_id
            st.ensure_player()
            if self.play_next:
                st.queue.appendleft(track)
            else:
                st.queue.append(track)
            st.wake()
            self.message = None
            self.stop()

        content = tr(interaction.guild.id, "queued", title=panel_text(track.title, 180))
        try:
            await interaction.edit_original_response(content=content, embed=None, view=None)
        except discord.HTTPException:
            log.debug("Could not replace consumed search picker", exc_info=True)
            await interaction.followup.send(content, ephemeral=True)
        await st._safe_panel_update()


# -------------------------
# Embeds
# -------------------------
def build_queue_embed(state: MusicState, page: int, per_page: int = 10) -> discord.Embed:
    e = discord.Embed(title="📜 Queue", color=discord.Color.green())
    if state.current:
        e.add_field(
            name="Now Playing",
            value=f"[{state.current.title}]({state.current.webpage_url}) • {fmt_duration(state.current.duration)}",
            inline=False,
        )
    if not state.queue:
        e.description = tr(state.guild.id, "queue_empty")
        return e

    items = list(state.queue)
    total = len(items)
    max_page = max(0, math.ceil(total / per_page) - 1)
    page = max(0, min(page, max_page))
    start = page * per_page
    end = min(total, start + per_page)
    lines = []
    for i in range(start, end):
        t = items[i]
        req = f"<@{t.requester_id}>" if t.requester_id else "-"
        lines.append(f"`{i+1:>3}` • [{t.title}]({t.webpage_url}) • `{fmt_duration(t.duration)}` • {req}")
    e.description = "\n".join(lines)
    e.set_footer(text=f"Page {page+1}/{max_page+1} • Total {total}")
    return e



def build_history_embed(state: MusicState, limit: int = 10) -> discord.Embed:
    e = discord.Embed(title="🕘 History", color=discord.Color.purple())
    if not state.history:
        e.description = "(empty)"
        return e
    items = list(state.history)[-limit:][::-1]
    lines = []
    for i, t in enumerate(items, start=1):
        lines.append(f"`{i}` • [{t.title}]({t.webpage_url}) • `{fmt_duration(t.duration)}`")
    e.description = "\n".join(lines)
    return e

def build_help_embed(guild_id: int) -> discord.Embed:
    e = discord.Embed(title="🧠 Ultimate Music Bot Commands", color=discord.Color.blurple())
    e.description = (
        "**Music**\n"
        "/play <query|url> [next] [limit]\n"
        "/search <query> (chọn bằng dropdown)\n"
        "/panel (gửi panel persistent)\n"
        "/nowplaying\n"
        "/queue\n"
        "/skip /pause /resume /stop\n"
        "/repeat (cycle) /shuffle\n"
        "/filter <name> (set 1 filter nhanh) • dùng Panel để chọn multi-filter\n"
        "/seek <seconds> • /restart\n"
        "/remove <index> • /move <from> <to> • /clear\n"
        "/247 <on|off> (DJ) • bot không tự rời khi hết queue\n\n"
        "**Settings (Manage Server / DJ)**\n"
        "/settings show\n"
        "/settings djrole <role>\n"
        "/settings request_channel <channel>\n"
        "/settings leave_timeout <seconds>\n"
        "/settings autoplay <on|off>\n"
        "/language <vi|en>\n"
    )
    return e


# -------------------------
# Bot
# -------------------------
intents = discord.Intents.default()
intents.voice_states = True
intents.guilds = True
intents.message_content = False


# ---- Play query sanitization (used by music_cog) ----
_PLAY_QUERY_JUNK_PREFIX = re.compile(
    r"^(?:[\s\W_]*(?:đã thêm vào hàng đợi|added to queue|yt-dlp|now playing|đang phát)\s*:?)+",
    re.IGNORECASE,
)


def _sanitize_play_query(query: Optional[str]) -> str:
    q = (query or "").strip().replace("\n", " ")
    if not q:
        return ""
    if _is_probably_url(_normalize_url(q)):
        return q
    q = q.replace("**", "").replace("__", "").replace("`", "")
    q = _PLAY_QUERY_JUNK_PREFIX.sub("", q)
    q = re.sub(r"^[^\w(\[]+", "", q)
    if "▸" in q:
        q = q.split("▸", 1)[1]
        q = re.sub(r"\s-\s\d{1,2}:\d{2}(?::\d{2})?\s*$", "", q)
    return re.sub(r"\s+", " ", q).strip()[:200]
