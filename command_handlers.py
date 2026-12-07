"""Slash-command declarations extracted from the legacy monolith.

This module deliberately contains command handlers only. Playback, extraction,
UI, persistence, and configuration live in core. A temporary command tree is
used only while this extension is imported; music_cog.setup moves declarations
to the running bot and replaces this module's bot global before callbacks run.
"""

from __future__ import annotations

from discord.ext import commands

import core as _core

# Preserve the handlers unchanged while making every public and private core
# helper available. ``from core import *`` would omit helpers such as
# ``_resolve_cookie_path`` that operational commands use.
globals().update(
    {name: getattr(_core, name) for name in dir(_core) if not name.startswith("__")}
)

# Decorators need a tree at import time. This client is never connected.
bot = commands.Bot(command_prefix="!", intents=intents)

@bot.tree.command(name="help", description="📖 Hướng dẫn lệnh")
async def help_cmd(interaction: discord.Interaction):
    await interaction.response.send_message(embed=build_help_embed(interaction.guild_id or 0), ephemeral=True)


@bot.tree.command(name="ping", description="🏓 Kiểm tra độ trễ của bot")
async def ping_cmd(interaction: discord.Interaction):
    start = time.monotonic()
    await interaction.response.send_message("🏓 Pinging...", ephemeral=True)
    rest_ms = (time.monotonic() - start) * 1000.0
    ws_ms = bot.latency * 1000.0
    uptime = int(time.time() - bot.start_time)
    h, rem = divmod(uptime, 3600)
    m, s = divmod(rem, 60)

    embed = discord.Embed(title="🏓 Pong!", color=discord.Color.green())
    embed.add_field(name="WebSocket", value=f"{ws_ms:.0f} ms", inline=True)
    embed.add_field(name="REST", value=f"{rest_ms:.0f} ms", inline=True)
    embed.add_field(name="Uptime", value=f"{h}h {m}m {s}s", inline=True)
    embed.add_field(name="Guilds", value=str(len(bot.guilds)), inline=True)
    try:
        await interaction.edit_original_response(content=None, embed=embed)
    except Exception:
        await interaction.followup.send(embed=embed, ephemeral=True)



# ============================================================================================
#                                    /stats  --  process metrics
# ============================================================================================
# The old /stats read RSS from /proc/self/status and load from os.getloadavg(). Both are
# POSIX-only, and this bot runs on Windows:
#   * /proc does not exist, so rss_mb stayed None and the RSS line was silently dropped;
#   * os.getloadavg() does not exist at all, so "Load: n/a" was not an error path -- it was
#     the permanent, only possible output. That is the "n/a" being reported.
# Everything below works on Windows, Linux and macOS, and degrades to an explicit label rather
# than a bare "n/a" when a platform genuinely cannot answer.

def _rss_bytes() -> Tuple[Optional[int], str]:
    """Resident memory of this process, plus a label saying what was actually measured.

    Returns (bytes, "RSS") for a live figure, (bytes, "RSS (peak)") when only the high-water
    mark is available, or (None, "") when the platform will not say.
    """
    try:
        import psutil  # optional, not a dependency; used when the user happens to have it
        return int(psutil.Process().memory_info().rss), "RSS"
    except Exception:
        pass

    if sys.platform == "win32":
        try:
            import ctypes
            import ctypes.wintypes as wt

            class _PMC(ctypes.Structure):
                _fields_ = [
                    ("cb", wt.DWORD),
                    ("PageFaultCount", wt.DWORD),
                    ("PeakWorkingSetSize", ctypes.c_size_t),
                    ("WorkingSetSize", ctypes.c_size_t),
                    ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                    ("PagefileUsage", ctypes.c_size_t),
                    ("PeakPagefileUsage", ctypes.c_size_t),
                ]

            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            # restype MUST be set: GetCurrentProcess returns the pseudo-handle (HANDLE)-1, and
            # ctypes' default c_int restype truncates it to 32 bits on 64-bit Python, after
            # which every call fails with ERROR_INVALID_HANDLE. Verified on this box: without
            # this line GetProcessMemoryInfo returned 0 and all counters read as zero.
            k32.GetCurrentProcess.restype = wt.HANDLE
            k32.GetCurrentProcess.argtypes = []
            handle = k32.GetCurrentProcess()

            # psapi.dll on all versions; kernel32's K32-prefixed alias as a backstop.
            for lib_name, fn_name in (
                ("psapi", "GetProcessMemoryInfo"),
                ("kernel32", "K32GetProcessMemoryInfo"),
            ):
                try:
                    fn = getattr(ctypes.WinDLL(lib_name, use_last_error=True), fn_name)
                except (OSError, AttributeError):
                    continue
                fn.restype = wt.BOOL
                fn.argtypes = [wt.HANDLE, ctypes.POINTER(_PMC), wt.DWORD]
                counters = _PMC()
                counters.cb = ctypes.sizeof(_PMC)
                if fn(handle, ctypes.byref(counters), counters.cb):
                    return int(counters.WorkingSetSize), "RSS"
        except Exception:
            pass

    try:
        with open("/proc/self/status", "r", encoding="utf-8", errors="ignore") as f:
            for line in f:
                if line.startswith("VmRSS:"):
                    parts = line.split()
                    if len(parts) >= 2:
                        return int(parts[1]) * 1024, "RSS"
                    break
    except Exception:
        pass

    try:
        import resource
        ru = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        # ru_maxrss is bytes on macOS/BSD, kilobytes on Linux. It is also a peak, not current.
        return int(ru if sys.platform == "darwin" else ru * 1024), "RSS (peak)"
    except Exception:
        return None, ""


class _CpuSampler:
    """Process CPU% between successive calls, from time.process_time() deltas.

    Replaces os.getloadavg(). It is also the more relevant number: load average describes the
    whole machine, while this describes what *the bot* is burning. Normalised by core count,
    so 100% means every core saturated.

    Caveat worth knowing when reading the field: process_time() counts this process only.
    FFmpeg runs as a child process, so the audio filter chain's CPU cost does NOT appear here.
    """

    def __init__(self) -> None:
        self._cpu = time.process_time()
        self._wall = time.perf_counter()

    def sample(self) -> Optional[float]:
        cpu, wall = time.process_time(), time.perf_counter()
        d_cpu, d_wall = cpu - self._cpu, wall - self._wall
        self._cpu, self._wall = cpu, wall
        # Windows' process_time has ~15.6 ms granularity; under a fifth of a second the
        # quantisation error swamps the measurement, so report nothing rather than noise.
        if d_wall < 0.2:
            return None
        return 100.0 * d_cpu / (d_wall * max(1, os.cpu_count() or 1))


# Baselines for the lifetime-average CPU figure, taken at import.
#
# The average must be measured over one window with one origin. Dividing the *cumulative*
# process_time() by (now - bot.start_time) mixes two: process_time() counts from process start
# and already includes the CPU spent importing discord.py/yt-dlp (measured 1.66 s on this box),
# while bot.start_time is set later. Right after launch that reads as "CPU: 1658.3% avg" on a
# 4-core machine -- which was observed, and is what these baselines fix.
_CPU_BASE = time.process_time()
_WALL_BASE = time.perf_counter()


def _cpu_avg_percent() -> Optional[float]:
    """CPU% averaged over the whole run, or None while the window is too short to mean anything."""
    d_wall = time.perf_counter() - _WALL_BASE
    if d_wall < 1.0:
        return None
    return 100.0 * (time.process_time() - _CPU_BASE) / (d_wall * max(1, os.cpu_count() or 1))


def _fmt_ws_latency() -> str:
    """bot.latency is float('nan') until the first heartbeat lands; don't print "nan ms"."""
    ms = bot.latency * 1000.0
    return f"{ms:.0f} ms" if math.isfinite(ms) else "n/a (chưa kết nối)"


async def _loop_lag_ms(samples: int = 3, interval: float = 0.03) -> float:
    """How late the event loop is running its own timers, in ms (worst of `samples`).

    The single most useful number for this bot. Every blocking JSON write, every synchronous
    subprocess call and every un-offloaded HTTP request shows up here as latency. An idle loop
    measures ~0-2 ms; past ~100 ms slash commands and button presses feel visibly sluggish.
    """
    worst = 0.0
    for _ in range(max(1, samples)):
        t0 = time.perf_counter()
        await asyncio.sleep(interval)
        worst = max(worst, (time.perf_counter() - t0 - interval) * 1000.0)
    return max(0.0, worst)


