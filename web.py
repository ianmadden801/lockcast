#!/usr/bin/env python3
"""LockCast: the win probability tracker as a website.

    python web.py                  # then open http://127.0.0.1:8000

Each watched match gets ONE upstream stream, shared by every viewer.
Set DEADLOCK_API_KEY on the server; it is never sent to browsers.
"""

import argparse
import json
import os
import threading
import time
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import winprob

HERE = Path(__file__).parent
MAX_ROOMS = int(os.environ.get("LOCKCAST_MAX_ROOMS", 5))  # matches streamed at once
MAX_STARTS = 8           # new upstream streams per 10 minutes
MAX_VIEWERS = 200        # open browser connections, each uses a thread
IDLE_SECONDS = 60        # keep a stream this long after the last viewer leaves
KEEP_SECONDS = 600       # keep a finished match's graph this long
RETRIES = 3
KEEP_FRAMES = 240  # 30 seconds of map frames for viewers to catch up from
SHOW_MINIONS = os.environ.get("LOCKCAST_MINIONS", "1") != "0"  # the heaviest data
SHOW_MAP = os.environ.get("LOCKCAST_MAP", "1") != "0"


class Room:
    """One match: its message history and the viewers waiting on it."""

    def __init__(self, match_id):
        self.match_id = match_id
        self.messages = []
        self.frames = deque(maxlen=KEEP_FRAMES)  # (number, [game time, heroes])
        self.frame_count = 0
        self.roster = {}  # hero id -> name and team
        self.objectives = []
        self.cards = None  # [game time, player cards], at most one new set per game second
        self.minions = None  # [game time, minions], one set per game second
        self.ziplines = []  # [x, y, team] per zip-line node
        self.creeps = None  # [game time, jungle creeps], re-sent only when they change
        self.accounts = {}  # account id -> hero id, never sent to viewers
        self.ranks = {}  # hero id -> rank name and badge picture
        self.ranks_for = None  # the accounts last looked up
        self.ranks_at = 0.0
        self.special = None  # [game time, Rift and Urn state]
        self.changed = threading.Condition()
        self.viewers = 0
        self.left_at = time.monotonic()
        self.finished_at = None

    def publish(self, kind, data):
        with self.changed:
            self.messages.append((kind, data))
            self.changed.notify_all()

    def move(self, seconds, spots, objectives, names, cards, minions, ziplines, special,
             neutrals, clock=None):
        with self.changed:
            roster = {s["hero"]: {"name": names.get(s["hero"], str(s["hero"])), "team": s["team"]} for s in spots}
            if roster != self.roster:
                self.roster = roster
            if objectives != self.objectives:
                self.objectives = objectives
            if (self.cards is None or abs(seconds - self.cards[0]) >= 1) and (
                    self.cards is None or [{k: v for k, v in c.items() if k != "account"} for c in cards] != self.cards[1]):
                self.cards = [round(seconds, 3), [{k: v for k, v in c.items() if k != "account"} for c in cards]]
                self.accounts = {c["account"]: c["hero"] for c in cards if c.get("account")}
            if self.minions is None or abs(seconds - self.minions[0]) >= 1:
                self.minions = [round(seconds, 3), minions()]
                if (nodes := ziplines()) != self.ziplines:
                    self.ziplines = nodes
                creeps = neutrals()
                if self.creeps is None or creeps != self.creeps[1]:
                    self.creeps = [round(seconds, 3), creeps]
            if self.special is None or special != self.special[1]:
                self.special = [round(seconds, 3), special]
            self.frame_count += 1
            self.frames.append((self.frame_count, [round(seconds, 3), [
                [s["hero"], int(s["alive"]), s["x"], s["y"]] for s in spots],
                None if clock is None else round(clock, 2)]))  # match clock, for the map's timer
            self.changed.notify_all()

    def abandoned(self):
        with self.changed:
            return self.viewers == 0 and time.monotonic() - self.left_at > IDLE_SECONDS


