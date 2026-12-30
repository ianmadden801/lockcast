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
import html
import json
import math
import os
import re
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
PAWN = "CCitadelPlayerPawn"
TROOPER = "CNPC_Trooper"  # lane minions
# jungle creeps; a camp is up while any of its creeps is alive
NEUTRALS = ("CNPC_TrooperNeutral", "CNPC_Neutral_SinnersSacrifice")
ZIPNODE = "CCitadelZipLineNode"  # its team says who can ride that stretch
OBJECTIVES = {  # drawn on the map
    "CNPC_TrooperBoss": "Guardian",
    WALKER: "Walker",
    "CNPC_BarrackBoss": "Base guardian",
    SHRINE: "Shrine",
    "CNPC_Boss_Tier3": "Patron",
    "CNPC_MidBoss": "Mid boss",
}
FRAME_TICKS = 8  # map sampling: 8 frames per game second
CELL_SIZE, WORLD_HALF = 512, 32768  # position = cell * size + offset - half (from Boon)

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


_BODY = (("cx", "m_cellX"), ("cy", "m_cellY"), ("vx", "m_vecX"), ("vy", "m_vecY"))


def _body_columns(names):
    found = {}
    for key, end in _BODY:
        hits = sorted((n for n in names if n.endswith(end) and "CBodyComponent" in n), key=len)
        found[key] = hits[0] if hits else None
    return found


def _table_names(schema):
    return {t["name"]: [c["name"] for c in t["columns"]] for t in schema.get("tables", [])}


def pawn_columns(schema):
    """Find the columns needed for hero positions, or None if any is missing."""
    names = _table_names(schema)
    # Pawn rows carry no hero ID, so each controller's handle to its pawn links the two.
    found = {"pawn": "m_hHeroPawn" if "m_hHeroPawn" in names.get(CTRL, []) else None,
             **_body_columns(names.get(PAWN, []))}
    return found if all(found.values()) else None


def objective_columns(schema):
    """Columns for each objective table that has position and health."""
    tables = {}
    for table, columns in _table_names(schema).items():
        if table not in OBJECTIVES:
            continue
        found = {key: name if name in columns else None for key, name in
                 (("team", "m_iTeamNum"), ("health", "m_iHealth"), ("max_health", "m_iMaxHealth"))}
        found.update(_body_columns(columns))
        if all(found.values()):
            tables[table] = found
    return tables


_PANEL = (("name", "m_iszPlayerName"), ("hp", "m_PlayerDataGlobal__m_iHealth"),
          ("hp_max", "m_PlayerDataGlobal__m_iHealthMax"), ("items", "m_PlayerDataGlobal__m_vecUpgrades"),
          ("kills", "m_PlayerDataGlobal__m_iPlayerKills"), ("deaths", "m_PlayerDataGlobal__m_iDeaths"),
          ("assists", "m_PlayerDataGlobal__m_iPlayerAssists"),
          ("steam", "m_steamID"))
_PANEL_KEYS = [key for key, _ in _PANEL]


def panel_columns(schema):
    """Whichever player card columns the live schema has."""
    names = _table_names(schema).get(CTRL, [])
    return {key: name for key, name in _PANEL if name in names}


def trooper_columns(schema):
    """Columns for lane minions, or None if any is missing."""
    names = _table_names(schema).get(TROOPER, [])
    found = {key: name if name in names else None
             for key, name in (("team", "m_iTeamNum"), ("health", "m_iHealth"))}
    found.update(_body_columns(names))
    return found if all(found.values()) else None


def neutral_columns(schema):
    """Columns for jungle creeps, for whichever of their tables have all of them."""
    names, tables = _table_names(schema), {}
    for table in NEUTRALS:
        have = names.get(table, [])
        found = {"health": "m_iHealth" if "m_iHealth" in have else None, **_body_columns(have)}
        if all(found.values()):
            tables[table] = found
    return tables


def camp_spots(camps):
    """The map's neutral camps as [x, y, kind]."""
    return [[round(c["position"][0]), round(c["position"][1]), c.get("kind") or ""] for c in camps or []]


