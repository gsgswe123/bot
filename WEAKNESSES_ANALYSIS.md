# BÁO CÁO PHÂN TÍCH TOÀN DIỆN CÁC ĐIỂM YẾU & RỦI RO CỦA DISCORD MUSIC BOT

> Tài liệu phân tích chuyên sâu các lỗ hổng kiến trúc, rủi ro vận hành, hiệu năng, tài nguyên và khả năng mở rộng của bot. Phần đánh giá monolith bên dưới là bối cảnh lịch sử trước đợt tách module.

---

## 1. ĐIỂM YẾU VỀ KIẾN TRÚC & MÃ NGUỒN (ARCHITECTURE & CODE QUALITY)

### 1.1. Siêu Monolith một file duy nhất (~11.300 dòng code)
- **Thực trạng trước refactor**: Toàn bộ hệ thống từng dồn vào một file Python. Hiện phần runtime nằm ở `core.py`, lifecycle ở `main.py`, còn slash commands ở `command_handlers.py` và được đăng ký bởi `music_cog.py`.
- **Tác động & Rủi ro**:
  - Không thể chia việc cho nhiều lập trình viên làm cùng lúc mà không xung đột git merge liên tục.
  - Quá trình đọc mã nguồn, debug hoặc review cực kỳ khó khăn.
  - Không thể tách nhỏ để viết Unit Test và Integration Test tự động.
- **Khắc phục**: Tách cấu trúc thư mục dạng module:
  - `bot/cogs/` (chứa các Slash commands theo nhóm: music, settings, admin, stats).
  - `bot/audio/` (chứa `AudioPlayer`, `DSPFilters`, `FFmpegProcess`).
  - `bot/extractors/` (chứa `YtdlpClient`, `YouTubeStack`, `CircuitBreaker`).
  - `bot/ui/` (chứa Views, Buttons, Selects, Modals).
  - `bot/database/` (chứa Data repositories).

### 1.2. Phụ thuộc quá nhiều vào Biến Toàn Cục (Global State & Locks)
- **Thực trạng**: Mã nguồn dùng hàng loạt cờ và biến toàn cục (`_YTDLP_SEM`, `_ytdlp_global_cooldown_until`, `_COOKIE_DEAUTH_AT`, `_RESAMPLERS`, `_AUDIO_PIPELINES`, `_HTTP_RECONNECT_FLAGS`).
- **Tác động**: Rủi ro Race Condition khi nhiều guild gọi lệnh cùng lúc; việc reset trạng thái hoặc chạy test cô lập (isolated test) gần như bất khả thi.

---

## 2. ĐIỂM YẾU VỀ HIỆU NĂNG & MỞ RỘNG (PERFORMANCE & SCALABILITY)

### 2.1. FFmpeg Subprocess chạy cục bộ trên máy chủ bot (Không có Audio Node rời)
- **Thực trạng**: Khi một Guild phát nhạc, bot khởi tạo tiến trình `ffmpeg` thông qua `discord.FFmpegPCMAudio`.
- **Tác động**:
  - Mỗi stream nhạc kèm chuỗi filter DSP phức tạp (resampling 48kHz, limiter, EQ, compressor) ngốn khoảng 5% - 15% của một CPU core.
  - Khi bot được thêm vào nhiều server và có từ 10 đến 30 kênh voice cùng phát, CPU máy chủ sẽ bị bão hoà 100%, gây hiện tượng giật lag, drop frame audio, rớt voice gateway Discord.
- **Khắc phục**: Chuyển sang kiến trúc tách rời Voice Node như **Lavalink** hoặc **NodeLink** để offload toàn bộ việc giải mã và truyền tải audio sang worker node riêng.

