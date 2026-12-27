#!/usr/bin/env python3
"""Live Deadlock win probability: deadlock-api live demo query -> win-prob GLM.

    python winprob.py --list                 # show watchable matches
    python winprob.py MATCH_ID [--csv out.csv]

The model (model.json) is the event-trained GLM v1.0.0 from
https://github.com/pnxenopoulos/deadlock-win-prob (MIT, see MODEL_LICENSE).
Set DEADLOCK_API_KEY for higher spectate limits.
"""

import argparse
import csv
import json
import math
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

API = "https://api.deadlock-api.com"
TICK_RATE = 64
HIDDEN_KING, ARCHMOTHER = 2, 3
SIDES = {HIDDEN_KING: "Hidden King", ARCHMOTHER: "Archmother"}

CTRL = "CCitadelPlayerController"
WALKER = "CNPC_Boss_Tier2"
SHRINE = "CCitadel_Destroyable_Building"
RULES = "CCitadelGameRulesProxy"

# One UNION ALL so a single stream (and a single broadcast parse) feeds everything.
_COLS = ["team", "hero", "souls", "level", "alive", "health",
         "tick_base",
         "clock", "clock_tick", "paused"]


def _select(table, **fields):
    cols = ", ".join(f"{fields.get(c, 'NULL')} AS {c}" for c in _COLS)
    return f"SELECT '{table}' AS src, tick, entity_index, delta_type, {cols} FROM {table}"


def _pd(name):
    return f'"m_PlayerDataGlobal__{name}"'


QUERY = " UNION ALL ".join([
    _select(CTRL, team='"m_iTeamNum"', hero=_pd("m_nHeroID"), souls=_pd("m_iGoldNetWorth"),
            level=_pd("m_iLevel"), alive=_pd("m_bAlive"),
            tick_base='"m_nTickBase"'),
    _select(WALKER, team='"m_iTeamNum"', health='"m_iHealth"'),
    _select(SHRINE, team='"m_iTeamNum"', health='"m_iHealth"'),
    _select(RULES, clock='"m_pGameRules__m_flMatchClockAtLastUpdate"',
            clock_tick='"m_pGameRules__m_nMatchClockUpdateTick"',
            paused='"m_pGameRules__m_bGamePaused"'),
])


class Game:
    """Latest known state of every entity we care about."""

    def __init__(self):
        self.entities = {CTRL: {}, WALKER: {}, SHRINE: {}}
        self.tick = 0
        self.clock = None  # match clock when the game last set it
        self.clock_tick = None  # server tick at which it did
        self.paused = False
        self.events = []  # (kind, team, hero_id) not yet printed

    def apply(self, row):
        table, tick = row["src"], row["tick"]
        self.tick = max(self.tick, tick)
        gone = row.get("delta_type") in ("delete", "leave")
        if table == RULES:
            if row.get("paused") is not None:
                self.paused = bool(row["paused"])
            if row.get("clock") is not None:
                self.clock = row["clock"]
            if row.get("clock_tick"):
                self.clock_tick = row["clock_tick"]
            return
        store = self.entities[table]
        idx = row["entity_index"]
        if gone:
            if table == CTRL:
                store.pop(idx, None)
            elif idx in store:
                self._objective_lost(table, store[idx])
                store[idx]["health"] = 0  # a removed objective counts as destroyed
            return
        entity = store.setdefault(idx, {})
        was_alive = bool(entity.get("alive"))
        new = {k: row[k] for k in _COLS if row.get(k) is not None}
        # Only report changes we watched happen, never the state found on connect.
        if table != CTRL and new.get("health", 1) <= 0:
            self._objective_lost(table, entity)
        entity.update(new)
        if table == CTRL and was_alive and not entity["alive"] and entity.get("team") in SIDES:
            self.events.append(("death", entity["team"], entity.get("hero")))

    def _objective_lost(self, table, entity):
        if entity.get("health", 0) > 0 and entity.get("team") in SIDES:
            kind = "Walker" if table == WALKER else "Shrine"
            self.events.append((kind, entity["team"], None))

    def server_tick(self):
        """Current server tick from the players' tick counters.

        The broadcast's own tick does not start at the same moment.
        """
        return max((p["tick_base"] for team in (ARCHMOTHER, HIDDEN_KING)
                    for p in self.players(team) if "tick_base" in p), default=None)

    def elapsed(self):
        """Match clock in seconds, or None until it can be worked out."""
        now = self.server_tick()
        if self.clock is None or self.clock_tick is None or now is None:
            return None
        if self.paused:
            return self.clock
        return self.clock + (now - self.clock_tick) / TICK_RATE

    def players(self, team):
        return [p for p in self.entities[CTRL].values()
                if p.get("team") == team and p.get("hero", 0) > 0]

    def standing(self, table, team, maximum):
        seen = self.entities[table].values()
        if not seen:
            return None
        return min(maximum, sum(e.get("team") == team and e.get("health", 0) > 0 for e in seen))

    def team(self, team):
        """Team totals, or None until six distinct heroes are fully observed."""
        players = self.players(team)
        if len(players) != 6 or len({p["hero"] for p in players}) != 6:
            return None
        if any(k not in p for p in players for k in ("souls", "level", "alive")):
            return None
        return {
            "heroes": [p["hero"] for p in players],
            "net_worth": sum(p["souls"] for p in players),
            "mean_level": sum(p["level"] for p in players) / 6,
            "living_heroes": sum(bool(p["alive"]) for p in players),
            "walker_standing": self.standing(WALKER, team, 3),
            "shrine_standing": self.standing(SHRINE, team, 2),
        }


