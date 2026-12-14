from __future__ import annotations

from datetime import date, datetime

# Các ngày lễ dương lịch cố định hàng năm tại Việt Nam (tháng, ngày): tên ngày lễ
FIXED_VN_HOLIDAYS: dict[tuple[int, int], str] = {
    (1, 1): "Tết Dương Lịch",
    (4, 30): "Ngày Giải Phóng Miền Nam (30/04)",
    (5, 1): "Ngày Quốc Tế Lao Động (01/05)",
    (9, 2): "Ngày Quốc Khánh (02/09)",
}

WEEKDAY_VI = {
    0: "Thứ 2",
    1: "Thứ 3",
    2: "Thứ 4",
    3: "Thứ 5",
    4: "Thứ 6",
    5: "Thứ 7",
    6: "Chủ Nhật",
}


def format_date_vi(d: date) -> str:
    return d.strftime("%d/%m/%Y")


def format_date_with_weekday(d: date) -> str:
    return f"{WEEKDAY_VI[d.weekday()]} ({d.strftime('%d/%m/%Y')})"


def parse_user_date(raw: str) -> date | None:
    """Hỗ trợ nhập DD/MM/YYYY, DD-MM-YYYY hoặc YYYY-MM-DD."""
    text = (raw or "").strip()
    for fmt in ("%d/%m/%Y", "%d-%m-%Y", "%Y-%m-%d"):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    return None


def get_fixed_holiday_name(d: date) -> str | None:
    return FIXED_VN_HOLIDAYS.get((d.month, d.day))
