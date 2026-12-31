"""Explicit, source-bound migration of a Telegram basic group to its supergroup.

Never infer the relationship from names, usernames, a command, or a forwarded
message. Stage on Telegram's service message, freeze both ids, then require an
owner in private chat with live target rights to preview and confirm. SQL is one
transaction; no old message id is used as a destination or mutation target.
"""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import json
import logging
import secrets
import sqlite3
import time
from dataclasses import dataclass

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ChatType
from telegram.error import TelegramError
from telegram.ext import ApplicationHandlerStop

logger = logging.getLogger(__name__)
PATTERN = r"^mg:(?:list(?::[0-9]{1,6})?|view:[0-9a-f]{16}|keep:[0-9a-f]{16}|ok:[0-9a-f]{16})$"
EVENT_TTL = 86400
PREVIEW_TTL = 300
PAGE_SIZE = 6

# Explicitly reviewed schema. Child rows with globally unique IDs need no chat
# rewrite. The target may not contain ANY existing scoped data, even if its
# configuration row was removed.
MOVE_CHAT = {
    "trusted_users", "moderation_options", "appeal_routes", "game_settings", "game_invite_settings", "game_gd_rules", "world_group_settings", "game_rank_visibility",
    "action_logs", "wb_false_positives", "daily_metrics", "captcha_recovery_metrics",
    "community_flags", "community_products", "community_raffles",
    "ce_settings", "ce_resources", "ce_onboarding", "ce_events", "ce_announcements", "ce_badges",
    "ce_points_settings", "ce_points_ledger", "ce_points_tasks", "ce_points_claims",
    "ce_points_visibility", "shop_codes", "shop_orders", "shop_stock_alerts", "shop_jobs",
    "v22_raffle_publication", "v22_raffle_notices", "ops_templates", "ops_group_rollouts",
    "ai_budget_limits", "ai_attempt_daily", "ai_provider_attempt_daily",
    "review_lifecycle_metrics", "tg_rate_metrics", "media_evidence_totals",
    "ops_incidents", "ops_incident_settings", "ai_cost_settings", "ai_cost_rates", "ai_cost_daily", "ai_cost_notices", "module_role_settings", "module_role_members",
}
MOVE_CHAT_ALT = {"mv22_settings", "mv22_samples", "mv22_sample_runs"}
# Source-bound evidence, old moderation cards/penalty tokens and historical
# session/message IDs remain under the original ID. Do not blindly retarget.
KEEP_CHAT = {
    "game_rooms", "game_invite_cards", "layered_review_slots", "repeat_suspects", "wb_queue", "wb_reporters", "wb_seen", "wb_penalty",
    "wb_batches", "ban_appeals", "sample_sources", "sample_action_receipts", "sample_task_choices",
    "sample_review_history", "ai_safety_reviews", "audit_cache_revisions",
    "review_session_history", "review_message_revision",
    "review_diagnosis_settings", "review_diagnoses",
    "impersonation_settings", "impersonation_alerts",
    "media_ad_images", "media_evidence_hits",
}
KEEP_CHAT_ALT = {
    "mv22_raid", "mv22_joins", "mv22_shadow_raid", "mv22_shadow_joins",
    "mv22_strikes", "mv22_shadow_review",
}
RETIRE_CHAT = {"pending_captchas", "pending_deletes"}
SPECIAL_CHAT = {"group_settings", "user_stats"}
GLOBAL = {
    "game_seats", "kv_meta", "action_update_receipts", "forwarded_samples", "ops_rollouts",
    "sample_tasks", "sample_task_prompts", "sample_history_migrations",
    "community_raffle_entries", "ce_event_users", "ce_notices", "ce_attendance_config", "ce_attendance_entries",
    "shop_windows", "shop_skus", "shop_bundle_items", "shop_pickup_slots", "shop_order_events",
    "group_migrations", "group_migration_archive",
    # Installation-wide world state keyed by player/season, not Telegram group.
    "ff_config", "ff_player", "ff_friend", "ff_guild", "ff_guild_member", "ff_reward", "ff_chess_vote", "ff_steal", "ff_help", "ff_reminder",
    "pk_config", "pk_player", "pk_friend", "pk_parking", "pk_log",
    "ch_config", "ch_player", "ch_friend", "ch_parking", "ch_log",
    "wf_world", "wf_player", "wf_plot", "wf_kitchen",
    "beast_world_config", "beast_world_event", "beast_world_players", "beast_world_queue", "beast_world_history", "beast_world_festival_used",
    "wc_config", "wc_members", "wc_matches", "wc_votes", "wc_positions", "wc_tallies",
    "wp_settings", "wp_season", "wp_region", "wp_player", "wi_config", "wi_player", "wi_market", "wi_claim",
}
SCOPED = {
    **{t: "chat_id" for t in MOVE_CHAT | KEEP_CHAT | RETIRE_CHAT | SPECIAL_CHAT},
    **{t: "chat" for t in MOVE_CHAT_ALT | KEEP_CHAT_ALT},
}


