import pytest


@pytest.fixture
def cookie_paths(tmp_path, monkeypatch):
    monkeypatch.setenv("MUSICBOT_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("YTDLP_COOKIES_FILE", "")
    import core

    source = tmp_path / "cookies.txt"
    backup = tmp_path / "backup.txt"
    runtime = tmp_path / "runtime.txt"
    monkeypatch.setattr(core, "DATA_DIR", str(tmp_path))
    monkeypatch.setattr(core, "YTDLP_COOKIES_FILE", str(source))
    monkeypatch.setattr(core, "COOKIE_BACKUP_FILE", str(backup))
    monkeypatch.setattr(core, "COOKIE_RUNTIME_FILE", str(runtime))
    monkeypatch.setattr(core, "COOKIE_SEED_STAMP_FILE", str(tmp_path / "seed"))
    return core, source, backup, runtime


@pytest.mark.parametrize("writable", [False, True])
def test_missing_export_uses_backup(cookie_paths, writable):
    core, source, backup, runtime = cookie_paths
    source.write_text(
        "# Netscape HTTP Cookie File\n"
        + ".youtube.com\tTRUE\t/\tTRUE\t0\tPREF\t" + "x" * 200 + "\n",
        encoding="utf-8",
    )
    assert core._sync_cookie_backup() == str(backup)
    source.unlink()

    path, release = core.acquire_runtime_cookiejar(writable=writable)
    try:
        assert path is not None
        assert (path == str(runtime)) is writable
        assert core.scan_cookiefile(path)["youtube_rows"] == 1
        assert not source.exists()
    finally:
        release()


def test_missing_export_rejects_invalid_backup(cookie_paths):
    core, _, backup, _ = cookie_paths
    backup.write_text("truncated", encoding="utf-8")
    path, release = core.acquire_runtime_cookiejar()
    try:
        assert path is None
    finally:
        release()


def test_small_export_and_interrupted_replacement(cookie_paths):
    core, source, backup, _ = cookie_paths
    row = b".youtube.com\tTRUE\t/\tTRUE\t0\tPREF\tfake\n"
    source.write_bytes(row)
    assert core._sync_cookie_backup() == str(backup)
    assert backup.read_bytes() == row

    partial = row + b".youtube.com\tTRUE"
    source.write_bytes(partial)
    assert core._sync_cookie_backup() == str(backup)
    assert source.read_bytes() == partial
    assert backup.read_bytes() == row