class Hub:
    def __init__(self, model):
        self.model = model
        self.rooms = {}
        self.starts = deque()
        self.lock = threading.Lock()
        self.heroes = None
        self.columns = None  # position column names, looked up once
        self.objective_columns = {}
        self.panel_columns = {}
        self.trooper_columns = None
        self.zipline_columns = None
        self.neutral_columns = {}
        self.event_columns = {}
        self.items = None
        self.rank_tiers = None
        self.map = None
        self.icons = None
        self.matches = (0.0, [])  # (fetched at, list)
        self.matches_lock = threading.Lock()  # separate: building the list takes a while
        self.badges = {}  # account id -> (badge, looked up at)

    def join(self, match_id):
        """Return (room, None) with a viewer added, or (None, reason)."""
        with self.lock:
            now = time.monotonic()
            for key, room in list(self.rooms.items()):
                if room.finished_at and now - room.finished_at > KEEP_SECONDS:
                    del self.rooms[key]
            room = self.rooms.get(match_id)
            if room is None:
                while self.starts and now - self.starts[0] > 600:
                    self.starts.popleft()
                if sum(not r.finished_at for r in self.rooms.values()) >= MAX_ROOMS:
                    return None, "Too many matches are being tracked. Pick one already live or try later."
                if len(self.starts) >= MAX_STARTS:
                    return None, "Too many new matches just now. Try again in a few minutes."
                self.starts.append(now)
                room = self.rooms[match_id] = Room(match_id)
                threading.Thread(target=self.run, args=(room,), daemon=True).start()
            with room.changed:
                room.viewers += 1
            return room, None

    def leave(self, room):
        with room.changed:
            room.viewers -= 1
            room.left_at = time.monotonic()

    def fetch_json(self, path):
        try:
            with winprob.open_url(path) as response:
                return json.load(response)
        except (SystemExit, OSError, ValueError) as e:
            print(f"{path}: {e}")
            return None

    def look_up_ranks(self, room):
        """Fetch the players' ranks once per match, off the stream thread; retry a failure later."""
        accounts = dict(room.accounts)
        now = time.monotonic()
        if not accounts or accounts == room.ranks_for or now - room.ranks_at < 30:
            return
        room.ranks_for, room.ranks_at = accounts, now

        def fetch():
            if not self.rank_tiers:
                self.rank_tiers = self.fetch_json("/v1/assets/ranks")
            players = self.fetch_json("/v1/players/rank?account_ids=" + ",".join(map(str, sorted(accounts))))
            if players is None or not self.rank_tiers:
                room.ranks_for = None
                return
            with room.changed:
                room.ranks = winprob.rank_info(players, self.rank_tiers, accounts)

        threading.Thread(target=fetch, daemon=True).start()

    def queries(self):
        """Stream queries to try, richest first, ending with the one the model needs."""
        if SHOW_MAP and not self.columns:
            schema = self.fetch_json("/v1/matches/demo/schema")
            self.columns = schema and winprob.pawn_columns(schema)
            if self.columns:
                self.objective_columns = winprob.objective_columns(schema)
                self.panel_columns = winprob.panel_columns(schema)
                self.trooper_columns = winprob.trooper_columns(schema) if SHOW_MINIONS else None
                self.zipline_columns = winprob.zipline_columns(schema)
                self.neutral_columns = winprob.neutral_columns(schema)
                if absent_camps := set(winprob.NEUTRALS) - set(self.neutral_columns):
                    print("camp data missing from:", ", ".join(sorted(absent_camps)))
                self.event_columns = winprob.event_columns(schema)
                absent = set(winprob._EVENT_FIELDS) - set(self.event_columns)
                if absent:
                    print("Rift/Urn data missing from:", ", ".join(sorted(absent)))
                if not self.zipline_columns:
                    print("zip-line ownership not on the map: columns not found")
                if SHOW_MINIONS and not self.trooper_columns:
                    print("minions not on the map: columns not found")
                absent = [n for k, n in winprob._PANEL if k not in self.panel_columns]
                if absent:
                    print("player cards are missing:", ", ".join(absent))
                missing = set(winprob.OBJECTIVES) - set(self.objective_columns)
                if missing:
                    print("objectives not on the map:", ", ".join(sorted(missing)))
            if schema and not self.columns:
                print("map disabled: position columns not found in the schema")
        if not self.columns:
            return [winprob.QUERY]
        full = winprob.position_query(self.columns, self.objective_columns, self.panel_columns)
        basic = winprob.position_query(self.columns, self.objective_columns)
        found = [full, basic, winprob.QUERY]
        if self.trooper_columns or self.zipline_columns:
            found.insert(0, winprob.position_query(self.columns, self.objective_columns, self.panel_columns,
                                                   self.trooper_columns, self.zipline_columns))
        if self.event_columns:
            found.insert(0, winprob.position_query(self.columns, self.objective_columns, self.panel_columns,
                                                   self.trooper_columns, self.zipline_columns,
                                                   self.event_columns))
        if self.neutral_columns:
            found.insert(0, winprob.position_query(self.columns, self.objective_columns, self.panel_columns,
                                                   self.trooper_columns, self.zipline_columns,
                                                   self.event_columns, self.neutral_columns))
        return list(dict.fromkeys(found))  # drop repeats, keep the order

    def map_info(self):
        if not self.map:
            data = self.fetch_json("/v1/assets/map") or {}
            image = data.get("images", {})
            if data.get("radius"):
                self.map = {"radius": data["radius"], "image": image.get("mid") or image.get("minimap"),
                            "ziplines": winprob.zipline_curves(data.get("zipline_paths")),
                            "camps": winprob.camp_spots(data.get("neutral_camps"))}
        if not self.icons:
            self.icons = winprob.hero_icons(self.fetch_json("/v1/assets/heroes") or [])
        if not self.items:
            self.items = winprob.item_info(self.fetch_json("/v1/assets/items") or [])
        return {**self.map, "icons": self.icons, "items": self.items} if self.map else {}

    def run(self, room):
        """Follow the match, reconnecting a few times if the stream drops."""
        latest = float("-inf")
        ended = False

        def on_update(data):
            nonlocal latest
            # After a reconnect, do not draw backwards over what viewers have.
            if data["seconds"] is not None and data["seconds"] > latest:
                latest = data["seconds"]
                room.publish("update", data)

        def out(line):
            nonlocal ended
            ended = ended or line == "Broadcast ended."

        def watched(events):
            for event in events:
                if room.abandoned():
                    return
                yield event

        def on_positions(spots, objectives, seconds, cards, minions, ziplines, special, neutrals, clock):
            room.move(seconds, spots, objectives, self.heroes, cards, minions, ziplines, special, neutrals, clock)
            self.look_up_ranks(room)

        try:
            if not self.heroes:
                self.heroes = winprob.hero_names()
            queries = self.queries()
            query = queries.pop(0)
            for attempt in range(RETRIES + 1):
                try:
                    with winprob.open_url("/v1/matches/demo/live/query",
                                          {"match_id": room.match_id, "query": query}) as response:
                        winprob.follow(watched(winprob.sse(response)), self.model, heroes=self.heroes,
                                       out=out, on_update=on_update,
                                       on_event=lambda data: room.publish("event", data),
                                       on_positions=on_positions)
                except SystemExit as e:  # open_url: HTTP error, retrying will not help
                    if queries and latest == float("-inf"):
                        print(f"match {room.match_id}: query refused, trying a simpler one: {e}")
                        query = queries.pop(0)
                        continue
                    room.publish("problem", {"text": str(e)[:200]})
                    break
                except Exception as e:
                    print(f"match {room.match_id}: {type(e).__name__}: {e}")
                    # A query error before any result: carry on without the map.
                    if queries and isinstance(e, RuntimeError) and latest == float("-inf"):
                        query = queries.pop(0)
                if ended or room.abandoned() or attempt == RETRIES:
                    break
                room.publish("notice", {"text": "Stream dropped, reconnecting..."})
                time.sleep(5 * (attempt + 1))
        finally:
            room.publish("done", {"text": "Match ended." if ended else "Tracking stopped."})
            with self.lock:
                room.finished_at = time.monotonic()
                if room.abandoned():
                    self.rooms.pop(room.match_id, None)

    def player_badges(self, accounts):
        """{account id: rank badge}, remembered for half an hour to go easy on the API."""
        now = time.monotonic()
        self.badges = {a: v for a, v in self.badges.items() if now - v[1] < 1800}
        wanted = sorted(set(accounts) - set(self.badges))
        for start in range(0, len(wanted), 500):
            batch = wanted[start:start + 500]
            found = self.fetch_json("/v1/players/rank?account_ids=" + ",".join(map(str, batch)))
            if found is None:
                break
            got = {p.get("account_id"): p.get("badge") or 0 for p in found}
            self.badges.update({a: (got.get(a, 0), now) for a in batch})
        return {a: v[0] for a, v in self.badges.items()}

    def build_matches(self):
        """Previews of the most watched ranked matches, or None if the list did not load."""
        active = self.fetch_json("/v1/matches/active")
        if active is None:
            return None
        top = winprob.top_matches(active)
        badges = self.player_badges(p["account_id"] for m in top for p in m.get("players") or []
                                    if p.get("account_id"))
        if not self.heroes:
            self.heroes = winprob.hero_names()
        if not self.icons:
            self.icons = winprob.hero_icons(self.fetch_json("/v1/assets/heroes") or [])
        if not self.rank_tiers:
            self.rank_tiers = self.fetch_json("/v1/assets/ranks")
        accounts = sorted({p["account_id"] for m in top for p in m.get("players") or []
                           if p.get("account_id")})
        profiles = accounts and self.fetch_json(
            "/v1/players/steam?account_ids=" + ",".join(map(str, accounts)))
        names = {p.get("account_id"): p.get("personaname") for p in profiles or []}

        def player(p):
            hero = p.get("hero_id")
            return {"hero": self.heroes.get(hero, ""), "icon": self.icons.get(hero),
                    "name": names.get(p.get("account_id"))}

        return [{"match_id": m["match_id"], "seconds": m.get("duration_s") or 0, "start": m.get("start_time"),
                 "spectators": m.get("spectators") or 0,
                 "souls": [m.get("net_worth_team_0"), m.get("net_worth_team_1")],
                 "rank": winprob.step_rank(winprob.average_step(m, badges), self.rank_tiers),
                 "teams": [[player(p) for p in m.get("players") or [] if p.get("team") == team]
                           for team in (0, 1)]}  # Hidden King, Archmother
                for m in top]

    def active_matches(self):
        """The most watched ranked matches, cached so visitors do not multiply API calls."""
        with self.matches_lock:
            fetched, matches = self.matches
            if not fetched or time.monotonic() - fetched >= 60:
                try:
                    found = self.build_matches()
                except (ValueError, KeyError, TypeError, AttributeError) as e:
                    print(f"match list: {type(e).__name__}: {e}")
                    found = None
                if found is not None:
                    matches, fetched = found, time.monotonic()
                    self.matches = (fetched, matches)
                else:  # keep the old list and try again in a few seconds
                    fetched = fetched or time.monotonic()
                    self.matches = (time.monotonic() - 50, matches)
            age = max(0, time.monotonic() - fetched)
            return [{**m, "seconds": winprob.match_seconds(m, time.time(), age)} for m in matches]


