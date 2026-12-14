from __future__ import annotations

from contextlib import contextmanager
import os
import sqlite3
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone, tzinfo
from typing import Iterator
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .holidays_vn import (
    WEEKDAY_VI,
    format_date_vi,
    format_date_with_weekday,
    get_fixed_holiday_name,
)

VALID_ROLES = ("OWNER", "LEADER", "MEMBER")


@dataclass(frozen=True)
class MemberProfile:
    user_id: int
    username: str
    telegram_name: str
    official_name: str
    role: str  # 'OWNER' | 'LEADER' | 'MEMBER'
    interaction_count: int
    first_seen: str
    last_seen: str

    @property
    def display_name(self) -> str:
        return self.official_name or self.telegram_name or f"User {self.user_id}"


@dataclass(frozen=True)
class MemberDetail:
    profile: MemberProfile
    total_requests: int
    pending_count: int
    approved_count: int
    rejected_count: int


@dataclass(frozen=True)
class InteractionLog:
    id: int
    user_id: int
    username: str
    full_name: str
    chat_id: int
    chat_type: str
    action: str
    created_at: str


@dataclass(frozen=True)
class LeaveRecord:
    id: int
    leave_date: date
    user_id: int
    username: str
    full_name: str
    reason: str
    status: str  # 'PENDING' | 'APPROVED' | 'REJECTED'
    reviewed_by: int | None
    reviewed_by_name: str
    reviewed_at: str
    created_at: str


@dataclass(frozen=True)
class DaySlotStatus:
    target_date: date
    is_restricted: bool
    restriction_label: str
    max_slots: int | None
    booked: list[LeaveRecord]  # Active slots (PENDING + APPROVED)

    @property
    def used_slots(self) -> int:
        return len(self.booked)

    @property
    def remaining_slots(self) -> int | None:
        if self.max_slots is None:
            return None
        return max(0, self.max_slots - len(self.booked))

    @property
    def is_full(self) -> bool:
        return self.max_slots is not None and len(self.booked) >= self.max_slots


@dataclass(frozen=True)
class ActionResult:
    ok: bool
    message: str
    status: DaySlotStatus | None = None
    record_id: int | None = None
    record: LeaveRecord | None = None