RIFT_ZONE = "CCitadel_KothCashIn"             # the capture area
RIFT_SPAWNER = "CCitadelItemKothSpawner"      # appears to announce a Rift
URN = "CCitadelItemPickupIdol"                # the Urn lying on the map
URN_GOAL = "CCitadelIdolReturnTrigger"        # delivery points
URN_HELD = "CCitadel_Ability_GoldenIdol"      # given to whoever carries the Urn
_EVENT_FIELDS = {  # table -> {query column: schema column}; "body" adds the position
    RIFT_ZONE: {"disabled": "m_bDisabled", "body": True},
    RIFT_SPAWNER: {"body": True},
    URN: {"body": True},
    URN_GOAL: {"team": "m_iTeamNum", "disabled": "m_bDisabled", "body": True},
    URN_HELD: {"owner": "m_hOwnerEntity"},
    RULES: {"koth_started": "m_pGameRules__m_timeKothCashInStarted",
            "koth_team": "m_pGameRules__m_nKothScoringTeam"},
}
_EVENT_KEYS = ["disabled", "owner", "koth_started", "koth_team"]
RIFT_HOLD_SECONDS = 8  # how long a finished Rift stays on the map


def event_columns(schema):
    """Columns for the Rift and Urn, for whichever tables have all of theirs."""
    names, tables = _table_names(schema), {}
    for table, wanted in _EVENT_FIELDS.items():
        have = names.get(table, [])
        found = {key: name if name in have else None for key, name in wanted.items() if key != "body"}
        if wanted.get("body"):
            found.update(_body_columns(have))
        if found and all(found.values()):
            tables[table] = found
    return tables


def zipline_columns(schema):
    """Columns for zip-line ownership, or None if any is missing."""
    names = _table_names(schema).get(ZIPNODE, [])
    found = {"team": "m_iTeamNum" if "m_iTeamNum" in names else None, **_body_columns(names)}
    return found if all(found.values()) else None


def zipline_curves(paths):
    """The map's zip-line splines as bezier segments [start, control, control, end] in world x, y."""
    curves = []
    for path in paths or []:
        ox, oy = path["origin"][:2]
        nodes = []
        for point, back, ahead in zip(path["P0_points"], path["P1_points"], path["P2_points"]):
            x, y = ox + point[0], oy + point[1]  # tangents are relative to their node
            nodes.append(((x, y), (x + back[0], y + back[1]), (x + ahead[0], y + ahead[1])))
        curves.append({"color": path.get("color") or "#ffffff",
                       "segments": [[[round(v) for v in p] for p in (a[0], a[2], b[1], b[0])]
                                    for a, b in zip(nodes, nodes[1:])]})
    return curves


def position_query(columns, objectives=None, panel=None, troopers=None, ziplines=None, events=None,
                   neutrals=None):
    """QUERY plus what the map needs: heroes, objectives and player cards."""
    extra = ["pawn", "max_health", "cx", "cy", "vx", "vy"] + _PANEL_KEYS + _EVENT_KEYS
    events = dict(events or {})

    def select(src, table, fields):
        cols = ", ".join(f"{fields.get(c, 'NULL')} AS {c}" for c in _COLS + extra)
        return f"SELECT '{src}' AS src, tick, entity_index, delta_type, {cols} FROM {table}"

    # The stream returns nothing for a second SELECT on a table, so each table
    # gets exactly one: Walkers and Shrines gain their map columns in place.
    parts, objectives = [], dict(objectives or {})
    for part in QUERY.split(" UNION ALL "):
        table = part.rsplit(" FROM ", 1)[1]
        added = {c: "NULL" for c in extra}
        if table == CTRL:
            added["pawn"] = f'"{columns["pawn"]}"'
            added.update({c: f'"{name}"' for c, name in (panel or {}).items()})
        if table == RULES:  # already selected once, so add to it
            added.update({c: f'"{name}"' for c, name in events.pop(RULES, {}).items()})
        for column, name in objectives.pop(table, {}).items():
            if column in added:
                added[column] = f'"{name}"'
        more = ", ".join(f"{v} AS {c}" for c, v in added.items())
        parts.append(part.replace(" FROM ", f", {more} FROM "))
    parts.append(select(PAWN, PAWN, {c: f'"{columns[c]}"' for c, _ in _BODY}))
    if troopers:
        parts.append(select(TROOPER, TROOPER, {c: f'"{name}"' for c, name in troopers.items()}))
    if ziplines:
        parts.append(select(ZIPNODE, ZIPNODE, {c: f'"{name}"' for c, name in ziplines.items()}))
    for table, found in (neutrals or {}).items():
        parts.append(select(table, table, {c: f'"{name}"' for c, name in found.items()}))
    events.pop(RULES, None)
    for table, found in events.items():
        parts.append(select(table, table, {c: f'"{name}"' for c, name in found.items()}))
    for table, found in objectives.items():
        parts.append(select(f"obj:{table}", table, {c: f'"{name}"' for c, name in found.items()}))
    return " UNION ALL ".join(parts)


