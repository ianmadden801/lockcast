#!/usr/bin/env python3
"""LockCast: the win probability tracker as a website.

    python web.py                  # then open http://127.0.0.1:8000

Each watched match gets ONE upstream stream, shared by every viewer.
Set DEADLOCK_API_KEY on the server; it is never sent to browsers.
"""

import argparse
import json
import threading
import time
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import winprob

HERE = Path(__file__).parent
MAX_ROOMS = 5            # matches streamed at once
MAX_STARTS = 8           # new upstream streams per 10 minutes
MAX_VIEWERS = 200        # open browser connections, each uses a thread
IDLE_SECONDS = 60        # keep a stream this long after the last viewer leaves
KEEP_SECONDS = 600       # keep a finished match's graph this long
RETRIES = 3


class Room:
    """One match: its message history and the viewers waiting on it."""

    def __init__(self, match_id):
        self.match_id = match_id
        self.messages = []
        self.changed = threading.Condition()
        self.viewers = 0
        self.left_at = time.monotonic()
        self.finished_at = None

    def publish(self, kind, data):
        with self.changed:
            self.messages.append((kind, data))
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
        self.matches = (0.0, [])  # (fetched at, list)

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

        try:
            if not self.heroes:
                self.heroes = winprob.hero_names()
            for attempt in range(RETRIES + 1):
                try:
                    with winprob.open_url("/v1/matches/demo/live/query",
                                          {"match_id": room.match_id, "query": winprob.QUERY}) as response:
                        winprob.follow(watched(winprob.sse(response)), self.model, heroes=self.heroes,
                                       out=out, on_update=on_update,
                                       on_event=lambda data: room.publish("event", data))
                except SystemExit as e:  # open_url: HTTP error, retrying will not help
                    room.publish("problem", {"text": str(e)[:200]})
                    break
                except Exception as e:
                    print(f"match {room.match_id}: {type(e).__name__}: {e}")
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

    def active_matches(self):
        """Most watched live matches, cached so visitors do not multiply API calls."""
        with self.lock:
            fetched, matches = self.matches
            if time.monotonic() - fetched < 60:
                return matches
            try:
                with winprob.open_url("/v1/matches/active") as response:
                    found = json.load(response)
                found.sort(key=lambda m: m.get("spectators") or 0, reverse=True)
                matches = [{"match_id": m["match_id"], "mode": m.get("match_mode_parsed"),
                            "minutes": round((m.get("duration_s") or 0) / 60),
                            "spectators": m.get("spectators") or 0}
                           for m in found[:20] if m.get("match_id")]
            except (SystemExit, OSError, ValueError, KeyError, TypeError) as e:
                print(f"match list: {e}")
            self.matches = (time.monotonic(), matches)
            return matches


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
        elif self.path == "/api/matches":
            self.send(200, "application/json", json.dumps(self.hub.active_matches()).encode())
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
            sent = 0
            while True:
                with room.changed:
                    if sent == len(room.messages):
                        room.changed.wait(15)
                    batch = room.messages[sent:]
                sent += len(batch)
                for kind, data in batch:
                    self.emit(kind, data)
                    if kind == "done":
                        return
                if not batch:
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