class MigrationBlocked(ValueError):
    pass


def _btn(label: str, data: str) -> InlineKeyboardButton:
    return InlineKeyboardButton(label, callback_data=data)


def _markup(rows) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(rows)


def _q(ident: str) -> str:
    # All names come from the explicit allowlist or SQLite's own catalog.
    return '"' + ident.replace('"', '""') + '"'


def group_held(engine, cid: int) -> bool:
    service = getattr(engine, "group_migrations", None)
    return bool(service and service.held(cid))


def held_in_conn(conn, cid: int) -> bool:
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='group_migrations'").fetchone():
        return False
    return bool(conn.execute("""SELECT 1 FROM group_migrations WHERE
        old_id=? OR (state='waiting' AND new_id=?)""", (cid,cid)).fetchone())


@contextmanager
def migration_io(engine, cid: int):
    """Track non-claimed background I/O so its result won't land after remapping."""
    service = getattr(engine,"group_migrations",None)
    if not service:
        yield
        return
    service.active_io[cid] = service.active_io.get(cid,0)+1
    try:
        yield
    finally:
        if service.active_io[cid] == 1:
            service.active_io.pop(cid,None)
        else:
            service.active_io[cid] -= 1


def unheld_sql(conn, chat_expr: str) -> str:
    """Exclude held groups before a worker LIMIT so one migration cannot starve others.

    chat_expr is a fixed trusted SQL column expression from callers; no user input.
    AddonStore/ShopStore also work standalone before GuardEngine creates the registry.
    """
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='group_migrations'").fetchone():
        return ""
    return (" AND NOT EXISTS (SELECT 1 FROM group_migrations mg WHERE "
            f"mg.old_id={chat_expr} OR (mg.state='waiting' AND mg.new_id={chat_expr})) ")


def _admin(member) -> bool:
    return getattr(member, "status", None) == "creator" or (
        getattr(member, "status", None) == "administrator"
        and getattr(member, "can_delete_messages", False)
        and getattr(member, "can_restrict_members", False)
    )


@dataclass(frozen=True)
class Preview:
    token: str
    uid: int
    expires: float
    digest: str
    mode: str = "move"


