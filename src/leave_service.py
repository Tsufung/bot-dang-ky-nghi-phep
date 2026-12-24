from __future__ import annotations

from contextlib import contextmanager
import html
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
LEAVE_TYPE_LABELS: dict[str, str] = {
    "FULL": "Cả ngày (1 ngày)",
    "HALF_AM": "Nửa ngày (Buổi sáng)",
    "HALF_PM": "Nửa ngày (Buổi chiều)",
    "EARLY_LEAVE": "Xin về sớm",
}


def format_leave_type(leave_type: str, early_time: str = "") -> str:
    label = LEAVE_TYPE_LABELS.get(leave_type, "Cả ngày (1 ngày)")
    if leave_type == "EARLY_LEAVE" and early_time:
        return f"{label} ({early_time})"
    return label


@dataclass(frozen=True)
class MemberProfile:
    user_id: int
    username: str
    telegram_name: str
    official_name: str
    role: str  # 'OWNER' | 'LEADER' | 'MEMBER'
    allow_dm: bool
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
    leave_type: str  # 'FULL' | 'HALF_AM' | 'HALF_PM' | 'EARLY_LEAVE'
    batch_id: str
    status: str  # 'PENDING' | 'APPROVED' | 'REJECTED'
    reviewed_by: int | None
    reviewed_by_name: str
    reviewed_at: str
    created_at: str
    early_time: str = ""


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
class MonthlyUsage:
    year: int
    month: int
    off_count: int
    early_count: int

    @property
    def total(self) -> int:
        return self.off_count + self.early_count


@dataclass(frozen=True)
class ActionResult:
    ok: bool
    message: str
    status: DaySlotStatus | None = None
    record_id: int | None = None
    record: LeaveRecord | None = None
    batch_id: str | None = None
    records: list[LeaveRecord] | None = None


