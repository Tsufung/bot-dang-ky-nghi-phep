from __future__ import annotations

import os
from dataclasses import dataclass
from dotenv import load_dotenv

load_dotenv()


def _parse_int_set(raw: str) -> set[int]:
    result: set[int] = set()
    for part in (raw or "").split(","):
        part = part.strip()
        if part and (part.isdigit() or (part.startswith("-") and part[1:].isdigit())):
            result.add(int(part))
    return result


@dataclass(frozen=True)
class BotConfig:
    bot_token: str
    owner_ids: set[int]
    leader_ids: set[int]
    allowed_group_ids: set[int]
    max_slots_restricted: int
    min_advance_days: int
    db_path: str
    timezone: str
    monthly_warning_threshold: int = 3
    log_file_path: str = ""
    heartbeat_path: str = ""
    admin_log_bot_token: str = ""
    admin_log_chat_ids: set[int] = frozenset()  # type: ignore[assignment]


def load_config() -> BotConfig:
    db_path = os.getenv("DB_PATH", "data/leave_bot.db").strip()
    data_dir = os.path.dirname(db_path) or "data"
    default_log = os.path.join(data_dir, "logs", "leave_bot.log")
    default_hb = os.path.join(data_dir, "heartbeat.ts")
    return BotConfig(
        bot_token=os.getenv("TELEGRAM_BOT_TOKEN", "").strip(),
        owner_ids=_parse_int_set(os.getenv("OWNER_IDS", "")),
        leader_ids=_parse_int_set(os.getenv("LEADER_IDS", "")),
        allowed_group_ids=_parse_int_set(os.getenv("ALLOWED_GROUP_IDS", "")),
        max_slots_restricted=max(1, int(os.getenv("MAX_SLOTS_RESTRICTED", "2"))),
        min_advance_days=max(0, int(os.getenv("MIN_ADVANCE_DAYS", "3"))),
        db_path=db_path,
        timezone=os.getenv("TIMEZONE", "Asia/Ho_Chi_Minh").strip(),
        monthly_warning_threshold=max(1, int(os.getenv("MONTHLY_WARNING_THRESHOLD", "3"))),
        log_file_path=os.getenv("LOG_FILE_PATH", "").strip() or default_log,
        heartbeat_path=os.getenv("HEARTBEAT_PATH", "").strip() or default_hb,
        admin_log_bot_token=os.getenv("ADMIN_LOG_BOT_TOKEN", "").strip(),
        admin_log_chat_ids=_parse_int_set(os.getenv("ADMIN_LOG_CHAT_IDS", "")),
    )