def _fmt_bytes(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(n) < 1024.0 or unit == "TB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024.0
    return f"{n:.1f} TB"


def _fmt_uptime(seconds: float) -> str:
    total = int(max(0, seconds))
    d, rem = divmod(total, 86400)
    h, rem = divmod(rem, 3600)
    m, s = divmod(rem, 60)
    return f"{d}d {h:02d}:{m:02d}:{s:02d}" if d else f"{h:02d}:{m:02d}:{s:02d}"


STATS_LIVE_INTERVAL = min(max(float(os.getenv("STATS_LIVE_INTERVAL", "5") or 5), 2.0), 60.0)
# Interaction tokens die 15 minutes after the command is used; stop a minute early so the
# final "live off" edit still lands instead of raising 401 Unauthorized.
STATS_VIEW_TIMEOUT = min(max(float(os.getenv("STATS_VIEW_TIMEOUT", "840") or 840), 30.0), 840.0)


async def build_stats_embed(cpu: Optional["_CpuSampler"] = None) -> discord.Embed:
    """Everything /stats shows. Split out so the view can rebuild it on refresh and on tick."""
    now_mono = time.monotonic()

    cpu_now = cpu.sample() if cpu else None
    cores = max(1, os.cpu_count() or 1)
    cpu_avg = _cpu_avg_percent()

    rss, rss_label = _rss_bytes()
    lag_ms = await _loop_lag_ms()

    # Real load average where the OS has one; it is genuinely extra information next to
    # process CPU%, so keep it -- just no longer as the only (and broken) source.
    load_str = ""
    try:
        la = os.getloadavg()  # type: ignore[attr-defined]
        load_str = f"{la[0]:.2f} / {la[1]:.2f} / {la[2]:.2f}"
    except (AttributeError, OSError):
        pass

    try:
        tasks = len([t for t in asyncio.all_tasks() if not t.done()])
    except RuntimeError:
        tasks = 0

    # ---- playback state across all guilds
    voice_connected = playing = paused = queued = sing_active = 0
    states = list(getattr(bot.music, "_states", {}).values())
    for st in states:
        try:
            vc = st.voice()
            if vc and vc.is_connected():
                voice_connected += 1
                if vc.is_playing():
                    playing += 1
                elif vc.is_paused():
                    paused += 1
            queued += len(st.queue)
            task = getattr(st, "_sing_task", None)
            if task is not None and not task.done():
                sing_active += 1
        except Exception:
            continue

    # ---- caches
    track_cache_items = len(track_cache_store.data or {})
    search_cache_items = len(_search_cache)
    stream_cache_items = len(_ytdlp_stream_cache)

    audio_stat: Dict[str, Any] = {
        "enabled": False, "items": 0, "size_bytes": 0, "max_bytes": 0, "dir": str(AUDIO_CACHE_DIR),
    }
    try:
        if audio_cache:
            audio_stat = await audio_cache.stats()
    except Exception:
        pass

    # ---- unbounded dicts. These only ever grow in the current code, so showing them makes a
    # slow leak visible in /stats instead of only in RSS six hours later.
    lock_counts = (
        len(_ytdlp_stream_locks),
        len(_search_locks),
        len(getattr(audio_cache, "_key_locks", {}) or {}) if audio_cache else 0,
        len(GuildSettings._settings),
        len(LegalLyricsFetcher._cache),
    )

    # Colour the embed by the worst thing in it, so a glance is enough.
    if lag_ms > 250 or (cpu_now is not None and cpu_now > 85):
        color = discord.Color.red()
    elif lag_ms > 80 or (cpu_now is not None and cpu_now > 60):
        color = discord.Color.orange()
    else:
        color = discord.Color.blurple()

    embed = discord.Embed(title="📊 Bot Stats", color=color)
    embed.add_field(name="Uptime", value=_fmt_uptime(time.time() - bot.start_time), inline=True)
    embed.add_field(name="WebSocket", value=_fmt_ws_latency(), inline=True)
    embed.add_field(name="Guilds", value=f"{len(bot.guilds)} • {len(states)} state", inline=True)

    if cpu_now is not None and cpu_avg is not None:
        cpu_line = f"CPU: {cpu_now:.1f}% now • {cpu_avg:.1f}% avg ({cores} core)"
    elif cpu_avg is not None:
        cpu_line = f"CPU: {cpu_avg:.1f}% avg ({cores} core)"
    elif cpu_now is not None:
        cpu_line = f"CPU: {cpu_now:.1f}% now ({cores} core)"
    else:
        cpu_line = f"CPU: đang đo... ({cores} core)"

    proc_lines = [
        cpu_line,
        f"{rss_label}: {_fmt_bytes(rss)}" if rss is not None else f"RSS: {sys.platform} không hỗ trợ",
        f"Loop lag: {lag_ms:.1f} ms",
        f"Threads: {threading.active_count()} • asyncio tasks: {tasks}",
    ]
    if load_str:
        proc_lines.append(f"Load avg: {load_str}")
    embed.add_field(name="Process", value="\n".join(proc_lines), inline=False)

    embed.add_field(
        name="Playback",
        value=(
            f"voice: {voice_connected} • playing: {playing} • paused: {paused}\n"
            f"queued: {queued} track • sing-along: {sing_active}"
        ),
        inline=True,
    )
    embed.add_field(
        name="Audio",
        value=(
            f"pipeline: `{AUDIO_PIPELINE}`\n"
            f"dither: `{AUDIO_OUTPUT_DITHER or 'none'}`\n"
            f"opus: ≤{OPUS_BITRATE_CAP_KBPS}k • {OPUS_SIGNAL_TYPE}/{OPUS_BANDWIDTH}"
            f" • fec {'on' if OPUS_FEC else 'off'}"
        ),
        inline=True,
    )

    # ---- B1 metrics. Session first because that is what the owner is usually debugging;
    # the cumulative total is what makes a slow regression visible across restarts.
    m_now, m_all = metrics.session, metrics.totals
    breaker = ytdlp_breaker.status()
    if breaker["open"]:
        breaker_line = f"⛔ mở • thử lại sau {breaker['retry_after']:.0f}s"
    elif breaker["consecutive"]:
        breaker_line = f"⚠️ {breaker['consecutive']} lỗi liên tiếp"
    else:
        breaker_line = "✅ đóng"

    embed.add_field(
        name="yt-dlp",
        value=(
            f"workers: {YTDLP_WORKERS} • concurrency: {YTDLP_CONCURRENCY}\n"
            f"stream_cache: {stream_cache_items}\n"
            f"breaker: {breaker_line} • trips: {breaker['trips']}"
        ),
        inline=True,
    )
    embed.add_field(
        name=f"Metrics (phiên / tổng, boot #{metrics.boots})",
        value=(
            f"phát xong: {m_now['tracks_played']:.0f} / {m_all['tracks_played']:.0f}"
            f" • lỗi: {m_now['tracks_failed']:.0f} / {m_all['tracks_failed']:.0f}\n"
            f"thời lượng: {_fmt_uptime(m_now['playback_seconds'])}"
            f" / {_fmt_uptime(m_all['playback_seconds'])}\n"
            f"khôi phục: {m_now['recoveries']:.0f} loop"
            f" • {m_now['voice_resumes']:.0f} voice"
            f" • {m_now['restart_resumes']:.0f} restart\n"
            f"panel: {m_now['panel_edits']:.0f} gửi"
            f" • {m_now['panel_edits_saved']:.0f} gộp"
        ),
        inline=False,
    )
    hit_rate = metrics.cache_hit_rate()
    hit_line = "—" if hit_rate is None else f"{hit_rate * 100:.0f}%"
    embed.add_field(
        name="Cache",
        value=(
            f"track: {track_cache_items} • search: {search_cache_items}\n"
            f"audio: {'on' if audio_stat.get('enabled') else 'off'} • "
            f"{audio_stat.get('items', 0)} items • "
            f"{_fmt_bytes(audio_stat.get('size_bytes', 0))} / {_fmt_bytes(audio_stat.get('max_bytes', 0))}\n"
            f"hit rate: {hit_line} "
            f"({m_all['cache_hits']:.0f} hit / {m_all['cache_misses']:.0f} miss)"
        ),
        inline=False,
    )
    embed.add_field(
        name="Locks / maps (chỉ tăng)",
        value=(
            f"stream: {lock_counts[0]} • search: {lock_counts[1]} • cache: {lock_counts[2]}\n"
            f"settings: {lock_counts[3]} • lyrics: {lock_counts[4]}"
        ),
        inline=False,
    )

    embed.add_field(
        name="Versions",
        value=(
            f"discord.py {discord.__version__} • Python {platform.python_version()}\n"
            f"yt-dlp {_ytdlp_version()} • {sys.platform}"
        ),
        inline=False,
    )
    embed.set_footer(text=f"Đo lúc • mẫu CPU/lag lấy tại thời điểm render ({now_mono:.0f}s mono)")
    embed.timestamp = discord.utils.utcnow()
    return embed


def _ytdlp_version() -> str:
    # yt-dlp has no top-level __version__; it lives in yt_dlp.version (verified on 2026.03.03,
    # where getattr(yt_dlp, "__version__") returns nothing and the field printed as "?").
    try:
        from yt_dlp.version import __version__ as v
        return str(v)
    except Exception:
        return str(getattr(yt_dlp, "__version__", "?"))


class StatsView(discord.ui.View):
    """Refresh / live-tick / close for /stats.

    The panel got the same treatment earlier: edit the message in place instead of posting a
    replacement. Here the message is ephemeral, so it is edited through the followup
    WebhookMessage -- which works for both button presses and the background live tick.
    """

    def __init__(self, owner_id: int, *, timeout: float = STATS_VIEW_TIMEOUT):
        super().__init__(timeout=timeout)
        self.owner_id = owner_id
        self.cpu = _CpuSampler()
        self.message: Optional[discord.Message] = None
        self.live: bool = False
        self._live_task: Optional[asyncio.Task] = None
        # Absolute stop time, so a live tick can never outlive the interaction token.
        self._deadline = time.monotonic() + timeout
        self._sync_live_button()

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        # Ephemeral messages are only visible to their owner anyway; this is belt-and-braces
        # for the case where the same view object is somehow reached by someone else.
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message("Không phải bảng của bạn.", ephemeral=True)
            return False
        return True

    def _sync_live_button(self) -> None:
        for item in self.children:
            if isinstance(item, discord.ui.Button) and item.custom_id == "stats:live":
                item.label = f"Live {STATS_LIVE_INTERVAL:.0f}s: {'ON' if self.live else 'OFF'}"
                item.style = discord.ButtonStyle.success if self.live else discord.ButtonStyle.secondary
                item.emoji = "⏸️" if self.live else "▶️"

    async def _live_loop(self) -> None:
        try:
            while self.live:
                await asyncio.sleep(STATS_LIVE_INTERVAL)
                if not self.live or self.message is None:
                    break
                if time.monotonic() >= self._deadline:
                    self.live = False
                    self._sync_live_button()
                    try:
                        await self.message.edit(embed=await build_stats_embed(self.cpu), view=self)
                    except discord.HTTPException:
                        pass
                    break
                await self.message.edit(embed=await build_stats_embed(self.cpu), view=self)
        except asyncio.CancelledError:
            raise
        except discord.NotFound:
            self.live = False  # message dismissed by the user
        except discord.HTTPException as e:
            log.debug("stats live tick stopped: %s", e)
            self.live = False
        except Exception:
            log.exception("stats live tick crashed")
            self.live = False

    @discord.ui.button(label="Làm mới", emoji="♻️", style=discord.ButtonStyle.primary, custom_id="stats:refresh")
    async def refresh(self, interaction: discord.Interaction, button: discord.ui.Button):
        # edit_message answers the interaction *with* the new embed: one API call, and the
        # message stays where it is rather than a replacement appearing below it.
        await interaction.response.edit_message(embed=await build_stats_embed(self.cpu), view=self)

    @discord.ui.button(label="Live", emoji="▶️", style=discord.ButtonStyle.secondary, custom_id="stats:live")
    async def toggle_live(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.live = not self.live
        self._sync_live_button()

        if self._live_task and not self._live_task.done():
            self._live_task.cancel()
            self._live_task = None

        await interaction.response.edit_message(embed=await build_stats_embed(self.cpu), view=self)

        if self.live:
            if self.message is None:
                # Refresh still works; only the unattended tick needs the message handle.
                self.message = await interaction.original_response()
            self._live_task = asyncio.create_task(self._live_loop())

    @discord.ui.button(label="Đóng", emoji="✖️", style=discord.ButtonStyle.danger, custom_id="stats:close")
    async def close(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.live = False
        if self._live_task and not self._live_task.done():
            self._live_task.cancel()
        self.stop()
        try:
            await interaction.response.defer()
            await interaction.delete_original_response()
        except discord.HTTPException:
            for item in self.children:
                item.disabled = True
            try:
                if self.message:
                    await self.message.edit(view=self)
            except discord.HTTPException:
                pass

    async def on_timeout(self) -> None:
        self.live = False
        if self._live_task and not self._live_task.done():
            self._live_task.cancel()
        for item in self.children:
            item.disabled = True
        try:
            if self.message:
                await self.message.edit(view=self)
        except discord.HTTPException:
            pass


@bot.tree.command(name="stats", description="📊 Thống kê bot / cache / hiệu năng (tự cập nhật)")
async def stats_cmd(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True)
    view = StatsView(interaction.user.id)
    embed = await build_stats_embed(view.cpu)
    # wait=True so we get the WebhookMessage back; the live tick edits through it.
    view.message = await interaction.followup.send(embed=embed, view=view, ephemeral=True, wait=True)


def _ytdlp_age_days() -> Optional[float]:
    """How stale the installed yt-dlp is, in days, from its date-shaped version string.

    yt-dlp versions are `YYYY.MM.DD` (plus an optional `.N` for a same-day re-release), so the
    version *is* the release date. Nightly builds append a suffix we ignore. None when the string
    does not parse -- a source checkout can report anything.
    """
    raw = _ytdlp_version()
    m = re.match(r"^(\d{4})\.(\d{2})\.(\d{2})", raw or "")
    if not m:
        return None
    try:
        released = time.mktime((int(m.group(1)), int(m.group(2)), int(m.group(3)), 12, 0, 0, 0, 1, -1))
    except (ValueError, OverflowError):
        return None
    return max(0.0, (time.time() - released) / 86400.0)


async def _is_bot_owner(user: Any) -> bool:
    """True for the human who runs this instance.

    BOT_OWNER_ID wins when set. Otherwise fall back to discord.py's own check, which reads the
    application owner (or the team) -- correct for a self-hosted bot with no extra config. It can
    do an HTTP round-trip on first call, hence the async signature, and it must never let a
    network hiccup lock the owner out of a diagnostics command... but it must also never open the
    command up on failure, so an error means "no".
    """
    if BOT_OWNER_ID:
        return getattr(user, "id", 0) == BOT_OWNER_ID
    try:
        return await bot.is_owner(user)
    except Exception as e:
        log.warning("is_owner() check failed: %r", e)
        return False


@bot.tree.command(name="health", description="🩺 Tình trạng bot (chỉ chủ bot)")
async def health_cmd(interaction: discord.Interaction):
    """Owner-only health check (B1).

    Deliberately separate from /stats: this one reports RSS, cookie authentication state and the
    last extraction error, which are operator data rather than something every member of a guild
    should be able to pull up.
    """
    gid = interaction.guild.id if interaction.guild else 0
    if not await _is_bot_owner(interaction.user):
        await interaction.response.send_message(tr(gid, "health_owner_only"), ephemeral=True)
        return

    await interaction.response.defer(ephemeral=True, thinking=True)
    warnings: List[str] = []

    # ---- process
    rss, rss_label = _rss_bytes()
    lag_ms = await _loop_lag_ms()
    if lag_ms > 250:
        warnings.append(f"loop lag {lag_ms:.0f} ms")

    # ---- voice / playback spread across guilds
    voice_connected = playing = paused = queued = 0
    by_state: Dict[str, int] = {}
    states = list(getattr(bot.music, "_states", {}).values())
    for st in states:
        try:
            vc = st.voice()
            if vc and vc.is_connected():
                voice_connected += 1
                if vc.is_playing():
                    playing += 1
                elif vc.is_paused():
                    paused += 1
            queued += len(st.queue)
            name = getattr(st.player_state, "name", str(st.player_state))
            by_state[name] = by_state.get(name, 0) + 1
        except Exception:
            continue
    # A player parked in PLAYING with no audio flowing is exactly the deadlock Part A removed;
    # surfacing the discrepancy here means a regression shows up in one command.
    stuck = max(0, by_state.get("PLAYING", 0) - (playing + paused))
    if stuck:
        warnings.append(f"{stuck} player PLAYING nhưng không có audio")

    # ---- yt-dlp + breaker
    age = _ytdlp_age_days()
    age_txt = "?" if age is None else f"{age:.0f} ngày"
    if age is not None and age > 45:
        warnings.append(f"yt-dlp cũ {age:.0f} ngày")
    breaker = ytdlp_breaker.status()
    if breaker["open"]:
        warnings.append(f"circuit breaker đang mở ({breaker['retry_after']:.0f}s)")

    # ---- cookies (read-only: nothing here touches the jar)
    cookie_lines: List[str] = []
    try:
        srcp = _resolve_cookie_path()
        if srcp and os.path.exists(srcp):
            scan = await asyncio.to_thread(scan_cookiefile, srcp)
            cookie_lines.append(
                f"export: {'✅ authenticated' if scan['authenticated'] else '❌ anonymous'}"
                f" • {scan['rows']} rows"
            )
            if not scan["authenticated"]:
                warnings.append("cookies.txt không đăng nhập")
            if scan.get("expired_auth"):
                warnings.append(f"{scan['expired_auth']} cookie auth đã hết hạn")
        else:
            cookie_lines.append("export: ❌ không tìm thấy `cookies.txt`")
        if os.path.exists(COOKIE_RUNTIME_FILE):
            mtime = os.path.getmtime(COOKIE_RUNTIME_FILE)
            seeded = 0.0
            try:
                seeded = os.path.getmtime(COOKIE_SEED_STAMP_FILE)
            except OSError:
                pass
            rotating = mtime > seeded + 2 if seeded else False
            cookie_lines.append(
                f"runtime jar: ghi {_fmt_uptime(time.time() - mtime)} trước"
                f" • rotation {'✅' if rotating else '⏳'}"
            )
        else:
            cookie_lines.append("runtime jar: chưa tạo")
        if _COOKIE_DEAUTH_AT:
            cookie_lines.append("🚨 YouTube đã đăng xuất phiên này — export lại")
            warnings.append("phiên cookie bị đăng xuất")
    except Exception as e:
        cookie_lines.append(f"(không đọc được: {e!r})")

    # ---- audio cache
    audio_stat: Dict[str, Any] = {"enabled": False, "items": 0, "size_bytes": 0, "max_bytes": 0}
    try:
        if audio_cache:
            audio_stat = await audio_cache.stats()
    except Exception:
        pass
    hit_rate = metrics.cache_hit_rate()

    m_now, m_all = metrics.session, metrics.totals
    color = discord.Color.orange() if warnings else discord.Color.green()
    if warnings:
        description = "⚠️ " + tr(gid, "health_warn") + "\n> " + "\n> ".join(warnings[:6])
    else:
        description = "✅ " + tr(gid, "health_ok")
    embed = discord.Embed(
        title=tr(gid, "health_title"),
        description=description,
        color=color,
    )
    embed.add_field(
        name=tr(gid, "health_uptime"),
        value=f"{_fmt_uptime(time.time() - bot.start_time)}\nboot #{metrics.boots} • {_fmt_ws_latency()}",
        inline=True,
    )
    embed.add_field(
        name=tr(gid, "health_memory"),
        value=(
            (f"{rss_label}: {_fmt_bytes(rss)}\n" if rss is not None else f"{sys.platform} không hỗ trợ\n")
            + f"loop lag: {lag_ms:.1f} ms"
        ),
        inline=True,
    )
    embed.add_field(
        name=tr(gid, "health_voice"),
        value=(
            f"{voice_connected} kết nối • {playing} phát • {paused} tạm dừng\n"
            f"{queued} track trong hàng chờ • {len(bot.guilds)} guild\n"
            + (" • ".join(f"{k.lower()}: {v}" for k, v in sorted(by_state.items())) or "không có player")
        ),
        inline=False,
    )
    embed.add_field(
        name=tr(gid, "health_ytdlp"),
        value=f"`{_ytdlp_version()}` ({age_txt})",
        inline=True,
    )
    embed.add_field(
        name=tr(gid, "health_extraction"),
        value=(
            f"breaker: {'⛔ mở' if breaker['open'] else '✅ đóng'}"
            f" • trips: {breaker['trips']}\n"
            f"lỗi trích xuất: {m_now['extraction_errors']:.0f} / {m_all['extraction_errors']:.0f}"
            + (f"\n`{breaker['last_error'][:120]}`" if breaker["last_error"] else "")
        ),
        inline=True,
    )
    embed.add_field(name=tr(gid, "health_cookies"), value="\n".join(cookie_lines), inline=False)
    embed.add_field(
        name=tr(gid, "health_cache"),
        value=(
            f"{'on' if audio_stat.get('enabled') else 'off'} • {audio_stat.get('items', 0)} items • "
            f"{_fmt_bytes(audio_stat.get('size_bytes', 0))} / {_fmt_bytes(audio_stat.get('max_bytes', 0))}\n"
            f"hit rate: {'—' if hit_rate is None else f'{hit_rate * 100:.0f}%'}"
            f" ({m_all['cache_hits']:.0f}/{m_all['cache_misses']:.0f})"
        ),
        inline=True,
    )
    embed.add_field(
        name=tr(gid, "health_playback"),
        value=(
            f"phát: {m_now['tracks_played']:.0f} / {m_all['tracks_played']:.0f}"
            f" • lỗi: {m_now['tracks_failed']:.0f} / {m_all['tracks_failed']:.0f}\n"
            f"thời lượng: {_fmt_uptime(m_all['playback_seconds'])}"
        ),
        inline=True,
    )
    embed.add_field(
        name=tr(gid, "health_recovery"),
        value=(
            f"loop: {m_now['recoveries']:.0f} / {m_all['recoveries']:.0f}\n"
            f"voice resume: {m_now['voice_resumes']:.0f} / {m_all['voice_resumes']:.0f}\n"
            f"restart resume: {m_now['restart_resumes']:.0f} / {m_all['restart_resumes']:.0f}"
        ),
        inline=True,
    )
    embed.set_footer(text=f"{DATA_DIR} • pid {os.getpid()} • Python {platform.python_version()}")
    embed.timestamp = discord.utils.utcnow()
    await interaction.followup.send(embed=embed, ephemeral=True)


@bot.tree.command(name="cookies", description="🍪 Kiểm tra cookies.txt + phiên YouTube")
@app_commands.describe(refresh="Nạp lại runtime jar từ cookies.txt (dùng sau khi upload file mới)")
async def cookies_cmd(interaction: discord.Interaction, refresh: bool = False):
    """Debug cookies detection/parsing. Does NOT print sensitive cookie values.

    Reports the same verdict yt-dlp itself computes (LOGIN_INFO + a SAPISID-family cookie),
    because "the file is there and it is big" and "yt-dlp considers this session logged in"
    are different questions, and only the second one decides whether YouTube blocks us.
    """
    await interaction.response.defer(ephemeral=True, thinking=True)
    srcp = _resolve_cookie_path()
    bakp = None
    try:
        bakp = _sync_cookie_backup()
    except Exception:
        bakp = None

    reseeded = False
    if refresh:
        # Force a re-seed: drop the content stamp so the next seed rewrites the jar from the
        # export. Needed after replacing cookies.txt with a file of identical content, and to
        # recover a jar YouTube logged out.
        def _force_reseed() -> bool:
            with _COOKIE_JAR_LOCK:
                try:
                    os.remove(COOKIE_SEED_STAMP_FILE)
                except Exception:
                    pass
                return bool(_seed_runtime_cookiejar())
        try:
            reseeded = await asyncio.to_thread(_force_reseed)
        except Exception as e:
            log.warning("Forced cookie re-seed failed: %s", e)

    def _fmt_age(ts: float) -> str:
        secs = max(0, int(time.time() - ts))
        if secs < 90:
            return f"{secs}s ago"
        if secs < 5400:
            return f"{secs // 60}m ago"
        return f"{secs // 3600}h ago"

    embed = discord.Embed(title="🍪 Cookies & YouTube session", color=0xF1C40F)
    if refresh:
        embed.description = "♻️ Đã nạp lại runtime jar từ `cookies.txt`." if reseeded else "⚠️ Không nạp lại được (không tìm thấy `cookies.txt`?)."
    if _COOKIE_DEAUTH_AT:
        embed.description = ((embed.description or "") + "\n\n🚨 YouTube đã **đăng xuất** phiên cookie này "
                             f"({_fmt_age(_COOKIE_DEAUTH_AT)}). File export đã cũ — hãy export lại.").strip()

    # --- The user's export ---
    if srcp and os.path.exists(srcp):
        scan = scan_cookiefile(srcp)
        verdict = "✅ authenticated" if scan["authenticated"] else "❌ ANONYMOUS"
        detail = (
            f"`{srcp}`\n"
            f"size: `{os.path.getsize(srcp)}` bytes | cookie rows: `{scan['rows']}` | "
            f"youtube rows: `{scan['youtube_rows']}`\n"
            f"LOGIN_INFO: `{scan['has_login_info']}` | SAPISID-family: `{scan['has_sapisid']}`\n"
            f"verdict: **{verdict}**"
        )
        if scan["expired_auth"]:
            detail += f"\n⚠️ `{scan['expired_auth']}` auth cookie(s) already expired — re-export."
        embed.add_field(name="1. Your cookies.txt", value=detail, inline=False)
        if not scan["authenticated"]:
            embed.add_field(
                name="→ Fix",
                value=(
                    "Export again from a **logged-in** YouTube tab using an extension that keeps "
                    "**HttpOnly** cookies (`LOGIN_INFO` and `__Secure-*` are HttpOnly; many "
                    "exporters drop them silently). Do it in a throwaway browser profile and then "
                    "close the tab **without logging out** — logging out invalidates the cookies."
                ),
                inline=False,
            )
    else:
        embed.add_field(
            name="1. Your cookies.txt",
            value=(
                "⚠️ Original missing. The bot can use the saved backup."
                if bakp else
                "❌ Not found. Put `cookies.txt` next to the bot script or set `YTDLP_COOKIES_FILE`."
            ),
            inline=False,
        )

    # --- The live runtime jar: this is the thing that actually proves the session works ---
    if os.path.exists(COOKIE_RUNTIME_FILE):
        rscan = scan_cookiefile(COOKIE_RUNTIME_FILE)
        mtime = os.path.getmtime(COOKIE_RUNTIME_FILE)
        seeded = 0.0
        try:
            seeded = os.path.getmtime(COOKIE_SEED_STAMP_FILE)
        except Exception:
            pass
        # If yt-dlp has written the jar since it was seeded, YouTube's rotated cookies are
        # being kept. That is the single fact that distinguishes a healthy long-running
        # session from one that will die the next time YouTube rotates.
        rotating = mtime > seeded + 2 if seeded else False
        embed.add_field(
            name="2. Runtime jar (yt-dlp owns this)",
            value=(
                f"`{COOKIE_RUNTIME_FILE}`\n"
                f"rows: `{rscan['rows']}` | authenticated: `{rscan['authenticated']}`\n"
                f"last written: `{_fmt_age(mtime)}`\n"
                f"rotation persisted: {'✅ yes' if rotating else '⏳ not yet (play a track)'}"
            ),
            inline=False,
        )
    else:
        embed.add_field(
            name="2. Runtime jar (yt-dlp owns this)",
            value="(not seeded yet — it is created on first extraction)",
            inline=False,
        )

    # --- JS runtime: without it, cookies are ignored entirely ---
    js = _JS_RUNTIME_PATH or shutil.which("deno") or shutil.which("node")
    embed.add_field(
        name="3. JS runtime (required for the web/tv clients)",
        value=(
            f"`{js}`\nyt-dlp can solve the player challenge, so cookie-capable clients are usable."
            if js else
            "❌ **none found.** yt-dlp falls back to its JS-less client set (`android_vr`), which "
            "does **not support cookies** — so your cookies.txt is ignored and every request is "
            "anonymous. Install Deno or Node on PATH, or set `AUTO_INSTALL_DENO=1`."
        ),
        inline=False,
    )

    # --- What the last extraction actually produced ---
    sel = dict(_LAST_AUDIO_SELECTION)
    if sel:
        note = ""
        if not sel.get("audio_only"):
            note = "\n⚠️ muxed format = quality floor (itag 18, 44.1 kHz AAC)."
        elif sel.get("missing_pot"):
            note = "\n⚠️ served without a PO Token; a POT provider makes this stable."
        # Whether YouTube offered the Premium-only audio rung at all. This is the honest answer
        # to "tại sao chưa được 256kbps": no itag 774 in the list means the account is not
        # Premium and 251 (~128-160 kbps Opus, 48 kHz) is the real ceiling, not a bot bug.
        premium = sel.get("premium_audio_offered")
        if premium is True:
            note += "\n💎 Premium audio (itag 774, ~256kbps) is offered on this account."
        elif premium is False:
            note += ("\n🎧 Tài khoản không có Premium: YouTube không phát itag 774, nên"
                     " itag 251 (~128-160kbps Opus, 48 kHz) là mức cao nhất có thể.")
        embed.add_field(
            name="4. Last audio format chosen",
            value=(
                f"`{sel.get('format_id')}` · `{sel.get('acodec')}` · `{sel.get('abr')}` kbps · "
                f"`{sel.get('asr')}` Hz\nclient: `{sel.get('client')}` ({_fmt_age(sel.get('at') or time.time())})"
                f"{note}"
            ),
            inline=False,
        )

    if bakp and os.path.exists(bakp):
        embed.add_field(name="Backup", value=f"`{bakp}` (`{os.path.getsize(bakp)}` bytes)", inline=False)

    embed.set_footer(text="Không in giá trị cookie. Opus 256kbps (itag 774) chỉ có với YouTube Premium; tài khoản thường tối đa itag 251 (~160kbps).")
    await interaction.followup.send(embed=embed, ephemeral=True)

@bot.tree.command(name="panel", description="🎛️ Gửi panel điều khiển (persistent)")
async def panel(interaction: discord.Interaction):
    await interaction.response.defer()
    if not interaction.guild:
        return
    st = bot.music.state(interaction.guild)
    st.last_text_channel_id = interaction.channel_id
    msg = await deliver_music_panel(interaction.followup.send, st, wait=True)
    # remember (also caches the Message so refreshes skip a fetch_message round trip)
    st.remember_panel(msg)
    await interaction.followup.send(tr(interaction.guild.id, "panel_sent"), ephemeral=True)


@bot.tree.command(name="play", description="🎵 Phát từ URL hoặc tìm video YouTube để chọn")
@app_commands.describe(
    query="Từ khoá hoặc URL",
    next="Cho phát ngay sau bài hiện tại",
    limit="Nếu là playlist, giới hạn số bài",
    choose="Hiện danh sách khi nhập từ khoá (mặc định bật)",
)
async def play(
    interaction: discord.Interaction,
    query: str,
    next: bool = False,
    limit: app_commands.Range[int, 1, 200] = 50,
    choose: bool = True,
):
    q = _normalize_url(_sanitize_play_query(query))
    show_picker = bool(q and choose and not _is_probably_url(q))
    await interaction.response.defer(ephemeral=show_picker)
    if not interaction.guild:
        return
    if not q:
        await interaction.followup.send("❌ Từ khoá trống.", ephemeral=True)
        return
    if show_picker:
        await _send_youtube_picker(interaction, q, play_next=next)
        return

    st = bot.music.state(interaction.guild)
    vc_ch = await ensure_in_voice(interaction)
    if not vc_ch:
        return

    if not await connect_for_playback(interaction, st, vc_ch):
        return
    st.last_text_channel_id = interaction.channel_id
    st.ensure_player()

    # Spotify URL -> convert to search
    if "open.spotify.com" in q:
        converted = await spotify_to_search_query(q)
        if converted:
            q = converted

    # cache hit (single tracks by id/title)
    cached = cache_find(q) if re.fullmatch(r"[A-Za-z0-9_-]{11}", q) else None
    if cached:
        track = Track(
            id=cached.id,
            title=cached.title,
            webpage_url=cached.webpage_url,
            duration=cached.duration,
            thumbnail=cached.thumbnail,
            requester_id=interaction.user.id,
            channel=cached.channel,
        )
        if next:
            st.queue.appendleft(track)
        else:
            st.queue.append(track)
        st.wake()
        await st.update_panel_message()
        await interaction.followup.send(tr(interaction.guild.id, "queued", title=track.title))
        return

    tracks_to_add: List[Track] = []

    # FAST PATH: keyword query -> flat search (fewer requests, faster)
    if not _is_probably_url(q):
        try:
            picks = await search_tracks(q, limit=1, requester_id=interaction.user.id, allow_cache_fallback=False)
            if picks:
                tracks_to_add = [picks[0]]
                # remember in local cache
                if tracks_to_add[0].id and tracks_to_add[0].title and tracks_to_add[0].webpage_url:
                    cache_put_track(
                        CachedTrack(
                            id=tracks_to_add[0].id,
                            title=tracks_to_add[0].title,
                            webpage_url=tracks_to_add[0].webpage_url,
                            duration=tracks_to_add[0].duration,
                            thumbnail=tracks_to_add[0].thumbnail,
                            channel=tracks_to_add[0].channel,
                        )
                    )
        except Exception:
            tracks_to_add = []

        if not tracks_to_add:
            # fallback: queue as ytsearch query and resolve when playing (resilient, avoids extra lookup here)
            tracks_to_add = [
                Track(
                    id="",
                    title=f"🔎 {q}",
                    webpage_url=f"ytsearch1:{q}",
                    duration=None,
                    thumbnail=None,
                    requester_id=interaction.user.id,
                )
            ]
    else:
        # URL extract (single or playlist)
        try:
            info = await ytdlp_extract(q, limit=10, allow_playlist=True)
        except Exception as e:
            await interaction.followup.send(f"❌ yt-dlp lỗi: {e}")
            return

        if isinstance(info, dict) and info.get("entries"):
            entries = [e for e in (info.get("entries") or []) if e]
            for e in entries[: int(limit)]:
                t = Track.from_ytdlp_info(e, requester_id=interaction.user.id)
                if t.webpage_url:
                    tracks_to_add.append(t)
        else:
            t = Track.from_ytdlp_info(info, requester_id=interaction.user.id)
            tracks_to_add = [t]

        # cache extracted metadata (best-effort)
        for t in tracks_to_add[:10]:
            if t.id and t.title and t.webpage_url:
                cache_put_track(CachedTrack(
                    id=t.id, title=t.title, webpage_url=t.webpage_url,
                    duration=t.duration, thumbnail=t.thumbnail, channel=t.channel,
                ))

    if not tracks_to_add:
        await interaction.followup.send("❌ Không tìm thấy bài.")
        return

    if next:
        for t in reversed(tracks_to_add):
            st.queue.appendleft(t)
    else:
        for t in tracks_to_add:
            st.queue.append(t)
    st.wake()

    await st.update_panel_message()
    if len(tracks_to_add) == 1:
        await interaction.followup.send(tr(interaction.guild.id, "queued", title=tracks_to_add[0].title))
    else:
        await interaction.followup.send(tr(interaction.guild.id, "queued_many", count=len(tracks_to_add)))





_PLAY_QUERY_JUNK_PREFIX = re.compile(
    r"^(?:[\s\W_]*(?:đã thêm vào hàng đợi|added to queue|yt-dlp|now playing|đang phát)\s*:?)+",
    re.IGNORECASE,
)


def _sanitize_play_query(query: Optional[str]) -> str:
    """Dọn chuỗi người dùng dán vào /play.

    Người dùng hay copy nguyên tin nhắn của bot ("➕ Đã thêm vào hàng đợi: **Tên bài**") hoặc
    lựa chọn fallback của autocomplete ("🔎 yt-dlp: ...") rồi dán lại. Chuỗi đó đưa thẳng vào
    ytsearch1: thì YouTube trả 0 kết quả -> "did not return formats" + retry 2 lần vô ích.
    """
    q = (query or "").strip().replace("\n", " ")
    if not q:
        return ""
    if _is_probably_url(_normalize_url(q)):
        return q
    q = q.replace("**", "").replace("__", "").replace("`", "")
    q = _PLAY_QUERY_JUNK_PREFIX.sub("", q)
    # Bỏ emoji/ký hiệu đầu chuỗi (🔎 ➕ ▸ ...) nhưng giữ chữ có dấu.
    q = re.sub(r"^[^\w(\[]+", "", q)
    # Autocomplete name dạng "<gõ> ▸ <title> - mm:ss" -> lấy title
    if "▸" in q:
        q = q.split("▸", 1)[1]
        q = re.sub(r"\s-\s\d{1,2}:\d{2}(?::\d{2})?\s*$", "", q)
    return re.sub(r"\s+", " ", q).strip()[:200]


# ---------------------------------------------------------------------------------------------
# One YouTube search page is enough to fill Discord's dropdown.
PLAY_AC_SEARCH_LIMIT = max(5, min(20, _env_int("PLAY_AC_SEARCH_LIMIT", 15)))


def _youtube_video_results(
    entries: List[dict], requester_id: Optional[int]
) -> List[Tuple[Track, dict]]:
    results: List[Tuple[Track, dict]] = []
    seen: set[str] = set()
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        video_id = entry.get("id")
        title = entry.get("title")
        if not isinstance(video_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{11}", video_id):
            continue
        if video_id in seen or not isinstance(title, str) or not title.strip():
            continue
        try:
            track = Track.from_ytdlp_info(entry, requester_id=requester_id)
            host = urlsplit(track.webpage_url or "").hostname or ""
        except (TypeError, ValueError, AttributeError):
            continue
        if host != "youtu.be" and host != "youtube.com" and not host.endswith(".youtube.com"):
            continue
        seen.add(video_id)
        track.webpage_url = f"https://youtu.be/{video_id}"
        results.append((track, entry))
    return results


_PLAY_VERSIONS = {
    "live", "cover", "karaoke", "reaction", "remix", "slowed",
    "reverb", "nightcore", "sped", "acoustic", "lyrics",
}
_PLAY_OFFICIAL_MARKERS = {"official", "audio", "mv"}


def _video_length_label(track: Track, entry: dict) -> str:
    status = entry.get("live_status")
    if status == "is_live" or entry.get("is_live"):
        return "🔴 LIVE"
    if status == "is_upcoming":
        return "Premiere"
    duration = fmt_duration_mmss(track.duration)
    return duration if duration not in ("??:??", "00:00") and len(duration) <= 16 else ""


def _play_choice_name(track: Track, entry: dict, query: str) -> str:
    title = " ".join(track.title.split())
    duration = _video_length_label(track, entry)
    duration_suffix = f" · {duration}" if duration else ""
    channel = track.channel or ""
    if len(channel) > 20:
        channel = channel[:19].rstrip() + "…"
    channel_suffix = f" · {channel}" if channel else ""

    # Discord can filter by the text typed, including accents. Keep it visible
    # if the title spelling differs or truncation would cut it off.
    available = 68 - len(channel_suffix) - len(duration_suffix)
    visible = title if len(title) <= available else title[:available-1]
    prefix = f"{query} ▸ " if len(query) <= 52 and query.casefold() not in visible.casefold() else ""
    budget = max(68, len(prefix) + 32)
    available = budget - len(prefix) - len(duration_suffix)
    if available - len(channel_suffix) >= min(len(title), 26):
        available -= len(channel_suffix)
    else:
        channel_suffix = ""

    if len(title) > available:
        title = title[:available-1].rstrip() + "…"
    return prefix + title + channel_suffix + duration_suffix



async def play_autocomplete(
    interaction: discord.Interaction, current: str
) -> List[app_commands.Choice[str]]:
    """Return selectable YouTube videos within Discord's response window."""

    raw = _normalize_url(current or "")
    if _is_probably_url(raw):
        return []
    cur = _sanitize_play_query(raw)
    if len(cur) < AUTOCOMPLETE_MIN_CHARS:
        return []

    requester_id = interaction.user.id if interaction.user else None
    uid = int(requester_id or 0)
    gid = int(interaction.guild_id or 0)
    state_key = (uid, gid)

    # Leave time for Discord's response request even if search consumes its full budget.
    age = (discord.utils.utcnow() - interaction.created_at).total_seconds()
    # Reserve at least 0.9s for Discord's HTTP callback on a slow connection.
    budget = min(AUTOCOMPLETE_TIMEOUT, 2.1 - max(0.0, age))
    # Discord limits choice values to 100 characters. Preserve longer typed queries for Enter.
    fallback = []
    if len(cur) <= 100:
        name = tr(gid, "search_fallback", query=cur)
        if len(name) > 100:
            name = cur
        fallback = [app_commands.Choice(name=name, value=cur)]
    if budget <= 0 or len(cur) < AUTOCOMPLETE_NET_MIN_CHARS:
        return fallback

    async def _fetch() -> List[dict]:
        # Debounce prefixes. A full phrase can go straight to YouTube.
        delay = PLAY_AUTOCOMPLETE_DEBOUNCE_SEC if " " not in cur and len(cur) < 12 else 0
        if delay > 0:
            await asyncio.sleep(min(delay, budget / 4))
        log.debug("YouTube autocomplete search started interaction=%s", getattr(interaction, "id", None))
        return await ytdlp_search_flat(
            cur, limit=PLAY_AC_SEARCH_LIMIT, engine="yt", quick=True,
        )

    previous = _play_ac_tasks.get(state_key)
    if previous and previous[0] == cur and not previous[1].done():
        task = previous[1]
    else:
        if previous and not previous[1].done():
            previous[1].cancel()
        task = asyncio.create_task(asyncio.wait_for(_fetch(), timeout=budget))
        _play_ac_tasks[state_key] = (cur, task)

        def _cleanup(_t: asyncio.Task) -> None:
            if not _t.cancelled():
                _t.exception()
            cur_pair = _play_ac_tasks.get(state_key)
            if cur_pair and cur_pair[1] is _t:
                _play_ac_tasks.pop(state_key, None)

        task.add_done_callback(_cleanup)

    try:
        done, _ = await asyncio.wait({task}, timeout=budget)
        if not done:
            log.debug("YouTube autocomplete exceeded Discord response budget (guild=%s)", gid)
            return fallback
        entries = task.result()
    except asyncio.CancelledError:
        if not task.cancelled():
            raise
        return []
    except asyncio.TimeoutError:
        log.debug("YouTube autocomplete exceeded Discord response budget (guild=%s)", gid)
        entries = []
    except Exception as exc:
        log.debug("play autocomplete search failed: %s", exc)
        entries = []

    if not isinstance(entries, list):
        return fallback
    results = _rank_youtube_videos(cur, entries, requester_id)[:8]
    return [
        app_commands.Choice(name=_play_choice_name(track, entry, cur), value=track.webpage_url)
        for track, entry in results
    ] or fallback


@play.autocomplete("query")
async def _respond_play_autocomplete(interaction: discord.Interaction, current: str):
    started = time.monotonic()
    choices = await play_autocomplete(interaction, current)
    elapsed = time.monotonic() - started
    iid = getattr(interaction, "id", None)
    videos = sum(choice.value.startswith("https://") for choice in choices)
    log.debug("Autocomplete results interaction=%s videos=%s search_ms=%.0f", iid, videos, elapsed * 1000)
    try:
        await interaction.response.autocomplete(choices)
    except discord.HTTPException as exc:
        log.warning("Autocomplete response failed interaction=%s status=%s code=%s elapsed_ms=%.0f",
                    iid, exc.status, exc.code, (time.monotonic() - started) * 1000)
        raise
    log.debug("Autocomplete response sent interaction=%s elapsed_ms=%.0f", iid, (time.monotonic() - started) * 1000)
    return choices


def _rank_youtube_videos(
    query: str, entries: List[dict], requester_id: Optional[int]
) -> List[Tuple[Track, dict]]:
    results = _youtube_video_results(entries[:25], requester_id)
    query_norm = _norm_text(query)
    query_words = set(re.findall(r"\w+", query_norm))
    requested_versions = query_words & _PLAY_VERSIONS

    def relevance(result: Tuple[Track, dict]) -> int:
        track, entry = result
        title = _norm_text(track.title)
        title_words = set(re.findall(r"\w+", title))
        channel = _norm_text(track.channel or "")
        channel_words = set(re.findall(r"\w+", channel))
        versions = title_words & _PLAY_VERSIONS
        if entry.get("live_status") == "is_live" or entry.get("is_live"):
            versions.add("live")
        return (
            20 * title.startswith(query_norm)
            + 5 * len(query_words & title_words)
            + 3 * len(query_words & (channel_words - title_words))
            + 8 * len(requested_versions & versions)
            - 3 * len(versions - requested_versions)
            + 2 * bool(title_words & _PLAY_OFFICIAL_MARKERS)
        )

    results.sort(key=relevance, reverse=True)
    return results


async def _send_youtube_picker(
    interaction: discord.Interaction, query: str, *, play_next: bool = False, timeout: int = 10,
) -> None:
    if not query:
        await interaction.followup.send("❌ Từ khoá trống.", ephemeral=True)
        return
    try:
        entries = await asyncio.wait_for(
            ytdlp_search_flat(query, limit=20, engine="yt", strict=True), timeout=timeout,
        )
    except asyncio.TimeoutError:
        await interaction.followup.send(
            f"⏱️ YouTube chưa trả kết quả trong {timeout} giây. Hãy thử lại hoặc dán link video vào `/play`.",
            ephemeral=True,
        )
        return
    except Exception as exc:
        log.warning("Live YouTube search failed guild=%s: %s", interaction.guild.id, exc)
        await interaction.followup.send(
            "❌ Bot chưa kết nối được với tìm kiếm YouTube. Hãy thử lại hoặc dùng link video.",
            ephemeral=True,
        )
        return

    results = _rank_youtube_videos(query, entries, interaction.user.id)
    if not results:
        await interaction.followup.send("❌ YouTube không trả về video phù hợp.", ephemeral=True)
        return

    gid = interaction.guild.id
    embed = discord.Embed(
        title=tr(gid, "search_results"),
        description=f"**{panel_text(query, 200)}** · {tr(gid, 'search_count', count=len(results))}",
        color=0x2DD4BF,
    )
    descriptions = []
    for track, entry in results:
        channel = track.channel or ""
        if len(channel) > 70:
            channel = channel[:69].rstrip() + "…"
        descriptions.append(" · ".join(part for part in (channel, _video_length_label(track, entry)) if part))

    view = SearchPickView(
        [track for track, _ in results],
        guild_id=gid,
        user_id=interaction.user.id,
        descriptions=descriptions,
        play_next=play_next,
    )
    view.message = await interaction.followup.send(embed=embed, view=view, ephemeral=True, wait=True)


@bot.tree.command(name="search", description="🔎 Tìm video trực tiếp trên YouTube rồi chọn bài")
@app_commands.describe(query="Từ khoá")
async def search(interaction: discord.Interaction, query: str):
    await interaction.response.defer(ephemeral=True)
    if interaction.guild:
        await _send_youtube_picker(interaction, _sanitize_play_query(query), timeout=20)


@bot.tree.command(name="nowplaying", description="🎵 Xem bài đang phát")
async def nowplaying(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True)
    if not interaction.guild:
        return
    st = bot.music.state(interaction.guild)
    await deliver_music_panel(interaction.followup.send, st, ephemeral=True)


@bot.tree.command(name="queue", description="📜 Xem hàng đợi (có phân trang)")
async def queue_cmd(interaction: discord.Interaction):
    await interaction.response.defer()
    if not interaction.guild:
        return
    st = bot.music.state(interaction.guild)
    embed = build_queue_embed(st, page=0, per_page=10)
    await interaction.followup.send(embed=embed, view=QueueView(st, page=0, per_page=10))

@bot.tree.command(name="history", description="🕘 Xem lịch sử bài đã phát")
async def history_cmd(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True)
    if not interaction.guild:
        return
    st = bot.music.state(interaction.guild)
    await interaction.followup.send(embed=build_history_embed(st, limit=10), ephemeral=True)


@bot.tree.command(name="skip", description="⏭️ Skip bài hiện tại")
async def skip_cmd(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True)
    if not interaction.guild:
        return
    st = bot.music.state(interaction.guild)
    if not user_is_dj(interaction):
        await interaction.followup.send(tr(interaction.guild.id, "no_permission"), ephemeral=True)
        return
    if not await ensure_same_voice(interaction, st):
        return
    await st.skip()
    await interaction.followup.send(tr(interaction.guild.id, "skipped"), ephemeral=True)


@bot.tree.command(name="pause", description="⏸️ Pause")
async def pause_cmd(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True)
    if not interaction.guild:
        return
    st = bot.music.state(interaction.guild)
    if not user_is_dj(interaction):
        await interaction.followup.send(tr(interaction.guild.id, "no_permission"), ephemeral=True)
        return
    if not await ensure_same_voice(interaction, st):
        return
    await st.pause()
    await interaction.followup.send(tr(interaction.guild.id, "paused"), ephemeral=True)


@bot.tree.command(name="resume", description="▶️ Resume")
async def resume_cmd(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True)
    if not interaction.guild:
        return
    st = bot.music.state(interaction.guild)
    if not user_is_dj(interaction):
        await interaction.followup.send(tr(interaction.guild.id, "no_permission"), ephemeral=True)
        return
    if not await ensure_same_voice(interaction, st):
        return
    await st.resume()
    await interaction.followup.send(tr(interaction.guild.id, "resumed"), ephemeral=True)

@bot.tree.command(name="stop", description="⏹️ Stop và rời voice")
async def stop_cmd(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True)
    if not interaction.guild:
        return
    st = bot.music.state(interaction.guild)
    if not user_is_dj(interaction):
        await interaction.followup.send(tr(interaction.guild.id, "no_permission"), ephemeral=True)
        return
    if st.voice() and not await ensure_same_voice(interaction, st):
        return
    await st.stop()
    await interaction.followup.send(tr(interaction.guild.id, "stopped"), ephemeral=True)


@bot.tree.command(name="repeat", description="🔁 Đổi repeat: none/song/queue (cycle)")
async def repeat_cmd(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True)
    if not interaction.guild:
        return
    st = bot.music.state(interaction.guild)
    if not user_is_dj(interaction):
        await interaction.followup.send(tr(interaction.guild.id, "no_permission"), ephemeral=True)
        return
    if not await ensure_same_voice(interaction, st):
        return
    if st.repeat_mode == RepeatMode.NONE:
        st.repeat_mode = RepeatMode.ONE
    elif st.repeat_mode == RepeatMode.ONE:
        st.repeat_mode = RepeatMode.ALL
    else:
        st.repeat_mode = RepeatMode.NONE
    await st.update_panel_message()
    await interaction.followup.send(tr(interaction.guild.id, "repeat_set", mode=st.repeat_mode), ephemeral=True)


@bot.tree.command(name="shuffle", description="🔀 Bật/tắt shuffle")
async def shuffle_cmd(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True)
    if not interaction.guild:
        return
    st = bot.music.state(interaction.guild)
    if not user_is_dj(interaction):
        await interaction.followup.send(tr(interaction.guild.id, "no_permission"), ephemeral=True)
        return
    if not await ensure_same_voice(interaction, st):
        return
    st.shuffle = not st.shuffle
    await st.update_panel_message()
    await interaction.followup.send(tr(interaction.guild.id, "shuffle_on" if st.shuffle else "shuffle_off"), ephemeral=True)


@bot.tree.command(name="filter", description="🎛️ Set 1 filter (quick). Dùng panel để chọn multi-filter.")
@app_commands.describe(name="Tên filter (gõ để xem gợi ý)")
async def filter_cmd(interaction: discord.Interaction, name: str):
    await interaction.response.defer(ephemeral=True)
    if not interaction.guild:
        return
    st = bot.music.state(interaction.guild)
    if not user_is_dj(interaction):
        await interaction.followup.send(tr(interaction.guild.id, "no_permission"), ephemeral=True)
        return
    if not await ensure_same_voice(interaction, st):
        return
    name = name.lower().strip()
    if name not in AUDIO_FILTERS:
        await interaction.followup.send("❌ Filter không hợp lệ. Hãy chọn từ gợi ý (autocomplete) hoặc dùng Panel.", ephemeral=True)
        return
    st.filters = ["none"] if name == "none" else [name]
    st.filter_groups = _filters_to_groups(st.filters)
    gs = GuildSettings.get(interaction.guild.id)
    gs.default_filters = st.filters
    gs.persist()
    await st.update_panel_message()
    await interaction.followup.send(tr(interaction.guild.id, "filters_set", filters=", ".join(st.filters)), ephemeral=True)



@filter_cmd.autocomplete("name")
async def filter_name_autocomplete(
    interaction: discord.Interaction, current: str
) -> List[app_commands.Choice[str]]:
    """Autocomplete cho /filter để không cần /filters nữa."""
    cur = (current or "").lower().strip()
    # Accent-insensitive form for matching against the *descriptions*, which are Vietnamese:
    # this is what lets someone type "chuan hoa" and find "Chuẩn hoá âm lượng" without
    # switching to a Vietnamese keyboard. Filter keys themselves are ASCII, so `cur` is used
    # directly for those.
    cur_n = _norm_text(current or "")
    gid = interaction.guild.id if interaction.guild else None

    keys = sorted(AUDIO_FILTERS.keys())

    def _rank(k: str) -> tuple:
        if not cur:
            return (0 if k == "none" else 1, k)
        if k.startswith(cur):
            return (0, k)
        if cur in k:
            return (1, k)
        if cur_n and cur_n in _norm_text(filter_help(gid, k)):
            return (2, k)
        return (3, k)

    keys.sort(key=_rank)

    out: List[app_commands.Choice[str]] = []
    for k in keys:
        if cur and _rank(k)[0] >= 3:
            continue
        desc = filter_help(gid, k)
        name = f"{k} — {desc}" if desc else k
        if len(name) > 100:
            name = name[:97] + "…"
        out.append(app_commands.Choice(name=name, value=k))
        if len(out) >= 25:
            break
    return out

@bot.tree.command(
    name="sing",
    description="🎤 Sing-along (karaoke) — ưu tiên lyrics do bạn cung cấp (auto lyrics là tuỳ chọn)",
)
@app_commands.describe(
    action="start/stop",
    lyrics="Lyrics (LRC) bạn dán. Nếu để trống, có thể bật auto để bot tự tìm.",
    auto="Tự tìm lyrics (YouTube captions/LRCLib). Mặc định OFF (tôn trọng bản quyền).",
)
async def sing_cmd(
    interaction: discord.Interaction,
    action: str,
    lyrics: Optional[str] = None,
    auto: bool = False,
):
    await interaction.response.defer(ephemeral=True)
    if not interaction.guild:
        return
    st = bot.music.state(interaction.guild)

    action = (action or "").lower().strip()
    if action == "stop":
        await st.stop_sing()
        await interaction.followup.send("✅ Đã tắt sing-along.", ephemeral=True)
        return

    if action != "start":
        await interaction.followup.send("❌ action phải là `start` hoặc `stop`.", ephemeral=True)
        return

    if not st.current:
        await interaction.followup.send("❌ Hiện chưa có bài nào đang phát.", ephemeral=True)
        return

    # Auto-fetch only when user explicitly enables, OR env LYRICS_AUTO_ENABLE=1
    auto_fetch = True if auto else None

    try:
        await st.start_sing(interaction, lyrics, auto_karaoke=True, auto_fetch=auto_fetch)
        await interaction.followup.send("✅ Sing-along đã bật.", ephemeral=True)
    except ValueError as e:
        await interaction.followup.send(f"❌ {e}", ephemeral=True)
    except Exception as e:
        await interaction.followup.send(f"❌ Lỗi: {e}", ephemeral=True)


@bot.tree.command(name="volume", description=f"🔊 Set volume (10-{VOLUME_MAX_PERCENT})")
@app_commands.describe(percent=f"10..{VOLUME_MAX_PERCENT}")
async def volume_cmd(interaction: discord.Interaction, percent: app_commands.Range[int, 10, 200]):
    await interaction.response.defer(ephemeral=True)
    if not interaction.guild:
        return
    st = bot.music.state(interaction.guild)
    if not user_is_dj(interaction):
        await interaction.followup.send(tr(interaction.guild.id, "no_permission"), ephemeral=True)
        return
    if st.voice() and not await ensure_same_voice(interaction, st):
        return
    # enforce safe max volume
    try:
        percent = int(percent)
    except Exception:
        percent = 100
    if percent > VOLUME_MAX_PERCENT:
        percent = VOLUME_MAX_PERCENT
    # set_volume clamps and stores st.volume itself.
    await st.set_volume(percent / 100.0)
    gs = GuildSettings.get(interaction.guild.id)
    gs.default_volume = int(st.volume * 100)
    gs.persist()
    await st.update_panel_message()
    await interaction.followup.send(tr(interaction.guild.id, "volume_set", vol=int(st.volume * 100)), ephemeral=True)



@bot.tree.command(
    name="cache",
    description="💾 Quản lý disk audio cache (stats/clear)",
)
@app_commands.describe(action="stats/clear")
async def cache_cmd(interaction: discord.Interaction, action: str = "stats"):
    await interaction.response.defer(ephemeral=True)
    if not audio_cache:
        await interaction.followup.send("ℹ️ Audio cache đang tắt. Bật bằng env `AUDIO_CACHE_ENABLE=1`.", ephemeral=True)
        return

    action = (action or "").lower().strip()
    if action == "clear":
        await audio_cache.clear()
        await interaction.followup.send("✅ Đã xoá toàn bộ audio cache.", ephemeral=True)
        return

    st = await audio_cache.stats()
    size_mb = (st["size_bytes"] / (1024 * 1024)) if st["size_bytes"] else 0
    max_mb = (st["max_bytes"] / (1024 * 1024)) if st["max_bytes"] else 0
    await interaction.followup.send(
        f"💾 **Audio Cache**\n"
        f"• Items: `{st['items']}`\n"
        f"• Size: `{size_mb:.1f} MB` / `{max_mb:.0f} MB`\n"
        f"• Dir: `{st['dir']}`\n"
        f"• Mode: `{'blocking' if CACHE_BLOCKING_FIRST else 'background'}`\n"
        f"• Prefetch: `{'on' if CACHE_PREFETCH else 'off'}`",
        ephemeral=True,
    )

@bot.tree.command(name="audiofix", description="🛠️ Fix rè/méo tiếng & tăng rõ (hướng dẫn nhanh)")
async def audiofix(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True)
    if not interaction.guild:
        return

    tips = [
        "1) **Tăng bitrate Voice Channel**: Edit Channel → Bitrate (>= 64kbps, Nitro càng cao càng tốt).",
        "2) **Đừng để volume > 150%** nếu bạn đang bật bassboost (dễ méo).",
        "3) Thử filter: **clarity_hq** + **loudnorm** (hoặc chỉ clarity_hq).",
        "4) Nếu vẫn rè: thử **denoise** (tốn CPU hơn).",
        "5) Đảm bảo máy host không bị quá tải CPU/RAM và kết nối mạng ổn định."
    ]
    embed = discord.Embed(title="🛠️ Audio Fix Tips", description="\n".join(tips))
    await interaction.followup.send(embed=embed, ephemeral=True)



@bot.tree.command(name="seek", description="⏩ Seek (giây) — best-effort")
@app_commands.describe(seconds="Số giây tính từ đầu bài")
async def seek_cmd(interaction: discord.Interaction, seconds: app_commands.Range[int, 0, 24_000]):
    await interaction.response.defer(ephemeral=True)
    if not interaction.guild:
        return
    st = bot.music.state(interaction.guild)
    if not user_is_dj(interaction):
        await interaction.followup.send(tr(interaction.guild.id, "no_permission"), ephemeral=True)
        return
    if not await ensure_same_voice(interaction, st):
        return
    await st.seek(int(seconds))
    await interaction.followup.send(tr(interaction.guild.id, "seek_ok", sec=int(seconds)), ephemeral=True)


@bot.tree.command(name="restart", description="🔁 Restart bài hiện tại")
async def restart_cmd(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True)
    if not interaction.guild:
        return
    st = bot.music.state(interaction.guild)
    if not user_is_dj(interaction):
        await interaction.followup.send(tr(interaction.guild.id, "no_permission"), ephemeral=True)
        return
    if not await ensure_same_voice(interaction, st):
        return
    await st.restart()
    await interaction.followup.send(tr(interaction.guild.id, "restart_ok"), ephemeral=True)


@bot.tree.command(name="remove", description="🗑️ Xoá bài khỏi queue theo index")
@app_commands.describe(index="Số thứ tự trong /queue (bắt đầu từ 1)")
async def remove_cmd(interaction: discord.Interaction, index: app_commands.Range[int, 1, 10000]):
    await interaction.response.defer(ephemeral=True)
    if not interaction.guild:
        return
    st = bot.music.state(interaction.guild)
    if not user_is_dj(interaction):
        await interaction.followup.send(tr(interaction.guild.id, "no_permission"), ephemeral=True)
        return
    if st.voice() and not await ensure_same_voice(interaction, st):
        return
    i = int(index) - 1
    if i < 0 or i >= len(st.queue):
        await interaction.followup.send("❌ Index không hợp lệ.", ephemeral=True)
        return
    items = list(st.queue)
    removed = items.pop(i)
    st.queue = deque(items)
    await st.update_panel_message()
    await interaction.followup.send(tr(interaction.guild.id, "removed_ok", title=removed.title), ephemeral=True)


@bot.tree.command(name="move", description="🔀 Đổi vị trí bài trong queue")
@app_commands.describe(src="Vị trí hiện tại", dst="Vị trí mới")
async def move_cmd(interaction: discord.Interaction, src: app_commands.Range[int, 1, 10000], dst: app_commands.Range[int, 1, 10000]):
    await interaction.response.defer(ephemeral=True)
    if not interaction.guild:
        return
    st = bot.music.state(interaction.guild)
    if not user_is_dj(interaction):
        await interaction.followup.send(tr(interaction.guild.id, "no_permission"), ephemeral=True)
        return
    if st.voice() and not await ensure_same_voice(interaction, st):
        return
    s = int(src) - 1
    d = int(dst) - 1
    items = list(st.queue)
    if s < 0 or s >= len(items) or d < 0 or d >= len(items):
        await interaction.followup.send("❌ Index không hợp lệ.", ephemeral=True)
        return
    t = items.pop(s)
    items.insert(d, t)
    st.queue = deque(items)
    await st.update_panel_message()
    await interaction.followup.send(tr(interaction.guild.id, "moved_ok"), ephemeral=True)

@bot.tree.command(name="jump", description="⏩ Nhảy tới bài trong queue (phát ngay)")
@app_commands.describe(index="Số thứ tự trong /queue (bắt đầu từ 1)")
async def jump_cmd(interaction: discord.Interaction, index: app_commands.Range[int, 1, 10000]):
    await interaction.response.defer(ephemeral=True)
    if not interaction.guild:
        return
    st = bot.music.state(interaction.guild)
    if not user_is_dj(interaction):
        await interaction.followup.send(tr(interaction.guild.id, "no_permission"), ephemeral=True)
        return
    if st.voice() and not await ensure_same_voice(interaction, st):
        return
    i = int(index) - 1
    if i < 0 or i >= len(st.queue):
        await interaction.followup.send("❌ Index không hợp lệ.", ephemeral=True)
        return
    items = list(st.queue)
    chosen = items.pop(i)
    st.queue = deque(items)
    # put chosen as next, then skip current
    st.queue.appendleft(chosen)
    st.wake()
    await st.update_panel_message()
    await st.skip()
    await interaction.followup.send(f"⏩ Jump: **{chosen.title}**", ephemeral=True)


@bot.tree.command(name="mix", description="🔀 Trộn ngẫu nhiên thứ tự queue ngay lập tức")
async def mix_cmd(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True)
    if not interaction.guild:
        return
    st = bot.music.state(interaction.guild)
    if not user_is_dj(interaction):
        await interaction.followup.send(tr(interaction.guild.id, "no_permission"), ephemeral=True)
        return
    if st.voice() and not await ensure_same_voice(interaction, st):
        return
    if len(st.queue) < 2:
        await interaction.followup.send("ℹ️ Queue quá ít để trộn.", ephemeral=True)
        return
    import random
    items = list(st.queue)
    random.shuffle(items)
    st.queue = deque(items)
    await st.update_panel_message()
    await interaction.followup.send("🔀 Đã trộn queue.", ephemeral=True)


@bot.tree.command(name="clear", description="🧹 Xoá toàn bộ queue")
async def clear_cmd(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True)
    if not interaction.guild:
        return
    st = bot.music.state(interaction.guild)
    if not user_is_dj(interaction):
        await interaction.followup.send(tr(interaction.guild.id, "no_permission"), ephemeral=True)
        return
    if st.voice() and not await ensure_same_voice(interaction, st):
        return
    st.queue.clear()
    await st.update_panel_message()
    await interaction.followup.send(tr(interaction.guild.id, "cleared_ok"), ephemeral=True)


@bot.tree.command(name="autoplay", description="📻 Bật/tắt autoplay (radio khi hết queue)")
@app_commands.describe(on="true/false")
async def autoplay_cmd(interaction: discord.Interaction, on: bool):
    await interaction.response.defer(ephemeral=True)
    if not interaction.guild:
        return
    if not user_is_dj(interaction):
        await interaction.followup.send(tr(interaction.guild.id, "no_permission"), ephemeral=True)
        return
    gs = GuildSettings.get(interaction.guild.id)
    gs.autoplay = bool(on)
    gs.persist()
    await interaction.followup.send(tr(interaction.guild.id, "autoplay_on" if gs.autoplay else "autoplay_off"), ephemeral=True)


@bot.tree.command(name="247", description="🟢/🔴 Bật/tắt chế độ 24/7 (bot không tự rời khi hết queue)")
@app_commands.describe(on="true/false")
async def stay_cmd(interaction: discord.Interaction, on: bool):
    """The single 24/7 toggle. `/settings 247` was removed as a duplicate of this."""
    await interaction.response.defer(ephemeral=True)
    if not interaction.guild:
        return
    if not user_is_dj(interaction):
        await interaction.followup.send(tr(interaction.guild.id, "no_permission"), ephemeral=True)
        return
    gs = GuildSettings.get(interaction.guild.id)
    gs.stay_247 = bool(on)
    gs.persist()

    # Turning 24/7 on has to clear any countdown already running, otherwise the player loop
    # keeps the stale _idle_since and -- as soon as 24/7 is turned back off later -- sees an
    # elapsed timer and disconnects instantly. Turning it off just re-arms the timer from now.
    st = bot.music.get(interaction.guild.id)
    if st is not None:
        st._idle_since = None if gs.stay_247 else time.time()

    await interaction.followup.send(tr(interaction.guild.id, "stay_on" if gs.stay_247 else "stay_off"), ephemeral=True)

@bot.tree.command(name="sleep", description="⏲️ Hẹn giờ tự stop (phút). 0 để huỷ.")
@app_commands.describe(minutes="0 để huỷ, tối đa 720")
async def sleep_cmd(interaction: discord.Interaction, minutes: app_commands.Range[int, 0, 720]):
    await interaction.response.defer(ephemeral=True)
    if not interaction.guild:
        return
    st = bot.music.state(interaction.guild)
    if not user_is_dj(interaction):
        await interaction.followup.send(tr(interaction.guild.id, "no_permission"), ephemeral=True)
        return
    # If bot is in voice, require same voice; if not, allow setting anyway
    if st.voice() and not await ensure_same_voice(interaction, st):
        return
    await st.set_sleep(int(minutes))
    if minutes == 0:
        await interaction.followup.send("⏲️ Sleep timer: **CANCELLED**", ephemeral=True)
    else:
        await interaction.followup.send(f"⏲️ Sleep timer: **{int(minutes)} phút**", ephemeral=True)


@bot.tree.command(name="language", description="🌍 Đổi ngôn ngữ bot")
@app_commands.describe(lang="vi/en")
async def language_cmd(interaction: discord.Interaction, lang: str):
    await interaction.response.defer(ephemeral=True)
    if not interaction.guild:
        return
    lang = lang.lower().strip()
    if lang not in ("vi", "en"):
        await interaction.followup.send("❌ Chỉ hỗ trợ: vi, en", ephemeral=True)
        return
    gs = GuildSettings.get(interaction.guild.id)
    gs.language = lang
    gs.persist()
    await interaction.followup.send("✅ OK", ephemeral=True)


# ---- Settings group ----
settings_group = app_commands.Group(name="settings", description="⚙️ Cấu hình bot (Manage Server / DJ)")


@settings_group.command(name="show", description="Xem settings")
async def settings_show(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True)
    if not interaction.guild:
        return
    gs = GuildSettings.get(interaction.guild.id)
    dj = f"<@&{gs.dj_role_id}>" if gs.dj_role_id else "(none)"
    rc = f"<#{gs.request_channel_id}>" if gs.request_channel_id else "(none)"
    embed = discord.Embed(title="⚙️ Settings", color=discord.Color.gold())
    embed.add_field(name="Language", value=gs.language, inline=True)
    embed.add_field(name="DJ role", value=dj, inline=True)
    embed.add_field(name="Request channel", value=rc, inline=True)
    embed.add_field(name="Leave timeout", value=f"{gs.leave_timeout_sec}s", inline=True)
    embed.add_field(name="Autoplay", value="on" if gs.autoplay else "off", inline=True)
    embed.add_field(name="24/7", value="on" if gs.stay_247 else "off", inline=True)
    embed.add_field(name="Default volume", value=f"{gs.default_volume}%", inline=True)
    embed.add_field(name="Default filters", value=", ".join(gs.default_filters or ['none']), inline=False)
    await interaction.followup.send(embed=embed, ephemeral=True)


@settings_group.command(name="djrole", description="Set DJ role (nếu set thì chỉ DJ/Manage Server được điều khiển)")
@app_commands.describe(role="Role DJ (bỏ trống để xoá)")
async def settings_djrole(interaction: discord.Interaction, role: Optional[discord.Role] = None):
    await interaction.response.defer(ephemeral=True)
    if not interaction.guild:
        return
    if not interaction.user.guild_permissions.manage_guild:  # type: ignore
        await interaction.followup.send(tr(interaction.guild.id, "no_permission"), ephemeral=True)
        return
    gs = GuildSettings.get(interaction.guild.id)
    gs.dj_role_id = role.id if role else None
    gs.persist()
    await interaction.followup.send(tr(interaction.guild.id, "settings_saved"), ephemeral=True)


@settings_group.command(name="request_channel", description="Set channel announce nowplaying (bỏ trống để dùng channel lệnh)")
@app_commands.describe(channel="Channel")
async def settings_request_channel(interaction: discord.Interaction, channel: Optional[discord.TextChannel] = None):
    await interaction.response.defer(ephemeral=True)
    if not interaction.guild:
        return
    if not interaction.user.guild_permissions.manage_guild:  # type: ignore
        await interaction.followup.send(tr(interaction.guild.id, "no_permission"), ephemeral=True)
        return
    gs = GuildSettings.get(interaction.guild.id)
    gs.request_channel_id = channel.id if channel else None
    gs.persist()
    await interaction.followup.send(tr(interaction.guild.id, "settings_saved"), ephemeral=True)


@settings_group.command(name="leave_timeout", description="Set auto-leave timeout (giây)")
@app_commands.describe(seconds=">=30")
async def settings_leave_timeout(interaction: discord.Interaction, seconds: app_commands.Range[int, 30, 36000]):
    await interaction.response.defer(ephemeral=True)
    if not interaction.guild:
        return
    if not interaction.user.guild_permissions.manage_guild:  # type: ignore
        await interaction.followup.send(tr(interaction.guild.id, "no_permission"), ephemeral=True)
        return
    gs = GuildSettings.get(interaction.guild.id)
    gs.leave_timeout_sec = int(seconds)
    gs.persist()
    await interaction.followup.send(tr(interaction.guild.id, "settings_saved"), ephemeral=True)


@settings_group.command(name="autoplay", description="Set autoplay on/off")
@app_commands.describe(on="true/false")
async def settings_autoplay(interaction: discord.Interaction, on: bool):
    await interaction.response.defer(ephemeral=True)
    if not interaction.guild:
        return
    if not interaction.user.guild_permissions.manage_guild:  # type: ignore
        await interaction.followup.send(tr(interaction.guild.id, "no_permission"), ephemeral=True)
        return
    gs = GuildSettings.get(interaction.guild.id)
    gs.autoplay = bool(on)
    gs.persist()
    await interaction.followup.send(tr(interaction.guild.id, "settings_saved"), ephemeral=True)


# NOTE: there is deliberately no `/settings 247` here. It used to exist alongside the top-level
# `/247` and both wrote the same gs.stay_247 field, so the bot shipped two slash commands doing
# one job -- with *different* permission gates (this one wanted manage_guild, /247 wants DJ) and
# different replies ("settings_saved" vs the actual on/off state). `/247` is the one kept: it is
# discoverable at top level, it tells you which state you ended up in, and its DJ gate matches
# the other playback commands (/skip, /stop) rather than the server-admin ones.


bot.tree.add_command(settings_group)
