from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest


@pytest.mark.asyncio
@pytest.mark.parametrize("end_signal", [False, True], ids=["command-only", "audio-ended"])
async def test_skip_advances_once(tmp_path, monkeypatch, end_signal):
    monkeypatch.setenv("MUSICBOT_DATA_DIR", str(tmp_path))
    import command_handlers as handlers
    import core

    guild = SimpleNamespace(id=1, voice_client=Mock())
    state = core.MusicState(handlers.bot, guild)
    a, b, c = [core.Track(name, name, f"https://example.org/{name}") for name in "ABC"]
    state.current = a
    state.queue.extend([b, c])
    state.player_state = core.PlayerLoopState.PLAYING
    state.repeat_mode = core.RepeatMode.ONE
    if end_signal:
        guild.voice_client.stop.side_effect = state._next_event.set

    interaction = SimpleNamespace(guild=guild, response=AsyncMock(), followup=AsyncMock())
    monkeypatch.setattr(handlers.bot, "music", SimpleNamespace(state=lambda guild: state), raising=False)
    monkeypatch.setattr(handlers, "user_is_dj", lambda interaction: True)
    monkeypatch.setattr(handlers, "ensure_same_voice", AsyncMock(return_value=True))
    monkeypatch.setattr(state, "_safe_panel_update", AsyncMock())
    monkeypatch.setattr(core, "PLAYER_IDLE_TICK", 0)

    await handlers.skip_cmd.callback(interaction)
    guild.voice_client.stop.assert_called_once()
    await state._state_playing()
    assert state.player_state == core.PlayerLoopState.ENDED
    await state._state_ended()
    assert state.player_state == core.PlayerLoopState.IDLE
    await state._state_idle()

    assert state.player_state == core.PlayerLoopState.RESOLVING
    assert state.current is b
    assert list(state.queue) == [c]
    assert list(state.history) == [a]
