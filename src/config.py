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


def load_config() -> BotConfig:
    return BotConfig(
        bot_token=os.getenv("TELEGRAM_BOT_TOKEN", "").strip(),
        owner_ids=_parse_int_set(os.getenv("OWNER_IDS", "")),
        leader_ids=_parse_int_set(os.getenv("LEADER_IDS", "")),
        allowed_group_ids=_parse_int_set(os.getenv("ALLOWED_GROUP_IDS", "")),
        max_slots_restricted=max(1, int(os.getenv("MAX_SLOTS_RESTRICTED", "2"))),
        min_advance_days=max(0, int(os.getenv("MIN_ADVANCE_DAYS", "3"))),
        db_path=os.getenv("DB_PATH", "data/leave_bot.db").strip(),
        timezone=os.getenv("TIMEZONE", "Asia/Ho_Chi_Minh").strip(),
    )