class Handler(BaseHTTPRequestHandler):
    hub = None
    slots = threading.BoundedSemaphore(MAX_VIEWERS)

    def send(self, status, content_type, body):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/":
            self.send(200, "text/html; charset=utf-8", (HERE / "index.html").read_bytes())
        elif self.path == "/ValveOccult-SemiBold.woff2" and (HERE / self.path[1:]).is_file():
            self.send(200, "font/woff2", (HERE / self.path[1:]).read_bytes())
        elif self.path == "/api/matches":
            self.send(200, "application/json", json.dumps(self.hub.active_matches()).encode())
        elif self.path == "/api/map":
            self.send(200, "application/json", json.dumps(self.hub.map_info()).encode())
        elif self.path.startswith("/api/watch/"):
            match_id = self.path.removeprefix("/api/watch/")
            if not (match_id.isascii() and match_id.isdigit() and len(match_id) <= 12):
                self.send(400, "text/plain", b"bad match id")
            elif not self.slots.acquire(blocking=False):
                self.send(503, "text/plain", b"server is full")
            else:
                try:
                    self.watch(int(match_id))
                finally:
                    self.slots.release()
        else:
            self.send(404, "text/plain", b"not found")

    def emit(self, kind, data):
        self.wfile.write(f"event: {kind}\ndata: {json.dumps(data)}\n\n".encode())

    def watch(self, match_id):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("X-Accel-Buffering", "no")  # stop nginx holding events back
        self.end_headers()
        room, reason = self.hub.join(match_id)
        try:
            if room is None:
                self.emit("done", {"text": reason})
                return
            self.emit("reset", {})  # the history is replayed on every connect
            sent = seen = 0
            roster = objectives = cards = minions = ziplines = special = creeps = ranks = None
            while True:
                with room.changed:
                    if sent == len(room.messages) and seen == room.frame_count:
                        room.changed.wait(15)
                    batch = room.messages[sent:]
                    frames = [frame for number, frame in room.frames if number > seen]
                    new_roster, new_objectives, new_cards = room.roster, room.objectives, room.cards
                    new_minions, new_ziplines = room.minions, room.ziplines
                    new_special = room.special
                    new_creeps = room.creeps
                    new_ranks = room.ranks
                    seen = room.frame_count
                sent += len(batch)
                moved = bool(frames)
                if moved:
                    if new_roster != roster:
                        roster = new_roster
                        self.emit("roster", roster)
                    if new_objectives != objectives:
                        objectives = new_objectives
                        self.emit("objectives", objectives)
                    if new_cards is not cards:
                        cards = new_cards
                        self.emit("cards", cards)
                    if new_minions is not minions:
                        minions = new_minions
                        self.emit("minions", minions)
                    if new_ziplines is not ziplines:
                        ziplines = new_ziplines
                        self.emit("ziplines", ziplines)
                    if new_special is not special:
                        special = new_special
                        self.emit("special", special)
                    if new_creeps is not creeps:
                        creeps = new_creeps
                        self.emit("camps", creeps)
                    if new_ranks is not ranks:
                        ranks = new_ranks
                        self.emit("ranks", ranks)
                    self.emit("frames", frames)
                for kind, data in batch:
                    self.emit(kind, data)
                    if kind == "done":
                        return
                if not batch and not moved:
                    self.wfile.write(b": keepalive\n\n")
                self.wfile.flush()
        except (BrokenPipeError, ConnectionError):
            pass
        finally:
            if room:
                self.hub.leave(room)

    def log_message(self, *args):
        pass


def make_server(host, port):
    model = json.loads((HERE / "model.json").read_text(encoding="utf-8"))
    Handler.hub = Hub(model)
    return ThreadingHTTPServer((host, port), Handler)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    args = parser.parse_args()
    server = make_server(args.host, args.port)
    print(f"LockCast running at http://{args.host}:{args.port}  (Ctrl+C to stop)")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()