def predict(model, arch, king, elapsed):
    """Return (P(Archmother wins), log-odds contribution of each term).

    Mirrors dwp/ml/glm.py: every term is Archmother minus Hidden King.
    """
    late = 0.5 if elapsed is None else min(1.0, max(0.0, (elapsed - 600) / 1200))

    def diff(key):
        if arch[key] is None or king[key] is None:
            return 0.0
        return arch[key] - king[key]

    worth = diff("net_worth") / 10_000
    alive = diff("living_heroes")
    values = {
        "net_worth_10k_early": worth * (1 - late),
        "net_worth_10k_late": worth * late,
        "living_heroes_early": alive * (1 - late),
        "living_heroes_late": alive * late,
        "mean_level": diff("mean_level"),
        "walker_standing": diff("walker_standing"),
        "shrine_standing": diff("shrine_standing"),
    }
    unknown = set(model["coefficients"]) - set(values)
    if unknown:
        raise ValueError(f"model needs features this tool does not collect: {sorted(unknown)}")
    parts = {name: values[name] * w for name, w in model["coefficients"].items()}
    weights = model["hero_weights"]
    parts["draft"] = (sum(weights.get(str(h), 0.0) for h in arch["heroes"])
                      - sum(weights.get(str(h), 0.0) for h in king["heroes"]))
    logit = model["intercept"] + sum(parts.values())
    return 1 / (1 + math.exp(-logit)), parts


def clock_text(elapsed):
    if elapsed is None:
        return "--:--"
    sign, seconds = "-" if elapsed < 0 else "", int(abs(elapsed))
    return f"{sign}{seconds // 60:02}:{seconds % 60:02}"


def describe(game, event, heroes):
    kind, team, hero = event
    if kind == "death":
        left = sum(bool(p.get("alive")) for p in game.players(team))
        text = f"{heroes.get(hero, f'hero {hero}')} ({SIDES[team]}) died, {left} left alive"
    else:
        table, maximum = (WALKER, 3) if kind == "Walker" else (SHRINE, 2)
        text = f"{SIDES[team]} lost a {kind}, {game.standing(table, team, maximum)} left"
    return f"{clock_text(game.elapsed())}  * {text}"


def hero_names():
    """Hero id -> name. Events still print with ids if this fails."""
    try:
        with open_url("/v1/assets/heroes") as response:
            return {h["id"]: h["name"] for h in json.load(response)}
    except (SystemExit, OSError, ValueError, KeyError, TypeError):
        print("Could not load hero names, showing hero numbers.")
        return {}


def sse(lines):
    """Yield (event, data) pairs from an iterable of SSE byte lines."""
    event, data = "message", []
    for raw in lines:
        line = raw.decode("utf-8", "replace").rstrip("\r\n")
        if not line:
            if data:
                yield event, "\n".join(data)
            event, data = "message", []
        elif line.startswith("event:"):
            event = line[6:].strip()
        elif line.startswith("data:"):
            data.append(line[5:].removeprefix(" "))


def open_url(path, params=None):
    url = API + path + ("?" + urllib.parse.urlencode(params) if params else "")
    headers = {"User-Agent": "deadlock-live-winprob/0.1"}
    if key := os.environ.get("DEADLOCK_API_KEY"):
        headers["X-API-Key"] = key
    try:
        return urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=90)
    except urllib.error.HTTPError as e:
        sys.exit(f"HTTP {e.code}: {e.read().decode(errors='replace')[:500]}")
    except urllib.error.URLError as e:
        sys.exit(f"Could not reach the API: {e.reason}")


