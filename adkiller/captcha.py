"""Crash-safe 1-tap emoji join captcha with finite Telegram mute deadlines & DB recovery."""

from __future__ import annotations

import asyncio
import logging
import random
import time
from dataclasses import dataclass
from typing import Any, Optional

from telegram import ChatPermissions, InlineKeyboardButton, InlineKeyboardMarkup, User
from telegram.error import TelegramError

from .storage import Storage

from .group_migration import held_in_conn

logger = logging.getLogger("adkiller.captcha")

FRUIT_CHOICES = [
    ("orange", "🍊 橘子"),
    ("apple", "🍎 苹果"),
    ("grape", "🍇 葡萄"),
    ("banana", "🍌 香蕉"),
    ("melon", "🍉 西瓜"),
    ("peach", "🍑 桃子"),
]

MUTE_PERMS = ChatPermissions(
    can_send_messages=False,
    can_send_audios=False,
    can_send_documents=False,
    can_send_photos=False,
    can_send_videos=False,
    can_send_video_notes=False,
    can_send_voice_notes=False,
    can_send_polls=False,
    can_send_other_messages=False,
    can_add_web_page_previews=False,
)

DEFAULT_UNMUTE_PERMS = ChatPermissions(
    can_send_messages=True,
    can_send_audios=True,
    can_send_documents=True,
    can_send_photos=True,
    can_send_videos=True,
    can_send_video_notes=True,
    can_send_voice_notes=True,
    can_send_polls=True,
    can_send_other_messages=True,
    can_add_web_page_previews=True,
)


# Explicitly deny the complete core permission set, with a known finite deadline.
# This proof is intentionally stricter than a generic "restricted" status.
_CAPTCHA_FIELDS = tuple(MUTE_PERMS.to_dict()) + (
    "can_change_info", "can_invite_users", "can_pin_messages", "can_manage_topics",
)
_OPTIONAL_FIELDS = tuple(field for field in ("can_edit_tag", "can_react_to_messages")
                         if hasattr(ChatPermissions, field))
CAPTCHA_MUTE_PERMS = ChatPermissions(**{field: False for field in _CAPTCHA_FIELDS + _OPTIONAL_FIELDS})


def _timestamp(value) -> int:
    if hasattr(value, "timestamp"):
        return int(value.timestamp())
    return int(value or 0)


def _is_outside(member) -> bool:
    return (getattr(member, "status", None) in ("left", "kicked")
            or (getattr(member, "status", None) == "restricted"
                and getattr(member, "is_member", None) is not True))


@dataclass
class PendingCaptcha:
    chat_id: int
    user_id: int
    answer_key: str
    message_id: int
    expires_at: float
    task: Optional[asyncio.Task] = None
    # Legacy rows have no proof of the original restriction. Never mutate from those rows.
    mute_until: int = 0
    issued_at: float = 0
    phase: str = "pending"
    invalidated: bool = False
    kick_until: int = 0
    recovered: bool = False

    @classmethod
    def from_row(cls, row):
        return cls(int(row["chat_id"]), int(row["user_id"]), str(row["answer_key"]),
                   int(row["message_id"]), float(row["expires_at"]),
                   mute_until=int(row.get("mute_until", 0)), issued_at=float(row.get("issued_at", 0)),
                   phase=str(row.get("phase", "pending")), recovered=True)

    @property
    def has_proof(self) -> bool:
        return (self.issued_at > 0 and self.message_id > 0 and self.expires_at > self.issued_at
                and self.mute_until == int(self.expires_at + 60))


