from __future__ import annotations

import asyncio
import calendar
import html
import logging
import os
import re
import time
import traceback
from datetime import date, timedelta

from telegram import (
    BotCommand,
    BotCommandScopeAllChatAdministrators,
    BotCommandScopeAllGroupChats,
    BotCommandScopeDefault,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Update,
)
from telegram.constants import ChatType, ParseMode
from telegram.error import BadRequest
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)
from telegram.request import HTTPXRequest

from .admin_logger import AdminLogReporter, setup_persistent_logging, write_heartbeat
from .config import BotConfig, load_config
from .holidays_vn import format_date_vi, format_date_with_weekday, parse_user_date
from .leave_service import DaySlotStatus, LeaveRecord, LeaveService, format_leave_type

logger = logging.getLogger("leave_bot")


def _parse_time_hm(raw: str) -> str | None:
    """Chấp nhận định dạng HH:MM, HHhMM hoặc HHh (ví dụ: 16:30, 16h30, 16h) -> chuẩn hóa HH:MM."""
    s = (raw or "").strip().lower()
    m = re.fullmatch(r"(\d{1,2})(?::|h)(\d{2})?", s)
    if not m:
        return None
    hour = int(m.group(1))
    minute = int(m.group(2)) if m.group(2) is not None else 0
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return None
    return f"{hour:02d}:{minute:02d}"


def _display_name(update: Update) -> tuple[int, str, str]:
    user = update.effective_user
    assert user is not None
    full = " ".join(p for p in [user.first_name, user.last_name] if p).strip()
    if not full:
        full = user.username or f"User {user.id}"
    return user.id, full, user.username or ""


def _role_label(role: str) -> str:
    if role == "OWNER":
        return "👑 OWNER (Chủ Bot)"
    if role == "LEADER":
        return "⭐ LEADER (Duyệt đơn)"
    return "🛠️ MEMBER (Kỹ thuật)"


def _status_badge(status: str) -> str:
    if status == "APPROVED":
        return "✅ Đã duyệt"
    if status == "REJECTED":
        return "❌ Từ chối"
    return "⏳ Chờ duyệt"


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
    lines = [header + "👥 <b>Danh sách đang giữ suất:</b>"]
    for idx, rec in enumerate(st.booked, start=1):
        u_tag = f" (@{html.escape(rec.username)})" if rec.username else ""
        r_tag = f" — <i>{html.escape(rec.reason)}</i>" if rec.reason else ""
        lines.append(
            f"  {idx}. <b>{html.escape(rec.full_name)}</b>{u_tag} "
            f"[{format_leave_type(rec.leave_type, rec.early_time)} • {_status_badge(rec.status)}]{r_tag} [#{rec.id}]"
        )
    return "\n".join(lines)


