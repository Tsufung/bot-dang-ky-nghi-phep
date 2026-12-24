# CHANGELOG — BotDangKyNghiPhep

## [1.8.0] - 2026-12-24
### Added
- **Cảnh báo tần suất nghỉ phép & xin về sớm trong tháng (`>= 3 lần`):**
  - Tự động thống kê tổng số lần nghỉ phép (`FULL`/`HALF_AM`/`HALF_PM`) và xin về sớm (`EARLY_LEAVE`) có trạng thái `PENDING`/`APPROVED` của thành viên trong cùng tháng.
  - Khi đạt hoặc vượt ngưỡng (mặc định `MONTHLY_WARNING_THRESHOLD=3`), tự động đính kèm cảnh báo vào thông báo gửi đơn mới và thông báo duyệt đơn để Leader dễ theo dõi (vẫn cho phép gửi đơn, không chặn cứng).

## [1.7.0] - 2026-12-22
### Added
- **File log xoay vòng lưu bền vững (`src/admin_logger.py`):** Ghi toàn bộ thao tác người dùng, phản hồi của bot (`[BOT_REPLY]`), trạng thái kết nối và lỗi hệ thống ra `/app/data/logs/leave_bot.log` (`RotatingFileHandler`, tối đa `2 MB × 5` bản lưu).
- **Đẩy log phản hồi & file log trực tiếp về Bot của Admin (`OWNER`):**
  - Tự động gửi thông báo về DM của Admin khi bot khởi động/phục hồi, có đơn xin nghỉ/về sớm mới, khi Leader duyệt/từ chối đơn, và tự động đính kèm file `leave_bot.log` ngay khi phát sinh bất kỳ lỗi runtime nào (`on_error`).
  - Hỗ trợ tùy chọn `ADMIN_LOG_BOT_TOKEN` & `ADMIN_LOG_CHAT_IDS` nếu muốn đẩy log qua một con bot Admin độc lập (mặc định gửi thẳng vào DM Chủ Bot trên chính bot này).
  - Thêm lệnh Admin: `/logfile` (tải file `leave_bot.log` + xem 25 dòng cuối), `/health` (đo ping Telegram API, uptime, dung lượng log), `/mirrorlog on|off` (bật/tắt đẩy trực tiếp mọi thao tác người dùng về Admin), cùng nút bấm nhanh trong `/admin`.
- **Cơ chế chống treo Polling dài ngày (`Watchdog` + Docker `HEALTHCHECK`):** Kiểm tra kết nối `get_me()` và trạng thái `Updater` mỗi 60s, cập nhật `heartbeat.ts` và tự động thoát để container tự khởi động lại nếu kết nối mạng bị treo sau nhiều ngày chạy liên tục.
### Fixed
- Bổ sung `html.escape` toàn bộ tên hiển thị và lý do nghỉ trong `src/leave_service.py` để tránh lỗi `Can't parse entities` khi người dùng nhập ký tự `<`, `>`, `&` (ví dụ `16h -> 17h30`).
- Khắc phục bước nhập lý do nghỉ trong Group khi Telegram bật Privacy Mode (`can_read_all_group_messages: false`): bổ sung nút chọn nhanh lý do 1 chạm và hướng dẫn `Reply` trực tiếp nếu muốn gõ lý do tùy chỉnh.

## [1.6.0] - 2026-12-16
### Added
- Thêm tính năng **Đăng ký xin phép về sớm** (`EARLY_LEAVE`) với lệnh `/vesom [DD/MM/YYYY] HH:MM [lý do]` và nút **🏃 Xin phép về sớm** ngay trên menu chính (chọn nhanh Ngày → Giờ về → Lý do).
- Đơn xin về sớm cho phép đăng ký ngay trong ngày (không áp dụng quy định trước 3 ngày), không chiếm suất nghỉ giới hạn 2 người/ngày, và vẫn đi qua quy trình Leader duyệt (`✅ Duyệt` / `❌ Từ chối`), hiển thị trong `/choduyet`, `/lichcuatoi`, `/baocao`.
- Bổ sung cột `early_time` trong bảng `leave_requests` (tự động migrate) và Unit Test kiểm chứng.
- **Lịch chọn ngày trực quan (Inline Calendar T2–CN):** Hiển thị đầy đủ tất cả các ngày trong tuần (kể cả Thứ 3, Thứ 4, Thứ 5...) kèm nút chuyển tháng `◀️`/`▶️`, chọn 1 ngày hoặc chọn ngày bắt đầu để kéo liền mạch nhiều ngày (2–5 ngày).
### Changed
- **Điều chỉnh quy định đăng ký sớm 3 ngày (`MIN_ADVANCE_DAYS=3`):** Chỉ áp dụng cho **Thứ 2, Thứ 6 & Ngày lễ**; các ngày còn lại trong tuần (Thứ 3, Thứ 4, Thứ 5...) được đăng ký ngay không ràng buộc trước 3 ngày. Bấm ngày không đủ điều kiện trên lịch sẽ hiện cảnh báo ngay lập tức.

