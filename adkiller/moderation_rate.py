"""Bounded, fail-closed Telegram moderation flood-limit recovery.

This is intentionally *not* a bot-wide networking retry layer. An explicit
RetryAfter means Telegram rejected the mutation. An uncertain transport error
does not. Only the exact source deletion / reply-bound warning may wait and
retry: no historical deletions, ban, mute, channel or manual action replays.
Deferred work exists only in the original live coroutine. SQLite stores
counters and a preference, never mutation arguments or replay jobs.
"""
from __future__ import annotations

import asyncio
import math
import sqlite3
import time
from dataclasses import asdict
from typing import Any, Awaitable, Callable

from telegram.constants import ChatMemberStatus
from telegram.error import BadRequest, Forbidden, RetryAfter, TelegramError

MAX_WAIT = 15.0
MAX_PENDING = 12
MAX_PENDING_GROUP = 3
MAX_SOURCE_AGE = 48 * 3600
MARGIN = 0.05
_FIELDS = (
    "limited", "queued", "retried", "recovered", "deferred_sent",
    "deferred_succeeded", "suppressed", "retry_failed", "unknown",
)


class RateActionSkipped(TelegramError):
    """Mutation definitively rejected by flood limit or never dispatched."""


class RateActionUncertain(TelegramError):
    """A deferred/retried mutation was dispatched, but its outcome is unknown."""


def is_definite_rejection(exc: BaseException) -> bool:
    return isinstance(exc, (RetryAfter, RateActionSkipped, BadRequest, Forbidden))


def _retry_delay(exc: RetryAfter) -> float:
    raw = exc.retry_after
    if hasattr(raw, "total_seconds"):
        raw = raw.total_seconds()
    try:
        delay = float(raw)
    except (TypeError, ValueError, OverflowError):
        delay = MAX_WAIT + 1
    # Do not turn invalid data into an immediate retry.
    return delay if math.isfinite(delay) and delay >= 0 else MAX_WAIT + 1


