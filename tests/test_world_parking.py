"""Authoritative parking transactions; no external services or wall-clock waits."""
import sqlite3
import tempfile
from adkiller.worlds_store import WorldStore
from adkiller.world_parking import CARS, MAX_SECONDS
import unittest


class ParkingTests(unittest.TestCase):
    def setUp(self):
        self.conn=sqlite3.connect(":memory:")
        self.conn.row_factory=sqlite3.Row
        self.store=WorldStore(self.conn)
        self.w=self.store.worlds["parking"]
        self.now=1800000000
        for uid in range(1,5):self.a(uid,"join")

    def tearDown(self):self.conn.close()

    def v(self,uid):return self.store.view("parking",uid,self.now)

    def a(self,uid,op,**kw):
        return self.store.action("parking",uid,dict(type=op,revision=self.v(uid)["revision"],**kw),self.now)[0]

    def friend(self,a,b):
        self.a(a,"friend",code=self.v(b)["own"]["code"])
        self.a(b,"accept",alias=self.v(a)["own"]["alias"])

    def visit(self,driver,host):
        return self.a(driver,"visit",alias=self.v(host)["own"]["alias"])

    def park(self,driver,host,slot=0):
        self.visit(driver,host)
        return self.a(driver,"park",alias=self.v(host)["own"]["alias"],slot=slot)["own"]["parking"]

    def test_mutual_consent_and_private_codes(self):
        self.a(1,"friend",code=self.v(2)["own"]["code"])
        with self.assertRaises(ValueError):self.visit(1,2)
        with self.assertRaises(ValueError):self.a(1,"accept",alias=self.v(2)["own"]["alias"])
        self.a(2,"accept",alias=self.v(1)["own"]["alias"])
        self.assertEqual(len(self.v(1)["friends"]),1)
        self.assertNotIn(self.v(2)["own"]["code"],str(self.v(1)))
        self.a(2,"nickname",nickname="小汽车")
        self.assertEqual(self.v(1)["friends"][0]["nickname"],"小汽车")
        self.assertNotIn("小汽车",str(self.v(3)))
        with self.assertRaises(ValueError):self.a(2,"nickname",nickname="<script>")
        old=self.v(2)["own"]["code"]
        self.a(2,"rotate_code")
        self.assertNotEqual(self.v(2)["own"]["code"],old)
        with self.assertRaises(ValueError):self.a(3,"friend",code=old)

    def test_ticket_splits_real_earnings_exactly_once(self):
        self.friend(1,2)
        p=self.park(1,2)
        self.now+=601
        self.assertEqual(self.v(1)["own"]["parking"]["gross"],20)
        self.assertEqual(self.v(2)["own"]["slots"][0]["fine"],6)
        # A driver cannot ticket their own car, or a visitor recall another's.
        with self.assertRaises(ValueError):self.a(1,"ticket",token=p["token"])
        with self.assertRaises(ValueError):self.a(2,"recall",token=p["token"])
        self.a(2,"ticket",token=p["token"])
        self.assertEqual(self.v(1)["own"]["coins"],114)
        self.assertEqual(self.v(2)["own"]["coins"],106)
        self.assertIsNone(self.v(1)["own"]["parking"])
        self.assertFalse(self.v(2)["own"]["slots"][0]["occupied"])
        with self.assertRaises(ValueError):self.a(2,"ticket",token=p["token"])
        with self.assertRaises(ValueError):self.a(1,"recall",token=p["token"])
        self.assertEqual(self.v(2)["own"]["fines"],6)
        self.assertEqual(self.v(1)["own"]["earned"],14)

    def test_no_existing_balance_deduction_zero_accrual(self):
        self.friend(1,2)
        p=self.park(1,2)
        self.a(2,"ticket",token=p["token"])
        self.assertEqual(self.v(1)["own"]["coins"],100)
        self.assertEqual(self.v(2)["own"]["coins"],100)

    def test_offline_expiry_server_time_and_recall(self):
        self.friend(1,2)
        p=self.park(1,2)
        self.now-=600 # a server clock regression cannot earn or deduct.
        self.assertEqual(self.v(1)["own"]["parking"]["gross"],0)
        self.now+=600+MAX_SECONDS+10000
        self.store.tick(self.now)
        self.assertIsNone(self.v(1)["own"]["parking"])
        total=MAX_SECONDS//60*CARS[0][2]
        self.assertEqual(self.v(1)["own"]["coins"],100+total)
        self.assertEqual(self.v(2)["own"]["coins"],100)
        self.store.tick(self.now+MAX_SECONDS)
        with self.assertRaises(ValueError):self.a(1,"recall",token=p["token"])
        self.assertEqual(self.v(1)["own"]["coins"],100+total)

    def test_park_uniqueness_stale_revision_and_occupant_privacy(self):
        self.friend(1,2);self.friend(3,2);self.friend(1,4)
        p=self.park(1,2)
        with self.assertRaises(ValueError):self.park(3,2)
        self.visit(3,2);v=self.v(3)
        slot=v["visit"]["slots"][0]
        self.assertEqual(slot["driver"],"其他车友")
        self.assertEqual(slot["token"],"")
        with self.assertRaises(ValueError):self.park(1,4)
        with self.assertRaises(ValueError):self.a(1,"upgrade")
        stale=self.v(1)["revision"]
        self.now+=120
        self.a(1,"recall",token=p["token"])
        with self.assertRaises(ValueError):self.store.action("parking",1,dict(type="recall",revision=stale,token=p["token"]),self.now)
        self.assertEqual(self.v(1)["own"]["coins"],104)
        next_p=self.park(3,2,0)
        self.assertNotEqual(p["token"],next_p["token"])
        with self.assertRaises(ValueError):self.a(2,"ticket",token=p["token"])
        self.assertTrue(self.v(2)["own"]["slots"][0]["occupied"])

    def test_remove_revokes_and_settles_both_directions(self):
        self.friend(1,2)
        self.park(1,2);self.park(2,1)
        self.now+=120
        self.a(1,"remove",alias=self.v(2)["own"]["alias"])
        for uid in (1,2):
            v=self.v(uid)
            self.assertIsNone(v["own"]["parking"])
            self.assertEqual(v["own"]["coins"],104)
            self.assertEqual(v["friends"],[])
            self.assertIsNone(v["visit"])
        with self.assertRaises(ValueError):self.park(1,2)

    def test_car_upgrade_slot_expand_and_actual_higher_yield(self):
        self.friend(1,2)
        with self.assertRaises(ValueError):self.a(1,"upgrade")
        p=self.park(1,2)
        self.now+=MAX_SECONDS-1
        self.a(1,"recall",token=p["token"])
        before=self.v(1)["own"]["coins"]
        v=self.a(1,"upgrade")
        self.assertEqual(v["own"]["car"],1)
        self.assertEqual(v["own"]["coins"],before-CARS[1][1])
        before=v["own"]["coins"]
        self.a(1,"expand")
        self.assertEqual(self.v(1)["own"]["spaces"],4)
        self.assertEqual(self.v(1)["own"]["coins"],before-250)
        p=self.park(1,2)
        self.now+=600
        self.assertEqual(self.v(1)["own"]["parking"]["gross"],40)
        self.a(1,"recall",token=p["token"])
        # Test-only funds so all levels and expansion caps can be exercised.
        with self.conn:self.conn.execute("UPDATE pk_player SET coins=100000 WHERE uid=1")
        for _ in range(3):self.a(1,"upgrade")
        self.assertEqual(self.v(1)["own"]["car"],4)
        with self.assertRaises(ValueError):self.a(1,"upgrade")
        for _ in range(8):self.a(1,"expand")
        self.assertEqual(self.v(1)["own"]["spaces"],12)
        with self.assertRaises(ValueError):self.a(1,"expand")

    def test_admin_pause_does_not_strand_cars(self):
        self.friend(1,2);self.friend(3,2)
        p=self.park(1,2)
        self.store.admin("parking","parking_off",self.now)
        self.assertFalse(self.v(1)["enabled"])
        with self.assertRaises(ValueError):self.park(3,2,1)
        self.now+=120
        self.a(2,"ticket",token=p["token"])
        self.assertEqual(self.v(2)["own"]["coins"],101)
        self.store.admin("parking","parking_on",self.now)
        self.assertTrue(self.park(3,2,1))

    def test_persistence_and_default_open_world_switches(self):
        with tempfile.TemporaryDirectory() as td:
            c=sqlite3.connect(td+"/db");c.row_factory=sqlite3.Row
            s=WorldStore(c)
            self.assertEqual(s.settings(-1001),(True,set(s.worlds)))
            s.configure(-1001,"friendfarm",False)
            self.assertEqual(s.settings(-1001),(True,set(s.worlds)-{"friendfarm"}))
            for uid in (1,2):s.action("parking",uid,{"type":"join","revision":0},self.now)
            v=lambda uid:s.view("parking",uid,self.now)
            act=lambda uid,op,**kw:s.action("parking",uid,{"type":op,"revision":v(uid)["revision"],**kw},self.now)
            act(1,"friend",code=v(2)["own"]["code"]);act(2,"accept",alias=v(1)["own"]["alias"])
            act(1,"visit",alias=v(2)["own"]["alias"]);act(1,"park",alias=v(2)["own"]["alias"],slot=1)
            c.close();c=sqlite3.connect(td+"/db");c.row_factory=sqlite3.Row;s=WorldStore(c)
            self.assertEqual(s.settings(-1001),(True,set(s.worlds)-{"friendfarm"}))
            v=s.view("parking",1,self.now+120)
            self.assertEqual(v["own"]["parking"]["gross"],4)
            self.assertEqual(v["own"]["parking"]["slot"],1)
            c.close()