class LeaveTelegramBot:
    def __init__(self, config: BotConfig, service: LeaveService) -> None:
        self.config = config
        self.service = service
        self.reporter = AdminLogReporter(
            log_file_path=config.log_file_path,
            heartbeat_path=config.heartbeat_path,
            admin_bot_token=config.admin_log_bot_token,
        )
        self._watchdog_task: asyncio.Task | None = None
        # Per-user calendar multi-select & text reason state:
        # uid -> {"leave_type": str, "dates": set[date], "chat_id": int, "awaiting_reason": bool, "year": int, "month": int}
        self._pending_selections: dict[int, dict] = {}

    def _admin_chat_ids(self) -> set[int]:
        return set(self.config.admin_log_chat_ids) | self.service.get_owner_ids(self.config.owner_ids)

    def _is_mirror_all_enabled(self) -> bool:
        return self.service.get_setting("mirror_admin_log", "0") == "1"

    def get_role(self, user_id: int) -> str:
        return self.service.get_effective_role(
            user_id, self.config.owner_ids, self.config.leader_ids
        )

    def is_owner(self, user_id: int) -> bool:
        return self.get_role(user_id) == "OWNER"

    def can_approve(self, user_id: int) -> bool:
        return self.get_role(user_id) in ("OWNER", "LEADER")

    def _leader_mentions_line(self) -> str:
        leaders = self.service.list_leaders(self.config.owner_ids, self.config.leader_ids)
        # Chỉ tag LEADER (không tag OWNER) để tránh spam chủ bot
        only_leaders = [x for x in leaders if x[3] == "LEADER"]
        if not only_leaders:
            return "📣 Chờ Leader @khakthcm duyệt đơn"
        tags = []
        for uid, name, uname, _ in only_leaders:
            if uname:
                tags.append(f"@{html.escape(uname)}")
            else:
                tags.append(f'<a href="tg://user?id={uid}">{html.escape(name)}</a>')
        return "📣 Chờ Leader " + ", ".join(tags) + " duyệt đơn"

    def _get_notify_group_id(self) -> int | None:
        raw = self.service.get_setting("notify_group_id", "")
        if raw and (raw.isdigit() or (raw.startswith("-") and raw[1:].isdigit())):
            return int(raw)
        if self.config.allowed_group_ids:
            return next(iter(self.config.allowed_group_ids))
        return None

    async def _publish_submission(
        self,
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
        res,
        is_callback: bool,
    ) -> None:
        """Gửi thông báo hoàn tất lên Group chung (kèm nút duyệt cho Leader) và xác nhận gọn cho người dùng."""
        chat = update.effective_chat
        uid, _, _ = _display_name(update)
        group_id = self._get_notify_group_id()
        group_msg = f"{res.message}\n\n{self._leader_mentions_line()}"

        if chat and chat.type == ChatType.PRIVATE and group_id is not None:
            try:
                await context.bot.send_message(
                    chat_id=group_id,
                    text=group_msg,
                    parse_mode=ParseMode.HTML,
                    reply_markup=self._approval_kb(res.record_id),
                )
                dm_confirm = (
                    f"{res.message}\n\n"
                    f"📨 <i>Đã gửi thông báo lên Group chung, đang chờ Leader duyệt!</i>"
                )
                await self._reply_or_edit(update, dm_confirm, self._main_menu_kb(uid), is_callback)
                return
            except Exception as exc:
                logger.warning("Không gửi được thông báo lên group %s: %s", group_id, exc)

        # Fallback: gửi ngay trong chat hiện tại (Group hoặc khi chưa có group_id)
        await self._reply_or_edit(update, group_msg, self._approval_kb(res.record_id), is_callback)
        await self.reporter.push_to_admins(
            context.bot,
            self._admin_chat_ids(),
            f"📩 <b>[LOG PHẢN HỒI ĐƠN MỚI #{res.record_id}]</b>\n{res.message}",
        )

    def _approval_kb(self, record_id: int) -> InlineKeyboardMarkup:
        return InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton(f"✅ Duyệt đơn #{record_id}", callback_data=f"approve:{record_id}"),
                    InlineKeyboardButton(f"❌ Từ chối đơn #{record_id}", callback_data=f"reject:{record_id}"),
                ],
            ]
        )

    def _main_menu_kb(self, user_id: int) -> InlineKeyboardMarkup:
        rows = [
            [
                InlineKeyboardButton("📝 Đăng ký nghỉ phép", callback_data="menu:register"),
                InlineKeyboardButton("🏃 Xin phép về sớm", callback_data="menu:early"),
            ],
            [
                InlineKeyboardButton("📅 Tra cứu slot nghỉ", callback_data="menu:lookup"),
                InlineKeyboardButton("📋 Lịch nghỉ của tôi", callback_data="menu:mine"),
            ],
            [
                InlineKeyboardButton("❌ Hủy đơn nghỉ", callback_data="menu:cancel"),
            ],
        ]
        if self.can_approve(user_id):
            rows.append(
                [
                    InlineKeyboardButton("⏳ Đơn chờ duyệt", callback_data="menu:pending"),
                    InlineKeyboardButton("👑 Báo cáo Leader", callback_data="menu:leader"),
                ]
            )
        return InlineKeyboardMarkup(rows)

    def _admin_menu_kb(self) -> InlineKeyboardMarkup:
        return InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton("📄 Tải File Log", callback_data="menu:logfile"),
                    InlineKeyboardButton("💓 Trạng thái Bot", callback_data="menu:health"),
                ],
                [
                    InlineKeyboardButton("👥 Danh sách User", callback_data="menu:members"),
                    InlineKeyboardButton("🕵️ Log tương tác", callback_data="menu:logs"),
                ],
                [InlineKeyboardButton("🏠 Menu chính", callback_data="menu:home")],
            ]
        )

    def _welcome_text(self, full_name: str, user_id: int) -> str:
        role = self.get_role(user_id)
        is_leader_or_higher = self.can_approve(user_id)

        basic_cmds = (
            "• <b>Lệnh nhanh trong Group:</b>\n"
            "  – <code>/xinoff DD/MM/YYYY [lý do]</code> : Xin nghỉ phép (check đủ điều kiện 3 ngày & slot)\n"
            "  – <code>/xinvesom DD/MM/YYYY 16h15 [lý do]</code> : Xin phép về sớm\n"
            "  – <code>/checkslotnghi [DD/MM/YYYY]</code> : Tra cứu slot nghỉ\n"
            "  – <code>/lichcuatoi</code> : Xem lịch nghỉ của tôi\n"
            "  – <code>/huy DD/MM/YYYY</code> : Hủy đơn nghỉ của tôi"
        )

        leader_block = ""
        if is_leader_or_higher:
            leader_block = (
                "\n\n👔 <b>Lệnh dành cho Leader:</b>\n"
                "  – <code>/choduyet</code> : Xem & duyệt các đơn đang chờ\n"
                "  – <code>/baocao</code> : Báo cáo tổng hợp lịch nghỉ\n"
                "  – <code>/themle DD/MM/YYYY Tên lễ</code> : Thêm ngày lễ\n"
                "  – <code>/xoale DD/MM/YYYY</code> : Xóa ngày lễ\n"
                "  – <code>/huyho ID</code> : Hủy hộ đơn nghỉ theo mã đơn\n"
                "  – <code>/datten ID Tên</code> : Cập nhật tên hiển thị thành viên\n"
                "  – <code>/dsleader</code> : Xem danh sách Leader duyệt đơn"
            )

        return (
            f"Xin chào <b>{html.escape(full_name)}</b> ({_role_label(role)})!\n\n"
            f"📌 <b>Bot Đăng Ký & Duyệt Lịch Nghỉ Phép (Chỉ hoạt động trong Group)</b>\n"
            f"• <b>Thứ 2, Thứ 6 & Ngày lễ:</b> Tối đa <b>{self.config.max_slots_restricted} suất/ngày</b>, phải đăng ký sớm tối thiểu <b>{self.config.min_advance_days} ngày</b>.\n"
            f"• <b>Các ngày còn lại (Thứ 3, 4, 5...):</b> Đăng ký bình thường, <b>không ràng buộc trước {self.config.min_advance_days} ngày</b>.\n"
            f"• <b>Quy trình:</b> Kỹ thuật đăng ký → ⏳ Chờ duyệt → Leader bấm <b>✅ Duyệt</b> hoặc <b>❌ Từ chối</b>.\n\n"
            f"{basic_cmds}"
            f"{leader_block}"
        )

    async def cmd_admin(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """Lệnh ẩn dành riêng cho Admin/Owner trong chat riêng (DM) để không lộ lệnh quản trị."""
        if not await self._guard_group(update, "/admin"):
            return
        uid, _, _ = _display_name(update)
        if not self.is_owner(uid):
            return
        if update.effective_chat and update.effective_chat.type != ChatType.PRIVATE:
            await update.effective_message.reply_text(
                "🔒 Vui lòng nhắn riêng (DM) với Bot và dùng <code>/admin</code> để xem bảng quản trị.",
                parse_mode=ParseMode.HTML,
            )
            return
        mirror_state = "ĐANG BẬT" if self._is_mirror_all_enabled() else "ĐANG TẮT"
        admin_text = (
            "👑 <b>Bảng Lệnh Quản Trị Chủ Bot (Admin/Owner — Chỉ hiển thị trong DM):</b>\n"
            "  – <code>/logfile</code> : Xuất & gửi file log hệ thống về chat Admin\n"
            "  – <code>/health</code> : Kiểm tra trạng thái sống, ping Telegram & dung lượng log\n"
            f"  – <code>/mirrorlog on|off</code> : Đẩy trực tiếp mọi thao tác về Admin (Hiện: <b>{mirror_state}</b>)\n"
            "  – <code>/setleader ID</code> (hoặc reply): Cấp quyền Leader duyệt đơn\n"
            "  – <code>/unsetleader ID</code> (hoặc reply): Hạ quyền Leader\n"
            "  – <code>/allowdm ID</code> (hoặc reply): Cho phép user chat riêng với Bot\n"
            "  – <code>/blockdm ID</code> (hoặc reply): Chặn user chat riêng với Bot\n"
            "  – <code>/dsdm</code> : Xem danh sách người được phép chat riêng\n"
            "  – <code>/dsleader</code> : Xem danh sách Leader được duyệt\n"
            "  – <code>/xemuser ID</code> (hoặc reply): Xem thông tin chi tiết user\n"
            "  – <code>/tuongtac</code> : Xem ai vừa tương tác với bot\n"
            "  – <code>/danhsachnv</code> : Danh sách tất cả user đã tương tác"
        )
        await update.effective_message.reply_text(
            admin_text,
            parse_mode=ParseMode.HTML,
            reply_markup=self._admin_menu_kb(),
        )

    # ==================== GROUP-ONLY GUARD & INTERACTION LOGGING ====================
    async def _guard_group(self, update: Update, action_label: str) -> bool:
        chat = update.effective_chat
        user = update.effective_user
        if not chat or not user:
            return False

        uid, full_name, username = _display_name(update)
        self.service.log_interaction(uid, full_name, username, chat.id, str(chat.type), action_label)
        logger.info(
            "[USER_ACTION] chat=%s(%s) user=%s(@%s, id=%s) action=%s",
            chat.id,
            chat.type,
            full_name,
            username,
            uid,
            action_label,
        )
        if self._is_mirror_all_enabled() and not self.is_owner(uid):
            bot_ref = update.get_bot()
            asyncio.create_task(
                self.reporter.push_to_admins(
                    bot_ref,
                    self._admin_chat_ids(),
                    (
                        f"📡 <b>[LOG TƯƠNG TÁC]</b> <code>{html.escape(str(chat.type))}</code>\n"
                        f"• User: <b>{html.escape(full_name)}</b> (<code>{uid}</code>)\n"
                        f"• Thao tác: <code>{html.escape(action_label)}</code>"
                    ),
                )
            )

        if chat.type == ChatType.PRIVATE:
            # Chỉ cho phép Admin (OWNER), Leader (LEADER) hoặc user được cấp /allowdm chat riêng!
            if self.service.can_use_dm(uid, self.config.owner_ids, self.config.leader_ids):
                return True
            msg = (
                "🚫 <b>Bot chỉ hoạt động trong Group chung, không hỗ trợ chat riêng!</b>\n"
                "Vui lòng vào Group và dùng lệnh <code>/xinoff</code>, <code>/xinvesom</code>, <code>/checkslotnghi</code>."
            )
            if update.callback_query:
                await update.callback_query.answer("Bot chỉ dùng trong Group chung!", show_alert=True)
            elif update.effective_message:
                await update.effective_message.reply_text(msg, parse_mode=ParseMode.HTML)
            return False

        if chat.type in (ChatType.GROUP, ChatType.SUPERGROUP):
            if self.config.allowed_group_ids and chat.id not in self.config.allowed_group_ids:
                if update.callback_query:
                    await update.callback_query.answer("Group này chưa được cấp phép dùng bot!", show_alert=True)
                elif update.effective_message:
                    await update.effective_message.reply_text(
                        f"🚫 Group này (<code>{chat.id}</code>) chưa được cấp phép sử dụng bot.",
                        parse_mode=ParseMode.HTML,
                    )
                return False
            self.service.set_setting("notify_group_id", str(chat.id))
            return True

        return True

    def _resolve_target_user_id(
        self, update: Update, args: list[str]
    ) -> tuple[int | None, str]:
        """Lấy target_user_id từ tham số đầu tiên hoặc từ tin nhắn đang Reply trong Group."""
        if args and args[0].isdigit():
            return int(args[0]), ""
        msg = update.effective_message
        if msg and msg.reply_to_message and msg.reply_to_message.from_user:
            ru = msg.reply_to_message.from_user
            rname = " ".join(p for p in [ru.first_name, ru.last_name] if p).strip() or (ru.username or f"User {ru.id}")
            self.service.sync_member(ru.id, rname, ru.username or "")
            return ru.id, rname
        return None, ""

    # ==================== TEXT MESSAGE & PRIVATE CHAT HANDLER ====================
    async def on_text_message(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        chat = update.effective_chat
        msg = update.effective_message
        if not chat or not msg or not update.effective_user:
            return
        uid, full_name, username = _display_name(update)
        state = self._pending_selections.get(uid)
        if state and state.get("awaiting_reason") and state.get("chat_id") == chat.id:
            if not await self._guard_group(update, "leave_reason_text"):
                return
            reason = (msg.text or "").strip()
            selected_dates = sorted(state.get("dates") or [])
            leave_type = state.get("leave_type", "FULL")
            self._pending_selections.pop(uid, None)
            if not selected_dates:
                return
            res = self.service.register_leave_dates(
                dates=selected_dates,
                user_id=uid,
                full_name=full_name,
                username=username,
                reason=reason,
                leave_type=leave_type,
            )
            if res.ok and res.record_id is not None:
                await self._publish_submission(update, context, res, is_callback=False)
            else:
                await msg.reply_text(
                    res.message,
                    parse_mode=ParseMode.HTML,
                    reply_markup=self._main_menu_kb(uid),
                )
            return

        if chat.type == ChatType.PRIVATE:
            if await self._guard_group(update, "private_dm"):
                await msg.reply_text(
                    self._welcome_text(full_name, uid),
                    parse_mode=ParseMode.HTML,
                    reply_markup=self._main_menu_kb(uid),
                )

    async def cmd_claim_admin(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """Cho phép Chủ Bot nhận quyền OWNER 1 lần duy nhất khi chưa cấu hình OWNER_IDS."""
        uid, full_name, username = _display_name(update)
        chat = update.effective_chat
        self.service.log_interaction(uid, full_name, username, chat.id if chat else 0, str(chat.type) if chat else "", "/claimadmin")
        res = self.service.claim_initial_owner(uid, full_name, username, self.config.owner_ids)
        await update.effective_message.reply_text(
            res.message,
            parse_mode=ParseMode.HTML,
            reply_markup=self._main_menu_kb(uid) if res.ok else None,
        )

    async def cmd_allow_dm(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await self._guard_group(update, "/allowdm"):
            return
        uid, _, _ = _display_name(update)
        if not self.is_owner(uid):
            await update.effective_message.reply_text("🔒 Chỉ <b>Admin (Owner)</b> mới có quyền cấp phép chat riêng!", parse_mode=ParseMode.HTML)
            return
        target_id, fallback_name = self._resolve_target_user_id(update, context.args or [])
        if target_id is None:
            await update.effective_message.reply_text(
                "Cú pháp: <code>/allowdm TelegramUserID</code> (hoặc Reply tin nhắn của người đó trong Group).",
                parse_mode=ParseMode.HTML,
            )
            return
        res = self.service.set_member_dm_permission(target_id, True, fallback_name=fallback_name)
        await update.effective_message.reply_text(res.message, parse_mode=ParseMode.HTML)

    async def cmd_block_dm(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await self._guard_group(update, "/blockdm"):
            return
        uid, _, _ = _display_name(update)
        if not self.is_owner(uid):
            await update.effective_message.reply_text("🔒 Chỉ <b>Admin (Owner)</b> mới có quyền chặn chat riêng!", parse_mode=ParseMode.HTML)
            return
        target_id, fallback_name = self._resolve_target_user_id(update, context.args or [])
        if target_id is None:
            await update.effective_message.reply_text(
                "Cú pháp: <code>/blockdm TelegramUserID</code> (hoặc Reply tin nhắn của người đó trong Group).",
                parse_mode=ParseMode.HTML,
            )
            return
        res = self.service.set_member_dm_permission(target_id, False, fallback_name=fallback_name)
        await update.effective_message.reply_text(res.message, parse_mode=ParseMode.HTML)

    async def cmd_list_dm(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await self._guard_group(update, "/dsdm"):
            return
        uid, _, _ = _display_name(update)
        if not self.is_owner(uid):
            await update.effective_message.reply_text("🔒 Chỉ <b>Admin (Owner)</b> mới có quyền xem danh sách chat riêng!", parse_mode=ParseMode.HTML)
            return
        allowed = self.service.list_dm_allowed_members(self.config.owner_ids)
        if not allowed:
            await update.effective_message.reply_text("📋 Chưa có user nào ngoài Admin được cấp quyền chat riêng.")
            return
        lines = ["💬 <b>DANH SÁCH ĐƯỢC PHÉP CHAT RIÊNG (DM) VỚI BOT:</b>\n"]
        for idx, m in enumerate(allowed, start=1):
            u_tag = f" (@{html.escape(m.username)})" if m.username else ""
            lines.append(
                f"  {idx}. <b>{html.escape(m.display_name)}</b>{u_tag} — {_role_label(self.get_role(m.user_id))} [ID: <code>{m.user_id}</code>]"
            )
        lines.append("\n<i>Cấp quyền: <code>/allowdm ID</code> • Thu hồi: <code>/blockdm ID</code></i>")
        await update.effective_message.reply_text("\n".join(lines), parse_mode=ParseMode.HTML)

    async def _send_dm_redirect(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE, payload: str, label: str
    ) -> None:
        bot_username = context.bot.username or ""
        if not bot_username:
            me = await context.bot.get_me()
            bot_username = me.username or ""
        url = f"https://t.me/{bot_username}?start={payload}"
        kb = InlineKeyboardMarkup([[InlineKeyboardButton(label, url=url)]])
        await update.effective_message.reply_text(
            "🔒 Để tránh làm loãng tin nhắn Group, vui lòng bấm nút bên dưới để chọn ngày/giờ riêng tư.\n"
            "<i>(Sau khi hoàn tất, Bot sẽ tự động gửi thông báo đơn lên Group này cho Leader duyệt.)</i>",
            parse_mode=ParseMode.HTML,
            reply_markup=kb,
        )

    # ==================== COMMAND HANDLERS ====================
    async def cmd_start(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await self._guard_group(update, "/start"):
            return
        chat = update.effective_chat
        uid, full_name, username = _display_name(update)
        member = self.service.sync_member(uid, full_name, username)
        if chat and chat.type in (ChatType.GROUP, ChatType.SUPERGROUP):
            await update.effective_message.reply_text(
                "📌 <b>Lệnh nhanh trong Group:</b>\n"
                "• <code>/xinoff DD/MM/YYYY [lý do]</code> — Xin nghỉ phép\n"
                "• <code>/xinvesom DD/MM/YYYY 16h15 [lý do]</code> — Xin về sớm\n"
                "• <code>/checkslotnghi [DD/MM/YYYY]</code> — Tra cứu slot nghỉ\n"
                "• <code>/lichcuatoi</code> — Xem lịch nghỉ của tôi\n"
                "• <code>/huy DD/MM/YYYY</code> — Hủy đơn nghỉ",
                parse_mode=ParseMode.HTML,
            )
            return
        payload = (context.args[0].lower() if context.args else "")
        if payload == "reg":
            await self._send_leave_type_picker(update, is_callback=False)
            return
        if payload == "early":
            await self._send_early_date_picker(update, is_callback=False)
            return
        await update.effective_message.reply_text(
            self._welcome_text(member.display_name, uid),
            parse_mode=ParseMode.HTML,
            reply_markup=self._main_menu_kb(uid),
        )

    async def cmd_myid(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        uid, full_name, username = _display_name(update)
        chat = update.effective_chat
        self.service.log_interaction(uid, full_name, username, chat.id if chat else 0, str(chat.type) if chat else "", "/myid")
        role = self.get_role(uid)
        dm_ok = self.service.can_use_dm(uid, self.config.owner_ids, self.config.leader_ids)
        await update.effective_message.reply_text(
            f"👤 <b>{html.escape(full_name)}</b>\n"
            f"🆔 Telegram User ID: <code>{uid}</code>\n"
            f"🔑 Quyền hiện tại: <b>{_role_label(role)}</b>\n"
            f"💬 Chat riêng (DM): <b>{'✅ Được phép' if dm_ok else '🚫 Chỉ trong Group'}</b>\n"
            f"🏷️ Chat ID: <code>{chat.id if chat else 0}</code>",
            parse_mode=ParseMode.HTML,
        )

    async def cmd_register(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        raw_arg = " ".join(context.args) if context.args else ""
        if not await self._guard_group(update, f"/dangky {raw_arg}".strip()):
            return
        uid, full_name, username = _display_name(update)
        if not context.args:
            if update.effective_chat and update.effective_chat.type in (ChatType.GROUP, ChatType.SUPERGROUP):
                await update.effective_message.reply_text(
                    "📝 <b>Cú pháp xin nghỉ phép trực tiếp:</b>\n"
                    "• Nghỉ 1 ngày: <code>/xinoff 25/12/2026 Việc gia đình</code>\n"
                    "• Nghỉ nửa ngày: <code>/xinoff 25/12/2026 sang Khám bệnh</code> (hoặc <code>chieu</code>)\n"
                    "• Nghỉ nhiều ngày: <code>/xinoff 25/12/2026-26/12/2026 Về quê</code>\n"
                    "<i>(Thứ 2, Thứ 6 & Ngày lễ: tối đa 2 suất/ngày, đăng ký trước ít nhất 3 ngày.)</i>",
                    parse_mode=ParseMode.HTML,
                )
                return
            await self._send_leave_type_picker(update, is_callback=False)
            return

        first_tok = context.args[0]
        # Support multi-day range syntax: /dangky 18/12/2026-20/12/2026 [lý do]
        if "-" in first_tok and len(first_tok.split("-")) == 2 and "/" in first_tok:
            p1, p2 = first_tok.split("-", 1)
            d1, d2 = parse_user_date(p1), parse_user_date(p2)
            if not d1 or not d2 or d2 < d1:
                await update.effective_message.reply_text(
                    "⚠️ Khoảng ngày không hợp lệ. Ví dụ: <code>/dangky 18/12/2026-20/12/2026 Về quê</code>",
                    parse_mode=ParseMode.HTML,
                )
                return
            num_days = (d2 - d1).days + 1
            reason = " ".join(context.args[1:])
            res = self.service.register_leave_range(d1, num_days, uid, full_name, username=username, reason=reason)
            if res.ok and res.record_id is not None:
                await self._publish_submission(update, context, res, is_callback=False)
            else:
                await update.effective_message.reply_text(
                    res.message, parse_mode=ParseMode.HTML
                )
            return

        d = parse_user_date(first_tok)
        if not d:
            await update.effective_message.reply_text(
                "⚠️ Sai định dạng ngày.\n"
                "• Nghỉ 1 ngày / nửa ngày: <code>/dangky 25/12/2026</code> hoặc <code>/dangky 25/12/2026 sang Khám bệnh</code>\n"
                "• Nghỉ nhiều ngày: <code>/dangky 25/12/2026-27/12/2026 Về quê</code>",
                parse_mode=ParseMode.HTML,
            )
            return

        # If user only typed `/dangky DD/MM/YYYY`, interactively ask Half-day / Full-day / Multi-day!
        if len(context.args) == 1:
            await self._send_duration_for_date_picker(update, d, is_callback=False)
            return

        # Optional 2nd token: sang / chieu / 1ngay / cangay
        second_low = context.args[1].lower()
        leave_type = "FULL"
        reason_start = 1
        if second_low in ("sang", "sáng", "am", "nuangaysang"):
            leave_type = "HALF_AM"
            reason_start = 2
        elif second_low in ("chieu", "chiều", "pm", "nuangaychieu"):
            leave_type = "HALF_PM"
            reason_start = 2
        elif second_low in ("1ngay", "cangay", "full"):
            leave_type = "FULL"
            reason_start = 2

        reason = " ".join(context.args[reason_start:])
        res = self.service.register_leave(
            d, uid, full_name, username=username, reason=reason, leave_type=leave_type
        )
        if res.ok and res.record_id is not None:
            await self._publish_submission(update, context, res, is_callback=False)
        else:
            await update.effective_message.reply_text(
                res.message,
                parse_mode=ParseMode.HTML,
            )

    async def cmd_early_leave(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """Đăng ký xin phép về sớm: /vesom [DD/MM/YYYY] HH:MM [lý do] hoặc mở menu chọn nhanh."""
        raw_arg = " ".join(context.args) if context.args else ""
        if not await self._guard_group(update, f"/vesom {raw_arg}".strip()):
            return
        uid, full_name, username = _display_name(update)
        if not context.args:
            if update.effective_chat and update.effective_chat.type in (ChatType.GROUP, ChatType.SUPERGROUP):
                await update.effective_message.reply_text(
                    "🏃 <b>Cú pháp xin phép về sớm trực tiếp:</b>\n"
                    "• Ngày cụ thể: <code>/xinvesom 16/12/2026 16h15 Việc gia đình</code>\n"
                    "• Hôm nay: <code>/xinvesom 16h15 Đón con</code>",
                    parse_mode=ParseMode.HTML,
                )
                return
            await self._send_early_date_picker(update, is_callback=False)
            return

        args = list(context.args)
        first_date = parse_user_date(args[0])
        if first_date is not None:
            target_date = first_date
            if len(args) < 2:
                await self._send_early_time_picker(update, target_date, is_callback=False)
                return
            early_time = _parse_time_hm(args[1])
            reason = " ".join(args[2:])
        else:
            target_date = self.service.today()
            early_time = _parse_time_hm(args[0])
            reason = " ".join(args[1:])

        if not early_time:
            await update.effective_message.reply_text(
                "⚠️ Sai định dạng giờ về sớm.\n"
                "• Hôm nay: <code>/vesom 16:30 Đón con</code> hoặc <code>/vesom 16h30 Khám bệnh</code>\n"
                "• Ngày cụ thể: <code>/vesom 20/12/2026 16:00 Việc gia đình</code>",
                parse_mode=ParseMode.HTML,
            )
            return

        res = self.service.register_early_leave(
            d=target_date,
            early_time=early_time,
            user_id=uid,
            full_name=full_name,
            username=username,
            reason=reason,
        )
        if res.ok and res.record_id is not None:
            await self._publish_submission(update, context, res, is_callback=False)
        else:
            await update.effective_message.reply_text(
                res.message,
                parse_mode=ParseMode.HTML,
                reply_markup=None if self._is_group_chat(update) else self._main_menu_kb(uid),
            )

    async def cmd_lookup(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        raw_arg = " ".join(context.args) if context.args else ""
        if not await self._guard_group(update, f"/tracuu {raw_arg}".strip()):
            return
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
        today = self.service.today()
        min_date = today + timedelta(days=self.config.min_advance_days)
        can_register = not st.is_full and (d >= min_date if st.is_restricted else d >= today)
        if can_register:
            kb_rows.append(
                [InlineKeyboardButton(f"✅ Đăng ký nghỉ {format_date_vi(d)}", callback_data=f"askdur:{d.isoformat()}")]
            )
        if not self._is_group_chat(update):
            kb_rows.append([InlineKeyboardButton("🏠 Menu chính", callback_data="menu:home")])
        await update.effective_message.reply_text(
            _format_day_detail(st),
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup(kb_rows) if kb_rows else None,
        )

    async def cmd_cancel(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        raw_arg = " ".join(context.args) if context.args else ""
        if not await self._guard_group(update, f"/huy {raw_arg}".strip()):
            return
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
            res.message,
            parse_mode=ParseMode.HTML,
            reply_markup=None if self._is_group_chat(update) else self._main_menu_kb(uid),
        )

    async def cmd_my_leaves(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await self._guard_group(update, "/lichcuatoi"):
            return
        await self._send_my_leaves(update, is_callback=False)

    async def cmd_list_leaders(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await self._guard_group(update, "/dsleader"):
            return
        leaders = self.service.list_leaders(self.config.owner_ids, self.config.leader_ids)
        if not leaders:
            await update.effective_message.reply_text(
                "📋 Chưa có Owner/Leader nào được cấu hình. Hãy thêm `OWNER_IDS` trên server rồi dùng `/setleader`."
            )
            return
        lines = ["👑 <b>DANH SÁCH OWNER & LEADER CÓ QUYỀN DUYỆT ĐƠN:</b>\n"]
        for idx, (uid, name, uname, role) in enumerate(leaders, start=1):
            u_tag = f" (@{html.escape(uname)})" if uname else ""
            lines.append(f"  {idx}. <b>{html.escape(name)}</b>{u_tag} — {_role_label(role)} [ID: <code>{uid}</code>]")
        await update.effective_message.reply_text("\n".join(lines), parse_mode=ParseMode.HTML)

    # ==================== OWNER / LEADER COMMANDS ====================
    async def cmd_set_leader(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await self._guard_group(update, "/setleader"):
            return
        uid, _, _ = _display_name(update)
        if not self.is_owner(uid):
            await update.effective_message.reply_text("🔒 Chỉ <b>Owner (Chủ Bot)</b> mới có quyền phân quyền Leader!", parse_mode=ParseMode.HTML)
            return
        target_id, fallback_name = self._resolve_target_user_id(update, context.args or [])
        if target_id is None:
            await update.effective_message.reply_text(
                "Cú pháp: <code>/setleader TelegramUserID</code>\nHoặc <b>Reply</b> tin nhắn của người cần cấp quyền trong Group rồi gõ <code>/setleader</code>.",
                parse_mode=ParseMode.HTML,
            )
            return
        res = self.service.set_member_role(target_id, "LEADER", fallback_name=fallback_name)
        await update.effective_message.reply_text(res.message, parse_mode=ParseMode.HTML)

    async def cmd_unset_leader(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await self._guard_group(update, "/unsetleader"):
            return
        uid, _, _ = _display_name(update)
        if not self.is_owner(uid):
            await update.effective_message.reply_text("🔒 Chỉ <b>Owner (Chủ Bot)</b> mới có quyền thu hồi Leader!", parse_mode=ParseMode.HTML)
            return
        target_id, fallback_name = self._resolve_target_user_id(update, context.args or [])
        if target_id is None:
            await update.effective_message.reply_text(
                "Cú pháp: <code>/unsetleader TelegramUserID</code> (hoặc Reply tin nhắn của người đó).",
                parse_mode=ParseMode.HTML,
            )
            return
        res = self.service.set_member_role(target_id, "MEMBER", fallback_name=fallback_name)
        await update.effective_message.reply_text(res.message, parse_mode=ParseMode.HTML)

    async def cmd_view_user(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await self._guard_group(update, "/xemuser"):
            return
        uid, _, _ = _display_name(update)
        if not self.can_approve(uid):
            await update.effective_message.reply_text("🔒 Chỉ Owner hoặc Leader mới có quyền xem hồ sơ user.")
            return
        target_id, _ = self._resolve_target_user_id(update, context.args or [])
        if target_id is None:
            await update.effective_message.reply_text(
                "Cú pháp: <code>/xemuser TelegramUserID</code> (hoặc Reply tin nhắn của thành viên trong Group).",
                parse_mode=ParseMode.HTML,
            )
            return
        detail = self.service.get_member_detail(target_id)
        if not detail:
            await update.effective_message.reply_text(
                f"⚠️ Chưa có dữ liệu tương tác của ID <code>{target_id}</code>.", parse_mode=ParseMode.HTML
            )
            return
        p = detail.profile
        eff_role = self.get_role(p.user_id)
        u_tag = f"@{html.escape(p.username)}" if p.username else "(Chưa đặt username)"
        official_line = f"\n🔒 Tên chính thức: <b>{html.escape(p.official_name)}</b>" if p.official_name else ""
        text = (
            f"👤 <b>HỒ SƠ NGƯỜI DÙNG</b>\n"
            f"• ID: <code>{p.user_id}</code>\n"
            f"• Username: {u_tag}\n"
            f"• Tên Telegram: <b>{html.escape(p.telegram_name)}</b>{official_line}\n"
            f"• Quyền hạn: <b>{_role_label(eff_role)}</b>\n"
            f"• Chat riêng (DM): <b>{'💬 Được phép' if (p.allow_dm or eff_role == 'OWNER') else '🚫 Chặn (Chỉ Group)'}</b>\n"
            f"• Tổng lượt tương tác Bot: <b>{p.interaction_count}</b>\n"
            f"• Tương tác đầu: <code>{p.first_seen}</code>\n"
            f"• Tương tác gần nhất: <code>{p.last_seen}</code>\n"
            f"• Lịch sử đơn nghỉ: <b>{detail.total_requests}</b> đơn "
            f"(⏳ {detail.pending_count} chờ • ✅ {detail.approved_count} duyệt • ❌ {detail.rejected_count} từ chối)"
        )
        await update.effective_message.reply_text(text, parse_mode=ParseMode.HTML)

    async def cmd_logfile(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """Xuất và gửi trực tiếp file log xoay vòng về chat của Admin (Owner)."""
        if not await self._guard_group(update, "/logfile"):
            return
        uid, _, _ = _display_name(update)
        if not self.is_owner(uid):
            return
        await self._send_logfile_to_admin(update, context, is_callback=False)

    async def _send_logfile_to_admin(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE, is_callback: bool
    ) -> None:
        summary_html = self.reporter.format_tail_html(lines=25)
        await self._reply_or_edit(update, summary_html, self._admin_menu_kb(), is_callback)
        log_path = self.reporter.log_file_path
        chat = update.effective_chat
        if chat and log_path and os.path.exists(log_path) and os.path.getsize(log_path) > 0:
            with open(log_path, "rb") as f:
                await context.bot.send_document(
                    chat_id=chat.id,
                    document=f,
                    filename=os.path.basename(log_path) or "leave_bot.log",
                    caption=f"📄 File log đầy đủ ({self.reporter.log_file_size_kb()} KB)",
                )

    async def cmd_health(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """Kiểm tra trạng thái hoạt động, ping Telegram API và dung lượng DB/Log."""
        if not await self._guard_group(update, "/health"):
            return
        uid, _, _ = _display_name(update)
        if not self.can_approve(uid):
            return
        await self._send_health_status(update, context, is_callback=False)

    async def _send_health_status(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE, is_callback: bool
    ) -> None:
        t0 = time.perf_counter()
        me = await context.bot.get_me()
        ping_ms = (time.perf_counter() - t0) * 1000.0
        hb_age = max(0.0, time.time() - self.reporter.last_ok_poll_at)
        members_cnt = len(self.service.list_members())
        pending_cnt = len(self.service.get_pending_leaves())
        mirror_txt = "BẬT" if self._is_mirror_all_enabled() else "TẮT"
        privacy_line = (
            "🟢 Đã tắt Privacy (Nhận mọi lệnh ngắn)"
            if me.can_read_all_group_messages
            else "⚠️ Đang BẬT Privacy (Cần cấp quyền Admin cho bot trong Group có nhiều bot)"
        )
        group_diag = "Chưa ghi nhận Group ID"
        gid = self._get_notify_group_id()
        if gid is not None:
            try:
                chat_obj = await context.bot.get_chat(gid)
                cm = await context.bot.get_chat_member(gid, me.id)
                group_diag = f"{html.escape(chat_obj.title or str(gid))} (<code>{gid}</code>) — Quyền bot: <b>{html.escape(cm.status)}</b>"
            except Exception as exc:
                group_diag = f"<code>{gid}</code> — ⚠️ Không truy cập được ({html.escape(str(exc)[:80])})"

        text = (
            f"💓 <b>TRẠNG THÁI VẬN HÀNH BOT (@{html.escape(me.username or 'bot')})</b>\n"
            f"• Kết nối Telegram API: <b>🟢 Online ({ping_ms:.0f} ms)</b>\n"
            f"• Uptime tiến trình: <b>{self.reporter.uptime_str()}</b>\n"
            f"• Watchdog heartbeat gần nhất: <b>{hb_age:.0f}s trước</b>\n"
            f"• Chế độ Privacy (@BotFather): <b>{privacy_line}</b>\n"
            f"• Trạng thái trong Group: {group_diag}\n"
            f"• Nhân sự đã ghi nhận: <b>{members_cnt} người</b> • Đơn chờ duyệt: <b>{pending_cnt}</b>\n"
            f"• File log: <code>{html.escape(self.reporter.log_file_path)}</code> (<b>{self.reporter.log_file_size_kb()} KB</b>)\n"
            f"• Chế độ đẩy live toàn bộ thao tác (<code>/mirrorlog</code>): <b>{mirror_txt}</b>"
        )
        uid, _, _ = _display_name(update)
        kb = self._admin_menu_kb() if self.is_owner(uid) else None
        await self._reply_or_edit(update, text, kb, is_callback)

    async def cmd_mirror_log(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await self._guard_group(update, "/mirrorlog"):
            return
        uid, _, _ = _display_name(update)
        if not self.is_owner(uid):
            return
        arg = (context.args[0].lower() if context.args else "").strip()
        if arg in ("on", "1", "bat", "true"):
            self.service.set_setting("mirror_admin_log", "1")
            state_msg = "🟢 <b>ĐÃ BẬT</b> đẩy trực tiếp mọi thao tác người dùng về chat Admin."
        elif arg in ("off", "0", "tat", "false"):
            self.service.set_setting("mirror_admin_log", "0")
            state_msg = "⚪ <b>ĐÃ TẮT</b> đẩy thao tác thường (vẫn tự động gửi đơn mới, duyệt đơn, khởi động và cảnh báo lỗi + file log)."
        else:
            cur = "ĐANG BẬT" if self._is_mirror_all_enabled() else "ĐANG TẮT"
            state_msg = f"ℹ️ Chế độ mirror log hiện tại: <b>{cur}</b>.\nDùng <code>/mirrorlog on</code> hoặc <code>/mirrorlog off</code>."
        await update.effective_message.reply_text(state_msg, parse_mode=ParseMode.HTML)

    async def cmd_interactions(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await self._guard_group(update, "/tuongtac"):
            return
        uid, _, _ = _display_name(update)
        if not self.is_owner(uid):
            await update.effective_message.reply_text("🔒 Chỉ <b>Owner (Chủ Bot)</b> mới có quyền xem nhật ký tương tác!", parse_mode=ParseMode.HTML)
            return
        await self._send_interaction_logs(update, is_callback=False)

    async def cmd_pending(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await self._guard_group(update, "/choduyet"):
            return
        uid, _, _ = _display_name(update)
        if not self.can_approve(uid):
            await update.effective_message.reply_text("🔒 Chỉ Owner hoặc Leader mới có quyền duyệt đơn.")
            return
        await self._send_pending_list(update, is_callback=False)

    async def cmd_leader_report(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await self._guard_group(update, "/baocao"):
            return
        uid, _, _ = _display_name(update)
        if not self.can_approve(uid):
            await update.effective_message.reply_text("🔒 Lệnh này chỉ dành cho Owner / Leader.")
            return
        await self._send_leader_report(update, is_callback=False)

    async def cmd_add_holiday(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await self._guard_group(update, "/themle"):
            return
        uid, _, _ = _display_name(update)
        if not self.can_approve(uid):
            await update.effective_message.reply_text("🔒 Chỉ Owner / Leader mới có quyền thêm ngày lễ.")
            return
        if not context.args:
            await update.effective_message.reply_text(
                "Cú pháp: <code>/themle DD/MM/YYYY Tên ngày lễ</code>", parse_mode=ParseMode.HTML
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
        if not await self._guard_group(update, "/xoale"):
            return
        uid, _, _ = _display_name(update)
        if not self.can_approve(uid):
            await update.effective_message.reply_text("🔒 Chỉ Owner / Leader mới có quyền xóa ngày lễ.")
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
        if not await self._guard_group(update, "/huyho"):
            return
        uid, _, _ = _display_name(update)
        if not self.can_approve(uid):
            await update.effective_message.reply_text("🔒 Chỉ Owner / Leader mới có quyền hủy hộ đơn.")
            return
        if not context.args or not context.args[0].isdigit():
            await update.effective_message.reply_text("Cú pháp: <code>/huyho MãĐơn</code>", parse_mode=ParseMode.HTML)
            return
        res = self.service.cancel_leave_by_id(int(context.args[0]))
        await update.effective_message.reply_text(res.message, parse_mode=ParseMode.HTML)

    async def cmd_leader_set_name(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await self._guard_group(update, "/datten"):
            return
        uid, _, _ = _display_name(update)
        if not self.can_approve(uid):
            await update.effective_message.reply_text("🔒 Chỉ Owner / Leader mới có quyền đặt tên chính thức theo ID.")
            return
        if len(context.args or []) < 2 or not context.args[0].isdigit():
            await update.effective_message.reply_text(
                "Cú pháp: <code>/datten TelegramUserID Tên chính thức</code>", parse_mode=ParseMode.HTML
            )
            return
        res = self.service.set_member_official_name(int(context.args[0]), " ".join(context.args[1:]))
        await update.effective_message.reply_text(res.message, parse_mode=ParseMode.HTML)

    async def cmd_leader_members(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await self._guard_group(update, "/danhsachnv"):
            return
        uid, _, _ = _display_name(update)
        if not self.can_approve(uid):
            await update.effective_message.reply_text("🔒 Chỉ Owner / Leader mới có quyền xem danh sách nhân sự.")
            return
        await self._send_members_list(update, is_callback=False)

    # ==================== INLINE UI VIEWS ====================
    def _is_group_chat(self, update: Update) -> bool:
        chat = update.effective_chat
        return bool(chat and chat.type in (ChatType.GROUP, ChatType.SUPERGROUP))

    def _filter_group_kb(
        self, update: Update, reply_markup: InlineKeyboardMarkup | None
    ) -> InlineKeyboardMarkup | None:
        """Trong Group: tự động ẩn nút 'Menu chính' để giữ Group gọn gàng, dùng /lenh trực tiếp."""
        if not reply_markup or not self._is_group_chat(update):
            return reply_markup
        filtered_rows = []
        for row in reply_markup.inline_keyboard:
            kept = [btn for btn in row if btn.callback_data != "menu:home"]
            if kept:
                filtered_rows.append(kept)
        return InlineKeyboardMarkup(filtered_rows) if filtered_rows else None

    async def _reply_or_edit(
        self, update: Update, text: str, reply_markup: InlineKeyboardMarkup | None, is_callback: bool
    ) -> None:
        kb = self._filter_group_kb(update, reply_markup)
        chat = update.effective_chat
        uid, full_name, _ = _display_name(update) if update.effective_user else (0, "unknown", "")
        action_src = update.callback_query.data if (is_callback and update.callback_query) else (update.effective_message.text if update.effective_message else "")
        self.reporter.record_bot_reply(
            chat.id if chat else 0,
            str(chat.type) if chat else "",
            uid,
            full_name,
            action_src or "reply",
            text,
        )
        if is_callback and update.callback_query:
            try:
                await update.callback_query.edit_message_text(
                    text, parse_mode=ParseMode.HTML, reply_markup=kb
                )
            except BadRequest as exc:
                if "Message is not modified" not in str(exc):
                    raise
        elif update.effective_message:
            await update.effective_message.reply_text(
                text, parse_mode=ParseMode.HTML, reply_markup=kb
            )

    async def _send_leave_type_picker(self, update: Update, is_callback: bool) -> None:
        text = (
            "📝 <b>BƯỚC 1/3 — BẠN MUỐN ĐĂNG KÝ NGHỈ BAO LÂU?</b>\n"
            f"<i>(Thứ 2, Thứ 6 & Ngày lễ: tối đa {self.config.max_slots_restricted} suất/ngày, đăng ký trước {self.config.min_advance_days} ngày • "
            f"Thứ 3, 4, 5 & ngày thường: không ràng buộc 3 ngày)</i>"
        )
        kb = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton("🌅 Nửa ngày (Sáng)", callback_data="regtype:HALF_AM:1"),
                    InlineKeyboardButton("🌇 Nửa ngày (Chiều)", callback_data="regtype:HALF_PM:1"),
                ],
                [InlineKeyboardButton("📅 Chọn ngày trên lịch", callback_data="regtype:FULL:1")],
            ]
        )
        await self._reply_or_edit(update, text, kb, is_callback)

    async def _send_multi_days_picker(self, update: Update, is_callback: bool) -> None:
        text = (
            "📆 <b>CHỌN SỐ NGÀY NGHỈ LIÊN TIẾP:</b>\n"
            "<i>(Hoặc gõ trực tiếp: <code>/dangky DD/MM/YYYY-DD/MM/YYYY Lý do</code>)</i>"
        )
        kb = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton("2 ngày", callback_data="regtype:FULL:2"),
                    InlineKeyboardButton("3 ngày", callback_data="regtype:FULL:3"),
                    InlineKeyboardButton("4 ngày", callback_data="regtype:FULL:4"),
                    InlineKeyboardButton("5 ngày", callback_data="regtype:FULL:5"),
                ],
                [InlineKeyboardButton("⬅️ Chọn lại hình thức", callback_data="menu:register")],
            ]
        )
        await self._reply_or_edit(update, text, kb, is_callback)

    async def _send_duration_for_date_picker(
        self, update: Update, target_date: date, is_callback: bool
    ) -> None:
        iso = target_date.isoformat()
        text = (
            f"📝 <b>BẠN MUỐN NGHỈ NGÀY {format_date_with_weekday(target_date)} THEO HÌNH THỨC NÀO?</b>"
        )
        kb = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton("🌅 Nửa ngày (Sáng)", callback_data=f"pickdate:HALF_AM:1:{iso}"),
                    InlineKeyboardButton("🌇 Nửa ngày (Chiều)", callback_data=f"pickdate:HALF_PM:1:{iso}"),
                ],
                [InlineKeyboardButton("📅 Nghỉ 1 ngày (Cả ngày)", callback_data=f"pickdate:FULL:1:{iso}")],
                [
                    InlineKeyboardButton("📆 2 ngày từ ngày này", callback_data=f"pickdate:FULL:2:{iso}"),
                    InlineKeyboardButton("📆 3 ngày từ ngày này", callback_data=f"pickdate:FULL:3:{iso}"),
                ],
                [InlineKeyboardButton("🏠 Menu chính", callback_data="menu:home")],
            ]
        )
        await self._reply_or_edit(update, text, kb, is_callback)

    async def _send_date_picker(
        self,
        update: Update,
        leave_type: str,
        num_days: int,
        is_callback: bool,
        year: int | None = None,
        month: int | None = None,
    ) -> None:
        uid, _, _ = _display_name(update)
        chat_id = update.effective_chat.id if update.effective_chat else 0
        today = self.service.today()
        state = self._pending_selections.get(uid)
        if not state or state.get("leave_type") != leave_type:
            state = {
                "leave_type": leave_type,
                "dates": set(),
                "chat_id": chat_id,
                "awaiting_reason": False,
                "year": today.year,
                "month": today.month,
            }
            self._pending_selections[uid] = state
        else:
            state["awaiting_reason"] = False
            state["chat_id"] = chat_id

        y = year or state.get("year") or today.year
        m = month or state.get("month") or today.month
        state["year"] = y
        state["month"] = m
        selected_dates: set[date] = state["dates"]

        prev_y, prev_m = (y - 1, 12) if m == 1 else (y, m - 1)
        next_y, next_m = (y + 1, 1) if m == 12 else (y, m + 1)

        rows: list[list[InlineKeyboardButton]] = [
            [
                InlineKeyboardButton("◀️", callback_data=f"cal:{prev_y}:{prev_m}"),
                InlineKeyboardButton(f"📅 Tháng {m:02d}/{y}", callback_data="noop"),
                InlineKeyboardButton("▶️", callback_data=f"cal:{next_y}:{next_m}"),
            ],
            [
                InlineKeyboardButton(wd, callback_data="noop")
                for wd in ("T2", "T3", "T4", "T5", "T6", "T7", "CN")
            ],
        ]

        for week in calendar.monthcalendar(y, m):
            week_row: list[InlineKeyboardButton] = []
            for day in week:
                if day == 0:
                    week_row.append(InlineKeyboardButton(" ", callback_data="noop"))
                    continue
                d = date(y, m, day)
                if d < today:
                    week_row.append(InlineKeyboardButton("·", callback_data="noop"))
                    continue
                st = self.service.get_day_status(d)
                days_ahead = (d - today).days
                if d in selected_dates:
                    btn_label = f"✅{day}"
                elif st.is_full:
                    btn_label = f"{day}🔴"
                elif st.is_restricted and days_ahead < self.config.min_advance_days:
                    btn_label = f"{day}⏳"
                else:
                    btn_label = str(day)
                week_row.append(
                    InlineKeyboardButton(btn_label, callback_data=f"caltoggle:{d.isoformat()}")
                )
            rows.append(week_row)

        if selected_dates:
            rows.append(
                [
                    InlineKeyboardButton(
                        f"✅ Xác nhận ({len(selected_dates)} ngày)",
                        callback_data="calconfirm",
                    )
                ]
            )
        rows.append([InlineKeyboardButton("⬅️ Chọn lại hình thức", callback_data="menu:register")])

        kind_txt = format_leave_type(leave_type) if leave_type != "FULL" else "Chọn ngày trên lịch"
        sel_line = ""
        if selected_dates:
            sel_str = ", ".join(format_date_vi(d) for d in sorted(selected_dates))
            sel_line = f"\n✅ <b>Đang chọn ({len(selected_dates)} ngày):</b> {sel_str}"
        text = (
            f"📅 <b>BƯỚC 2/3 — CHỌN NGÀY TRÊN LỊCH ({kind_txt})</b>{sel_line}\n"
            f"<i>• Bấm vào từng ngày để tick chọn ✅ (có thể chọn 1 ngày, nhiều ngày liên tiếp hoặc các ngày khác tuần), bấm lại để bỏ chọn.\n"
            f"• Thứ 2, Thứ 6 & Ngày lễ: cần đăng ký trước {self.config.min_advance_days} ngày (⏳ = chưa đủ 3 ngày, 🔴 = đủ suất).</i>"
        )
        await self._reply_or_edit(update, text, InlineKeyboardMarkup(rows), is_callback)

    async def _send_reason_input_prompt(self, update: Update, is_callback: bool) -> None:
        uid, _, _ = _display_name(update)
        state = self._pending_selections.get(uid)
        if not state or not state.get("dates"):
            await self._send_leave_type_picker(update, is_callback)
            return
        state["awaiting_reason"] = True
        selected_dates = sorted(state["dates"])
        leave_type = state.get("leave_type", "FULL")
        if len(selected_dates) == 1:
            summary = f"{format_date_with_weekday(selected_dates[0])} — {format_leave_type(leave_type)}"
        else:
            summary = f"{len(selected_dates)} ngày: " + ", ".join(format_date_vi(d) for d in selected_dates)
        text = (
            f"📝 <b>BƯỚC 3/3 — CHỌN HOẶC NHẬP LÝ DO NGHỈ PHÉP</b>\n"
            f"📌 Ngày đã chọn: <b>{summary}</b>\n\n"
            f"👉 Bấm chọn nhanh lý do bên dưới, hoặc <b>BẤM TRẢ LỜI (Reply) tin nhắn này</b> để gõ lý do tùy ý:"
        )
        kb = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton("🏠 Việc gia đình", callback_data="calsubmit_reason:r1"),
                    InlineKeyboardButton("🏥 Khám bệnh / Sức khỏe", callback_data="calsubmit_reason:r2"),
                ],
                [
                    InlineKeyboardButton("✈️ Về quê / Phép năm", callback_data="calsubmit_reason:r3"),
                    InlineKeyboardButton("📌 Việc cá nhân", callback_data="calsubmit_reason:r4"),
                ],
                [InlineKeyboardButton("✅ Gửi ngay (Không ghi lý do)", callback_data="calsubmit_noreason")],
                [InlineKeyboardButton("⬅️ Quay lại chọn ngày", callback_data="calback")],
            ]
        )
        await self._reply_or_edit(update, text, kb, is_callback)

    async def _send_reason_picker(
        self, update: Update, leave_type: str, num_days: int, target_date: date, is_callback: bool
    ) -> None:
        iso = target_date.isoformat()
        kind_txt = f"Nghỉ {num_days} ngày (từ {format_date_vi(target_date)})" if num_days > 1 else f"{format_date_with_weekday(target_date)} — {format_leave_type(leave_type)}"
        text = (
            f"📝 <b>BƯỚC 3/3 — CHỌN LÝ DO NGHỈ PHÉP</b>\n"
            f"📌 Thông tin đã chọn: <b>{kind_txt}</b>\n\n"
            f"<i>Chọn nhanh lý do bên dưới để gửi đơn cho Leader duyệt ngay:</i>"
        )
        kb = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton("🏠 Việc gia đình", callback_data=f"submit:{leave_type}:{num_days}:{iso}:r1"),
                    InlineKeyboardButton("🏥 Khám bệnh / Sức khỏe", callback_data=f"submit:{leave_type}:{num_days}:{iso}:r2"),
                ],
                [
                    InlineKeyboardButton("✈️ Về quê / Phép năm", callback_data=f"submit:{leave_type}:{num_days}:{iso}:r3"),
                    InlineKeyboardButton("📌 Việc cá nhân", callback_data=f"submit:{leave_type}:{num_days}:{iso}:r4"),
                ],
                [InlineKeyboardButton("✅ Gửi ngay (Không ghi lý do)", callback_data=f"submit:{leave_type}:{num_days}:{iso}:r0")],
                [InlineKeyboardButton("⬅️ Chọn lại ngày", callback_data=f"regtype:{leave_type}:{num_days}")],
            ]
        )
        await self._reply_or_edit(update, text, kb, is_callback)

    async def _send_early_date_picker(self, update: Update, is_callback: bool) -> None:
        today = self.service.today()
        d0 = today
        d1 = today + timedelta(days=1)
        d2 = today + timedelta(days=2)
        text = (
            "🏃 <b>XIN PHÉP VỀ SỚM — BƯỚC 1/3: CHỌN NGÀY</b>\n"
            "<i>(Không yêu cầu đăng ký trước 3 ngày và không chiếm suất nghỉ phép. "
            "Hoặc gõ nhanh: <code>/vesom 16:30 Lý do</code>)</i>"
        )
        kb = InlineKeyboardMarkup(
            [
                [InlineKeyboardButton(f"📅 Hôm nay ({format_date_with_weekday(d0)})", callback_data=f"earlydate:{d0.isoformat()}")],
                [InlineKeyboardButton(f"📅 Ngày mai ({format_date_with_weekday(d1)})", callback_data=f"earlydate:{d1.isoformat()}")],
                [InlineKeyboardButton(f"📅 Ngày kia ({format_date_with_weekday(d2)})", callback_data=f"earlydate:{d2.isoformat()}")],
                [InlineKeyboardButton("🏠 Quay lại Menu", callback_data="menu:home")],
            ]
        )
        await self._reply_or_edit(update, text, kb, is_callback)

    async def _send_early_time_picker(
        self, update: Update, target_date: date, is_callback: bool
    ) -> None:
        iso = target_date.isoformat()
        text = (
            f"🏃 <b>XIN PHÉP VỀ SỚM — BƯỚC 2/3: CHỌN GIỜ VỀ</b>\n"
            f"📅 Ngày: <b>{format_date_with_weekday(target_date)}</b>\n"
            f"<i>(Hoặc gõ giờ bất kỳ: <code>/vesom {format_date_vi(target_date)} 15:45 Lý do</code>)</i>"
        )
        kb = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton("🕓 16:00", callback_data=f"earlytime:{iso}:1600"),
                    InlineKeyboardButton("🕓 16:15", callback_data=f"earlytime:{iso}:1615"),
                    InlineKeyboardButton("🕟 16:30", callback_data=f"earlytime:{iso}:1630"),
                ],
                [
                    InlineKeyboardButton("🕟 16:45", callback_data=f"earlytime:{iso}:1645"),
                    InlineKeyboardButton("🕔 17:00", callback_data=f"earlytime:{iso}:1700"),
                    InlineKeyboardButton("🕔 17:15", callback_data=f"earlytime:{iso}:1715"),
                ],
                [
                    InlineKeyboardButton("🕠 17:30", callback_data=f"earlytime:{iso}:1730"),
                ],
                [InlineKeyboardButton("⬅️ Chọn lại ngày", callback_data="menu:early")],
            ]
        )
        await self._reply_or_edit(update, text, kb, is_callback)

    async def _send_early_reason_picker(
        self, update: Update, target_date: date, hhmm_code: str, is_callback: bool
    ) -> None:
        iso = target_date.isoformat()
        hhmm_display = f"{hhmm_code[:2]}:{hhmm_code[2:]}"
        text = (
            f"🏃 <b>XIN PHÉP VỀ SỚM — BƯỚC 3/3: CHỌN LÝ DO</b>\n"
            f"📅 Ngày: <b>{format_date_with_weekday(target_date)}</b> • Giờ về: <b>{hhmm_display}</b>\n\n"
            f"<i>Chọn nhanh lý do bên dưới để gửi đơn cho Leader duyệt ngay:</i>"
        )
        kb = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton("🏠 Việc gia đình", callback_data=f"earlysubmit:{iso}:{hhmm_code}:r1"),
                    InlineKeyboardButton("🏥 Khám bệnh / Sức khỏe", callback_data=f"earlysubmit:{iso}:{hhmm_code}:r2"),
                ],
                [
                    InlineKeyboardButton("👶 Đón con / Việc nhà", callback_data=f"earlysubmit:{iso}:{hhmm_code}:r3"),
                    InlineKeyboardButton("📌 Việc cá nhân", callback_data=f"earlysubmit:{iso}:{hhmm_code}:r4"),
                ],
                [InlineKeyboardButton("✅ Gửi ngay (Không ghi lý do)", callback_data=f"earlysubmit:{iso}:{hhmm_code}:r0")],
                [InlineKeyboardButton("⬅️ Chọn lại giờ", callback_data=f"earlydate:{iso}")],
            ]
        )
        await self._reply_or_edit(update, text, kb, is_callback)

    async def _send_upcoming_lookup(self, update: Update, is_callback: bool) -> None:
        days = self.service.get_upcoming_restricted_days(count=8)
        lines = ["📅 <b>TRA CỨU SLOT NGHỈ (THỨ 2 • THỨ 6 • NGÀY LỄ SẮP TỚI)</b>\n"]
        rows = []
        for st in days:
            names = (
                ", ".join(f"{html.escape(r.full_name)} ({_status_badge(r.status)})" for r in st.booked)
                if st.booked
                else "<i>Trống</i>"
            )
            lines.append(f"• <b>{format_date_with_weekday(st.target_date)}</b> [{_slot_badge(st)}]\n   └ {names}")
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
                lines.append(
                    f"• <b>{format_date_with_weekday(rec.leave_date)}</b> "
                    f"[{format_leave_type(rec.leave_type, rec.early_time)} • {_status_badge(rec.status)}]{r_txt} [#{rec.id}]"
                )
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
            text = "❌ <b>CHỌN ĐƠN NGHỈ MUỐN HỦY:</b>\n<i>(Hủy xong suất nghỉ sẽ lập tức mở lại cho team)</i>"
            for rec in recs:
                rows.append(
                    [
                        InlineKeyboardButton(
                            f"🗑️ Hủy {format_date_with_weekday(rec.leave_date)} [{_status_badge(rec.status)}]",
                            callback_data=f"cancel:{rec.leave_date.isoformat()}",
                        )
                    ]
                )
        rows.append([InlineKeyboardButton("🏠 Menu chính", callback_data="menu:home")])
        await self._reply_or_edit(update, text, InlineKeyboardMarkup(rows), is_callback)

    async def _send_pending_list(self, update: Update, is_callback: bool) -> None:
        pending = self.service.get_pending_leaves()
        rows = []
        if not pending:
            text = "✨ Hiện không có đơn nghỉ phép nào đang chờ duyệt."
        else:
            lines = [f"⏳ <b>DANH SÁCH ĐƠN ĐANG CHỜ LEADER DUYỆT ({len(pending)} đơn):</b>\n"]
            for rec in pending[:10]:
                reason = f" — <i>{html.escape(rec.reason)}</i>" if rec.reason else ""
                lines.append(
                    f"• <b>#{rec.id}</b> | <b>{format_date_with_weekday(rec.leave_date)}</b> ({format_leave_type(rec.leave_type, rec.early_time)})\n"
                    f"   👤 <b>{html.escape(rec.full_name)}</b>{reason}"
                )
                rows.append(
                    [
                        InlineKeyboardButton(f"✅ Duyệt #{rec.id}", callback_data=f"approve:{rec.id}"),
                        InlineKeyboardButton(f"❌ Từ chối #{rec.id}", callback_data=f"reject:{rec.id}"),
                    ]
                )
            text = "\n".join(lines)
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
            by_day: dict[date, list[LeaveRecord]] = {}
            for r in recs:
                by_day.setdefault(r.leave_date, []).append(r)
            for d, items in sorted(by_day.items()):
                st = self.service.get_day_status(d)
                lines.append(f"\n📅 <b>{format_date_with_weekday(d)}</b> — {html.escape(st.restriction_label)} ({_slot_badge(st)})")
                for rec in items:
                    u_tag = f" (@{html.escape(rec.username)})" if rec.username else ""
                    reason = f" — <i>{html.escape(rec.reason)}</i>" if rec.reason else ""
                    lines.append(
                        f"   • <b>{html.escape(rec.full_name)}</b>{u_tag} "
                        f"[{format_leave_type(rec.leave_type, rec.early_time)} • {_status_badge(rec.status)}]{reason} [#{rec.id}]"
                    )

        custom_holidays = self.service.list_custom_holidays(start)
        if custom_holidays:
            lines.append("\n🎉 <b>Ngày lễ tùy chỉnh đã thêm:</b>")
            for hd, hname in custom_holidays:
                lines.append(f"   • {format_date_vi(hd)}: {html.escape(hname)}")

        lines.append(
            "\n<i>Lệnh quản lý: /choduyet • /themle • /xoale • /huyho • /danhsachnv • /xemuser • /datten</i>"
        )
        kb = InlineKeyboardMarkup([[InlineKeyboardButton("🏠 Menu chính", callback_data="menu:home")]])
        await self._reply_or_edit(update, "\n".join(lines), kb, is_callback)

    async def _send_members_list(self, update: Update, is_callback: bool) -> None:
        members = self.service.list_members()
        if not members:
            text = "📋 Chưa có thành viên nào tương tác với bot."
        else:
            lines = [f"👥 <b>DANH SÁCH USER ĐÃ TƯƠNG TÁC ({len(members)} người):</b>\n"]
            for idx, m in enumerate(members[:25], start=1):
                eff_role = self.get_role(m.user_id)
                u_tag = f" (@{html.escape(m.username)})" if m.username else ""
                lines.append(
                    f"  {idx}. <b>{html.escape(m.display_name)}</b>{u_tag} — {_role_label(eff_role)}\n"
                    f"     🆔 <code>{m.user_id}</code> • {m.interaction_count} lượt • Gần nhất: <code>{m.last_seen}</code>"
                )
            lines.append("\n<i>Xem chi tiết: <code>/xemuser ID</code> • Cấp Leader: <code>/setleader ID</code></i>")
            text = "\n".join(lines)
        kb = InlineKeyboardMarkup([[InlineKeyboardButton("🏠 Menu chính", callback_data="menu:home")]])
        await self._reply_or_edit(update, text, kb, is_callback)

    async def _send_interaction_logs(self, update: Update, is_callback: bool) -> None:
        logs = self.service.get_recent_interactions(limit=20)
        if not logs:
            text = "🕵️ Chưa có nhật ký tương tác nào."
        else:
            lines = ["🕵️ <b>NHẬT KÝ 20 TƯƠNG TÁC GẦN NHẤT VỚI BOT:</b>\n"]
            for lg in logs:
                u_tag = f" (@{html.escape(lg.username)})" if lg.username else ""
                chat_tag = "🔒DM" if lg.chat_type == "private" else "👥Group"
                lines.append(
                    f"• <code>{lg.created_at[5:16]}</code> | {chat_tag} | "
                    f"<b>{html.escape(lg.full_name)}</b>{u_tag} [<code>{lg.user_id}</code>] → <code>{html.escape(lg.action)}</code>"
                )
            text = "\n".join(lines)
        kb = InlineKeyboardMarkup([[InlineKeyboardButton("🏠 Menu chính", callback_data="menu:home")]])
        await self._reply_or_edit(update, text, kb, is_callback)

    # ==================== CALLBACK HANDLER ====================
    async def on_callback(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        query = update.callback_query
        if not query or not query.data:
            return
        data = query.data
        if not await self._guard_group(update, f"btn:{data}"):
            return
        uid, full_name, username = _display_name(update)
        member = self.service.sync_member(uid, full_name, username)

        if data == "noop":
            await query.answer()
            return
        if data.startswith("caltoggle:"):
            iso = data.split(":", 1)[1]
            d = date.fromisoformat(iso)
            state = self._pending_selections.get(uid)
            if not state:
                state = {
                    "leave_type": "FULL",
                    "dates": set(),
                    "chat_id": update.effective_chat.id if update.effective_chat else 0,
                    "awaiting_reason": False,
                    "year": d.year,
                    "month": d.month,
                }
                self._pending_selections[uid] = state
            selected: set[date] = state["dates"]
            if d in selected:
                selected.remove(d)
                await query.answer(f"Đã bỏ chọn {format_date_vi(d)}")
            else:
                ok, err_msg = self.service.validate_leave_selection(d, 1, uid)
                if not ok:
                    await query.answer(f"⚠️ {err_msg}", show_alert=True)
                    return
                if state["leave_type"] in ("HALF_AM", "HALF_PM"):
                    selected.clear()
                elif len(selected) >= 14:
                    await query.answer("⚠️ Tối đa 14 ngày trong 1 lần đăng ký!", show_alert=True)
                    return
                selected.add(d)
                await query.answer(f"✅ Đã chọn {format_date_vi(d)}")
            await self._send_date_picker(
                update, state["leave_type"], 1, True, year=state["year"], month=state["month"]
            )
            return
        if data == "calconfirm":
            state = self._pending_selections.get(uid)
            if not state or not state.get("dates"):
                await query.answer("⚠️ Bạn chưa chọn ngày nào!", show_alert=True)
                return
            await query.answer()
            await self._send_reason_input_prompt(update, True)
            return
        if data == "calback":
            await query.answer()
            state = self._pending_selections.get(uid)
            if state:
                state["awaiting_reason"] = False
                await self._send_date_picker(
                    update, state["leave_type"], 1, True, year=state["year"], month=state["month"]
                )
            else:
                await self._send_leave_type_picker(update, True)
            return
        if data == "calsubmit_noreason" or data.startswith("calsubmit_reason:"):
            await query.answer()
            state = self._pending_selections.pop(uid, None)
            if not state or not state.get("dates"):
                await self._send_leave_type_picker(update, True)
                return
            quick_reasons = {
                "r1": "Việc gia đình",
                "r2": "Khám bệnh / Sức khỏe",
                "r3": "Về quê / Phép năm",
                "r4": "Việc cá nhân",
            }
            rcode = data.split(":", 1)[1] if ":" in data else ""
            res = self.service.register_leave_dates(
                dates=sorted(state["dates"]),
                user_id=uid,
                full_name=full_name,
                username=username,
                reason=quick_reasons.get(rcode, ""),
                leave_type=state.get("leave_type", "FULL"),
            )
            if res.ok and res.record_id is not None:
                await self._publish_submission(update, context, res, is_callback=True)
            else:
                kb = InlineKeyboardMarkup(
                    [
                        [InlineKeyboardButton("📝 Đăng ký ngày khác", callback_data="menu:register")],
                        [InlineKeyboardButton("🏠 Menu chính", callback_data="menu:home")],
                    ]
                )
                await self._reply_or_edit(update, res.message, kb, True)
            return
        if data.startswith("pickdate:"):
            _, ltype, ndays_s, iso = data.split(":", 3)
            d = date.fromisoformat(iso)
            ok, err_msg = self.service.validate_leave_selection(d, int(ndays_s), uid)
            if not ok:
                await query.answer(f"⚠️ {err_msg}", show_alert=True)
                return
            await query.answer()
            self._pending_selections[uid] = {
                "leave_type": ltype,
                "dates": {d + timedelta(days=i) for i in range(int(ndays_s))},
                "chat_id": update.effective_chat.id if update.effective_chat else 0,
                "awaiting_reason": True,
                "year": d.year,
                "month": d.month,
            }
            await self._send_reason_input_prompt(update, True)
            return

        await query.answer()

        if data == "menu:home":
            self._pending_selections.pop(uid, None)
            await self._reply_or_edit(update, self._welcome_text(member.display_name, uid), self._main_menu_kb(uid), True)
        elif data == "menu:register":
            self._pending_selections.pop(uid, None)
            await self._send_leave_type_picker(update, True)
        elif data.startswith("cal:"):
            _, y_s, m_s = data.split(":", 2)
            state = self._pending_selections.get(uid)
            ltype = state["leave_type"] if state else "FULL"
            await self._send_date_picker(update, ltype, 1, True, year=int(y_s), month=int(m_s))
        elif data == "menu:early":
            await self._send_early_date_picker(update, True)
        elif data.startswith("earlydate:"):
            d = date.fromisoformat(data.split(":", 1)[1])
            await self._send_early_time_picker(update, d, True)
        elif data.startswith("earlytime:"):
            _, iso, hhmm_code = data.split(":", 2)
            await self._send_early_reason_picker(update, date.fromisoformat(iso), hhmm_code, True)
        elif data.startswith("earlysubmit:"):
            _, iso, hhmm_code, rcode = data.split(":", 3)
            early_reason_map = {
                "r0": "",
                "r1": "Việc gia đình",
                "r2": "Khám bệnh / Sức khỏe",
                "r3": "Đón con / Việc nhà",
                "r4": "Việc cá nhân",
            }
            d = date.fromisoformat(iso)
            hhmm = f"{hhmm_code[:2]}:{hhmm_code[2:]}"
            res = self.service.register_early_leave(
                d=d,
                early_time=hhmm,
                user_id=uid,
                full_name=full_name,
                username=username,
                reason=early_reason_map.get(rcode, ""),
            )
            if res.ok and res.record_id is not None:
                await self._publish_submission(update, context, res, is_callback=True)
            else:
                kb = InlineKeyboardMarkup(
                    [
                        [InlineKeyboardButton("🏃 Chọn ngày/giờ khác", callback_data="menu:early")],
                        [InlineKeyboardButton("🏠 Menu chính", callback_data="menu:home")],
                    ]
                )
                await self._reply_or_edit(update, res.message, kb, True)
        elif data.startswith("regtype:"):
            parts = data.split(":")
            ltype = parts[1]
            ndays = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else 1
            if ltype == "MULTI":
                await self._send_multi_days_picker(update, True)
            else:
                await self._send_date_picker(update, ltype, ndays, True)
        elif data.startswith("askdur:"):
            d = date.fromisoformat(data.split(":", 1)[1])
            await self._send_duration_for_date_picker(update, d, True)
        elif data.startswith("submit:"):
            _, ltype, ndays_s, iso, rcode = data.split(":", 4)
            reason_map = {
                "r0": "",
                "r1": "Việc gia đình",
                "r2": "Khám bệnh / Sức khỏe",
                "r3": "Về quê / Phép năm",
                "r4": "Việc cá nhân",
            }
            d = date.fromisoformat(iso)
            res = self.service.register_leave_range(
                start_date=d,
                num_days=int(ndays_s),
                user_id=uid,
                full_name=full_name,
                username=username,
                reason=reason_map.get(rcode, ""),
                leave_type=ltype,
            )
            if res.ok and res.record_id is not None:
                full_msg = res.message
                await self._reply_or_edit(update, full_msg, self._approval_kb(res.record_id), True)
            else:
                kb = InlineKeyboardMarkup(
                    [
                        [InlineKeyboardButton("📝 Đăng ký ngày khác", callback_data="menu:register")],
                        [InlineKeyboardButton("🏠 Menu chính", callback_data="menu:home")],
                    ]
                )
                await self._reply_or_edit(update, res.message, kb, True)
        elif data == "menu:lookup":
            await self._send_upcoming_lookup(update, True)
        elif data == "menu:mine":
            await self._send_my_leaves(update, True)
        elif data == "menu:cancel":
            await self._send_cancel_picker(update, True)
        elif data == "menu:pending":
            if self.can_approve(uid):
                await self._send_pending_list(update, True)
            else:
                await query.answer("🔒 Chỉ Owner hoặc Leader mới xem được!", show_alert=True)
        elif data == "menu:leader":
            if self.can_approve(uid):
                await self._send_leader_report(update, True)
            else:
                await query.answer("🔒 Chỉ dành cho Owner / Leader!", show_alert=True)
        elif data == "menu:members":
            if self.can_approve(uid):
                await self._send_members_list(update, True)
            else:
                await query.answer("🔒 Chỉ dành cho Owner / Leader!", show_alert=True)
        elif data == "menu:logs":
            if self.is_owner(uid):
                await self._send_interaction_logs(update, True)
            else:
                await query.answer("🔒 Chỉ dành cho Owner (Chủ Bot)!", show_alert=True)
        elif data == "menu:logfile":
            if self.is_owner(uid):
                await self._send_logfile_to_admin(update, context, True)
            else:
                await query.answer("🔒 Chỉ dành cho Owner (Chủ Bot)!", show_alert=True)
        elif data == "menu:health":
            if self.can_approve(uid):
                await self._send_health_status(update, context, True)
            else:
                await query.answer("🔒 Chỉ dành cho Owner / Leader!", show_alert=True)
        elif data.startswith("reg:"):
            d = date.fromisoformat(data.split(":", 1)[1])
            res = self.service.register_leave(d, uid, full_name, username=username)
            if res.ok and res.record_id is not None:
                full_msg = res.message
                await self._reply_or_edit(update, full_msg, self._approval_kb(res.record_id), True)
            else:
                kb = InlineKeyboardMarkup(
                    [
                        [InlineKeyboardButton("📝 Đăng ký ngày khác", callback_data="menu:register")],
                        [InlineKeyboardButton("🏠 Menu chính", callback_data="menu:home")],
                    ]
                )
                await self._reply_or_edit(update, res.message, kb, True)
        elif data.startswith("approve:") or data.startswith("reject:"):
            if not self.can_approve(uid):
                await query.answer("🔒 Chỉ Owner hoặc Leader mới có quyền duyệt / từ chối đơn!", show_alert=True)
                return
            approve = data.startswith("approve:")
            rec_id = int(data.split(":", 1)[1])
            res = self.service.review_leave(rec_id, approve=approve, reviewer_id=uid, reviewer_name=member.display_name)
            # Clear inline buttons on the original card so it stays preserved in the group
            try:
                await query.edit_message_reply_markup(reply_markup=None)
            except Exception:
                pass
            # Post a new visible announcement message in the group (never overwritten by menu navigation)
            mention_line = ""
            if res.record:
                u_ref = (
                    f"@{html.escape(res.record.username)}"
                    if res.record.username
                    else f'<a href="tg://user?id={res.record.user_id}">{html.escape(res.record.full_name)}</a>'
                )
                mention_line = f"\n📣 Thông báo: {u_ref}"
            if update.effective_chat:
                await update.effective_chat.send_message(
                    f"{res.message}{mention_line}",
                    parse_mode=ParseMode.HTML,
                )
            await self.reporter.push_to_admins(
                context.bot,
                self._admin_chat_ids(),
                f"📋 <b>[LOG XỬ LÝ ĐƠN #{rec_id}]</b>\n{res.message}",
            )
        elif data.startswith("view:"):
            d = date.fromisoformat(data.split(":", 1)[1])
            st = self.service.get_day_status(d)
            rows = []
            today = self.service.today()
            min_date = today + timedelta(days=self.config.min_advance_days)
            can_register = not st.is_full and (d >= min_date if st.is_restricted else d >= today)
            if can_register:
                rows.append(
                    [InlineKeyboardButton(f"✅ Đăng ký nghỉ {format_date_vi(d)}", callback_data=f"askdur:{d.isoformat()}")]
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

    async def on_error(self, update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
        """Ghi toàn bộ lỗi vào file log xoay vòng, phản hồi gọn cho người dùng và đẩy file log về Admin."""
        err = context.error
        tb_str = "".join(traceback.format_exception(type(err), err, err.__traceback__)) if err else "Unknown error"
        logger.error("[UNHANDLED_ERROR] %s\n%s", err, tb_str)

        user_info = "N/A"
        chat_info = "N/A"
        if isinstance(update, Update):
            if update.effective_user:
                u = update.effective_user
                user_info = f"{u.full_name} (@{u.username or ''}, id={u.id})"
            if update.effective_chat:
                c = update.effective_chat
                chat_info = f"{c.id} ({c.type})"
            try:
                if update.callback_query:
                    await update.callback_query.answer("⚠️ Đã xảy ra lỗi tạm thời, vui lòng thử lại!", show_alert=True)
                elif update.effective_message:
                    await update.effective_message.reply_text(
                        "⚠️ Bot gặp sự cố tạm thời khi xử lý yêu cầu và đã tự động gửi log báo Admin kiểm tra."
                    )
            except Exception:
                pass

        short_tb = html.escape(tb_str[-1500:])
        alert_html = (
            f"🚨 <b>[CẢNH BÁO LỖI BOT NGHỈ PHÉP]</b>\n"
            f"• Chat: <code>{html.escape(chat_info)}</code>\n"
            f"• User: <code>{html.escape(user_info)}</code>\n"
            f"• Lỗi: <code>{html.escape(str(err))}</code>\n\n"
            f"<pre>{short_tb}</pre>"
        )
        await self.reporter.push_to_admins(
            context.bot,
            self._admin_chat_ids(),
            alert_html,
            attach_log_file=True,
            rate_limit_error=True,
        )

    async def _watchdog_loop(self, app: Application) -> None:
        """Kiểm tra kết nối Telegram Polling định kỳ mỗi 60s; nếu treo quá 3 lần liên tiếp sẽ thoát để Docker tự restart."""
        consecutive_failures = 0
        while True:
            try:
                await asyncio.wait_for(app.bot.get_me(), timeout=12.0)
                updater_ok = bool(app.updater and app.updater.running)
                if not updater_ok:
                    raise RuntimeError("Telegram Updater polling loop is no longer running")
                self.reporter.last_ok_poll_at = time.time()
                write_heartbeat(self.config.heartbeat_path)
                consecutive_failures = 0
            except asyncio.CancelledError:
                break
            except Exception as exc:
                consecutive_failures += 1
                logger.warning(
                    "[WATCHDOG] Kiểm tra kết nối thất bại (%d/3): %s",
                    consecutive_failures,
                    exc,
                )
                if consecutive_failures >= 3:
                    logger.critical("[WATCHDOG] Polling bị treo quá 3 chu kỳ liên tiếp -> thoát tiến trình để Docker tự khởi động lại!")
                    try:
                        await self.reporter.push_to_admins(
                            app.bot,
                            self._admin_chat_ids(),
                            f"🔄 <b>[WATCHDOG AUTO-RESTART]</b> Phát hiện kết nối Polling treo ({html.escape(str(exc))}). Đang tự động khởi động lại container...",
                            attach_log_file=True,
                        )
                    except Exception:
                        pass
                    os._exit(1)
            await asyncio.sleep(60.0)

    async def _post_init(self, app: Application) -> None:
        write_heartbeat(self.config.heartbeat_path)
        group_cmds = [
            BotCommand("xinoff", "Xin nghỉ phép (DD/MM/YYYY lý do)"),
            BotCommand("xinvesom", "Xin về sớm (DD/MM/YYYY 16h15 lý do)"),
            BotCommand("checkslotnghi", "Tra cứu slot nghỉ"),
            BotCommand("lichcuatoi", "Xem lịch nghỉ của tôi"),
            BotCommand("huy", "Hủy đơn nghỉ của tôi"),
        ]
        # Đăng ký lệnh rõ ràng cho cả Group & Admin Group để Telegram tự gắn @createoffbot khi có nhiều bot
        for scope in (
            BotCommandScopeDefault(),
            BotCommandScopeAllGroupChats(),
            BotCommandScopeAllChatAdministrators(),
        ):
            await app.bot.set_my_commands(group_cmds, scope=scope)

        me = await app.bot.get_me()
        group_status_note = ""
        gid = self._get_notify_group_id()
        if gid is not None:
            try:
                chat_obj = await app.bot.get_chat(gid)
                cm = await app.bot.get_chat_member(gid, me.id)
                warn = ""
                if cm.status != "administrator" and not me.can_read_all_group_messages:
                    warn = (
                        "\n⚠️ <b>Lưu ý quan trọng:</b> Group có nhiều bot mà <b>@createoffbot chưa là Admin</b> và đang bật Privacy Mode "
                        "nên Telegram chỉ gửi lệnh không có <code>@createoffbot</code> cho bot vừa nhắn cuối cùng! "
                        "Hãy <b>cấp quyền Admin cho @createoffbot trong Group</b> để gõ <code>/xinvesom</code> không cần đuôi @."
                    )
                group_status_note = (
                    f"\n• Group gắn kết: <b>{html.escape(chat_obj.title or str(gid))}</b> (Quyền bot: <b>{html.escape(cm.status)}</b>){warn}"
                )
            except Exception as exc:
                group_status_note = f"\n• Group <code>{gid}</code>: ⚠️ Không đọc được trạng thái ({html.escape(str(exc)[:80])})"

        logger.info(
            "Đã kết nối Telegram thành công: @%s (id=%s, read_all_group=%s), log_file=%s",
            me.username,
            me.id,
            me.can_read_all_group_messages,
            self.config.log_file_path,
        )
        self._watchdog_task = asyncio.create_task(self._watchdog_loop(app))
        await self.reporter.push_to_admins(
            app.bot,
            self._admin_chat_ids(),
            (
                f"🟢 <b>[BOT ĐĂNG KÝ NGHỈ PHÉP ĐÃ KHỞI ĐỘNG]</b>\n"
                f"• Bot: <b>@{html.escape(me.username or 'createoffbot')}</b>"
                f"{group_status_note}\n"
                f"• File log: <code>{html.escape(self.config.log_file_path)}</code>\n"
                f"• Lệnh Admin: <code>/logfile</code> (tải file log), <code>/health</code> (kiểm tra kết nối), <code>/admin</code>"
            ),
        )

    async def _post_shutdown(self, app: Application) -> None:
        if self._watchdog_task and not self._watchdog_task.done():
            self._watchdog_task.cancel()

    def build_app(self) -> Application:
        req = HTTPXRequest(
            connect_timeout=10.0,
            read_timeout=25.0,
            write_timeout=20.0,
            pool_timeout=10.0,
        )
        poll_req = HTTPXRequest(
            connect_timeout=10.0,
            read_timeout=35.0,
            write_timeout=20.0,
            pool_timeout=10.0,
        )
        app = (
            Application.builder()
            .token(self.config.bot_token)
            .request(req)
            .get_updates_request(poll_req)
            .post_init(self._post_init)
            .post_shutdown(self._post_shutdown)
            .build()
        )
        app.add_error_handler(self.on_error)
        app.add_handler(CommandHandler(["start", "menu", "help"], self.cmd_start))
        app.add_handler(CommandHandler("admin", self.cmd_admin))
        app.add_handler(CommandHandler(["logfile", "log"], self.cmd_logfile))
        app.add_handler(CommandHandler("health", self.cmd_health))
        app.add_handler(CommandHandler("mirrorlog", self.cmd_mirror_log))
        app.add_handler(CommandHandler("myid", self.cmd_myid))
        app.add_handler(CommandHandler("claimadmin", self.cmd_claim_admin))
        app.add_handler(CommandHandler("allowdm", self.cmd_allow_dm))
        app.add_handler(CommandHandler("blockdm", self.cmd_block_dm))
        app.add_handler(CommandHandler("dsdm", self.cmd_list_dm))
        app.add_handler(CommandHandler(["dangky", "xinoff"], self.cmd_register))
        app.add_handler(CommandHandler(["vesom", "xinvesom"], self.cmd_early_leave))
        app.add_handler(CommandHandler(["tracuu", "checkslotnghi"], self.cmd_lookup))
        app.add_handler(CommandHandler("huy", self.cmd_cancel))
        app.add_handler(CommandHandler("lichcuatoi", self.cmd_my_leaves))
        app.add_handler(CommandHandler("dsleader", self.cmd_list_leaders))
        app.add_handler(CommandHandler("setleader", self.cmd_set_leader))
        app.add_handler(CommandHandler("unsetleader", self.cmd_unset_leader))
        app.add_handler(CommandHandler("xemuser", self.cmd_view_user))
        app.add_handler(CommandHandler("tuongtac", self.cmd_interactions))
        app.add_handler(CommandHandler("choduyet", self.cmd_pending))
        app.add_handler(CommandHandler("baocao", self.cmd_leader_report))
        app.add_handler(CommandHandler("themle", self.cmd_add_holiday))
        app.add_handler(CommandHandler("xoale", self.cmd_remove_holiday))
        app.add_handler(CommandHandler("huyho", self.cmd_leader_cancel_id))
        app.add_handler(CommandHandler("datten", self.cmd_leader_set_name))
        app.add_handler(CommandHandler("danhsachnv", self.cmd_leader_members))
        app.add_handler(CallbackQueryHandler(self.on_callback))
        # Handle free-text reason input (group or permitted DM) & block unauthorized private DMs
        app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, self.on_text_message))
        return app


def main() -> None:
    cfg = load_config()
    setup_persistent_logging(cfg.log_file_path, cfg.timezone)
    if not cfg.bot_token or cfg.bot_token == "your_telegram_bot_token_here":
        raise SystemExit(
            "Thiếu TELEGRAM_BOT_TOKEN! Hãy copy .env.example thành .env và điền token từ @BotFather."
        )
    write_heartbeat(cfg.heartbeat_path)
    service = LeaveService(
        db_path=cfg.db_path,
        max_slots_restricted=cfg.max_slots_restricted,
        min_advance_days=cfg.min_advance_days,
        timezone_name=cfg.timezone,
        monthly_warning_threshold=cfg.monthly_warning_threshold,
    )
    bot = LeaveTelegramBot(cfg, service)
    app = bot.build_app()
    logger.info(
        "Bot Đăng Ký Nghỉ Phép đang khởi chạy (group-only, max_slots=%d, min_advance=%dd, log=%s)...",
        cfg.max_slots_restricted,
        cfg.min_advance_days,
        cfg.log_file_path,
    )
    app.run_polling(
        drop_pending_updates=False,
        bootstrap_retries=-1,
        timeout=20,
    )


if __name__ == "__main__":
    main()
