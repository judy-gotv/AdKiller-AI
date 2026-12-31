"""Persistence for operator-owned templates and per-group rollout policies."""

from __future__ import annotations

import json
import sqlite3
import time

# Only copy typed moderation flags. Free text, stateful settings, chat/user
# identifiers, delivery settings, credentials and community data never enter a template.
BOOL_FIELDS = {
    "vision_enabled": "图片 AI 审核",
    "gray_zone_mute": "灰区禁言",
    "cas_enabled": "CAS 黑库",
    "join_captcha": "入群验证",
    "clean_service_msgs": "清理系统通知",
    "block_malware_files": "拦截危险附件",
    "anti_flood": "防刷屏",
    "swarm_guard": "同文跨账号检测",
    "check_edited": "复审编辑消息",
    "announce_in_group": "群内封禁播报",
    "exempt_admins": "管理员豁免",
    "exempt_anon_admin": "匿名管理员豁免",
    "exempt_linked_channel": "关联频道豁免",
    "exempt_trusted": "白名单豁免",
    "exempt_owners": "机器人所有者豁免",
    "exempt_veteran_short": "老成员短消息豁免",
    "exempt_reply_cache": "回复绕过共享缓存",
    "admin_cache_fallback": "审核时管理员缓存保护",
    "local_rules_enabled": "本地关键词规则",
    "first_message_only": "仅首条默认审核",
}
RANGES = {
    "spam_score": ("封禁分数", 0, 100),
    "flood_window": ("防刷屏窗口秒数", 1, 86400),
    "flood_max": ("防刷屏消息上限", 1, 10000),
    "announce_delete_seconds": ("封禁播报保留秒数", 0, 604800),
}
ENUMS = {
    "via_bot_mode": ("内联 Bot 消息", {"ban", "ai", "off"}),
    "external_channel_mode": ("外部频道消息", {"ban", "ai", "allow"}),
    "layered_review_limit": ("分层初审条数", {0, 3, 5, 10}),
}
LABELS = {
    **BOOL_FIELDS,
    **{k: v[0] for k, v in RANGES.items()},
    **{k: v[0] for k, v in ENUMS.items()},
}
FEATURES = {
    "moderation": "审核防护",
    "workbench": "审核工作台",
    "community": "群运营",
    "commerce": "新版商城",
    "jobs": "任务状态",
    "games": "免费棋牌大厅",
    "worlds": "大型联机世界",
}
ROLLOUT_LABELS = {"off": "关闭", "pilot": "仅试点", "public": "开放"}
GROUP_LABELS = {"default": "跟随全局", "allow": "试点准入", "pause": "本群暂停"}


def validated_payload(payload: dict, *, allow_empty: bool = False) -> dict:
    """Reject unsupported fields/values rather than silently copying unknown data."""
    if not isinstance(payload, dict) or (not payload and not allow_empty) or not set(payload) <= set(LABELS):
        raise ValueError("unsupported template content")
    result = {}
    for name in LABELS:
        if name not in payload:
            continue
        val = payload[name]
        if name in BOOL_FIELDS:
            if type(val) not in (int, bool) or val not in (0, 1):
                raise ValueError("invalid toggle")
            result[name] = bool(val)
        elif name in RANGES:
            _, lo, hi = RANGES[name]
            if type(val) is not int or not lo <= val <= hi:
                raise ValueError("invalid numeric rule")
            result[name] = val
        else:
            kind = int if name == "layered_review_limit" else str
            if type(val) is not kind or val not in ENUMS[name][1]:
                raise ValueError("invalid rule choice")
            result[name] = val
    return result


def settings_for(conn: sqlite3.Connection, chat_id: int) -> dict | None:
    res = conn.execute(
        "SELECT " + ",".join(LABELS) + " FROM group_settings WHERE chat_id=?", (chat_id,)
    ).fetchone()
    if res is None:
        return None
    # Older deployments may have set unreasonable environment defaults. They
    # should not prevent a template/backup from preserving all other rules.
    result = {}
    for key, val in zip(LABELS, res):
        try:
            result.update(validated_payload({key: val}))
        except ValueError:
            continue
    return result


