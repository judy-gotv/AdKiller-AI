import copy
import json
import unittest

from adkiller import game_tractor as game


def pair(face):
    return [face+"-0",face+"-1"]


class TractorTests(unittest.TestCase):
    def test_deal_bidding_and_private_views(self):
        s=game.new_game("tractor")
        deck=[c for hand in s["hands"] for c in hand]+s["kitty"]
        self.assertEqual(len(set(deck)),108)
        self.assertEqual([len(h) for h in s["hands"]],[25]*4)
        own=game.view(s,0)
        self.assertEqual({c["id"] for c in own["hand"]},set(s["hands"][0]))
        text=json.dumps(own)
        for card in s["hands"][1]+s["kitty"]:
            self.assertNotIn('"'+card+'"',text)
        before=copy.deepcopy(s)
        with self.assertRaises(ValueError):
            game.apply(s,1,{"type":"pass"})
        self.assertEqual(before,s)
        for seat in range(4):
            game.apply(s,seat,{"type":"pass"})
        self.assertEqual(s["trump"],"NT")
        self.assertEqual(s["turn"],0)
        self.assertEqual(len(s["hands"][0]),33)
        cards=s["hands"][0][:8]
        before=copy.deepcopy(s)
        with self.assertRaises(ValueError):
            game.apply(s,0,{"type":"bury","cards":[cards[0]]*8})
        self.assertEqual(s,before)
        game.apply(s,0,{"type":"bury","cards":cards})
        self.assertEqual(len(s["hands"][0]),25)
        self.assertEqual(s["kitty"],cards)
        for card in cards:
            self.assertNotIn('"'+card+'"',json.dumps(game.view(s,0)))

    def test_call_requires_actual_level_or_joker_pair(self):
        s=game.new_game("tractor")
        s["hands"][0]=["S2-0","H4-1","JL-0"]
        for invalid in ["H","NT","Z"]:
            with self.assertRaises(ValueError):
                game.apply(s,0,{"type":"call","suit":invalid})
        game.apply(s,0,{"type":"call","suit":"S"})
        self.assertEqual((s["dealer"],s["trump"],s["phase"]),(0,"S","bury"))

    def test_true_pairs_and_consecutive_tractors(self):
        s={"level":"2","trump":"S"}
        self.assertEqual(game._shape(s,pair("H4")+pair("H5")),"tractor")
        self.assertIsNone(game._shape(s,pair("H4")+pair("H6")))
        self.assertIsNone(game._shape(s,["H2-0","D2-0"]))
        self.assertEqual(game._shape(s,pair("H2")+pair("S2")),"tractor")
        self.assertEqual(game._shape(s,pair("S2")+pair("JL")+pair("JH")),"tractor")
        s["trump"]="NT"
        self.assertEqual(game._shape(s,pair("H2")+pair("JL")+pair("JH")),"tractor")

    def test_enforce_suit_pairs_and_tractor(self):
        s={"level":"2","trump":"S","trick":[{"seat":0,"cards":pair("H4")+pair("H5")}]}
        hand=pair("H6")+pair("H7")+pair("H9")+["HA-0","S3-0"]
        for invalid in (pair("H6")+pair("H9"),pair("H6")+["H9-0","HA-0"],
                        pair("H6")+["HA-0","S3-0"]):
            with self.assertRaises(ValueError):
                game._validate_follow(s,hand,invalid)
        game._validate_follow(s,hand,pair("H6")+pair("H7"))
        hand=pair("H6")+["S4-0","S5-0","D4-0"]
        with self.assertRaises(ValueError):
            game._validate_follow(s,hand,["H6-0","S4-0","S5-0","D4-0"])
        game._validate_follow(s,hand,pair("H6")+["S4-0","S5-0"])

    def test_trump_and_shape_win(self):
        s={"level":"2","trump":"S","trick":[
            {"seat":0,"cards":pair("H4")+pair("H5")},
            {"seat":1,"cards":pair("H10")+pair("HJ")},
            {"seat":2,"cards":pair("SA")+pair("S2")}, # nonconsecutive, not tractor
            {"seat":3,"cards":pair("S3")+pair("S4")}]}
        self.assertEqual(game._winner(s),3)
        s["trick"][3]["cards"]=pair("S3")+pair("S5")
        self.assertEqual(game._winner(s),1)

    def test_score_kitty_and_finish(self):
        s={"dealer":0,"points":[0,70],"level":"2","kitty":pair("H5"),
           "last_trick":[{"seat":0,"cards":["H3-0"]}]}
        game._finish(s,1)
        self.assertTrue(s["finished"])
        self.assertIsNone(s["turn"])
        self.assertEqual(s["result"]["defender_points"],90)
        self.assertEqual(s["result"]["winner_team"],1)
        self.assertEqual(s["result"]["next_level"],"3")
        self.assertEqual(s["result"]["kitty_bonus"],20)

    def test_full_game_timeouts_serialize_and_conserve(self):
        for _ in range(12):
            s=game.new_game("tractor")
            for step in range(110):
                if s["finished"]:
                    break
                current=s["turn"]
                self.assertTrue(game.view(s,current)["actions"])
                for other in range(4):
                    if other!=current:
                        self.assertEqual(game.view(s,other)["actions"],[])
                s=json.loads(json.dumps(s))
                game.auto(s)
            self.assertTrue(s["finished"])
            self.assertFalse(any(s["hands"]))
            self.assertEqual(s["round"],25)
            self.assertEqual(sum(h["points"] for h in s["history"])+game._points(s["kitty"]),200)
            self.assertIsNotNone(s["result"])

    def test_mixed_pair_tractor_play_completes(self):
        multi=0
        for _ in range(15):
            s=game.new_game("tractor")
            while s["phase"]!="play":
                game.auto(s)
            # Deliberate leads of available full tractors, then pairs, others timeout.
            while not s["finished"]:
                hand=s["hands"][s["turn"]]
                candidate=None
                if not s["trick"]:
                    pairs=game._pairfaces(hand)
                    for i,p in enumerate(pairs):
                        for other in pairs[i+1:]:
                            if game._shape(s,p+other)=="tractor":
                                candidate=p+other
                                break
                        if candidate:
                            break
                    if candidate is None and pairs:
                        candidate=pairs[0]
                if candidate:
                    multi+=1
                    game.apply(s,s["turn"],{"type":"play","cards":candidate})
                else:
                    game.auto(s)
            self.assertEqual(sum(h["points"] for h in s["history"])+game._points(s["kitty"]),200)
            self.assertEqual(len(s["result"]["winners"]),2)
        self.assertGreater(multi,0)

    def test_invalid_play_atomic(self):
        s=game.new_game("tractor")
        game.auto(s)
        while s["phase"]!="play":
            game.auto(s)
        who=s["turn"]
        before=copy.deepcopy(s)
        with self.assertRaises(ValueError):
            game.apply(s,who,{"type":"play","cards":[s["hands"][(who+1)%4][0]]})
        self.assertEqual(s,before)

if __name__=="__main__":
    unittest.main()
