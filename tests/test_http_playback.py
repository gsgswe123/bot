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
@pytest.mark.parametrize("valid_media", [True, False])
async def test_cached_track_waits_for_an_audio_frame(monkeypatch, tmp_path, valid_media):
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg is None:
        pytest.skip("FFmpeg is required to test audio decoding")
    monkeypatch.setenv("MUSICBOT_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("YTDLP_COOKIES_FILE", "")
    import core
    import discord

    monkeypatch.setattr(core, "FFMPEG_PATH", ffmpeg)
    media = tmp_path / "cached.mka"
    if valid_media:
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
    vc = SimpleNamespace(
        _player=None,
        is_connected=lambda: True,
        ws=SimpleNamespace(speak=AsyncMock()),
        client=SimpleNamespace(loop=asyncio.get_running_loop()),
        send_audio_packet=lambda data, *, encode: frames.append(data) if encode else None,
    )
    guild = SimpleNamespace(id=1, me=None, voice_client=vc)
    vc.stop = lambda: vc._player.stop()
    state = core.MusicState(vc.client, guild)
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
        if valid_media:
            await asyncio.wait_for(state._play(track), timeout=5)
            await asyncio.wait_for(publish.wait(), timeout=1)
            assert any(any(frame) for frame in frames)
        else:
            with pytest.raises(RuntimeError, match="Audio ended before"):
                await asyncio.wait_for(state._play(track), timeout=5)
            assert not frames
            assert not publish.is_set()
    finally:
        if vc._player:
            vc.stop()
            await asyncio.to_thread(vc._player.join, 3)
