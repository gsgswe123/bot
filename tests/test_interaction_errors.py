from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest


@pytest.mark.asyncio
@pytest.mark.parametrize("code", [10062, 40060, 50013])
async def test_command_tree_only_suppresses_expired_or_duplicate_interactions(
    code, monkeypatch, tmp_path
):
    monkeypatch.setenv("MUSICBOT_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("YTDLP_COOKIES_FILE", "")
    import discord
    import main

    default_handler = AsyncMock()
    monkeypatch.setattr(discord.app_commands.CommandTree, "on_error", default_handler)
    response = SimpleNamespace(status=400, reason="Bad Request")
    error = discord.HTTPException(response, {"code": code, "message": "Discord rejected response"})
    interaction = SimpleNamespace(id=123)
    wrapped = discord.app_commands.CommandInvokeError(SimpleNamespace(name="play"), error)
    await main.bot.tree.on_error(interaction, wrapped)

    if code == 50013:
        default_handler.assert_awaited_once_with(interaction, wrapped)
    else:
        default_handler.assert_not_awaited()


@pytest.mark.asyncio
async def test_late_autocomplete_returns_without_waiting_for_search(monkeypatch, tmp_path):
    monkeypatch.setenv("MUSICBOT_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("YTDLP_COOKIES_FILE", "")
    import command_handlers as handlers
    import discord

    search = AsyncMock()
    monkeypatch.setattr(handlers, "ytdlp_search_flat", search)
    response = SimpleNamespace(is_done=Mock(return_value=False), autocomplete=AsyncMock())
    interaction = SimpleNamespace(
        id=123, response=response,
        user=SimpleNamespace(id=456), guild_id=789,
        created_at=discord.utils.utcnow() - timedelta(seconds=3),
    )
    await handlers.play._invoke_autocomplete(
        interaction, "query", SimpleNamespace(query="example song")
    )
    response.autocomplete.assert_awaited_once_with([])
    search.assert_not_awaited()


@pytest.mark.asyncio
async def test_play_autocomplete_returns_youtube_video_links(monkeypatch, tmp_path):
    monkeypatch.setenv("MUSICBOT_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("YTDLP_COOKIES_FILE", "")
    import command_handlers as handlers
    import discord

    entries = [
        {"id": "j8U06veqxdU", "title": "Sóng Gió | Official Music Video",
         "url": "https://www.youtube.com/watch?v=j8U06veqxdU", "duration": 351,
         "channel": "JACK", "uploader": "Ignored alias"},
        {"id": "example1234", "title": "Sóng Gió Acoustic",
         "url": "https://www.youtube.com/watch?v=example1234", "duration": 260},
    ]
    search = AsyncMock(return_value=entries)
    monkeypatch.setattr(handlers, "_play_ac_tasks", {})
    monkeypatch.setattr(handlers, "PLAY_AUTOCOMPLETE_DEBOUNCE_SEC", 0)
    monkeypatch.setattr(handlers, "ytdlp_search_flat", search)
    response = SimpleNamespace(is_done=Mock(return_value=False), autocomplete=AsyncMock())
    interaction = SimpleNamespace(
        response=response, user=SimpleNamespace(id=456), guild_id=789,
        created_at=discord.utils.utcnow(),
    )
    await handlers.play._invoke_autocomplete(
        interaction, "query", SimpleNamespace(query="sóng gió")
    )

    search.assert_awaited_once_with("sóng gió", limit=handlers.PLAY_AC_SEARCH_LIMIT, engine="yt", quick=True)
    await handlers.play_autocomplete(interaction, "sóng gió")
    assert search.await_count == 2
    choices = response.autocomplete.await_args.args[0]
    assert {choice.value for choice in choices} == {
        "https://youtu.be/j8U06veqxdU", "https://youtu.be/example1234",
    }
    assert choices[0].name == "Sóng Gió | Official Music Video · JACK · 05:51"


@pytest.mark.asyncio
async def test_play_autocomplete_cleans_label_and_ignores_cached_video(monkeypatch, tmp_path):
    monkeypatch.setenv("MUSICBOT_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("YTDLP_COOKIES_FILE", "")
    import command_handlers as handlers
    import discord

    video = handlers.CachedTrack(
        id="j8U06veqxdU", title="Sóng Gió | Official Music Video",
        webpage_url="https://youtu.be/j8U06veqxdU",
    )
    cache = Mock(return_value=[video])
    search = AsyncMock(return_value=[])
    monkeypatch.setattr(handlers, "_play_ac_tasks", {})
    monkeypatch.setattr(handlers, "PLAY_AUTOCOMPLETE_DEBOUNCE_SEC", 0)
    monkeypatch.setattr(handlers, "ytdlp_search_flat", search)
    monkeypatch.setattr(handlers, "cache_search", cache)
    interaction = SimpleNamespace(
        user=SimpleNamespace(id=456), guild_id=789, created_at=discord.utils.utcnow(),
    )

    choices = await handlers.play_autocomplete(interaction, "🔎 yt-dlp: 🔎 yt-dlp: sóng gió")

    assert search.await_args.args == ("sóng gió",)
    cache.assert_not_called()
    assert choices == []


@pytest.mark.asyncio
async def test_search_shows_live_youtube_picker_without_autocomplete(monkeypatch, tmp_path):
    monkeypatch.setenv("MUSICBOT_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("YTDLP_COOKIES_FILE", "")
    import command_handlers as handlers

    search = AsyncMock(return_value=[
        {"id": "j8U06veqxdU", "title": "Sóng Gió", "url": "https://youtu.be/j8U06veqxdU"},
    ])
    monkeypatch.setattr(handlers, "ytdlp_search_flat", search)
    interaction = SimpleNamespace(
        guild=SimpleNamespace(id=789), user=SimpleNamespace(id=456),
        response=SimpleNamespace(defer=AsyncMock()), followup=SimpleNamespace(send=AsyncMock()),
    )

    await handlers.search.callback(interaction, "sóng gió")

    interaction.response.defer.assert_awaited_once_with(ephemeral=True)
    search.assert_awaited_once_with("sóng gió", limit=20, engine="yt")
    view = interaction.followup.send.await_args.kwargs["view"]
    assert [track.webpage_url for track in view.picks] == ["https://youtu.be/j8U06veqxdU"]


@pytest.mark.asyncio
async def test_quick_youtube_search_skips_extra_webpage_request(monkeypatch):
    import core

    extract = Mock(return_value={"entries": []})
    ydl = Mock()
    ydl.__enter__ = Mock(return_value=SimpleNamespace(extract_info=extract))
    ydl.__exit__ = Mock()
    factory = Mock(return_value=ydl)

    async def run_search(fn):
        return fn()

    monkeypatch.setattr(core, "_run_ytdlp_search", run_search)
    monkeypatch.setattr(core, "ytdlp_options", lambda **_: ({}, lambda: None))
    monkeypatch.setattr(core.yt_dlp, "YoutubeDL", factory)
    await core.ytdlp_search_flat("sóng gió", engine="yt", quick=True)

    opts = factory.call_args.args[0]
    assert opts["extractor_args"]["youtubetab"]["skip"] == ["webpage"]
    assert opts["retries"] == opts["extractor_retries"] == 0
    extract.assert_called_once_with("ytsearch10:sóng gió", download=False)


@pytest.mark.asyncio
async def test_live_search_runs_while_playback_workers_are_busy(monkeypatch):
    import asyncio
    import threading
    from concurrent.futures import ThreadPoolExecutor

    import core

    release_playback = threading.Event()
    with ThreadPoolExecutor(max_workers=1) as playback_pool:
        playback_pool.submit(release_playback.wait)
        monkeypatch.setattr(core, "_YTDLP_EXECUTOR", playback_pool)
        monkeypatch.setattr(core, "_YTDLP_SEARCH_SEM", asyncio.Semaphore(1))
        try:
            result = await asyncio.wait_for(core._run_ytdlp_search(lambda: "live video"), timeout=1)
            assert result == "live video"
        finally:
            release_playback.set()


@pytest.mark.asyncio
async def test_cancelled_live_search_keeps_worker_slot_until_request_exits(monkeypatch):
    import asyncio
    import threading

    import core

    started = asyncio.Event()
    finish_request = threading.Event()
    loop = asyncio.get_running_loop()

    def request():
        loop.call_soon_threadsafe(started.set)
        finish_request.wait()

    slots = asyncio.Semaphore(1)
    monkeypatch.setattr(core, "_YTDLP_SEARCH_SEM", slots)
    first = asyncio.create_task(core._run_ytdlp_search(request))
    try:
        await asyncio.wait_for(started.wait(), timeout=1)
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        await asyncio.sleep(0)
        assert slots.locked()
    finally:
        finish_request.set()
    assert await asyncio.wait_for(core._run_ytdlp_search(lambda: "new result"), timeout=1) == "new result"


def test_live_autocomplete_does_not_wait_for_locked_cookie_jar(monkeypatch):
    import threading

    import core

    jar_lock = threading.Lock()
    monkeypatch.setattr(core, "_COOKIE_JAR_LOCK", jar_lock)
    seed = Mock()
    monkeypatch.setattr(core, "_seed_runtime_cookiejar", seed)
    with jar_lock:
        path, release = core.acquire_runtime_cookiejar(writable=False, wait_for_snapshot=False)
    release()
    assert path is None
    seed.assert_not_called()


@pytest.mark.asyncio
async def test_play_autocomplete_prioritizes_requested_version_and_preserves_metadata(monkeypatch, tmp_path):
    monkeypatch.setenv("MUSICBOT_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("YTDLP_COOKIES_FILE", "")
    import command_handlers as handlers
    import discord

    search = AsyncMock(return_value=[
        {"id": "j8U06veqxdU", "title": "Sóng Gió Official", "url": "https://youtu.be/j8U06veqxdU"},
        {"id": "example1234", "title": "Sóng Gió | " + "Acoustic session " * 10,
         "url": "https://youtu.be/example1234", "channel": "Studio",
         "live_status": "is_live"},
        {"id": "example1234", "title": "Duplicate", "url": "https://youtu.be/example1234"},
    ])
    monkeypatch.setattr(handlers, "_play_ac_tasks", {})
    monkeypatch.setattr(handlers, "ytdlp_search_flat", search)
    interaction = SimpleNamespace(
        user=SimpleNamespace(id=456), guild_id=789, created_at=discord.utils.utcnow(),
    )

    choices = await handlers.play_autocomplete(interaction, "song gio acoustic")

    search.assert_awaited_once()
    assert [choice.value for choice in choices] == [
        "https://youtu.be/example1234", "https://youtu.be/j8U06veqxdU",
    ]
    assert choices[0].name.startswith("song gio acoustic ▸ Sóng Gió")
    assert choices[0].name.endswith("… · Studio · 🔴 LIVE")
    assert len(choices[0].name) <= 100