class OpsStore:
    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn
        self.conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS ops_templates (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                chat_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                name TEXT NOT NULL,
                payload TEXT NOT NULL,
                created_at INTEGER NOT NULL,
                UNIQUE(user_id,name)
            );
            CREATE TABLE IF NOT EXISTS ops_rollouts (
                feature TEXT PRIMARY KEY,
                mode TEXT NOT NULL CHECK(mode IN ('off','pilot','public'))
            );
            CREATE TABLE IF NOT EXISTS ops_group_rollouts (
                feature TEXT NOT NULL,
                chat_id INTEGER NOT NULL,
                admitted INTEGER NOT NULL DEFAULT 0 CHECK(admitted IN (0,1)),
                paused INTEGER NOT NULL DEFAULT 0 CHECK(paused IN (0,1)),
                PRIMARY KEY(feature,chat_id)
            );
            """
        )
        from .audit_cache import install_rollout_triggers
        install_rollout_triggers(conn)
        # The owner's requested one-time release policy: games and worlds
        # become publicly available to eligible groups. Preserve per-group
        # pauses and every non-game rollout. Later owner choices persist.
        if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='kv_meta'").fetchone():
            with conn:
                changed=conn.execute("INSERT OR IGNORE INTO kv_meta(key,value) VALUES('games_default_open_v035','1')").rowcount
                if changed:
                    conn.execute("UPDATE ops_rollouts SET mode='public' WHERE feature IN ('games','worlds')")

    def settings(self, chat_id: int) -> dict | None:
        return settings_for(self.conn, chat_id)

    def save_template(self, chat_id: int, user_id: int, name: str) -> int:
        name = " ".join(name.split()).strip()
        if not name or len(name) > 36 or any(not char.isprintable() for char in name):
            raise ValueError("invalid name")
        with self.conn:
            self.conn.execute("BEGIN IMMEDIATE")
            rules = self.settings(chat_id)
            if not rules:
                raise ValueError("missing source settings")
            existing = self.conn.execute(
                "SELECT COUNT(*) FROM ops_templates WHERE user_id=?", (user_id,)
            ).fetchone()[0]
            if existing >= 12:
                raise ValueError("too many templates")
            cursor = self.conn.execute(
                "INSERT INTO ops_templates(chat_id,user_id,name,payload,created_at) VALUES(?,?,?,?,?)",
                (chat_id, user_id, name, json.dumps(rules, ensure_ascii=False), int(time.time())),
            )
            return int(cursor.lastrowid)

    def list_templates(self, user_id: int) -> list[tuple[int, str]]:
        return [
            (int(r[0]), r[1])
            for r in self.conn.execute(
                "SELECT id,name FROM ops_templates WHERE user_id=? ORDER BY id DESC LIMIT 12", (user_id,)
            )
        ]

    def template(self, template_id: int, user_id: int) -> tuple[int, str, dict] | None:
        row = self.conn.execute(
            "SELECT chat_id,name,payload FROM ops_templates WHERE id=? AND user_id=?", (template_id, user_id)
        ).fetchone()
        return (int(row[0]), row[1], validated_payload(json.loads(row[2]))) if row else None

    def delete_template(self, template_id: int, user_id: int) -> None:
        with self.conn:
            self.conn.execute("DELETE FROM ops_templates WHERE id=? AND user_id=?", (template_id, user_id))

    def apply_template(self, chat_id: int, before: dict, proposed: dict) -> bool:
        try:
            current = validated_payload(before, allow_empty=True)
            wanted = validated_payload(proposed)
        except ValueError:
            return False
        changes = {k: val for k, val in wanted.items() if val != current.get(k)}
        if not changes:
            return False
        with self.conn:
            self.conn.execute("BEGIN IMMEDIATE")
            if self.settings(chat_id) != current:
                return False
            self.conn.execute(
                "UPDATE group_settings SET " + ",".join(f"{k}=?" for k in changes)
                + ",updated_at=? WHERE chat_id=?",
                (*changes.values(), time.time(), chat_id),
            )
        return True

    def mode(self, feature: str) -> str:
        row = self.conn.execute("SELECT mode FROM ops_rollouts WHERE feature=?", (feature,)).fetchone()
        return row[0] if row else ("public" if feature in {"games","worlds"} else "off")

    def set_rollout(self, feature: str, mode: str) -> None:
        if feature not in FEATURES or mode not in ROLLOUT_LABELS:
            raise ValueError("unsupported rollout policy")
        with self.conn:
            self.conn.execute(
                "INSERT INTO ops_rollouts(feature,mode) VALUES(?,?) ON CONFLICT(feature) DO UPDATE SET mode=excluded.mode",
                (feature, mode),
            )

    def group_flags(self, chat_id: int, feature: str) -> tuple[bool, bool]:
        row = self.conn.execute(
            "SELECT admitted,paused FROM ops_group_rollouts WHERE feature=? AND chat_id=?",
            (feature, chat_id),
        ).fetchone()
        return (bool(row[0]), bool(row[1])) if row else (False, False)

    def set_group_flag(self, chat_id: int, feature: str, flag: str, enabled: bool) -> None:
        if feature not in FEATURES or flag not in ("admitted", "paused") or chat_id >= 0:
            raise ValueError("unsupported rollout policy")
        with self.conn:
            self.conn.execute(
                f"INSERT INTO ops_group_rollouts(feature,chat_id,{flag}) VALUES(?,?,?) "
                f"ON CONFLICT(feature,chat_id) DO UPDATE SET {flag}=excluded.{flag}",
                (feature, chat_id, int(enabled)),
            )

    def enabled(self, chat_id: int, feature: str) -> bool:
        if chat_id >= 0 or feature not in FEATURES:
            return False
        mode = self.mode(feature)
        if mode not in ("pilot", "public"):
            return False
        admitted, paused = self.group_flags(chat_id, feature)
        return not paused and (mode == "public" or admitted)
