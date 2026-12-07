from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest


@pytest.fixture
def panel_state(monkeypatch):
    import core

    settings = SimpleNamespace(language="vi", autoplay=True, stay_247=False)
    monkeypatch.setattr(core.GuildSettings, "get", lambda _: settings)
    track = core.Track(
        id="example1234", title="Sóng Gió", webpage_url="https://youtu.be/example1234",
        duration=240, thumbnail="https://example.com/cover.png", requester_id=12,
        channel="ICM Entertainment",
    )
    voice = SimpleNamespace(channel=SimpleNamespace(mention="<#45>"), is_paused=Mock(return_value=False))
    return SimpleNamespace(
        guild=SimpleNamespace(id=123), current=track, voice=Mock(return_value=voice),
        player_state=core.PlayerLoopState.PLAYING, last_voice_failure=None,
        estimate_position=Mock(return_value=120), queue=[track], volume=0.9,
        repeat_mode=core.RepeatMode.ONE, shuffle=True, filters=["none"],
    )


@pytest.mark.parametrize("status", ["playing", "paused", "loading", "idle", "error"])
def test_panel_embed_reports_actual_playback_status(panel_state, status):
    import core

    if status == "paused":
        panel_state.voice.return_value.is_paused.return_value = True
    elif status == "loading":
        panel_state.estimate_position.return_value = None
    elif status in ("idle", "error"):
        if status == "error":
            panel_state.last_voice_failure = (panel_state.current, "Discord voice encryption failed")
        panel_state.current = None

    embed = core.build_now_playing_embed(panel_state).to_dict()
    description = embed["description"]
    assert embed["title"] == ("Phòng nhạc" if status in ("idle", "error") else "Sóng Gió")
    assert core.tr(123, f"panel_{status}") in (description + embed.get("author", {}).get("name", ""))
    fields = {field["name"]: field["value"] for field in embed["fields"]}
    assert fields["Hàng đợi"] == "1"
    assert fields["Âm lượng"] == "90%"

    if status in ("playing", "paused", "loading"):
        assert embed["url"] == "https://youtu.be/example1234"
        assert "ICM Entertainment · Yêu cầu bởi <@12>" in description
        assert embed["thumbnail"]["url"] == panel_state.current.thumbnail
    if status in ("playing", "paused"):
        assert "▰▰▰▰▰▱▱▱▱▱" in description
        assert "02:00 / 04:00" in description
    elif status == "loading":
        assert "`04:00`" in description
        assert "▱" not in description
    if status == "error":
        assert "Discord voice encryption failed" in description
        assert "https://youtu.be/example1234" in description


@pytest.mark.asyncio
async def test_panel_preserves_all_persistent_button_ids(panel_state):
    import core
    import discord

    panel_state.voice.return_value.is_paused.return_value = True
    view = core.PersistentMusicView(panel_state)
    rows = [
        [button["custom_id"] for button in row["components"]]
        for row in view.to_components()
    ]
    assert rows == [
        ["music:restart", "music:pause_resume", "music:skip", "music:stop"],
        ["music:vol_down", "music:vol_up", "music:seek_+15", "music:open_filters"],
        ["music:repeat", "music:shuffle", "music:queue"],
        ["music:lyrics_modal", "music:nowplaying", "music:refresh", "music:spawn_panel"],
    ]
    old_panel_dispatch = core.PersistentMusicView()
    assert old_panel_dispatch.is_persistent()
    assert {item.custom_id for item in old_panel_dispatch.children} == {item for row in rows for item in row}
    assert view.pause_resume.label == "Tiếp tục"
    assert view.repeat.label == "Lặp bài"
    assert view.shuffle.style == discord.ButtonStyle.success


@pytest.mark.asyncio
async def test_panel_removes_only_legacy_banner(panel_state):
    import core

    edit = AsyncMock()
    other = SimpleNamespace(filename="notes.txt")
    old = SimpleNamespace(attachments=[other, SimpleNamespace(filename="music-panel.webp")])
    await core.deliver_music_panel(edit, panel_state, message=old)
    assert edit.await_args.kwargs["attachments"] == [other]
    assert len(edit.await_args.kwargs["view"].children) == 15

    send = AsyncMock()
    await core.deliver_music_panel(send, panel_state)
    assert set(send.await_args.kwargs) == {"embed", "view"}
    assert "image" not in send.await_args.kwargs["embed"].to_dict()


def test_channel_metadata_supports_older_track_snapshots():
    import core

    original = {"id": "example1234", "title": "Sóng Gió", "webpage_url": "https://youtu.be/example1234"}
    assert core.Track.from_dict(original).channel is None
    assert core.CachedTrack.from_dict(original).channel is None
    track = core.Track.from_ytdlp_info(dict(original, uploader="ICM Entertainment"), requester_id=123)
    assert core.Track.from_dict(track.to_dict()).channel == "ICM Entertainment"


@pytest.mark.asyncio
@pytest.mark.parametrize("dj,in_voice", [(False, True), (True, False), (True, True)])
async def test_reordered_skip_button_retains_voice_and_dj_gates(panel_state, monkeypatch, dj, in_voice):
    import core

    panel_state.skip = AsyncMock()
    same_voice = AsyncMock(return_value=in_voice)
    monkeypatch.setattr(core, "user_is_dj", Mock(return_value=dj))
    monkeypatch.setattr(core, "ensure_same_voice", same_voice)
    view = core.PersistentMusicView(panel_state)
    interaction = SimpleNamespace(
        guild=panel_state.guild, client=SimpleNamespace(music=SimpleNamespace(state=Mock(return_value=panel_state))),
        response=SimpleNamespace(defer=AsyncMock()), followup=SimpleNamespace(send=AsyncMock()),
    )

    await view.skip.callback(interaction)

    assert same_voice.await_count == int(dj)
    assert panel_state.skip.await_count == int(dj and in_voice)