def _world(row):
    return (row["cx"] * CELL_SIZE + row["vx"] - WORLD_HALF,
            row["cy"] * CELL_SIZE + row["vy"] - WORLD_HALF)


def item_id(value):
    """The stream sends item IDs as hex bytes, lowest byte first ('2476a6f400000000')."""
    if isinstance(value, str):
        try:
            return int.from_bytes(bytes.fromhex(value), "little")
        except ValueError:
            return 0
    return value or 0


STEAM64_BASE = 76561197960265728


def account_id(value):
    """The player's short Steam account ID, from the stream's 64-bit Steam ID."""
    if isinstance(value, str):  # digits, or hex bytes lowest first like item IDs
        value = int(value) if len(value) == 17 and value.isdigit() else item_id(value)
    value = value or 0
    return value - STEAM64_BASE if value > STEAM64_BASE else value


def rank_info(players, ranks, hero_of):
    """{hero id: badge details} from /v1/players/rank and /v1/assets/ranks."""
    tiers = {r["tier"]: r for r in ranks or []}
    found = {}
    for p in players or []:
        hero, tier, sub = hero_of.get(p.get("account_id")), p.get("rank") or 0, p.get("subrank") or 0
        if hero is None:
            continue
        name = tiers.get(tier, {}).get("name")
        if not tier:
            found[hero] = {"name": "Unranked", "image": None}
        elif name:
            found[hero] = {"name": f"{name} {sub}" if sub else name,
                           "image": f"{API}/v1/assets/ranks/{tier}/{sub}/image?format=webp" if sub else None}
    return found


def ladder_step(badge):
    """A badge (tier * 10 + subrank 1-6) as an evenly spaced step, for averaging. 0 is unranked."""
    tier, sub = divmod(badge or 0, 10)
    return (tier - 1) * 6 + sub if tier else 0


def top_matches(active, count=5):
    """The live Ranked matches with the most spectators (any mode if none are Ranked)."""
    live = [m for m in active if m.get("match_id")]
    ranked = [m for m in live if m.get("match_mode_parsed") == "Ranked"] or live
    ranked.sort(key=lambda m: (m.get("spectators") or 0, m.get("match_score") or 0), reverse=True)
    return ranked[:count]


def average_step(match, badges):
    """The match's average ladder step, or 0 if fewer than half its players have a rank."""
    steps = [ladder_step(badges.get(p.get("account_id"))) for p in match.get("players") or []]
    steps = [s for s in steps if s]
    return sum(steps) / len(steps) if len(steps) >= 6 else 0


def match_seconds(match, now, age=0):
    """Roughly how long a listed match has been going.

    Counted from its start time: the list's duration_s cannot be relied on for live matches.
    """
    start = match.get("start_time") or match.get("start")
    if start and now > start:
        return round(now - start)
    return round((match.get("duration_s") or match.get("seconds") or 0) + age)


def step_rank(step, ranks):
    """The name and badge picture for an average ladder step, or None."""
    if not step:
        return None
    tier, sub = divmod(round(step) - 1, 6)
    found = rank_info([{"account_id": 0, "rank": tier + 1, "subrank": sub + 1}], ranks, {0: 0})
    return found.get(0)


