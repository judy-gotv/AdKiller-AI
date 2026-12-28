"""Keep the Telegram delivery order through command handling and first-message selection."""

import asyncio
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from typing import Any, Awaitable
from weakref import WeakValueDictionary

from telegram import Update
from telegram.ext import BaseUpdateProcessor


class MessageOrder(BaseUpdateProcessor):
    def __init__(self) -> None:
        super().__init__(max_concurrent_updates=32)
        self._locks: WeakValueDictionary[tuple[int, int], asyncio.Lock] = WeakValueDictionary()
        self._active: dict[asyncio.Task, asyncio.Lock] = {}
        self.observe = None
        self._observation = ContextVar("review_observation", default=None)
        self._processing: dict[asyncio.Task, int | None] = {}

    async def initialize(self) -> None:
        pass

    async def shutdown(self) -> None:
        pass

    @asynccontextmanager
    async def turn(self, msg):
        task = asyncio.current_task()
        # The handler can also be called directly, outside the Telegram dispatcher.
        if not msg or task in self._active or not msg.chat:
            yield
            return
        sender = msg.sender_chat or msg.from_user or msg.chat
        key = (msg.chat.id, sender.id)
        lock = self._locks.setdefault(key, asyncio.Lock())
        await lock.acquire()
        self._active[task] = lock
        try:
            yield
        finally:
            self.release()

    def release(self) -> None:
        # Release before CAS / inference so subsequent hard rules need not wait for the model.
        lock = self._active.pop(asyncio.current_task(), None)
        if lock is not None:
            lock.release()

    def observation(self):
        item = self._observation.get()
        return item[1] if item and item[0] is asyncio.current_task() else None

    @contextmanager
    def observing(self, update):
        # The dispatcher observes an edit/member event BEFORE per-sender locking,
        # group-0 handlers, identity lookups, and AI awaits.
        current = self.observation()
        if current is not None:
            yield current
            return
        obs = self.observe(update) if self.observe is not None else None
        token = self._observation.set((asyncio.current_task(), obs))
        try:
            yield obs
        finally:
            self._observation.reset(token)

    async def process_update(self, update: object, coroutine: Awaitable[Any]) -> None:
        # PTB's implementation waits on its concurrency semaphore before
        # calling do_process_update. The only extension is this observation;
        # the superclass still owns admission, semaphore and actual dispatch.
        # Otherwise an edit queued behind 32 slow reviews would remain invisible
        # to the currently running old review until a slot opened.
        with self.observing(update):
            await super().process_update(update,coroutine)

    def has_other_updates(self, *cids: int) -> bool:
        current = asyncio.current_task()
        # Private actions may target a group via a stored session rather than
        # the callback message's chat; conservatively wait for them too.
        return any(t is not current and (not cids or chat is None or chat > 0 or chat in cids)
                   for t, chat in self._processing.items())

    async def do_process_update(self, update: object, coroutine: Awaitable[Any]) -> None:
        msg = (update.message or update.edited_message) if isinstance(update, Update) else None
        task = asyncio.current_task()
        chat = getattr(update, "effective_chat", None)
        self._processing[task] = getattr(chat, "id", None)
        try:
            with self.observing(update):
                async with self.turn(msg):
                    await coroutine
        finally:
            self._processing.pop(task, None)
