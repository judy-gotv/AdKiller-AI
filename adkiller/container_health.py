"""Container-local readiness check. It never reads or prints the Bot token."""

from __future__ import annotations

import json
import os
import re
import sqlite3
import time
from contextlib import closing
from pathlib import Path

HEARTBEAT = Path("/tmp/adkiller-health.json")
HEARTBEAT_MAX_AGE = 75
TELEGRAM_MAX_AGE = 180
_TRANSIENT_FILESYSTEMS = {"tmpfs", "ramfs", "devtmpfs", "proc", "sysfs", "devpts", "cgroup", "cgroup2"}


def _unescape_mount(raw: str) -> str:
    return re.sub(r"\\([0-7]{3})", lambda m: chr(int(m[1], 8)), raw)


def persistent_mount(path: Path, mountinfo: str | None = None) -> bool | None:
    """Check for a separate non-volatile mount; None means the platform cannot tell."""
    if mountinfo is None:
        try:
            mountinfo = Path("/proc/self/mountinfo").read_text()
        except OSError:
            return None
    try:
        target = path.resolve()
    except (OSError, RuntimeError):
        return False
    matches = []
    for line in mountinfo.splitlines():
        left, sep, right = line.partition(" - ")
        parts, fs = left.split(), right.split()
        if not sep or len(parts) < 5 or not fs:
            continue
        mount = Path(_unescape_mount(parts[4]))
        if mount == Path("/") or not mount.is_absolute() or not target.is_relative_to(mount):
            continue
        matches.append((len(mount.parts), fs[0]))
    return bool(matches and max(matches)[1] not in _TRANSIENT_FILESYSTEMS)


def read_sqlite(db_path: Path, *, full: bool = False) -> bool:
    """Bounded read-only probe; opening a missing SQLite path must not create it."""
    try:
        with closing(sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True, timeout=1)) as conn:
            conn.execute("SELECT chat_id FROM group_settings LIMIT 1").fetchone()
            if full:
                deadline = time.monotonic() + 5
                conn.set_progress_handler(lambda: int(time.monotonic() > deadline), 1000)
                return conn.execute("PRAGMA quick_check(1)").fetchone() == ("ok",)
            return True
    except (sqlite3.Error, OSError, RuntimeError, ValueError):
        return False


def process_generation(pid: int) -> int | None:
    """Linux boot-time start tick; PID 1 can be reused after container restart."""
    try:
        proc_stat = Path(f"/proc/{pid}/stat").read_text()
        # comm can contain spaces or ')' so split only after its final ')'.
        tail = proc_stat.rsplit(")", 1)[1].split()
        generation = int(tail[19])  # starttime is field 22; tail starts at field 3
        return generation if generation >= 0 and tail[0] != "Z" else None
    except (OSError, IndexError, ValueError):
        return None


def heartbeat_status(heartbeat: Path = HEARTBEAT, *, now: float | None = None) -> tuple[bool, bool]:
    now = time.time() if now is None else now
    try:
        with heartbeat.open("r", encoding="utf-8") as file:
            payload = json.loads(file.read(512))
        stamp, last_tg, pid, generation = (payload[k] for k in ("ts", "telegram", "pid", "generation"))
        if type(pid) is not int or pid <= 0 or type(stamp) not in (int, float) or type(last_tg) not in (int, float):
            return False, False
        if type(generation) is not int or process_generation(pid) != generation:
            return False, False
        running = -2 <= now - stamp <= HEARTBEAT_MAX_AGE
        return running, running and -2 <= now - last_tg <= TELEGRAM_MAX_AGE
    except (KeyError, TypeError, ValueError, OSError, OverflowError):
        return False, False


def container_expected() -> bool:
    return os.environ.get("ADKILLER_CONTAINER") == "1" or Path("/.dockerenv").exists()


def main() -> int:
    db = Path(os.getenv("DB_PATH", "data/adkiller.db").strip() or "data/adkiller.db")
    running, telegram_ok = heartbeat_status()
    failures = []
    if not running:
        failures.append("polling heartbeat not ready")
    elif not telegram_ok:
        failures.append("Telegram API probe stale")
    if not read_sqlite(db):
        failures.append("SQLite unavailable")
    if persistent_mount(db) is not True:
        failures.append("persistent data mount not detected")
    print("; ".join(failures) if failures else "AdKiller polling, Telegram API, SQLite and data mount ready")
    return int(bool(failures))


if __name__ == "__main__":
    raise SystemExit(main())
