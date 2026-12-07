"""
main.py — Discord Music Bot entry point.
Auto-loads every *_cog.py in the same directory.
"""
from __future__ import annotations
import os, sys, time, asyncio, signal, atexit, logging, shutil
from importlib.metadata import version
from pathlib import Path
from typing import Optional
import subprocess
import discord
from discord.ext import commands, tasks
from core import (
    get_discord_token, FFMPEG_PATH, FFMPEG_THREADS, FFMPEG_FILTER_THREADS,
    _HOST_OS, _HOST_ARCH, _VISIBLE_CPUS, EFFECTIVE_CPUS,
    DATA_DIR, RESUME_ENABLE, RESUME_DELAY_SEC,
    RESUME_MAX_AGE_SEC, RESUME_MIN_POSITION, PLAYER_SUPERVISOR_INTERVAL,
    log, state_store, track_cache_store, resume_store, metrics,
    MusicState, MusicManager, GuildSettings, PlayerLoopState, Track,
    validate_audio_pipeline, ffmpeg_http_reconnect_flags, ensure_youtube_stack,
    spawn_bg, PersistentMusicView, intents, tr, fmt_duration,
    PLAYER_STALL_SECONDS, PLAYER_WATCHDOG_TICK,
    YTDLP_WORKERS, YTDLP_CONCURRENCY,
)

class MusicCommandTree(discord.app_commands.CommandTree):
    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        data = interaction.data or {}
        if data.get("name") == "play":
            ids = self.client.play_command_ids
            received = str(data.get("id"))
            expected = ids.get(interaction.guild_id, ids.get(None))
            logger = log.warning if expected and received != expected else log.debug
            logger("Discord /play received interaction=%s type=%s bot=%s guild=%s command=%s expected=%s",
                   interaction.id, interaction.type.name, interaction.application_id, interaction.guild_id,
                   received, expected)
        return True

    async def on_error(self, interaction: discord.Interaction, error: discord.app_commands.AppCommandError, /) -> None:
        cause = getattr(error, "original", error)
        if isinstance(cause, discord.HTTPException) and cause.code in (10062, 40060):
            log.debug("Discord interaction %s expired or was already acknowledged (code=%s)",
                      interaction.id, cause.code)
            return
        await super().on_error(interaction, error)


class UltimateMusicBot(commands.Bot):
    def __init__(self):
        super().__init__(command_prefix=[], intents=intents, tree_cls=MusicCommandTree)
        self.music = MusicManager(self)
        self.play_command_ids = {}
        self.start_time = time.time()
        self._resume_restored: bool = False

    async def setup_hook(self) -> None:
        try:
            revision = subprocess.check_output(
                ["git", "rev-parse", "--short", "HEAD"], cwd=Path(__file__).resolve().parent,
                stderr=subprocess.DEVNULL, timeout=2, text=True,
            ).strip()
        except (OSError, subprocess.SubprocessError):
            revision = "unknown"
        log.info("Bot revision=%s discord.py=%s", revision, discord.__version__)
        _install_shutdown_handlers()
        self.add_view(PersistentMusicView())
        await self._load_cogs()
        await self._sync_commands()
        dev_guild = os.getenv("DEV_GUILD_ID") or os.getenv("SYNC_GUILD_ID") or os.getenv("GUILD_ID")
        if dev_guild:
            try:
                guild = discord.Object(id=int(dev_guild))
                self.tree.copy_global_to(guild=guild)
                await self._sync_commands(guild=guild)
            except Exception as e:
                log.warning("guild tree.sync failed: %s", e)

    async def _sync_commands(self, *, guild: Optional[discord.Object] = None) -> None:
        scope = str(guild.id) if guild else "global"
        try:
            synced = await self.tree.sync(guild=guild)
        except discord.HTTPException:
            log.exception("Discord slash command sync failed (scope=%s)", scope)
            return
        play = next((command for command in synced if command.name == "play"), None)
        if play:
            self.play_command_ids[guild.id if guild else None] = str(play.id)
        options = {option.name: option for option in play.options} if play else {}
        if getattr(options.get("query"), "autocomplete", False) and "choose" in options:
            log.info("Discord /play synced (scope=%s, command=%s, autocomplete enabled, choose available)",
                     scope, play.id)
        else:
            log.warning("Discord /play sync returned an incomplete command (scope=%s, options=%s)",
                        scope, ", ".join(options) or "none")

    async def _load_cogs(self) -> None:
        bot_dir = Path(__file__).resolve().parent
        for path in sorted(bot_dir.glob("*_cog.py")):
            module_name = path.stem
            try:
                await self.load_extension(module_name)
                log.info("Loaded cog: %s", module_name)
            except Exception as e:
                log.error("Failed to load cog %s: %s", module_name, e)

    async def on_ready(self):
        log.info("Logged in as %s (id=%s)", self.user, self.user.id if self.user else "?")
        if not auto_save.is_running():
            auto_save.start()
        if not player_supervisor.is_running():
            player_supervisor.start()
        if not self._resume_restored:
            self._resume_restored = True
            spawn_bg(restore_resume_state(), name="resume_restore")

    async def close(self) -> None:
        try:
            save_resume_state(reason="close")
        except Exception as e:
            log.warning("Resume save on close failed: %r", e)
        try:
            state_store.save()
            track_cache_store.save()
            metrics.save()
        except Exception as e:
            log.warning("Store flush on close failed: %r", e)
        await super().close()

    async def on_voice_state_update(self, member: discord.Member,
                                     before: discord.VoiceState, after: discord.VoiceState) -> None:
        if member.id != self.user.id:
            return
        guild = member.guild
        st = self.music.get(guild.id)
        if st is None:
            return
        if after.channel and before.channel and after.channel.id != before.channel.id:
            st.last_voice_channel_id = after.channel.id
            spawn_bg(st._safe_announce_notice(tr(guild.id, "voice_moved", channel=after.channel.name)),
                      name=f"voice_move:{guild.id}")
            return
        if after.channel is None and before.channel is not None:
            if st.is_intentional_disconnect():
                st.clear_intentional_disconnect()
                return
            if st.current is None:
                return
            if st.player_state not in (PlayerLoopState.PLAYING, PlayerLoopState.RESOLVING):
                return
            spawn_bg(st.resume_voice_playback(reason="voice_state_update"),
                      name=f"voice_resume:{guild.id}")

    async def on_guild_remove(self, guild: discord.Guild):
        st = self.music._states.pop(guild.id, None)
        if st is None:
            return
        task = getattr(st, "_player_task", None)
        if task is not None and not task.done():
            task.cancel()
        try:
            vc = st.voice()
            if vc and vc.is_connected():
                st.mark_intentional_disconnect()
                await vc.disconnect(force=True)
        except Exception as e:
            log.debug("on_guild_remove disconnect failed guild=%s: %r", guild.id, e)


