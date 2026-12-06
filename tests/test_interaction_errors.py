import asyncio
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
async def test_late_autocomplete_returns_a_choice_without_waiting_for_search(monkeypatch, tmp_path):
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
    response.autocomplete.assert_awaited_once()
    assert response.autocomplete.await_args.args[0][0].value == "example song"
    search.assert_not_awaited()


@pytest.mark.asyncio
async def test_play_shows_keyword_suggestions_while_video_search_is_pending(monkeypatch, tmp_path):
    monkeypatch.setenv("MUSICBOT_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("YTDLP_COOKIES_FILE", "")
    import command_handlers as handlers
    import discord

    search_started = asyncio.Event()
    finish_search = asyncio.Event()

    async def slow_search(*args, **kwargs):
        search_started.set()
        await finish_search.wait()
        return []

    async def suggestions(*args, **kwargs):
        await search_started.wait()
        return ["sóng gió jack", "song gio acoustic"]

    monkeypatch.setattr(handlers, "_play_ac_tasks", {})
    monkeypatch.setattr(handlers, "_PLAY_AC_RESULT_CACHE", {})
    monkeypatch.setattr(handlers, "PLAY_AUTOCOMPLETE_DEBOUNCE_SEC", 0)
    monkeypatch.setattr(handlers, "AUTOCOMPLETE_TIMEOUT", 2.0)
    monkeypatch.setattr(handlers, "ytdlp_search_flat", slow_search)
    monkeypatch.setattr(handlers, "_yt_suggest", suggestions)
    response = SimpleNamespace(is_done=Mock(return_value=False), autocomplete=AsyncMock())
    interaction = SimpleNamespace(
        response=response, user=SimpleNamespace(id=456), guild_id=789,
        created_at=discord.utils.utcnow(),
    )
    try:
        await asyncio.wait_for(
            handlers.play._invoke_autocomplete(
                interaction, "query", SimpleNamespace(query="sóng gió")
            ),
            timeout=1,
        )
        choices = response.autocomplete.await_args.args[0]
        assert [choice.value for choice in choices] == [
            "sóng gió", "sóng gió jack", "song gio acoustic",
        ]
        assert all("sóng gió" in choice.name for choice in choices)
    finally:
        finish_search.set()
        await asyncio.gather(*(task for _, task in handlers._play_ac_tasks.values()))


@pytest.mark.asyncio
async def test_play_autocomplete_cleans_label_and_uses_cached_video(monkeypatch, tmp_path):
    monkeypatch.setenv("MUSICBOT_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("YTDLP_COOKIES_FILE", "")
    import command_handlers as handlers
    import discord

    video = handlers.CachedTrack(
        id="j8U06veqxdU", title="Sóng Gió | Official Music Video",
        webpage_url="https://youtu.be/j8U06veqxdU",
    )
    cache = Mock(return_value=[video])
    suggest = AsyncMock(return_value=[])
    monkeypatch.setattr(handlers, "_play_ac_tasks", {})
    monkeypatch.setattr(handlers, "_PLAY_AC_RESULT_CACHE", {})
    monkeypatch.setattr(handlers, "PLAY_AUTOCOMPLETE_DEBOUNCE_SEC", 0)
    monkeypatch.setattr(handlers, "ytdlp_search_flat", AsyncMock(return_value=[]))
    monkeypatch.setattr(handlers, "_yt_suggest", suggest)
    monkeypatch.setattr(handlers, "cache_search", cache)
    interaction = SimpleNamespace(
        user=SimpleNamespace(id=456), guild_id=789, created_at=discord.utils.utcnow(),
    )

    choices = await handlers.play_autocomplete(interaction, "🔎 yt-dlp: 🔎 yt-dlp: sóng gió")

    assert suggest.await_args.args == ("sóng gió",)
    cache.assert_called_once_with("sóng gió", limit=10)
    assert [choice.value for choice in choices] == [video.webpage_url]
    assert "yt-dlp:" not in choices[0].name
