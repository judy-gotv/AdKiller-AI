import copy
import json
import unittest

from adkiller.game_cards import KINDS, new_game, apply, auto, view, _candidates, _beats, _deck


def cards(ranks):
    seen={}
    suits="SHCD"
    result=[]
    for r in ranks:
        idx=seen.get(r,0); seen[r]=idx+1
        result.append(f"{idx//4}:{r}:{'J' if r>=16 else suits[idx%4]}")
    return result


class CardsTest(unittest.TestCase):
    def test_deal_and_privacy(self):
        for kind,n in KINDS.items():
            s=new_game(kind)
            allcards=sum(s["hands"],[])+s["bottom"]
            self.assertEqual(len(allcards),len(set(allcards)))
            self.assertEqual(len(allcards),len(_deck(kind)))
            s=json.loads(json.dumps(s))
            for seat in range(n):
                v=view(s,seat)
                self.assertEqual(set(c["id"] for c in v["hand"]),set(s["hands"][seat]))
                dumped=json.dumps(v)
                for i,h in enumerate(s["hands"]):
                    if i!=seat:
                        self.assertTrue(all(c not in dumped for c in h))
                if s["phase"]=="bid":
                    self.assertTrue(all(c not in dumped for c in s["bottom"]))
            self.assertEqual(len(s["hands"]),n)

    def test_bid(self):
        s=new_game("landlord")
        apply(s,0,{"type":"bid","value":1})
        with self.assertRaises(ValueError): apply(s,1,{"type":"bid","value":1})
        apply(s,1,{"type":"bid","value":2})
        apply(s,2,{"type":"bid","value":0})
        self.assertEqual((s["landlord"],s["turn"],s["phase"]),(1,1,"play"))
        self.assertEqual(len(s["hands"][1]),20)

    def test_redeal(self):
        s=new_game("landlord")
        for _ in range(3): apply(s,s["turn"],{"type":"bid","value":0})
        self.assertEqual(s["phase"],"bid")
        self.assertEqual(s["round"],2)

    def test_landlord_patterns(self):
        for ranks, name in [([3],"single"),([4,4],"pair"),([5]*3,"triple"),([5]*3+[7],"triple_single"),
                            ([3]*3+[5]*2,"full_house"),([3,4,5,6,7],"straight"),
                            ([3,3,4,4,5,5],"pairs"),([3]*3+[4]*3+[7,8],"air_single"),
                            ([3]*3+[4]*3+[7]*2+[8]*2,"air_pair"),([5]*4,"bomb"),
                            ([16,17],"rocket"),([5]*4+[7]*2,"four_wings")]:
            with self.subTest(name=name):
                self.assertIn(name,[p[0] for p in _candidates(cards(ranks),"landlord",2)])
        self.assertEqual([], _candidates(cards([10,11,12,13,14,2]),"landlord",2))
        self.assertTrue(_beats(["bomb",4,3,1],["single",1,18,1],"landlord"))
        self.assertFalse(_beats(["pair",2,14,1],["single",1,3,1],"landlord"))

    def test_guandan_patterns(self):
        kind="guandan"
        # Two physical heart-level wilds and a natural pair can make a bomb.
        p=_candidates(["0:2:H","1:2:H","0:9:S","0:9:C"],kind,2)
        self.assertIn(["bomb",4,9,1],p)
        p=_candidates([f"0:{r}:S" for r in [3,4,5,6,7]],kind,2)
        self.assertEqual([["flush",5,7,5]],p)
        p=_candidates(["0:16:J","1:16:J","0:17:J","1:17:J"],kind,2)
        self.assertIn(["rocket",4,0,1],p)
        self.assertTrue(_beats(["flush",5,4,5],["bomb",5,16,1],kind))
        self.assertTrue(_beats(["bomb",6,3,1],["flush",5,14,5],kind))
        self.assertTrue(_beats(["rocket",4,0,1],["bomb",10,16,1],kind))
        self.assertIn(["straight",5,5,5],_candidates(["0:14:S","0:2:C","0:3:S","0:4:C","0:5:S"],kind,2))

    def test_illegal_no_change(self):
        s=new_game("paodekuai")
        seat=s["turn"]; hand=s["hands"][seat]
        before=copy.deepcopy(s)
        for player,a in [((seat+1)%3,{"type":"play","cards":[hand[0]]}),
                         (seat,{"type":"play","cards":["0:99:S"]}),
                         (seat,{"type":"play","cards":["0:3:S","0:3:S"]}),
                         (seat,{"type":"play","cards":[next(c for c in hand if c!="0:3:S")]}),
                         (seat,{"type":"pass"})]:
            with self.assertRaises(ValueError): apply(s,player,a)
            self.assertEqual(before,s)

    def test_trick_reset(self):
        s=new_game("paodekuai"); a=s["turn"]
        apply(s,a,{"type":"play","cards":["0:3:S"]})
        apply(s,s["turn"],{"type":"pass"}); apply(s,s["turn"],{"type":"pass"})
        self.assertEqual(s["turn"],a); self.assertIsNone(s["pattern"])

    def test_team_round(self):
        s=new_game("guandan")
        s.update(hands=[["0:3:S"],["0:4:S"],["0:5:S"],["0:6:S"]],turn=0)
        # First clears, then two players clear while beating the last play.
        for _ in range(3):
            p=s["turn"]; apply(s,p,{"type":"play","cards":s["hands"][p][:]})
        self.assertEqual(s["phase"],"next_round")
        self.assertEqual(s["result"]["order"],[0,1,2,3])
        self.assertEqual(s["result"]["promotion"],2)
        self.assertEqual(s["levels"],[4,2])
        apply(s,s["turn"],{"type":"continue"})
        self.assertEqual(s["level"],4)

    def test_auto_finishes_all_variants(self):
        for kind in KINDS:
            s=new_game(kind)
            for _ in range(15000):
                if s["finished"]: break
                s=json.loads(json.dumps(auto(s)))
            self.assertTrue(s["finished"],kind)
            self.assertIsNone(s["turn"])
            self.assertEqual(s["phase"],"finished")
            self.assertIn("winners",s["result"])


if __name__=="__main__":
    unittest.main()
