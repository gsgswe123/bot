from unittest.mock import AsyncMock, Mock

import pytest


@pytest.mark.asyncio
@pytest.mark.parametrize("expiry,status,refresh", [("1", 200, True), ("4102444800", 403, True),
                                                   ("4102444800", 206, False)])
async def test_cached_googlevideo_refresh(monkeypatch, tmp_path, expiry, status, refresh):
    monkeypatch.setenv("MUSICBOT_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("YTDLP_COOKIES_FILE", "")
    monkeypatch.setenv("YTDLP_PROBE_STREAM", "1")
    import core

    page = "https://www.youtube.com/watch?v=test"
    old = (f"https://test.googlevideo.com/videoplayback?expire={expiry}", {})
    fresh = ("https://test.googlevideo.com/videoplayback?new=1", {})
    monkeypatch.setattr(core, "_ytdlp_stream_cache", {"stream:" + page: (0, old)})
    extract = AsyncMock(return_value=fresh)
    probe = Mock(return_value=status)
    monkeypatch.setattr(core, "_probe_stream_url", probe)
    monkeypatch.setattr(core, "_run_ytdlp", extract)
    assert await core.ytdlp_get_stream_url(page) == (fresh if refresh else old)
    assert extract.await_count == int(refresh)
    assert probe.call_count == int(expiry != "1")