class SimpleCaptchaManager:
    """Finite join verification; recovery never replays a historical punishment."""

    def __init__(self, storage: Optional[Storage] = None, timeout_seconds: int = 90) -> None:
        self.storage = storage
        self.timeout_seconds = max(45, timeout_seconds)
        self.pending: dict[tuple[int, int], PendingCaptcha] = {}
        self._resolving: set[tuple[int, int]] = set()
        self.may_sanction = lambda chat_id: True
        self.protected_member = lambda chat_id, user_id: False
        self.notify_issue = None
        self._notice_after: dict[int, float] = {}
        self._recovery_slots = asyncio.Semaphore(4)

    def _current(self, entry: PendingCaptcha) -> bool:
        return (not entry.invalidated and
                self.pending.get((entry.chat_id, entry.user_id)) is entry)

    def _punishment_allowed(self, entry: PendingCaptcha) -> bool:
        return (self._current(entry) and self.may_sanction(entry.chat_id)
                and not self.protected_member(entry.chat_id, entry.user_id))

    def _matches_mute(self, member, entry: PendingCaptcha) -> bool:
        return (
            entry.issued_at > 0 and entry.mute_until > time.time()
            and getattr(member, "status", None) == "restricted"
            and getattr(member, "is_member", None) is True
            and getattr(getattr(member, "user", None), "id", None) == entry.user_id
            and _timestamp(getattr(member, "until_date", None)) == entry.mute_until
            and all(getattr(member, field, None) is False for field in _CAPTCHA_FIELDS)
            # Optional newer Telegram permission flags must not prove ownership if enabled.
            and getattr(member, "can_edit_tag", None) is not True
            and getattr(member, "can_react_to_messages", None) is not True
        )

    def _matches_kick(self, member, entry: PendingCaptcha) -> bool:
        return (getattr(member, "status", None) == "kicked"
                and getattr(getattr(member, "user", None), "id", None) == entry.user_id
                and _timestamp(getattr(member, "until_date", None)) == entry.kick_until
                and entry.kick_until > time.time())

    @staticmethod
    async def _member(bot, entry: PendingCaptcha):
        try:
            member = await bot.get_chat_member(entry.chat_id, entry.user_id)
            if getattr(getattr(member, "user", None), "id", None) == entry.user_id:
                return member
        except TelegramError:
            pass
        return None

    async def _notice(self, bot, chat_id: int, detail: str) -> None:
        logger.warning("入群验证需人工核查 chat=%s %s", chat_id, detail)
        now = time.monotonic()
        if not self.notify_issue or self._notice_after.get(chat_id, 0) > now:
            return
        self._notice_after = {k: v for k, v in self._notice_after.items() if v > now}
        self._notice_after[chat_id] = now + 300
        await self.notify_issue(bot, chat_id, detail)

    def _finish(self, entry: PendingCaptcha, outcome: str) -> bool:
        if not self._current(entry):
            return False
        key = (entry.chat_id, entry.user_id)
        self.pending.pop(key, None)
        entry.invalidated = True
        if entry.task and entry.task is not asyncio.current_task() and key not in self._resolving:
            entry.task.cancel()
        if self.storage:
            if entry.message_id > 0:
                self.storage.finish_captcha(entry.chat_id, entry.user_id, entry.message_id, outcome)
            else:
                self.storage.note_captcha(entry.chat_id, outcome)
        return True

    def _phase(self, entry: PendingCaptcha, phase: str) -> bool:
        if not self._current(entry):
            return False
        if self.storage and not self.storage.captcha_phase(entry.chat_id, entry.user_id, entry.message_id, phase):
            self.pending.pop((entry.chat_id, entry.user_id), None)
            entry.invalidated = True
            return False
        entry.phase = phase
        return True

    async def _delete_prompt(self, bot, entry: PendingCaptcha) -> None:
        if entry.message_id <= 0 or (self.storage and held_in_conn(self.storage.conn,entry.chat_id)):
            return
        try:
            await bot.delete_message(entry.chat_id, entry.message_id)
        except TelegramError:
            pass

    def observe_membership(self, chat_id: int, old, new, *, event_date=None, actor_id=None, bot_id=None) -> None:
        """A leave/rejoin, promotion or changed restriction invalidates the old challenge.

        Ignore queued events older than this challenge; own expected transitions do not invalidate it.
        A live get_chat_member recheck is still mandatory before a mutation if an event was missed.
        """
        uid = getattr(getattr(new, "user", None), "id", None)
        entry = self.pending.get((chat_id, uid))
        if not entry or not self._current(entry):
            return
        if event_date is not None and _timestamp(event_date) < int(entry.issued_at):
            return
        own = bot_id is not None and actor_id == bot_id
        if own and entry.phase == "answering" and not _is_outside(new) and not _is_outside(old):
            return
        if own and entry.phase in ("timing_out", "releasing"):
            if self._matches_kick(new, entry) or (entry.phase == "releasing" and getattr(new, "status", None) == "left"):
                return
        if not _is_outside(old) and self._matches_mute(new, entry):
            return
        self._finish(entry, "stale")

    def cancel_group(self, chat_id: int) -> None:
        """Disabling verification invalidates prior cards, even if enabled again before expiry."""
        for entry in list(self.pending.values()):
            if entry.chat_id == chat_id:
                self._finish(entry, "stale")

    async def stop(self) -> None:
        """Cancel local timers before closing SQLite; preserve durable challenge phases."""
        entries = list(self.pending.values())
        tasks = {entry.task for entry in entries if entry.task and not entry.task.done()}
        for entry in entries:
            entry.invalidated = True
        self.pending.clear()
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._resolving.clear()

    async def restore_pending(self, bot: Any) -> None:
        """Resume still-live proven challenges; retire expired/legacy/in-flight records safely."""
        if not self.storage:
            return
        for row in self.storage.list_pending_captchas():
            entry = PendingCaptcha.from_row(row)
            key = (entry.chat_id, entry.user_id)
            if key not in self.pending:
                self.pending[key] = entry
                entry.task = asyncio.create_task(self._recover(bot, entry))

    async def _recover(self, bot, entry: PendingCaptcha) -> None:
        async with self._recovery_slots:
            await self._recover_one(bot, entry)

    async def _recover_one(self, bot, entry: PendingCaptcha) -> None:
        key = (entry.chat_id, entry.user_id)
        if not self._current(entry) or key in self._resolving:
            return
        self._resolving.add(key)
        try:
            if (not entry.has_proof or entry.phase != "pending"
                    or entry.expires_at <= time.time() or not self._punishment_allowed(entry)):
                # Never issue a new soft-kick for an already-expired recovered entry,
                # even if the user is still under what appears to be the old mute.
                uncertain = entry.phase != "pending"
                self._finish(entry, "uncertain" if uncertain else "stale")
                if uncertain:
                    await self._notice(bot, entry.chat_id, "发现上次运行中断的验证操作，已停止重放；原有限限制会到期。")
                return
            member = await self._lookup_with_retry(bot, entry, deadline=entry.expires_at)
            if not self._current(entry):
                return
            if member is None:
                self._finish(entry, "uncertain")
                await self._notice(bot, entry.chat_id, "恢复验证时无法核实成员状态，已跳过处置；原有限禁言将到期。")
                return
            if (not self._matches_mute(member, entry) or entry.expires_at <= time.time()
                    or not self._punishment_allowed(entry)):
                self._finish(entry, "stale")
                return
            if self.storage:
                self.storage.note_captcha(entry.chat_id, "recovered")
            entry.task = asyncio.create_task(self._expire_after(bot, entry, entry.expires_at - time.time()))
        finally:
            self._resolving.discard(key)

    async def _lookup_with_retry(self, bot, entry: PendingCaptcha, *, deadline: float):
        # Retries are read-only, bounded, and may not revive an expired deadline.
        for attempt in range(3):
            if not self._current(entry) or time.time() >= deadline:
                return None
            member = await self._member(bot, entry)
            if member is not None:
                return member
            if attempt < 2:
                await asyncio.sleep(min(5.0, max(0.0, deadline - time.time())))
        return None

    async def _lift_owned_mute(self, bot: Any, entry: PendingCaptcha) -> str:
        """Lift only our proven per-user restriction; group defaults remain in force.

        Telegram Bot API documents all-true permissions as *lifting* the personal restriction,
        not granting additional permission beyond the group defaults.
        """
        member = await self._member(bot, entry)
        if member is None:
            return "unknown"
        if not self._current(entry) or not self._matches_mute(member, entry):
            return "stale"
        try:
            ok = await bot.restrict_chat_member(entry.chat_id, entry.user_id, permissions=ChatPermissions.all_permissions())
            return "ok" if ok is True else "unknown"
        except TelegramError:
            return "unknown"

    async def start_challenge(self, bot: Any, chat_id: int, user: User) -> bool:
        key = (chat_id, user.id)
        if key in self.pending or key in self._resolving or not self.may_sanction(chat_id):
            return False
        now = time.time()
        expires_at = now + self.timeout_seconds
        entry = PendingCaptcha(chat_id, user.id, "orange", 0, expires_at,
                               mute_until=int(expires_at + 60), issued_at=now, phase="issuing")
        self.pending[key] = entry
        self._resolving.add(key)
        try:
            if not self._punishment_allowed(entry):
                self._finish(entry, "stale")
                return False
            member = await self._member(bot, entry)
            if (not self._punishment_allowed(entry) or member is None
                    or getattr(member, "status", None) != "member"):
                self._finish(entry, "uncertain" if member is None else "stale")
                if member is None:
                    await self._notice(bot, chat_id, "新成员状态查询失败，未施加入群验证禁言。")
                return False
            # Do not send a restriction with <30s remaining; Telegram interprets that as permanent.
            if entry.mute_until - time.time() < 45:
                self._finish(entry, "stale")
                return False
            try:
                ok = await bot.restrict_chat_member(chat_id, user.id, permissions=CAPTCHA_MUTE_PERMS,
                                                    until_date=entry.mute_until)
            except TelegramError:
                ok = False
            if ok is not True or not self._current(entry):
                self._finish(entry, "uncertain")
                await self._notice(bot, chat_id, "入群验证禁言未确认成功；不会重试处罚，若已禁言则会有限到期。")
                return False

            others = [c for c in FRUIT_CHOICES if c[0] != "orange"]
            sample = [("orange", "🍊 橘子")] + random.sample(others, 3)
            random.shuffle(sample)
            buttons = [InlineKeyboardButton(label, callback_data=f"cap:{chat_id}:{user.id}:{code}")
                       for code, label in sample]
            prompt = (f"🍊 欢迎 {user.full_name}！\n请在 {self.timeout_seconds} 秒内点击下方【🍊 橘子】按钮"
                      "解除禁言（验证后本消息自动清理）：")
            try:
                sent = await bot.send_message(chat_id, prompt, reply_markup=InlineKeyboardMarkup([buttons[:2], buttons[2:]]))
            except TelegramError:
                # Do not overwrite another admin's restriction while rolling back our prompt failure.
                entry.phase = "answering"
                result = await self._lift_owned_mute(bot, entry)
                self._finish(entry, "stale" if result in ("ok", "stale") else "uncertain")
                await self._notice(bot, chat_id, "入群验证提示发送失败，未执行踢出；仅在核实原禁言时尝试解除。")
                return False
            entry.message_id = sent.message_id
            if not self._current(entry):
                await self._delete_prompt(bot, entry)
                return False
            entry.phase = "pending"
            if self.storage:
                self.storage.save_captcha(chat_id, user.id, entry.answer_key, entry.message_id, entry.expires_at,
                                          mute_until=entry.mute_until, issued_at=entry.issued_at)
            entry.task = asyncio.create_task(self._expire_after(bot, entry, max(0.0, entry.expires_at-time.time())))
            return True
        finally:
            # Cancellation before a card is persisted must not strand this key forever.
            # Any mute already sent is finite and is never replayed as a kick.
            if entry.task is None and self._current(entry):
                self._finish(entry, "uncertain")
            self._resolving.discard(key)

    async def handle_answer(self, bot: Any, chat_id: int, target_uid: int, clicker_uid: int,
                            choice: str, *, message_id: int | None = None) -> tuple[bool, str]:
        if clicker_uid != target_uid:
            return False, "这不是你的验证按钮哦"
        key = (chat_id, target_uid)
        if key in self._resolving:
            return False, "验证正在处理中，请稍候…"
        entry = self.pending.get(key)
        if not entry or entry.message_id != message_id:
            return False, "验证已过期、已完成或不是当前验证消息"
        if not entry.has_proof or entry.expires_at <= time.time() or entry.phase not in ("pending", "answer_uncertain"):
            return False, "验证已过期或不可核实，请联系管理员"
        if choice != entry.answer_key:
            return False, "点错啦，请点击【🍊 橘子】！"

        self._resolving.add(key)
        if entry.task and not entry.task.done():
            entry.task.cancel()
        try:
            # Persist mutation intent before awaiting. A crash cannot replay it as a timeout kick.
            if not self._phase(entry, "answering"):
                return False, "验证已失效，请联系管理员"
            result = await self._lift_owned_mute(bot, entry)
            if not self._current(entry):
                return False, "成员状态已变化，未继续操作，请联系管理员"
            if result == "stale":
                self._finish(entry, "stale")
                return False, "当前成员或禁言状态已变化，已停止验证，请联系管理员"
            if result != "ok":
                # Preserve the original finite deadline; never transform a failed answer into a later kick.
                self._phase(entry, "answer_uncertain")
                entry.task = asyncio.create_task(self._expire_after(bot, entry, max(0.0, entry.expires_at-time.time())))
                await self._notice(bot, chat_id, "验证解除禁言结果未确认，已停止自动踢出；可在原时限内重试。")
                return False, "解除禁言未确认成功（暂时失败），请在原时限内重试或联系管理员"
            self._finish(entry, "verified")
            await self._delete_prompt(bot, entry)
            return True, "🍊 验证通过，欢迎加入！"
        finally:
            self._resolving.discard(key)

    async def _expire_after(self, bot: Any, entry: PendingCaptcha, delay: float) -> None:
        try:
            if delay > 0:
                await asyncio.sleep(delay)
        except asyncio.CancelledError:
            return
        key = (entry.chat_id, entry.user_id)
        if key in self._resolving or not self._current(entry):
            return
        if entry.expires_at > time.time():
            # A wall-clock correction or premature timer cannot advance punishment.
            entry.task = asyncio.create_task(self._expire_after(bot, entry, entry.expires_at - time.time()))
            return
        self._resolving.add(key)
        try:
            if (not entry.has_proof or entry.phase != "pending" or entry.recovered
                    or not self._punishment_allowed(entry) or entry.mute_until <= time.time()):
                # Even an exact restriction may survive an offline leave/rejoin. The Bot API
                # cannot prove that this is still the original join session. A resumed card may
                # be answered, but its timeout must not kick; the finite mute naturally expires.
                self._finish(entry, "uncertain" if entry.phase == "answer_uncertain" else "stale")
                await self._delete_prompt(bot, entry)
                return
            member = await self._lookup_with_retry(bot, entry, deadline=entry.mute_until)
            if not self._current(entry):
                return
            if member is None:
                self._finish(entry, "uncertain")
                await self._notice(bot, entry.chat_id, "验证超时但无法核实当前禁言状态，未踢出成员。")
                return
            if not self._matches_mute(member, entry) or not self._punishment_allowed(entry):
                self._finish(entry, "stale")
                await self._delete_prompt(bot, entry)
                return
            # Persist the intent, then execute at most one finite kick. No replay on an uncertain result.
            if not self._phase(entry, "timing_out"):
                return
            entry.kick_until = int(time.time()) + 60
            try:
                ok = await bot.ban_chat_member(entry.chat_id, entry.user_id, until_date=entry.kick_until)
            except TelegramError:
                ok = False
            if ok is not True or not self._current(entry):
                self._finish(entry, "uncertain")
                await self._notice(bot, entry.chat_id, "验证超时处置结果未确认，不自动重试；如已踢出，封禁有限到期。")
                return
            # Only remove the finite ban we just installed, not another admin's later ban.
            await asyncio.sleep(1.0)
            member = await self._member(bot, entry)
            if self._current(entry) and self._matches_kick(member, entry):
                if not self._phase(entry, "releasing"):
                    return
                try:
                    released = await bot.unban_chat_member(entry.chat_id, entry.user_id, only_if_banned=True)
                except TelegramError:
                    released = False
            else:
                released = False
            if released is True:
                self._finish(entry, "timeout")
            else:
                self._finish(entry, "uncertain")
                await self._notice(bot, entry.chat_id, "验证超时已有限踢出，即时解除结果未确认，不覆盖其它封禁。")
            await self._delete_prompt(bot, entry)
        finally:
            self._resolving.discard(key)
