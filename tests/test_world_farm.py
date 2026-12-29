"""Persistent cooperative economy, server-side rules, and restart/authorization fences."""

from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from adkiller.world_farm import (
    CROPS, DAILY_SEEDS, INVENTORY_CAP, PANTRY_CAP, SEED_CAP, FarmWorld,
)


class FarmWorldTests(unittest.TestCase):
    NOW = 1_800_000_000.0

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "farm.db"
        self.open()
        self.time = self.NOW

    def open(self):
        self.conn = sqlite3.connect(self.path)
        self.conn.row_factory = sqlite3.Row
        self.world = FarmWorld(self.conn)

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def view(self, uid=1, now=None):
        return self.world.view(uid, self.time if now is None else now)

    def do(self, uid, op, *, revision=None, now=None, **kwargs):
        now = self.time if now is None else now
        revision = self.view(uid, now)["revision"] if revision is None else revision
        with self.conn:
            return self.world.action(uid, {"type": op, "revision": revision, **kwargs}, now)

    def rejected(self, uid, op, *, err=".", revision=None, now=None, **kwargs):
        before = tuple(self.conn.iterdump())
        with self.assertRaisesRegex(ValueError, err):
            self.do(uid, op, revision=revision, now=now, **kwargs)
        self.assertEqual(before, tuple(self.conn.iterdump()))

    def teams(self):
        self.do(1, "join", role="farm")
        self.do(2, "join", role="restaurant")

    def shipped_salad(self):
        self.teams()
        self.do(1, "plant", slot=0, crop="carrot")
        self.do(1, "plant", slot=1, crop="tomato")
        self.time += 120
        self.do(1, "harvest", slot=0)
        self.do(1, "harvest", slot=1)
        self.do(1, "deliver", crop="carrot", amount=2)
        self.do(1, "deliver", crop="tomato", amount=1)

    def test_complete_loop_and_shared_state_across_teams(self):
        self.teams()
        initial = self.view()
        self.assertEqual(initial["own"]["personal_seeds"], DAILY_SEEDS)
        self.assertEqual(initial["shared"]["teams"], {"farm": 1, "restaurant": 1})
        self.do(1, "plant", slot=0, crop="carrot")
        self.do(1, "plant", slot=1, crop="tomato")
        self.rejected(1, "harvest", slot=0, err="尚未成熟")
        self.rejected(2, "cook", slot=0, recipe="salad", err="食材不足")
        self.time += 90
        self.world.tick(self.time)
        self.assertTrue(self.view()["own"]["plots"][0]["ready"])
        self.do(1, "harvest", slot=0)
        self.do(1, "harvest", slot=1)
        self.assertEqual(self.view()["own"]["stock"], {"carrot": 3, "tomato": 4, "wheat": 0})
        self.do(1, "deliver", crop="carrot", amount=2)
        self.do(1, "deliver", crop="tomato", amount=1)
        self.assertEqual(self.view()["own"]["stock"], {"carrot": 1, "tomato": 3, "wheat": 0})
        self.assertEqual(self.view(2)["shared"]["pantry"], {"carrot": 2, "tomato": 1, "wheat": 0})
        self.do(2, "cook", slot=0, recipe="salad")
        self.assertEqual(self.view(1)["shared"]["pantry"], {"carrot": 0, "tomato": 0, "wheat": 0})
        self.rejected(2, "serve", slot=0, err="尚未完成")
        self.time += 25
        self.assertTrue(self.view(2)["own"]["kitchen"][0]["ready"])
        self.do(2, "serve", slot=0)
        self.assertEqual(self.view()["shared"]["seeds"], initial["shared"]["seeds"] + 2)
        self.assertEqual(self.view(2)["own"]["served"], 1)
        self.assertEqual(self.view()["shared"]["today_served"], 1)
        self.assertEqual(self.view()["shared"]["today_delivered"], 3)
        self.assertEqual(self.view()["shared"]["served"], 1)
        # Spend remaining personal seeds, then real returned/shared seeds.
        for slot in range(5):
            self.do(1, "plant", slot=slot, crop="wheat")
        self.assertEqual(self.view()["own"]["personal_seeds"], 0)
        self.assertEqual(self.view()["shared"]["seeds"], initial["shared"]["seeds"] + 1)
        # Views intended for public world rendering never reveal other players' IDs.
        self.assertNotIn("uid", json.dumps(self.view(2), ensure_ascii=False))
        self.assertEqual(self.view(2)["own"]["plots"], [])
        self.assertEqual(self.view(1)["own"]["kitchen"], [])

    def test_revision_fence_prevents_harvest_delivery_and_serving_replay(self):
        self.shipped_salad()
        rev = self.view(1)["revision"]
        self.do(1, "deliver", crop="carrot", amount=1, revision=rev)
        self.rejected(1, "deliver", crop="carrot", amount=1, revision=rev, err="过期")
        self.do(2, "cook", slot=0, recipe="salad")
        old_rev = self.view(2)["revision"]
        self.time += 25
        self.do(2, "serve", slot=0, revision=old_rev)
        self.rejected(2, "serve", slot=0, revision=old_rev, err="过期")
        self.assertEqual(self.view(2)["shared"]["served"], 1)

    def test_invalid_operations_leave_database_unchanged(self):
        self.rejected(1, "plant", slot=0, crop="carrot", err="选择队伍")
        self.rejected(1, "join", role="admin", err="无效队伍")
        self.rejected(1, "join", role="farm", revision=True, err="无效操作版本")
        self.teams()
        self.rejected(1, "join", role="restaurant", err="已经加入")
        self.rejected(2, "plant", slot=0, crop="carrot", err="另一支队伍")
        self.rejected(1, "serve", slot=0, err="另一支队伍")
        self.rejected(1, "plant", slot=-1, crop="carrot", err="无效农田")
        self.rejected(1, "plant", slot=False, crop="carrot", err="无效农田")
        self.rejected(1, "plant", slot=0, crop="carrot", ready=0, err="参数")
        self.rejected(1, "plant", slot=0, crop=["carrot"], err="无效作物")
        self.rejected(1, "deliver", crop="carrot", amount=-1, err="无效配送")
        self.rejected(1, "deliver", crop="carrot", amount=11, err="无效配送")
        self.rejected(1, "deliver", crop="carrot", amount=1, err="货物不足")
        self.do(1, "plant", slot=0, crop="carrot")
        self.rejected(1, "plant", slot=0, crop="tomato", err="已有作物")
        self.do(3, "join", role="farm")
        self.time += 60
        self.rejected(3, "harvest", slot=0, err="没有作物")
        self.do(1, "harvest", slot=0)
        self.rejected(1, "harvest", slot=0, err="没有作物")

    def test_two_chefs_cannot_double_spend_same_pantry(self):
        self.shipped_salad()
        self.do(3, "join", role="restaurant")
        self.do(2, "cook", slot=0, recipe="salad")
        self.rejected(3, "cook", slot=0, recipe="salad", err="食材不足")
        self.rejected(3, "serve", slot=0, err="没有菜品")
        self.assertEqual(self.view(3)["shared"]["pantry"], dict.fromkeys(CROPS, 0))

    def test_restart_preserves_role_inventory_maturation_and_recipe(self):
        self.shipped_salad()
        self.do(1, "plant", slot=3, crop="wheat")
        self.do(2, "cook", slot=1, recipe="salad")
        data1, data2 = self.view(1), self.view(2)
        self.conn.close()
        self.open()
        self.assertEqual(self.view(1), data1)
        self.assertEqual(self.view(2), data2)
        self.time += 121
        self.do(1, "harvest", slot=3)
        self.do(2, "serve", slot=1)
        self.assertEqual(self.view(1)["own"]["stock"]["wheat"], 5)
        self.assertEqual(self.view(2)["shared"]["served"], 1)

    def test_speed_change_keeps_ongoing_tasks_and_admin_limit_is_real(self):
        self.teams()
        self.do(1, "plant", slot=0, crop="carrot")
        with self.conn:
            self.world.admin("pace_fast", self.time)
            self.world.admin("limit_24", self.time)
        self.assertEqual(self.view()["crops"]["carrot"]["seconds"], 30)
        self.assertEqual(self.view()["own"]["plots"][0]["remaining"], 60)
        self.do(1, "plant", slot=1, crop="carrot")
        self.assertEqual(self.view()["own"]["plots"][1]["remaining"], 30)
        self.time += 30
        self.rejected(1, "harvest", slot=0)
        self.do(1, "harvest", slot=1)
        panel = self.world.admin_view(self.time)
        self.assertIn("每日 24", panel["text"])
        self.assertIn(["pace_fast", "✅ 生产速度：快速"], panel["actions"])
        with self.assertRaises(ValueError), self.conn:
            self.world.admin("reset_everything", self.time)

    def test_daily_budget_and_seed_reset_at_utc_boundary(self):
        # Eight complete single-crop cycles, using 24 real actions.
        self.time = float((int(self.NOW)//86400)*86400 + 1000)
        self.do(1, "join", role="farm")
        with self.conn:
            self.world.admin("limit_24", self.time)
        for _ in range(8):
            self.do(1, "plant", slot=0, crop="carrot")
            self.time += 60
            self.do(1, "harvest", slot=0)
            self.do(1, "deliver", crop="carrot", amount=3)
        self.assertEqual(self.view()["own"]["used"], 24)
        self.assertEqual(self.view()["own"]["personal_seeds"], 0)
        self.rejected(1, "plant", slot=0, crop="carrot", err="次数")
        self.rejected(1, "plant", slot=0, crop="carrot", now=self.time-86400, err="次数")
        self.time = float((int(self.time)//86400 + 1)*86400)
        self.assertEqual(self.view()["own"]["used"], 0)
        self.assertEqual(self.view()["own"]["personal_seeds"], DAILY_SEEDS)
        self.assertEqual(self.view()["shared"]["today_delivered"], 0)
        self.assertEqual(self.view()["shared"]["pantry"]["carrot"], 24)
        self.do(1, "plant", slot=0, crop="wheat")
        self.assertEqual(self.view()["own"]["used"], 1)

    def test_storage_caps_prevent_overflow_and_preserve_ready_work(self):
        self.shipped_salad()
        self.do(1, "plant", slot=0, crop="carrot")
        self.time += 60
        with self.conn:
            # Boundary fixtures simulate full warehouses after many real players.
            self.conn.execute("UPDATE wf_player SET carrot=? WHERE uid=1", (INVENTORY_CAP,))
            self.conn.execute("UPDATE wf_world SET carrot=?,seeds=? WHERE id=1",
                              (PANTRY_CAP, SEED_CAP))
        self.rejected(1, "harvest", slot=0, err="空间不足")
        self.assertTrue(self.view()["own"]["plots"][0]["ready"])
        self.rejected(1, "deliver", crop="carrot", amount=1, err="空间不足")
        self.do(2, "cook", slot=0, recipe="salad")
        self.time += 25
        self.do(2, "serve", slot=0)
        self.assertEqual(self.view()["shared"]["seeds"], SEED_CAP)
        self.assertEqual(self.view()["shared"]["pantry"]["carrot"], PANTRY_CAP - 2)
        self.do(1, "deliver", crop="carrot", amount=2)
        self.rejected(1, "harvest", slot=0, err="空间不足")


if __name__ == "__main__":
    unittest.main()
