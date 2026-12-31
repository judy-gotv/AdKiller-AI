"""Separate EV charging world: same proven transaction guards, no shared state."""
import sqlite3
import unittest
from adkiller.worlds_store import WorldStore
from adkiller.world_charging import EVS


class ChargingTests(unittest.TestCase):
    def setUp(self):
        self.conn=sqlite3.connect(":memory:");self.conn.row_factory=sqlite3.Row
        self.s=WorldStore(self.conn);self.now=1800000000
        for uid in (1,2,3):
            for kind in ("parking","charging"):self.a(kind,uid,"join")

    def tearDown(self):self.conn.close()

    def v(self,kind,uid):return self.s.view(kind,uid,self.now)

    def a(self,kind,uid,op,**kw):
        return self.s.action(kind,uid,dict(type=op,revision=self.v(kind,uid)["revision"],**kw),self.now)[0]

    def friend(self,a,b):
        self.a("charging",a,"friend",code=self.v("charging",b)["own"]["code"])
        self.a("charging",b,"accept",alias=self.v("charging",a)["own"]["alias"])

    def charge(self,a,b,slot=0):
        alias=self.v("charging",b)["own"]["alias"]
        self.a("charging",a,"visit",alias=alias)
        return self.a("charging",a,"park",alias=alias,slot=slot)["own"]["parking"]

    def test_independent_consent_settings_and_economy(self):
        with self.assertRaises(ValueError):
            self.a("charging",1,"friend",code=self.v("parking",2)["own"]["code"])
        self.friend(1,2)
        self.assertEqual(self.v("parking",1)["friends"],[])
        self.assertNotEqual(self.v("parking",1)["own"]["alias"],self.v("charging",1)["own"]["alias"])
        p=self.charge(1,2)
        self.now+=600
        self.a("charging",2,"ticket",token=p["token"])
        self.assertEqual(self.v("charging",1)["own"]["coins"],121)
        self.assertEqual(self.v("charging",2)["own"]["coins"],109)
        self.assertEqual(self.v("parking",1)["own"]["coins"],100)
        self.assertEqual(self.v("parking",2)["own"]["coins"],100)
        with self.assertRaises(ValueError):self.a("charging",2,"ticket",token=p["token"])
        self.assertEqual(self.s.settings(-1001),(True,set(self.s.worlds)))
        self.s.configure(-1001,"parking",False)
        self.assertEqual(self.s.settings(-1001),(True,set(self.s.worlds)-{"parking"}))
        self.assertEqual(self.s.settings(-1002),(True,set(self.s.worlds)))
        self.s.admin("charging","parking_off",self.now)
        self.assertFalse(self.v("charging",1)["enabled"])
        self.assertTrue(self.v("parking",1)["enabled"])

    def test_charge_time_cap_ev_upgrade_and_slot(self):
        self.friend(1,2);self.friend(3,2)
        p=self.charge(1,2)
        with self.assertRaises(ValueError):self.charge(3,2)
        self.now+=6*3600+300
        self.s.tick(self.now)
        self.assertEqual(self.v("charging",1)["own"]["coins"],100+360*EVS[0][2])
        self.assertFalse(self.v("charging",2)["own"]["slots"][0]["occupied"])
        v=self.a("charging",1,"upgrade");self.assertEqual(v["own"]["car"],1)
        self.a("charging",1,"expand");self.assertEqual(self.v("charging",1)["own"]["spaces"],4)
        new=self.charge(1,2)
        self.assertNotEqual(p["token"],new["token"])
        with self.assertRaises(ValueError):self.a("charging",2,"ticket",token=p["token"])
        self.now+=120;self.assertEqual(self.v("charging",1)["own"]["parking"]["gross"],10)
        self.a("charging",1,"recall",token=new["token"])
        self.assertIsNone(self.v("charging",1)["own"]["parking"])
