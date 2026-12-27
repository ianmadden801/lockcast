#!/usr/bin/env python3
"""Small always-on-top window for winprob.py:  python ui.py [MATCH_ID]"""

import json
import queue
import sys
import threading
import time
import tkinter as tk

import winprob

BG, PANEL, TEXT, MUTED = "#14161a", "#1f2229", "#f2f2f2", "#8b909c"
KING, ARCH, WARN = "#e8a838", "#4c93f0", "#ff6b5e"
WIDTH = 340
HEIGHT = 140  # graph
LEFT, RIGHT, TOP, BOTTOM = 30, 8, 8, 18  # graph margins


def place(seconds, prob, start, end):
    """Graph pixel for a match time and Archmother probability."""
    x = LEFT + (seconds - start) / (end - start) * (WIDTH - LEFT - RIGHT)
    y = TOP + (1 - prob) * (HEIGHT - TOP - BOTTOM)
    return x, y


def prob_at(history, seconds):
    """Probability on the graph line at a time, interpolating between points."""
    before = history[0]
    for point in history:
        if point[0] >= seconds:
            if point[0] == before[0]:
                return point[1]
            share = max(0.0, (seconds - before[0]) / (point[0] - before[0]))
            return before[1] + share * (point[1] - before[1])
        before = point
    return before[1]


