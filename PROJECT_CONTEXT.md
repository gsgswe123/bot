# PROJECT CONTEXT: DISCORD MUSIC BOT

> Tài liệu tóm tắt toàn bộ kiến trúc, luồng hoạt động, điểm mạnh và điểm yếu của bot để khôi phục ngữ cảnh nhanh chóng.

---

## 1. TỔNG QUAN DỰ ÁN
- **Entry point**: `main.py`; code được tách thành `core.py`, `command_handlers.py` và `music_cog.py`.
- **Mục đích**: Bot phát nhạc Discord chất lượng cao (DSP), tập trung giải quyết triệt để lỗi YouTube 403 Forbidden, bot tự phục hồi (self-healing), UI tương tác liên tục (Persistent Views).
- **Tech Stack**:
  - `Python 3.10+`
  - `discord.py 2.x` (App Commands, Slash, UI Components, Modals)
  - `yt-dlp` (Audio extractor)
  - `FFmpeg` (Transcode & DSP Audio Filter Graph)
  - `PyNaCl` (Voice encryption)
  - `aiohttp` (Async HTTP requests, lyrics, autocomplete API)
  - `Deno / Node.js` (JavaScript runtime cho EJS challenge của YouTube)

---

## 2. CẤU TRÚC KIẾN TRÚC & MODULE NỘI TẠI

Bot hiện đang được viết dưới dạng **Monolithic Script** (toàn bộ mã nguồn nằm chung 1 file):

### 2.1. Cấu hình & Môi trường
- `_load_dotenv()`: Đọc file `.env` tự tạo không phụ thuộc `python-dotenv`.
- Hỗ trợ env: `DISCORD_TOKEN`, `FFMPEG_PATH`, `AUDIO_PIPELINE`, `YTDLP_JS_RUNTIMES`, `YTDLP_PO_TOKEN`, `AUDIO_CACHE_DIR`, `AUDIO_CACHE_MAX_GB`.
- Tự động chuẩn hoá stream stdout/stderr sang UTF-8 (`_force_utf8_streams`) tránh lỗi encoding Tiếng Việt trên Windows console.

### 2.2. YouTube Extraction & Cơ chế Kháng 403 (`yt-dlp`)
- **Runtime Cookie Jar** (`acquire_runtime_cookiejar`): Không sửa trực tiếp file `cookies.txt` gốc của user. Tạo runtime jar riêng, lưu phiên xoay vòng cookie an toàn.
- **EJS / JS Runtime Loader** (`ensure_youtube_stack`): Tự động kiểm tra và cấu hình `deno` / `node` để giải mã n-token / signature của YouTube. Tự động tải Deno binary nếu máy chủ chưa cài đặt.
- **Client Ladder Fallback**: Thử tuần tự các client YouTube theo độ ổn định:
  - Có cookie: `tv_downgraded` -> `web_creator` -> `web` (hỗ trợ Opus 256kbps cho YouTube Premium).
  - Khách (Anonymous): `tv_downgraded` -> `web` -> `web_safari` -> `android`.
- **Stream Probing (Range GET 1-byte)**: Trước khi cấp link phát, gửi 1 HTTP GET range 1 byte để test xem YouTube có 403 Forbidden hay không. Nếu 403, tự động chuyển format kế tiếp thay vì phát im lặng.
- **Circuit Breaker** (`YtdlpCircuitBreaker`): Ngắt tạm thời khi gặp lỗi liên tiếp để chống bị YouTube block IP / rate-limit (429).
- **Autocomplete Tối ưu**: Fallback sang API YouTube Suggestion khi yt-dlp xử lý chậm hơn giới hạn 3s của Discord.

### 2.3. Audio Pipeline & DSP Engine
- **Audio Pipeline Presets**:
  - `cinematic`: High-pass 24Hz, multiband limiter, chống clip âm thanh, EQ dynamic.
  - `hq`: Chain cân bằng chất âm.
  - `transparent`: Resample 48kHz chuẩn Opus, can thiệp tối thiểu.
  - `legacy`: Bộ lọc nguyên bản.
