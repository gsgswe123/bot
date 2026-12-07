import asyncio
import functools
import http.server
import shutil
import subprocess
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest


def test_remote_opus_produces_pcm(monkeypatch, tmp_path):
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg is None:
        pytest.skip("FFmpeg is required to test audio decoding")
    monkeypatch.setenv("MUSICBOT_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("YTDLP_COOKIES_FILE", "")
    import core
    import discord

    monkeypatch.setattr(core, "FFMPEG_PATH", ffmpeg)
    media = tmp_path / "tone.webm"
    subprocess.run(
        [ffmpeg, "-v", "error", "-f", "lavfi", "-i", "sine=frequency=440:duration=0.3",
         "-c:a", "libopus", str(media)],
        check=True, timeout=10,
    )

    handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=tmp_path)
    with http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            state = SimpleNamespace(filters=["none"])
            source = discord.FFmpegPCMAudio(
                f"http://127.0.0.1:{server.server_port}/{media.name}",
                executable=ffmpeg,
                before_options=core.MusicState._ffmpeg_before_opts(state),
                options=core.MusicState._ffmpeg_opts(state),
            )
            try:
                frame = source.read()
                assert len(frame) == discord.opus.Encoder.FRAME_SIZE
                assert any(frame)
            finally:
                source.cleanup()
        finally:
            server.shutdown()
            thread.join()


