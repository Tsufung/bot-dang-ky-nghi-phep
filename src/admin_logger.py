from __future__ import annotations

import html
import io
import logging
from logging.handlers import RotatingFileHandler
import os
import time
from datetime import datetime, timedelta, timezone, tzinfo
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from telegram import Bot
from telegram.constants import ParseMode


class _TzFormatter(logging.Formatter):
    def __init__(self, fmt: str, tz: tzinfo) -> None:
        super().__init__(fmt)
        self._tz = tz

    def formatTime(self, record: logging.LogRecord, datefmt: str | None = None) -> str:
        dt = datetime.fromtimestamp(record.created, tz=self._tz)
        return dt.strftime(datefmt or "%Y-%m-%d %H:%M:%S")


def setup_persistent_logging(log_file_path: str, timezone_name: str = "Asia/Ho_Chi_Minh") -> logging.Logger:
    """Thiết lập ghi log đồng thời ra console và file xoay vòng (RotatingFileHandler) lưu bền vững."""
    try:
        tz: tzinfo = ZoneInfo(timezone_name)
    except ZoneInfoNotFoundError:
        tz = timezone(timedelta(hours=7))

    parent = os.path.dirname(log_file_path)
    if parent:
        os.makedirs(parent, exist_ok=True)

    fmt = _TzFormatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s", tz=tz)
    root = logging.getLogger()
    root.setLevel(logging.INFO)

    # Tránh nhân đôi handler khi gọi lại trong test
    has_console = any(isinstance(h, logging.StreamHandler) and not isinstance(h, RotatingFileHandler) for h in root.handlers)
    if not has_console:
        ch = logging.StreamHandler()
        ch.setFormatter(fmt)
        root.addHandler(ch)

    abs_target = os.path.abspath(log_file_path)
    has_file = any(
        isinstance(h, RotatingFileHandler) and os.path.abspath(getattr(h, "baseFilename", "")) == abs_target
        for h in root.handlers
    )
    if not has_file:
        fh = RotatingFileHandler(
            log_file_path,
            maxBytes=2 * 1024 * 1024,  # 2 MB / file
            backupCount=5,
            encoding="utf-8",
        )
        fh.setFormatter(fmt)
        root.addHandler(fh)

    # Giảm nhiễu từ httpx polling mỗi 10-20s để file log tập trung vào hoạt động & phản hồi thực tế
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)

    return logging.getLogger("leave_bot")


def write_heartbeat(heartbeat_path: str) -> None:
    parent = os.path.dirname(heartbeat_path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    with open(heartbeat_path, "w", encoding="utf-8") as f:
        f.write(f"{time.time():.3f}\n")


def read_log_tail(log_file_path: str, max_lines: int = 30, max_chars: int = 3400) -> str:
    if not log_file_path or not os.path.exists(log_file_path):
        return "(Chưa có dữ liệu file log)"
    with open(log_file_path, "r", encoding="utf-8", errors="replace") as f:
        lines = f.readlines()
    snippet = "".join(lines[-max(1, max_lines):]).strip()
    if len(snippet) > max_chars:
        snippet = "...\n" + snippet[-max_chars:]
    return snippet or "(File log đang trống)"


class AdminLogReporter:
    """Ghi nhật ký phản hồi vào file log và tự động đẩy cảnh báo / file log về Bot của Admin."""

    def __init__(
        self,
        log_file_path: str,
        heartbeat_path: str,
        admin_bot_token: str = "",
    ) -> None:
        self.log_file_path = log_file_path
        self.heartbeat_path = heartbeat_path
        self.started_at = time.time()
        self.last_ok_poll_at = time.time()
        self._last_error_push_at = 0.0
        self._external_bot: Bot | None = Bot(token=admin_bot_token) if admin_bot_token else None
        self.logger = logging.getLogger("leave_bot")

    def uptime_str(self) -> str:
        sec = max(0, int(time.time() - self.started_at))
        days, rem = divmod(sec, 86400)
        hours, rem = divmod(rem, 3600)
        mins, s = divmod(rem, 60)
        if days > 0:
            return f"{days}d {hours:02d}h {mins:02d}m"
        return f"{hours:02d}h {mins:02d}m {s:02d}s"

    def log_file_size_kb(self) -> float:
        if not self.log_file_path or not os.path.exists(self.log_file_path):
            return 0.0
        return round(os.path.getsize(self.log_file_path) / 1024.0, 1)

    def record_bot_reply(self, chat_id: int, chat_type: str, user_id: int, user_name: str, action: str, reply_preview: str) -> None:
        clean_preview = " ".join((reply_preview or "").split())[:180]
        self.logger.info(
            "[BOT_REPLY] chat=%s(%s) user=%s(%s) action=%s -> %s",
            chat_id,
            chat_type,
            user_name,
            user_id,
            action,
            clean_preview,
        )

    async def push_to_admins(
        self,
        fallback_bot: Bot,
        admin_chat_ids: set[int],
        html_message: str,
        attach_log_file: bool = False,
        rate_limit_error: bool = False,
    ) -> int:
        if not admin_chat_ids:
            return 0
        now = time.time()
        if rate_limit_error:
            if now - self._last_error_push_at < 20.0:
                return 0
            self._last_error_push_at = now

        target_bot = self._external_bot or fallback_bot
        sent = 0
        log_bytes: bytes | None = None
        if attach_log_file and self.log_file_path and os.path.exists(self.log_file_path):
            try:
                with open(self.log_file_path, "rb") as f:
                    data = f.read()
                # Gửi tối đa 1.5 MB cuối file log để luôn nhanh và nhẹ
                log_bytes = data[-1536 * 1024:] if len(data) > 1536 * 1024 else data
            except Exception as exc:
                self.logger.warning("Không đọc được file log để đính kèm: %s", exc)

        for cid in sorted(admin_chat_ids):
            try:
                await target_bot.send_message(
                    chat_id=cid,
                    text=html_message,
                    parse_mode=ParseMode.HTML,
                )
                if log_bytes:
                    bio = io.BytesIO(log_bytes)
                    bio.name = os.path.basename(self.log_file_path) or "leave_bot.log"
                    await target_bot.send_document(
                        chat_id=cid,
                        document=bio,
                        filename=bio.name,
                        caption=f"📄 File log hệ thống ({self.log_file_size_kb()} KB)",
                    )
                sent += 1
            except Exception as exc:
                self.logger.warning("Không gửi được log phản hồi tới Admin ID %s: %s", cid, exc)
        return sent

    def format_tail_html(self, lines: int = 25) -> str:
        tail = read_log_tail(self.log_file_path, max_lines=lines, max_chars=3300)
        return (
            f"📄 <b>NHẬT KÝ FILE LOG GẦN NHẤT ({lines} dòng cuối)</b>\n"
            f"• Đường dẫn: <code>{html.escape(self.log_file_path)}</code> ({self.log_file_size_kb()} KB)\n"
            f"• Uptime: <b>{self.uptime_str()}</b>\n\n"
            f"<pre>{html.escape(tail)}</pre>"
        )