class GroupMigrations:
    def __init__(self, engine):
        self.engine = engine
        self.conn = engine.storage.conn
        self.previews: dict[str, Preview] = {}
        self.active_io: dict[int,int] = {}
        self.conn.executescript("""
            CREATE TABLE IF NOT EXISTS group_migrations(
                token TEXT PRIMARY KEY, old_id INTEGER UNIQUE NOT NULL, new_id INTEGER UNIQUE NOT NULL,
                observed_at INTEGER NOT NULL, update_id INTEGER NOT NULL,
                old_title TEXT NOT NULL DEFAULT '', new_title TEXT NOT NULL DEFAULT '',
                state TEXT NOT NULL DEFAULT 'waiting' CHECK(state IN ('waiting','done','abandoned')),
                completed_at INTEGER, completed_by INTEGER, receipt TEXT NOT NULL DEFAULT ''
            );
            CREATE TABLE IF NOT EXISTS group_migration_archive(
                id INTEGER PRIMARY KEY AUTOINCREMENT, token TEXT NOT NULL,
                table_name TEXT NOT NULL, source_id INTEGER NOT NULL, row_json TEXT NOT NULL
            );
        """)

    def binding(self, cid: int):
        return self.conn.execute("SELECT * FROM group_migrations WHERE old_id=? OR new_id=?", (cid, cid)).fetchone()

    def held(self, cid: int) -> bool:
        row = self.binding(cid)
        return bool(row and (row["old_id"] == cid or row["state"] == "waiting"))

    def allowed(self, cid: int, configured: set[int]) -> bool:
        row = self.binding(cid)
        if row and (row["old_id"] == cid or row["state"] == "waiting"):
            return False
        if not configured or cid in configured:
            return True
        return bool(row and row["state"] == "done" and row["old_id"] in configured)

    def configured_with_aliases(self, configured):
        if not configured:
            return configured
        return set(configured) | {r["new_id"] for r in self.conn.execute(
            "SELECT old_id,new_id FROM group_migrations WHERE state='done'")
            if r["old_id"] in configured}

    def inherited(self, cid: int) -> bool:
        row = self.binding(cid)
        return bool(row and row["new_id"] == cid and row["state"] == "done"
                    and self.allowed(cid, self.engine.cfg.allowed_group_ids))

    def record(self, update: Update, now=None):
        if not isinstance(update, Update):
            return None, False
        msg = update.message
        if not msg or not msg.chat or getattr(msg, "forward_origin", None):
            return None, False
        old_to = getattr(msg, "migrate_to_chat_id", None)
        new_from = getattr(msg, "migrate_from_chat_id", None)
        if old_to and not new_from and msg.chat.type == ChatType.GROUP:
            old, new = msg.chat.id, old_to
            old_title, new_title = msg.chat.title or "", ""
        elif new_from and not old_to and msg.chat.type == ChatType.SUPERGROUP:
            old, new = new_from, msg.chat.id
            old_title, new_title = "", msg.chat.title or ""
        else:
            return None, False
        if (type(old) is not int or type(new) is not int or old == new
                or not -(1 << 63) < old < 0 or not -(1 << 63) < new < 0):
            return None, False
        previous = self.binding(old)
        if previous and previous["old_id"] == old and previous["new_id"] == new:
            return previous, False
        now = int(time.time()) if now is None else now
        stamp = int(msg.date.timestamp())
        if not now - EVENT_TTL <= stamp <= now + 120:
            return None, False
        # A known, currently authorized source is the only way into the new
        # mapping. A previously existing target is not overwritten; preview
        # detects that collision and leaves both IDs held for reconciliation.
        if (not self.engine.has_any_owner() or not self.engine.storage.has_group(old)
                or not self.allowed(old, self.engine.cfg.allowed_group_ids)
                or previous or self.binding(new)):
            return None, False
        if not old_title:
            old_title = self.engine.get_group_settings(old).chat_title
        with self.conn:
            token = secrets.token_hex(8)
            self.conn.execute("""INSERT INTO group_migrations
                (token,old_id,new_id,observed_at,update_id,old_title,new_title)
                VALUES(?,?,?,?,?,?,?)""",
                (token, old, new, stamp, update.update_id, old_title[:120], new_title[:120]))
        return self.get(token), True

    def get(self, token):
        return self.conn.execute("SELECT * FROM group_migrations WHERE token=?", (token,)).fetchone()

    def _tables(self):
        return {
            r[0]: {c[1] for c in self.conn.execute("PRAGMA table_info(" + _q(r[0]) + ")")}
            for r in self.conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")
        }

    def _count(self, table, col, cid, extra="", values=()):
        return self.conn.execute(f"SELECT COUNT(*) FROM {_q(table)} WHERE {_q(col)}=? {extra}", (cid, *values)).fetchone()[0]

    def _preview_data(self, row):
        old, new = row["old_id"], row["new_id"]
        tables = self._tables()
        counts, conflicts = {}, []
        for table, cols in sorted(tables.items()):
            if table in SCOPED:
                col = SCOPED[table]
                if col not in cols:
                    conflicts.append(f"{table} 的数据库结构不匹配")
                    continue
                n = self._count(table, col, new)
                if n:
                    conflicts.append(f"目标已有 {table}（{n} 条）")
                n = self._count(table, col, old)
                if n:
                    counts[table] = n
            elif table not in GLOBAL or cols.intersection({"chat_id","chat","group_id","cid"}):
                scope = cols.intersection({"chat_id", "chat", "group_id", "cid"})
                if scope:
                    if any(self._count(table, col, old) or self._count(table, col, new) for col in scope):
                        conflicts.append(f"未识别的群数据表 {table}，请升级迁移工具后再试")
                elif self.conn.execute(f"SELECT 1 FROM {_q(table)} LIMIT 1").fetchone():
                    conflicts.append(f"未识别的数据表 {table}，不能安全判断数据归属")
        if counts.get("group_settings") != 1:
            conflicts.append("源群配置缺失")
        if self.engine.cfg.allowed_group_ids and old not in self.engine.cfg.allowed_group_ids:
            conflicts.append("源群已不在服务器 ALLOWED_GROUP_IDS 中")
        if self.active_io.get(old) or self.active_io.get(new):
            conflicts.append("旧消息卡片或公告后台请求仍在完成，请稍后重新预览")
        # A frozen source won't begin new work. Wait for in-flight network
        # operations (or let existing failure-recovery paths settle them).
        busy_specs = [
            ("shop_jobs", "chat_id", "AND status='working'"),
            ("v22_raffle_notices", "chat_id", "AND state='sending'"),
            ("ce_announcements", "chat_id", "AND state='sending'"),
            ("wb_batches", "chat_id", "AND state='executing'"),
            ("sample_review_history", "chat_id", "AND state='running'"),
            ("ban_appeals", "chat_id", "AND (notice_state='sending' OR reminder_state='sending' OR busy_until>?)"),
            ("pending_captchas", "chat_id", "AND phase IN ('answering','timing_out','releasing')"),
        ]
        for table, col, extra in busy_specs:
            if table in tables:
                args = (int(time.time()),) if table == "ban_appeals" else ()
                n = self._count(table, col, old, extra, args)
                if n:
                    conflicts.append(f"{table} 仍有 {n} 条处理中/结果待核实，请稍后或先按原恢复流程核实")
        if "ce_notices" in tables and self.conn.execute(
            """SELECT 1 FROM ce_notices n JOIN ce_events e ON n.event_id=e.id
               WHERE e.chat_id=? AND n.state='sending' LIMIT 1""", (old,)
        ).fetchone():
            conflicts.append("活动私聊通知仍在发送，请稍后")
        if sum(counts.values()) > 100_000:
            conflicts.append("源群涉及超过 100000 条受管数据，请先备份后进行离线迁移审计")
        if conflicts:
            return counts, conflicts, "", tables
        # Fingerprint the actual current scoped rows rather than only their
        # counts, to invalidate a preview even if a pending result changes in
        # place. Keep all data local; no row bodies go to Telegram.
        h = hashlib.sha256()
        for table in sorted(counts):
            col = SCOPED[table]
            rows = self.conn.execute(f"SELECT * FROM {_q(table)} WHERE {_q(col)}=? ORDER BY rowid", (old,))
            h.update(table.encode())
            for r in rows:
                h.update(json.dumps(dict(r), ensure_ascii=False, default=str, sort_keys=True).encode())
                h.update(b"\n")
        # Child entries are not duplicated/moved, but their counts can change
        # while a previous worker settles; bind their state to the preview too.
        children = [
            ("community_raffle_entries", "raffle_id", "community_raffles"),
            ("ce_event_users", "event_id", "ce_events"),
            ("ce_attendance_config", "event_id", "ce_events"),
            ("ce_attendance_entries", "event_id", "ce_events"),
            ("ce_notices", "event_id", "ce_events"),
            ("shop_windows", "product_id", "community_products"),
            ("shop_skus", "product_id", "community_products"),
            ("shop_order_events", "order_id", "shop_orders"),
        ]
        for table, ref, parent in children:
            if table not in tables or parent not in tables:
                continue
            for r in self.conn.execute(f"""SELECT t.* FROM {_q(table)} t JOIN {_q(parent)} p
                ON t.{_q(ref)}=p.id WHERE p.chat_id=? ORDER BY t.rowid""", (old,)):
                h.update(json.dumps(dict(r), ensure_ascii=False, default=str, sort_keys=True).encode())
                h.update(b"\n")
        for table, ref in (("shop_bundle_items", "sku_id"), ("shop_pickup_slots", "sku_id")):
            if table in tables and "shop_skus" in tables and "community_products" in tables:
                for r in self.conn.execute(f"""SELECT t.* FROM {_q(table)} t
                    JOIN shop_skus s ON t.{_q(ref)}=s.id
                    JOIN community_products p ON s.product_id=p.id
                    WHERE p.chat_id=? ORDER BY t.rowid""", (old,)):
                    h.update(json.dumps(dict(r), ensure_ascii=False, default=str, sort_keys=True).encode())
                    h.update(b"\n")
        return counts, conflicts, h.hexdigest(), tables

    def preview(self, token, uid):
        if not self.engine.is_owner(uid):
            return None
        row = self.get(token)
        if not row or row["state"] != "waiting":
            return None
        counts, conflicts, digest, tables = self._preview_data(row)
        now = time.monotonic()
        self.previews = {n: p for n, p in self.previews.items() if p.expires > now}
        nonce = None
        if not conflicts:
            nonce = secrets.token_hex(8)
            self.previews[nonce] = Preview(token, uid, now+PREVIEW_TTL, digest)
        return row, counts, conflicts, nonce

    def can_keep_target(self, row):
        # No source-ID authorization inheritance in this path. The existing
        # target is independently admitted by the server policy and has data.
        configured = self.engine.cfg.allowed_group_ids
        return bool(row and row["state"] == "waiting" and self.engine.storage.has_group(row["new_id"])
                    and (not configured or row["new_id"] in configured))

    def keep_preview(self, token, uid):
        row = self.get(token)
        if not self.engine.is_owner(uid) or not self.can_keep_target(row):
            raise MigrationBlocked("目标群没有独立允许资格或无现存配置，不能解除冻结")
        now = time.monotonic()
        self.previews = {n:p for n,p in self.previews.items() if p.expires>now}
        nonce = secrets.token_hex(8)
        self.previews[nonce] = Preview(token, uid, now+PREVIEW_TTL, "", "keep")
        return ((f"⚠️ 保留目标现有数据，不迁移原群\n旧群 {row['old_id']} → 目标群 {row['new_id']}\n"
                "原群数据原样保留、旧 ID 持续冻结；不会把原群配置或白名单/业务数据复制到目标群。"
                "\n只解除已独立获准的目标群冻结，现存目标配置和原本的任务恢复运行。"
                "\n确认后仍需实时验证目标超级群管理员权限。此记录将标记为未迁移，不再重复合并。"),
                _markup([[_btn("确认保留目标（不迁移）","mg:ok:"+nonce)],
                         [_btn("返回迁移预览","mg:view:"+token)]]))

    def _keep_target(self, row, title, uid):
        if self.conn.in_transaction:
            raise MigrationBlocked("数据库仍有其他事务，请稍后")
        with self.conn:
            self.conn.execute("BEGIN IMMEDIATE")
            row = self.get(row["token"])
            if not self.can_keep_target(row):
                raise MigrationBlocked("目标独立允许资格已变化，未解除冻结")
            self.conn.execute("UPDATE group_settings SET enabled=0 WHERE chat_id=?", (row["old_id"],))
            self.conn.execute("""UPDATE group_migrations SET state='abandoned',completed_at=?,
                completed_by=?,new_title=?,receipt=? WHERE token=? AND state='waiting'""",
                (int(time.time()),uid,title[:120],"未迁移；保留目标现有数据",row["token"]))
        return self.get(row["token"])

    def _archive(self, token, old, table, rows):
        self.conn.executemany(
            "INSERT INTO group_migration_archive(token,table_name,source_id,row_json) VALUES(?,?,?,?)",
            [(token, table, old, json.dumps(dict(r), ensure_ascii=False, default=str)) for r in rows],
        )

    def _archive_scope(self, token, old, table):
        self._archive(token, old, table, self.conn.execute(
            f"SELECT * FROM {_q(table)} WHERE {_q(SCOPED[table])}=?", (old,)).fetchall())

    def _copy_stats(self, old, new, tables):
        # History remains under old ID. Only durable lifetime identity/count
        # transfers; old pinned message/session references never become valid
        # in the new group. New default values start a clean membership session.
        cols = tables.get("user_stats", set())
        names = [x for x in ("chat_id","user_id","clean_count","first_seen_at") if x in cols]
        self.conn.execute(f"""INSERT INTO user_stats({','.join(map(_q, names))})
            SELECT ?,user_id,clean_count,first_seen_at FROM user_stats WHERE chat_id=?""", (new, old))
        if "first_review_status" in cols:
            self.conn.execute("""UPDATE user_stats SET first_review_status='interrupted'
                WHERE chat_id=? AND first_review_status='pending'""", (old,))

    def _move(self, row, title, uid, digest):
        old, new, token = row["old_id"], row["new_id"], row["token"]
        if self.conn.in_transaction:
            raise MigrationBlocked("数据库仍有其他事务，请稍后重新预览")
        with self.conn:
            self.conn.execute("BEGIN IMMEDIATE")
            row = self.get(token)
            if not row or row["state"] != "waiting":
                raise MigrationBlocked("迁移已处理；不会重复执行")
            counts, conflicts, latest, tables = self._preview_data(row)
            if conflicts or latest != digest:
                raise MigrationBlocked("迁移数据已变化或发现冲突，请重新预览")
            # Snapshot only the rows whose mutable delivery coordinates will be
            # retired/changed, not entire shop inventory or keys.
            for table in ("group_settings", "appeal_routes", "ops_incident_settings", "community_raffles",
                          "ce_announcements", "v22_raffle_publication", "v22_raffle_notices",
                          "shop_jobs", "shop_stock_alerts", "review_lifecycle_metrics", *sorted(RETIRE_CHAT)):
                if table in tables:
                    self._archive_scope(token, old, table)

            cols = sorted(tables["group_settings"])
            # Clone configuration; archive source settings and disable old
            # registered group. Private routing and timed raid need explicit
            # revalidation in the new chat, not stale authorization.
            expr = {"chat_id": "?", "chat_title": "?", "antiraid_until": "0", "log_chat_id": "NULL"}
            select = ",".join(expr.get(c, _q(c)) for c in cols)
            params = [new if c == "chat_id" else title for c in cols if c in {"chat_id", "chat_title"}]
            self.conn.execute(f"""INSERT INTO group_settings ({','.join(map(_q, cols))})
                SELECT {select} FROM group_settings WHERE chat_id=?""", (*params, old))
            self.conn.execute("UPDATE group_settings SET enabled=0 WHERE chat_id=?", (old,))
            self._copy_stats(old, new, tables)
            if "community_raffles" in tables:
                self.conn.execute("""UPDATE community_raffles SET status='cancelled',
                    entrant_count=(SELECT COUNT(*) FROM community_raffle_entries WHERE raffle_id=community_raffles.id)
                    WHERE chat_id=? AND status='open'""", (old,))
                self.conn.execute("UPDATE community_raffles SET message_id=NULL,thread_id=NULL,announced=1 WHERE chat_id=?", (old,))
            if "v22_raffle_publication" in tables:
                self.conn.execute("""UPDATE v22_raffle_publication SET seeded=1,
                    public_state=CASE WHEN public_state='pending' THEN 'failed' ELSE public_state END
                    WHERE chat_id=?""", (old,))
            if "v22_raffle_notices" in tables:
                self.conn.execute("""UPDATE v22_raffle_notices SET state='failed',reason='migration',revision=revision+1,
                    lease_until=0 WHERE chat_id=? AND state='queued'""", (old,))
            if "ce_announcements" in tables:
                self.conn.execute("""UPDATE ce_announcements SET message_id=NULL,thread_id=NULL,pinned=0,
                    state=CASE WHEN state='queued' THEN 'cancelled' ELSE state END WHERE chat_id=?""", (old,))
            if "ce_notices" in tables:
                self.conn.execute("""UPDATE ce_notices SET state='skipped' WHERE state='queued'
                    AND event_id IN (SELECT id FROM ce_events WHERE chat_id=?)""", (old,))
            if "ce_attendance_entries" in tables:
                # Preserve completed attendance by stable event ID; retire every
                # outstanding source-group code rather than retarget it.
                self.conn.execute("""UPDATE ce_attendance_entries SET state='revoked',code_digest=''
                    WHERE state='issued' AND event_id IN
                    (SELECT id FROM ce_events WHERE chat_id=?)""", (old,))
            if "shop_jobs" in tables:
                # Keep the already allocated code/orders; make queued sends a
                # deliberate admin retry, not automated replay.
                self.conn.execute("""UPDATE shop_orders SET state='retry' WHERE chat_id=? AND id IN
                    (SELECT subject_id FROM shop_jobs WHERE chat_id=? AND kind='code' AND status='queued')""", (old, old))
                self.conn.execute("""UPDATE shop_jobs SET
                    status=CASE WHEN kind='code' THEN 'failed' ELSE 'cancelled' END,
                    error='群迁移：未自动重发',not_before=0 WHERE chat_id=? AND status='queued'""", (old,))
            if "shop_stock_alerts" in tables:
                self.conn.execute("UPDATE shop_stock_alerts SET state='cancelled' WHERE chat_id=? AND state IN ('active','queued')", (old,))
            if "appeal_routes" in tables:
                self.conn.execute("""UPDATE appeal_routes SET primary_id=NULL,backup_id=NULL,reminder_minutes=0,
                    reminder_since=0,last_reminder_at=0 WHERE chat_id=?""", (old,))
            if "recipient" in tables.get("ops_incident_settings",set()):
                self.conn.execute("UPDATE ops_incident_settings SET recipient=0,notify=0,last_attempt=0 WHERE chat_id=?",(old,))
            # Lifetime lifecycle counters transfer, but old message revision
            # eviction floor must never classify a new group's messages.
            cols = tables.get("review_lifecycle_metrics",set())
            if {"evicted_update_id","evicted_at"} <= cols:
                self.conn.execute("""UPDATE review_lifecycle_metrics SET evicted_update_id=-1,evicted_at=0
                    WHERE chat_id=?""",(old,))
            for table in sorted(MOVE_CHAT | MOVE_CHAT_ALT):
                if table in tables:
                    col = SCOPED[table]
                    self.conn.execute(f"UPDATE {_q(table)} SET {_q(col)}=? WHERE {_q(col)}=?", (new, old))
            # Logs never fall back to a new unapproved destination. Owner may
            # re-enable and bind after checking target administrators.
            if "moderation_options" in tables:
                self.conn.execute("""INSERT INTO moderation_options(chat_id,option,enabled) VALUES(?,'dm_log',0)
                    ON CONFLICT(chat_id,option) DO UPDATE SET enabled=0""", (new,))
            for table in sorted(RETIRE_CHAT):
                if table in tables:
                    self.conn.execute(f"DELETE FROM {_q(table)} WHERE chat_id=?", (old,))
            receipt = json.dumps(counts, ensure_ascii=False, sort_keys=True)
            self.conn.execute("""UPDATE group_migrations SET state='done',new_title=?,completed_at=?,
                completed_by=?,receipt=? WHERE token=? AND state='waiting'""",
                (title[:120],int(time.time()),uid,receipt,token))
        # Cancel old in-memory challenge timers only AFTER durable success. Pending
        # deletes consult the hold gate and may not execute against either ID.
        self.engine.captcha.cancel_group(old)
        return self.get(token)

    async def confirm(self, bot, nonce, uid):
        p = self.previews.get(nonce)
        if not p or p.uid != uid or p.expires <= time.monotonic():
            raise MigrationBlocked("预览已失效，请重新查看")
        self.previews.pop(nonce, None)
        row = self.get(p.token)
        if not self.engine.is_owner(uid) or not row or row["state"] != "waiting":
            raise MigrationBlocked("没有权限或迁移已完成")
        try:
            target = await bot.get_chat(row["new_id"])
            member = await bot.get_chat_member(row["new_id"], uid)
            bot_member = await bot.get_chat_member(row["new_id"], bot.id)
        except TelegramError as exc:
            raise MigrationBlocked("无法实时确认超级群和成员权限；未迁移") from exc
        if target.id != row["new_id"] or target.type != ChatType.SUPERGROUP:
            raise MigrationBlocked("目标不是 Telegram 当前报告的超级群")
        if not (_admin(member) and _admin(bot_member) and self.engine.is_owner(uid)):
            raise MigrationBlocked("超管和机器人都须具备目标群删除及限制成员权限")
        if self.active_io.get(row["old_id"]) or self.active_io.get(row["new_id"]):
            raise MigrationBlocked("旧消息卡片或公告请求仍在处理，请稍后重新预览")
        if getattr(self.engine.order, "has_other_updates", lambda *_: False)(row["old_id"], row["new_id"]):
            raise MigrationBlocked("仍有其他消息/设置正在处理，请稍后重新预览")
        try:
            if p.mode == "keep":
                return self._keep_target(row, target.title or row["old_title"], uid)
            return self._move(row, target.title or row["old_title"], uid, p.digest)
        except sqlite3.Error as exc:
            logger.exception("Group migration transaction rolled back")
            raise MigrationBlocked("数据库迁移失败，已回滚；请重新预览或检查数据库") from exc

    def listing(self, offset=0):
        rows = self.conn.execute("""SELECT * FROM group_migrations ORDER BY (state='waiting') DESC, observed_at DESC
            LIMIT ? OFFSET ?""", (PAGE_SIZE+1,offset)).fetchall()
        text = ["🗂 普通群升级超级群 · 数据迁移", "只接受 Telegram 系统迁移事件；不会按名称/手填 ID 合并。",
                "收到事件后暂停旧群和目标群的新动作。主人预览、验证目标群管理权限后确认。"]
        buttons = []
        for row in rows[:PAGE_SIZE]:
            state = {"waiting":"待确认","done":"已迁移","abandoned":"未迁移／保留目标"}[row["state"]]
            text.append(f"• {row['old_id']} → {row['new_id']} ｜ {state}")
            buttons.append([_btn(f"{state} · {row['old_title'][:25] or row['old_id']}", "mg:view:"+row["token"])])
        if not rows:
            text.append("暂无 Telegram 通知的群升级事件。")
        nav = []
        if offset:
            nav.append(_btn("上一页", f"mg:list:{max(0,offset-PAGE_SIZE)}"))
        if len(rows)>PAGE_SIZE:
            nav.append(_btn("下一页", f"mg:list:{offset+PAGE_SIZE}"))
        if nav:
            buttons.append(nav)
        buttons.append([_btn("返回主菜单", "aiconf:back")])
        return "\n".join(text), _markup(buttons)

    def detail(self, token, uid):
        row = self.get(token)
        if not row:
            return "记录不存在。", _markup([[_btn("返回迁移列表", "mg:list")]])
        title = f"🗂 {row['old_id']} → {row['new_id']}"
        if row["state"] == "abandoned":
            return ((title + "\n✅ 保留目标独立数据，未迁移任何原群记录。旧群历史仍在本地。"
                    "\n目标仅按自己的允许资格运行，不继承原群允许列表。"),
                    _markup([[_btn("返回迁移列表","mg:list")]]))
        if row["state"] == "done":
            counts = json.loads(row["receipt"])
            tail = "✅ 已提交一次，不会重复迁移。"
            nonce = None
        else:
            row, counts, conflicts, nonce = self.preview(token, uid)
            tail = ("⚠️ 阻止迁移：\n" + "\n".join(conflicts[:20])) if conflicts else "预览有效 5 分钟；确认后实时检查目标权限。"
        count = lambda *tables: sum(counts.get(t, 0) for t in tables)
        lines = [
            title, f"旧群名：{row['old_title'][:80]}",
            f"配置/白名单：{count('group_settings','trusted_users','moderation_options','mv22_settings','ops_group_rollouts','world_group_settings')} 条",
            f"历史统计与审核记录：{count('user_stats','daily_metrics','action_logs','ai_attempt_daily','ai_provider_attempt_daily')} 条",
            f"商城商品、订单及兑换码：{count('community_products','shop_orders','shop_codes')} 条",
            f"抽奖：{count('community_raffles')} 份｜活动：{count('ce_events')} 份｜积分流水：{count('ce_points_ledger')} 条",
            f"旧消息相关凭据/案件：{count(*KEEP_CHAT,*KEEP_CHAT_ALT,*RETIRE_CHAT)} 条；保留原群 ID 或本地档案。",
            "旧消息/话题 ID、禁言/封禁卡、验证题和定时删除绝不映射到新群。",
            "未开奖活动中的抽奖将标记取消但保留报名者；不开奖、不重抽。已开奖结果保留。",
            "旧定时公告暂停，已分配兑换码不重复分配，未发通知需管理面板核对后手动重试。",
            "旧申诉与处罚按原群历史保留，不自动解封；请人工核实新群真实状态。",
            "私聊日志、申诉及独立运维接收人需在新群重新绑定；群级审核/商店/积分及试点设置迁移保留。",
            "已存在目标数据、发现未知表或正在处理的旧任务时阻止迁移，不覆盖、不猜测。",
            tail,
        ]
        buttons = [[_btn("确认迁移", "mg:ok:"+nonce)]] if nonce else []
        if row["state"] == "waiting":
            if self.can_keep_target(row):
                buttons.append([_btn("保留目标数据（不合并）", "mg:keep:"+token)])
            buttons.append([_btn("刷新预览", "mg:view:"+token)])
        buttons.append([_btn("返回迁移列表", "mg:list")])
        return "\n".join(lines), _markup(buttons)