@pytest.mark.asyncio
@pytest.mark.parametrize("scenario", ["audio", "broken-cache", "udp-rejected", "dave-recovered", "dave-failed"])
async def test_cached_track_waits_for_an_audio_packet(monkeypatch, tmp_path, scenario):
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg is None:
        pytest.skip("FFmpeg is required to test audio decoding")
    monkeypatch.setenv("MUSICBOT_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("YTDLP_COOKIES_FILE", "")
    import core
    import discord

    monkeypatch.setattr(core, "FFMPEG_PATH", ffmpeg)
    media = tmp_path / "cached.mka"
    if scenario != "broken-cache":
        subprocess.run(
            [ffmpeg, "-v", "error", "-f", "lavfi", "-i", "sine=frequency=440:duration=0.3",
             "-c:a", "libopus", str(media)],
            check=True, timeout=10,
        )
    else:
        media.write_bytes(b"not a Matroska audio file")

    track = core.Track("song", "Song", "https://www.youtube.com/watch?v=example")
    monkeypatch.setattr(core, "audio_cache", SimpleNamespace(get=AsyncMock(return_value={"path": str(media)})))
    monkeypatch.setattr(core, "CACHE_PREFETCH", False)
    monkeypatch.setattr(core, "LYRICS_PREFETCH", False)
    frames = []
    connection = SimpleNamespace(
        dave_protocol_version=0, last_send_error=None,
    )

    def send_audio_packet(data, *, encode):
        if encode:
            frames.append(data)
            if scenario == "udp-rejected":
                connection.last_send_error = OSError("UDP socket unavailable")
            else:
                vc.audio_packets_sent += 1

    vc = SimpleNamespace(
        _player=None,
        channel=SimpleNamespace(id=123),
        audio_packets_sent=0,
        _connection=connection,
        is_connected=lambda: True,
        ws=SimpleNamespace(speak=AsyncMock()),
        client=SimpleNamespace(loop=asyncio.get_running_loop()),
        send_audio_packet=send_audio_packet,
    )
    guild = SimpleNamespace(id=1, me=None, voice_client=vc)
    vc.stop = lambda: vc._player.stop()
    state = core.MusicState(vc.client, guild)
    if scenario.startswith("dave-"):
        failure = core.VoiceEncryptionTimeout("Discord voice encryption did not become ready")
        after_reconnect = connection if scenario == "dave-recovered" else failure
        monkeypatch.setattr(state, "_ready_voice_connection", AsyncMock(side_effect=[failure, after_reconnect]))
        monkeypatch.setattr(state, "connect", AsyncMock(return_value=vc))
    monkeypatch.setattr(state, "_prefetch_lyrics", Mock())
    publish = asyncio.Event()

    async def publish_now_playing():
        assert frames, "Playback must have handed off a frame before the announcement"
        publish.set()

    monkeypatch.setattr(state, "_publish_now_playing", publish_now_playing)

    def play_source(vc, source, after):
        vc._player = discord.player.AudioPlayer(source, vc, after=after)
        vc._player.start()

    monkeypatch.setattr(state, "_play_source", play_source)
    try:
        if scenario == "dave-failed":
            state.current = track
            with pytest.raises(core.VoiceEncryptionTimeout) as error:
                await state._play(track)
            await state._fail_current(error.value)
            assert state.last_voice_failure[0] is track
            assert track.webpage_url in state._play_error
            assert state._play_failures > core.PLAYER_PLAY_RETRIES
            assert not publish.is_set()
        elif scenario in ("audio", "dave-recovered"):
            await asyncio.wait_for(state._play(track), timeout=5)
            await asyncio.wait_for(publish.wait(), timeout=1)
            assert any(any(frame) for frame in frames)
        else:
            message = "Audio ended before" if scenario == "broken-cache" else "over UDP"
            with pytest.raises(RuntimeError, match=message):
                await asyncio.wait_for(state._play(track), timeout=5)
            assert bool(frames) is (scenario == "udp-rejected")
            assert not publish.is_set()
        if scenario.startswith("dave-"):
            state.connect.assert_awaited_once_with(vc.channel)
            core.audio_cache.get.assert_awaited_once_with(track.webpage_url)
    finally:
        if vc._player:
            vc.stop()
            await asyncio.to_thread(vc._player.join, 3)


def test_voice_client_counts_only_successful_pcm_sends(monkeypatch):
    import core
    import discord

    client = core.MusicVoiceClient.__new__(core.MusicVoiceClient)
    connection = core.MusicVoiceConnection.__new__(core.MusicVoiceConnection)
    connection.packets_sent = 0
    connection.send_failure_since = None
    connection.last_send_error = None
    connection.socket = Mock()
    client._connection = connection

    def send_packet(voice, data, *, encode):
        try:
            voice._connection.send_packet(data)
        except OSError:
            pass  # discord.py handles socket failures this way.

    monkeypatch.setattr(discord.VoiceClient, "send_audio_packet", send_packet)
    connection.socket.sendall.side_effect = OSError("UDP failed")
    client.send_audio_packet(b"frame")
    assert client.audio_packets_sent == 0
    assert connection.send_failure_since is not None
    assert isinstance(connection.last_send_error, OSError)

    connection.socket.sendall.side_effect = None
    client.send_audio_packet(b"silence", encode=False)
    assert client.audio_packets_sent == 0
    client.send_audio_packet(b"frame")
    assert client.audio_packets_sent == 1
    assert connection.send_failure_since is None
    assert connection.last_send_error is None


@pytest.mark.parametrize("mute,self_mute,suppress,speak", [
    (True, False, False, True),
    (False, True, False, True),
    (False, False, True, True),
    (False, False, False, False),
])
def test_voice_output_reports_blocked_channel(mute, self_mute, suppress, speak):
    import core

    channel = SimpleNamespace(permissions_for=lambda _: SimpleNamespace(speak=speak))
    voice = SimpleNamespace(channel=channel, mute=mute, self_mute=self_mute, suppress=suppress)
    state = SimpleNamespace(guild=SimpleNamespace(id=1, me=SimpleNamespace(voice=voice)))
    with pytest.raises(core.VoiceOutputBlocked):
        core.MusicState._check_voice_output(state, SimpleNamespace(channel=channel))


@pytest.mark.asyncio
async def test_voice_start_waits_for_negotiated_encryption(monkeypatch):
    import core

    connection = SimpleNamespace(dave_protocol_version=1, can_encrypt=False)
    state = SimpleNamespace(_check_voice_output=Mock())
    vc = SimpleNamespace(_connection=connection)

    async def become_ready(_):
        connection.can_encrypt = True

    wait = AsyncMock(side_effect=become_ready)
    monkeypatch.setattr(core.asyncio, "sleep", wait)
    assert await core.MusicState._ready_voice_connection(state, vc) is connection
    wait.assert_awaited_once()


@pytest.mark.asyncio
async def test_dave_timeout_retires_voice_connection(monkeypatch):
    import core

    stuck = SimpleNamespace(dave_protocol_version=1, can_encrypt=False)
    vc = SimpleNamespace(_connection=stuck, disconnect=AsyncMock())
    state = SimpleNamespace(
        _check_voice_output=Mock(),
        _voice_lock=asyncio.Lock(),
        voice=Mock(return_value=vc),
        mark_intentional_disconnect=Mock(),
    )
    clock = SimpleNamespace(monotonic=Mock(side_effect=[100.0, 106.0]))
    monkeypatch.setattr(core, "time", clock)

    with pytest.raises(RuntimeError, match="voice encryption"):
        await core.MusicState._ready_voice_connection(state, vc)
    state.mark_intentional_disconnect.assert_called_once()
    vc.disconnect.assert_awaited_once_with(force=True)
