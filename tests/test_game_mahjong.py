import copy
import json
import unittest

from adkiller import game_mahjong as m


def tiles(kinds):
    counts = {}
    result = []
    for k in kinds:
        i = counts.get(k, 0)
        result.append(k * 4 + i)
        counts[k] = i + 1
    return result


def ready_state(kind="sichuan"):
    s = m.new_game(kind)
    while s["phase"] == "dingque":
        m.apply(s, s["turn"], {"type": "dingque", "suit": 2})
    return s


class MahjongTests(unittest.TestCase):
    def test_standard_seven_pairs_and_orphans(self):
        self.assertTrue(m.winning(tiles([0, 1, 2, 3, 4, 5, 9, 9, 9, 10, 10, 10, 11, 11])))
        self.assertFalse(m.winning(tiles([0, 1, 2, 3, 4, 5, 9, 9, 9, 10, 10, 10, 11, 17])))
        self.assertTrue(m.winning(tiles([0,0,2,2,4,4,6,6,9,9,10,10,11,11])))
        orphans = tiles([0, 0, 8, 9, 17, 18, 26, *range(27,34)])
        self.assertTrue(m.winning(orphans, guangdong=True))
        self.assertFalse(m.winning(orphans))
        self.assertTrue(m.winning(tiles([0,1,2,4,4]), 3))
        self.assertFalse(m.winning(tiles([8,9,10,4,4]), 3))

    def test_deal_and_private_views(self):
        for kind, size in [("sichuan", 108), ("guangdong", 136)]:
            s = m.new_game(kind)
            all_tiles = s["wall"] + [t for p in s["players"] for t in p["hand"]]
            self.assertEqual(sorted(all_tiles), list(range(size)))
            for i in range(4):
                v = m.view(s, i)
                self.assertEqual({int(t["id"]) for t in v["hand"]}, set(s["players"][i]["hand"]))
                self.assertNotIn("wall", v)
                self.assertNotIn("hand", v["players"][(i+1)%4])
                self.assertEqual(v["actions"] == [], i != s["turn"])
            self.assertEqual(json.loads(json.dumps(s)), s)

    def test_dingque_enforced_and_private_until_all_choose(self):
        s = m.new_game("sichuan")
        m.apply(s, 0, {"type": "dingque", "suit": 2})
        self.assertIsNone(m.view(s, 1)["players"][0]["missing"])
        for i in range(1, 4):
            m.apply(s, i, {"type": "dingque", "suit": 2})
        s["players"][0]["hand"] = [0, 72] + list(range(4,16))
        before = copy.deepcopy(s)
        with self.assertRaises(ValueError):
            m.apply(s, 0, {"type": "discard", "cards": ["0"]})
        with self.assertRaises(ValueError):
            m.apply(s, 1, {"type": "discard", "cards": ["72"]})
        with self.assertRaises(ValueError):
            m.apply(s, 0, {"type": "hu", "bogus": 1})
        self.assertEqual(before, s)
        m.apply(s, 0, {"type": "discard", "cards": ["72"]})
        self.assertNotIn(72, s["players"][0]["hand"])

    def test_claim_priority_and_exact_card_removal(self):
        s = ready_state("guangdong")
        # 2-wan can be eaten by next seat; 2-wan triplet claimed by seat 2 wins priority.
        s["players"][0]["hand"] = [4]
        s["players"][1]["hand"] = [0, 8]
        s["players"][2]["hand"] = [5,6,28]
        s["players"][3]["hand"] = [30]
        m.apply(s, 0, {"type":"discard", "cards":["4"]})
        self.assertEqual(s["turn"], 1)
        m.apply(s, 1, {"type":"chi","start":0})
        self.assertEqual(s["turn"], 2)
        m.apply(s, 2, {"type":"pong"})
        self.assertEqual(s["turn"], 2)
        self.assertEqual(s["players"][2]["melds"][0]["tiles"], [5,6,4])
        self.assertEqual(s["players"][0]["discards"], [])
        self.assertFalse(s["drawn"])

    def test_sichuan_multiwinner_discard_and_resume(self):
        s = ready_state()
        s["players"][0]["hand"] = [44]
        near_win = [0,1,2,3,4,5,9,9,9,10,10,10,11]
        s["players"][1]["hand"] = tiles(near_win)
        s["players"][2]["hand"] = tiles(near_win)
        s["players"][3]["hand"] = [70]
        m.apply(s, 0, {"type":"discard","cards":["44"]})
        m.apply(s, 1, {"type":"hu"})
        m.apply(s, 2, {"type":"hu"})
        self.assertEqual(s["winners"], [1,2])
        self.assertFalse(s["finished"])
        self.assertEqual(s["turn"], 3)
        self.assertEqual([p["score"] for p in s["players"]], [-2,1,1,0])

    def test_third_win_finishes_sichuan_and_gd_first_finishes(self):
        for variant in ("sichuan", "guangdong"):
            s = ready_state(variant)
            s["players"][0]["hand"] = tiles([0,1,2,3,4,5,9,9,9,10,10,10,11,11])
            if variant == "sichuan":
                for i in (1,2):
                    s["players"][i]["won"] = True
                s["winners"] = [1,2]
            m.apply(s, 0, {"type":"hu"})
            self.assertTrue(s["finished"])
            self.assertIsNone(s["turn"])
            self.assertEqual(sum(s["result"]["scores"]), 0)
            with self.assertRaises(ValueError):
                m.apply(s, 0, {"type":"hu"})

    def test_concealed_kong_private_and_supplement(self):
        s = ready_state("guangdong")
        s["players"][0]["hand"] = list(range(4)) + tiles([1,2,3,4,5,6,7,8,9,10])
        wall_len = len(s["wall"])
        m.apply(s,0,{"type":"concealed_kong","kind":0})
        self.assertEqual(len(s["wall"]), wall_len-1)
        self.assertEqual(s["players"][0]["melds"][0]["tiles"], list(range(4)))
        self.assertEqual(len(s["players"][0]["hand"]),11)
        self.assertTrue(all(t["label"]=="🀫" for t in m.view(s,1)["players"][0]["melds"][0]["tiles"]))
        self.assertTrue(all(t["label"]=="一万" for t in m.view(s,0)["players"][0]["melds"][0]["tiles"]))

    def test_rob_added_kong(self):
        s = ready_state("guangdong")
        s["players"][0]["melds"] = [{"type":"pong","tiles":[44,45,46],"source":3}]
        s["players"][0]["hand"] = [47]
        s["players"][1]["hand"] = tiles([0,1,2,3,4,5,9,9,9,10,10,10,11])
        s["players"][2]["hand"] = []
        s["players"][3]["hand"] = []
        m.apply(s,0,{"type":"added_kong","meld":0})
        self.assertEqual(s["turn"],1)
        m.apply(s,1,{"type":"hu"})
        self.assertEqual(s["players"][0]["melds"][0]["type"],"pong")
        self.assertNotIn(47,s["players"][0]["hand"])
        self.assertEqual(s["result"]["winners"],[1])

    def test_gd_rule_validation(self):
        for bad in ([], {"unknown": True}, {"seven_pairs": 1}, {"orphans": "false"},
                    {"discard_hu": None}, {"self_draw_points": True}, {"discard_points": 0},
                    {"self_draw_points": 5}, {"discard_points": 2.0}):
            with self.assertRaises(ValueError):
                m.validate_gd_rules(bad)
        with self.assertRaises(ValueError):
            m.new_game("sichuan", {})
        defaults = m.validate_gd_rules({})
        defaults["seven_pairs"] = False
        self.assertTrue(m.DEFAULT_GD_RULES["seven_pairs"])

    def test_gd_special_hands_rule_changes_real_actions(self):
        hands = [
            (tiles([0,0,2,2,4,4,6,6,9,9,11,11,13,13]), "seven_pairs"),
            (tiles([0,0,8,9,17,18,26,*range(27,34)]), "orphans"),
        ]
        for h, option in hands:
            for allowed in (True, False):
                s = m.new_game("guangdong", {option: allowed})
                s["players"][0]["hand"] = h
                self.assertEqual(any(a["action"]["type"] == "hu" for a in m.view(s,0)["actions"]), allowed)
                if allowed:
                    m.apply(s,0,{"type":"hu"})
                    self.assertTrue(s["finished"])
                else:
                    with self.assertRaises(ValueError):
                        m.apply(s,0,{"type":"hu"})

    def test_gd_discard_hu_toggle_and_custom_points(self):
        for allowed in (True, False):
            s = m.new_game("guangdong", {"discard_hu": allowed, "discard_points": 4})
            s["players"][0]["hand"] = [47]
            s["players"][1]["hand"] = tiles([0,1,2,3,4,5,9,9,9,10,10,10,11])
            for i in (2,3):
                s["players"][i]["hand"] = []
            m.apply(s,0,{"type":"discard","cards":["47"]})
            if allowed:
                m.apply(s,1,{"type":"hu"})
                self.assertEqual(s["result"]["scores"],[-4,4,0,0])
            else:
                self.assertFalse(any(a["action"]["type"] == "hu" for a in m.view(s,1)["actions"]))
                if s["phase"] == "claims":
                    m.apply(s,1,{"type":"pass"})
                self.assertEqual(s["phase"],"discard")
                self.assertEqual(s["turn"],1)
                # Draw a controlled self-win; discard restriction is not a self-draw restriction.
                s["players"][1]["hand"] = tiles([0,1,2,3,4,5,9,9,9,10,10,10,11,11])
                m.apply(s,1,{"type":"hu"})
                self.assertEqual(s["result"]["scores"],[-2,6,-2,-2])
        s = m.new_game("guangdong", {"self_draw_points": 3})
        s["players"][0]["hand"] = tiles([0,1,2,3,4,5,9,9,9,10,10,10,11,11])
        m.apply(s,0,{"type":"hu"})
        self.assertEqual(s["result"]["scores"],[9,-3,-3,-3])

    def test_no_rob_hu_when_discard_hu_disabled(self):
        s = m.new_game("guangdong", {"discard_hu": False})
        s["players"][0]["melds"] = [{"type":"pong","tiles":[44,45,46],"source":3}]
        s["players"][0]["hand"] = [47]
        s["players"][1]["hand"] = tiles([0,1,2,3,4,5,9,9,9,10,10,10,11])
        s["players"][2]["hand"] = []
        s["players"][3]["hand"] = []
        before = len(s["wall"])
        m.apply(s,0,{"type":"added_kong","meld":0})
        self.assertEqual(s["phase"],"discard")
        self.assertEqual(s["players"][0]["melds"][0]["type"],"kong")
        self.assertEqual(len(s["wall"]),before-1)

    def test_auto_full_games_wall_and_invariants(self):
        for variant in m.KINDS:
            for _ in range(12):
                s = m.new_game(variant)
                for _ in range(500):
                    if s["finished"]:
                        break
                    m.auto(s)
                    self.assertEqual(sum(p["score"] for p in s["players"]),0)
                    for i in range(4):
                        json.dumps(m.view(s,i))
                self.assertTrue(s["finished"])
                self.assertIsNotNone(s["result"])
                self.assertEqual(len(set(s["winners"])),len(s["winners"]))

if __name__ == "__main__":
    unittest.main()