- **Filter Presets** (`AUDIO_FILTERS`): Bassboost, Nightcore, Vaporwave, Karaoke/Sing-along (vocal reduction phase inversion), Surround 8D, Clarity, Denoise, Lofi. Hỗ trợ ghép tối đa 3 bộ lọc qua UI.
- **Pre-gain Limiter**: Tự động tính toán độ suy hao khi volume > 100% để đưa vào trước FFmpeg limiter, ngăn ngừa hiện tượng méo tiếng (clipping).

### 2.4. Playback State & Trình Quản Lý (`MusicState`, `MusicManager`)
- Mỗi Guild được quản lý bởi một instance `MusicState`.
- **Command Queue** (`_cmd_queue`): Vòng lặp phát nhạc nhận tín hiệu điều khiển (`PlayerCommand`: play, pause, skip, seek, restart, stop) dạng bất đồng bộ hướng sự kiện.
- **Frame-counter Clock**: Đo đếm chính xác số frame âm thanh đã truyền qua Discord Voice UDP để định vị vị trí playback (`/seek` chuẩn xác).
- **Persistent UI Control Panel** (`PersistentMusicView`): Bảng điều khiển gắn liền tin nhắn, tự cập nhật khi bài hát đổi, nút bấm giữ nguyên trạng thái sau khi bot restart.

### 2.5. Tự Phục Hồi & Lưu Trữ (Self-Healing & Persistence)
- **Watchdog / Supervisor** (`player_supervisor`): Tự động phát hiện task bị treo (stalled frames), voice connection bị drop (error 4014) để reconnect và phát tiếp tại vị trí bị ngắt.
- **Graceful Shutdown & State Restoration**: Bắt `SIGINT`, `SIGTERM`, `atexit`, lưu trạng thái hàng đợi và vị trí bài đang phát vào `resume_state.json`. Khởi động lại tự join lại voice channel và tiếp tục bài nhạc đang dở.
- **Storage** (`JsonStore`): Lưu cấu hình guild (`guild_settings.json`), metadata cache (`track_cache.json`), thống kê (`metrics.json`).
- **Disk Audio Cache** (`AudioCache`): Lưu trữ bài hát tải về đĩa cứng dạng `.mka`, cơ chế dọn dẹp LRU theo dung lượng tối đa.

---

## 3. DANH SÁCH LỆNH CHÍNH (SLASH COMMANDS)

| Lệnh | Chức năng |
|---|---|
| `/play <query> [next] [limit]` | Phát nhạc từ URL hoặc từ khoá, hỗ trợ autocomplete gợi ý nhanh |
| `/search <query>` | Tìm kiếm top 5 kết quả YouTube và hiển thị menu chọn |
| `/nowplaying` | Xem thông tin bài đang phát kèm thanh tiến trình |
| `/queue` | Xem danh sách hàng đợi kèm phân trang |
| `/skip`, `/stop`, `/pause`, `/resume` | Điều khiển phát nhạc cơ bản |
| `/seek <seconds>` | Tua tới thời gian cụ thể (chính xác theo frame clock) |
| `/restart` | Phát lại bài hiện tại từ đầu |
| `/remove <index>`, `/move <src> <dst>`, `/jump <index>` | Quản lý thứ tự trong hàng đợi |
| `/mix`, `/clear` | Trộn bài ngẫu nhiên hoặc xoá sạch queue |
| `/autoplay <on/off>` | Tự động phát nhạc liên quan khi hết queue |
| `/247 <on/off>` | Giữ bot trong kênh voice không bị disconnect khi nhàn rỗi |
| `/sleep <minutes>` | Hẹn giờ tắt nhạc |
| `/panel` | Xuất bảng điều khiển persistent với các nút bấm trực quan |
| `/filters` | Menu chọn bộ lọc âm thanh EQ / Bass / Vibe / FX |
| `/cache` | Kiểm tra hoặc dọn dẹp dung lượng disk audio cache |
| `/cookies` | Kiểm tra trạng thái runtime cookies YouTube |
| `/stats`, `/health` | Thống kê hiệu năng, CPU, RAM, jitter, lỗi extraction |
| `/settings` | Cấu hình DJ role, request channel, default volume, filter, timeout |
| `/language` | Đổi ngôn ngữ bot (vi / en) |

---

## 4. ĐIỂM MẠNH (STRENGTHS)