class Game:
    """Latest known state of every entity we care about."""

    def __init__(self):
        self.entities = {CTRL: {}, WALKER: {}, SHRINE: {}}
        self.tick = 0
        self.clock = None  # match clock when the game last set it
        self.clock_tick = None  # server tick at which it did
        self.paused = False
        self.events = []  # (kind, team, hero_id) not yet printed
        self.pawns = {}  # entity index -> world position
        self.map_objects = {}  # (table, entity index) -> latest fields
        self.troopers = {}  # entity index -> latest fields
        self.zipnodes = {}  # entity index -> latest fields
        self.creeps = {}  # entity index -> latest fields of a living jungle creep
        self.special_entities = {}  # table -> {entity index -> latest fields}
        self.rift_live = False
        self.rift_at = None  # last known Rift position
        self.rift_start_team = None
        self.rift_contested = False
        self.rift_winner = None
        self.rift_over = None  # (tick, team or 0) of the latest finished Rift
        self.rift_announced = False

    def apply(self, row):
        table, tick = row["src"], row["tick"]
        self.tick = max(self.tick, tick)
        gone = row.get("delta_type") in ("delete", "leave")
        if table.startswith("obj:"):
            self._map_object(table[4:], row, gone)
            return
        if table == TROOPER:
            index = row["entity_index"]
            if gone or (row.get("health") is not None and row["health"] <= 0):
                self.troopers.pop(index, None)
            else:
                self.troopers.setdefault(index, {}).update({k: v for k, v in row.items() if v is not None})
            return
        if table in NEUTRALS:
            index = row["entity_index"]
            if gone or (row.get("health") is not None and row["health"] <= 0):
                self.creeps.pop(index, None)
            else:
                self.creeps.setdefault(index, {}).update({k: v for k, v in row.items() if v is not None})
            return
        if table in _EVENT_FIELDS and table != RULES:
            found = self.special_entities.setdefault(table, {})
            if gone:
                found.pop(row["entity_index"], None)
            else:
                if table == RIFT_SPAWNER and row["entity_index"] not in found:
                    self.rift_announced = True
                found.setdefault(row["entity_index"], {}).update(
                    {k: v for k, v in row.items() if v is not None})
            return
        if table == RULES and not gone and ("koth_started" in row or "koth_team" in row):
            self._follow_rift(row)
        if table == ZIPNODE:
            if gone:
                self.zipnodes.pop(row["entity_index"], None)
            else:
                self.zipnodes.setdefault(row["entity_index"], {}).update(
                    {k: v for k, v in row.items() if v is not None})
            return
        if table in (WALKER, SHRINE):
            self._map_object(table, row, gone)
        if table == PAWN:
            if gone:
                self.pawns.pop(row["entity_index"], None)
            elif all(row.get(k) is not None for k in ("cx", "cy", "vx", "vy")):
                self.pawns[row["entity_index"]] = _world(row)
            return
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
        new = {k: row[k] for k in _COLS + ["pawn"] + _PANEL_KEYS if row.get(k) is not None}
        # Only report changes we watched happen, never the state found on connect.
        if table != CTRL and new.get("health", 1) <= 0:
            self._objective_lost(table, entity)
        entity.update(new)
        if table == CTRL and was_alive and not entity["alive"] and entity.get("team") in SIDES:
            self.events.append(("death", entity["team"], entity.get("hero")))

    def _map_object(self, table, row, gone):
        key = (table, row["entity_index"])
        if not gone:
            self.map_objects.setdefault(key, {}).update({k: v for k, v in row.items() if v is not None})
        elif table == "CNPC_MidBoss":  # it respawns as a new entity
            self.map_objects.pop(key, None)
        elif key in self.map_objects:
            self.map_objects[key]["health"] = 0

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

    def positions(self):
        """Where each of the players' heroes was last seen."""
        spots = []
        for team in (HIDDEN_KING, ARCHMOTHER):
            for p in self.players(team):
                # The low 14 bits of an entity handle are the entity index.
                spot = self.pawns.get(p.get("pawn", -1) & 0x3FFF)
                if spot:
                    spots.append({"hero": p["hero"], "team": team, "alive": bool(p.get("alive")),
                                  "x": round(spot[0]), "y": round(spot[1])})
        return spots

    def minions(self):
        """[entity, team, x, y] for every living lane minion."""
        found = []
        for index, m in self.troopers.items():
            if m.get("team") in SIDES and all(k in m for k in ("cx", "cy", "vx", "vy")):
                x, y = _world(m)
                found.append([index, m["team"], round(x), round(y)])
        return found

    def neutrals(self):
        """[entity, x, y] for every living jungle creep."""
        found = []
        for index, m in self.creeps.items():
            if all(k in m for k in ("cx", "cy", "vx", "vy")):
                x, y = _world(m)
                found.append([index, round(x), round(y)])
        return found

    def _follow_rift(self, row):
        rules = self.special_entities.setdefault(RULES, {})
        rules.update({k: row[k] for k in ("koth_started", "koth_team") if row.get(k) is not None})
        started, team = rules.get("koth_started") or 0, rules.get("koth_team") or 0
        live = started > 0
        if live and not self.rift_live:
            self.rift_live, self.rift_announced = True, False
            self.rift_start_team, self.rift_contested = team, False
            self.rift_winner = self.rift_over = None
        if not self.rift_live:
            return
        self._rift_position()
        if team not in SIDES:
            self.rift_contested = True
        elif self.rift_winner is None and (self.rift_contested or team != self.rift_start_team):
            # The previous winner stays in this field until the new Rift is contested.
            self.rift_winner = team
            self.rift_over = (self.tick, team)
        if not live:
            self.rift_live = False
            if self.rift_winner is None:
                self.rift_over = (self.tick, 0)  # nobody took it

    def _spot(self, table):
        """Positions of a table's entities, newest first, with their fields."""
        return [(_world(e), e) for e in reversed(list(self.special_entities.get(table, {}).values()))
                if all(k in e for k in ("cx", "cy", "vx", "vy"))]

    def _rift_position(self):
        zones = self._spot(RIFT_ZONE)
        zones = [z for z in zones if not z[1].get("disabled")] or zones
        found = zones or self._spot(RIFT_SPAWNER)
        if found:
            self.rift_at = [round(v) for v in found[0][0]]

    def rift(self):
        """What to draw for the Rift, or None."""
        if self.rift_over and (self.tick - self.rift_over[0]) < RIFT_HOLD_SECONDS * TICK_RATE:
            state, team = ("captured" if self.rift_over[1] else "expired"), self.rift_over[1]
        elif self.rift_live and self.rift_winner is None:
            self._rift_position()
            state, team = "active", 0
        elif not self.rift_live and self.rift_announced and self._spot(RIFT_SPAWNER):
            self.rift_at = [round(v) for v in self._spot(RIFT_SPAWNER)[0][0]]
            state, team = "incoming", 0
        else:
            return None
        return {"at": self.rift_at, "state": state, "team": team} if self.rift_at else None

    def urn(self):
        """Where the Urn lies or who carries it, plus where it can be delivered."""
        lying = self._spot(URN)
        carrier = None
        if not lying:
            owners = {e.get("owner", -1) & 0x3FFF for e in self.special_entities.get(URN_HELD, {}).values()}
            carrier = next((p["hero"] for team in (HIDDEN_KING, ARCHMOTHER) for p in self.players(team)
                            if p.get("alive") and p.get("pawn", -2) & 0x3FFF in owners), None)
        if not lying and carrier is None:
            return None
        goals = [[round(x), round(y), e.get("team", 0)] for (x, y), e in self._spot(URN_GOAL)
                 if not e.get("disabled")]
        return {"at": [round(v) for v in lying[0][0]] if lying else None,
                "carrier": carrier, "goals": sorted(goals)}

    def special(self):
        return {"rift": self.rift(), "urn": self.urn()}

    def ziplines(self):
        """[x, y, team] for every zip-line node, in a stable order."""
        found = []
        for _, node in sorted(self.zipnodes.items()):
            if all(k in node for k in ("cx", "cy", "vx", "vy")):
                x, y = _world(node)
                found.append([round(x), round(y), node.get("team", 0)])
        return found

    def cards(self):
        """What the side panels show for each player."""
        return [{"hero": p["hero"], "team": team, "account": account_id(p.get("steam")), "name": p.get("name"), "alive": bool(p.get("alive")),
                 "hp": p.get("hp"), "hp_max": p.get("hp_max"), "souls": p.get("souls"),
                 "kda": [p.get(k) for k in ("kills", "deaths", "assists")],
                 "items": [n for n in map(item_id, p.get("items") or []) if n]}
                for team in (HIDDEN_KING, ARCHMOTHER)
                for p in sorted(self.players(team), key=lambda p: p["hero"])]

    def objectives(self):
        """Objectives seen so far, destroyed ones included, with their health."""
        found = []
        for (table, index), o in self.map_objects.items():
            if any(k not in o for k in ("health", "cx", "cy", "vx", "vy")) or o.get("max_health", 0) <= 0:
                continue
            x, y = _world(o)
            found.append({"id": f"{table}:{index}", "kind": OBJECTIVES[table], "team": o.get("team"),
                          "health": max(0, o["health"]), "max": o["max_health"],
                          "x": round(x), "y": round(y)})
        return found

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