async def observe_migration(update: Update, context):
    """Dedicated early handler: a migration status message is never moderated."""
    engine = context.application.bot_data["engine"]
    row, created = engine.group_migrations.record(update)
    if created:
        logger.info("Telegram group migration awaiting owner confirmation: %s -> %s", row["old_id"],row["new_id"])
        # Candidate durable before notification; /start remains recovery point if DM unavailable.
        for owner in engine.get_owner_ids():
            try:
                await context.bot.send_message(owner,
                    f"🗂 Telegram 通知普通群升级超级群：{row['old_id']} → {row['new_id']}。"
                    "\n暂缓两群自动动作；在私聊 /start → 群升级数据迁移预览后确认。",
                    reply_markup=_markup([[_btn("查看迁移预览","mg:view:"+row["token"])]]))
            except TelegramError:
                logger.warning("Migration owner DM unavailable")
    raise ApplicationHandlerStop


async def handle_migration_callback(update, context):
    q = update.callback_query
    engine = context.application.bot_data["engine"]
    chat = getattr(getattr(q,"message",None),"chat",None)
    uid = q.from_user.id
    if not chat or chat.type != ChatType.PRIVATE or chat.id != uid or not engine.is_owner(uid):
        await q.answer("仅机器人主人私聊可管理群迁移", show_alert=True)
        return
    service = engine.group_migrations
    parts = q.data.split(":")
    if parts[1] == "ok":
        try:
            row = await service.confirm(context.bot, parts[2], uid)
        except MigrationBlocked as exc:
            await q.answer(str(exc)[:190], show_alert=True)
            return
        text, markup = service.detail(row["token"],uid)
        await q.answer("迁移已提交成功" if row["state"]=="done" else "未迁移，已保留目标数据", show_alert=True)
    elif parts[1] == "keep":
        try:
            text, markup = service.keep_preview(parts[2],uid)
        except MigrationBlocked as exc:
            await q.answer(str(exc),show_alert=True)
            return
        await q.answer()
    elif parts[1] == "view":
        text, markup = service.detail(parts[2],uid)
        await q.answer()
    else:
        text, markup = service.listing(int(parts[2]) if len(parts)>2 else 0)
        await q.answer()
    try:
        await q.edit_message_text(text, reply_markup=markup)
    except TelegramError:
        pass
