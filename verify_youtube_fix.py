"""Kiem tra duong dan extraction cua bot."""
import asyncio
import glob
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))

def _find_bot_dir() -> str:
    for cand in (os.environ.get("BOT_DIR"), _HERE, r"C:\\Users\\Asus\\Desktop\\bot music"):
        if cand and (glob.glob(os.path.join(cand, "main_*.py")) or glob.glob(os.path.join(cand, "main.py"))):
            return cand
    raise SystemExit("Khong tim thay file main*.py cua bot.")

BOT_DIR = _find_bot_dir()
main_files = glob.glob(os.path.join(BOT_DIR, "main_*.py")) + glob.glob(os.path.join(BOT_DIR, "main.py"))
if not main_files:
    raise SystemExit("Khong tim thay file main*.py cua bot.")
MODULE = os.path.splitext(os.path.basename(sorted(main_files)[0]))[0]

sys.path.insert(0, BOT_DIR)
os.chdir(BOT_DIR)
m = __import__("core")

URL = sys.argv[1] if len(sys.argv) > 1 else "https://www.youtube.com/watch?v=dQw4w9WgXcQ"

def section(title):
    print("\n" + "=" * 78)
    print(title)
    print("=" * 78)

section("0. moi truong")
print("bot dir :", BOT_DIR)
print("module  :", MODULE)
print("python  :", sys.executable)
try:
    from yt_dlp.version import __version__ as _ytv
    import yt_dlp
    print("yt-dlp  :", _ytv, "->", os.path.dirname(yt_dlp.__file__))
except Exception as e:
    print("yt-dlp  : KHONG IMPORT DUOC:", e)
print("ffmpeg  :", m.FFMPEG_PATH)

section("1. cookies.txt")
src = m._resolve_cookie_path()
print("source:", src)
if src:
    scan = m.scan_cookiefile(src)
    print("  rows={} youtube_rows={} LOGIN_INFO={} SAPISID_family={}".format(
        scan['rows'], scan['youtube_rows'], scan['has_login_info'], scan['has_sapisid']))
    print("  AUTHENTICATED = {}  expired_auth={}".format(scan['authenticated'], scan['expired_auth']))
else:
    print("  -> Khong tim thay. Extraction se chay an danh tren VPS.")

section("2. runtime jar")
jar = None
before_mtime = 0.0
try:
    with m._COOKIE_JAR_LOCK:
        jar = m._seed_runtime_cookiejar()
except Exception as e:
    print("seed error:", e)
print("jar:", jar)
if jar and os.path.exists(jar):
    rscan = m.scan_cookiefile(jar)
    print("  rows={} AUTHENTICATED={}".format(rscan['rows'], rscan['authenticated']))
    before_mtime = os.path.getmtime(jar)

section("3. JS runtime")
try:
    m.ensure_youtube_stack()
except Exception as e:
    print("ensure_youtube_stack error:", e)
print("_JS_RUNTIME_PATH:", m._JS_RUNTIME_PATH)
print("_YT_STACK_READY:", m._YT_STACK_READY)
if not m._JS_RUNTIME_PATH:
    print("  -> Khong co Deno/Node: yt-dlp phai roi ve nhom client khong can JS.")

section("4. extraction")
info = None
try:
    url, info = asyncio.run(m.ytdlp_get_stream_url(URL))
    print("OK. title:", (info or {}).get("title"))
    print("chosen URL host:", url.split("/")[2] if "//" in url else url[:40])
    print("selection:", m._LAST_AUDIO_SELECTION)
    print("headers -> ffmpeg:", m.ffmpeg_header_args((info or {}).get("http_headers")))
except Exception as e:
    print("FAILED:", type(e).__name__, e)

if info:
    section("5. tat ca format co audio ma yt-dlp tra ve")
    rows = []
    for f in (info.get("formats") or []):
        if (f.get("acodec") or "none") == "none":
            continue
        rows.append((
            f.get("format_id"), f.get("acodec"), f.get("abr"), f.get("asr"),
            "AUDIO_ONLY" if f.get("vcodec") == "none" else "muxed",
            "MISSING_POT" if m._format_is_missing_pot(f) else "ok",
        ))
    rows.sort(key=lambda r: (r[4] == "AUDIO_ONLY", r[2] or 0), reverse=True)
    print("{:<8}{:<12}{:>9}{:>8}  {:<11}pot".format("itag", "acodec", "abr", "asr", "kind"))
    for r in rows:
        print("{:<8}{:<12}{:>9}{:>8}  {:<11}{}".format(str(r[0]), str(r[1]), str(r[2]), str(r[3]), r[4], r[5]))
    if len(rows) == 1 and rows[0][4] == "muxed":
        print("  -> Chi co itag 18 (44.1 kHz AAC): dau hieu kinh dien cua yt-dlp qua cu")
        print("     HOAC phien ban an dan bi SABR gioi han. Chay: pip install -U yt-dlp[default]")

section("6. cookie rotation co duoc ghi lai chua?")
if jar and os.path.exists(jar):
    after = os.path.getmtime(jar)
    print("jar mtime changed: {} (before={:.0f} after={:.0f})".format(after > before_mtime, before_mtime, after))
    print("-> True nghia la yt-dlp da ghi cookie moi cua YouTube tro lai file. Do la ban va.")
else:
    print("khong co runtime jar (khong co cookies.txt) -> bo qua")