class ModerationRateLimiter:
    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn
        self.conn.execute("""
            CREATE TABLE IF NOT EXISTS tg_rate_metrics(
                chat_id INTEGER PRIMARY KEY,
                retry_enabled INTEGER NOT NULL DEFAULT 1,
                preference_revision INTEGER NOT NULL DEFAULT 0,
                limited INTEGER NOT NULL DEFAULT 0,
                queued INTEGER NOT NULL DEFAULT 0,
                retried INTEGER NOT NULL DEFAULT 0,
                recovered INTEGER NOT NULL DEFAULT 0,
                deferred_sent INTEGER NOT NULL DEFAULT 0,
                deferred_succeeded INTEGER NOT NULL DEFAULT 0,
                suppressed INTEGER NOT NULL DEFAULT 0,
                retry_failed INTEGER NOT NULL DEFAULT 0,
                unknown INTEGER NOT NULL DEFAULT 0
            )
        """)
        self.conn.commit()
        self.cooldown_until = 0.0
        self.pending: dict[object, int] = {}
        self.active: set[tuple] = set()
        self.drain = asyncio.Lock()

    def _ensure(self, cid: int) -> None:
        self.conn.execute("INSERT OR IGNORE INTO tg_rate_metrics(chat_id) VALUES(?)", (cid,))

    def _record(self, cid: int, name: str) -> None:
        if name not in _FIELDS:
            raise ValueError("unknown rate counter")
        with self.conn:
            self._ensure(cid)
            self.conn.execute(f"UPDATE tg_rate_metrics SET {name}={name}+1 WHERE chat_id=?", (cid,))

    def preference(self, cid: int) -> tuple[bool, int]:
        row = self.conn.execute(
            "SELECT retry_enabled,preference_revision FROM tg_rate_metrics WHERE chat_id=?", (cid,),
        ).fetchone()
        return (bool(row[0]), int(row[1])) if row else (True, 0)

    def toggle(self, cid: int) -> bool:
        with self.conn:
            self._ensure(cid)
            self.conn.execute("""UPDATE tg_rate_metrics
                SET retry_enabled=1-retry_enabled,preference_revision=preference_revision+1
                WHERE chat_id=?""", (cid,))
            return self.preference(cid)[0]

    def stats(self, cid: int) -> dict[str, int]:
        row = self.conn.execute(f"SELECT {','.join(_FIELDS)} FROM tg_rate_metrics WHERE chat_id=?", (cid,)).fetchone()
        return dict(zip(_FIELDS, row)) if row else dict.fromkeys(_FIELDS, 0)

    def waiting(self, cid: int) -> int:
        return sum(queued_cid == cid for queued_cid in self.pending.values())

    def remaining(self) -> int:
        return max(0, math.ceil(self.cooldown_until - time.monotonic()))

    def _reject(self, cid: int, reason: str) -> RateActionSkipped:
        self._record(cid, "suppressed")
        return RateActionSkipped(reason)

    def _on_limit(self, cid: int, exc: RetryAfter) -> None:
        self._record(cid, "limited")
        self.cooldown_until = max(self.cooldown_until, time.monotonic() + _retry_delay(exc) + MARGIN)

    async def _send(self, cid: int, perform: Callable[[], Awaitable[Any]]) -> Any:
        try:
            return await perform()
        except RetryAfter as exc:
            self._on_limit(cid, exc)
            raise
        except asyncio.CancelledError:
            # No automatic follow-up. Once the request was dispatched, cancellation
            # cannot prove the remote outcome.
            self._record(cid, "unknown")
            raise
        except TelegramError as exc:
            if not is_definite_rejection(exc):
                self._record(cid, "unknown")
            raise

    async def call(
        self, cid: int, perform: Callable[[], Awaitable[Any]], *,
        revalidate: Callable[[], Awaitable[bool]] | None = None,
        operation_key: tuple | None = None,
    ) -> Any:
        # An operation in the waiting/retry phase remains in-flight. A second
        # update for the same source or target may not race its mutation.
        key = (cid, *operation_key) if operation_key is not None else None
        if key is not None and key in self.active:
            raise self._reject(cid, "安全处置：同一操作正在处理，不重复执行")
        if key is not None:
            self.active.add(key)
        try:
            return await self._call(cid, perform, revalidate=revalidate)
        finally:
            if key is not None:
                self.active.discard(key)

    async def _call(
        self, cid: int, perform: Callable[[], Awaitable[Any]], *,
        revalidate: Callable[[], Awaitable[bool]] | None = None,
    ) -> Any:
        deadline = time.monotonic() + MAX_WAIT
        retry = False
        if self.cooldown_until <= time.monotonic():
            try:
                return await self._send(cid, perform)
            except RetryAfter:
                retry = True
        # Either our first attempt was explicitly rejected, or another in-flight
        # moderation operation established a cooldown before this attempt.
        if (revalidate is None or not self.preference(cid)[0]
                or self.cooldown_until >= deadline):
            raise self._reject(cid, "限流：无法在安全窗口内核验/重试；未执行")
        if len(self.pending) >= MAX_PENDING or self.waiting(cid) >= MAX_PENDING_GROUP:
            raise self._reject(cid, "限流：短时安全队列已满；未执行")
        ticket = object()
        self.pending[ticket] = cid
        self._record(cid, "queued")
        acquired = False
        dispatched = False
        try:
            try:
                async with asyncio.timeout(max(0, deadline - time.monotonic())):
                    await self.drain.acquire()
                    acquired = True
                    while True:
                        wait = self.cooldown_until - time.monotonic()
                        if wait > 0:
                            await asyncio.sleep(wait)
                        # Check source revision, current policy, membership and
                        # permissions *after* waiting, not before entering queue.
                        if not self.preference(cid)[0] or not await revalidate():
                            raise self._reject(cid, "限流：消息、身份、权限或审核设置已变化/无法核验；未重试")
                        if self.cooldown_until <= time.monotonic():
                            break
                        # A racing initial request can prolong the cooldown while
                        # our rights checks await Telegram. Wait and verify again.
            except (TimeoutError, TelegramError) as exc:
                if isinstance(exc, RateActionSkipped):
                    raise
                if isinstance(exc, RetryAfter):
                    self._on_limit(cid, exc)
                raise self._reject(cid, "限流：核验超时或接口无法确认；未重试") from None
            if time.monotonic() >= deadline:
                raise self._reject(cid, "限流：短时安全窗口已过；未重试")
            if retry:
                self._record(cid, "retried")
            else:
                self._record(cid, "deferred_sent")
            dispatched = True
            try:
                # Deadline limits the waiting/revalidation phase, not an already
                # dispatched potentially-mutating Telegram request.
                result = await self._send(cid, perform)
            except RetryAfter:
                self._record(cid, "retry_failed")
                raise self._reject(cid, "限流：再次明确拒绝；未继续重试") from None
            except TelegramError as exc:
                self._record(cid, "retry_failed")
                if is_definite_rejection(exc):
                    raise self._reject(cid, "限流后处置未被 Telegram 接受；不再重试") from None
                raise RateActionUncertain("限流后请求结果未知；不再重试") from None
            if not result:
                self._record(cid, "retry_failed")
                raise self._reject(cid, "限流后处置未确认成功；不再重试")
            self._record(cid, "recovered" if retry else "deferred_succeeded")
            return result
        except asyncio.CancelledError:
            if not dispatched:
                self._record(cid, "suppressed")
            raise
        finally:
            if acquired:
                self.drain.release()
            self.pending.pop(ticket, None)