class App:
    def __init__(self, root, match_id=None):
        self.root = root
        self.messages = queue.Queue()
        self.generation = 0  # bumped on each connect so old streams stop
        self.updated = None
        self.events = []
        self.history = []  # (match seconds, P(Archmother))
        self.markers = []  # events with a known match time
        self.model = json.loads(winprob.Path(winprob.__file__).with_name("model.json")
                                .read_text(encoding="utf-8"))

        root.title("Deadlock win probability")
        root.configure(bg=BG, padx=12, pady=8)
        root.attributes("-topmost", True)
        root.resizable(False, False)

        def label(parent, size, color=TEXT, bold=False, **kw):
            font = ("Segoe UI", size, "bold" if bold else "normal")
            return tk.Label(parent, bg=parent["bg"], fg=color, font=font, **kw)

        self.clock = label(root, 30, bold=True, text="--:--")
        self.clock.pack()
        self.age = label(root, 9, MUTED, text="match time of last calculation")
        self.age.pack()

        row = tk.Frame(root, bg=BG)
        row.pack(fill="x", pady=(8, 0))
        row.columnconfigure((0, 1), weight=1, uniform="side")
        self.king_pct = label(row, 26, KING, True, text="--")
        self.arch_pct = label(row, 26, ARCH, True, text="--")
        self.king_pct.grid(row=0, column=0, sticky="w")
        self.arch_pct.grid(row=0, column=1, sticky="e")
        label(row, 9, KING, text="Hidden King").grid(row=1, column=0, sticky="w")
        label(row, 9, ARCH, text="Archmother").grid(row=1, column=1, sticky="e")

        self.bar = tk.Canvas(root, width=WIDTH, height=12, bg=PANEL, highlightthickness=0)
        self.bar.pack(pady=(6, 6))
        self.summary = label(root, 11, text="")
        self.summary.pack()
        self.graph = tk.Canvas(root, width=WIDTH, height=HEIGHT, bg=PANEL,
                               highlightthickness=0)
        self.graph.pack(pady=(8, 0))
        self.graph.bind("<Motion>", self.hover)
        self.graph.bind("<Leave>", lambda _: self.graph.delete("tip"))
        label(root, 8, MUTED, text="\u25cf kill   \u25a0 Walker   \u25c6 Shrine   "
              "(colour: team that scored it)").pack()
        self.feed = label(root, 9, MUTED, justify="left", anchor="nw", height=4, width=46)
        self.feed.pack(fill="x", pady=(6, 4))

        controls = tk.Frame(root, bg=BG)
        controls.pack(fill="x")
        self.entry = tk.Entry(controls, bg=PANEL, fg=TEXT, insertbackground=TEXT,
                              relief="flat", font=("Segoe UI", 10), width=14)
        self.entry.pack(side="left", ipady=3)
        self.entry.bind("<Return>", lambda _: self.connect())
        tk.Button(controls, text="Connect", command=self.connect, bg=PANEL, fg=TEXT,
                  relief="flat", activebackground=MUTED).pack(side="left", padx=6)
        self.status = label(root, 9, MUTED, text="Enter a match ID", wraplength=WIDTH)
        self.status.pack(anchor="w", pady=(4, 0))

        if match_id:
            self.entry.insert(0, match_id)
            self.connect()
        self.poll()

    def connect(self):
        text = self.entry.get().strip()
        if not text.isdigit():
            self.status.config(text="A match ID is a number", fg=WARN)
            return
        self.generation += 1
        self.updated, self.events = None, []
        self.history, self.markers = [], []
        self.graph.delete("all")
        self.clock.config(text="--:--")
        self.king_pct.config(text="--")
        self.arch_pct.config(text="--")
        self.bar.delete("all")
        self.summary.config(text="")
        self.feed.config(text="")
        self.status.config(text="Connecting...", fg=MUTED)
        threading.Thread(target=self.stream, args=(int(text), self.generation),
                         daemon=True).start()

    def stream(self, match_id, generation):
        """Runs off the UI thread. Only talks to the window through the queue."""
        def send(kind, value):
            self.messages.put((generation, kind, value))

        def current(events):
            for event in events:
                if generation != self.generation:
                    return
                yield event

        try:
            heroes = winprob.hero_names()
            with winprob.open_url("/v1/matches/demo/live/query",
                                  {"match_id": match_id, "query": winprob.QUERY}) as response:
                winprob.follow(current(winprob.sse(response)), self.model, interval=2,
                               heroes=heroes, out=lambda line: send("line", line),
                               on_update=lambda data: send("update", data),
                               on_event=lambda data: send("event", data))
            send("error", "Stream closed")
        except SystemExit as e:  # open_url reports HTTP errors this way
            send("error", str(e))
        except Exception as e:  # show it in the window, not a hidden thread trace
            send("error", f"{type(e).__name__}: {e}")

    def show(self, data):
        arch = data["archmother"]
        self.updated = time.monotonic()
        self.clock.config(text=data["clock"])
        self.king_pct.config(text=f"{1 - arch:.0%}")
        self.arch_pct.config(text=f"{arch:.0%}")
        split = WIDTH * (1 - arch)
        self.bar.delete("all")
        self.bar.create_rectangle(0, 0, split, 12, fill=KING, width=0)
        self.bar.create_rectangle(split, 0, WIDTH, 12, fill=ARCH, width=0)
        self.bar.create_line(WIDTH / 2, 0, WIDTH / 2, 12, fill=TEXT)
        souls = data["souls"]
        leader = "Souls even" if not souls else (
            f"{'Archmother' if souls > 0 else 'Hidden King'} +{abs(souls) / 1000:.1f}k souls")
        self.summary.config(
            text=f"{leader}   |   alive {data['alive_king']} v {data['alive_archmother']}",
            fg=TEXT if not souls else ARCH if souls > 0 else KING)
        self.status.config(text="Live", fg=MUTED)
        if data["seconds"] is not None:
            self.history.append((data["seconds"], arch))
            self.draw()

    def span(self):
        start = self.history[0][0]
        return start, max(self.history[-1][0], start + 300)  # at least 5 minutes wide

    def draw(self):
        g = self.graph
        g.delete("all")
        start, end = self.span()
        for prob, name, color in ((1, "100", ARCH), (0.5, "50", MUTED), (0, "100", KING)):
            _, y = place(start, prob, start, end)
            g.create_line(LEFT, y, WIDTH - RIGHT, y, fill="#3a3e48", dash=(2, 3))
            g.create_text(LEFT - 4, y, text=name, anchor="e", fill=color, font=("Segoe UI", 8))
        for seconds, anchor, x in ((start, "w", LEFT), (end, "e", WIDTH - RIGHT)):
            g.create_text(x, HEIGHT - 8, text=winprob.clock_text(seconds), anchor=anchor,
                          fill=MUTED, font=("Segoe UI", 8))
        # Blue while Archmother is ahead, amber while Hidden King is.
        for (t0, p0), (t1, p1) in zip(self.history, self.history[1:]):
            g.create_line(*place(t0, p0, start, end), *place(t1, p1, start, end),
                          fill=ARCH if p0 + p1 >= 1 else KING, width=2)
        for marker in self.markers:
            if marker["seconds"] < start:
                continue
            x, y = place(marker["seconds"], prob_at(self.history, marker["seconds"]), start, end)
            x = min(x, WIDTH - RIGHT)  # events can be slightly newer than the line
            color = KING if marker["team"] == winprob.ARCHMOTHER else ARCH
            box = (x - 4, y - 4, x + 4, y + 4)
            if marker["kind"] == "death":
                g.create_oval(*box, fill=color, outline=BG)
            elif marker["kind"] == "Walker":
                g.create_rectangle(*box, fill=color, outline=TEXT)
            else:
                g.create_polygon(x, y - 6, x + 6, y, x, y + 6, x - 6, y,
                                 fill=color, outline=TEXT)
            marker["x"] = x

    def hover(self, mouse):
        """List the events under the mouse."""
        self.graph.delete("tip")
        near = [m["text"] for m in self.markers if "x" in m and abs(m["x"] - mouse.x) <= 5]
        if not near:
            return
        tip = self.graph.create_text(WIDTH / 2, TOP, text="\n".join(near[-6:]), anchor="n",
                                     fill=TEXT, font=("Segoe UI", 8), tags="tip")
        back = self.graph.create_rectangle(self.graph.bbox(tip), fill=BG, outline=MUTED,
                                           tags="tip")
        self.graph.tag_lower(back, tip)

    def poll(self):
        while not self.messages.empty():
            generation, kind, value = self.messages.get()
            if generation != self.generation:
                continue
            if kind == "update":
                self.show(value)
            elif kind == "event":
                self.events = [value["text"], *self.events][:4]
                self.feed.config(text="\n".join(self.events))
                if value["seconds"] is not None:
                    self.markers.append(value)
                    if self.history:
                        self.draw()
            elif kind == "error":
                self.status.config(text=value[:200], fg=WARN)
                self.updated = None
            elif kind == "line" and not value[:1].isdigit() and not value.startswith(("-", " ")):
                self.status.config(text=value[:200], fg=MUTED)  # relay status messages
        if self.updated is not None:
            age = time.monotonic() - self.updated
            self.age.config(text=f"match time of last calculation, {age:.0f}s ago",
                            fg=WARN if age > 15 else MUTED)
        else:
            self.age.config(text="match time of last calculation", fg=MUTED)
        self.root.after(200, self.poll)


def main():
    root = tk.Tk()
    App(root, sys.argv[1] if len(sys.argv) > 1 else None)
    root.mainloop()


if __name__ == "__main__":
    main()