### 2.2. Nghẽn đồng thời yt-dlp (Semaphore & ThreadPool Bottleneck)
- **Thực trạng**: yt-dlp là thư viện đồng bộ (blocking I/O & CPU-bound), bot phải đưa vào `ThreadPoolExecutor` và giới hạn bởi `_YTDLP_SEM` (mặc định 1 - 2 concurrency permit để tránh bị YouTube 429).
- **Tác động**:
  - Khi có 10 người ở các server khác nhau cùng gõ `/play`, các yêu cầu sau sẽ phải xếp hàng chờ `_YTDLP_SEM`.
  - Discord Slash Command yêu cầu phản hồi trong vòng 3 giây. Nếu bị kẹt semaphore quá lâu, tương tác sẽ bị timeout (`Interaction failed`).

---

## 3. ĐIỂM YẾU VỀ LƯU TRỮ & TOÀN VẸN DỮ LIỆU (STORAGE & PERSISTENCE)

### 3.1. Phụ thuộc vào file JSON phẳng (`JsonStore`)
- **Thực trạng**: Toàn bộ cấu hình (`guild_settings.json`), lịch sử (`track_cache.json`), thống kê (`metrics.json`), và trạng thái phục hồi (`resume_state.json`) đều được ghi ra đĩa dưới dạng file JSON thô bằng phương thức đồng bộ.
- **Tác động & Rủi ro**:
  - Khi số lượng server tăng, việc serialize và ghi toàn bộ file JSON mỗi 2 phút (`auto_save`) gây tắc nghẽn I/O đĩa cứng.
  - Nguy cơ mất cấu hình nếu máy chủ mất nguồn hoặc crash đúng tích tắc file đang ghi đè.
- **Khắc phục**: Thay thế bằng cơ sở dữ liệu phi tập trung hoặc quan hệ nhẹ như **SQLite** (với WAL mode) hoặc **PostgreSQL**.

### 3.2. Nguy cơ tràn đĩa từ Disk Audio Cache (`AudioCache`)
- **Thực trạng**: Bot tải và lưu các file `.mka` vào ổ cứng để phát lại nhanh. Cơ chế dọn dẹp LRU chỉ kích hoạt sau khi file mới đã tải xong (`_evict_if_needed`).
- **Tác động**: Nếu nhiều người dùng đồng thời request các track dài hoặc playlist hàng trăm bài, dung lượng đĩa có thể vượt ngưỡng giới hạn đột ngột trước khi hàm dọn rác kịp quét, dẫn đến đơ máy chủ VPS do đầy dung lượng ổ cứng (100% Disk Full).

---

## 4. RỦI RO PHÁP LÝ & BẢN QUYỀN / SCRAPING (LEGAL & YOUTUBE RESILIENCE)

### 4.1. Lệ thuộc hoàn toàn vào cơ chế Scrape YouTube không chính thức
- **Thực trạng**: Bot dựa vào `yt-dlp` giả lập web client, TV client, Android client cùng các thủ thuật PO Token (Proof of Origin) và EJS runtime (Deno).
- **Rủi ro**:
  - YouTube thay đổi thuật toán player, cipher n-token hoặc bắt buộc GVS PO Token cứng theo IP định kỳ. Khi đó bot sẽ ngay lập tức bị lỗi 403 hàng loạt cho tới khi `yt-dlp` cập nhật.
  - Tự động download và trích xuất audio vi phạm Điều khoản Dịch vụ (ToS) của YouTube, rủi ro IP máy chủ bị YouTube đưa vào blacklist (Shadowban / Captcha challenge).

### 4.2. Rủi ro lộ lọt và hết hạn Cookie YouTube
- **Thực trạng**: Để lấy được audio chất lượng cao và hạn chế bot detection, bot phải dùng `cookies.txt`.
- **Rủi ro**:
  - Cookie YouTube chứa phiên đăng nhập tài khoản Google cá nhân. Nếu file cookie bị rò rỉ, tài khoản Google liên kết sẽ bị chiếm quyền.
  - Cookie YouTube có hạn dùng ngắn và thường xuyên bị đăng xuất tự động (Google security challenge). Khi hết hạn, bot sẽ rơi vào trạng thái lỗi mà người dùng không hay biết nếu không check `/cookies`.