## [1.5.0] - 2026-12-14
### Added
- **Admin (`OWNER`) luôn được phép chat riêng (DM) với Bot**, kèm lệnh nhận quyền 1 lần duy nhất `/claimadmin`.
- Thêm phân quyền chat riêng theo từng user (`allow_dm`): `/allowdm <ID>`, `/blockdm <ID>`, `/dsdm`.

## [1.4.0] - 2026-12-14
### Added
- Hỗ trợ đăng ký **Nửa ngày (Sáng/Chiều)**, **1 ngày (Cả ngày)** và **Nhiều ngày liên tiếp (2–5 ngày hoặc nhập `DD/MM/YYYY-DD/MM/YYYY`)**.
- Luồng hội thoại 3 bước trực quan khi đăng ký: **Hỏi hình thức nghỉ** → **Chọn ngày** → **Chọn lý do** → **Gửi thẻ duyệt Leader** (duyệt/từ chối nguyên đợt nhiều ngày chỉ bằng 1 nút).

## [1.3.0] - 2026-12-14
### Added
- **Chế độ chỉ hoạt động trong Group (Group-Only):** Chặn toàn bộ tương tác chat riêng (`private`).
- **Quy trình Duyệt đơn (`PENDING` → Leader `✅ Duyệt` / `❌ Từ chối`):** Gửi thông báo tag Leader kèm nút duyệt trực tiếp; từ chối tự động mở lại suất nghỉ.
- **Phân quyền 3 cấp (`OWNER` / `LEADER` / `MEMBER`):** Thêm lệnh `/setleader`, `/unsetleader`, `/dsleader`, `/xemuser`, `/tuongtac`, `/choduyet` và bảng `interaction_logs`.

## [1.2.0] - 2026-12-14
### Added
- Bổ sung bảng `members` lưu định danh vĩnh viễn theo **Telegram User ID**, hiển thị `ID` trong mọi xác nhận/tra cứu/báo cáo Leader để chống đăng ký hộ hoặc mạo danh.
- Thêm lệnh Leader `/danhsachnv` và `/datten <user_id> <Tên chính thức>`.

## [1.1.0] - 2026-12-14
### Added
- Bổ sung điều kiện đăng ký sớm tối thiểu **3 ngày** (`MIN_ADVANCE_DAYS=3`): chặn đăng ký trong ngày, cách 1 ngày hoặc 2 ngày; tự động lọc danh sách ngày hợp lệ trong menu chọn nhanh và bổ sung Unit Test kiểm chứng.

## [1.0.0] - 2026-12-14
### Added
- Khởi tạo dự án độc lập `BotDangKyNghiPhep` (Python + `python-telegram-bot` v21 + SQLite).
- Luật kiểm tra tối đa 2 suất nghỉ/ngày cho **Thứ 2**, **Thứ 6** và **Ngày lễ** (cố định + tùy chỉnh bởi Leader) với transaction `BEGIN IMMEDIATE` chống trùng slot.
- Giao diện Inline Keyboard cho kỹ thuật đăng ký nhanh, tra cứu slot (`🟢 0/2`, `🟡 1/2`, `🔴 ĐỦ 2/2`), xem lịch cá nhân, hủy đơn và báo cáo 30 ngày cho Leader.
- Bộ Unit Test đầy đủ (`tests/test_leave_service.py`) và `Dockerfile` sẵn sàng deploy Cloud Server.