bot = UltimateMusicBot()



# ---- Background tasks ----
@tasks.loop(minutes=2)
async def auto_save():
    try:
        state_store.save()
        track_cache_store.save()
        metrics.save()
    except Exception:
        pass
    for gid, st in list(bot.music._states.items()):
        vc = st.voice()
        if not vc or not vc.is_connected() or not vc.channel:
            continue
        gs = GuildSettings.get(gid)
        if gs.stay_247:
            continue
        try:
            members = [m for m in vc.channel.members if not m.bot]
            if not members and not st.queue and not (vc.is_playing() or vc.is_paused()):
                if st._idle_since is None:
                    st._idle_since = time.time()
        except Exception:
            continue


@tasks.loop(seconds=PLAYER_SUPERVISOR_INTERVAL)
async def player_supervisor():
    if bot.is_closed():
        return
    now = time.monotonic()
    for gid, st in list(bot.music._states.items()):
        try:
            task = getattr(st, "_player_task", None)
            if task is None or task.done():
                if task is not None and not task.cancelled():
                    try:
                        exc = task.exception()
                    except asyncio.InvalidStateError:
                        exc = None
                    log.error("Supervisor: player loop guild=%s was dead (%r)", gid, exc)
                else:
                    log.warning("Supervisor: player loop guild=%s not running -- starting", gid)
                st.ensure_player()
                st.note_recovery()
                continue
            if st.player_state != PlayerLoopState.PLAYING:
                continue
            vc = st.voice()
            if vc is None or not vc.is_connected() or vc.is_paused():
                continue
            if st._frames_advanced():
                continue
            if now - st._stall_since < max(PLAYER_STALL_SECONDS, PLAYER_WATCHDOG_TICK * 1.5):
                continue
            log.error("Supervisor: guild=%s stuck PLAYING frozen %.0fs -- recovering",
                      gid, now - st._stall_since)
            st.note_recovery()
            st._force_end("supervisor_stall")
            st.wake()
        except Exception as e:
            log.warning("Supervisor sweep failed guild=%s: %r", gid, e)


# ---- Graceful shutdown + resume ----
_RESUME_SAVED: bool = False


def save_resume_state(*, reason: str, only_if_busy: bool = False) -> int:
    global _RESUME_SAVED
    if _RESUME_SAVED:
        return 0
    states = getattr(bot, "music", None)
    if states is None:
        return 0
    guilds = {}
    for gid, st in list(states._states.items()):
        try:
            snap = st.resume_snapshot()
            if snap:
                guilds[str(gid)] = snap
        except Exception:
            continue
    if only_if_busy and not guilds:
        return 0
    resume_store.data = {"saved_at": int(time.time()), "guilds": guilds}
    resume_store.save()
    _RESUME_SAVED = True
    log.info("Resume state saved (%s): %d guild(s), reason=%s",
             resume_store.path, len(guilds), reason)
    return len(guilds)




