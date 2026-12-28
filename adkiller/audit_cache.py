"""Semantic moderation cache generations. No raw message or credential data is retained."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import time
from typing import Any

CacheRevision = tuple[int, int]  # (global config generation, per-group generation)

# Deliberately omit presentation, audit recipients, title, and unrelated features.
# Include review scope, policy, hard-rule and penalty settings that can affect past
# confirmed classifications, so a threshold/topic/rule change and change-back
# cannot revive results from a previous generation.
_GROUP_RULES = (
    "enabled", "dry_run", "vision_enabled", "spam_score", "gray_zone_mute",
    "cas_enabled", "join_captcha", "block_malware_files", "anti_flood", "swarm_guard",
    "flood_window", "flood_max", "via_bot_mode", "check_edited", "group_topic",
    "antiraid_until", "exempt_admins", "exempt_anon_admin", "exempt_linked_channel",
    "exempt_trusted", "exempt_owners", "external_channel_mode", "exempt_veteran_short",
    "exempt_reply_cache", "admin_cache_fallback", "local_rules_enabled",
    "first_message_only", "layered_review_limit",
)

_MODEL_KEYS = (
    "ai_api_key", "ai_base_url", "ai_model", "ai_key_origin",
    "ai_backup_api_key", "ai_backup_base_url", "ai_backup_model",
    "ai_backup_key_origin", "ai_backup_enabled",
)
_MODEL_KEY_SQL = ",".join(f"'{key}'" for key in _MODEL_KEYS)
_MODEL_SIGNATURE_KEY = "audit_cache_model_signature"


def _bump_sql(cid_expr: str, cause: str) -> str:
    # Inputs are exclusively static internal SQL expressions and cause constants.
    return f"""
        INSERT INTO audit_cache_revisions(chat_id,revision,updated_at,cause)
            VALUES ({cid_expr},1,CAST(strftime('%s','now') AS INTEGER),'{cause}')
            ON CONFLICT(chat_id) DO UPDATE SET revision=revision+1,
                updated_at=excluded.updated_at,cause=excluded.cause;
    """


def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,),
    ).fetchone() is not None


def install_rollout_triggers(conn: sqlite3.Connection) -> None:
    """Called when OpsStore is initialized, which may occur after GuardEngine."""
    if not _table_exists(conn, "audit_cache_revisions"):
        return
    if not _table_exists(conn, "ops_rollouts") or not _table_exists(conn, "ops_group_rollouts"):
        return
    # Global rollout mode only affects the moderation pilot, not community or
    # shop rollouts. Group pause/admission affects only the particular chat.
    conn.executescript(f"""
        CREATE TRIGGER IF NOT EXISTS audit_cache_rollout_insert
        AFTER INSERT ON ops_rollouts WHEN NEW.feature='moderation'
        BEGIN {_bump_sql('0','rollout')} END;
        CREATE TRIGGER IF NOT EXISTS audit_cache_rollout_update
        AFTER UPDATE ON ops_rollouts
        WHEN NEW.feature='moderation' AND NEW.mode IS NOT OLD.mode
        BEGIN {_bump_sql('0','rollout')} END;
        CREATE TRIGGER IF NOT EXISTS audit_cache_rollout_delete
        AFTER DELETE ON ops_rollouts WHEN OLD.feature='moderation'
        BEGIN {_bump_sql('0','rollout')} END;
        CREATE TRIGGER IF NOT EXISTS audit_cache_group_rollout_insert
        AFTER INSERT ON ops_group_rollouts WHEN NEW.feature='moderation'
        BEGIN {_bump_sql('NEW.chat_id','rollout_group')} END;
        CREATE TRIGGER IF NOT EXISTS audit_cache_group_rollout_update
        AFTER UPDATE ON ops_group_rollouts WHEN NEW.feature='moderation'
            AND (NEW.admitted IS NOT OLD.admitted OR NEW.paused IS NOT OLD.paused OR NEW.chat_id IS NOT OLD.chat_id)
        BEGIN {_bump_sql('NEW.chat_id','rollout_group')} END;
        CREATE TRIGGER IF NOT EXISTS audit_cache_group_rollout_delete
        AFTER DELETE ON ops_group_rollouts WHEN OLD.feature='moderation'
        BEGIN {_bump_sql('OLD.chat_id','rollout_group')} END;
    """)


class AuditCacheRevisions:
    """Small durable counters, bumped in the same SQLite commit as config edits.

    Opaque tokens are sufficient: old generation cache entries and persisted
    repeat counters simply become unreachable. Audit logs, user stats, sample
    records, appeals and punishment history are never deleted by this feature.
    """

    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn
        changed = " OR ".join(f"NEW.{col} IS NOT OLD.{col}" for col in _GROUP_RULES)
        conn.executescript(f"""
            CREATE TABLE IF NOT EXISTS audit_cache_revisions(
                chat_id INTEGER PRIMARY KEY, revision INTEGER NOT NULL,
                updated_at INTEGER NOT NULL, cause TEXT NOT NULL
            );
            CREATE TRIGGER IF NOT EXISTS audit_cache_group_insert
            AFTER INSERT ON group_settings
            BEGIN {_bump_sql('NEW.chat_id','group_created')} END;
            CREATE TRIGGER IF NOT EXISTS audit_cache_group_rules
            AFTER UPDATE ON group_settings WHEN {changed} OR NEW.chat_id IS NOT OLD.chat_id
            BEGIN {_bump_sql('NEW.chat_id','group_rules')} END;
            CREATE TRIGGER IF NOT EXISTS audit_cache_group_move
            AFTER UPDATE ON group_settings WHEN NEW.chat_id IS NOT OLD.chat_id
            BEGIN {_bump_sql('OLD.chat_id','group_moved')} END;
            CREATE TRIGGER IF NOT EXISTS audit_cache_group_delete
            AFTER DELETE ON group_settings
            BEGIN {_bump_sql('OLD.chat_id','group_removed')} END;
            CREATE TRIGGER IF NOT EXISTS audit_cache_model_insert
            AFTER INSERT ON kv_meta WHEN NEW.key IN ({_MODEL_KEY_SQL})
            BEGIN {_bump_sql('0','model_config')} END;
            CREATE TRIGGER IF NOT EXISTS audit_cache_model_update
            AFTER UPDATE ON kv_meta WHEN NEW.key IN ({_MODEL_KEY_SQL})
                AND NEW.value IS NOT OLD.value
            BEGIN {_bump_sql('0','model_config')} END;
            CREATE TRIGGER IF NOT EXISTS audit_cache_model_delete
            AFTER DELETE ON kv_meta WHEN OLD.key IN ({_MODEL_KEY_SQL})
            BEGIN {_bump_sql('0','model_config')} END;
        """)
        if _table_exists(conn, "mv22_settings"):
            conn.executescript(f"""
                CREATE TRIGGER IF NOT EXISTS audit_cache_wind_control_insert
                AFTER INSERT ON mv22_settings
                BEGIN {_bump_sql('NEW.chat','wind_control')} END;
                CREATE TRIGGER IF NOT EXISTS audit_cache_wind_control_update
                AFTER UPDATE ON mv22_settings
                    WHEN NEW.value IS NOT OLD.value OR NEW.chat IS NOT OLD.chat
                BEGIN {_bump_sql('NEW.chat','wind_control')} END;
                CREATE TRIGGER IF NOT EXISTS audit_cache_wind_control_delete
                AFTER DELETE ON mv22_settings
                BEGIN {_bump_sql('OLD.chat','wind_control')} END;
            """)
        install_rollout_triggers(conn)

    def _row(self, cid: int) -> tuple[int, int, str]:
        row = self.conn.execute(
            "SELECT revision,updated_at,cause FROM audit_cache_revisions WHERE chat_id=?", (cid,),
        ).fetchone()
        return (int(row[0]), int(row[1]), str(row[2])) if row else (0, 0, "")

    def bump(self, cid: int, cause: str = "manual") -> None:
        with self.conn:
            self.conn.execute("""
                INSERT INTO audit_cache_revisions(chat_id,revision,updated_at,cause) VALUES(?,1,?,?)
                ON CONFLICT(chat_id) DO UPDATE SET revision=revision+1,
                    updated_at=excluded.updated_at,cause=excluded.cause
            """, (cid, int(time.time()), cause))

    @staticmethod
    def _model_signature(llm: Any, allowed_via_bots: Any) -> str:
        def identity(model: Any) -> tuple:
            if model is None:
                return ()
            # Credentials influence model identity but never appear in any cache key,
            # log or panel. Hash of this complete config stays in private kv_meta;
            # sanitized operator snapshots already remove every non-allowlisted key.
            return tuple(str(getattr(model, k, "") or "") for k in ("base_url", "model", "api_key")) + (
                bool(getattr(model, "is_configured", False)),
            )
        payload = (
            identity(llm), identity(getattr(llm, "backup", None)),
            bool(getattr(llm, "backup_enabled", False)), sorted(allowed_via_bots),
        )
        return hashlib.sha256(json.dumps(payload, separators=(",", ":")).encode()).hexdigest()

    def sync_model(self, llm: Any, allowed_via_bots: Any) -> None:
        """Also catch server .env changes/runtime hot loads across restarts.

        Health/cooldown/active backend deliberately aren't model configuration.
        They do not invalidate all groups every time a provider temporarily fails.
        """
        signature = self._model_signature(llm, allowed_via_bots)
        row = self.conn.execute("SELECT value FROM kv_meta WHERE key=?", (_MODEL_SIGNATURE_KEY,)).fetchone()
        if row and row[0] == signature:
            return
        with self.conn:
            self.conn.execute("""
                INSERT INTO kv_meta(key,value) VALUES(?,?)
                ON CONFLICT(key) DO UPDATE SET value=excluded.value
            """, (_MODEL_SIGNATURE_KEY, signature))
            self.conn.execute("""
                INSERT INTO audit_cache_revisions(chat_id,revision,updated_at,cause)
                    VALUES(0,1,?,'runtime_model')
                ON CONFLICT(chat_id) DO UPDATE SET revision=revision+1,
                    updated_at=excluded.updated_at,cause=excluded.cause
            """, (int(time.time()),))

    def capture(self, cid: int, llm: Any, allowed_via_bots: Any) -> CacheRevision:
        self.sync_model(llm, allowed_via_bots)
        return self._row(0)[0], self._row(cid)[0]

    def status(self, cid: int) -> tuple[tuple[int,int,str], tuple[int,int,str]]:
        return self._row(0), self._row(cid)
