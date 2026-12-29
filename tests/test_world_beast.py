"""Behavioral tests of persistent all-server virtual raid, no Telegram/network."""
import sqlite3
import tempfile
import unittest
from pathlib import Path
from datetime import datetime

from adkiller.world_beast import BeastWorld, UTC8, MAX_WARD, MAX_PLAYERS, JOIN_COOLDOWN, WAIT_SECONDS


class BeastTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.file = Path(self.tmp.name) / "raid.db"
        self.connect()
        self.now = datetime(2026, 12, 29, 20, tzinfo=UTC8).timestamp()

    def connect(self):
        self.conn = sqlite3.connect(self.file)
        self.conn.row_factory = sqlite3.Row
        self.w = BeastWorld(self.conn)

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def admin(self, op, now=None):
        with self.conn:
            return self.w.admin(op, self.now if now is None else now)

    def view(self, uid, now=None):
        with self.conn:
            return self.w.view(uid, self.now if now is None else now)

    def action(self, uid, op, now=None, **fields):
        now = self.now if now is None else now
        if "event_id" not in fields:
            fields["event_id"] = self.view(uid, now)["event_id"]
        with self.conn:
            return self.w.action(uid, {"op":op, **fields}, now)

    def start(self, hp=1200, sec=20):
        self.admin(f"hp_{hp}")
        self.admin(f"turn_{sec}")
        self.admin("start_training")
        return self.view(1)

    def test_default_and_scheduled_festival(self):
        self.assertEqual(self.view(1)["phase"], "idle")
        self.assertFalse(self.view(1)["can_join"])
        self.admin("start_festival")
        e = self.view(1)
        self.assertEqual(e["phase"], "scheduled")
        self.assertEqual(datetime.fromtimestamp(e["finale"], UTC8).isoformat(), "2027-02-05T20:00:00+08:00")
        self.assertEqual(datetime.fromtimestamp(e["ends"], UTC8).isoformat(), "2027-02-06T00:00:00+08:00")
        self.assertEqual(datetime.fromtimestamp(e["starts"], UTC8).isoformat(), "2027-01-29T00:00:00+08:00")
        with self.assertRaises(ValueError):
            self.action(1, "join")
        with self.assertRaises(ValueError):
            self.admin("start_training")
        with self.assertRaises(ValueError):
            self.admin("turn_20")
        self.assertEqual(self.view(1, e["starts"])["phase"],"prep")
        self.assertEqual(self.view(1, e["finale"])["phase"],"final")
        self.assertEqual(self.view(1, e["ends"])["phase"],"lost")
        self.assertEqual(self.view(1, e["ends"]+100)["history"][0]["result"], "lost")
        self.assertEqual(len(self.view(1,e["ends"]+100)["history"]), 1)

    def test_festival_cancel_before_start_can_reschedule_but_not_after(self):
        self.admin("start_festival")
        first=self.view(1)
        self.admin("cancel")
        self.admin("hp_1200")
        self.admin("start_festival")
        second=self.view(1)
        self.assertEqual(second["finale"],first["finale"])
        self.assertEqual(second["hp"],1200)
        self.assertEqual(second["event_id"],first["event_id"]+1)
        self.admin("cancel",second["starts"]+1)
        self.admin("start_festival",second["starts"]+2)
        self.assertEqual(datetime.fromtimestamp(self.view(1,second["starts"]+2)["finale"], UTC8).isoformat(), "2028-01-25T20:00:00+08:00")

    def test_fifo_turn_and_one_ticket_replay(self):
        self.start()
        self.action(11, "join")
        self.action(22, "join")
        self.action(33, "join")
        self.assertIn("已在", self.action(22, "join"))
        a,b,c=(self.view(i) for i in [11,22,33])
        self.assertEqual(a["queue_count"], 3)
        self.assertEqual([x["self"]["position"] for x in (a,b,c)], [1,2,3])
        self.assertTrue(a["self"]["your_turn"])
        self.assertFalse(b["self"]["your_turn"])
        with self.assertRaises(ValueError):
            self.action(22,"firecracker",ticket=b["self"]["ticket"])
        with self.assertRaises(ValueError):
            self.action(11,"firecracker",ticket=b["self"]["ticket"])
        ta=a["self"]["ticket"]
        self.action(11, "couplet", ticket=ta)
        a,b=(self.view(i) for i in [11,22])
        self.assertEqual(a["ward"], 1)
        self.assertEqual(a["hp"], 1190)
        self.assertEqual(a["self"]["damage"], 10)
        self.assertEqual(a["self"]["couplets"], 1)
        self.assertTrue(b["self"]["your_turn"])
        self.assertEqual(b["hp"], a["hp"])
        self.assertEqual(b["participants"], 1)
        self.assertEqual(b["self"]["damage"], 0)
        with self.assertRaises(ValueError):
            self.action(11,"couplet",ticket=ta)
        with self.assertRaises(ValueError):
            self.action(11, "join")
        tb=b["self"]["ticket"]
        self.action(22,"firecracker",ticket=tb)
        c=self.view(33)
        self.assertEqual(c["hp"],1164)
        self.assertTrue(c["self"]["your_turn"])
        self.assertEqual(c["participants"],2)
        self.assertEqual(c["actions"],2)
        self.assertEqual(c["damage"],36)

    def test_expire_skip_and_leave(self):
        self.start()
        for i in (1,2,3): self.action(i,"join")
        t1=self.view(1)["self"]["ticket"]
        x=self.view(2, self.now+20)
        self.assertTrue(x["self"]["your_turn"])
        self.assertEqual(self.view(1,self.now+20)["self"]["ticket"],0)
        with self.assertRaises(ValueError):
            self.action(1,"firecracker",self.now+20,ticket=t1)
        self.action(2,"leave",self.now+20,ticket=x["self"]["ticket"])
        self.assertTrue(self.view(3,self.now+20)["self"]["your_turn"])
        self.assertEqual(self.view(3,self.now+20)["hp"],1200)
        self.assertEqual(self.view(3,self.now+1000)["queue_count"],0)
        self.assertEqual(self.view(3,self.now+1000)["hp"],1200)

    def test_daily_phase_cap_and_new_day(self):
        base=self.now
        self.start()
        for j in range(3):
            now=base+j*JOIN_COOLDOWN
            self.action(1,"join",now)
            self.action(1,"couplet",now,ticket=self.view(1,now)["self"]["ticket"])
        self.assertEqual(self.view(1,base+60)["self"]["used"],3)
        self.assertFalse(self.view(1,base+60)["can_join"])
        with self.assertRaises(ValueError):
            self.action(1,"join",base+60)
        final=base+601
        self.assertEqual(self.view(1,final)["self"]["used"],0)
        self.assertEqual(self.view(1,final)["self"]["quota"],6)
        for j in range(6):
            now=final+j*JOIN_COOLDOWN
            self.action(1,"join",now)
            self.action(1,"couplet",now,ticket=self.view(1,now)["self"]["ticket"])
        self.assertEqual(self.view(1,final+120)["self"]["used"],6)
        with self.assertRaises(ValueError):
            self.action(1,"join",final+120)
        self.admin("cancel",final+121)
        # New formal event: midnight resets UTC+8 quotas during prep.
        self.admin("start_festival",final+122)
        eve=datetime(2027,2,4,23,59,tzinfo=UTC8).timestamp()
        for i in range(3):
            now=eve+i*20
            self.action(1,"join",now)
            self.action(1,"couplet",now,ticket=self.view(1,now)["self"]["ticket"])
        self.assertEqual(self.view(1,eve+60)["self"]["used"],0)
        self.assertEqual(self.view(1,eve+60)["self"]["actions"],3)
        self.assertTrue(self.view(1,eve+60)["can_join"])

    def test_prep_floor_ward_and_final_victory(self):
        start=self.start()
        # Use different players to show shared state and reach the pre-finale floor.
        for i in range(1,26):
            self.action(i,"join",self.now+i)
            self.action(i,"couplet",self.now+i,ticket=self.view(i,self.now+i)["self"]["ticket"])
        s=self.view(26,self.now+30)
        self.assertEqual(s["ward"],MAX_WARD)
        for i in range(26,100):
            now=self.now+i
            if self.view(i,now)["prepared"]:break
            self.action(i,"join",now)
            self.action(i,"firecracker",now,ticket=self.view(i,now)["self"]["ticket"])
        s=self.view(1,self.now+200)
        self.assertTrue(s["prepared"])
        self.assertEqual(s["hp"], 480)
        self.assertFalse(s["can_join"])
        self.assertFalse(s["can_firecracker"])
        self.assertEqual(s["queue_count"],0)
        now=self.now+600
        self.assertEqual(self.view(100,now)["phase"],"final")
        for i in range(100,110):
            if self.view(i,now)["phase"]=="won":break
            self.action(i,"join",now)
            self.action(i,"firecracker",now,ticket=self.view(i,now)["self"]["ticket"])
            now+=1
        s=self.view(1,now)
        self.assertEqual(s["phase"], "won")
        self.assertEqual(s["hp"],0)
        self.assertEqual(s["damage"],1200)
        self.assertEqual(s["history"][0]["damage"],1200)
        self.assertEqual(s["queue_count"],0)
        with self.assertRaises(ValueError):self.action(200,"join",now)
        self.assertEqual(s["event_id"],start["event_id"])

    def test_phase_transition_invalidates_active_ticket_and_preserves_waiter(self):
        self.start(sec=60)
        close=self.now+590
        self.action(1,"join",close)
        self.action(2,"join",close)
        a=self.view(1,close)
        self.assertEqual(a["active_until"],self.now+600)
        b=self.view(2,self.now+600)
        self.assertTrue(b["self"]["your_turn"])
        self.assertEqual(b["phase"],"final")
        with self.assertRaises(ValueError):
            self.action(1,"firecracker",self.now+600,ticket=a["self"]["ticket"])
        self.assertEqual(self.view(1,self.now+600)["hp"],1200)

    def test_persistence_and_event_fence(self):
        e=self.start()
        self.action(7,"join")
        self.action(8,"join")
        ticket=self.view(7)["self"]["ticket"]
        self.action(7,"couplet",ticket=ticket)
        waiting=self.view(8)["self"]["ticket"]
        self.conn.close()
        self.connect()
        s=self.view(8,self.now+1)
        self.assertEqual(s["hp"],1190)
        self.assertEqual(s["ward"],1)
        self.assertEqual(s["self"]["ticket"],waiting)
        self.assertTrue(s["self"]["your_turn"])
        self.admin("cancel",self.now+2)
        self.assertEqual(self.view(8,self.now+2)["history"][0]["result"],"cancelled")
        self.admin("start_training",self.now+3)
        next_e=self.view(8,self.now+3)
        self.assertEqual(next_e["event_id"],e["event_id"]+1)
        self.assertEqual(next_e["hp"],1200)
        self.assertEqual(next_e["self"]["damage"],0)
        with self.assertRaises(ValueError):
            self.action(8,"firecracker",self.now+3,event_id=e["event_id"],ticket=waiting)
        self.assertEqual(len(next_e["history"]),1)

    def test_bounds_and_admin(self):
        self.start(sec=60)
        s=self.view(1)
        self.assertEqual(s["queue_limit"],WAIT_SECONDS//60)
        for i in range(1,s["queue_limit"]+1):
            self.action(i,"join")
        with self.assertRaises(ValueError):self.action(999,"join")
        with self.assertRaises(ValueError):self.admin("hp_40000")
        acts=self.w.admin_view(self.now)["actions"]
        self.assertEqual([a[0] for a in acts],["cancel"])
        self.admin("cancel")
        with self.assertRaises(ValueError):self.admin("cancel")
        self.admin("hp_40000")
        self.admin("turn_20")
        self.assertNotIn("secret",self.w.admin_view(self.now)["text"])
        self.admin("start_training")
        self.assertEqual(self.view(1)["hp"],40000)
        with self.conn:
            self.conn.executemany("INSERT INTO beast_world_players(uid,day) VALUES(?,?)",((i,0) for i in range(1,MAX_PLAYERS+1)))
        with self.assertRaises(ValueError):self.action(MAX_PLAYERS+1,"join")
        with self.assertRaises(ValueError):self.action(1,"join",anything=123)
        with self.assertRaises(ValueError):self.action(1,"join",event_id=True)
        with self.assertRaises(ValueError):self.action(1,"bad")
        with self.assertRaises(ValueError):self.action(0,"join")

    def test_privacy_and_history_cap(self):
        self.start()
        uid=36182991234
        self.action(uid,"join")
        self.action(uid,"firecracker",ticket=self.view(uid)["self"]["ticket"])
        a=self.view(10)
        self.assertNotIn(str(uid),str(a))
        self.assertEqual(a["participants"],1)
        self.assertEqual(a["self"]["damage"],0)
        for i in range(15):
            now=self.now+i*2+1
            self.admin("cancel", now)
            self.admin("start_training", now+1)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM beast_world_history").fetchone()[0],12)


if __name__=="__main__":unittest.main()
