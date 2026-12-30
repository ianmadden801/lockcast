import json
import math
import unittest
from pathlib import Path

import winprob as w

MODEL = json.loads(Path(__file__).with_name("model.json").read_text())


def team(**kw):
    return {"heroes": [], "net_worth": 0, "mean_level": 10, "living_heroes": 6,
            "walker_standing": 3, "shrine_standing": 2, **kw}


def row(src, tick, idx, **kw):
    return ("message", json.dumps({"src": src, "tick": tick, "entity_index": idx,
                                   "delta_type": "update", **kw}))


def match():
    yield row(w.RULES, 100, 1, clock=500.0, clock_tick=33200, paused=False)
    for i in range(12):
        t = w.ARCHMOTHER if i < 6 else w.HIDDEN_KING
        yield row(w.CTRL, 100, 10 + i, team=t, hero=100 + i, level=10, alive=True, tick_base=39600,
                  souls=12000 if t == w.ARCHMOTHER else 10000)
    for i in range(6):
        yield row(w.WALKER, 100, 30 + i, team=2 + i % 2, health=5000)
    yield row(w.CTRL, 400, 10, team=3, hero=100, level=10, alive=True, souls=12000)
    yield ("end", "{}")


class Tests(unittest.TestCase):
    def test_even_game_is_a_coin_flip(self):
        self.assertAlmostEqual(w.predict(MODEL, team(), team(), 900)[0], 0.5)

    def test_hand_computed_soul_lead_and_symmetry(self):
        c = MODEL["coefficients"]
        ahead = team(net_worth=10000)
        p = w.predict(MODEL, ahead, team(), 0)[0]
        self.assertAlmostEqual(p, 1 / (1 + math.exp(-c["net_worth_10k_early"])))
        self.assertAlmostEqual(p + w.predict(MODEL, team(), ahead, 0)[0], 1)

    def test_stream_to_prediction(self):
        lines = []
        w.follow(match(), MODEL, out=lines.append)
        self.assertEqual(lines[-1], "Broadcast ended.")
        self.assertIn("10:00  Archmother", lines[0])
        self.assertIn("souls +12,000", lines[0])

    def test_clock_ignores_broadcast_tick(self):
        game = w.Game()
        for event, data in match():
            if event == "message":
                game.apply(json.loads(data))
        # 500 s when last set, plus 6400 ticks (100 s) since then
        self.assertAlmostEqual(game.elapsed(), 600.0)
        game.tick += 100000
        self.assertAlmostEqual(game.elapsed(), 600.0)

    def test_events_printed_once(self):
        stream = list(match())[:-1] + [
            row(w.CTRL, 500, 10, team=3, hero=100, alive=False),
            row(w.CTRL, 501, 10, team=3, hero=100, alive=False),
            row(w.WALKER, 502, 30, team=2, health=0),
            row(w.WALKER, 503, 30, team=2, health=0),
        ]
        lines = []
        w.follow(stream, MODEL, out=lines.append, heroes={100: "Haze"})
        events = [line.split("* ")[1] for line in lines if "* " in line]
        self.assertEqual(events, ["Haze (Archmother) died, 5 left alive",
                                  "Hidden King lost a Walker, 2 left"])

    def test_negative_clock(self):
        self.assertEqual(w.clock_text(-30), "-00:30")

    def test_clock_against_observed_death(self):
        """Match 160386570: a death seen in game at 4:40 (60 ticks/s gave 5:03)."""
        game = w.Game()
        game.clock, game.clock_tick = -30.0, 2495
        game.server_tick = lambda: 22475
        self.assertAlmostEqual(game.elapsed(), 280, delta=3)

    def test_destroyed_walker(self):
        game = w.Game()
        for event, data in match():
            if event == "message":
                game.apply(json.loads(data))
        game.apply({"src": w.WALKER, "tick": 500, "entity_index": 30, "delta_type": "delete"})
        self.assertEqual(game.standing(w.WALKER, w.HIDDEN_KING, 3), 2)

    def test_positions(self):
        cols = ["CCitadelHeroComponent__m_spawnedHero__m_nHeroID"] + [
            f"CBodyComponent__m_{n}" for n in ("cellX", "cellY", "vecX", "vecY")]
        schema = {"tables": [{"name": w.PAWN, "columns": [{"name": c} for c in cols]}]}
        found = w.pawn_columns(schema)
        self.assertIn(w.PAWN, w.position_query(found))
        self.assertIsNone(w.pawn_columns({"tables": []}))
        game = w.Game()
        for event, data in match():
            if event == "message":
                game.apply(json.loads(data))
        game.apply({"src": w.PAWN, "tick": 500, "entity_index": 90, "delta_type": "update",
                    "hero": 100, "cx": 64, "cy": 63, "vx": 0.0, "vy": 511.0})
        spot = game.positions()[0]
        self.assertEqual((spot["x"], spot["y"], spot["team"]), (0, -1, w.ARCHMOTHER))

    def test_sse_parsing(self):
        lines = [b": ping\n", b"\n", b'data: {"a":1}\n', b"\n", b"event: end\n", b"data: {}\n", b"\n"]
        self.assertEqual(list(w.sse(lines)), [("message", '{"a":1}'), ("end", "{}")])


if __name__ == "__main__":
    unittest.main()
