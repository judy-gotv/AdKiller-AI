from __future__ import annotations

import asyncio
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace as Obj

from telegram.error import BadRequest

from adkiller.moderation_workbench import (
    Workbench,
    cmd_member_report,
    cmd_my_status,
    handle_workbench_callback,
    now,
    observe_workbench_message,
)
from adkiller.storage import Storage

CID = -100999088


def user(uid, *, bot=False):
    return Obj(id=uid, is_bot=bot, full_name=f"Test {uid}", username=None)


def member(uid, status="member", *, restricted_until=None, can_delete=True, can_restrict=True):
    return Obj(
        user=user(uid), status=status, can_delete_messages=can_delete, can_restrict_members=can_restrict,
        is_member=True, can_send_messages=False if status == "restricted" else True,
        until_date=restricted_until,
    )


class FakeMessage:
    def __init__(self, cid, mid, author, text="", reply=None, *, edit=None, chat_type="supergroup"):
        self.chat = Obj(id=cid, type=chat_type, title="测试群")
        self.message_id = mid
        self.text = text
        self.from_user = user(author)
        self.sender_chat = None
        self.reply_to_message = reply
        self.date = datetime.now(timezone.utc)
        self.edit_date = edit
        self.replies = []

    async def reply_text(self, text, **kwargs):
        self.replies.append((text, kwargs))


class FakeQuery:
    def __init__(self, uid, data, *, cid=None):
        self.from_user = user(uid)
        self.message = FakeMessage(cid if cid is not None else uid, 200, 99,
                                   chat_type="supergroup" if cid is not None else "private")
        self.data = data
        self.answers = []
        self.edits = []

    async def answer(self, text=None, **kwargs):
        self.answers.append((text, kwargs))

    async def edit_message_text(self, text, **kwargs):
        self.edits.append((text, kwargs))


class FakeBot:
    def __init__(self):
        self.members = {}
        self.calls = []
        self.perms = Obj(can_send_messages=True)
        self.failing = set()

    async def get_chat_member(self, cid, uid):
        current = self.members.get((cid, uid))
        if isinstance(current, Exception):
            raise current
        return current or member(uid)

    async def get_chat_administrators(self, cid):
        return [m for (c, _), m in self.members.items()
                if c == cid and not isinstance(m, Exception) and m.status in {"administrator", "creator"}]

    async def get_chat(self, cid):
        return Obj(id=cid, permissions=self.perms, linked_chat_id=None)

    async def send_message(self, uid, text, **kwargs):
        if uid in self.failing:
            raise BadRequest("not reachable")
        self.calls.append(("notify", uid, text))

    async def delete_message(self, cid, mid):
        self.calls.append(("delete", cid, mid))
        return True

    async def restrict_chat_member(self, cid, uid, *, permissions):
        self.calls.append(("unmute", cid, uid))
        self.members[cid, uid] = member(uid)
        return True

    async def ban_chat_member(self, cid, uid, **kwargs):
        self.calls.append(("ban", cid, uid))
        self.members[cid, uid] = member(uid, "kicked")
        return True

    async def unban_chat_member(self, cid, uid, **kwargs):
        self.calls.append(("unban", cid, uid))
        self.members[cid, uid] = member(uid, "left")
        return True


class WorkbenchTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.db = Storage(str(Path(self.temp.name) / "test.sqlite"))
        self.addCleanup(self.db.close)
        self.db.get_group(CID, "测试群")
        self.pilot = True
        self.handled = []
        self.engine = Obj(
            storage=self.db,
            ops_v22=Obj(store=Obj(enabled=lambda cid, key: self.pilot and key == "workbench")),
            is_group_allowed=lambda cid: cid == CID,
            is_owner=lambda uid: uid == 9999,
            get_group_settings=self.db.get_group,
            mark_command_handled=lambda *args: self.handled.append(args),
        )
        self.w = Workbench(self.engine)
        self.bot = FakeBot()
        self.bot.members[CID, 11] = member(11, "administrator")
        self.bot.members[CID, 12] = member(12, "administrator")
        self.context = Obj(bot=self.bot, args=[], application=Obj(bot_data={"engine": self.engine, "workbench": self.w}))

    async def click(self, uid, action, arg=None, *, group=None, target=CID):
        data = f"wb:{action}:{target}" + (f":{arg}" if arg is not None else "")
        q = FakeQuery(uid, data, cid=group)
        await handle_workbench_callback(Obj(callback_query=q), self.context)
        return q

    async def report(self, user_id, target, mid):
        msg = FakeMessage(CID, mid, user_id, "/report", target)
        await cmd_member_report(Obj(effective_user=user(user_id), effective_message=msg), self.context)
        return msg

    async def test_admin_entry_routes_privately_and_global_owner_not_group_admin(self):
        q = await self.click(11, "home", group=CID)
        self.assertIn("私聊", q.answers[0][0])
        self.assertFalse(q.edits)
        self.assertIn(("notify", 11), [c[:2] for c in self.bot.calls])
        q = await self.click(9999, "home", group=CID)
        self.assertTrue(q.answers[0][1]["show_alert"])
        self.assertEqual(len(self.bot.calls), 1)
        q = await self.click(11, "logs", group=CID)
        self.assertFalse(q.edits)

    async def test_member_report_dedup_notifications_no_sanctions(self):
        target = FakeMessage(CID, 50, 23, "potential ad https://example.com")
        await self.report(31, target, 51)
        await self.report(31, target, 52)
        await self.report(32, target, 53)
        item = self.w.store.get_queue(CID, 50)
        self.assertEqual(item["reports"], 2)
        self.assertEqual(item["state"], "open")
        self.assertEqual([c for c in self.bot.calls if c[0]=="notify" and c[1] in {11, 12}][0][1], 11)
        self.assertEqual(len([c for c in self.bot.calls if c[0]=="notify" and c[1] in {11, 12}]), 1)
        self.assertNotIn(("delete", CID, 50), self.bot.calls)
        self.assertNotIn("ban", [c[0] for c in self.bot.calls])
        q = await self.click(11, "item", 50)
        self.assertIn("举报人数：2", q.edits[0][0])
        await self.click(11, "qdelete", 50)
        self.assertIn(("delete", CID, 50), self.bot.calls)
        self.assertNotIn("ban", [c[0] for c in self.bot.calls])

    async def test_member_reports_disabled_no_legacy_auto_sanction(self):
        self.pilot = False
        msg = await self.report(11, FakeMessage(CID, 50, 23, "a questionable link"), 51)
        self.assertIn("未启用", msg.replies[0][0])
        self.assertEqual(self.bot.calls, [])
        self.assertIsNone(self.w.store.get_queue(CID, 50))

    async def test_edited_report_rejected_and_false_positive_mark_not_whitelist(self):
        target = FakeMessage(CID, 50, 23, "an initially suspicious message")
        await self.report(31, target, 51)
        target.text = "A different message"
        target.edit_date = datetime.now(timezone.utc)
        await observe_workbench_message(Obj(effective_message=target), self.context)
        q = await self.click(11, "qdelete", 50)
        self.assertIn("改过", q.answers[0][0])
        self.assertNotIn(("delete", CID, 50), self.bot.calls)
        self.db.log_action(CID, 23, None, "Member", "ai_suspect", 80, "Reason", "Preview", True)
        lid = self.db.conn.execute("SELECT id FROM action_logs").fetchone()[0]
        await self.click(11, "false", lid)
        self.assertEqual(self.w.get_log(CID, lid)["marked"], 11)
        self.assertFalse(self.db.is_trusted(CID, 23))

    async def test_two_admin_exact_copy_batches_reject_revision_and_replay(self):
        self.db.moderation.set_enabled(CID, "v22_dupes", True)
        text = "Exact spam message https://example.com"
        self.w.store.observe_message(FakeMessage(CID, 50, 23, text), spam=True)
        self.w.store.clear_message(CID, 50)
        keep = FakeMessage(CID, 51, 24, text)
        change = FakeMessage(CID, 52, 25, text)
        for msg in (keep, change):
            await observe_workbench_message(Obj(effective_message=msg), self.context)
        preview = await self.click(11, "copies", 51)
        self.assertIn(text, preview.edits[0][0])
        # Only a confirmed entry retains a context preview; ordinary matched text is not stored raw.
        self.assertEqual(self.db.conn.execute("SELECT evidence_preview FROM wb_seen WHERE mid=51").fetchone()[0], "")
        token = self.db.conn.execute("SELECT token FROM wb_batches").fetchone()[0]
        await self.click(11, "request", token)
        await self.click(11, "approve", token)
        await self.click(9999, "approve", token)
        self.assertNotIn("delete", [c[0] for c in self.bot.calls])
        self.assertEqual(self.w.store.batch(CID, token)["state"], "pending")
        change.text = "Edited, unrelated conversation"
        change.edit_date = datetime.now(timezone.utc)
        await observe_workbench_message(Obj(effective_message=change), self.context)
        self.bot.members[CID, 13] = member(13, "administrator")
        await asyncio.gather(self.click(12, "approve", token), self.click(13, "approve", token))
        self.assertEqual([c for c in self.bot.calls if c[0] == "delete"], [("delete", CID, 51)])
        r = self.w.store.batch(CID, token)
        self.assertEqual(r["state"], "partial")
        self.assertIn(r["approver"], (12, 13))
        self.assertNotIn("ban", [c[0] for c in self.bot.calls])

    async def test_batch_rechecks_proposer_and_dry_run(self):
        for mid, target in [(50,23),(52,24)]:
            await self.report(31, FakeMessage(CID, mid, target, f"suspected message {mid}"), mid + 1)
        await self.click(11, "prevban")
        token = self.db.conn.execute("SELECT token FROM wb_batches").fetchone()[0]
        await self.click(11, "request", token)
        self.bot.members[CID, 11] = member(11)
        q = await self.click(12, "approve", token)
        self.assertIn("发起人", q.answers[0][0])
        self.bot.members[CID, 11] = member(11, "administrator")
        gs = self.db.get_group(CID)
        gs.dry_run = True
        self.db.save_group(gs)
        await self.click(12, "approve", token)
        self.assertEqual(self.w.store.batch(CID, token)["state"], "partial")
        self.assertNotIn("ban", [c[0] for c in self.bot.calls])

    async def test_batch_approval_bans_only_preview_targets_and_appeals(self):
        self.db.moderation.set_enabled(CID, "appeal", True)
        for mid, target in [(50,23),(52,24)]:
            await self.report(31, FakeMessage(CID, mid, target, f"reported message {mid}"), mid + 1)
        await self.click(11, "prevban")
        token = self.w.store.conn.execute("SELECT token FROM wb_batches WHERE kind='ban'").fetchone()[0]
        await self.click(11, "request", token)
        await self.click(12, "approve", token)
        self.assertEqual([c[2] for c in self.bot.calls if c[0] == "ban"], [24, 23])
        for uid in (23, 24):
            case = self.db.moderation.for_user(uid, now())[0]
            self.db.moderation.queue(case["token"])
        await self.click(12, "prevallow")
        token = self.w.store.conn.execute("SELECT token FROM wb_batches WHERE kind='allow'").fetchone()[0]
        await self.click(12, "request", token)
        await self.click(11, "approve", token)
        self.assertEqual({c[2] for c in self.bot.calls if c[0] == "unban"}, {23, 24})
        self.assertEqual(self.db.moderation.for_user(23, now())[0]["state"], "allowed")
        self.assertIsNone(self.w.store.penalty(CID, 23, "ban"))

    async def test_member_status_and_current_penalty_release_are_scoped(self):
        at = now() + 7200
        self.w.store.record_penalty(CID, 32, "mute", at, "never show the internal moderator reason")
        self.bot.members[CID, 32] = member(32, "restricted", restricted_until=datetime.fromtimestamp(at, timezone.utc))
        own = FakeMessage(32, 77, 32, "/mystatus", chat_type="private")
        other = FakeMessage(31, 77, 31, "/mystatus", chat_type="private")
        for msg, uid in [(own, 32), (other, 31)]:
            await cmd_my_status(Obj(effective_message=msg, effective_user=user(uid)), self.context)
        self.assertIn("当前禁言", own.replies[0][0])
        self.assertNotIn("reason", own.replies[0][0])
        self.assertNotIn("当前禁言", other.replies[0][0])
        p = self.w.store.penalty(CID, 32, "mute")
        await self.click(31, "unmute", p["token"])
        self.assertNotIn("unmute", [c[0] for c in self.bot.calls])
        self.bot.members[CID, 32].until_date = datetime.fromtimestamp(at + 120, timezone.utc)
        await self.click(11, "unmute", p["token"])
        self.assertNotIn("unmute", [c[0] for c in self.bot.calls])
        self.bot.members[CID, 32].until_date = datetime.fromtimestamp(at, timezone.utc)
        await self.click(11, "unmute", p["token"])
        self.assertEqual([c for c in self.bot.calls if c[0] == "unmute"], [("unmute", CID, 32)])
        self.assertFalse(self.db.is_trusted(CID, 32))

    async def test_private_member_status_button_verifies_chat_and_clicker(self):
        self.w.store.record_penalty(CID, 31, "ban", 0, "hidden")
        self.bot.members[CID, 31] = member(31, "kicked")
        own = FakeQuery(31, "wb:mine")
        await handle_workbench_callback(Obj(callback_query=own), self.context)
        self.assertIn("当前封禁", own.edits[0][0])
        forged_group = FakeQuery(31, "wb:mine", cid=CID)
        hijacked_user = FakeQuery(32, "wb:mine")
        hijacked_user.message.chat.id = 31
        for q in (forged_group, hijacked_user):
            await handle_workbench_callback(Obj(callback_query=q), self.context)
            self.assertFalse(q.edits)
            self.assertTrue(q.answers[0][1]["show_alert"])

    async def test_batch_preview_removal_is_requester_only_and_stale_index_safe(self):
        for mid, target in [(50, 23), (52, 24), (54, 25)]:
            await self.report(31, FakeMessage(CID, mid, target, f"reported message {mid}"), mid + 1)
        await self.click(11, "prevban")
        token = self.w.store.conn.execute("SELECT token FROM wb_batches WHERE kind='ban'").fetchone()[0]
        forged = await self.click(12, "remove", token + "30")
        self.assertTrue(forged.answers[0][1]["show_alert"])
        await self.click(11, "remove", token + "30")
        replay = await self.click(11, "remove", token + "30")
        self.assertTrue(replay.answers[0][1]["show_alert"])
        await self.click(11, "request", token)
        await self.click(12, "approve", token)
        self.assertEqual([c[2] for c in self.bot.calls if c[0] == "ban"], [24, 23])

    async def test_executing_batch_restart_is_never_replayed(self):
        r = self.w.store.new_batch(CID, "reset", self.w.rules_snapshot(CID), 11)
        self.assertTrue(self.w.store.request_batch(r, 11))
        self.assertTrue(self.w.store.acquire_batch(r, 12))
        self.w = Workbench(self.engine)
        self.assertEqual(self.w.store.batch(CID, r["token"])["state"], "interrupted")
        self.assertFalse(self.w.store.acquire_batch(r, 12))


if __name__ == "__main__":
    unittest.main()
