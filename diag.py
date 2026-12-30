"""Show what the live stream sends for hero positions. Usage: python diag.py MATCH_ID"""
import json
import sys
import time
from collections import Counter

import winprob as w


def collect(match_id, query, seconds=15):
    rows, start = [], None
    with w.open_url("/v1/matches/demo/live/query", {"match_id": match_id, "query": query}) as response:
        for event, data in w.sse(response):
            if event == "error":
                print("  error:", data[:300])
                break
            if event == "end":
                break
            if event == "status":
                continue
            start = start or time.monotonic()
            rows.append(json.loads(data))
            if time.monotonic() - start > seconds:
                break
    return rows


def watch(match_id, schema, cols, minutes=15):
    """Print the Rift and Urn data each time it changes. Stop with Ctrl+C."""
    events = w.event_columns(schema)
    print("tables found:", list(events))
    query = w.position_query(cols, panel=w.panel_columns(schema), events=events)
    game, last, seen, start = w.Game(), None, {}, time.monotonic()
    with w.open_url("/v1/matches/demo/live/query", {"match_id": match_id, "query": query}) as response:
        for event, data in w.sse(response):
            if event in ("error", "end"):
                print(event, data[:300])
                return
            if event == "status":
                continue
            r = json.loads(data)
            game.apply(r)
            table, key = r["src"], (r["src"], r["entity_index"])
            if table in events:
                fields = {k: v for k, v in r.items() if k in ("delta_type", "team", "disabled", "owner",
                                                              "koth_started", "koth_team")}
                if seen.get(key) != fields:
                    seen[key] = fields
                    print(w.clock_text(game.elapsed()), table, r["entity_index"], fields)
            now = game.special()
            if now != last:
                last = now
                print("  -> map shows:", now)
            if time.monotonic() - start > minutes * 60:
                return


def main():
    match_id = int(sys.argv[1])
    with w.open_url("/v1/matches/demo/schema") as response:
        schema = json.load(response)
    names = {t["name"]: [c["name"] for c in t["columns"]] for t in schema["tables"]}
    cols = w.pawn_columns(schema)
    print("columns:", cols)
    if not cols:
        return

    if sys.argv[2:] == ["watch"]:
        return watch(match_id, schema, cols)
    print("1) the website's own query")
    rows = collect(match_id, w.position_query(cols, w.objective_columns(schema), w.panel_columns(schema), w.trooper_columns(schema),
                                               w.zipline_columns(schema)))
    print("  rows by table:", dict(Counter(r["src"] for r in rows)))
    game = w.Game()
    for r in rows:
        game.apply(r)
    spots = game.positions()
    print("  heroes placed on the map:", len(spots), "of 12")
    print("  objective tables used:", list(w.objective_columns(schema)))
    print("  objectives placed:", dict(Counter(o["kind"] for o in game.objectives())))
    print("  zip-line columns:", w.zipline_columns(schema))
    if not w.zipline_columns(schema):
        print("   tables mentioning zip:", [t for t in names if "zip" in t.lower()], "| node columns:",
              [n for n in names.get(w.ZIPNODE, []) if "Team" in n or "cell" in n or "Lane" in n])
    nodes = game.ziplines()
    print(f"  zip-line rows: {sum(r['src'] == w.ZIPNODE for r in rows)}, nodes: {len(nodes)}, by team:",
          dict(Counter(n[2] for n in nodes)))
    print("   sample [x, y, team]:", nodes[::max(1, len(nodes) // 12)])
    print("  minion columns:", w.trooper_columns(schema))
    troop = [r for r in rows if r["src"] == w.TROOPER]
    span = (max(r["tick"] for r in rows) - min(r["tick"] for r in rows)) / 64 if rows else 0
    print(f"  minion rows: {len(troop)} of {len(rows)} rows over {span:.0f} game seconds; on the map: {len(game.minions())}")
    print("  player card columns:", w.panel_columns(schema))
    print("  player columns in the schema that mention health or items:",
          [n for n in names[w.CTRL] if any(k in n for k in ("Health", "Upgrade", "Name"))])
    for card in game.cards()[:3]:
        print("   card:", card)
    raw = [r for r in rows if r["src"] == w.CTRL and "items" in r]
    print("  player rows that carry items:", len(raw))
    if raw:
        print("   raw items value:", str(raw[-1]["items"])[:300])
    try:
        with w.open_url("/v1/assets/items") as response:
            listed = json.load(response)
        shop = w.item_info(listed)
        print(f"  item list: {len(listed)} entries, {len(shop)} shop items")
        held = [i for card in game.cards() for i in card["items"]]
        print("  held item ids found in the shop list:", sum(i in shop for i in held if isinstance(i, int)), "of", len(held))
        if listed and not shop:
            print("   fields of one entry:", sorted(listed[0]))
    except (SystemExit, OSError, ValueError) as e:
        print("  item list failed:", e)
    print("  walkers and shrines as received:")
    for table in (w.WALKER, w.SHRINE):
        count = sum(r["src"] == table for r in rows)
        seen = [(i, o) for (t, i), o in game.map_objects.items() if t == table]
        print(f"   {table}: {count} rows, {len(seen)} entities")
        for i, o in seen[:8]:
            print("    ", i, {k: v for k, v in o.items() if k not in ("src", "tick", "entity_index")})
    for s in spots:
        print("   ", s)
    for r in [r for r in rows if r["src"] == w.PAWN][:3]:
        print("  pawn row:", r)
    for r in [r for r in rows if r["src"] == w.CTRL][:2]:
        print("  player row:", r)


main()