def hero_icons(heroes):
    """Hero id -> portrait URL, for the heroes that have one."""
    icons = {}
    for hero in heroes:
        images = hero.get("images") or {}
        url = next((images[k] for k in ("icon_image_small_webp", "icon_image_small", "minimap_image")
                    if images.get(k)), None)
        if url:
            icons[hero["id"]] = url
    return icons


def plain_text(markup):
    """Item descriptions arrive as HTML; keep only the words."""
    if not markup:
        return ""
    text = re.sub(r"<br\s*/?>|</p>|</li>", "\n", str(markup), flags=re.IGNORECASE)
    text = html.unescape(re.sub(r"<[^>]*>", "", text))
    return "\n".join(" ".join(line.split()) for line in text.split("\n") if line.strip())


def stat_line(prop):
    """'+10% Weapon Damage' from an item property, or None if it shows nothing."""
    prop = {**(prop.get("property") or {}), **prop}
    value = str(prop.get("value") if prop.get("value") is not None else "").strip()
    label = prop.get("label") or prop.get("postvalue_label")
    if not label or value in ("", "0", "0.0", str(prop.get("disable_value"))):
        return None
    prefix, postfix = prop.get("prefix") or "", prop.get("postfix") or ""
    if "{" in prefix:  # "{s:sign}" asks for the sign to be written out
        prefix = "" if value.startswith("-") else "+"
    if "{" in postfix or (postfix and value.endswith(postfix)):
        postfix = ""
    return f"{prefix}{value}{postfix} {plain_text(label)}"


