from __future__ import annotations

import html
import logging
from datetime import date, timedelta

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ParseMode
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
)

from .config import BotConfig, load_config
from .holidays_vn import format_date_vi, format_date_with_weekday, parse_user_date
from .leave_service import DaySlotStatus, LeaveService

logging.basicConfig(
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger("leave_bot")


def _display_name(update: Update) -> tuple[int, str, str]:
    user = update.effective_user
    assert user is not None
    full = " ".join(p for p in [user.first_name, user.last_name] if p).strip()
    if not full:
        full = user.username or f"User {user.id}"
    return user.id, full, user.username or ""


def _slot_badge(st: DaySlotStatus) -> str:
    if not st.is_restricted or st.max_slots is None:
        return f"⚪ {st.used_slots} người"
    if st.is_full:
        return f"🔴 ĐỦ {st.used_slots}/{st.max_slots}"
    if st.used_slots > 0:
        return f"🟡 {st.used_slots}/{st.max_slots}"
    return f"🟢 0/{st.max_slots}"


def _format_day_detail(st: DaySlotStatus) -> str:
    header = (
        f"📅 <b>{format_date_with_weekday(st.target_date)}</b>\n"
        f"🏷️ {html.escape(st.restriction_label)} — <b>{_slot_badge(st)}</b>\n"
    )
    if not st.booked:
        return header + "✨ Chưa có kỹ thuật nào đăng ký nghỉ ngày này."
    lines = [header + "👥 <b>Danh sách đã đăng ký:</b>"]
    for idx, rec in enumerate(st.booked, start=1):
        u_tag = f" (@{html.escape(rec.username)})" if rec.username else ""
        r_tag = f" — <i>{html.escape(rec.reason)}</i>" if rec.reason else ""
        lines.append(
            f"  {idx}. <b>{html.escape(rec.full_name)}</b>{u_tag} [ID: <code>{rec.user_id}</code>]{r_tag} [#{rec.id}]"
        )
    return "\n".join(lines)


class LeaveTelegramBot:
    def __init__(self, config: BotConfig, service: LeaveService) -> None:
        self.config = config
        self.service = service

    def is_leader(self, user_id: int) -> bool:
        return user_id in self.config.leader_ids

    def _main_menu_kb(self, user_id: int) -> InlineKeyboardMarkup:
        rows = [
            [
                InlineKeyboardButton("📝 Đăng ký nghỉ phép", callback_data="menu:register"),
                InlineKeyboardButton("📅 Tra cứu slot nghỉ", callback_data="menu:lookup"),
            ],
            [
                InlineKeyboardButton("📋 Lịch nghỉ của tôi", callback_data="menu:mine"),
                InlineKeyboardButton("❌ Hủy đơn nghỉ", callback_data="menu:cancel"),
            ],
        ]
        if self.is_leader(user_id):
            rows.append(
                [InlineKeyboardButton("👑 Báo cáo Leader (30 ngày tới)", callback_data="menu:leader")]
            )
        return InlineKeyboardMarkup(rows)

    def _welcome_text(self, full_name: str, user_id: int) -> str:
        role = "👑 Leader / Quản lý" if self.is_leader(user_id) else "🛠️ Kỹ thuật viên"
        return (
            f"Xin chào <b>{html.escape(full_name)}</b> ({role})!\n\n"
            f"📌 <b>Bot Quản Lý & Đăng Ký Lịch Nghỉ Phép</b>\n"
            f"• Các ngày <b>Thứ 2</b>, <b>Thứ 6</b> và <b>Ngày lễ</b> chỉ cho phép tối đa "
            f"<b>{self.config.max_slots_restricted} suất nghỉ/ngày</b>.\n"
            f"• Yêu cầu đăng ký sớm tối thiểu <b>{self.config.min_advance_days} ngày</b> trước ngày nghỉ "
            f"(cách 1–2 ngày không thể đăng ký).\n"
            f"• 🔒 <b>Định danh chính chủ bằng Telegram ID (<code>{user_id}</code>)</b>: Mỗi kỹ thuật tự dùng tài khoản cá nhân, không đăng ký hộ.\n"
            f"• Chọn nút bên dưới hoặc dùng lệnh nhanh:\n"
            f"  – <code>/dangky DD/MM/YYYY [lý do]</code> : Đăng ký nghỉ\n"
            f"  – <code>/tracuu DD/MM/YYYY</code> : Kiểm tra slot ngày cụ thể\n"
            f"  – <code>/huy DD/MM/YYYY</code> : Hủy đơn nghỉ của bạn\n"
            f"  – <code>/lichcuatoi</code> : Xem lịch nghỉ đã đăng ký\n"
            f"  – <code>/myid</code> : Xem Telegram ID của bạn"
        )

    # ==================== COMMAND HANDLERS ====================
    async def cmd_start(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        uid, full_name, username = _display_name(update)
        member = self.service.sync_member(uid, full_name, username)
        await update.effective_message.reply_text(
            self._welcome_text(member.display_name, uid),
            parse_mode=ParseMode.HTML,
            reply_markup=self._main_menu_kb(uid),
        )

    async def cmd_myid(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        uid, full_name, _ = _display_name(update)
        role = "Leader" if self.is_leader(uid) else "Thành viên"
        await update.effective_message.reply_text(
            f"👤 <b>{html.escape(full_name)}</b>\n🆔 Telegram User ID: <code>{uid}</code>\n🔑 Quyền hiện tại: <b>{role}</b>",
            parse_mode=ParseMode.HTML,
        )

    async def cmd_register(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        uid, full_name, username = _display_name(update)
        if not context.args:
            await self._send_register_picker(update, is_callback=False)
            return
        d = parse_user_date(context.args[0])
        if not d:
            await update.effective_message.reply_text(
                "⚠️ Sai định dạng ngày. Vui lòng nhập theo dạng <code>/dangky DD/MM/YYYY [lý do]</code>\nVí dụ: <code>/dangky 25/12/2026 Về quê</code>",
                parse_mode=ParseMode.HTML,
            )
            return
        reason = " ".join(context.args[1:])
        res = self.service.register_leave(d, uid, full_name, username=username, reason=reason)
        await update.effective_message.reply_text(
            res.message,
            parse_mode=ParseMode.HTML,
            reply_markup=self._main_menu_kb(uid),
        )

    async def cmd_lookup(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        uid, _, _ = _display_name(update)
        if not context.args:
            await self._send_upcoming_lookup(update, is_callback=False)
            return
        d = parse_user_date(context.args[0])
        if not d:
            await update.effective_message.reply_text(
                "⚠️ Sai định dạng ngày. Ví dụ: <code>/tracuu 25/12/2026</code>",
                parse_mode=ParseMode.HTML,
            )
            return
        st = self.service.get_day_status(d)
        kb_rows = []
        min_date = self.service.today() + timedelta(days=self.config.min_advance_days)
        if not st.is_full and d >= min_date:
            kb_rows.append(
                [InlineKeyboardButton(f"✅ Đăng ký nghỉ {format_date_vi(d)}", callback_data=f"reg:{d.isoformat()}")]
            )
        kb_rows.append([InlineKeyboardButton("🏠 Menu chính", callback_data="menu:home")])
        await update.effective_message.reply_text(
            _format_day_detail(st),
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup(kb_rows),
        )

    async def cmd_cancel(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        uid, _, _ = _display_name(update)
        if not context.args:
            await self._send_cancel_picker(update, is_callback=False)
            return
        d = parse_user_date(context.args[0])
        if not d:
            await update.effective_message.reply_text(
                "⚠️ Sai định dạng ngày. Ví dụ: <code>/huy 25/12/2026</code>",
                parse_mode=ParseMode.HTML,
            )
            return
        res = self.service.cancel_leave_by_user(d, uid)
        await update.effective_message.reply_text(
            res.message, parse_mode=ParseMode.HTML, reply_markup=self._main_menu_kb(uid)
        )

    async def cmd_my_leaves(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        await self._send_my_leaves(update, is_callback=False)

    # ==================== LEADER COMMANDS ====================
    async def cmd_leader_report(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        uid, _, _ = _display_name(update)
        if not self.is_leader(uid):
            await update.effective_message.reply_text("🔒 Lệnh này chỉ dành cho Leader (cấu hình LEADER_IDS trong .env).")
            return
        await self._send_leader_report(update, is_callback=False)

    async def cmd_add_holiday(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        uid, _, _ = _display_name(update)
        if not self.is_leader(uid):
            await update.effective_message.reply_text("🔒 Chỉ Leader mới có quyền thêm ngày lễ.")
            return
        if not context.args:
            await update.effective_message.reply_text(
                "Cú pháp: <code>/themle DD/MM/YYYY Tên ngày lễ</code>\nVí dụ: <code>/themle 29/01/2027 Tết Âm Lịch</code>",
                parse_mode=ParseMode.HTML,
            )
            return
        d = parse_user_date(context.args[0])
        if not d:
            await update.effective_message.reply_text("⚠️ Ngày không hợp lệ (dùng DD/MM/YYYY).")
            return
        name = " ".join(context.args[1:]) or "Ngày lễ"
        res = self.service.add_custom_holiday(d, name, uid)
        await update.effective_message.reply_text(res.message, parse_mode=ParseMode.HTML)

    async def cmd_remove_holiday(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        uid, _, _ = _display_name(update)
        if not self.is_leader(uid):
            await update.effective_message.reply_text("🔒 Chỉ Leader mới có quyền xóa ngày lễ.")
            return
        if not context.args:
            await update.effective_message.reply_text("Cú pháp: <code>/xoale DD/MM/YYYY</code>", parse_mode=ParseMode.HTML)
            return
        d = parse_user_date(context.args[0])
        if not d:
            await update.effective_message.reply_text("⚠️ Ngày không hợp lệ (dùng DD/MM/YYYY).")
            return
        res = self.service.remove_custom_holiday(d)
        await update.effective_message.reply_text(res.message, parse_mode=ParseMode.HTML)

    async def cmd_leader_cancel_id(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        uid, _, _ = _display_name(update)
        if not self.is_leader(uid):
            await update.effective_message.reply_text("🔒 Chỉ Leader mới có quyền hủy hộ đơn của thành viên.")
            return
        if not context.args or not context.args[0].isdigit():
            await update.effective_message.reply_text("Cú pháp: <code>/huyho MãĐơn</code> (ví dụ: <code>/huyho 12</code>)", parse_mode=ParseMode.HTML)
            return
        res = self.service.cancel_leave_by_id(int(context.args[0]))
        await update.effective_message.reply_text(res.message, parse_mode=ParseMode.HTML)

    async def cmd_leader_set_name(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        uid, _, _ = _display_name(update)
        if not self.is_leader(uid):
            await update.effective_message.reply_text("🔒 Chỉ Leader mới có quyền đặt tên chính thức theo ID.")
            return
        if len(context.args) < 2 or not context.args[0].isdigit():
            await update.effective_message.reply_text(
                "Cú pháp: <code>/datten TelegramUserID Tên chính thức</code>\nVí dụ: <code>/datten 123456789 Nguyễn Văn A</code>",
                parse_mode=ParseMode.HTML,
            )
            return
        target_uid = int(context.args[0])
        official_name = " ".join(context.args[1:])
        res = self.service.set_member_official_name(target_uid, official_name)
        await update.effective_message.reply_text(res.message, parse_mode=ParseMode.HTML)

    async def cmd_leader_members(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        uid, _, _ = _display_name(update)
        if not self.is_leader(uid):
            await update.effective_message.reply_text("🔒 Chỉ Leader mới có quyền xem danh sách nhân sự.")
            return
        members = self.service.list_members()
        if not members:
            await update.effective_message.reply_text("📋 Chưa có thành viên nào tương tác với bot.")
            return
        lines = [f"👥 <b>DANH SÁCH KỸ THUẬT ĐÃ ĐỊNH DANH ({len(members)} người):</b>\n"]
        for idx, m in enumerate(members, start=1):
            u_tag = f" (@{html.escape(m.username)})" if m.username else ""
            lock_tag = " 🔒" if m.official_name else ""
            lines.append(
                f"  {idx}. <b>{html.escape(m.display_name)}</b>{lock_tag}{u_tag} — ID: <code>{m.user_id}</code>"
            )
        lines.append("\n<i>Khóa tên chính thức: <code>/datten UserID Tên chính thức</code></i>")
        await update.effective_message.reply_text("\n".join(lines), parse_mode=ParseMode.HTML)

    # ==================== INLINE UI VIEWS ====================
    async def _reply_or_edit(
        self, update: Update, text: str, reply_markup: InlineKeyboardMarkup, is_callback: bool
    ) -> None:
        if is_callback and update.callback_query:
            await update.callback_query.edit_message_text(
                text, parse_mode=ParseMode.HTML, reply_markup=reply_markup
            )
        else:
            await update.effective_message.reply_text(
                text, parse_mode=ParseMode.HTML, reply_markup=reply_markup
            )

    async def _send_register_picker(self, update: Update, is_callback: bool) -> None:
        min_date = self.service.today() + timedelta(days=self.config.min_advance_days)
        days = self.service.get_upcoming_restricted_days(count=8, from_date=min_date)
        rows = []
        for st in days:
            label = f"{format_date_with_weekday(st.target_date)} • {_slot_badge(st)}"
            cb = f"view:{st.target_date.isoformat()}" if st.is_full else f"reg:{st.target_date.isoformat()}"
            rows.append([InlineKeyboardButton(label, callback_data=cb)])
        rows.append([InlineKeyboardButton("🏠 Quay lại Menu", callback_data="menu:home")])

        text = (
            "📝 <b>CHỌN NGÀY THỨ 2 / THỨ 6 / NGÀY LỄ ĐỂ ĐĂNG KÝ NGHỈ</b>\n"
            f"<i>(Tối đa {self.config.max_slots_restricted} suất/ngày • Phải đăng ký sớm từ "
            f"{self.config.min_advance_days} ngày trở lên, từ {format_date_vi(min_date)}. "
            "Hoặc gõ: <code>/dangky DD/MM/YYYY Lý do</code>)</i>"
        )
        await self._reply_or_edit(update, text, InlineKeyboardMarkup(rows), is_callback)

    async def _send_upcoming_lookup(self, update: Update, is_callback: bool) -> None:
        days = self.service.get_upcoming_restricted_days(count=8)
        lines = ["📅 <b>TRA CỨU SLOT NGHỈ (THỨ 2 • THỨ 6 • NGÀY LỄ SẮP TỚI)</b>\n"]
        rows = []
        for st in days:
            names = ", ".join(html.escape(r.full_name) for r in st.booked) if st.booked else "<i>Trống</i>"
            lines.append(
                f"• <b>{format_date_with_weekday(st.target_date)}</b> [{_slot_badge(st)}]\n"
                f"   └ {names}"
            )
            rows.append(
                [
                    InlineKeyboardButton(
                        f"Xem chi tiết {format_date_vi(st.target_date)} ({_slot_badge(st)})",
                        callback_data=f"view:{st.target_date.isoformat()}",
                    )
                ]
            )
        rows.append([InlineKeyboardButton("🏠 Quay lại Menu", callback_data="menu:home")])
        await self._reply_or_edit(update, "\n".join(lines), InlineKeyboardMarkup(rows), is_callback)

    async def _send_my_leaves(self, update: Update, is_callback: bool) -> None:
        uid, _, _ = _display_name(update)
        recs = self.service.get_user_upcoming_leaves(uid)
        if not recs:
            text = "📋 Bạn chưa có lịch đăng ký nghỉ phép nào sắp tới."
        else:
            lines = ["📋 <b>LỊCH NGHỈ PHÉP SẮP TỚI CỦA BẠN:</b>\n"]
            for rec in recs:
                r_txt = f" — <i>{html.escape(rec.reason)}</i>" if rec.reason else ""
                lines.append(f"• <b>{format_date_with_weekday(rec.leave_date)}</b>{r_txt} [#{rec.id}]")
            text = "\n".join(lines)
        kb = InlineKeyboardMarkup(
            [
                [InlineKeyboardButton("📝 Đăng ký thêm", callback_data="menu:register")],
                [InlineKeyboardButton("❌ Hủy đơn nghỉ", callback_data="menu:cancel")],
                [InlineKeyboardButton("🏠 Menu chính", callback_data="menu:home")],
            ]
        )
        await self._reply_or_edit(update, text, kb, is_callback)

    async def _send_cancel_picker(self, update: Update, is_callback: bool) -> None:
        uid, _, _ = _display_name(update)
        recs = self.service.get_user_upcoming_leaves(uid)
        rows = []
        if not recs:
            text = "📋 Bạn không có đơn nghỉ sắp tới nào để hủy."
        else:
            text = "❌ <b>CHỌN ĐƠN NGHỈ MUỐN HỦY:</b>\n<i>(Hủy xong suất nghỉ sẽ lập tức mở lại cho thành viên khác)</i>"
            for rec in recs:
                rows.append(
                    [
                        InlineKeyboardButton(
                            f"🗑️ Hủy {format_date_with_weekday(rec.leave_date)}",
                            callback_data=f"cancel:{rec.leave_date.isoformat()}",
                        )
                    ]
                )
        rows.append([InlineKeyboardButton("🏠 Menu chính", callback_data="menu:home")])
        await self._reply_or_edit(update, text, InlineKeyboardMarkup(rows), is_callback)

    async def _send_leader_report(self, update: Update, is_callback: bool) -> None:
        start = self.service.today()
        end = start + timedelta(days=30)
        recs = self.service.get_leaves_in_range(start, end)

        lines = [
            f"👑 <b>BÁO CÁO LỊCH NGHỈ TOÀN TEAM ({format_date_vi(start)} – {format_date_vi(end)})</b>\n"
        ]
        if not recs:
            lines.append("✨ Chưa có thành viên nào đăng ký nghỉ trong 30 ngày tới.")
        else:
            by_day: dict[date, list] = {}
            for r in recs:
                by_day.setdefault(r.leave_date, []).append(r)
            for d, items in sorted(by_day.items()):
                st = self.service.get_day_status(d)
                lines.append(f"\n📅 <b>{format_date_with_weekday(d)}</b> — {html.escape(st.restriction_label)} ({_slot_badge(st)})")
                for rec in items:
                    u_tag = f" (@{html.escape(rec.username)})" if rec.username else ""
                    reason = f" — <i>{html.escape(rec.reason)}</i>" if rec.reason else ""
                    lines.append(
                        f"   • <b>{html.escape(rec.full_name)}</b>{u_tag} [ID: <code>{rec.user_id}</code>]{reason} [#{rec.id}]"
                    )

        custom_holidays = self.service.list_custom_holidays(start)
        if custom_holidays:
            lines.append("\n🎉 <b>Ngày lễ tùy chỉnh đã thêm:</b>")
            for hd, hname in custom_holidays:
                lines.append(f"   • {format_date_vi(hd)}: {html.escape(hname)}")

        lines.append(
            "\n<i>Lệnh Leader: /themle DD/MM/YYYY Tên lễ • /xoale DD/MM/YYYY • /huyho MãĐơn • /danhsachnv • /datten ID Tên</i>"
        )
        kb = InlineKeyboardMarkup([[InlineKeyboardButton("🏠 Menu chính", callback_data="menu:home")]])
        await self._reply_or_edit(update, "\n".join(lines), kb, is_callback)

    # ==================== CALLBACK HANDLER ====================
    async def on_callback(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        query = update.callback_query
        if not query or not query.data:
            return
        await query.answer()
        uid, full_name, username = _display_name(update)
        data = query.data

        if data == "menu:home":
            await self._reply_or_edit(update, self._welcome_text(full_name, uid), self._main_menu_kb(uid), True)
        elif data == "menu:register":
            await self._send_register_picker(update, True)
        elif data == "menu:lookup":
            await self._send_upcoming_lookup(update, True)
        elif data == "menu:mine":
            await self._send_my_leaves(update, True)
        elif data == "menu:cancel":
            await self._send_cancel_picker(update, True)
        elif data == "menu:leader":
            if self.is_leader(uid):
                await self._send_leader_report(update, True)
            else:
                await query.answer("Chỉ dành cho Leader!", show_alert=True)
        elif data.startswith("reg:"):
            d = date.fromisoformat(data.split(":", 1)[1])
            res = self.service.register_leave(d, uid, full_name, username=username)
            kb = InlineKeyboardMarkup(
                [
                    [InlineKeyboardButton("📝 Đăng ký ngày khác", callback_data="menu:register")],
                    [InlineKeyboardButton("🏠 Menu chính", callback_data="menu:home")],
                ]
            )
            await self._reply_or_edit(update, res.message, kb, True)
        elif data.startswith("view:"):
            d = date.fromisoformat(data.split(":", 1)[1])
            st = self.service.get_day_status(d)
            rows = []
            min_date = self.service.today() + timedelta(days=self.config.min_advance_days)
            if not st.is_full and d >= min_date:
                rows.append(
                    [InlineKeyboardButton(f"✅ Đăng ký nghỉ {format_date_vi(d)}", callback_data=f"reg:{d.isoformat()}")]
                )
            rows.append([InlineKeyboardButton("⬅️ Danh sách ngày", callback_data="menu:lookup")])
            rows.append([InlineKeyboardButton("🏠 Menu chính", callback_data="menu:home")])
            await self._reply_or_edit(update, _format_day_detail(st), InlineKeyboardMarkup(rows), True)
        elif data.startswith("cancel:"):
            d = date.fromisoformat(data.split(":", 1)[1])
            res = self.service.cancel_leave_by_user(d, uid)
            kb = InlineKeyboardMarkup(
                [
                    [InlineKeyboardButton("📋 Lịch nghỉ của tôi", callback_data="menu:mine")],
                    [InlineKeyboardButton("🏠 Menu chính", callback_data="menu:home")],
                ]
            )
            await self._reply_or_edit(update, res.message, kb, True)

    def build_app(self) -> Application:
        app = Application.builder().token(self.config.bot_token).build()
        app.add_handler(CommandHandler(["start", "menu", "help"], self.cmd_start))
        app.add_handler(CommandHandler("myid", self.cmd_myid))
        app.add_handler(CommandHandler("dangky", self.cmd_register))
        app.add_handler(CommandHandler("tracuu", self.cmd_lookup))
        app.add_handler(CommandHandler("huy", self.cmd_cancel))
        app.add_handler(CommandHandler("lichcuatoi", self.cmd_my_leaves))
        app.add_handler(CommandHandler("baocao", self.cmd_leader_report))
        app.add_handler(CommandHandler("themle", self.cmd_add_holiday))
        app.add_handler(CommandHandler("xoale", self.cmd_remove_holiday))
        app.add_handler(CommandHandler("huyho", self.cmd_leader_cancel_id))
        app.add_handler(CommandHandler("datten", self.cmd_leader_set_name))
        app.add_handler(CommandHandler("danhsachnv", self.cmd_leader_members))
        app.add_handler(CallbackQueryHandler(self.on_callback))
        return app


def main() -> None:
    cfg = load_config()
    if not cfg.bot_token or cfg.bot_token == "your_telegram_bot_token_here":
        raise SystemExit(
            "Thiếu TELEGRAM_BOT_TOKEN! Hãy copy .env.example thành .env và điền token từ @BotFather."
        )
    service = LeaveService(
        db_path=cfg.db_path,
        max_slots_restricted=cfg.max_slots_restricted,
        min_advance_days=cfg.min_advance_days,
        timezone_name=cfg.timezone,
    )
    bot = LeaveTelegramBot(cfg, service)
    app = bot.build_app()
    logger.info("Bot Đăng Ký Nghỉ Phép đang khởi chạy (max_slots=%d)...", cfg.max_slots_restricted)
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
