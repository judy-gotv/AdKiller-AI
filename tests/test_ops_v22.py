import asyncio
import json
import os
import sqlite3
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch

from adkiller.container_health import heartbeat_status, persistent_mount, process_generation, read_sqlite
from adkiller.ops_backup import backup_root, make_backup, verify_latest, verify_snapshot
from adkiller.ops_store import OpsStore
from adkiller.ops_v22 import OpsV22, ops_v22_callback, ops_v22_input, ops_v22_start, pilot_enabled
from adkiller.storage import Storage


class OpsStoreTests(unittest.TestCase):
    def setUp(self):
        self.storage = Storage(":memory:")
        self.addCleanup(self.storage.close)
        self.store = OpsStore(self.storage.conn)
        self.storage.get_group(-11, "来源")
        self.storage.get_group(-22, "目标")

    def test_template_safe_fields_and_diff_concurrency(self):
        src = self.storage.get_group(-11)
        src.spam_score, src.log_chat_id, src.dry_run = 90, 10, False
        src.group_topic, src.announce_template = "private-topic", "private-template"
        src.antiraid_until = 1234567
        src.enabled = False
        src.flood_window = -99  # a legacy invalid env default does not block other safe fields
        self.storage.save_group(src)
        self.storage.trust_user(-11, 7, "do not copy")
        target = self.storage.get_group(-22)
        target.log_chat_id, target.dry_run = 20, True
        self.storage.save_group(target)

        tid = self.store.save_template(-11, 55, "审核模板")
        self.assertIsNone(self.store.template(tid, 99))
        rule = self.store.template(tid, 55)[2]
        self.assertEqual(rule["spam_score"], 90)
        self.assertFalse({
            "log_chat_id", "dry_run", "enabled", "group_topic", "announce_template", "chat_id",
            "chat_title", "antiraid_until", "flood_window",
        } & set(rule))
        before = self.store.settings(-22)
        target.swarm_guard = False
        self.storage.save_group(target)
        self.assertFalse(self.store.apply_template(-22, before, rule))
        self.assertTrue(self.store.apply_template(-22, self.store.settings(-22), rule))
        saved = self.storage.get_group(-22)
        self.assertEqual(saved.spam_score, 90)
        self.assertEqual(saved.flood_window, 8)
        self.assertEqual(saved.log_chat_id, 20)
        self.assertTrue(saved.dry_run)
        self.assertTrue(saved.enabled)
        self.assertFalse(self.storage.is_trusted(-22, 7))

    def test_games_default_public_once_and_manual_overrides_persist(self):
        for kind in ("games","worlds"):
            self.assertTrue(self.store.enabled(-11,kind))
        self.store.set_rollout("games","off")
        self.store.set_group_flag(-11,"worlds","paused",True)
        store=OpsStore(self.storage.conn)
        self.assertFalse(store.enabled(-11,"games"))
        self.assertFalse(store.enabled(-11,"worlds"))
        self.assertTrue(store.enabled(-22,"worlds"))
        self.assertFalse(store.enabled(-22,"community"))
        # Rehearse a pre-v0.3.5 configured pilot/closed database.
        self.storage.conn.execute("DELETE FROM kv_meta WHERE key='games_default_open_v035'")
        self.store.set_rollout("worlds","pilot")
        self.store.set_rollout("community","pilot")
        store=OpsStore(self.storage.conn)
        self.assertEqual(store.mode("games"),"public")
        self.assertEqual(store.mode("worlds"),"public")
        self.assertEqual(store.mode("community"),"pilot")
        self.assertFalse(store.enabled(-11,"worlds"))
        self.assertTrue(store.enabled(-22,"worlds"))

    def test_rollout_policy_fails_closed_and_honors_local_pause(self):
        self.assertFalse(self.store.enabled(-11, "community"))
        self.store.set_group_flag(-11, "community", "admitted", True)
        self.assertFalse(self.store.enabled(-11, "community"))
        self.store.set_rollout("community", "pilot")
        self.assertTrue(self.store.enabled(-11, "community"))
        self.assertFalse(self.store.enabled(-22, "community"))
        self.store.set_group_flag(-11, "community", "paused", True)
        self.assertFalse(self.store.enabled(-11, "community"))
        self.store.set_rollout("community", "public")
        self.assertFalse(self.store.enabled(-11, "community"))
        self.assertTrue(self.store.enabled(-22, "community"))
        self.assertFalse(self.store.enabled(-22, "unknown"))
        self.assertFalse(self.store.enabled(22, "community"))
        self.store.set_group_flag(-11, "community", "admitted", False)
        self.store.set_group_flag(-11, "community", "paused", False)
        self.assertTrue(self.store.enabled(-11, "community"))
        self.store.set_rollout("community", "pilot")
        self.assertFalse(self.store.enabled(-11, "community"))
        self.assertFalse(pilot_enabled(NS(), -11, "community"))
        denied = NS(ops_v22=NS(store=self.store), is_group_allowed=lambda _: False)
        self.assertFalse(pilot_enabled(denied, -11, "community"))