def list_matches():
    with open_url("/v1/matches/active") as response:
        matches = json.load(response)
    matches.sort(key=lambda m: m.get("spectators") or 0, reverse=True)
    print(f"{'match_id':>12} {'mode':<10} {'minutes':>7} {'spectators':>10}")
    for m in matches[:20]:
        print(f"{m.get('match_id')!s:>12} {m.get('match_mode_parsed')!s:<10} "
              f"{(m.get('duration_s') or 0) / 60:7.0f} {m.get('spectators') or 0:10}")


def follow(events, model, interval=5.0, csv_file=None, out=print, heroes=None, debug=False,
           on_update=None, on_event=None):
    """Consume SSE events, printing a prediction every `interval` game seconds."""
    game, shown = Game(), None
    writer = csv.writer(csv_file) if csv_file else None
    if writer:
        writer.writerow(["tick", "match_clock_s", "p_archmother", "p_hidden_king",
                         "souls_diff", "alive_archmother", "alive_hidden_king"])
    for event, data in events:
        payload = json.loads(data)
        if event == "status":
            out(payload.get("message", data))
            continue
        if event == "error":
            raise RuntimeError(f"{payload.get('status')}: {payload.get('error')}")
        if event == "end":
            out("Broadcast ended.")
            return
        # Predict before applying the first row of a later sample, so a
        # half-updated tick is never scored.
        due = shown is None or payload["tick"] >= shown + interval * TICK_RATE
        if due and payload["tick"] > game.tick:
            arch, king = game.team(ARCHMOTHER), game.team(HIDDEN_KING)
            if arch and king and not game.paused:
                elapsed = game.elapsed()
                p, parts = predict(model, arch, king, elapsed)
                shown = game.tick
                souls = arch["net_worth"] - king["net_worth"]
                top = sorted(parts.items(), key=lambda kv: -abs(kv[1]))[:3]
                out(f"{clock_text(elapsed)}  Archmother {p:6.1%} | Hidden King {1 - p:6.1%} | souls {souls:+,} "
                    f"| alive {arch['living_heroes']}v{king['living_heroes']} | "
                    + ", ".join(f"{k} {v:+.2f}" for k, v in top))
                if on_update:
                    on_update({"clock": clock_text(elapsed), "seconds": elapsed, "archmother": p,
                               "souls": souls, "alive_archmother": arch["living_heroes"],
                               "alive_king": king["living_heroes"]})
                if debug:
                    out(f"      clock={game.clock} clock_tick={game.clock_tick} "
                        f"server_tick={game.server_tick()} broadcast_tick={game.tick}")
                if writer:
                    writer.writerow([game.tick, "" if elapsed is None else round(elapsed, 1),
                                     round(p, 4), round(1 - p, 4), souls,
                                     arch["living_heroes"], king["living_heroes"]])
                    csv_file.flush()
        game.apply(payload)
        for happened in game.events:
            line = describe(game, happened, heroes or {})
            out(line)
            if on_event:
                on_event({"seconds": game.elapsed(), "kind": happened[0],
                          "team": happened[1], "text": line.replace("  * ", "  ")})
        game.events.clear()


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("match_id", nargs="?", type=int)
    parser.add_argument("--list", action="store_true", help="list active matches")
    parser.add_argument("--interval", type=float, default=5.0, help="game seconds between lines")
    parser.add_argument("--csv", help="also write predictions to this file")
    parser.add_argument("--debug", action="store_true", help="show raw clock values")
    parser.add_argument("--model", default=Path(__file__).with_name("model.json"), type=Path)
    args = parser.parse_args()
    if args.list:
        return list_matches()
    if args.match_id is None:
        parser.error("give a MATCH_ID or --list")
    model = json.loads(args.model.read_text(encoding="utf-8"))
    csv_file = open(args.csv, "w", newline="") if args.csv else None
    heroes = hero_names()
    try:
        with open_url("/v1/matches/demo/live/query",
                      {"match_id": args.match_id, "query": QUERY}) as response:
            follow(sse(response), model, args.interval, csv_file, heroes=heroes, debug=args.debug)
    except KeyboardInterrupt:
        pass
    except (RuntimeError, TimeoutError, ConnectionError) as e:
        sys.exit(str(e))
    finally:
        if csv_file:
            csv_file.close()


if __name__ == "__main__":
    main()
