"""Validate that the actual polling application dispatches panel buttons."""
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from telegram import CallbackQuery, Chat, Message, MessageEntity, Update, User
from telegram.ext import CallbackQueryHandler, CommandHandler

from adkiller.config import AppConfig
from adkiller.guard import GuardEngine
from adkiller.llm import UniversalAIClient
from adkiller.main import _post_init, _post_shutdown, build_application
from adkiller.panel import CONFIG_CATEGORIES, build_panel_view
from adkiller.storage import Storage


class V22HandlerGraph(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.storage = Storage(str(Path(tmp.name) / "app.sqlite"))
        self.addCleanup(self.storage.close)
        token = "123456:TEMP_LOCAL_TEST_TOKEN"
        llm = UniversalAIClient("", "", "")
        self.addAsyncCleanup(llm.close)
        self.engine = GuardEngine(AppConfig(telegram_bot_token=token, owner_ids={100}), self.storage, llm)
        self.addAsyncCleanup(self.engine.cas.close)
        self.app = build_application(self.engine, token)
        self.addAsyncCleanup(self.app.bot.request.shutdown)
        self.user = User(id=100, first_name="Admin", is_bot=False)
        self.group = Chat(-1001234567890, "supergroup", title="Testing")
        self.private = Chat(100, "private")
        self.now = datetime.now(timezone.utc)

    def callback_target(self, value):
        m = Message(4, self.now, self.group, from_user=self.user, text="Testing")
        q = CallbackQuery("qid", self.user, "chat-instance", data=value, message=m)
        update = Update(1, callback_query=q)
        for handler in self.app.handlers[0]:
            if isinstance(handler, CallbackQueryHandler) and handler.check_update(update):
                return handler.callback.__name__
        self.fail(f"Unrouted callback: {value}")

    async def test_stale_gate_registered_before_all_action_handlers(self):
        from adkiller.main import _skip_stale_actions, PollingBot
        self.assertIsInstance(self.app.bot, PollingBot)
        from adkiller.group_migration import observe_migration
        # The only earlier handler consumes Telegram migration service events,
        # with its own freshness/idempotency guard; other actions still hit -2.
        self.assertEqual(min(self.app.handlers), -3)
        self.assertIs(self.app.handlers[-3][0].callback, observe_migration)
        self.assertIs(self.app.handlers[-2][0].callback, _skip_stale_actions)
        self.assertIs(self.app.update_processor, self.engine.order)

    async def test_management_panel_buttons_reach_the_expected_handlers(self):
        gs = self.engine.get_group_settings(self.group.id, "Testing")
        views = [build_panel_view(self.engine,gs,page=k)[1] for k in CONFIG_CATEGORIES]
        for action, expected in {
            "mv22:": "handle_panel",
            "wb:": "handle_workbench_callback",
            "ce:": "community_extension_callback",
            "jobs:": "handle_job_callback",
            "ox:": "ops_v22_callback",
            "cfg:shop_panel:": "handle_callback",
            "cfg:raffle_panel:": "handle_callback",
        }.items():
            with self.subTest(action=action):
                options = [
                    b.callback_data
                    for keyboard in views
                    for row in keyboard.inline_keyboard
                    for b in row
                    if b.callback_data and b.callback_data.startswith(action)
                ]
                self.assertEqual(len(options), 1)
                self.assertLessEqual(len(options[0].encode()), 64)
                self.assertEqual(self.callback_target(options[0]), expected)

    async def test_v026_panels_route_and_new_optional_behaviors_default_off(self):
        from adkiller.panel import build_start_dashboard, build_ai_config_view, build_budget_view
        from adkiller.appeal_panel import build_view
        cid = self.group.id
        gs = self.engine.get_group_settings(cid, "Testing")
        group_by_page={k:build_panel_view(self.engine,gs,page=k)[1] for k in CONFIG_CATEGORIES}
        _, dashboard = build_start_dashboard(self.engine, self.user.id)
        _, ai_config = build_ai_config_view(self.engine)
        _, budget = build_budget_view(self.engine, gs)
        _, appeals = build_view(self.engine, cid)
        _, community = self.engine.community_extensions._admin_render(cid)
        def assert_route(markup, prefix, expected):
            options = [b.callback_data for row in markup.inline_keyboard for b in row
                       if b.callback_data and b.callback_data.startswith(prefix)]
            self.assertTrue(options, f"Missing panel button: {prefix}")
            for value in options:
                self.assertLessEqual(len(value.encode()), 64)
                self.assertEqual(self.callback_target(value), expected)
        for prefix in ("cfg:budget_menu:", "cfg:appeal_menu:", "cfg:sample_menu:"):
            assert_route(group_by_page["ops" if prefix=="cfg:budget_menu:" else "audit"], prefix, "handle_callback")
        assert_route(dashboard, "sample:queue:", "handle_sample_callback")
        assert_route(ai_config, "aiconf:backup", "handle_callback")
        assert_route(budget, "cfg:budget_", "handle_callback")
        assert_route(appeals, "cfg:appeal_", "handle_callback")
        assert_route(community, "ce:pa:", "community_extension_callback")
        self.assertFalse(self.engine.llm.backup_enabled)
        self.assertEqual(self.engine.ai_usage.limits(cid), (0, 0))
        self.assertFalse(self.engine.community_extensions.points.store.settings(cid)["enabled"])
        self.assertFalse(self.app.bot_data["sample_actions"].enabled(cid))
        self.assertFalse(self.engine.storage.moderation.route(cid).explicit)

    async def test_report_and_legacy_manual_command_are_distinct(self):
        commands = {}
        for handler in self.app.handlers[0]:
            if isinstance(handler, CommandHandler):
                for command in handler.commands & {"report", "spam", "community", "mystatus"}:
                    self.assertNotIn(command, commands, f"Duplicate command registration: {command}")
                    commands[command] = handler
        self.assertEqual(commands["spam"].callback.__name__, "cmd_report_spam")
        self.assertEqual(commands["report"].callback.__name__, "cmd_member_report")
        for name, allowed, denied in (
            ("report", self.group, self.private),
            ("community", self.group, self.private),
            ("mystatus", self.private, self.group),
        ):
            with self.subTest(name=name):
                def message(chat):
                    text = f"/{name}"
                    return Message(
                        1, self.now, chat, from_user=self.user, text=text,
                        entities=[MessageEntity(MessageEntity.BOT_COMMAND, 0, len(text))],
                    )
                self.assertTrue(commands[name].filters.check_update(Update(1, message=message(allowed))))
                self.assertFalse(commands[name].filters.check_update(Update(2, message=message(denied))))

    async def test_startup_registers_menus_and_workers_stop_cleanly(self):
        bot = SimpleNamespace(
            username="test_adkiller_bot",
            set_my_commands=AsyncMock(),
            send_message=AsyncMock(),
        )
        app = SimpleNamespace(bot=bot, bot_data=self.app.bot_data)
        with patch("adkiller.ops_v22.container_expected", return_value=False):
            try:
                await _post_init(app)
                self.assertEqual(bot.set_my_commands.await_count, 3)
                menu_commands = {
                    cmd.command for call in bot.set_my_commands.await_args_list for cmd in call.args[0]
                }
                self.assertTrue({"report", "community", "mystatus"} <= menu_commands)
                workers = app.bot_data["community"]._workers
                self.assertTrue(workers and all(not task.done() for task in workers))
                self.assertFalse(self.engine.community_extensions._worker.done())
                appeal_worker=app.bot_data["appeal_reminder_worker"]
                self.assertFalse(appeal_worker.done())
            finally:
                await _post_shutdown(app)
        self.assertTrue(appeal_worker.done())
        self.assertNotIn("appeal_reminder_worker",app.bot_data)
        self.assertFalse(app.bot_data["community"]._workers)
        self.assertIsNone(self.engine.community_extensions._worker)
        self.assertIsNone(self.engine.ops_v22._runtime)
