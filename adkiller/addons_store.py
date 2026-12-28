"""Persistent, group-scoped state for optional community features."""

from __future__ import annotations

import json
import random
import sqlite3
import time

from .group_migration import unheld_sql
from .shop_store import ShopStore


class AddonStore:
    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn
        self.can_finish_raffle = lambda chat_id: True
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS community_flags (
                chat_id INTEGER NOT NULL, feature TEXT NOT NULL,
                enabled INTEGER NOT NULL, PRIMARY KEY (chat_id, feature)
            );
            CREATE TABLE IF NOT EXISTS community_products (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                chat_id INTEGER NOT NULL, name TEXT NOT NULL, price TEXT NOT NULL,
                url TEXT NOT NULL, photo TEXT NOT NULL DEFAULT ''
            );
            CREATE INDEX IF NOT EXISTS community_products_chat
                ON community_products (chat_id, id);
            CREATE TABLE IF NOT EXISTS community_raffles (
                id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id INTEGER NOT NULL,
                thread_id INTEGER, message_id INTEGER, prize TEXT NOT NULL,
                closes_at INTEGER NOT NULL, winner_count INTEGER NOT NULL,
                status TEXT NOT NULL DEFAULT 'open',
                winners TEXT NOT NULL DEFAULT '[]',
                entrant_count INTEGER NOT NULL DEFAULT 0,
                title TEXT NOT NULL DEFAULT '',
                prize_quantity INTEGER NOT NULL DEFAULT 0,
                timezone_minutes INTEGER NOT NULL DEFAULT 0,
                announced INTEGER NOT NULL DEFAULT 0
            );
            CREATE UNIQUE INDEX IF NOT EXISTS community_raffles_one_open
                ON community_raffles (chat_id) WHERE status = 'open';
            CREATE INDEX IF NOT EXISTS community_raffles_deadlines
                ON community_raffles (status, closes_at);
            CREATE INDEX IF NOT EXISTS community_raffles_publish_queue
                ON community_raffles (id) WHERE announced = 0 AND status <> 'open';
            CREATE TABLE IF NOT EXISTS community_raffle_entries (
                raffle_id INTEGER NOT NULL, user_id INTEGER NOT NULL, name TEXT NOT NULL,
                PRIMARY KEY (raffle_id, user_id)
            );
        """)

        columns = {row["name"] for row in conn.execute("PRAGMA table_info(community_raffles)")}
        with conn:
            for name, ddl in (
                ("title", "TEXT NOT NULL DEFAULT ''"),
                ("prize_quantity", "INTEGER NOT NULL DEFAULT 0"),
                ("timezone_minutes", "INTEGER NOT NULL DEFAULT 0"),
            ):
                if name not in columns:
                    conn.execute(f"ALTER TABLE community_raffles ADD COLUMN {name} {ddl}")

        self.shop = ShopStore(conn)

    def enabled(self, chat_id: int, feature: str) -> bool:
        row = self.conn.execute(
            "SELECT enabled FROM community_flags WHERE chat_id=? AND feature=?", (chat_id, feature)
        ).fetchone()
        return bool(row and row["enabled"])

    def set_enabled(self, chat_id: int, feature: str, enabled: bool) -> None:
        with self.conn:
            self.conn.execute(
                """INSERT INTO community_flags (chat_id, feature, enabled) VALUES (?, ?, ?)
                   ON CONFLICT(chat_id, feature) DO UPDATE SET enabled=excluded.enabled""",
                (chat_id, feature, int(enabled)),
            )
            if feature == "raffle" and not enabled:
                self._cancel_open(chat_id)

    def add_product(self, chat_id: int, name: str, price: str, url: str, photo: str = "") -> int | None:
        with self.conn:
            result = self.conn.execute(
                """INSERT INTO community_products (chat_id, name, price, url, photo)
                   SELECT ?, ?, ?, ?, ?
                   WHERE (SELECT COUNT(*) FROM community_products WHERE chat_id=?) < 50""",
                (chat_id, name, price, url, photo, chat_id),
            )
            return result.lastrowid if result.rowcount else None

    def remove_product(self, chat_id: int, product_id: int, *, managed: bool = False) -> bool:
        with self.conn:
            if not managed and self.shop.managed(chat_id, product_id):
                return False
            result = self.conn.execute(
                "DELETE FROM community_products WHERE chat_id=? AND id=?", (chat_id, product_id)
            )
            if result.rowcount == 1:
                self.conn.execute("""UPDATE shop_stock_alerts SET state='cancelled' WHERE chat_id=?
                    AND sku_id IN (SELECT id FROM shop_skus WHERE product_id=?)
                    AND state IN ('active','queued')""", (chat_id, product_id))
                return True
            return False

    def products(self, chat_id: int, offset: int = 0) -> list[sqlite3.Row]:
        return self.conn.execute(
            "SELECT * FROM community_products WHERE chat_id=? ORDER BY id LIMIT 11 OFFSET ?",
            (chat_id, offset),
        ).fetchall()

    def legacy_products(self, chat_id: int, offset: int = 0) -> list[sqlite3.Row]:
        rows = self.shop.public_products(chat_id, int(time.time()), offset, external_only=True)
        return rows

    def product(self, chat_id: int, product_id: int) -> sqlite3.Row | None:
        return self.conn.execute(
            "SELECT * FROM community_products WHERE chat_id=? AND id=?", (chat_id, product_id)
        ).fetchone()

    def create_raffle(
        self, chat_id: int, thread_id: int | None, prize: str, closes_at: int, winners: int,
        *, title: str = "", quantity: int | None = None, timezone_minutes: int = 0,
    ) -> int | None:
        quantity = winners if quantity is None else quantity
        if not 1 <= winners <= min(quantity, 10) or not 1 <= quantity <= 9999:
            raise ValueError("Invalid winner count or quantity")
        if not -720 <= timezone_minutes <= 840:
            raise ValueError("Invalid time zone")
        with self.conn:
            result = self.conn.execute(
                """INSERT OR IGNORE INTO community_raffles
                   (chat_id, thread_id, prize, closes_at, winner_count, title, prize_quantity, timezone_minutes)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (chat_id, thread_id, prize, closes_at, winners, title, quantity, timezone_minutes),
            )
            return result.lastrowid if result.rowcount else None

    def raffle(self, raffle_id: int) -> sqlite3.Row | None:
        return self.conn.execute("SELECT * FROM community_raffles WHERE id=?", (raffle_id,)).fetchone()

    def active_raffle(self, chat_id: int) -> sqlite3.Row | None:
        return self.conn.execute(
            "SELECT * FROM community_raffles WHERE chat_id=? AND status='open'", (chat_id,)
        ).fetchone()

    def recent_raffles(self, chat_id: int) -> list[sqlite3.Row]:
        return self.conn.execute(
            "SELECT * FROM community_raffles WHERE chat_id=? AND status<>'open' ORDER BY id DESC LIMIT 5",
            (chat_id,),
        ).fetchall()

    def attach_card(self, raffle_id: int, message_id: int) -> None:
        with self.conn:
            self.conn.execute(
                "UPDATE community_raffles SET message_id=? WHERE id=? AND message_id IS NULL",
                (message_id, raffle_id),
            )

    def enter(self, raffle_id: int, chat_id: int, card_id: int, user_id: int, name: str, now: int) -> str:
        with self.conn:
            self.conn.execute("BEGIN IMMEDIATE")
            row = self.raffle(raffle_id)
            if (
                not row or row["chat_id"] != chat_id or row["message_id"] != card_id
                or row["status"] != "open" or row["closes_at"] <= now
                or not self.enabled(chat_id, "raffle")
            ):
                return "closed"
            result = self.conn.execute(
                "INSERT OR IGNORE INTO community_raffle_entries VALUES (?, ?, ?)",
                (raffle_id, user_id, name),
            )
            return "joined" if result.rowcount else "duplicate"

    def _cancel_open(self, chat_id: int) -> bool:
        row = self.active_raffle(chat_id)
        if not row:
            return False
        self.conn.execute("UPDATE community_raffles SET status='cancelled' WHERE id=?", (row["id"],))
        self.conn.execute("DELETE FROM community_raffle_entries WHERE raffle_id=?", (row["id"],))
        return True

    def cancel_open(self, chat_id: int, now: int, *, raffle_id: int | None = None) -> bool:
        with self.conn:
            row = self.active_raffle(chat_id)
            return bool(
                row and row["closes_at"] > now
                and (raffle_id is None or row["id"] == raffle_id)
                and self._cancel_open(chat_id)
            )

    def finish_due(self, now: int) -> None:
        with self.conn:
            self.conn.execute("BEGIN IMMEDIATE")
            rows = self.conn.execute(
                "SELECT * FROM community_raffles WHERE status='open' AND closes_at<=?"
                + unheld_sql(self.conn, "community_raffles.chat_id") + " LIMIT 50", (now,)
            ).fetchall()
            for row in rows:
                if not self.can_finish_raffle(row["chat_id"]):
                    continue
                people = self.conn.execute(
                    "SELECT user_id, name FROM community_raffle_entries WHERE raffle_id=?", (row["id"],)
                ).fetchall()
                winners = random.SystemRandom().sample(people, min(len(people), row["winner_count"]))
                self.conn.execute(
                    """UPDATE community_raffles SET status=?, winners=?, entrant_count=?
                       WHERE id=?""",
                    ("drawn" if row["message_id"] else "cancelled",
                     json.dumps([list(w) for w in winners], ensure_ascii=False), len(people), row["id"]),
                )
                self.conn.execute("DELETE FROM community_raffle_entries WHERE raffle_id=?", (row["id"],))

    def unpublished(self, now: int) -> list[sqlite3.Row]:
        return self.conn.execute(
            """SELECT * FROM community_raffles
               WHERE announced=0 AND status<>'open' AND closes_at >= ?"""
               + unheld_sql(self.conn, "community_raffles.chat_id") + " ORDER BY id LIMIT 50", (now - 86400,)
        ).fetchall()

    def mark_announced(self, raffle_id: int) -> None:
        with self.conn:
            self.conn.execute("UPDATE community_raffles SET announced=1 WHERE id=?", (raffle_id,))
