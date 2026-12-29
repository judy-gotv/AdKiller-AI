import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from adkiller.world_planet import PlanetWorld, DAY, SECTORS


NOW = float(20_000 * DAY + 3600)


class PlanetWorldTest(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row
        self.world = PlanetWorld(self.conn)
        self.conn.commit()

    def tearDown(self):
        self.conn.close()

    def call_admin(self, key, now=NOW):
        with self.conn:
            return self.world.admin(key, now)

    def start(self, now=NOW):
        self.call_admin("d7", now)
        self.call_admin("g24", now)
        return self.call_admin("start", now)

    def view(self, uid=1, now=NOW):
        with self.conn:
            return self.world.view(uid, now)

    def payload(self, uid, op, sector=0, now=NOW, **extra):
        s = self.view(uid, now)
        return dict(op=op, season=s["season"]["id"], revision=s["self"]["revision"],
                    day=s["self"]["day"], sector=sector, **extra)

    def act(self, uid, op, sector=0, now=NOW, **extra):
        data = self.payload(uid, op, sector, now, **extra)
        with self.conn:
            return self.world.action(uid, data, now)

    def repeat(self, uid, payload, now=NOW):
        with self.conn:
            return self.world.action(uid, payload, now)

    def fund(self, uid, sector=0, now=NOW):
        for _ in range(3):
            self.act(uid, "explore", sector, now)

    def complete_sector(self, sector, stage, uid_start=1, now=NOW):
        for uid in range(uid_start, uid_start+4):
            self.fund(uid, sector, now)
            for _ in range(2):
                self.act(uid, "contribute", sector, now, stage=stage, amount=3)

    def test_waiting_and_meaningful_admin_presets(self):
        initial = self.view()
        self.assertEqual(initial["season"]["status"], "waiting")
        self.assertFalse(initial["can_play"])
        self.assertEqual(len(initial["regions"]), 12)
        self.assertTrue(all(r["goal"] == 0 for r in initial["regions"]))
        self.assertIn(["start", "开启下一赛季（保留星球）"], self.world.admin_view(NOW)["actions"])
        with self.assertRaises(ValueError):
            self.repeat(1, dict(op="explore", sector=0, revision=0, season=1, day=int(NOW//DAY)))
        self.start()
        s = self.view()["season"]
        self.assertEqual(s["goal"], 24)
        self.assertEqual(s["closes_at"]-s["opened_at"], 7*DAY)
        with self.assertRaisesRegex(ValueError, "仍在进行"):
            self.call_admin("start")
        with self.assertRaises(ValueError):
            self.call_admin("g999")
        self.call_admin("g120")
        self.call_admin("d90")
        self.assertEqual(self.view()["season"]["duration_days"], 7)
        self.assertEqual(self.view()["regions"][0]["goal"], 24)

    def test_actual_resource_and_contribution_shared_private(self):
        self.start()
        p1 = 888888888888
        p2 = 777777777777
        self.fund(p1, 5)
        self.assertEqual(self.view(p1)["self"]["balance"], 6)
        self.assertEqual(self.view(p2)["self"]["balance"], 0)
        self.act(p1, "contribute", 5, stage=0, amount=3)
        self.act(p2, "explore", 5)
        self.act(p2, "contribute", 5, stage=0, amount=2)
        a, b = self.view(p1), self.view(p2)
        self.assertEqual(a["regions"], b["regions"])
        self.assertEqual(a["totals"], b["totals"])
        self.assertEqual(a["regions"][5]["progress"], 5)
        self.assertEqual(a["regions"][5]["explorations"], 4)
        self.assertEqual(a["self"]["balance"], 3)
        self.assertEqual(b["self"]["balance"], 0)
        self.assertEqual(a["season"]["participants"], 2)
        self.assertEqual(a["season"]["explorations"], 4)
        self.assertEqual(a["season"]["contributions"], 5)
        for uid in (p1,p2):
            self.assertNotIn(str(uid), json.dumps(a, ensure_ascii=False))
            self.assertNotIn(str(uid), json.dumps(b, ensure_ascii=False))

    def test_replayed_stale_or_forged_inputs_not_mutating(self):
        self.start()
        valid = self.payload(1, "explore", 0)
        self.repeat(1, valid)
        before = self.view()
        for bad in (valid, {**valid, "revision": 100}, {**valid, "revision": 1, "season": 2},
                    {**valid, "revision": 1, "day": 555}, {**valid, "revision": 1, "sector": -1},
                    {**valid, "revision": 1, "sector": True}, {**valid, "revision": 1, "balance": 999999},
                    {**valid, "revision": 1, "uid": 2}):
            with self.assertRaises(ValueError):
                self.repeat(1, bad)
        for amount in (0, -2, True, 2.5, 4, 999999):
            with self.assertRaises(ValueError):
                self.act(1, "contribute", 0, stage=0, amount=amount)
        with self.assertRaises(ValueError):
            self.act(1, "contribute", 0, stage=0, amount=3)
        with self.assertRaises(ValueError):
            self.act(1, "contribute", 0, stage=1, amount=1)
        self.assertEqual(before, self.view())

    def test_daily_limits_and_storage_cap(self):
        self.start()
        self.fund(1)
        with self.assertRaisesRegex(ValueError, "探索次数"):
            self.act(1, "explore")
        self.act(1, "contribute", stage=0, amount=3)
        self.act(1, "contribute", stage=0, amount=3)
        tomorrow = NOW + DAY
        self.fund(1, now=tomorrow)
        self.act(1, "contribute", now=tomorrow, stage=0, amount=3)
        self.act(1, "contribute", now=tomorrow, stage=0, amount=3)
        self.assertEqual(self.view(1, tomorrow)["self"]["donations_left"], 0)
        # Separate player can stockpile at most 18 across three days (6/day).
        for day in range(3):
            self.fund(2, now=NOW + day*DAY)
        self.assertEqual(self.view(2, NOW+3*DAY)["self"]["balance"], 18)
        with self.assertRaisesRegex(ValueError, "仓已满"):
            self.act(2, "explore", now=NOW+3*DAY)
        # Cap contribution even with stockpiled supplies.
        self.act(2, "contribute", now=NOW+3*DAY, stage=0, amount=3)
        self.act(2, "contribute", now=NOW+3*DAY, stage=0, amount=3)
        with self.assertRaisesRegex(ValueError, "贡献上限"):
            self.act(2, "contribute", now=NOW+3*DAY, stage=0, amount=1)
        # Rolling server clock backwards cannot mint a new quota.
        with self.assertRaises(ValueError):
            self.act(2, "explore", now=NOW+2*DAY)

    def test_real_global_phases_and_maintenance(self):
        self.start()
        self.complete_sector(0, 0, 1)
        s = self.view(100)
        self.assertEqual(s["regions"][0]["stage"], 1)
        self.assertEqual(s["totals"]["atmosphere"], 1)
        self.assertFalse(s["regions"][0]["available"])
        self.fund(100)
        with self.assertRaisesRegex(ValueError, "等待全服"):
            self.act(100, "contribute", stage=1, amount=1)
        for sector in range(1, len(SECTORS)):
            self.complete_sector(sector, 0, 1000+sector*4)
        self.assertEqual(self.view()["totals"]["global_stage"], 1)
        for stage in (1, 2):
            for sector in range(len(SECTORS)):
                self.complete_sector(sector, stage, 1000+stage*100+sector*4)
            self.assertEqual(self.view()["totals"]["global_stage"], stage+1)
        view = self.view(100)
        self.assertEqual(view["totals"]["completed_projects"], 36)
        self.assertEqual(view["totals"]["forest"], 12)
        self.act(100, "contribute", stage=3, amount=3)
        self.assertEqual(self.view(100)["regions"][0]["maintenance"], 3)
        self.assertEqual(self.view(100)["season"]["advances"], 36)
        self.assertEqual(self.view(100)["season"]["maintenance"], 3)

    def test_stale_phase_conflict_between_players(self):
        self.start()
        for i in range(1,4):
            self.fund(i)
            self.act(i, "contribute", stage=0, amount=3)
            self.act(i, "contribute", stage=0, amount=3)
        self.fund(4)
        self.fund(5)
        stale = self.payload(5, "contribute", stage=0, amount=3)
        self.act(4, "contribute", stage=0, amount=3)
        self.act(4, "contribute", stage=0, amount=3)
        with self.assertRaisesRegex(ValueError, "阶段已经变化"):
            self.repeat(5, stale)
        self.assertEqual(self.view(5)["self"]["balance"], 6)

    def test_season_archives_restart_and_continuity(self):
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "planet.sqlite"
            conn = sqlite3.connect(db)
            conn.row_factory=sqlite3.Row
            w = PlanetWorld(conn)
            with conn:
                w.admin("d7", NOW)
                w.admin("g24", NOW)
                w.admin("start", NOW)
                v = w.view(5, NOW)
                p=dict(season=1, day=v["self"]["day"], sector=0,
                       revision=0, op="explore")
                w.action(5, p, NOW)
                w.action(5, {**p, "op":"contribute", "revision":1, "stage":0, "amount":1}, NOW)
            conn.close()

            conn = sqlite3.connect(db)
            conn.row_factory=sqlite3.Row
            w = PlanetWorld(conn)
            with conn:
                seen=w.view(5, NOW+DAY)
                self.assertEqual(seen["regions"][0]["progress"], 1)
                self.assertEqual(seen["self"]["balance"],1)
                self.assertEqual(seen["self"]["lifetime_contribution"],1)
                self.assertTrue(seen["can_play"])
                w.admin("g120", NOW+DAY)
                w.admin("d90", NOW+DAY)
            end = NOW+7*DAY
            with conn:
                done=w.view(5, end)  # exact deadline closes and archives
            self.assertFalse(done["can_play"])
            self.assertEqual(done["season"]["closed_at"],end)
            self.assertEqual(len(done["history"]),1)
            self.assertEqual(done["history"][0]["contributions"],1)
            with self.assertRaises(ValueError):
                with conn:
                    w.action(5,{**p,"revision":2},end)
            with conn:
                w.admin("start", end)
                nxt=w.view(5,end)
            self.assertEqual(nxt["season"]["id"],2)
            self.assertEqual(nxt["season"]["goal"],120)
            self.assertEqual(nxt["season"]["duration_days"],90)
            self.assertEqual(nxt["regions"][0]["progress"],1)
            self.assertEqual(nxt["regions"][0]["goal"],24)
            self.assertEqual(nxt["self"]["balance"],1)
            self.assertEqual(nxt["self"]["season_contribution"],0)
            self.assertEqual(nxt["self"]["lifetime_contribution"],1)
            self.assertEqual(nxt["self"]["revision"],2)
            with self.assertRaises(ValueError):
                with conn:
                    w.action(5,{**p,"revision":2},end)
            self.assertEqual(nxt,w.view(5,end))
            conn.close()


if __name__ == "__main__":
    unittest.main()