class LeaveService:
    """Quản lý đăng ký nghỉ phép, duyệt đơn, phân quyền RBAC và log tương tác bằng SQLite."""

    def __init__(
        self,
        db_path: str = "data/leave_bot.db",
        max_slots_restricted: int = 2,
        min_advance_days: int = 3,
        timezone_name: str = "Asia/Ho_Chi_Minh",
        monthly_warning_threshold: int = 3,
    ) -> None:
        self.db_path = db_path
        self.max_slots_restricted = max_slots_restricted
        self.min_advance_days = max(0, min_advance_days)
        self.monthly_warning_threshold = max(1, monthly_warning_threshold)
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
            self._ensure_column(conn, "leave_requests", "leave_type", "TEXT NOT NULL DEFAULT 'FULL'")
            self._ensure_column(conn, "leave_requests", "early_time", "TEXT NOT NULL DEFAULT ''")
            self._ensure_column(conn, "leave_requests", "batch_id", "TEXT NOT NULL DEFAULT ''")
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
                    allow_dm INTEGER NOT NULL DEFAULT 0,
                    interaction_count INTEGER NOT NULL DEFAULT 0,
                    first_seen TEXT NOT NULL,
                    last_seen TEXT NOT NULL
                )
                """
            )
            self._ensure_column(conn, "members", "role", "TEXT NOT NULL DEFAULT 'MEMBER'")
            self._ensure_column(conn, "members", "allow_dm", "INTEGER NOT NULL DEFAULT 0")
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
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS bot_settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                )
                """
            )

    def today(self) -> date:
        return datetime.now(self.tz).date()

    def now_iso(self) -> str:
        return datetime.now(self.tz).strftime("%Y-%m-%d %H:%M:%S")

    def set_setting(self, key: str, value: str) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO bot_settings(key, value) VALUES (?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
                """,
                (key, value),
            )

    def get_setting(self, key: str, default: str = "") -> str:
        with self._connect() as conn:
            row = conn.execute("SELECT value FROM bot_settings WHERE key = ?", (key,)).fetchone()
            return str(row["value"]) if row else default

    # ==================== MEMBER IDENTITY, RBAC & LOGGING ====================
    def _row_to_member(self, row: sqlite3.Row) -> MemberProfile:
        return MemberProfile(
            user_id=int(row["user_id"]),
            username=str(row["username"] or ""),
            telegram_name=str(row["telegram_name"] or ""),
            official_name=str(row["official_name"] or ""),
            role=str(row["role"] or "MEMBER"),
            allow_dm=bool(int(row["allow_dm"] or 0)),
            interaction_count=int(row["interaction_count"] or 0),
            first_seen=str(row["first_seen"]),
            last_seen=str(row["last_seen"]),
        )

    def _select_member_cols(self) -> str:
        return "user_id, username, telegram_name, official_name, role, allow_dm, interaction_count, first_seen, last_seen"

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
            INSERT INTO members(user_id, username, telegram_name, official_name, role, allow_dm, interaction_count, first_seen, last_seen)
            VALUES (?, ?, ?, '', 'MEMBER', 0, ?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                username = excluded.username,
                telegram_name = excluded.telegram_name,
                interaction_count = members.interaction_count + ?,
                last_seen = excluded.last_seen
            """,
            (user_id, clean_username, clean_tg_name, inc, now, now, inc),
        )
        row = conn.execute(
            f"SELECT {self._select_member_cols()} FROM members WHERE user_id = ?",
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
        with self._connect() as conn:
            row = conn.execute("SELECT role FROM members WHERE user_id = ?", (user_id,)).fetchone()
            if row and str(row["role"]) == "OWNER":
                return "OWNER"
            if user_id in env_leader_ids:
                return "LEADER"
            if row and str(row["role"]) in VALID_ROLES:
                return str(row["role"])
        return "MEMBER"

    def has_any_owner(self, owner_ids: set[int]) -> bool:
        if owner_ids:
            return True
        with self._connect() as conn:
            row = conn.execute("SELECT 1 FROM members WHERE role = 'OWNER' LIMIT 1").fetchone()
            return row is not None

    def get_owner_ids(self, owner_ids: set[int]) -> set[int]:
        ids = set(owner_ids)
        with self._connect() as conn:
            rows = conn.execute("SELECT user_id FROM members WHERE role = 'OWNER'").fetchall()
            for r in rows:
                ids.add(int(r["user_id"]))
        return ids

    def claim_initial_owner(
        self, user_id: int, telegram_name: str, username: str, owner_ids: set[int]
    ) -> ActionResult:
        if self.has_any_owner(owner_ids):
            return ActionResult(
                ok=False,
                message="🔒 Bot đã có Chủ Bot (OWNER). Lệnh /claimadmin đã bị khóa!",
            )
        with self._connect() as conn:
            member = self._upsert_member(conn, user_id, telegram_name, username)
            conn.execute("UPDATE members SET role = 'OWNER', allow_dm = 1 WHERE user_id = ?", (user_id,))
        return ActionResult(
            ok=True,
            message=(
                f"👑 <b>ĐÃ KÍCH HOẠT QUYỀN CHỦ BOT (OWNER)!</b>\n"
                f"• Tài khoản: <b>{html.escape(member.display_name)}</b> (ID: <code>{user_id}</code>)\n"
                f"• Bạn đã có toàn quyền chat riêng (DM), phân quyền Leader (<code>/setleader</code>), "
                f"cấp quyền chat riêng (<code>/allowdm</code>) và xem log tương tác (<code>/tuongtac</code>)!"
            ),
        )

    def can_use_dm(self, user_id: int, owner_ids: set[int], env_leader_ids: set[int]) -> bool:
        if self.get_effective_role(user_id, owner_ids, env_leader_ids) in ("OWNER", "LEADER"):
            return True
        with self._connect() as conn:
            row = conn.execute("SELECT allow_dm FROM members WHERE user_id = ?", (user_id,)).fetchone()
            return bool(row and int(row["allow_dm"] or 0) == 1)

    def set_member_dm_permission(
        self, user_id: int, allow: bool, fallback_name: str = ""
    ) -> ActionResult:
        now = self.now_iso()
        clean_name = (fallback_name or "").strip() or f"User {user_id}"
        val = 1 if allow else 0
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO members(user_id, username, telegram_name, official_name, role, allow_dm, interaction_count, first_seen, last_seen)
                VALUES (?, '', ?, '', 'MEMBER', ?, 0, ?, ?)
                ON CONFLICT(user_id) DO UPDATE SET allow_dm = excluded.allow_dm, last_seen = excluded.last_seen
                """,
                (user_id, clean_name, val, now, now),
            )
            row = conn.execute(
                f"SELECT {self._select_member_cols()} FROM members WHERE user_id = ?",
                (user_id,),
            ).fetchone()
            member = self._row_to_member(row)
        status_txt = "💬 ĐƯỢC PHÉP CHAT RIÊNG (DM)" if allow else "🚫 ĐÃ CHẶN CHAT RIÊNG (Chỉ dùng trong Group)"
        return ActionResult(
            ok=True,
            message=f"✅ Đã cập nhật quyền chat riêng cho <b>{html.escape(member.display_name)}</b> (ID: <code>{user_id}</code>) → <b>{status_txt}</b>.",
        )

    def list_dm_allowed_members(self, owner_ids: set[int]) -> list[MemberProfile]:
        members = self.list_members()
        return [m for m in members if m.allow_dm or m.role == "OWNER" or m.user_id in owner_ids]

    def set_member_role(self, user_id: int, role: str, fallback_name: str = "") -> ActionResult:
        role_up = role.upper()
        if role_up not in ("LEADER", "MEMBER"):
            return ActionResult(ok=False, message="⚠️ Vai trò không hợp lệ (chỉ LEADER hoặc MEMBER).")
        now = self.now_iso()
        clean_name = (fallback_name or "").strip() or f"User {user_id}"
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO members(user_id, username, telegram_name, official_name, role, allow_dm, interaction_count, first_seen, last_seen)
                VALUES (?, '', ?, '', ?, 0, 0, ?, ?)
                ON CONFLICT(user_id) DO UPDATE SET role = excluded.role, last_seen = excluded.last_seen
                """,
                (user_id, clean_name, role_up, now, now),
            )
            row = conn.execute(
                f"SELECT {self._select_member_cols()} FROM members WHERE user_id = ?",
                (user_id,),
            ).fetchone()
            member = self._row_to_member(row)
        label = "👑 LEADER (Có quyền duyệt/từ chối đơn nghỉ)" if role_up == "LEADER" else "🛠️ MEMBER (Kỹ thuật viên)"
        return ActionResult(
            ok=True,
            message=f"✅ Đã cập nhật phân quyền cho <b>{html.escape(member.display_name)}</b> (ID: <code>{user_id}</code>) → <b>{label}</b>.",
        )

    def set_member_official_name(self, user_id: int, official_name: str) -> ActionResult:
        clean = (official_name or "").strip()[:60]
        if not clean:
            return ActionResult(ok=False, message="⚠️ Tên chính thức không được để trống.")
        now = self.now_iso()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO members(user_id, username, telegram_name, official_name, role, allow_dm, interaction_count, first_seen, last_seen)
                VALUES (?, '', ?, ?, 'MEMBER', 0, 0, ?, ?)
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
            message=f"✅ Đã khóa tên chính thức cho ID <code>{user_id}</code>: <b>{html.escape(clean)}</b>.",
        )

    def list_members(self) -> list[MemberProfile]:
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT {self._select_member_cols()} FROM members ORDER BY last_seen DESC"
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
            role = "OWNER" if (uid in owner_ids or (m and m.role == "OWNER")) else "LEADER"
            name = m.display_name if m else f"User {uid}"
            uname = m.username if m else ""
            out.append((uid, name, uname, role))
        out.sort(key=lambda x: (0 if x[3] == "OWNER" else 1, x[0]))
        return out

    def get_member_detail(self, user_id: int) -> MemberDetail | None:
        with self._connect() as conn:
            row = conn.execute(
                f"SELECT {self._select_member_cols()} FROM members WHERE user_id = ?",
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
            message=f"✅ Đã thêm ngày lễ <b>{format_date_with_weekday(d)}</b>: {html.escape(clean_name)} (giới hạn tối đa {self.max_slots_restricted} suất nghỉ).",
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
            leave_type=str(row["leave_type"] or "FULL"),
            early_time=str(row["early_time"] or ""),
            batch_id=str(row["batch_id"] or ""),
            status=str(row["status"] or "PENDING"),
            reviewed_by=int(row["reviewed_by"]) if row["reviewed_by"] is not None else None,
            reviewed_by_name=str(row["reviewed_by_name"] or ""),
            reviewed_at=str(row["reviewed_at"] or ""),
            created_at=str(row["created_at"]),
        )

    def _select_leave_cols(self) -> str:
        return (
            "id, leave_date, user_id, username, full_name, reason, "
            "leave_type, early_time, batch_id, status, reviewed_by, reviewed_by_name, reviewed_at, created_at"
        )

    def _fetch_day_status(self, conn: sqlite3.Connection, d: date) -> DaySlotStatus:
        is_restricted, label, max_slots = self.classify_date(d, conn=conn)
        rows = conn.execute(
            f"""
            SELECT {self._select_leave_cols()}
            FROM leave_requests
            WHERE leave_date = ? AND status IN ('PENDING', 'APPROVED') AND leave_type != 'EARLY_LEAVE'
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

    def _fetch_monthly_usage(
        self, conn: sqlite3.Connection, user_id: int, year: int, month: int
    ) -> MonthlyUsage:
        prefix = f"{year:04d}-{month:02d}-%"
        row = conn.execute(
            """
            SELECT
                SUM(CASE WHEN leave_type != 'EARLY_LEAVE' THEN 1 ELSE 0 END) AS off_cnt,
                SUM(CASE WHEN leave_type = 'EARLY_LEAVE' THEN 1 ELSE 0 END) AS early_cnt
            FROM leave_requests
            WHERE user_id = ? AND leave_date LIKE ? AND status IN ('PENDING', 'APPROVED')
            """,
            (user_id, prefix),
        ).fetchone()
        return MonthlyUsage(
            year=year,
            month=month,
            off_count=int(row["off_cnt"] or 0) if row else 0,
            early_count=int(row["early_cnt"] or 0) if row else 0,
        )

    def get_monthly_usage(self, user_id: int, ref_date: date | None = None) -> MonthlyUsage:
        d = ref_date or self.today()
        with self._connect() as conn:
            return self._fetch_monthly_usage(conn, user_id, d.year, d.month)

    def format_monthly_warning(self, usage: MonthlyUsage) -> str:
        if usage.total < self.monthly_warning_threshold:
            return ""
        return (
            f"\n\n⚠️ <b>CẢNH BÁO TẦN SUẤT THÁNG {usage.month:02d}/{usage.year}!</b>\n"
            f"• Thành viên đã đăng ký <b>{usage.total} lần</b> trong tháng "
            f"(Nghỉ phép: <b>{usage.off_count}</b> • Về sớm: <b>{usage.early_count}</b>) "
            f"— đạt/vượt ngưỡng cảnh báo <b>{self.monthly_warning_threshold} lần/tháng</b>."
        )

    # ==================== REGISTRATION & LEADER APPROVAL ====================
    def register_leave(
        self,
        d: date,
        user_id: int,
        full_name: str,
        username: str = "",
        reason: str = "",
        leave_type: str = "FULL",
        today_override: date | None = None,
    ) -> ActionResult:
        return self.register_leave_range(
            start_date=d,
            num_days=1,
            user_id=user_id,
            full_name=full_name,
            username=username,
            reason=reason,
            leave_type=leave_type,
            today_override=today_override,
        )

    def register_leave_range(
        self,
        start_date: date,
        num_days: int,
        user_id: int,
        full_name: str,
        username: str = "",
        reason: str = "",
        leave_type: str = "FULL",
        today_override: date | None = None,
    ) -> ActionResult:
        if num_days < 1 or num_days > 14:
            return ActionResult(ok=False, message="⚠️ Số ngày nghỉ hợp lệ từ 1 đến 14 ngày.")
        target_dates = [start_date + timedelta(days=i) for i in range(num_days)]
        return self.register_leave_dates(
            dates=target_dates,
            user_id=user_id,
            full_name=full_name,
            username=username,
            reason=reason,
            leave_type=leave_type,
            today_override=today_override,
        )

    def register_leave_dates(
        self,
        dates: list[date],
        user_id: int,
        full_name: str,
        username: str = "",
        reason: str = "",
        leave_type: str = "FULL",
        today_override: date | None = None,
    ) -> ActionResult:
        """Đăng ký nghỉ cho 1 hoặc nhiều ngày bất kỳ (liên tiếp hoặc rời rạc) trong 1 đơn."""
        ref_today = today_override or self.today()
        target_dates = sorted(set(dates))
        num_days = len(target_dates)
        if num_days < 1 or num_days > 14:
            return ActionResult(ok=False, message="⚠️ Số ngày nghỉ hợp lệ từ 1 đến 14 ngày.")

        start_date = target_dates[0]
        if start_date < ref_today:
            return ActionResult(
                ok=False,
                message=f"❌ Không thể đăng ký ngày trong quá khứ ({format_date_vi(start_date)}).",
            )

        clean_type = leave_type if (num_days == 1 and leave_type in LEAVE_TYPE_LABELS) else "FULL"
        clean_name = (full_name or "").strip() or f"User {user_id}"
        clean_reason = (reason or "").strip()[:160]

        with self._connect() as conn:
            try:
                conn.execute("BEGIN IMMEDIATE")
                member = self._upsert_member(conn, user_id, clean_name, username)
                verified_name = member.display_name

                # Validate ALL days in range atomically before inserting!
                for d in target_dates:
                    st = self._fetch_day_status(conn, d)
                    days_ahead = (d - ref_today).days
                    if st.is_restricted and days_ahead < self.min_advance_days:
                        conn.execute("ROLLBACK")
                        earliest = ref_today + timedelta(days=self.min_advance_days)
                        return ActionResult(
                            ok=False,
                            message=(
                                f"⏳ <b>CHƯA ĐỦ THỜI GIAN ĐĂNG KÝ SỚM!</b>\n"
                                f"• Quy định: <b>Thứ 2, Thứ 6 & Ngày lễ</b> phải đăng ký trước ít nhất <b>{self.min_advance_days} ngày</b> "
                                f"(Thứ 3, Thứ 4, Thứ 5 và ngày thường không ràng buộc).\n"
                                f"• Ngày bị vướng: <b>{format_date_with_weekday(d)}</b> — {st.restriction_label} (chỉ còn {days_ahead} ngày).\n"
                                f"• Ngày sớm nhất có thể đăng ký cho Thứ 2/Thứ 6/Lễ hôm nay: <b>{format_date_with_weekday(earliest)}</b>."
                            ),
                            status=st,
                        )
                    if any(rec.user_id == user_id for rec in st.booked):
                        conn.execute("ROLLBACK")
                        return ActionResult(
                            ok=False,
                            message=(
                                f"ℹ️ Tài khoản <b>{html.escape(verified_name)}</b> "
                                f"đã có đơn nghỉ ngày <b>{format_date_with_weekday(d)}</b> rồi."
                            ),
                            status=st,
                        )
                    if st.is_full:
                        conn.execute("ROLLBACK")
                        holders = ", ".join(html.escape(rec.full_name) for rec in st.booked)
                        return ActionResult(
                            ok=False,
                            message=(
                                f"🚫 <b>ĐÃ ĐỦ SUẤT NGHỈ ({st.used_slots}/{st.max_slots})!</b>\n"
                                f"📅 Ngày bị vướng: <b>{format_date_with_weekday(d)}</b> — {html.escape(st.restriction_label)}\n"
                                f"👥 Đang giữ suất: {holders}\n\n"
                                f"Vui lòng chọn ngày khác hoặc trao đổi với Leader."
                            ),
                            status=st,
                        )

                now = self.now_iso()
                batch_id = f"B{user_id}_{start_date.strftime('%Y%m%d')}_{num_days}" if num_days > 1 else ""
                inserted: list[LeaveRecord] = []
                for d in target_dates:
                    conn.execute(
                        "DELETE FROM leave_requests WHERE leave_date = ? AND user_id = ? AND status = 'REJECTED'",
                        (d.isoformat(), user_id),
                    )
                    cur = conn.execute(
                        """
                        INSERT INTO leave_requests(
                            leave_date, user_id, username, full_name, reason, leave_type, batch_id, status, created_at
                        )
                        VALUES (?, ?, ?, ?, ?, ?, ?, 'PENDING', ?)
                        """,
                        (d.isoformat(), user_id, username or "", verified_name, clean_reason, clean_type, batch_id, now),
                    )
                    rid = int(cur.lastrowid)
                    rec_row = conn.execute(
                        f"SELECT {self._select_leave_cols()} FROM leave_requests WHERE id = ?",
                        (rid,),
                    ).fetchone()
                    inserted.append(self._row_to_record(rec_row))

                first_status = self._fetch_day_status(conn, start_date)
                touched_months = sorted({(d.year, d.month) for d in target_dates})
                warnings = "".join(
                    self.format_monthly_warning(self._fetch_monthly_usage(conn, user_id, y, m))
                    for y, m in touched_months
                )
                conn.execute("COMMIT")

                first_rec = inserted[0]
                safe_name = html.escape(verified_name)
                reason_line = f"\n📝 Lý do: <i>{html.escape(clean_reason)}</i>" if clean_reason else ""
                if num_days == 1:
                    slot_info = (
                        f"{first_status.used_slots}/{first_status.max_slots} suất"
                        if first_status.max_slots is not None
                        else f"{first_status.used_slots} người (ngày thường)"
                    )
                    msg = (
                        f"⏳ <b>ĐÃ GỬI ĐƠN NGHỈ #{first_rec.id} — CHỜ LEADER DUYỆT</b>\n"
                        f"📅 Ngày: <b>{format_date_with_weekday(start_date)}</b>\n"
                        f"⏰ Hình thức: <b>{format_leave_type(clean_type)}</b>\n"
                        f"🏷️ Loại ngày: {html.escape(first_status.restriction_label)}\n"
                        f"👤 Kỹ thuật: <b>{safe_name}</b>{reason_line}\n"
                        f"📊 Trạng thái slot: <b>{slot_info}</b>"
                    )
                else:
                    ids_str = ", ".join(f"#{r.id}" for r in inserted)
                    dates_list_str = ", ".join(format_date_with_weekday(d) for d in target_dates)
                    msg = (
                        f"⏳ <b>ĐÃ GỬI ĐƠN NGHỈ NHIỀU NGÀY ({num_days} ngày) — CHỜ LEADER DUYỆT</b>\n"
                        f"📆 Các ngày nghỉ: <b>{dates_list_str}</b>\n"
                        f"⏰ Hình thức: <b>Nghỉ {num_days} ngày</b> ({ids_str})\n"
                        f"👤 Kỹ thuật: <b>{safe_name}</b>{reason_line}"
                    )
                msg += warnings
                return ActionResult(
                    ok=True,
                    message=msg,
                    status=first_status,
                    record_id=first_rec.id,
                    record=first_rec,
                    batch_id=batch_id or None,
                    records=inserted,
                )
            except Exception:
                conn.execute("ROLLBACK")
                raise

    def validate_leave_selection(
        self,
        start_date: date,
        num_days: int,
        user_id: int,
        today_override: date | None = None,
    ) -> tuple[bool, str]:
        """Kiểm tra nhanh điều kiện chọn ngày trên lịch trước khi sang bước chọn lý do."""
        ref_today = today_override or self.today()
        if start_date < ref_today:
            return False, f"Không thể chọn ngày trong quá khứ ({format_date_vi(start_date)})."
        target_dates = [start_date + timedelta(days=i) for i in range(max(1, num_days))]
        with self._connect() as conn:
            for d in target_dates:
                st = self._fetch_day_status(conn, d)
                days_ahead = (d - ref_today).days
                if st.is_restricted and days_ahead < self.min_advance_days:
                    return (
                        False,
                        f"Ngày {format_date_with_weekday(d)} ({st.restriction_label}) phải đăng ký trước ít nhất {self.min_advance_days} ngày (hiện chỉ còn {days_ahead} ngày)!",
                    )
                if any(rec.user_id == user_id for rec in st.booked):
                    return False, f"Bạn đã có đơn nghỉ vào ngày {format_date_vi(d)} rồi!"
                if st.is_full:
                    return (
                        False,
                        f"Ngày {format_date_with_weekday(d)} đã đủ {st.used_slots}/{st.max_slots} suất nghỉ!",
                    )
        return True, ""

    def register_early_leave(
        self,
        d: date,
        early_time: str,
        user_id: int,
        full_name: str,
        username: str = "",
        reason: str = "",
        today_override: date | None = None,
    ) -> ActionResult:
        """Đăng ký xin phép về sớm (cho phép đăng ký trong ngày, không tính vào giới hạn 2 suất nghỉ)."""
        ref_today = today_override or self.today()
        if d < ref_today:
            return ActionResult(
                ok=False,
                message=f"❌ Không thể đăng ký xin về sớm cho ngày đã qua ({format_date_vi(d)}).",
            )

        clean_time = (early_time or "").strip()[:10]
        if not clean_time:
            return ActionResult(ok=False, message="⚠️ Vui lòng nhập giờ xin về sớm (ví dụ: 16:00).")

        clean_name = (full_name or "").strip() or f"User {user_id}"
        clean_reason = (reason or "").strip()[:160]

        with self._connect() as conn:
            try:
                conn.execute("BEGIN IMMEDIATE")
                member = self._upsert_member(conn, user_id, clean_name, username)
                verified_name = member.display_name

                existing = conn.execute(
                    f"""
                    SELECT {self._select_leave_cols()}
                    FROM leave_requests
                    WHERE leave_date = ? AND user_id = ? AND status IN ('PENDING', 'APPROVED')
                    """,
                    (d.isoformat(), user_id),
                ).fetchone()
                if existing:
                    ex_rec = self._row_to_record(existing)
                    conn.execute("ROLLBACK")
                    return ActionResult(
                        ok=False,
                        message=(
                            f"ℹ️ Tài khoản <b>{html.escape(verified_name)}</b> "
                            f"đã có đơn <b>{format_leave_type(ex_rec.leave_type, ex_rec.early_time)}</b> "
                            f"vào ngày <b>{format_date_with_weekday(d)}</b> rồi."
                        ),
                    )

                conn.execute(
                    "DELETE FROM leave_requests WHERE leave_date = ? AND user_id = ? AND status = 'REJECTED'",
                    (d.isoformat(), user_id),
                )
                now = self.now_iso()
                cur = conn.execute(
                    """
                    INSERT INTO leave_requests(
                        leave_date, user_id, username, full_name, reason, leave_type, early_time, batch_id, status, created_at
                    )
                    VALUES (?, ?, ?, ?, ?, 'EARLY_LEAVE', ?, '', 'PENDING', ?)
                    """,
                    (d.isoformat(), user_id, username or "", verified_name, clean_reason, clean_time, now),
                )
                rid = int(cur.lastrowid)
                rec_row = conn.execute(
                    f"SELECT {self._select_leave_cols()} FROM leave_requests WHERE id = ?",
                    (rid,),
                ).fetchone()
                rec = self._row_to_record(rec_row)
                monthly_warning = self.format_monthly_warning(
                    self._fetch_monthly_usage(conn, user_id, d.year, d.month)
                )
                conn.execute("COMMIT")

                reason_line = f"\n📝 Lý do: <i>{html.escape(clean_reason)}</i>" if clean_reason else ""
                msg = (
                    f"⏳ <b>ĐÃ GỬI ĐƠN XIN VỀ SỚM #{rec.id} — CHỜ LEADER DUYỆT</b>\n"
                    f"📅 Ngày: <b>{format_date_with_weekday(d)}</b>\n"
                    f"🏃 Giờ xin về sớm: <b>{html.escape(clean_time)}</b>\n"
                    f"👤 Kỹ thuật: <b>{html.escape(verified_name)}</b>{reason_line}"
                    f"{monthly_warning}"
                )
                return ActionResult(
                    ok=True,
                    message=msg,
                    record_id=rec.id,
                    record=rec,
                    records=[rec],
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
                    f"SELECT {self._select_leave_cols()} FROM leave_requests WHERE id = ?",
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
                        message=f"ℹ️ Đơn #{record_id} đã được xử lý trước đó ({st_vi} bởi {html.escape(rec.reviewed_by_name)}).",
                        record=rec,
                    )

                now = self.now_iso()
                # If part of a multi-day batch, approve/reject the entire batch atomically!
                if rec.batch_id:
                    conn.execute(
                        """
                        UPDATE leave_requests
                        SET status = ?, reviewed_by = ?, reviewed_by_name = ?, reviewed_at = ?
                        WHERE batch_id = ? AND status = 'PENDING'
                        """,
                        (new_status, reviewer_id, reviewer_name, now, rec.batch_id),
                    )
                    batch_rows = conn.execute(
                        f"SELECT {self._select_leave_cols()} FROM leave_requests WHERE batch_id = ? ORDER BY leave_date ASC",
                        (rec.batch_id,),
                    ).fetchall()
                    updated_recs = [self._row_to_record(r) for r in batch_rows]
                else:
                    conn.execute(
                        """
                        UPDATE leave_requests
                        SET status = ?, reviewed_by = ?, reviewed_by_name = ?, reviewed_at = ?
                        WHERE id = ?
                        """,
                        (new_status, reviewer_id, reviewer_name, now, record_id),
                    )
                    updated_row = conn.execute(
                        f"SELECT {self._select_leave_cols()} FROM leave_requests WHERE id = ?",
                        (record_id,),
                    ).fetchone()
                    updated_recs = [self._row_to_record(updated_row)]

                updated_rec = updated_recs[0]
                day_st = self._fetch_day_status(conn, updated_rec.leave_date)
                monthly_warning = ""
                if approve:
                    touched_months = sorted({(r.leave_date.year, r.leave_date.month) for r in updated_recs})
                    monthly_warning = "".join(
                        self.format_monthly_warning(self._fetch_monthly_usage(conn, updated_rec.user_id, y, m))
                        for y, m in touched_months
                    )
                conn.execute("COMMIT")

                if len(updated_recs) > 1:
                    date_summary = (
                        f"Từ <b>{format_date_with_weekday(updated_recs[0].leave_date)}</b> "
                        f"đến <b>{format_date_with_weekday(updated_recs[-1].leave_date)}</b> ({len(updated_recs)} ngày)"
                    )
                else:
                    date_summary = (
                        f"<b>{format_date_with_weekday(updated_rec.leave_date)}</b> "
                        f"({format_leave_type(updated_rec.leave_type, updated_rec.early_time)})"
                    )

                is_early = updated_rec.leave_type == "EARLY_LEAVE"
                doc_title = "ĐƠN XIN VỀ SỚM" if is_early else "ĐƠN NGHỈ"
                if approve:
                    msg = (
                        f"✅ <b>{doc_title} #{record_id} ĐÃ ĐƯỢC DUYỆT!</b>\n"
                        f"📅 Thời gian: {date_summary}\n"
                        f"👤 Kỹ thuật: <b>{html.escape(updated_rec.full_name)}</b>\n"
                        f"👑 Người duyệt: <b>{html.escape(reviewer_name)}</b>"
                        f"{monthly_warning}"
                    )
                else:
                    freed_line = "" if is_early else "\n🔓 Suất nghỉ đã được mở lại cho team."
                    msg = (
                        f"❌ <b>{doc_title} #{record_id} ĐÃ BỊ TỪ CHỐI</b>\n"
                        f"📅 Thời gian: {date_summary}\n"
                        f"👤 Kỹ thuật: <b>{html.escape(updated_rec.full_name)}</b>\n"
                        f"👑 Người xử lý: <b>{html.escape(reviewer_name)}</b>{freed_line}"
                    )
                return ActionResult(
                    ok=True,
                    message=msg,
                    status=day_st,
                    record_id=record_id,
                    record=updated_rec,
                    records=updated_recs,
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
                f"SELECT {self._select_leave_cols()} FROM leave_requests WHERE id = ?",
                (record_id,),
            ).fetchone()
            if not row:
                return ActionResult(ok=False, message=f"⚠️ Không tìm thấy mã đơn #{record_id}.")
            rec = self._row_to_record(row)
            conn.execute("DELETE FROM leave_requests WHERE id = ?", (record_id,))
        return ActionResult(
            ok=True,
            message=f"🗑️ Đã hủy đơn <b>#{rec.id}</b> của <b>{html.escape(rec.full_name)}</b> vào ngày <b>{format_date_with_weekday(rec.leave_date)}</b>.",
        )

    # ==================== LOOKUP & REPORTS ====================
    def get_pending_leaves(self, from_date: date | None = None) -> list[LeaveRecord]:
        start = (from_date or self.today()).isoformat()
        with self._connect() as conn:
            rows = conn.execute(
                f"""
                SELECT {self._select_leave_cols()}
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
                f"""
                SELECT {self._select_leave_cols()}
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
                f"""
                SELECT {self._select_leave_cols()}
                FROM leave_requests
                WHERE leave_date >= ? AND leave_date <= ? AND status IN ('PENDING', 'APPROVED')
                ORDER BY leave_date ASC, id ASC
                """,
                (start_date.isoformat(), end_date.isoformat()),
            ).fetchall()
        return [self._row_to_record(r) for r in rows]
