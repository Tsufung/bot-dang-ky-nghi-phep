# Bot Telegram Đăng Ký & Tra Cứu Lịch Nghỉ Phép

Bot Telegram dành cho **đội Kỹ thuật & Leader** để đăng ký nghỉ phép, tự động kiểm tra giới hạn **tối đa 2 suất nghỉ** vào **Thứ 2 (đầu tuần)**, **Thứ 6 (cuối tuần)** và **các Ngày lễ**, đồng thời tra cứu lịch nghỉ toàn team nhanh chóng.

## 1. Quy tắc nghiệp vụ
- **Thời gian đăng ký sớm (`MIN_ADVANCE_DAYS=3`):** Chỉ áp dụng bắt buộc đăng ký trước **ít nhất 3 ngày** đối với **Thứ 2, Thứ 6 và Ngày lễ**. Các ngày còn lại trong tuần (Thứ 3, Thứ 4, Thứ 5...) không ràng buộc đăng ký trước 3 ngày.
- **Thứ 2, Thứ 6 và Ngày lễ Việt Nam (01/01, 30/04, 01/05, 02/09 + ngày lễ tùy chỉnh do Leader thêm):** Giới hạn tối đa **2 suất nghỉ/ngày** (`MAX_SLOTS_RESTRICTED=2`).
  - Khi còn slot (`0/2`, `1/2`): Cho phép kỹ thuật đăng ký ngay.
  - Khi đủ slot (`2/2`): Tự động chặn đăng ký mới và báo tên 2 thành viên đã giữ suất.
- **Ngày thường (Thứ 3, Thứ 4, Thứ 5 không phải lễ):** Cho phép đăng ký bình thường, vẫn lưu tập trung để Leader theo dõi.
- **Hủy đơn nghỉ:** Khi kỹ thuật hủy đơn nghỉ sắp tới, suất nghỉ được mở lại ngay lập tức cho thành viên khác.

## 2. Danh sách lệnh Telegram
- `/start` hoặc `/menu` — Mở menu nút bấm trực quan
- `/dangky DD/MM/YYYY [lý do]` — Đăng ký nghỉ ngày cụ thể (hoặc bấm nút chọn nhanh Thứ 2 / Thứ 6 / Ngày lễ)
- `/vesom [DD/MM/YYYY] HH:MM [lý do]` — Đăng ký xin phép về sớm (cho phép đăng ký trong ngày, không chiếm suất nghỉ phép, gửi Leader duyệt)
- `/tracuu DD/MM/YYYY` — Kiểm tra ngày đó đã có ai đăng ký chưa, còn bao nhiêu suất
- `/lichcuatoi` — Xem các ngày nghỉ sắp tới của bạn
- `/huy DD/MM/YYYY` — Hủy đơn nghỉ của bạn
- `/myid` — Xem Telegram User ID để cấu hình quyền Leader

### Lệnh dành riêng cho Leader (`LEADER_IDS` trong `.env`)
- `/baocao` — Xem tổng hợp toàn bộ lịch nghỉ của team trong 30 ngày tới
- `/themle DD/MM/YYYY Tên ngày lễ` — Thêm ngày lễ tùy chỉnh (Tết Âm lịch, Giỗ Tổ, nghỉ bù...) để áp dụng giới hạn 2 suất
- `/xoale DD/MM/YYYY` — Xóa ngày lễ tùy chỉnh
- `/huyho MãĐơn` — Hủy hộ suất nghỉ của thành viên theo mã đơn `[#ID]`

### Lệnh dành riêng cho Admin / Chủ Bot (`OWNER` — dùng trong DM `/admin`)
- `/logfile` (hoặc `/log`) — Xem 25 dòng log mới nhất và tải file `leave_bot.log` trực tiếp về Telegram
- `/health` — Kiểm tra ping kết nối Telegram API, uptime, heartbeat watchdog và dung lượng file log
- `/mirrorlog on|off` — Bật/tắt chế độ đẩy trực tiếp mọi thao tác của user về chat Admin

## 3. Cài đặt & Chạy Local
```bash
cd BotDangKyNghiPhep
pip install -r requirements.txt
copy .env.example .env
# Điền TELEGRAM_BOT_TOKEN (từ @BotFather) và LEADER_IDS vào file .env
python -m src.bot
```

## 4. Chạy Unit Test
```bash
python -m unittest discover -s tests -v
```
