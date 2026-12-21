"""Create and validate restricted, credential-redacted operator backups."""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import stat
import tempfile
import time
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

from .ops_store import settings_for

# Only the bindings needed to avoid reopening owner claim on restore. New metadata
# keys are intentionally not retained without an explicit review.
SAFE_META = ("auto_owner_id", "owner_only_join")
MAX_SNAPSHOTS = 20
MAX_VERIFY_SECONDS = 30


def backup_root(db_path: Path) -> Path:
    return db_path.resolve().parent / "backups"


def _backup_paths(db_path: Path) -> list[Path]:
    root = backup_root(db_path)
    if not root.exists() and not root.is_symlink():
        return []
    _require_private_dir(root)
    return sorted(
        (p for p in root.glob("snapshot-*") if p.is_dir() and not p.is_symlink()),
        key=lambda p: p.name,
        reverse=True,
    )


def _require_private_dir(path: Path) -> None:
    s = path.lstat()
    if not stat.S_ISDIR(s.st_mode):
        raise ValueError("backup directory is not a regular directory")
    if os.name == "posix" and ((s.st_mode & 0o077) or s.st_uid != os.geteuid()):
        raise PermissionError("backup directory must be owner-only")


def _require_private_file(path: Path) -> None:
    s = path.lstat()
    if not stat.S_ISREG(s.st_mode) or s.st_nlink != 1:
        raise ValueError("backup file is not a single regular file")
    if os.name == "posix" and ((s.st_mode & 0o077) or s.st_uid != os.geteuid()):
        raise PermissionError("backup file must be owner-only")


def _root_check(root: Path) -> None:
    try:
        root.mkdir(mode=0o700)
    except FileExistsError:
        pass
    _require_private_dir(root)


def _config(conn: sqlite3.Connection) -> dict:
    groups = [
        {"chat_id": cid, "rules": settings_for(conn, cid)}
        for (cid,) in conn.execute("SELECT chat_id FROM group_settings ORDER BY chat_id")
    ]
    return {"format": 1, "groups": groups}


def verify_snapshot(path: Path) -> int:
    """Validate archive integrity without restoring or loading configuration secrets."""
    _require_private_dir(path)
    db_file, config_file = path / "backup.sqlite3", path / "groups.json"
    _require_private_file(db_file)
    _require_private_file(config_file)
    with (
        closing(sqlite3.connect(db_file.resolve().as_uri() + "?mode=ro&immutable=1", uri=True, timeout=2)) as conn,
        config_file.open("r", encoding="utf-8") as conf,
    ):
        deadline = time.monotonic() + MAX_VERIFY_SECONDS
        conn.set_progress_handler(lambda: int(time.monotonic() > deadline), 2000)
        if conn.execute("PRAGMA quick_check(1)").fetchone() != ("ok",):
            raise ValueError("SQLite integrity check failed")
        if conn.execute(
            "SELECT 1 FROM kv_meta WHERE key NOT IN (?,?) LIMIT 1", SAFE_META
        ).fetchone():
            raise ValueError("backup includes unapproved configuration metadata")
        cfg = _config(conn)
        if json.load(conf) != cfg:
            raise ValueError("config snapshot does not match database")
        return len(cfg["groups"])


def verify_latest(db_path: Path) -> tuple[str, int] | None:
    paths = _backup_paths(db_path)
    return (paths[0].name, verify_snapshot(paths[0])) if paths else None


def _private_open(path: Path) -> int:
    return os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)


def _fsync(path: Path) -> None:
    with path.open("rb") as handle:
        os.fsync(handle.fileno())


def make_backup(db_path: Path) -> tuple[str, int]:
    db = db_path.resolve()
    if not db.is_file():
        raise FileNotFoundError("database file unavailable")
    root = backup_root(db)
    _root_check(root)
    if len(_backup_paths(db)) >= MAX_SNAPSHOTS:
        raise ValueError("backup cap reached; archive old files from the host")
    if shutil.disk_usage(root).free < db.stat().st_size * 4 + 8_000_000:
        raise OSError("not enough space for a safe backup")
    temp = Path(tempfile.mkdtemp(prefix=".creating-", dir=root))
    db_file, config_file = temp / "backup.sqlite3", temp / "groups.json"
    final: Path | None = None
    try:
        os.close(_private_open(db_file))
        with (
            closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True, timeout=2)) as source,
            closing(sqlite3.connect(str(db_file), timeout=2)) as dest,
        ):
            deadline = time.monotonic() + MAX_VERIFY_SECONDS

            def progress(_status: int, _left: int, _total: int) -> None:
                if time.monotonic() > deadline:
                    raise TimeoutError("SQLite snapshot timed out")

            source.backup(dest, pages=128, progress=progress, sleep=0.025)
            dest.set_progress_handler(lambda: int(time.monotonic() > deadline), 2000)
            dest.execute("PRAGMA journal_mode=DELETE")
            dest.execute("PRAGMA secure_delete=ON")
            with dest:
                dest.execute("DELETE FROM kv_meta WHERE key NOT IN (?,?)", SAFE_META)
            # Rebuild the database so excluded SQLite pages cannot leak old values.
            dest.execute("VACUUM")
            with os.fdopen(_private_open(config_file), "w", encoding="utf-8") as conf:
                json.dump(_config(dest), conf, ensure_ascii=False, indent=2)
                conf.flush()
                os.fsync(conf.fileno())
        _fsync(db_file)
        count = verify_snapshot(temp)
        moment = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
        final = root / f"snapshot-{moment}-{temp.name.removeprefix('.creating-')}"
        temp.rename(final)
        if os.name == "posix":
            fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        return final.name, count
    finally:
        if temp.exists():
            shutil.rmtree(temp)