---

## 5. ĐIỂM YẾU VỀ BẤT ĐỒNG BỘ & QUẢN LÝ TIẾN TRÌNH (ASYNC & CONCURRENCY)

### 5.1. Nguy cơ rò rỉ tiến trình con FFmpeg (Process Leak)
- **Thực trạng**: discord.py quản lý luồng gửi gói UDP và spawn tiến trình `ffmpeg.exe` dưới nền. Khi người dùng bấm skip hoặc stop liên tục, bot gọi `vc.stop()`.
- **Rủi ro**: Trên môi trường Windows, tiến trình FFmpeg thỉnh thoảng không được terminate gọn gàng nếu pipe stdin/stdout bị ngắt đột ngột, dẫn đến tích tụ các tiến trình `ffmpeg.exe` "ma" (zombie/orphan process) chạy ngầm ngốn CPU và RAM cho đến khi khởi động lại máy chủ.

### 5.2. Các tác vụ chạy ngầm không được kiểm soát vòng đời chặt chẽ
- **Thực trạng**: Sử dụng `spawn_bg()` hoặc `asyncio.create_task()` trực tiếp không gom nhóm `TaskGroup` hay lưu tham chiếu tập trung (strong references).
- **Rủi ro**: Python Garbage Collector có thể dọn dẹp task khi chưa hoàn tất nếu không giữ reference; các exception phát sinh bên trong background task không có handler tập trung sẽ bị nuốt chửng hoặc in cảnh báo `Task exception was never retrieved`.

---

## 6. ĐIỂM YẾU VỀ BẢO MẬT & QUYỀN HẠN (SECURITY & PERMISSIONS)

### 6.1. Thiếu phân quyền Role DJ chặt chẽ ở cấp độ Discord Permission
- **Thực trạng**: Kiểm tra DJ Role được thực hiện thủ công bằng code Python logic thay vì phân quyền cấp Discord App Command Permissions tích hợp.
- **Rủi ro**: Dễ xảy ra sơ hở nếu cấu hình guild bị lỗi hoặc ai đó xoá nhầm Role, dẫn tới thành viên thông thường vẫn có thể spam `/stop`, `/clear`, `/mix` phá kênh voice.

### 6.2. Không hỗ trợ Sharding
- **Thực trạng**: Bot kế thừa trực tiếp từ `commands.Bot` thay vì `commands.AutoShardedBot`.
- **Rủi ro**: Khi bot vượt mốc 2.500 server (giới hạn một Gateway WebSocket của Discord), bot sẽ không thể kết nối hoặc bị Discord ngắt kết nối bắt buộc sharding.

---

## 7. BẢNG TỔNG KẾT MỨC ĐỘ NGUY HIỂM

| Vấn đề | Phân loại | Mức độ | Ưu tiên khắc phục |
|---|---|---|---|
| Monolith 11.300 dòng | Kiến trúc | Cao | P1 (Cần tái cấu trúc ngay) |
| Chạy FFmpeg trực tiếp trên bot host | Tài nguyên / Scale | Nghiêm trọng | P1 (Nếu muốn mở rộng trên 20 guild) |
| Lưu JSON đồng bộ | Toàn vẹn dữ liệu | Trung bình | P2 (Chuyển sang SQLite) |
| yt-dlp Semaphore nghẽn lệnh `/play` | Hiệu năng / UX | Cao | P2 (Tối ưu worker pool) |
| Thiếu AutoShardedBot | Khả năng mở rộng | Trung bình | P3 (Cần trước khi bot đạt 2000 guild) |
| Rủi ro rò rỉ tiến trình FFmpeg trên Windows | Ổn định hệ thống | Trung bình | P2 (Thêm cleanup hook) |
| YouTube đổi cơ chế chống bot | Ngoại cảnh | Nghiêm trọng | P1 (Theo dõi bản cập nhật yt-dlp liên tục) |