class RetryProof:
    """Capture only immutable evidence of an ordinary, exact message.

    The independent review token combines the last received revision with a
    membership epoch. No Bot API getMessage exists; Telegram confirms deletion
    of that exact ID or delivery of a reply-bound warning, otherwise stop.
    Forwarded sample review also supplies its own original-source check.
    """
    def __init__(self, engine: Any, bot: Any, msg: Any, gs: Any, trigger: str,
                 tier_config: dict, *, exact_sample: bool = False,
                 requester: int | None = None,
                 original_check: Callable[[], Awaitable[bool]] | None = None,
                 cache_revision: Any = None):
        self.engine, self.bot, self.msg = engine, bot, msg
        self.cid = msg.chat.id
        self.uid = int(getattr(getattr(msg, "from_user", None), "id", 0) or 0)
        self.trigger = trigger
        self.exact_sample, self.requester = exact_sample, requester
        self.original_check = original_check
        self.group = asdict(gs)
        self.tiers = dict(tier_config)
        self.preference = engine.moderation_rate.preference(self.cid)
        capture = getattr(engine, "capture_review_token", None)
        current_revision = getattr(engine, "audit_cache_revision", None)
        self.token = capture(msg) if capture else None
        self.revision = (cache_revision if cache_revision is not None else
                         current_revision(self.cid) if current_revision else None)

    def locally_current(self) -> bool:
        from .moderation_v22 import pilot_moderation
        engine, msg, cid, uid = self.engine, self.msg, self.cid, self.uid
        user = getattr(msg, "from_user", None)
        date = getattr(msg, "date", None)
        if (not self.token or self.revision is None or not date
                or not hasattr(date, "timestamp") or not 0 <= time.time() - date.timestamp() < MAX_SOURCE_AGE
                or not uid or uid == 777000 or getattr(user, "is_bot", False)
                or getattr(msg, "sender_chat", None) or getattr(msg, "is_automatic_forward", False)
                or engine.is_owner(uid) or engine.storage.is_trusted(cid, uid)
                or not engine.is_group_allowed(cid) or not engine.storage.has_group(cid)
                or not engine.automatic_enforcement_allowed(cid)
                or engine.moderation_rate.preference(cid) != self.preference or not self.preference[0]):
            return False
        if self.exact_sample and (
                not self.requester or not self.original_check
                or not engine.storage.moderation.enabled(cid, "sample_enforcement")):
            return False
        if not engine.review_token_current(self.token) or engine.audit_cache_revision(cid) != self.revision:
            return False
        current = engine.get_group_settings(cid)
        tiers = engine.mod_v22.settings(cid) if pilot_moderation(engine, cid) else {}
        if asdict(current) != self.group or tiers != self.tiers:
            return False
        if self.trigger == "join_raid" and (not tiers.get("raid") or not engine.mod_v22.newcomer_under_raid(
                cid, uid, tiers, time.time(), shadow=False)):
            return False
        return True

    async def validate(self) -> bool:
        from .guard import _extract_member_rights
        try:
            if not self.locally_current():
                return False
            # Never use global owner bypass, cached permissions, or a stale
            # admin list to authorize a retry.
            bot_rights = _extract_member_rights(await self.bot.get_chat_member(self.cid, self.bot.id))
            if not bot_rights.satisfies(require_delete=True, require_restrict=True) or not self.locally_current():
                return False
            target = await self.bot.get_chat_member(self.cid, self.uid)
            if getattr(target, "status", None) not in (ChatMemberStatus.MEMBER, ChatMemberStatus.RESTRICTED):
                return False
            if target.status == ChatMemberStatus.RESTRICTED and not getattr(target, "is_member", False):
                return False
            if not self.locally_current():
                return False
            if self.exact_sample:
                rights = _extract_member_rights(await self.bot.get_chat_member(self.cid, self.requester))
                if not rights.satisfies(require_delete=True, require_restrict=True) or not self.locally_current():
                    return False
                if not await self.original_check():
                    return False
                from .module_roles import module_allowed
                if not await module_allowed(self.engine, self.bot, self.cid, self.requester, "review", require_delete=True, require_restrict=True):
                    return False
            return self.locally_current()
        except RetryAfter:
            raise
        except (TelegramError, sqlite3.Error, AttributeError, ValueError, TypeError, RuntimeError):
            return False
