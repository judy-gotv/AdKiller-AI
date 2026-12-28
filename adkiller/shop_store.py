"""Persistent stock, private fulfillment and group-scoped shop order history."""

from __future__ import annotations

from contextlib import contextmanager
import json
import re
import secrets
import sqlite3
from .group_migration import unheld_sql


MAX_STOCK = 100_000
KINDS = ("stock", "code", "pickup", "bundle")
ORDER_LABELS = {"pending": "待发放", "sent": "已发放", "retry": "待补发",
                "booked": "已预约", "picked": "已领取", "cancelled": "已取消"}
JOB_LABELS = {"queued": "排队中", "working": "发送中", "sent": "已完成",
              "failed": "失败", "cancelled": "已取消"}


class ShopError(ValueError):
    """A short, safe explanation suitable for an authorized panel."""


class ShopStore:
    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn
        self.can_notify = lambda chat_id: True
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS shop_windows (
                product_id INTEGER PRIMARY KEY, starts_at INTEGER NOT NULL,
                ends_at INTEGER NOT NULL, member_cap INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS shop_skus (
                id INTEGER PRIMARY KEY AUTOINCREMENT, product_id INTEGER NOT NULL,
                label TEXT NOT NULL, kind TEXT NOT NULL, stock INTEGER NOT NULL,
                UNIQUE(product_id, label)
            );
            CREATE TABLE IF NOT EXISTS shop_bundle_items (
                sku_id INTEGER NOT NULL, component_id INTEGER NOT NULL, quantity INTEGER NOT NULL,
                PRIMARY KEY (sku_id, component_id)
            );
            CREATE TABLE IF NOT EXISTS shop_codes (
                id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id INTEGER NOT NULL,
                sku_id INTEGER NOT NULL, code TEXT NOT NULL, order_id INTEGER UNIQUE,
                UNIQUE(chat_id, code)
            );
            CREATE INDEX IF NOT EXISTS shop_codes_stock ON shop_codes(sku_id, order_id);
            CREATE TABLE IF NOT EXISTS shop_pickup_slots (
                id INTEGER PRIMARY KEY AUTOINCREMENT, sku_id INTEGER NOT NULL,
                starts_at INTEGER NOT NULL, ends_at INTEGER NOT NULL,
                label TEXT NOT NULL, capacity INTEGER NOT NULL,
                UNIQUE(sku_id, starts_at)
            );
            CREATE TABLE IF NOT EXISTS shop_orders (
                id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL, product_id INTEGER NOT NULL, sku_id INTEGER NOT NULL,
                product TEXT NOT NULL, variant TEXT NOT NULL, kind TEXT NOT NULL,
                state TEXT NOT NULL, created_at INTEGER NOT NULL,
                slot_id INTEGER, pickup_token TEXT UNIQUE, contents TEXT NOT NULL DEFAULT '[]',
                request_token TEXT NOT NULL DEFAULT '',
                UNIQUE(chat_id,user_id,request_token)
            );
            CREATE INDEX IF NOT EXISTS shop_orders_member
                ON shop_orders(chat_id, user_id, product_id, id);
            CREATE INDEX IF NOT EXISTS shop_orders_slot ON shop_orders(slot_id, state);
            CREATE TABLE IF NOT EXISTS shop_order_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT, order_id INTEGER NOT NULL, actor_id INTEGER NOT NULL,
                action TEXT NOT NULL, at INTEGER NOT NULL
            );
            CREATE INDEX IF NOT EXISTS shop_order_events_order ON shop_order_events(order_id, id);
            CREATE TABLE IF NOT EXISTS shop_stock_alerts (
                id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id INTEGER NOT NULL,
                sku_id INTEGER NOT NULL, user_id INTEGER NOT NULL, state TEXT NOT NULL DEFAULT 'active'
            );
            CREATE UNIQUE INDEX IF NOT EXISTS shop_alert_one_pending
                ON shop_stock_alerts (sku_id, user_id) WHERE state IN ('active','queued');
            CREATE INDEX IF NOT EXISTS shop_alert_active ON shop_stock_alerts(state, chat_id);
            CREATE TABLE IF NOT EXISTS shop_jobs (
                id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id INTEGER NOT NULL, user_id INTEGER NOT NULL,
                kind TEXT NOT NULL, subject_id INTEGER NOT NULL,
                status TEXT NOT NULL DEFAULT 'queued', attempts INTEGER NOT NULL DEFAULT 0,
                touched_at INTEGER NOT NULL, error TEXT NOT NULL DEFAULT '',
                not_before INTEGER NOT NULL DEFAULT 0
            );
            CREATE INDEX IF NOT EXISTS shop_jobs_dispatch ON shop_jobs(status, id);
            CREATE INDEX IF NOT EXISTS shop_jobs_chat ON shop_jobs(chat_id, id);
        """)
        columns = {row["name"] for row in conn.execute("PRAGMA table_info(shop_jobs)")}
        if "not_before" not in columns:
            with conn:
                conn.execute("ALTER TABLE shop_jobs ADD COLUMN not_before INTEGER NOT NULL DEFAULT 0")

    @contextmanager
    def transaction(self):
        with self.conn:
            self.conn.execute("BEGIN IMMEDIATE")
            yield

    def of(self, sql, args=()):
        return self.conn.execute(sql, args).fetchone()

    def enabled(self, chat_id: int) -> bool:
        row = self.of("SELECT enabled FROM community_flags WHERE chat_id=? AND feature='shop'", (chat_id,))
        return bool(row and row["enabled"])

    def product(self, chat_id, product_id):
        return self.of("""SELECT p.*, COALESCE(w.starts_at,0) AS starts_at,
            COALESCE(w.ends_at,0) AS ends_at, COALESCE(w.member_cap,1) AS member_cap
            FROM community_products p LEFT JOIN shop_windows w ON p.id=w.product_id
            WHERE p.chat_id=? AND p.id=?""", (chat_id, product_id))

    @staticmethod
    def visible(product, now: int) -> bool:
        return bool(product and product["starts_at"] <= now
                    and (not product["ends_at"] or product["ends_at"] > now))

    def public_products(self, chat_id, now, offset=0, *, external_only=False):
        return self.conn.execute("""SELECT p.* FROM community_products p
            LEFT JOIN shop_windows w ON w.product_id=p.id
            WHERE p.chat_id=? AND (w.product_id IS NULL OR
                (w.starts_at<=? AND (w.ends_at=0 OR w.ends_at>?)))
            AND (p.url<>'' OR (?=0 AND EXISTS(SELECT 1 FROM shop_skus s WHERE s.product_id=p.id)))
            ORDER BY p.id LIMIT 11 OFFSET ?""", (chat_id, now, now, int(external_only), offset)).fetchall()

    def managed(self, chat_id, product_id):
        row = self.product(chat_id, product_id)
        return bool(row and (not row["url"] or self.skus(chat_id, product_id)
                    or self.of("SELECT 1 FROM shop_windows WHERE product_id=?", (product_id,))))

    def configure_product(self, chat_id, product_id, starts_at, ends_at, member_cap):
        if min(starts_at, ends_at) < 0 or (ends_at and ends_at <= starts_at) or not 1 <= member_cap <= 100:
            raise ShopError("请设置有效的上下架时间；每人上限必须是 1–100。")
        with self.transaction():
            if not self.product(chat_id, product_id):
                raise ShopError("没有找到该商品。")
            self.conn.execute("""INSERT INTO shop_windows VALUES (?,?,?,?)
                ON CONFLICT(product_id) DO UPDATE SET
                starts_at=excluded.starts_at, ends_at=excluded.ends_at, member_cap=excluded.member_cap""",
                (product_id, starts_at, ends_at, member_cap))

    def sku(self, chat_id, sku_id):
        return self.of("""SELECT s.*, p.name AS product, p.chat_id FROM shop_skus s
            JOIN community_products p ON p.id=s.product_id WHERE p.chat_id=? AND s.id=?""", (chat_id, sku_id))

    def skus(self, chat_id, product_id):
        return self.conn.execute("""SELECT s.* FROM shop_skus s JOIN community_products p
            ON p.id=s.product_id WHERE p.chat_id=? AND p.id=? ORDER BY s.id""", (chat_id, product_id)).fetchall()

    def create_sku(self, chat_id, product_id, label, kind, stock):
        if not label.strip() or len(label) > 45 or kind not in KINDS or not 0 <= stock <= MAX_STOCK:
            raise ShopError("规格名称 1–45 字，库存 0–100000。")
        if kind in ("code", "bundle") and stock != 0:
            raise ShopError("兑换码和礼包库存自动计算，请填 0。")
        with self.transaction():
            if not self.product(chat_id, product_id):
                raise ShopError("没有找到该商品。")
            if len(self.skus(chat_id, product_id)) >= 10:
                raise ShopError("单件商品最多 10 种规格。")
            try:
                return self.conn.execute("INSERT INTO shop_skus VALUES (NULL,?,?,?,?)",
                                         (product_id, label.strip(), kind, stock)).lastrowid
            except sqlite3.IntegrityError:
                raise ShopError("该商品已有同名规格。") from None

    def set_stock(self, chat_id, sku_id, stock, now):
        if not 0 <= stock <= MAX_STOCK:
            raise ShopError("库存要在 0–100000 之间。")
        with self.transaction():
            sku = self.sku(chat_id, sku_id)
            if not sku or sku["kind"] not in ("stock", "pickup"):
                raise ShopError("该规格库存不能手动修改。")
            self.conn.execute("UPDATE shop_skus SET stock=? WHERE id=?", (stock, sku_id))
            self._queue_restock(now, chat_id)

    def import_codes(self, chat_id, sku_id, raw_codes, now):
        raw_codes = tuple(dict.fromkeys(raw_codes))
        if not 1 <= len(raw_codes) <= 100 or any(not re.fullmatch(r"[^\s\x00-\x1f\x7f]{1,120}", c) for c in raw_codes):
            raise ShopError("每次导入 1–100 条有效兑换码，每行一个、最多 120 字，不含空白。")
        with self.transaction():
            sku = self.sku(chat_id, sku_id)
            if not sku or sku["kind"] != "code":
                raise ShopError("请先选择兑换码规格。")
            if self.stock(sku, now) + len(raw_codes) > MAX_STOCK:
                raise ShopError("兑换码库存已达上限。")
            stock = sum(self.conn.execute(
                "INSERT OR IGNORE INTO shop_codes (chat_id,sku_id,code) VALUES (?,?,?)",
                (chat_id, sku_id, code)).rowcount for code in raw_codes)
            self._queue_restock(now, chat_id)
            return stock

    def components(self, sku_id):
        return self.conn.execute("""SELECT s.id, s.label, s.kind, s.stock, p.name,
            p.chat_id, b.quantity FROM shop_bundle_items b
            LEFT JOIN shop_skus s ON s.id=b.component_id
            LEFT JOIN community_products p ON p.id=s.product_id WHERE b.sku_id=? ORDER BY b.component_id""",
            (sku_id,)).fetchall()

    def set_bundle(self, chat_id, sku_id, components, now):
        if not 2 <= len(components) <= 12 or any(not 1 <= q <= 99 for q in components.values()):
            raise ShopError("礼包需要 2–12 种不同规格，各 1–99 件。")
        with self.transaction():
            sku = self.sku(chat_id, sku_id)
            if not sku or sku["kind"] != "bundle":
                raise ShopError("请选择礼包规格。")
            for cid in components:
                component = self.sku(chat_id, cid)
                if not component or component["kind"] != "stock" or component["product_id"] == sku["product_id"]:
                    raise ShopError("礼包只接受本群其他商品的普通库存规格，不接受嵌套礼包。")
            self.conn.execute("DELETE FROM shop_bundle_items WHERE sku_id=?", (sku_id,))
            self.conn.executemany("INSERT INTO shop_bundle_items VALUES (?,?,?)",
                                  [(sku_id, cid, qty) for cid, qty in components.items()])
            self._queue_restock(now, chat_id)

    def slots(self, sku_id, now):
        return self.conn.execute("""SELECT s.*, s.capacity-(SELECT COUNT(*) FROM shop_orders o
            WHERE o.slot_id=s.id AND o.state IN ('booked','picked')) AS available
            FROM shop_pickup_slots s WHERE s.sku_id=? AND s.ends_at>? ORDER BY s.starts_at LIMIT 10""",
            (sku_id, now)).fetchall()

    def add_slot(self, chat_id, sku_id, starts_at, ends_at, label, capacity, now):
        if not now <= starts_at < ends_at <= now + 366 * 86400 or not label.strip() or len(label) > 110 or not 1 <= capacity <= 999:
            raise ShopError("请输入未来一年内的有效时段、取货说明（最多 110 字）和名额（1–999）。")
        with self.transaction():
            sku = self.sku(chat_id, sku_id)
            if not sku or sku["kind"] != "pickup":
                raise ShopError("请选择自提规格。")
            if len(self.slots(sku_id, now)) >= 10:
                raise ShopError("每个规格最多 10 个未结束时段。")
            try:
                slot = self.conn.execute("INSERT INTO shop_pickup_slots VALUES (NULL,?,?,?,?,?)",
                                         (sku_id, starts_at, ends_at, label.strip(), capacity)).lastrowid
            except sqlite3.IntegrityError:
                raise ShopError("该规格已有同一开始时间的时段。") from None
            self._queue_restock(now, chat_id)
            return slot

    def stock(self, sku, now):
        kind = sku["kind"]
        if kind == "code":
            return self.of("SELECT COUNT(*) FROM shop_codes WHERE sku_id=? AND order_id IS NULL",
                           (sku["id"],))[0]
        if kind == "bundle":
            parts = self.components(sku["id"])
            if len(parts) < 2 or any(p["chat_id"] is None or p["kind"] != "stock" for p in parts):
                return 0
            return min(p["stock"] // p["quantity"] for p in parts)
        if kind == "pickup":
            return min(sku["stock"], sum(max(0, r["available"]) for r in self.slots(sku["id"], now)))
        return sku["stock"]

    def _event(self, oid, user, action, now):
        self.conn.execute("INSERT INTO shop_order_events (order_id, actor_id, action, at) VALUES (?,?,?,?)",
                          (oid, user, action, now))

    def order(self, chat_id, order_id, user_id=None):
        values = [chat_id, order_id]
        sql = "SELECT o.*, s.label AS pickup_place,s.starts_at,s.ends_at FROM shop_orders o LEFT JOIN shop_pickup_slots s ON s.id=o.slot_id WHERE o.chat_id=? AND o.id=?"
        if user_id is not None:
            sql += " AND o.user_id=?"
            values.append(user_id)
        return self.of(sql, values)

    def orders(self, chat_id, *, offset=0, user_id=None):
        values = [chat_id]
        sql = "SELECT * FROM shop_orders WHERE chat_id=?"
        if user_id is not None:
            sql += " AND user_id=?"
            values.append(user_id)
        return self.conn.execute(sql + " ORDER BY id DESC LIMIT 9 OFFSET ?", (*values, offset)).fetchall()

    def events(self, chat_id, oid):
        return self.conn.execute("""SELECT e.* FROM shop_order_events e JOIN shop_orders o ON o.id=e.order_id
            WHERE o.chat_id=? AND o.id=? ORDER BY e.id DESC LIMIT 8""", (chat_id, oid)).fetchall()

    def _job(self, chat_id, uid, kind, oid, now):
        return self.conn.execute("""INSERT INTO shop_jobs (chat_id,user_id,kind,subject_id,touched_at)
            VALUES(?,?,?,?,?)""", (chat_id, uid, kind, oid, now)).lastrowid

    def claim(self, chat_id, uid, sku_id, slot_id, now, request_token):
        if not request_token or len(request_token) > 64:
            raise ShopError("请重新打开商品并确认领取。")
        with self.transaction():
            previous = self.of("SELECT id FROM shop_orders WHERE chat_id=? AND user_id=? AND request_token=?",
                               (chat_id, uid, request_token))
            if previous:
                return previous["id"]
            sku = self.sku(chat_id, sku_id)
            product = self.product(chat_id, sku["product_id"]) if sku else None
            if not self.enabled(chat_id) or not self.visible(product, now):
                raise ShopError("商品未上架或商城已关闭。")
            count = self.of("""SELECT COUNT(*) FROM shop_orders WHERE chat_id=? AND user_id=?
                AND product_id=? AND state<>'cancelled'""", (chat_id, uid, product["id"]))[0]
            if count >= product["member_cap"]:
                raise ShopError("已达该商品的每人领取上限。")
            if self.stock(sku, now) <= 0:
                raise ShopError("库存不足或没有可选时段。")
            kind = sku["kind"]
            if kind == "pickup":
                slot = next((r for r in self.slots(sku_id, now)
                             if r["id"] == slot_id and r["available"] > 0), None)
                if not slot:
                    raise ShopError("请选择还有名额的自提时段。")
            elif slot_id:
                raise ShopError("该规格不支持预约。")
            parts = self.components(sku_id) if kind == "bundle" else []
            contents = json.dumps([(r["name"], r["label"], r["quantity"]) for r in parts], ensure_ascii=False)
            pickup_token = secrets.token_hex(8).upper() if kind == "pickup" else None
            oid = self.conn.execute("""INSERT INTO shop_orders
                (chat_id,user_id,product_id,sku_id,product,variant,kind,state,created_at,slot_id,pickup_token,contents,request_token)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (chat_id, uid, product["id"], sku_id, product["name"], sku["label"], kind,
                 "booked" if kind == "pickup" else "pending", now, slot_id or None,
                 pickup_token, contents, request_token)).lastrowid
            if kind == "code":
                assigned = self.conn.execute("""UPDATE shop_codes SET order_id=? WHERE id=(
                    SELECT id FROM shop_codes WHERE sku_id=? AND order_id IS NULL ORDER BY id LIMIT 1)""",
                    (oid, sku_id))
                if assigned.rowcount != 1:
                    raise ShopError("兑换码已领完。")
                self._job(chat_id, uid, "code", oid, now)
            else:
                required = [(r["id"], r["quantity"]) for r in parts] if kind == "bundle" else [(sku_id, 1)]
                for cid, qty in required:
                    used = self.conn.execute("UPDATE shop_skus SET stock=stock-? WHERE id=? AND stock>=?",
                                             (qty, cid, qty))
                    if used.rowcount != 1:
                        raise ShopError("有商品库存不足，未提交订单。")
            self._event(oid, uid, "已创建订单", now)
            return oid

    def change_pickup(self, chat_id, uid, order_id, slot_id, now):
        with self.transaction():
            row = self.order(chat_id, order_id, uid)
            if not row or row["state"] != "booked" or row["ends_at"] <= now:
                raise ShopError("该预约已不能改期或取消。")
            if slot_id and slot_id == row["slot_id"]:
                return
            if slot_id:
                sku = self.sku(chat_id, row["sku_id"])
                if not sku or not self.enabled(chat_id):
                    raise ShopError("该规格已下架，暂不能改期。")
                target = next((s for s in self.slots(row["sku_id"], now)
                               if s["id"] == slot_id and s["available"] > 0), None)
                if not target:
                    raise ShopError("该时段已满或结束。")
                self.conn.execute("UPDATE shop_orders SET slot_id=?, pickup_token=? WHERE id=?",
                                  (slot_id, secrets.token_hex(8).upper(), order_id))
                self._event(order_id, uid, "已改约（原领取码作废）", now)
            else:
                self.conn.execute("UPDATE shop_orders SET state='cancelled', pickup_token=NULL WHERE id=?",
                                  (order_id,))
                self.conn.execute("UPDATE shop_skus SET stock=stock+1 WHERE id=? AND stock<?",
                                  (row["sku_id"], MAX_STOCK))
                self._event(order_id, uid, "已取消预约", now)
            self._queue_restock(now, chat_id)

    def verify_pickup(self, chat_id, admin, token, now):
        with self.transaction():
            row = self.of("SELECT id FROM shop_orders WHERE chat_id=? AND pickup_token=?", (chat_id, token.upper()))
            order = self.order(chat_id, row["id"]) if row else None
            if not order or order["state"] != "booked" or not order["starts_at"] <= now < order["ends_at"]:
                raise ShopError("领取码无效、已使用或当前不在预约时段。")
            self.conn.execute("UPDATE shop_orders SET state='picked', pickup_token=NULL WHERE id=?", (order["id"],))
            self._event(order["id"], admin, "管理员已核销", now)
            return order["id"]

    def update_order(self, chat_id, oid, actor, action, now):
        with self.transaction():
            row = self.order(chat_id, oid)
            if not row or row["state"] in ("cancelled", "picked", "booked"):
                raise ShopError("此订单不支持此操作。")
            if action == "resend" and row["kind"] == "code":
                active = self.of("""SELECT id FROM shop_jobs WHERE chat_id=? AND kind='code' AND subject_id=?
                    AND status IN ('queued','working')""", (chat_id, oid))
                if active:
                    raise ShopError("已排队发送，请稍后重试。")
                self._job(chat_id, row["user_id"], "code", oid, now)
                self.conn.execute("UPDATE shop_orders SET state='retry' WHERE id=?", (oid,))
                self._event(oid, actor, "安排补发原兑换码", now)
            elif action in ("sent", "retry") and row["kind"] in ("stock", "bundle"):
                self.conn.execute("UPDATE shop_orders SET state=? WHERE id=?", (action, oid))
                self._event(oid, actor, "标记已发放" if action == "sent" else "标记待补发", now)
            else:
                raise ShopError("该订单不能执行此操作。")

    def alert_status(self, chat_id, uid, sid):
        return self.of("""SELECT * FROM shop_stock_alerts WHERE chat_id=? AND user_id=? AND sku_id=?
            AND state IN ('active','queued')""", (chat_id, uid, sid))

    def subscribe(self, chat_id, uid, sid, enable, now):
        with self.transaction():
            current = self.alert_status(chat_id, uid, sid)
            if enable:
                if current:
                    return
                sku = self.sku(chat_id, sid)
                if not sku or not self.enabled(chat_id) or not self.visible(self.product(chat_id, sku["product_id"]), now):
                    raise ShopError("该商品暂不支持订阅。")
                if self.stock(sku, now):
                    raise ShopError("该规格还有库存，可直接领取。")
                if self.of("""SELECT COUNT(*) FROM shop_stock_alerts WHERE chat_id=? AND user_id=?
                    AND state IN ('active','queued')""", (chat_id, uid))[0] >= 30:
                    raise ShopError("本群最多订阅 30 个缺货提醒。")
                self.conn.execute("INSERT INTO shop_stock_alerts (chat_id,sku_id,user_id) VALUES (?,?,?)",
                                  (chat_id, sid, uid))
            elif current:
                self.conn.execute("UPDATE shop_stock_alerts SET state='cancelled' WHERE id=?", (current["id"],))
                self.conn.execute("""UPDATE shop_jobs SET status='cancelled'
                    WHERE kind='restock' AND subject_id=? AND status IN ('queued','failed')""", (current["id"],))

    def _queue_restock(self, now, chat_id=None):
        args = () if chat_id is None else (chat_id,)
        rows = self.conn.execute("""SELECT a.*, s.product_id FROM shop_stock_alerts a
            JOIN shop_skus s ON s.id=a.sku_id JOIN community_products p ON p.id=s.product_id
            JOIN community_flags f ON f.chat_id=a.chat_id AND f.feature='shop' AND f.enabled=1
            LEFT JOIN shop_windows w ON w.product_id=p.id
            WHERE a.state='active' AND (w.product_id IS NULL OR (w.starts_at<=?
            AND (w.ends_at=0 OR w.ends_at>?)))""" + ("" if chat_id is None else " AND a.chat_id=?"),
            (now, now, *args))
        availability = {}
        for row in rows:
            if not self.can_notify(row["chat_id"]):
                continue
            sid = row["sku_id"]
            if sid not in availability:
                sku = self.sku(row["chat_id"], sid)
                availability[sid] = bool(sku and self.stock(sku, now) > 0)
            if availability[sid]:
                self.conn.execute("UPDATE shop_stock_alerts SET state='queued' WHERE id=?", (row["id"],))
                self._job(row["chat_id"], row["user_id"], "restock", row["id"], now)

    def jobs(self, chat_id, offset=0):
        return self.conn.execute("""SELECT * FROM shop_jobs WHERE chat_id=? ORDER BY id DESC LIMIT 7 OFFSET ?""",
                                 (chat_id, offset)).fetchall()

    def job(self, chat_id, jid):
        return self.of("SELECT * FROM shop_jobs WHERE chat_id=? AND id=?", (chat_id, jid))

    def retry(self, chat_id, job_id, now, actor=0, *, expected_attempts=None):
        with self.transaction():
            job = self.job(chat_id, job_id)
            if (not job or job["status"] != "failed"
                or expected_attempts is not None and expected_attempts != job["attempts"]):
                return False
            if job["kind"] == "restock":
                if not self.of("SELECT id FROM shop_stock_alerts WHERE id=? AND state='queued'",
                               (job["subject_id"],)):
                    return False
            if job["kind"] == "code":
                if self.of("""SELECT 1 FROM shop_jobs WHERE chat_id=? AND subject_id=? AND kind='code'
                    AND id>? AND status IN ('queued','working','sent')""", (chat_id, job["subject_id"], job_id)):
                    return False
                self._event(job["subject_id"], actor, "重新发送同一兑换码", now)
            self.conn.execute("UPDATE shop_jobs SET status='queued', touched_at=?, not_before=?, error='' WHERE id=?",
                              (now, now, job_id))
            return True

    def next_jobs(self, now):
        with self.transaction():
            self._queue_restock(now)
            return self.conn.execute("""SELECT * FROM shop_jobs WHERE status='queued' AND not_before<=?"""
                + unheld_sql(self.conn, "shop_jobs.chat_id") + " ORDER BY id LIMIT 25", (now,)).fetchall()

    def start_job(self, jid, now):
        with self.conn:
            return self.conn.execute("""UPDATE shop_jobs SET status='working', attempts=attempts+1,
                touched_at=? WHERE id=? AND status='queued'""", (now, jid)).rowcount == 1

    def retry_after(self, job, now, wait):
        with self.conn:
            self.conn.execute("""UPDATE shop_jobs SET status='queued', touched_at=?,
                not_before=?, error='服务限流，任务已排队' WHERE id=? AND status='working'""",
                (now, now + max(1, wait), job["id"]))

    def defer_restock(self, job, now):
        # Pilot/shop pause must not discard the member's opt-in.
        with self.transaction():
            self.conn.execute("UPDATE shop_jobs SET status='cancelled', touched_at=? WHERE id=? AND status='working'",
                              (now, job["id"]))
            self.conn.execute("UPDATE shop_stock_alerts SET state='active' WHERE id=? AND state='queued'",
                              (job["subject_id"],))

    def recover_jobs(self, now):
        # A process may have died after Telegram accepted a message. Do not replay that send automatically.
        with self.transaction():
            for r in self.conn.execute("SELECT * FROM shop_jobs WHERE status='working' AND touched_at<?",
                                       (now-120,)).fetchall():
                self._finish(r, "failed", now, "发送结果未确认")

    def _finish(self, job, status, now, error=""):
        changed = self.conn.execute("""UPDATE shop_jobs SET status=?, touched_at=?, error=?
            WHERE id=? AND status='working'""", (status, now, error, job["id"])).rowcount
        if not changed:
            return
        if job["kind"] == "code":
            self.conn.execute("UPDATE shop_orders SET state=? WHERE chat_id=? AND id=?",
                              ("sent" if status == "sent" else "retry", job["chat_id"], job["subject_id"]))
            self._event(job["subject_id"], 0, "兑换码已发放" if status == "sent" else "兑换码发送未完成", now)
        elif status in ("sent", "cancelled"):
            self.conn.execute("UPDATE shop_stock_alerts SET state=? WHERE id=? AND state='queued'",
                              (status, job["subject_id"]))

    def finish_job(self, job, status, now, error=""):
        with self.conn:
            self._finish(job, status, now, error)

    def content_for_job(self, job, now):
        if job["kind"] == "code":
            row = self.order(job["chat_id"], job["subject_id"], job["user_id"])
            code = self.of("SELECT code FROM shop_codes WHERE chat_id=? AND order_id=?",
                           (job["chat_id"], job["subject_id"]))
            return ((f"订单 #{row['id']} · {row['product']} / {row['variant']}\n"
                     f"你的兑换码：\n{code['code']}\n请勿转发给他人。") if row and code else None)
        row = self.of("SELECT * FROM shop_stock_alerts WHERE id=? AND state='queued'", (job["subject_id"],))
        sku = self.sku(job["chat_id"], row["sku_id"]) if row else None
        if not sku or not self.enabled(job["chat_id"]) or not self.visible(self.product(job["chat_id"], sku["product_id"]), now):
            return None
        return f"🛒 到货提醒：{sku['product']} / {sku['label']} 已补货。此提醒不代表预留，库存以领取时为准。"