async def restore_resume_state() -> int:
    if not RESUME_ENABLE:
        return 0
    await asyncio.sleep(RESUME_DELAY_SEC)
    raw = resume_store.data
    if not isinstance(raw, dict):
        return 0
    saved_at = int(raw.get("saved_at") or 0)
    if saved_at and (time.time() - saved_at) > RESUME_MAX_AGE_SEC:
        log.info("Resume snapshot too old (%ds); ignoring.",
                 int(time.time() - saved_at))
        return 0
    guilds = raw.get("guilds")
    if not isinstance(guilds, dict) or not guilds:
        return 0
    restored = 0
    for gid_str, snap in guilds.items():
        try:
            gid = int(gid_str)
            guild = bot.get_guild(gid)
            if guild is None:
                continue
            st = bot.music.state(guild)
            current, position, queued = st.apply_resume_snapshot(snap)
            vc_id = snap.get("voice_channel_id")
            vc_ch = guild.get_channel(vc_id) if vc_id else None
            if current is not None and isinstance(vc_ch, discord.VoiceChannel):
                try:
                    await st.connect(vc_ch)
                except Exception as e:
                    log.warning("Resume connect failed guild=%s: %r", gid, e)
                    if queued:
                        spawn_bg(st._safe_announce_notice(
                            tr(gid, "resumed_queue_only", count=queued)),
                            name=f"resume_q:{gid}")
                        restored += 1
                    continue
                st.current = current
                st._manual_replay = True
                st._manual_seek_to = position if position >= RESUME_MIN_POSITION else 0
                st.ensure_player()
                st.wake()
                metrics.bump("restart_resumes")
                restored += 1
                spawn_bg(st._safe_announce_notice(
                    tr(gid, "resumed_after_restart", title=current.title,
                       pos=fmt_duration(position), count=queued)),
                    name=f"resume_notice:{gid}")
            elif queued:
                st.ensure_player()
                spawn_bg(st._safe_announce_notice(
                    tr(gid, "resumed_queue_only", count=queued)),
                    name=f"resume_q:{gid}")
                restored += 1
        except Exception as e:
            log.warning("Resume failed guild=%s: %r", gid_str, e)
    if restored:
        log.info("Restored %d guild(s) from resume snapshot.", restored)
    resume_store.data = {"saved_at": 0, "guilds": {}}
    resume_store.save()
    return restored



def _install_shutdown_handlers() -> None:
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    def _shutdown(signame: str) -> None:
        log.warning("Received %s -- saving state", signame)
        save_resume_state(reason=signame.lower())
        spawn_bg(bot.close(), name=f"shutdown:{signame}")
    for signame in ("SIGTERM", "SIGINT"):
        sig = getattr(signal, signame, None)
        if sig is None:
            continue
        try:
            loop.add_signal_handler(sig, _shutdown, signame)
            continue
        except (NotImplementedError, RuntimeError, AttributeError):
            pass
        try:
            def _win_handler(signum, frame, _name=signame):
                log.warning("Received %s -- saving state", _name)
                save_resume_state(reason=_name.lower())
                try:
                    loop.call_soon_threadsafe(
                        lambda: spawn_bg(bot.close(), name="shutdown"))
                except RuntimeError:
                    pass
            signal.signal(sig, _win_handler)
        except (ValueError, OSError, AttributeError) as e:
            log.debug("Cannot install %s handler: %r", signame, e)


@atexit.register
def _save_resume_at_exit() -> None:
    try:
        save_resume_state(reason="atexit", only_if_busy=True)
    except Exception:
        pass


def main() -> None:
    token = get_discord_token()
    if not token:
        raise RuntimeError("Missing DISCORD_TOKEN env var.")
    ff = FFMPEG_PATH
    if shutil.which(ff) is None and not (os.path.isabs(ff) and os.path.exists(ff)):
        raise RuntimeError(
            f"FFmpeg not found (FFMPEG_PATH={ff!r}). Install FFmpeg or set FFMPEG_PATH in .env."
        )
    # Log OS detection and CPU config
    log.info(
        "Host: OS=%s arch=%s | CPUs: visible=%d, effective=%d (cgroup-aware) | "
        "FFmpeg threads=%d filter_threads=%d | yt-dlp workers=%d concurrency=%d",
        _HOST_OS, _HOST_ARCH, _VISIBLE_CPUS, EFFECTIVE_CPUS,
        FFMPEG_THREADS, FFMPEG_FILTER_THREADS, YTDLP_WORKERS, YTDLP_CONCURRENCY,
    )
    try:
        import nacl  # noqa: F401
    except Exception:
        raise RuntimeError("PyNaCl not installed. pip install PyNaCl")
    try:
        validate_audio_pipeline()
        ffmpeg_http_reconnect_flags()
    except Exception as e:
        log.warning("Audio preflight failed: %s", e)
    try:
        ensure_youtube_stack()
    except Exception as e:
        log.warning("YouTube stack preflight failed: %s", e)
    log.info("Discord voice libraries: discord.py=%s, davey=%s", discord.__version__, version("davey"))
    bot.run(token, log_handler=None)


if __name__ == "__main__":
    main()
