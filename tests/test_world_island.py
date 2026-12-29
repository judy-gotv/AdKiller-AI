"""Real SQLite floating islands, authoritative actions, rollover and persistence."""
import json
import shutil
import sqlite3
import subprocess
import tempfile
import unittest
from pathlib import Path

from adkiller.world_island import (
    IslandWorld, ISLANDS, FACTIONS, RESOURCES, landscape, world_day,
    DAY_OFFSET, MARKET_START, GATHER_LIMIT, GATHER_COOLDOWN,
)

# Middle of a fixed server day (UTC+8) keeps travel deterministic.
NOW = 21000 * 86400 - DAY_OFFSET + 12 * 3600


class IslandTests(unittest.TestCase):
    def setUp(self):
        self.td=tempfile.TemporaryDirectory()
        self.path=str(Path(self.td.name)/"world.sqlite")
        self.open()

    def open(self):
        self.conn=sqlite3.connect(self.path)
        self.conn.row_factory=sqlite3.Row
        self.world=IslandWorld(self.conn)

    def tearDown(self):
        self.conn.close();self.td.cleanup()

    def view(self, uid, now=NOW):
        with self.conn:
            return self.world.view(uid,now)

    def action(self, uid, now=NOW, **params):
        params.setdefault("revision",self.view(uid,now)["revision"])
        with self.conn:
            return self.world.action(uid,params,now)

    def join(self, uid, faction="sun", now=NOW):
        return self.action(uid,now,type="join",faction=faction)

    def go(self,uid,dest,now=NOW):
        """Traverse real open edges, waiting on authoritative ETAs."""
        state=self.view(uid,now)
        origin=state["own"]["zone"]
        seen={origin}
        queue=[(origin,[])]
        path=None
        while queue:
            curr,steps=queue.pop(0)
            if curr==dest:
                path=steps
                break
            for r in state["routes"]:
                if not r["open"] or curr not in (r["a"],r["b"]):
                    continue
                nxt=r["b"] if curr==r["a"] else r["a"]
                if nxt in seen:continue
                seen.add(nxt);queue.append((nxt,steps+[nxt]))
        self.assertIsNotNone(path)
        for step in path:
            self.action(uid,now,type="travel",to=step)
            state=self.view(uid,now)
            now=state["own"]["arrival"]+1
            self.assertEqual(self.view(uid,now)["own"]["zone"],step)
        return now

    def test_daily_drift_weather_and_guaranteed_open_graph(self):
        patterns=set()
        positions=set()
        for day in range(21000,21050):
            zones,routes=landscape(day)
            self.assertEqual((zones,routes),landscape(day))
            edges=tuple(sorted((r["a"],r["b"]) for r in routes if r["open"]))
            patterns.add(edges)
            positions.add(tuple((z["x"],z["y"]) for z in zones.values()))
            seen={"harbor"}
            for _ in ISLANDS:
                for a,b in edges:
                    if a in seen or b in seen:seen.update((a,b))
            self.assertEqual(seen,set(ISLANDS))
            for r in routes:
                if r["corridor"]:self.assertTrue(r["open"])
                self.assertLessEqual(r["seconds"],240)
            self.assertTrue(all(10<=z["x"]<=90 and 12<=z["y"]<=88 for z in zones.values()))
        self.assertGreater(len(patterns),5)
        self.assertEqual(len(positions),50)

    def test_join_and_private_view_revision_fencing(self):
        before=self.view(123)
        self.assertIsNone(before["own"]);self.assertEqual(before["revision"],0)
        for payload in ({"type":"gather"},{"type":"join","faction":"madeup"},{"type":"join","faction":[]},
                        {"type":"join","faction":"sun","revision":True}):
            with self.assertRaises(ValueError):self.action(123,**payload)
        self.join(123)
        state=self.view(123)
        self.assertEqual(state["own"]["inventory"],{"wood":4,"grain":4,"crystal":4})
        self.assertEqual(state["revision"],1)
        self.assertIsNone(self.view(456)["own"])
        encoded=json.dumps(self.view(456),ensure_ascii=False)
        self.assertNotIn('"uid"',encoded)
        self.assertNotIn('"player_id"',encoded)
        with self.assertRaises(ValueError):self.action(123,type="join",faction="moon",revision=0)
        self.assertEqual(self.view(123)["own"]["faction"],"sun")
        self.assertEqual(self.view(123)["own"]["inventory"],state["own"]["inventory"])

    def test_travel_route_validation_and_persisted_arrival(self):
        self.join(1)
        state=self.view(1)
        open_route=next(r for r in state["routes"] if r["open"] and "harbor" in (r["a"],r["b"]))
        dest=open_route["b"] if open_route["a"]=="harbor" else open_route["a"]
        with self.assertRaises(ValueError):self.action(1,type="travel",to="invalid")
        self.action(1,type="travel",to=dest)
        sailing=self.view(1)
        self.assertEqual(sailing["own"]["zone"],"harbor")
        self.assertEqual(sailing["own"]["dest"],dest)
        self.assertEqual(sailing["own"]["arrival"],NOW+open_route["seconds"])
        for payload in ({"type":"gather"},{"type":"travel","to":dest},{"type":"trade","give":"wood","get":"crystal"},{"type":"contest"}):
            with self.assertRaises(ValueError):self.action(1,**payload)
        self.conn.close();self.open()
        self.assertEqual(self.view(1)["own"]["arrival"],sailing["own"]["arrival"])
        self.assertEqual(self.view(1,NOW+open_route["seconds"]-1)["own"]["dest"],dest)
        settled=self.view(1,NOW+open_route["seconds"])
        self.assertEqual(settled["own"]["zone"],dest)
        self.assertEqual(settled["own"]["dest"],"")
        self.assertGreater(settled["revision"],sailing["revision"])
        self.assertIsNotNone(settled["market"])

    def test_closed_route_rejects_even_if_known_destination(self):
        day=next(d for d in range(21000,21050) if any(
            not r["open"] and "harbor" in (r["a"],r["b"]) for r in landscape(d)[1]))
        t=day*86400-DAY_OFFSET+3600
        self.join(8,now=t)
        closed=next(r for r in self.view(8,t)["routes"] if not r["open"] and "harbor" in (r["a"],r["b"]))
        dest=closed["b"] if closed["a"]=="harbor" else closed["a"]
        with self.assertRaisesRegex(ValueError,"航道未开放"):
            self.action(8,t,type="travel",to=dest)
        self.assertFalse(self.view(8,t)["own"]["dest"])

    def test_real_market_transfers_and_rollback(self):
        self.join(11);self.join(12,"moon")
        s=self.view(11)
        offer=next(o for o in s["market"]["offers"] if o["give"]=="wood" and o["get"]=="crystal")
        self.assertTrue(offer["available"])
        self.action(11,type="trade",give="wood",get="crystal",revision=s["revision"])
        after=self.view(11)
        self.assertEqual(after["own"]["inventory"]["wood"],4-offer["cost"])
        self.assertEqual(after["own"]["inventory"]["crystal"],4+offer["reward"])
        self.assertEqual(self.view(12)["market"]["stocks"]["wood"],MARKET_START+offer["cost"])
        self.assertEqual(self.view(12)["market"]["stocks"]["crystal"],MARKET_START-offer["reward"])
        with self.assertRaisesRegex(ValueError,"状态已有变化"):
            self.action(11,type="trade",give="wood",get="crystal",revision=s["revision"])
        with self.assertRaisesRegex(ValueError,"冷却"):
            self.action(11,type="trade",give="wood",get="crystal")
        self.assertEqual(self.view(11)["market"],after["market"])
        with self.assertRaises(ValueError):self.action(11,type="trade",give=["wood"],get="crystal")
        self.assertEqual(self.view(11)["own"]["inventory"],after["own"]["inventory"])
        self.conn.close();self.open()
        self.assertEqual(self.view(12)["market"]["stocks"],after["market"]["stocks"])

    def test_shared_market_stock_exhaustion_is_atomic(self):
        # Nonlocal crystal costs 2 wood for 1 crystal in wind harbor.
        # Twenty-four independent members consume the same actual warehouse.
        for uid in range(500,524):
            self.join(uid)
            self.action(uid,type="trade",give="wood",get="crystal")
        self.join(524)
        before=self.view(524)
        self.assertEqual(before["market"]["stocks"]["crystal"],0)
        self.assertFalse(next(o["available"] for o in before["market"]["offers"]
                              if o["give"]=="wood" and o["get"]=="crystal"))
        with self.assertRaisesRegex(ValueError,"公共市场库存"):
            self.action(524,type="trade",give="wood",get="crystal")
        after=self.view(524)
        self.assertEqual(after["own"],before["own"])
        self.assertEqual(after["revision"],before["revision"])
        self.assertEqual(after["market"],before["market"])

    def test_gather_daily_limit_and_rollover(self):
        self.join(21)
        start=self.view(21)
        t=NOW
        for i in range(GATHER_LIMIT):
            self.action(21,t,type="gather")
            t+=GATHER_COOLDOWN
        after=self.view(21,t)
        self.assertEqual(after["own"]["gathers_left"],0)
        self.assertGreater(after["own"]["inventory"]["grain"],start["own"]["inventory"]["grain"])
        with self.assertRaisesRegex(ValueError,"今日行动次数"):
            self.action(21,t,type="gather")
        tomorrow=NOW+86400
        self.assertEqual(self.view(21,tomorrow)["own"]["gathers_left"],GATHER_LIMIT)
        with self.assertRaises(ValueError):
            self.action(21,tomorrow,type="gather",revision=after["revision"])
        self.action(21,tomorrow,type="gather")
        self.assertEqual(self.view(21,tomorrow)["own"]["gathers_left"],GATHER_LIMIT-1)

    def test_multi_player_occupation_is_shared_and_competitive(self):
        state=self.view(1)
        zone=next(z for z in state["zones"] if z["contest_open"])["id"]
        for uid in range(100,108):
            self.join(uid,"sun" if uid<104 else "moon")
        arrivals={uid:self.go(uid,zone) for uid in range(100,108)}
        t=max(arrivals.values())+1
        with self.assertRaisesRegex(ValueError,"和平港"):
            self.join(9);self.action(9,t,type="contest")
        before=self.view(100,t)["own"]["inventory"]
        # Two to four players depending on weather; contributions aggregate
        # even though their private inventories and cooldowns stay isolated.
        for uid in range(100,104):
            self.action(uid,t,type="contest")
        cl=next(z["claim"] for z in self.view(104,t)["zones"] if z["id"]==zone)
        self.assertEqual(cl["owner"],"sun")
        self.assertGreaterEqual(cl["sun"],12)
        own=self.view(100,t)["own"]
        self.assertEqual(own["inventory"]["crystal"],before["crystal"]-2)
        self.assertEqual(own["inventory"]["grain"],before["grain"]-1)
        self.assertGreater(own["honor"],0)
        self.assertEqual(self.view(104,t)["own"]["inventory"]["grain"],4)
        with self.assertRaisesRegex(ValueError,"冷却"):self.action(100,t,type="contest")
        for uid in range(104,108):
            self.action(uid,t,type="contest")
        self.assertEqual(next(z["claim"]["owner"] for z in self.view(100,t)["zones"] if z["id"]==zone),"sun")
        # One more opposing contribution breaks the margin and transfers flag.
        self.action(104,t+31,type="contest")
        now=t+31
        cl=next(z["claim"] for z in self.view(100,now)["zones"] if z["id"]==zone)
        self.assertEqual(cl["owner"],"moon")
        self.assertEqual(self.view(100,now)["claims"]["moon"],1)
        self.assertEqual(self.view(100,now)["own"]["inventory"],own["inventory"])
        self.conn.close();self.open()
        self.assertEqual(self.view(107,now)["claims"]["moon"],1)
        tomorrow=NOW+86400
        self.assertEqual(self.view(107,tomorrow)["claims"],{"sun":0,"moon":0})
        self.assertGreater(self.view(100,tomorrow)["own"]["honor"],0)
        self.assertEqual(self.view(100,tomorrow)["own"]["faction"],"sun")

    def test_storm_prevents_virtual_contest(self):
        day,zone=next((d,z["id"]) for d in range(21000,21050) for z in landscape(d)[0].values()
                      if z["id"]!="harbor" and z["weather"]=="storm")
        t=day*86400-DAY_OFFSET+3600
        self.join(8,now=t)
        t=self.go(8,zone,t)
        before=self.view(8,t)
        with self.assertRaisesRegex(ValueError,"风暴"):
            self.action(8,t,type="contest")
        self.assertEqual(self.view(8,t)["own"],before["own"])

    def test_admin_controls_dont_rewrite_inflight_voyage(self):
        self.join(77)
        r=next(r for r in self.view(77)["routes"] if r["open"] and "harbor" in (r["a"],r["b"]))
        dest=r["b"] if r["a"]=="harbor" else r["a"]
        self.action(77,type="travel",to=dest)
        deadline=self.view(77)["own"]["arrival"]
        with self.conn:
            self.world.admin("pace_slow",NOW)
            self.world.admin("range_wide",NOW)
        self.assertEqual(self.view(77)["own"]["arrival"],deadline)
        self.assertIn("80 秒",self.world.admin_view(NOW)["text"])
        self.assertIn(["range_wide","航距 66 ✓"],self.world.admin_view(NOW)["actions"])
        with self.assertRaises(ValueError):self.world.admin("reset",NOW)
        new=self.view(77,deadline+1)
        self.assertEqual(new["own"]["zone"],dest)
        back=next(r for r in new["routes"] if {r["a"],r["b"]}=={"harbor",dest})
        self.assertTrue(back["open"])
        self.assertGreater(back["seconds"],r["seconds"])
        self.action(77,deadline+1,type="travel",to="harbor")
        with self.conn:self.world.tick(deadline+1+back["seconds"])
        self.assertEqual(self.view(77,deadline+1+back["seconds"])["own"]["zone"],"harbor")

    @unittest.skipUnless(shutil.which("node"),"Node not installed")
    def test_visual_script_parses(self):
        base=Path(__file__).resolve().parents[1]/"adkiller"/"game_web"
        subprocess.run(["node","--check",str(base/"world_island.js")],check=True)
        self.assertIn(".wi-map",(base/"world_island.css").read_text())


if __name__ == "__main__":
    unittest.main()