def _tooltip_sections(item):
    properties = item.get("properties") or {}
    sections = []
    for section in item.get("tooltip_sections") or []:
        text, names = [], []
        for part in section.get("section_attributes") or []:
            text.append(plain_text(part.get("loc_string")))
            for key in ("elevated_properties", "important_properties", "properties"):
                names += [n for n in part.get(key) or [] if n not in names]
        stats = [line for n in names if n in properties and (line := stat_line(properties[n]))]
        text = "\n".join(t for t in text if t)
        if text or stats:
            sections.append({"kind": section.get("section_type") or "innate", "text": text, "stats": stats})
    if not sections:  # no layout given: fall back to the plain descriptions
        described = item.get("description") or {}
        for kind, key in (("innate", "desc"), ("passive", "passive"), ("active", "active")):
            if text := plain_text(described.get(key)):
                sections.append({"kind": kind, "text": text, "stats": []})
    return sections


def item_info(items):
    """Item id -> what the icon and tooltip show, for items sold in the shop."""
    names = {i.get("class_name"): i.get("name") for i in items if i.get("class_name")}
    found = {}
    for item in items:
        if not item.get("item_slot_type"):
            continue
        image = next((item[k] for k in ("shop_image_small_webp", "shop_image_small", "shop_image_webp",
                                        "shop_image", "image_webp", "image") if item.get(k)), None)
        cooldown = (item.get("properties") or {}).get("AbilityCooldown") or {}
        cooldown = {**(cooldown.get("property") or {}), **cooldown}.get("value")
        found[item["id"]] = {
            "name": item.get("name"), "image": image, "slot": item["item_slot_type"],
            "cost": item.get("cost"), "tier": item.get("item_tier"), "active": bool(item.get("is_active_item")),
            "cooldown": str(cooldown).rstrip("s") if cooldown not in (None, "", 0, "0") else None,
            "parts": [names[c] for c in item.get("component_items") or [] if c in names],
            "sections": _tooltip_sections(item)}
    return found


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
           on_update=None, on_event=None,
           on_positions=None):
    """Consume SSE events, printing a prediction every `interval` game seconds."""
    game, shown, mapped, pawn_tick = Game(), None, None, 0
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
        # Map frames follow the pawn rows' own ticks (the tables are not
        # necessarily in step with each other), taken before a newer tick lands.
        if on_positions and payload.get("src") == PAWN and payload["tick"] > pawn_tick:
            if mapped is None or pawn_tick >= mapped + FRAME_TICKS:
                if spots := game.positions():
                    mapped = pawn_tick
                    on_positions(spots, game.objectives(), pawn_tick / TICK_RATE, game.cards(), game.minions, game.ziplines, game.special(),
                                 game.neutrals, game.elapsed())
            pawn_tick = payload["tick"]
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