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
    response = SimpleNamespace(autocomplete=AsyncMock())
    response.is_done = lambda: response.autocomplete.await_count > 0
    interaction = SimpleNamespace(
        id=123, response=response,
        user=SimpleNamespace(id=456), guild_id=789,
        created_at=discord.utils.utcnow() - timedelta(seconds=3),
    )
    await handlers.play._invoke_autocomplete(
        interaction, "query", SimpleNamespace(query="example song")
    )
    assert response.autocomplete.await_args.args[0][0].value == "example song"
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
    response = SimpleNamespace(autocomplete=AsyncMock())
    response.is_done = lambda: response.autocomplete.await_count > 0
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
    assert [(c.name, c.value) for c in choices] == [("sóng gió · Tìm trên YouTube", "sóng gió")]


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
    search.assert_awaited_once_with("sóng gió", limit=20, engine="yt", strict=True)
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


@pytest.mark.asyncio
async def test_play_submitted_keyword_waits_for_live_video_choices(monkeypatch, tmp_path):
    import asyncio

    monkeypatch.setenv("MUSICBOT_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("YTDLP_COOKIES_FILE", "")
    import command_handlers as handlers

    guild = SimpleNamespace(id=789)
    response = SimpleNamespace(defer=AsyncMock())
    followup = SimpleNamespace(send=AsyncMock())
    interaction = SimpleNamespace(
        guild=guild, user=SimpleNamespace(id=456), response=response, followup=followup,
    )
    entered_search = asyncio.Event()
    finish_search = asyncio.Event()

    async def find_videos(*args, **kwargs):
        response.defer.assert_awaited_once_with(ephemeral=True)
        entered_search.set()
        await finish_search.wait()
        return [
            {"id": "j8U06veqxdU", "title": "Sóng Gió", "channel": "JACK",
             "duration": 351, "url": "https://youtu.be/j8U06veqxdU"},
        ]

    lookup = AsyncMock(side_effect=find_videos)
    wait_for = AsyncMock(wraps=asyncio.wait_for)
    bot_state = Mock()
    monkeypatch.setattr(handlers, "asyncio", SimpleNamespace(wait_for=wait_for, TimeoutError=asyncio.TimeoutError))
    monkeypatch.setattr(handlers, "ytdlp_search_flat", lookup)
    monkeypatch.setattr(handlers, "bot", SimpleNamespace(music=SimpleNamespace(state=bot_state)))
    command = asyncio.create_task(handlers.play.callback(interaction, "sóng gió", next=True))
    try:
        await asyncio.wait_for(entered_search.wait(), timeout=1)
        followup.send.assert_not_awaited()
    finally:
        finish_search.set()
        await command

    lookup.assert_awaited_once_with("sóng gió", limit=20, engine="yt", strict=True)
    assert wait_for.await_args.kwargs["timeout"] == 10
    bot_state.assert_not_called()
    view = followup.send.await_args.kwargs["view"]
    assert view.picks[0].webpage_url == "https://youtu.be/j8U06veqxdU"
    assert view.select.options[0].label == "Sóng Gió"
    assert view.select.options[0].description == "JACK · 05:51"
    assert "1 video" in followup.send.await_args.kwargs["embed"].description
    assert view.play_next


@pytest.mark.asyncio
@pytest.mark.parametrize("error,message", [
    (TimeoutError(), "10 giây"),
    (RuntimeError("network is down"), "chưa kết nối được"),
    (None, "không trả về video"),
])
async def test_play_reports_search_outcome(monkeypatch, error, message):
    import command_handlers as handlers

    monkeypatch.setattr(handlers, "ytdlp_search_flat", AsyncMock(return_value=[], side_effect=error))
    interaction = SimpleNamespace(
        guild=SimpleNamespace(id=789), user=SimpleNamespace(id=456),
        response=SimpleNamespace(defer=AsyncMock()), followup=SimpleNamespace(send=AsyncMock()),
    )

    await handlers.play.callback(interaction, "sóng gió")

    assert message in interaction.followup.send.await_args.args[0]
    assert interaction.followup.send.await_args.kwargs == {"ephemeral": True}


@pytest.mark.asyncio
async def test_play_picker_can_queue_next_only_once(monkeypatch):
    import asyncio
    from collections import deque

    import core

    track = core.Track("j8U06veqxdU", "Sóng Gió", "https://youtu.be/j8U06veqxdU")
    view = core.SearchPickView([track], guild_id=789, user_id=456, play_next=True)
    view.select._values = ["0"]
    in_connect = asyncio.Event()
    finish_connect = asyncio.Event()

    async def connect(*args):
        in_connect.set()
        await finish_connect.wait()
        return True

    voice_connect = AsyncMock(side_effect=connect)
    monkeypatch.setattr(core, "connect_for_playback", voice_connect)
    monkeypatch.setattr(core, "ensure_in_voice", AsyncMock(return_value=Mock()))
    existing = Mock()
    state = SimpleNamespace(
        queue=deque([existing]), ensure_player=Mock(), wake=Mock(),
        _safe_panel_update=AsyncMock(),
    )

    def selection():
        return SimpleNamespace(
            guild=SimpleNamespace(id=789), user=SimpleNamespace(id=456), channel_id=12,
            response=SimpleNamespace(defer=AsyncMock()), followup=SimpleNamespace(send=AsyncMock()),
            client=SimpleNamespace(music=SimpleNamespace(state=Mock(return_value=state))),
            edit_original_response=AsyncMock(),
        )

    first = selection()
    first_click = asyncio.create_task(view._on_select(first))
    try:
        await asyncio.wait_for(in_connect.wait(), timeout=1)
        second_click = asyncio.create_task(view._on_select(selection()))
        await asyncio.sleep(0)
    finally:
        finish_connect.set()
        await first_click
    await second_click

    assert list(state.queue) == [track, existing]
    voice_connect.assert_awaited_once()
    state.wake.assert_called_once()
    first.edit_original_response.assert_awaited_once_with(
        content=core.tr(789, "queued", title="Sóng Gió"), embed=None, view=None,
    )
    first.followup.send.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("query,choose", [
    ("https://youtu.be/j8U06veqxdU", True),
    ("sóng gió", False),
])
async def test_play_can_still_queue_directly(monkeypatch, query, choose):
    from collections import deque

    import command_handlers as handlers

    url = "https://youtu.be/j8U06veqxdU"
    guild = SimpleNamespace(id=789)
    state = SimpleNamespace(queue=deque(), ensure_player=Mock(), wake=Mock(), update_panel_message=AsyncMock())
    picker = AsyncMock()
    monkeypatch.setattr(handlers, "bot", SimpleNamespace(music=SimpleNamespace(state=Mock(return_value=state))))
    monkeypatch.setattr(handlers, "ensure_in_voice", AsyncMock(return_value=Mock()))
    monkeypatch.setattr(handlers, "connect_for_playback", AsyncMock(return_value=True))
    monkeypatch.setattr(handlers, "cache_put_track", Mock())
    monkeypatch.setattr(handlers, "_send_youtube_picker", picker)
    monkeypatch.setattr(handlers, "ytdlp_extract", AsyncMock(return_value={
        "id": "j8U06veqxdU", "title": "Sóng Gió", "webpage_url": url,
    }))
    monkeypatch.setattr(handlers, "search_tracks", AsyncMock(return_value=[
        handlers.Track("j8U06veqxdU", "Sóng Gió", url),
    ]))
    interaction = SimpleNamespace(
        guild=guild, user=SimpleNamespace(id=456), channel_id=12,
        response=SimpleNamespace(defer=AsyncMock()), followup=SimpleNamespace(send=AsyncMock()),
    )

    await handlers.play.callback(interaction, query, choose=choose)

    interaction.response.defer.assert_awaited_once_with(ephemeral=False)
    picker.assert_not_awaited()
    assert [track.webpage_url for track in state.queue] == [url]
    state.wake.assert_called_once()


@pytest.mark.asyncio
async def test_autocomplete_skips_invalid_youtube_results(monkeypatch):
    import command_handlers as handlers
    import discord

    url = "https://youtu.be/j8U06veqxdU"
    lookup = AsyncMock(return_value=[
        {"id": 123, "title": "Invalid ID", "url": url},
        {"id": "j8U06veqxdU", "title": ["Invalid title"], "url": url},
        None,
        {"id": "j8U06veqxdU", "title": "Sóng Gió", "url": url},
    ])
    monkeypatch.setattr(handlers, "ytdlp_search_flat", lookup)
    monkeypatch.setattr(handlers, "_play_ac_tasks", {})
    response = SimpleNamespace(autocomplete=AsyncMock())
    response.is_done = lambda: response.autocomplete.await_count > 0
    interaction = SimpleNamespace(
        response=response, user=SimpleNamespace(id=1), guild_id=2, created_at=discord.utils.utcnow(),
    )

    await handlers.play._invoke_autocomplete(interaction, "query", SimpleNamespace(query="sóng gió"))

    choices = response.autocomplete.await_args.args[0]
    assert [(choice.name, choice.value) for choice in choices] == [("Sóng Gió", url)]


@pytest.mark.asyncio
async def test_autocomplete_returns_before_slow_youtube(monkeypatch):
    import asyncio

    import command_handlers as handlers
    import discord

    cancelled = asyncio.Event()

    async def slow_search(*args, **kwargs):
        try:
            await asyncio.Future()
        finally:
            cancelled.set()

    monkeypatch.setattr(handlers, "_play_ac_tasks", {})
    monkeypatch.setattr(handlers, "ytdlp_search_flat", slow_search)
    monkeypatch.setattr(handlers, "AUTOCOMPLETE_TIMEOUT", 0.05)
    response = SimpleNamespace(autocomplete=AsyncMock())
    response.is_done = lambda: response.autocomplete.await_count > 0
    interaction = SimpleNamespace(
        response=response, user=SimpleNamespace(id=1), guild_id=2, created_at=discord.utils.utcnow(),
    )
    await asyncio.wait_for(
        handlers.play._invoke_autocomplete(interaction, "query", SimpleNamespace(query="sóng gió")),
        timeout=1,
    )

    assert response.autocomplete.await_args.args[0][0].value == "sóng gió"
    await asyncio.wait_for(cancelled.wait(), timeout=1)


@pytest.mark.asyncio
@pytest.mark.parametrize("autocomplete,has_choose", [(True, True), (True, False), (False, True)])
async def test_play_sync_reports_schema_returned_by_discord(monkeypatch, caplog, autocomplete, has_choose):
    import logging

    import main

    options = [SimpleNamespace(name="query", autocomplete=autocomplete)]
    if has_choose:
        options.append(SimpleNamespace(name="choose"))
    tree = SimpleNamespace(sync=AsyncMock(return_value=[SimpleNamespace(name="play", id=123, options=options)]))
    fake_bot = SimpleNamespace(tree=tree, play_command_ids={})
    guild = SimpleNamespace(id=456)
    with caplog.at_level(logging.INFO):
        await main.UltimateMusicBot._sync_commands(fake_bot, guild=guild)

    tree.sync.assert_awaited_once_with(guild=guild)
    expected = "autocomplete enabled, choose available" if autocomplete and has_choose else "incomplete command"
    assert expected in caplog.text


@pytest.mark.asyncio
async def test_typing_new_phrase_retires_previous_search(monkeypatch):
    import asyncio
    import discord
    import command_handlers as handlers

    started = asyncio.Event()

    async def search(query, **kwargs):
        if query == "sóng gió":
            started.set()
            await asyncio.Future()
        return [{"id": "example1234", "title": "Sóng Gió Acoustic", "url": "https://youtu.be/example1234"}]

    monkeypatch.setattr(handlers, "ytdlp_search_flat", search)
    interaction = SimpleNamespace(user=SimpleNamespace(id=1), guild_id=2, created_at=discord.utils.utcnow())
    first = asyncio.create_task(handlers.play_autocomplete(interaction, "sóng gió"))
    await asyncio.wait_for(started.wait(), 1)
    choices = await handlers.play_autocomplete(interaction, "song gio acoustic")
    assert await first == []
    assert [(c.name, c.value) for c in choices] == [("song gio acoustic ▸ Sóng Gió Acoustic", "https://youtu.be/example1234")]


@pytest.mark.asyncio
async def test_inline_results_cap_preserves_ranked_video_urls(monkeypatch):
    import discord
    import command_handlers as handlers

    entries = [
        {"id": f"song{index:07d}", "title": f"Sóng Gió · Bản {index}",
         "url": f"https://youtu.be/song{index:07d}", "duration": 351}
        for index in range(15)
    ]
    monkeypatch.setattr(handlers, "ytdlp_search_flat", AsyncMock(return_value=entries))
    interaction = SimpleNamespace(
        guild_id=789, user=SimpleNamespace(id=456), created_at=discord.utils.utcnow(),
    )
    choices = await handlers.play_autocomplete(interaction, "sóng gió")
    assert [choice.value for choice in choices] == [entry["url"] for entry in entries[:8]]
    assert all(choice.name.endswith(" · 05:51") for choice in choices)


@pytest.mark.asyncio
async def test_expired_search_picker_removes_menu():
    import core

    track = core.Track("example1234", "Sóng Gió", "https://youtu.be/example1234")
    view = core.SearchPickView([track], guild_id=789, user_id=456)
    view.message = SimpleNamespace(edit=AsyncMock())

    await view.on_timeout()

    view.message.edit.assert_awaited_once_with(
        content=core.tr(789, "search_expired"), view=None, embed=None,
    )


def test_inline_label_retains_query_when_title_is_truncated():
    import command_handlers as handlers

    query = "sóng gió"
    track = handlers.Track(
        "example1234", f"{'Nhạc tuyển chọn ' * 3}{query} | Video", "https://youtu.be/example1234",
        duration=351, channel="ICM Entertainment",
    )
    label = handlers._play_choice_name(track, {}, query)
    assert label.startswith("sóng gió ▸ ")
    assert label.endswith(" · ICM Entertainment · 05:51")
    assert len(label) <= 68