1. **Kháng 403 Forbidden & Vượt Chặn YouTube Cực Tốt**:
   - Tích hợp chuỗi fallback client đa tầng, nạp Deno/Node để giải EJS challenges.
   - Thăm dò HTTP GET Range 1-byte trước khi phát, ngăn lỗi stream câm hoặc sập giữa chừng.
   - Cơ chế Runtime Cookie Jar tự động lưu phiên xoay vòng mà không làm hỏng file cookies gốc.
   - Tích hợp Circuit Breaker hạn chế ăn rate-limit (429) của YouTube.
   - Autocomplete phản hồi nhanh dưới 3s đáp ứng nghiêm ngặt giới hạn của Discord API.

2. **Xử Lý Âm Thanh DSP Cao Cấp (Audiophile-grade)**:
   - Resample chuẩn 48kHz tương thích trực tiếp Opus Discord, giảm suy hao chất lượng khi transcode.
   - Pipeline âm thanh chuyên nghiệp (cinematic, hq, transparent) với multiband limiter, chống méo tiếng / clipping khi âm lượng > 100%.
   - Hỗ trợ đa dạng bộ lọc (Bassboost, Nightcore, Karaoke tách lời, 8D Surround).

3. **Cơ Chế Tự Phục Hồi & Độ Ổn Định Cao**:
   - Tự động phát hiện đứt kết nối voice (error 4014) và kết nối lại tiếp tục bài hát.
   - Watchdog supervisor quét định kỳ gỡ deadlock khi player bị treo.
   - Graceful shutdown lưu snapshot trạng thái hàng đợi và tự resume playback sau khi bot khởi động lại.

4. **Tối Ưu Hiệu Năng & Băng Thông**:
   - Disk Audio Cache (LRU) lưu file nhạc cục bộ, hạn chế tải lại nhiều lần từ YouTube.
   - Short-term Stream URL Cache chống spam nút bấm.

5. **Trải Nghiệm UI/UX Hiện Đại**:
   - Bảng điều khiển persistent view giữ nguyên sau restart.
   - Hỗ trợ đầy đủ song ngữ Vi / En.

---

## 5. ĐIỂM YẾU & RỦI RO (WEAKNESSES & RISKS)

1. **Kiến Trúc Monolithic Quá Lớn**:
   - Bản monolith gần 11.300 dòng đã được tách thành các module runtime, lifecycle và command handlers.
   - Cực kỳ khó bảo trì, khó viết unit test, dễ phát sinh xung đột khi nhiều người cùng phát triển.
   - Khuyến nghị: Cần refactor tách cogs, core audio, services, UI components riêng biệt.

2. **Lưu Trữ Bằng File JSON Đồng Bộ / Bán Đồng Bộ**:
   - Cấu hình guild, cache metadata và resume state đều lưu ở dạng file JSON phẳng (`JsonStore`).
   - Khi bot chạy trên nhiều guild (> 100 guild), I/O file JSON sẽ trở thành điểm nghẽn cổ chai và có nguy cơ lỗi dữ liệu nếu crash lúc write.
   - Khuyến nghị: Cần chuyển sang SQLite hoặc PostgreSQL / Redis.

3. **Tải CPU Máy Chủ Lớn Khi Mở Rộng Quy Mô (Scale)**:
   - Toàn bộ quá trình giải mã, transcode FFmpeg filter chain và mã hoá PCM chạy trực tiếp trên máy chủ bot.
   - Không thể scale ngang (horizontal scaling) cho hàng trăm voice channel cùng lúc.
   - Khuyến nghị: Tích hợp audio worker node rời (như Lavalink hoặc NodeLink) khi cần mở rộng quy mô.

4. **Rủi Ro Lệ Thuộc YouTube Scraping**:
   - Bản chất `yt-dlp` là reverse-engineering YouTube web player. YouTube thay đổi cấu trúc player/SABR thường xuyên có thể làm đứt gãy tính năng phát nhạc bất cứ lúc nào cho đến khi cập nhật bản vá mới.

5. **Một Số Thao Tác Chạy Đồng Bộ Có Thể Gây Micro-Stutter**:
   - Một số logic đọc ghi file cấu hình, băm key cache, hash chuỗi còn chạy trực tiếp trên main thread, có thể gây lag nhẹ Discord gateway heartbeat khi tải cao.

