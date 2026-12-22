from __future__ import annotations

import os
import sys
import time

from .config import load_config


def main() -> int:
    cfg = load_config()
    hb = cfg.heartbeat_path
    if not hb or not os.path.exists(hb):
        print(f"UNHEALTHY: missing heartbeat file {hb}")
        return 1
    try:
        with open(hb, "r", encoding="utf-8") as f:
            ts = float(f.read().strip())
    except Exception as exc:
        print(f"UNHEALTHY: invalid heartbeat ({exc})")
        return 1

    age = time.time() - ts
    if age > 210.0:
        print(f"UNHEALTHY: heartbeat stale ({age:.1f}s > 210s)")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