class OpsBackupTests(unittest.TestCase):
    def test_backup_readable_redacted_and_noninvasive_with_wal_writes(self):
        with tempfile.TemporaryDirectory() as tmp, Storage(str(Path(tmp, "state.sqlite3"))) as store:
            path = Path(tmp, "state.sqlite3")
            store.get_group(-12, "群")
            store.trust_user(-12, 11, "fixture")
            key = "SYNTHETIC_REMOVED_OPENAI_SECRET_222"
            store.set_meta_many({"ai_api_key": key, "future_any_secret": "do not copy", "auto_owner_id": "17"})
            Path(tmp, ".env").write_text("TELEGRAM_BOT_TOKEN=FAKE")
            snap_name, groups = make_backup(path)
            snap = backup_root(path) / snap_name
            data = snap / "backup.sqlite3"
            self.assertEqual(groups, 1)
            self.assertEqual(verify_latest(path), (snap_name, 1))
            self.assertTrue(read_sqlite(data, full=True))
            self.assertFalse((snap / ".env").exists())
            self.assertNotIn(key.encode(), data.read_bytes())
            with closing(sqlite3.connect(data)) as conn:
                self.assertEqual(conn.execute("SELECT key,value FROM kv_meta").fetchall(), [("auto_owner_id", "17")])
                self.assertEqual(conn.execute("SELECT label FROM trusted_users").fetchone(), ("fixture",))
            self.assertEqual(store.get_meta("ai_api_key"), key)
            self.assertEqual({item.name for item in snap.iterdir()}, {"backup.sqlite3", "groups.json"})
            if os.name == "posix":
                self.assertEqual(snap.stat().st_mode & 0o777, 0o700)
                self.assertEqual(data.stat().st_mode & 0o777, 0o600)
            (snap / "groups.json").write_text('{"format":1,"groups":[]}')
            with self.assertRaises(ValueError):
                verify_snapshot(snap)

    @unittest.skipUnless(os.name == "posix", "POSIX symlink and file modes")
    def test_backup_rejects_symlink_directory(self):
        with tempfile.TemporaryDirectory() as tmp, Storage(str(Path(tmp, "state.sqlite3"))) as store:
            db = Path(tmp, "state.sqlite3")
            target = Path(tmp, "outside")
            target.mkdir(mode=0o700)
            backup_root(db).symlink_to(target, target_is_directory=True)
            with self.assertRaises(ValueError):
                make_backup(db)
            self.assertEqual(list(target.iterdir()), [])