class LeaveService:
    """Quản lý đăng ký nghỉ phép, duyệt đơn, phân quyền RBAC và log tương tác bằng SQLite."""

    def __init__(
        self,
        db_path: str = "data/leave_bot.db",
        max_slots_restricted: int = 2,
        min_advance_days: int = 3,
        timezone_name: str = "Asia/Ho_Chi_Minh",
    ) -> None:
        self.db_path = db_path
        self.max_slots_restricted = max_slots_restricted
        self.min_advance_days = max(0, min_advance_days)
        self.tz: tzinfo
        try:
            self.tz = ZoneInfo(timezone_name)
        except ZoneInfoNotFoundError:
            self.tz = timezone(timedelta(hours=7))
        if db_path != ":memory:":
            parent = os.path.dirname(db_path)
            if parent:
                os.makedirs(parent, exist_ok=True)
        self._init_db()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.db_path, timeout=15.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
        finally:
            conn.close()

    def _ensure_column(self, conn: sqlite3.Connection, table: str, column: str, col_def: str) -> None:
        cols = {str(r["name"]) for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
        if column not in cols:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {col_def}")

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS leave_requests (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    leave_date TEXT NOT NULL,
                    user_id INTEGER NOT NULL,
                    username TEXT NOT NULL DEFAULT '',
                    full_name TEXT NOT NULL,
                    reason TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'PENDING',
                    reviewed_by INTEGER,
                    reviewed_by_name TEXT NOT NULL DEFAULT '',
                    reviewed_at TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    UNIQUE(leave_date, user_id)
                )
                """
            )
            self._ensure_column(conn, "leave_requests", "status", "TEXT NOT NULL DEFAULT 'PENDING'")
            self._ensure_column(conn, "leave_requests", "reviewed_by", "INTEGER")
            self._ensure_column(conn, "leave_requests", "reviewed_by_name", "TEXT NOT NULL DEFAULT ''")
            self._ensure_column(conn, "leave_requests", "reviewed_at", "TEXT NOT NULL DEFAULT ''")

            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_leave_requests_date
                ON leave_requests(leave_date)
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS custom_holidays (
                    holiday_date TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    added_by INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS members (
                    user_id INTEGER PRIMARY KEY,
                    username TEXT NOT NULL DEFAULT '',
                    telegram_name TEXT NOT NULL DEFAULT '',
                    official_name TEXT NOT NULL DEFAULT '',
                    role TEXT NOT NULL DEFAULT 'MEMBER',
                    interaction_count INTEGER NOT NULL DEFAULT 0,
                    first_seen TEXT NOT NULL,
                    last_seen TEXT NOT NULL
                )
                """
            )
            self._ensure_column(conn, "members", "role", "TEXT NOT NULL DEFAULT 'MEMBER'")
            self._ensure_column(conn, "members", "interaction_count", "INTEGER NOT NULL DEFAULT 0")

            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS interaction_logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL,
                    username TEXT NOT NULL DEFAULT '',
                    full_name TEXT NOT NULL DEFAULT '',
                    chat_id INTEGER NOT NULL DEFAULT 0,
                    chat_type TEXT NOT NULL DEFAULT '',
                    action TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL
                )
                """
            )

    def today(self) -> date:
        return datetime.now(self.tz).date()

    def now_iso(self) -> str:
        return datetime.now(self.tz).strftime("%Y-%m-%d %H:%M:%S")

    # ==================== MEMBER IDENTITY, RBAC & LOGGING ====================
    def _row_to_member(self, row: sqlite3.Row) -> MemberProfile:
        return MemberProfile(
            user_id=int(row["user_id"]),
            username=str(row["username"] or ""),
            telegram_name=str(row["telegram_name"] or ""),
            official_name=str(row["official_name"] or ""),
            role=str(row["role"] or "MEMBER"),
            interaction_count=int(row["interaction_count"] or 0),
            first_seen=str(row["first_seen"]),
            last_seen=str(row["last_seen"]),
        )

    def _upsert_member(
        self,
        conn: sqlite3.Connection,
        user_id: int,
        telegram_name: str,
        username: str,
        increment_interaction: bool = False,
    ) -> MemberProfile:
        now = self.now_iso()
        clean_tg_name = (telegram_name or "").strip() or f"User {user_id}"
        clean_username = (username or "").strip()
        inc = 1 if increment_interaction else 0
        conn.execute(
            """
            INSERT INTO members(user_id, username, telegram_name, official_name, role, interaction_count, first_seen, last_seen)
            VALUES (?, ?, ?, '', 'MEMBER', ?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                username = excluded.username,
                telegram_name = excluded.telegram_name,
                interaction_count = members.interaction_count + ?,
                last_seen = excluded.last_seen
            """,
            (user_id, clean_username, clean_tg_name, inc, now, now, inc),
        )
        row = conn.execute(
            """
            SELECT user_id, username, telegram_name, official_name, role, interaction_count, first_seen, last_seen
            FROM members WHERE user_id = ?
            """,
            (user_id,),
        ).fetchone()
        return self._row_to_member(row)

    def sync_member(self, user_id: int, telegram_name: str, username: str = "") -> MemberProfile:
        with self._connect() as conn:
            return self._upsert_member(conn, user_id, telegram_name, username, increment_interaction=False)

    def log_interaction(
        self,
        user_id: int,
        telegram_name: str,
        username: str,
        chat_id: int,
        chat_type: str,
        action: str,
    ) -> MemberProfile:
        clean_action = (action or "").strip()[:120]
        with self._connect() as conn:
            member = self._upsert_member(conn, user_id, telegram_name, username, increment_interaction=True)
            conn.execute(
                """
                INSERT INTO interaction_logs(user_id, username, full_name, chat_id, chat_type, action, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (user_id, username or "", member.display_name, chat_id, chat_type, clean_action, self.now_iso()),
            )
            return member

    def get_recent_interactions(self, limit: int = 20) -> list[InteractionLog]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT id, user_id, username, full_name, chat_id, chat_type, action, created_at
                FROM interaction_logs
                ORDER BY id DESC
                LIMIT ?
                """,
                (max(1, min(50, limit)),),
            ).fetchall()
        return [
            InteractionLog(
                id=int(r["id"]),
                user_id=int(r["user_id"]),
                username=str(r["username"] or ""),
                full_name=str(r["full_name"] or ""),
                chat_id=int(r["chat_id"] or 0),
                chat_type=str(r["chat_type"] or ""),
                action=str(r["action"] or ""),
                created_at=str(r["created_at"]),
            )
            for r in rows
        ]

    def get_effective_role(
        self, user_id: int, owner_ids: set[int], env_leader_ids: set[int]
    ) -> str:
        if user_id in owner_ids:
            return "OWNER"
        if user_id in env_leader_ids:
            return "LEADER"
        with self._connect() as conn:
            row = conn.execute("SELECT role FROM members WHERE user_id = ?", (user_id,)).fetchone()
            if row and str(row["role"]) in VALID_ROLES:
                return str(row["role"])
        return "MEMBER"

    def set_member_role(self, user_id: int, role: str, fallback_name: str = "") -> ActionResult:
        role_up = role.upper()
        if role_up not in ("LEADER", "MEMBER"):
            return ActionResult(ok=False, message="⚠️ Vai trò không hợp lệ (chỉ LEADER hoặc MEMBER).")
        now = self.now_iso()
        clean_name = (fallback_name or "").strip() or f"User {user_id}"
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO members(user_id, username, telegram_name, official_name, role, interaction_count, first_seen, last_seen)
                VALUES (?, '', ?, '', ?, 0, ?, ?)
                ON CONFLICT(user_id) DO UPDATE SET role = excluded.role, last_seen = excluded.last_seen
                """,
                (user_id, clean_name, role_up, now, now),
            )
            row = conn.execute(
                "SELECT user_id, username, telegram_name, official_name, role, interaction_count, first_seen, last_seen FROM members WHERE user_id = ?",
                (user_id,),
            ).fetchone()
            member = self._row_to_member(row)
        label = "👑 LEADER (Có quyền duyệt/từ chối đơn nghỉ)" if role_up == "LEADER" else "🛠️ MEMBER (Kỹ thuật viên)"
        return ActionResult(
            ok=True,
            message=f"✅ Đã cập nhật phân quyền cho <b>{member.display_name}</b> (ID: <code>{user_id}</code>) → <b>{label}</b>.",
        )

    def set_member_official_name(self, user_id: int, official_name: str) -> ActionResult:
        clean = (official_name or "").strip()[:60]
        if not clean:
            return ActionResult(ok=False, message="⚠️ Tên chính thức không được để trống.")
        now = self.now_iso()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO members(user_id, username, telegram_name, official_name, role, interaction_count, first_seen, last_seen)
                VALUES (?, '', ?, ?, 'MEMBER', 0, ?, ?)
                ON CONFLICT(user_id) DO UPDATE SET
                    official_name = excluded.official_name,
                    last_seen = excluded.last_seen
                """,
                (user_id, clean, clean, now, now),
            )
            conn.execute(
                "UPDATE leave_requests SET full_name = ? WHERE user_id = ?",
                (clean, user_id),
            )
        return ActionResult(
            ok=True,
            message=f"✅ Đã khóa tên chính thức cho ID <code>{user_id}</code>: <b>{clean}</b>.",
        )

    def list_members(self) -> list[MemberProfile]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT user_id, username, telegram_name, official_name, role, interaction_count, first_seen, last_seen
                FROM members ORDER BY last_seen DESC
                """
            ).fetchall()
        return [self._row_to_member(r) for r in rows]

    def list_leaders(self, owner_ids: set[int], env_leader_ids: set[int]) -> list[tuple[int, str, str, str]]:
        """Trả về list (user_id, display_name, username, role) của toàn bộ OWNER & LEADER."""
        members_by_id = {m.user_id: m for m in self.list_members()}
        all_ids = set(owner_ids) | set(env_leader_ids) | {
            uid for uid, m in members_by_id.items() if m.role in ("OWNER", "LEADER")
        }
        out: list[tuple[int, str, str, str]] = []
        for uid in sorted(all_ids):
            m = members_by_id.get(uid)
            role = "OWNER" if uid in owner_ids else "LEADER"
            name = m.display_name if m else f"User {uid}"
            uname = m.username if m else ""
            out.append((uid, name, uname, role))
        out.sort(key=lambda x: (0 if x[3] == "OWNER" else 1, x[0]))
        return out

    def get_member_detail(self, user_id: int) -> MemberDetail | None:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT user_id, username, telegram_name, official_name, role, interaction_count, first_seen, last_seen
                FROM members WHERE user_id = ?
                """,
                (user_id,),
            ).fetchone()
            if not row:
                return None
            profile = self._row_to_member(row)
            counts = conn.execute(
                """
                SELECT
                    COUNT(*) AS total,
                    SUM(CASE WHEN status = 'PENDING' THEN 1 ELSE 0 END) AS pending,
                    SUM(CASE WHEN status = 'APPROVED' THEN 1 ELSE 0 END) AS approved,
                    SUM(CASE WHEN status = 'REJECTED' THEN 1 ELSE 0 END) AS rejected
                FROM leave_requests WHERE user_id = ?
                """,
                (user_id,),
            ).fetchone()
        return MemberDetail(
            profile=profile,
            total_requests=int(counts["total"] or 0),
            pending_count=int(counts["pending"] or 0),
            approved_count=int(counts["approved"] or 0),
            rejected_count=int(counts["rejected"] or 0),
        )

    # ==================== HOLIDAY MANAGEMENT ====================
    def get_holiday_name(self, d: date, conn: sqlite3.Connection | None = None) -> str | None:
        fixed = get_fixed_holiday_name(d)
        if fixed:
            return fixed
        iso = d.isoformat()
        if conn is not None:
            row = conn.execute(
                "SELECT name FROM custom_holidays WHERE holiday_date = ?", (iso,)
            ).fetchone()
            return str(row["name"]) if row else None
        with self._connect() as c:
            row = c.execute(
                "SELECT name FROM custom_holidays WHERE holiday_date = ?", (iso,)
            ).fetchone()
            return str(row["name"]) if row else None

    def add_custom_holiday(self, d: date, name: str, added_by: int) -> ActionResult:
        clean_name = (name or "").strip() or "Ngày lễ công ty"
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO custom_holidays(holiday_date, name, added_by, created_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(holiday_date) DO UPDATE SET name = excluded.name
                """,
                (d.isoformat(), clean_name, added_by, self.now_iso()),
            )
        return ActionResult(
            ok=True,
            message=f"✅ Đã thêm ngày lễ <b>{format_date_with_weekday(d)}</b>: {clean_name} (giới hạn tối đa {self.max_slots_restricted} suất nghỉ).",
        )

    def remove_custom_holiday(self, d: date) -> ActionResult:
        with self._connect() as conn:
            cur = conn.execute(
                "DELETE FROM custom_holidays WHERE holiday_date = ?", (d.isoformat(),)
            )
            if cur.rowcount == 0:
                return ActionResult(
                    ok=False,
                    message=f"⚠️ Không tìm thấy ngày lễ tùy chỉnh cho ngày {format_date_vi(d)}.",
                )
        return ActionResult(
            ok=True,
            message=f"🗑️ Đã xóa ngày lễ tùy chỉnh <b>{format_date_vi(d)}</b>.",
        )

    def list_custom_holidays(self, from_date: date | None = None) -> list[tuple[date, str]]:
        start = (from_date or self.today()).isoformat()
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT holiday_date, name FROM custom_holidays WHERE holiday_date >= ? ORDER BY holiday_date ASC",
                (start,),
            ).fetchall()
        return [(date.fromisoformat(r["holiday_date"]), str(r["name"])) for r in rows]

    # ==================== RULE EVALUATION ====================
    def classify_date(
        self, d: date, conn: sqlite3.Connection | None = None
    ) -> tuple[bool, str, int | None]:
        holiday = self.get_holiday_name(d, conn=conn)
        if holiday:
            return True, f"Ngày lễ ({holiday})", self.max_slots_restricted
        if d.weekday() == 0:
            return True, "Thứ 2 (Đầu tuần)", self.max_slots_restricted
        if d.weekday() == 4:
            return True, "Thứ 6 (Cuối tuần)", self.max_slots_restricted
        return False, f"{WEEKDAY_VI[d.weekday()]} (Ngày thường)", None

    def _row_to_record(self, row: sqlite3.Row) -> LeaveRecord:
        return LeaveRecord(
            id=int(row["id"]),
            leave_date=date.fromisoformat(str(row["leave_date"])),
            user_id=int(row["user_id"]),
            username=str(row["username"] or ""),
            full_name=str(row["full_name"]),
            reason=str(row["reason"] or ""),
            status=str(row["status"] or "PENDING"),
            reviewed_by=int(row["reviewed_by"]) if row["reviewed_by"] is not None else None,
            reviewed_by_name=str(row["reviewed_by_name"] or ""),
            reviewed_at=str(row["reviewed_at"] or ""),
            created_at=str(row["created_at"]),
        )

    def _fetch_day_status(self, conn: sqlite3.Connection, d: date) -> DaySlotStatus:
        is_restricted, label, max_slots = self.classify_date(d, conn=conn)
        rows = conn.execute(
            """
            SELECT id, leave_date, user_id, username, full_name, reason,
                   status, reviewed_by, reviewed_by_name, reviewed_at, created_at
            FROM leave_requests
            WHERE leave_date = ? AND status IN ('PENDING', 'APPROVED')
            ORDER BY id ASC
            """,
            (d.isoformat(),),
        ).fetchall()
        booked = [self._row_to_record(r) for r in rows]
        return DaySlotStatus(
            target_date=d,
            is_restricted=is_restricted,
            restriction_label=label,
            max_slots=max_slots,
            booked=booked,
        )

    def get_day_status(self, d: date) -> DaySlotStatus:
        with self._connect() as conn:
            return self._fetch_day_status(conn, d)

    # ==================== REGISTRATION & LEADER APPROVAL ====================
    def register_leave(
        self,
        d: date,
        user_id: int,
        full_name: str,
        username: str = "",
        reason: str = "",
        today_override: date | None = None,
    ) -> ActionResult:
        ref_today = today_override or self.today()
        if d < ref_today:
            return ActionResult(
                ok=False,
                message=f"❌ Không thể đăng ký ngày trong quá khứ ({format_date_vi(d)}).",
            )

        days_ahead = (d - ref_today).days
        if days_ahead < self.min_advance_days:
            earliest = ref_today + timedelta(days=self.min_advance_days)
            return ActionResult(
                ok=False,
                message=(
                    f"⏳ <b>CHƯA ĐỦ THỜI GIAN ĐĂNG KÝ SỚM!</b>\n"
                    f"• Quy định: Phải đăng ký trước ít nhất <b>{self.min_advance_days} ngày</b> "
                    f"(cách 1–2 ngày hoặc đăng ký trong ngày không được phép).\n"
                    f"• Ngày bạn chọn: <b>{format_date_with_weekday(d)}</b> (chỉ còn {days_ahead} ngày).\n"
                    f"• Ngày sớm nhất có thể đăng ký hôm nay: <b>{format_date_with_weekday(earliest)}</b>."
                ),
            )

        clean_name = (full_name or "").strip() or f"User {user_id}"
        clean_reason = (reason or "").strip()[:160]

        with self._connect() as conn:
            try:
                conn.execute("BEGIN IMMEDIATE")
                member = self._upsert_member(conn, user_id, clean_name, username)
                verified_name = member.display_name
                status = self._fetch_day_status(conn, d)

                if any(rec.user_id == user_id for rec in status.booked):
                    conn.execute("ROLLBACK")
                    return ActionResult(
                        ok=False,
                        message=f"ℹ️ Tài khoản <b>{verified_name}</b> (ID: <code>{user_id}</code>) đã có đơn nghỉ ngày <b>{format_date_with_weekday(d)}</b> (đang chờ duyệt hoặc đã duyệt).",
                        status=status,
                    )

                if status.is_full:
                    conn.execute("ROLLBACK")
                    holders = ", ".join(f"{rec.full_name} (ID: {rec.user_id})" for rec in status.booked)
                    return ActionResult(
                        ok=False,
                        message=(
                            f"🚫 <b>ĐÃ ĐỦ SUẤT NGHỈ ({status.used_slots}/{status.max_slots})!</b>\n"
                            f"📅 Ngày: <b>{format_date_with_weekday(d)}</b> — {status.restriction_label}\n"
                            f"👥 Đang giữ suất: {holders}\n\n"
                            f"Vui lòng chọn ngày khác hoặc trao đổi với Leader."
                        ),
                        status=status,
                    )

                # Remove any old REJECTED attempt for the same user+date before inserting fresh PENDING request
                conn.execute(
                    "DELETE FROM leave_requests WHERE leave_date = ? AND user_id = ? AND status = 'REJECTED'",
                    (d.isoformat(), user_id),
                )

                cur = conn.execute(
                    """
                    INSERT INTO leave_requests(
                        leave_date, user_id, username, full_name, reason, status, created_at
                    )
                    VALUES (?, ?, ?, ?, ?, 'PENDING', ?)
                    """,
                    (d.isoformat(), user_id, username or "", verified_name, clean_reason, self.now_iso()),
                )
                record_id = int(cur.lastrowid)
                rec_row = conn.execute(
                    """
                    SELECT id, leave_date, user_id, username, full_name, reason,
                           status, reviewed_by, reviewed_by_name, reviewed_at, created_at
                    FROM leave_requests WHERE id = ?
                    """,
                    (record_id,),
                ).fetchone()
                rec = self._row_to_record(rec_row)
                updated_status = self._fetch_day_status(conn, d)
                conn.execute("COMMIT")

                slot_info = (
                    f"{updated_status.used_slots}/{updated_status.max_slots} suất"
                    if updated_status.max_slots is not None
                    else f"{updated_status.used_slots} người (ngày thường)"
                )
                reason_line = f"\n📝 Lý do: {clean_reason}" if clean_reason else ""
                return ActionResult(
                    ok=True,
                    message=(
                        f"⏳ <b>ĐÃ GỬI ĐƠN NGHỈ #{record_id} — CHỜ LEADER DUYỆT</b>\n"
                        f"📅 Ngày: <b>{format_date_with_weekday(d)}</b>\n"
                        f"🏷️ Loại ngày: {updated_status.restriction_label}\n"
                        f"👤 Kỹ thuật: <b>{verified_name}</b> (🆔 <code>{user_id}</code>){reason_line}\n"
                        f"📊 Trạng thái slot: <b>{slot_info}</b>"
                    ),
                    status=updated_status,
                    record_id=record_id,
                    record=rec,
                )
            except Exception:
                conn.execute("ROLLBACK")
                raise

    def review_leave(
        self, record_id: int, approve: bool, reviewer_id: int, reviewer_name: str
    ) -> ActionResult:
        new_status = "APPROVED" if approve else "REJECTED"
        with self._connect() as conn:
            try:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute(
                    """
                    SELECT id, leave_date, user_id, username, full_name, reason,
                           status, reviewed_by, reviewed_by_name, reviewed_at, created_at
                    FROM leave_requests WHERE id = ?
                    """,
                    (record_id,),
                ).fetchone()
                if not row:
                    conn.execute("ROLLBACK")
                    return ActionResult(ok=False, message=f"⚠️ Không tìm thấy đơn nghỉ #{record_id}.")
                rec = self._row_to_record(row)
                if rec.status != "PENDING":
                    conn.execute("ROLLBACK")
                    st_vi = "✅ ĐÃ DUYỆT" if rec.status == "APPROVED" else "❌ ĐÃ TỪ CHỐI"
                    return ActionResult(
                        ok=False,
                        message=f"ℹ️ Đơn #{record_id} đã được xử lý trước đó ({st_vi} bởi {rec.reviewed_by_name}).",
                        record=rec,
                    )

                now = self.now_iso()
                conn.execute(
                    """
                    UPDATE leave_requests
                    SET status = ?, reviewed_by = ?, reviewed_by_name = ?, reviewed_at = ?
                    WHERE id = ?
                    """,
                    (new_status, reviewer_id, reviewer_name, now, record_id),
                )
                updated_row = conn.execute(
                    """
                    SELECT id, leave_date, user_id, username, full_name, reason,
                           status, reviewed_by, reviewed_by_name, reviewed_at, created_at
                    FROM leave_requests WHERE id = ?
                    """,
                    (record_id,),
                ).fetchone()
                updated_rec = self._row_to_record(updated_row)
                day_st = self._fetch_day_status(conn, updated_rec.leave_date)
                conn.execute("COMMIT")

                if approve:
                    msg = (
                        f"✅ <b>ĐƠN NGHỈ #{record_id} ĐÃ ĐƯỢC DUYỆT!</b>\n"
                        f"📅 Ngày: <b>{format_date_with_weekday(updated_rec.leave_date)}</b>\n"
                        f"👤 Kỹ thuật: <b>{updated_rec.full_name}</b> (🆔 <code>{updated_rec.user_id}</code>)\n"
                        f"👑 Người duyệt: <b>{reviewer_name}</b> (🆔 <code>{reviewer_id}</code>)"
                    )
                else:
                    msg = (
                        f"❌ <b>ĐƠN NGHỈ #{record_id} ĐÃ BỊ TỪ CHỐI</b>\n"
                        f"📅 Ngày: <b>{format_date_with_weekday(updated_rec.leave_date)}</b>\n"
                        f"👤 Kỹ thuật: <b>{updated_rec.full_name}</b> (🆔 <code>{updated_rec.user_id}</code>)\n"
                        f"👑 Người xử lý: <b>{reviewer_name}</b> (🆔 <code>{reviewer_id}</code>)\n"
                        f"🔓 Suất nghỉ của ngày này đã được mở lại cho team."
                    )
                return ActionResult(
                    ok=True, message=msg, status=day_st, record_id=record_id, record=updated_rec
                )
            except Exception:
                conn.execute("ROLLBACK")
                raise

    def cancel_leave_by_user(
        self, d: date, user_id: int, today_override: date | None = None
    ) -> ActionResult:
        ref_today = today_override or self.today()
        if d < ref_today:
            return ActionResult(
                ok=False,
                message=f"⚠️ Không thể hủy đơn nghỉ của ngày đã qua ({format_date_vi(d)}).",
            )
        with self._connect() as conn:
            cur = conn.execute(
                "DELETE FROM leave_requests WHERE leave_date = ? AND user_id = ? AND status IN ('PENDING', 'APPROVED')",
                (d.isoformat(), user_id),
            )
            if cur.rowcount == 0:
                return ActionResult(
                    ok=False,
                    message=f"⚠️ Bạn không có đơn đăng ký nghỉ nào vào ngày {format_date_vi(d)}.",
                )
            updated = self._fetch_day_status(conn, d)
        return ActionResult(
            ok=True,
            message=f"✅ Đã hủy đơn nghỉ ngày <b>{format_date_with_weekday(d)}</b>. Suất nghỉ đã được mở lại cho team!",
            status=updated,
        )

    def cancel_leave_by_id(self, record_id: int) -> ActionResult:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT id, leave_date, user_id, username, full_name, reason,
                       status, reviewed_by, reviewed_by_name, reviewed_at, created_at
                FROM leave_requests WHERE id = ?
                """,
                (record_id,),
            ).fetchone()
            if not row:
                return ActionResult(ok=False, message=f"⚠️ Không tìm thấy mã đơn #{record_id}.")
            rec = self._row_to_record(row)
            conn.execute("DELETE FROM leave_requests WHERE id = ?", (record_id,))
        return ActionResult(
            ok=True,
            message=f"🗑️ Đã hủy đơn <b>#{rec.id}</b> của <b>{rec.full_name}</b> (ID: <code>{rec.user_id}</code>) vào ngày <b>{format_date_with_weekday(rec.leave_date)}</b>.",
        )

    # ==================== LOOKUP & REPORTS ====================
    def get_pending_leaves(self, from_date: date | None = None) -> list[LeaveRecord]:
        start = (from_date or self.today()).isoformat()
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT id, leave_date, user_id, username, full_name, reason,
                       status, reviewed_by, reviewed_by_name, reviewed_at, created_at
                FROM leave_requests
                WHERE status = 'PENDING' AND leave_date >= ?
                ORDER BY leave_date ASC, id ASC
                """,
                (start,),
            ).fetchall()
        return [self._row_to_record(r) for r in rows]

    def get_user_upcoming_leaves(
        self, user_id: int, from_date: date | None = None
    ) -> list[LeaveRecord]:
        start = (from_date or self.today()).isoformat()
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT id, leave_date, user_id, username, full_name, reason,
                       status, reviewed_by, reviewed_by_name, reviewed_at, created_at
                FROM leave_requests
                WHERE user_id = ? AND leave_date >= ? AND status IN ('PENDING', 'APPROVED')
                ORDER BY leave_date ASC
                """,
                (user_id, start),
            ).fetchall()
        return [self._row_to_record(r) for r in rows]

    def get_upcoming_restricted_days(
        self, count: int = 8, from_date: date | None = None
    ) -> list[DaySlotStatus]:
        start = from_date or self.today()
        results: list[DaySlotStatus] = []
        with self._connect() as conn:
            cur = start
            for _ in range(90):
                is_restricted, _, _ = self.classify_date(cur, conn=conn)
                if is_restricted:
                    results.append(self._fetch_day_status(conn, cur))
                    if len(results) >= count:
                        break
                cur += timedelta(days=1)
        return results

    def get_leaves_in_range(self, start_date: date, end_date: date) -> list[LeaveRecord]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT id, leave_date, user_id, username, full_name, reason,
                       status, reviewed_by, reviewed_by_name, reviewed_at, created_at
                FROM leave_requests
                WHERE leave_date >= ? AND leave_date <= ? AND status IN ('PENDING', 'APPROVED')
                ORDER BY leave_date ASC, id ASC
                """,
                (start_date.isoformat(), end_date.isoformat()),
            ).fetchall()
        return [self._row_to_record(r) for r in rows]
