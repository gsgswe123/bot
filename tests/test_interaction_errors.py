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
         "url": "https://www.youtube.com/watch?v=j8U06veqxdU", "duration": 351},
        {"id": "example1234", "title": "Sóng Gió Acoustic",
         "url": "https://www.youtube.com/watch?v=example1234", "duration": 260},
    ]
    search = AsyncMock(return_value=entries)
    monkeypatch.setattr(handlers, "_play_ac_tasks", {})
    monkeypatch.setattr(handlers, "_PLAY_AC_RESULT_CACHE", {})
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

    search.assert_awaited_once_with("sóng gió", limit=handlers.PLAY_AC_SEARCH_LIMIT, engine="yt")
    choices = response.autocomplete.await_args.args[0]
    assert {choice.value for choice in choices} == {
        "https://youtu.be/j8U06veqxdU", "https://youtu.be/example1234",
    }
    assert any("5:51" in choice.name for choice in choices)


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
    search = AsyncMock(return_value=[])
    monkeypatch.setattr(handlers, "_play_ac_tasks", {})
    monkeypatch.setattr(handlers, "_PLAY_AC_RESULT_CACHE", {})
    monkeypatch.setattr(handlers, "PLAY_AUTOCOMPLETE_DEBOUNCE_SEC", 0)
    monkeypatch.setattr(handlers, "ytdlp_search_flat", search)
    monkeypatch.setattr(handlers, "cache_search", cache)
    interaction = SimpleNamespace(
        user=SimpleNamespace(id=456), guild_id=789, created_at=discord.utils.utcnow(),
    )

    choices = await handlers.play_autocomplete(interaction, "🔎 yt-dlp: 🔎 yt-dlp: sóng gió")

    assert search.await_args.args == ("sóng gió",)
    cache.assert_called_once_with("sóng gió", limit=10)
    assert [choice.value for choice in choices] == [video.webpage_url]
    assert "yt-dlp:" not in choices[0].name