class HealthTests(unittest.TestCase):
    def test_mountinfo_honors_deepest_mount(self):
        table = (
            "20 0 0:1 / / rw - overlay overlay rw\n"
            r"21 20 8:1 /host /app/data\040dir rw - ext4 /dev/a rw"
            "\n22 21 0:2 / /app/data\\040dir/tmp rw - tmpfs tmpfs rw\n"
        )
        self.assertTrue(persistent_mount(Path("/app/data dir/db.sqlite"), table))
        self.assertFalse(persistent_mount(Path("/app/data dir/tmp/db.sqlite"), table))
        self.assertFalse(persistent_mount(Path("/app/other/db.sqlite"), table))

    def test_heartbeat_requires_fresh_process_and_api_signal(self):
        generation = process_generation(os.getpid())
        if generation is None:
            self.skipTest("Linux procfs unavailable")
        with tempfile.TemporaryDirectory() as tmp:
            heartbeat = Path(tmp, "heartbeat.json")
            now = time.time()
            self.assertEqual(heartbeat_status(heartbeat, now=now), (False, False))
            heartbeat.write_text(json.dumps({
                "pid": os.getpid(), "generation": generation, "ts": now, "telegram": now - 10,
            }))
            self.assertEqual(heartbeat_status(heartbeat, now=now), (True, True))
            self.assertEqual(heartbeat_status(heartbeat, now=now + 100), (False, False))
            heartbeat.write_text(json.dumps({
                "pid": os.getpid(), "generation": generation, "ts": now, "telegram": now - 200,
            }))
            self.assertEqual(heartbeat_status(heartbeat, now=now), (True, False))
            heartbeat.write_text(json.dumps({
                "pid": os.getpid(), "generation": generation - 1, "ts": now, "telegram": now - 10,
            }))
            self.assertEqual(heartbeat_status(heartbeat, now=now), (False, False))
            heartbeat.write_text("[]")
            self.assertEqual(heartbeat_status(heartbeat, now=now), (False, False))


class OpsPanelTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.storage = Storage(":memory:")
        self.addCleanup(self.storage.close)
        self.storage.get_group(-11, "来源")
        self.storage.get_group(-22, "目标")
        self.user = NS(id=55)
        self.rights = {-11: {55}, -22: {55}}

        async def member(chat, user):
            ok = user in self.rights.get(chat, set())
            return NS(status="administrator" if ok else "member", can_restrict_members=ok)

        self.engine = NS(
            storage=self.storage,
            is_group_allowed=lambda cid: cid in (-11, -22),
            is_owner=lambda uid: uid == 55,
            allow_dm_reply=lambda uid: True,
            get_group_settings=self.storage.get_group,
        )
        self.engine.ops_v22 = OpsV22(self.engine)
        self.bot = NS(username="adkiller_bot", get_chat_member=AsyncMock(side_effect=member))
        self.context = NS(
            application=NS(bot_data={"engine": self.engine}), bot=self.bot, args=[]
        )

    def callback(self, data, chat_type="private", chat_id=55):
        return NS(callback_query=NS(
            from_user=self.user,
            data=data,
            message=NS(chat=NS(type=chat_type, id=chat_id),
                       reply_text=AsyncMock(return_value=NS(message_id=41))),
            answer=AsyncMock(), edit_message_text=AsyncMock(),
        ))

    async def test_deeplink_private_check_and_prompt_capture(self):
        update = self.callback("ox:home:-11", "supergroup", -11)
        await ops_v22_callback(update, self.context)
        markup = update.callback_query.edit_message_text.call_args.kwargs["reply_markup"]
        self.assertTrue(markup.inline_keyboard[0][0].url.endswith("?start=ops_n11"))

        msg = NS(chat=NS(type="private", id=55), reply_text=AsyncMock())
        self.context.args = ["ops_n11"]
        await ops_v22_start(NS(message=msg, effective_user=self.user), self.context)
        self.assertIn("运维工具", msg.reply_text.call_args.args[0])
        prompt = self.callback("ox:save:-11")
        await ops_v22_callback(prompt, self.context)
        msg.text, msg.reply_to_message = "模板", NS(message_id=99)
        self.assertFalse(await ops_v22_input(NS(message=msg, effective_user=self.user), self.context))
        msg.reply_to_message = NS(message_id=41)
        self.assertTrue(await ops_v22_input(NS(message=msg, effective_user=self.user), self.context))
        self.assertIn("已保存", msg.reply_text.call_args.args[0])

    async def test_preview_and_apply_rechecks_source_permission(self):
        ops = self.engine.ops_v22
        source = self.storage.get_group(-11)
        source.spam_score = 90
        self.storage.save_group(source)
        tid = ops.store.save_template(-11, 55, "阈值")
        preview = self.callback(f"ox:preview:-22:{tid}")
        await ops_v22_callback(preview, self.context)
        call = preview.callback_query.edit_message_text.call_args
        self.assertIn("阈值 → 目标", call.args[0])
        self.assertIn("80 → 90", call.args[0])
        action = call.kwargs["reply_markup"].inline_keyboard[0][0].callback_data
        self.rights[-11].clear()
        denied = self.callback(action)
        await ops_v22_callback(denied, self.context)
        self.assertIn("权限已变化", denied.callback_query.edit_message_text.call_args.args[0])
        self.assertEqual(self.storage.get_group(-22).spam_score, 80)
        self.rights[-11].add(55)
        good = self.callback(action)
        await ops_v22_callback(good, self.context)
        self.assertIn("已应用", good.callback_query.edit_message_text.call_args.args[0])
        self.assertEqual(self.storage.get_group(-22).spam_score, 90)

    async def test_pilot_confirmation_and_non_owner_denial(self):
        set_policy = self.callback("ox:policy:-11:community:public")
        await ops_v22_callback(set_policy, self.context)
        self.assertFalse(pilot_enabled(self.engine, -11, "community"))
        call = set_policy.callback_query.edit_message_text.call_args
        action = call.kwargs["reply_markup"].inline_keyboard[0][0].callback_data
        self.engine.is_owner = lambda uid: False
        denied = self.callback(action)
        await ops_v22_callback(denied, self.context)
        self.assertIn("所有者", denied.callback_query.answer.call_args.args[0])
        self.engine.is_owner = lambda uid: uid == 55
        await ops_v22_callback(self.callback(action), self.context)
        self.assertTrue(pilot_enabled(self.engine, -11, "community"))
        await ops_v22_callback(self.callback("ox:pause:-11:community"), self.context)
        self.assertFalse(pilot_enabled(self.engine, -11, "community"))

    async def test_group_permissions_health_only_reads_status(self):
        self.bot.id = 777
        with patch("adkiller.ops_v22.container_expected", return_value=True), patch(
            "adkiller.ops_v22.heartbeat_status", return_value=(True, True)
        ):
            result = await self.engine.ops_v22.health(self.bot, -11)
        self.assertIn("Bot 轮询心跳：✅", result)
        self.assertIn("Telegram 实时查询：✅", result)
        self.assertIn("群消息删除：⚠️", result)
        self.bot.get_chat_member.assert_awaited_once_with(-11, 777)

    async def test_heartbeat_worker_starts_and_removes_status_on_shutdown(self):
        if process_generation(os.getpid()) is None:
            self.skipTest("Linux procfs unavailable")
        fake_bot = NS(get_me=AsyncMock(return_value=NS(id=777)))
        app = NS(running=True, updater=NS(running=True), bot=fake_bot)
        ops = self.engine.ops_v22
        with tempfile.TemporaryDirectory() as tmp:
            status_file = Path(tmp, "heartbeat.json")
            with patch("adkiller.ops_v22.HEARTBEAT", status_file), patch(
                "adkiller.ops_v22.container_expected", return_value=True,
            ):
                ops.start_runtime(app)
                task = ops._runtime
                ops.start_runtime(app)
                self.assertIs(task, ops._runtime)
                try:
                    for _ in range(50):
                        if status_file.exists():
                            break
                        await asyncio.sleep(0.01)
                    self.assertEqual(heartbeat_status(status_file), (True, True))
                    fake_bot.get_me.assert_awaited_once()
                finally:
                    await ops.stop_runtime()
                self.assertFalse(status_file.exists())
                self.assertTrue(task.done())


if __name__ == "__main__":
    unittest.main()
