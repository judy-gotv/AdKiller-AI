"""Commerce integration through private Telegram callbacks and durable SQLite."""

import itertools
from datetime import datetime, timezone
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import time
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock, patch

from telegram.error import NetworkError

from adkiller.addons import CommunityService, cmd_shop
from adkiller.addons_store import AddonStore
from adkiller.panel import cmd_start_private
from adkiller.shop_panel import handle_shop_callback, tick_shop
from adkiller.shop_store import ShopError


class TestShopExpansion(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "shop.sqlite"
        self.conn = sqlite3.connect(self.path)
        self.conn.row_factory = sqlite3.Row
        self.addCleanup(self.conn.close)
        self.addons = AddonStore(self.conn)
        self.shop = self.addons.shop
        self.cid, self.uid, self.admin = -10022, 123, 456
        self.addons.set_enabled(self.cid, "shop", True)
        self.now = int(time.time())
        self.active = True
        self.engine = NS(storage=NS(addons=self.addons, conn=self.conn, has_group=lambda cid: cid in (self.cid,-10023)),
                         is_group_allowed=lambda cid: True,
                         check_admin_perm=AsyncMock(side_effect=lambda bot,cid,uid,**kw: uid == self.admin),
                         mark_command_handled=lambda *_: None)
        self.addCleanup(patch.stopall)
        patch("adkiller.shop_panel._flag", side_effect=lambda *_: self.active).start()
        patch("adkiller.addons._flag", side_effect=lambda *_: self.active).start()
        self.svc = CommunityService(self.engine)
        self.bot = NS(username="test_adkiller_bot", get_chat_member=AsyncMock(side_effect=lambda cid, uid: NS(status="creator" if uid == self.admin else "member")),
                      send_message=AsyncMock(), edit_message_text=AsyncMock())
        self.context = NS(args=[], bot=self.bot, application=NS(bot_data={"community":self.svc,"engine":self.engine}))
        self.ids = itertools.count(1000)

    def product(self, name="商品", url=""):
        return self.addons.add_product(self.cid,name,"免费兑换",url)

    def sku(self, kind, stock=0, label="默认"):
        pid = self.product()
        return pid,self.shop.create_sku(self.cid,pid,label,kind,stock)

    def msg(self, uid, message_id=None, chat_type="private"):
        return NS(message_id=next(self.ids) if message_id is None else message_id,chat=NS(id=uid,type=chat_type),
                  reply_text=AsyncMock(side_effect=lambda *a,**k:NS(message_id=next(self.ids))),
                  delete=AsyncMock())

    async def open(self, uid, target):
        self.context.args = [f"shop_n{abs(self.cid)}_{target}"]
        msg = self.msg(uid)
        await cmd_start_private(NS(message=msg,effective_user=NS(id=uid,is_bot=False)),self.context)
        return msg,next((s for s in self.svc.shop_panel.sessions.values() if s.uid==uid),None)

    async def click(self, session, action, uid=None):
        uid = uid or session.uid
        q = NS(data=f"sx:{session.token}:{action}",message=self.msg(uid,session.panel),
               from_user=NS(id=uid),answer=AsyncMock(),edit_message_text=AsyncMock())
        await handle_shop_callback(NS(callback_query=q),self.context)
        return q

    async def answer(self, session, text):
        msg = self.msg(session.uid)
        msg.reply_to_message = NS(message_id=session.prompt[0])
        msg.text = text
        ok = await self.svc.shop_panel.receive(NS(message=msg,effective_user=NS(id=session.uid)),self.context)
        self.assertTrue(ok)
        return msg

    async def test_admin_stock_reply_confirms_only_valid_changes(self):
        pid, sid = self.sku("stock", 2)
        _, admin = await self.open(self.admin, "a")
        await self.click(admin, f"prod{pid}")
        await self.click(admin, f"sku{sid}")
        await self.click(admin, "stock")
        invalid = await self.answer(admin, "x")
        invalid.reply_text.assert_awaited_once()
        self.assertNotIn("库存已更新", invalid.reply_text.await_args.args[0])
        self.assertEqual(self.shop.stock(self.shop.sku(self.cid,sid),self.now), 2)
        valid = await self.answer(admin, "7")
        valid.reply_text.assert_awaited_once_with("✅ 库存已更新。", do_quote=False)
        self.assertEqual(self.shop.stock(self.shop.sku(self.cid,sid),self.now), 7)

    async def test_admin_spec_receipt_matches_member_catalog_and_sale_window(self):
        async def member_catalog():
            msg = self.msg(self.cid, chat_type="supergroup")
            self.context.args = []
            with patch.object(self.svc, "allow_shop_post", return_value=True):
                await cmd_shop(NS(effective_message=msg, edited_message=None), self.context)
            return msg.reply_text.await_args.args[0]

        _, admin = await self.open(self.admin, "a")
        for name, future in (("即时商品", False), ("预约商品", True)):
            with self.subTest(name=name):
                await self.click(admin, "new")
                created = await self.answer(admin, name)
                self.assertIn("群成员暂时看不到", created.reply_text.await_args.args[0])
                self.assertNotIn(name, await member_catalog())
                if future:
                    await self.click(admin, "window")
                    start = datetime.fromtimestamp(self.now + 86400, timezone.utc).strftime("%Y-%m-%d %H:%M +00:00")
                    window = await self.answer(admin, f"{start} | - | 1")
                    self.assertIn("还看不到", window.reply_text.await_args.args[0])
                await self.click(admin, "spec")
                saved = await self.answer(admin, "标准 | stock | 0")
                self.assertIn("还看不到" if future else "可在商城看到", saved.reply_text.await_args.args[0])
                self.assertEqual(name in await member_catalog(), not future)
                await self.click(admin, "products")

    async def test_admin_import_member_variant_and_idempotent_code_job(self):
        pid,sid = self.sku("code")
        _,admin = await self.open(self.admin,"a")
        await self.click(admin,f"prod{pid}")
        await self.click(admin,f"sku{sid}")
        await self.click(admin,"codes")
        msg = await self.answer(admin,"FIRST-UNIQUE\nSECOND-UNIQUE\nFIRST-UNIQUE")
        msg.delete.assert_awaited_once()
        msg.reply_text.assert_awaited_once_with("✅ 已导入 2 个新码，重复项已跳过。", do_quote=False)
        self.assertNotIn("FIRST-UNIQUE",repr(self.bot.edit_message_text.await_args))
        self.assertEqual(self.shop.stock(self.shop.sku(self.cid,sid),self.now),2)
        group_msg = self.msg(self.cid,chat_type="supergroup")
        self.context.args = []
        await cmd_shop(NS(effective_message=group_msg,edited_message=None),self.context)
        public = group_msg.reply_text.await_args
        self.assertIn(f"shop_n{abs(self.cid)}_{pid}", public.kwargs["reply_markup"].inline_keyboard[0][0].url)
        self.assertNotIn("FIRST-UNIQUE",repr(public))

        _,member = await self.open(self.uid,pid)
        await self.click(member,f"sku{sid}")
        blocked = await self.click(member,"confirm",uid=999)
        self.assertTrue(blocked.answer.await_args.kwargs["show_alert"])
        await self.click(member,"confirm")
        await self.click(member,"claim")
        await self.click(member,"claim")
        self.assertEqual(len(self.shop.orders(self.cid,user_id=self.uid)),1)
        self.assertIsNone(self.shop.order(-10023,member.order))
        self.assertIsNone(self.shop.order(self.cid,member.order,self.uid+1))
        self.bot.send_message.side_effect = NetworkError("no exposed details")
        await tick_shop(self.engine,self.bot,self.now)
        row = self.shop.jobs(self.cid)[0]
        self.assertEqual(row["status"],"failed")
        await tick_shop(self.engine,self.bot,self.now)
        self.bot.send_message.assert_awaited_once()
        self.assertFalse(self.shop.retry(self.cid,row["id"],self.now,self.admin,expected_attempts=0))
        self.assertTrue(self.shop.retry(self.cid,row["id"],self.now,self.admin,expected_attempts=1))
        self.bot.send_message.side_effect = None
        await tick_shop(self.engine,self.bot,self.now)
        self.assertEqual(self.bot.send_message.await_count,2)
        for call in self.bot.send_message.await_args_list:
            self.assertEqual(call.args[0],self.uid)
            self.assertIn("FIRST-UNIQUE",call.args[1])
            self.assertTrue(call.kwargs["protect_content"])
        self.assertEqual(self.shop.order(self.cid,member.order)["state"],"sent")
        self.assertEqual(self.shop.stock(self.shop.sku(self.cid,sid),self.now),1)
        self.bot.get_chat_member.side_effect = lambda *_: NS(status="left")
        _,member = await self.open(self.uid,"o")
        self.assertIsNotNone(member)
        self.assertEqual(member.stage,"orders")

    async def test_restock_one_shot_optin_and_suppression_when_paused(self):
        _,sid = self.sku("stock")
        self.shop.subscribe(self.cid,self.uid,sid,True,self.now)
        self.shop.subscribe(self.cid,self.uid,sid,True,self.now)
        self.shop.subscribe(self.cid,self.uid+1,sid,True,self.now)
        self.shop.subscribe(self.cid,self.uid+1,sid,False,self.now)
        self.shop.set_stock(self.cid,sid,3,self.now)
        self.active = False
        await tick_shop(self.engine,self.bot,self.now)
        self.bot.send_message.assert_not_awaited()
        self.active = True
        await tick_shop(self.engine,self.bot,self.now)
        await tick_shop(self.engine,self.bot,self.now+1)
        self.bot.send_message.assert_awaited_once()
        self.assertEqual(self.bot.send_message.await_args.args[0],self.uid)
        self.assertIn("不代表预留",self.bot.send_message.await_args.args[1])
        self.shop.set_stock(self.cid,sid,9,self.now+2)
        await tick_shop(self.engine,self.bot,self.now+3)
        self.bot.send_message.assert_awaited_once()

    def test_bundle_atomic_and_components_scoped(self):
        _,one = self.sku("stock",4,"红")
        _,two = self.sku("stock",1,"蓝")
        _,pack = self.sku("bundle")
        self.shop.set_bundle(self.cid,pack,{one:2,two:1},self.now)
        self.assertEqual(self.shop.stock(self.shop.sku(self.cid,pack),self.now),1)
        order = self.shop.claim(self.cid,self.uid,pack,0,self.now,"request-one")
        self.assertEqual(self.shop.claim(self.cid,self.uid,pack,0,self.now,"request-one"),order)
        with self.assertRaises(ShopError):
            self.shop.claim(self.cid,self.uid+1,pack,0,self.now,"request-two")
        self.assertEqual(self.shop.sku(self.cid,one)["stock"],2)
        self.assertEqual(self.shop.sku(self.cid,two)["stock"],0)
        other = self.addons.add_product(-10023,"别人","","")
        other_sku = self.shop.create_sku(-10023,other,"红","stock",99)
        with self.assertRaises(ShopError):
            self.shop.set_bundle(self.cid,pack,{one:1,other_sku:1},self.now)
        self.shop.update_order(self.cid,order,self.admin,"sent",self.now)
        self.assertEqual(self.shop.order(self.cid,order)["state"],"sent")
        self.shop.update_order(self.cid,order,self.admin,"retry",self.now+1)
        self.assertEqual(self.shop.order(self.cid,order)["state"],"retry")
        self.assertEqual(len(self.shop.events(self.cid,order)),3)

    def test_window_cap_and_variant_stocks(self):
        pid,one = self.sku("stock",4,"红色")
        two = self.shop.create_sku(self.cid,pid,"蓝色","stock",4)
        self.shop.configure_product(self.cid,pid,self.now+100,self.now+300,1)
        self.assertEqual(self.shop.public_products(self.cid,self.now),[])
        self.assertEqual(len(self.shop.public_products(self.cid,self.now+150)),1)
        with self.assertRaises(ShopError):
            self.shop.claim(self.cid,self.uid,one,0,self.now,"before")
        self.shop.claim(self.cid,self.uid,one,0,self.now+150,"within")
        with self.assertRaises(ShopError):
            self.shop.claim(self.cid,self.uid,two,0,self.now+150,"limit")
        with self.assertRaises(ShopError):
            self.shop.claim(self.cid,self.uid+1,two,0,self.now+300,"expired")
        self.assertEqual(self.shop.sku(self.cid,two)["stock"],4)
        self.assertEqual(self.shop.sku(self.cid,one)["stock"],3)

    def test_pickup_capacity_reschedule_cancel_and_single_redemption(self):
        _,sku = self.sku("pickup",3)
        one = self.shop.add_slot(self.cid,sku,self.now+5,self.now+20,"一号桌",1,self.now)
        two = self.shop.add_slot(self.cid,sku,self.now+25,self.now+35,"二号桌",2,self.now)
        a = self.shop.claim(self.cid,self.uid,sku,one,self.now,"one")
        with self.assertRaises(ShopError):
            self.shop.claim(self.cid,self.uid+1,sku,one,self.now,"full")
        original = self.shop.order(self.cid,a,self.uid)["pickup_token"]
        self.shop.change_pickup(self.cid,self.uid,a,two,self.now+2)
        new = self.shop.order(self.cid,a,self.uid)["pickup_token"]
        self.assertNotEqual(original,new)
        b = self.shop.claim(self.cid,self.uid+1,sku,one,self.now+3,"another")
        with self.assertRaises(ShopError):
            self.shop.change_pickup(self.cid,self.uid,b,0,self.now+4)
        self.shop.change_pickup(self.cid,self.uid+1,b,0,self.now+4)
        self.assertEqual(self.shop.sku(self.cid,sku)["stock"],2)
        with self.assertRaises(ShopError):
            self.shop.verify_pickup(self.cid,self.admin,original,self.now+10)
        with self.assertRaises(ShopError):
            self.shop.verify_pickup(self.cid,self.admin,new,self.now+15)
        self.assertEqual(self.shop.verify_pickup(self.cid,self.admin,new,self.now+30),a)
        with self.assertRaises(ShopError):
            self.shop.verify_pickup(self.cid,self.admin,new,self.now+31)

    async def test_nonmembers_and_unenrolled_pilot_fail_closed_but_keep_legacy_shop(self):
        self.bot.get_chat_member.side_effect = lambda *_: NS(status="left")
        pid,_ = self.sku("stock",1)
        msg,s = await self.open(self.uid,pid)
        self.assertIsNone(s)
        self.assertIn("群成员",msg.reply_text.await_args.args[0])
        self.bot.get_chat_member.side_effect = lambda *_: NS(status="member")
        self.active = False
        self.product("外部商品","https://example.com/shop")
        _,s = await self.open(self.uid,pid)
        self.assertIsNone(s)
        group = self.msg(self.cid,chat_type="supergroup")
        self.context.args = []
        await cmd_shop(NS(effective_message=group,edited_message=None),self.context)
        text = group.reply_text.await_args.args[0]
        self.assertIn("外部商品",text)
        self.assertNotIn(f"#{pid} 商品",text)

    async def test_live_admin_is_required_independent_of_instance_owner_override(self):
        pid,sid = self.sku("code")
        _,admin = await self.open(self.admin,"a")
        await self.click(admin,f"prod{pid}")
        await self.click(admin,f"sku{sid}")
        await self.click(admin,"codes")
        self.bot.get_chat_member.side_effect = lambda *_: NS(status="member")
        msg = await self.answer(admin,"SHOULD-NOT-IMPORT")
        self.assertIn("权限",msg.reply_text.await_args.args[0])
        self.assertEqual(self.shop.stock(self.shop.sku(self.cid,sid),self.now),0)
        _,admin = await self.open(self.admin,"a")
        self.assertIsNone(admin)
        self.bot.get_chat_member.side_effect = NetworkError("not checked")
        _,admin = await self.open(self.admin,"a")
        self.assertIsNone(admin)

    async def test_rate_limited_delivery_waits_without_allocating_another_code(self):
        from telegram.error import RetryAfter
        _,sid = self.sku("code")
        self.shop.import_codes(self.cid,sid,["ONCE","NOT-USED"],self.now)
        oid = self.shop.claim(self.cid,self.uid,sid,0,self.now,"claim")
        self.bot.send_message.side_effect = RetryAfter(20)
        await tick_shop(self.engine,self.bot,self.now)
        self.assertEqual(self.shop.jobs(self.cid)[0]["status"],"queued")
        self.bot.send_message.side_effect = None
        await tick_shop(self.engine,self.bot,self.now+10)
        self.bot.send_message.assert_awaited_once()
        await tick_shop(self.engine,self.bot,self.now+22)
        self.assertEqual(self.bot.send_message.await_count,2)
        self.assertEqual(self.shop.order(self.cid,oid)["state"],"sent")
        self.assertEqual(self.shop.stock(self.shop.sku(self.cid,sid),self.now+22),1)
