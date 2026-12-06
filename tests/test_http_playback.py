import functools
import http.server
import shutil
import subprocess
import threading
from types import SimpleNamespace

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
