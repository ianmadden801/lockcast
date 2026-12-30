# Deadlock live win probability

Needs Python 3.10+. No packages to install.

    python ui.py [MATCH_ID]            # small always-on-top window
    python winprob.py --list
    python winprob.py MATCH_ID --csv game.csv
    python -m unittest test_winprob

Optional: set `DEADLOCK_API_KEY` for higher spectate limits
(without one, 6 new matches per hour per IP).

## What it reads

One live SQL stream: player controllers (hero, net worth, level, alive),
Walkers, Shrines and the game clock. The model is the GLM v1.0.0 from
pnxenopoulos/deadlock-win-prob, copied into `model.json`.

## Limits

- Run against live matches in the terminal; the window has not been viewed on a real screen.
- The broadcast is delayed relative to the actual game.
- The model was trained on Ranked matches in the Normal game mode.
- It was trained on post-match stat records, not on live broadcasts, so
  calibration on live data is untested.
- It ignores items, positions, Guardians, the Patron and Mid Boss.

## Website

    python web.py                      # http://127.0.0.1:8000

`web.py` serves `index.html` and shares one upstream stream per match. Before
putting it online: set `DEADLOCK_API_KEY`, run it behind a reverse proxy that
provides HTTPS (with response buffering off), and ask the deadlock-api
maintainers whether public use is OK.

## Map

The website draws a 2D map of heroes and objectives (with health), sampled 8 times per game
second and replayed a few seconds behind so it moves smoothly. Positions are as delayed as the rest of the data. If the position
columns are missing or the API refuses the extra query, the map stays off and
the win probability works as before. Set `LOCKCAST_MAP=0` to turn the map off
(it adds traffic), and `LOCKCAST_MAX_ROOMS` to limit how many matches are
tracked at once. The terminal and Tkinter versions have no map.

Lane minions are the heaviest part of the stream. Set `LOCKCAST_MINIONS=0` to
leave them out, especially on a small server.

## Possible future features

- Show your own and your friends' live games. Without bots, the match ID only comes
  from the game's console log (`-condebug`), read by a small helper each person would
  download. Parked for now: not sure a download should be needed to use the feature.

## Later, if performance becomes a problem

- `web.py` re-sends the whole objective list whenever any health value changes,
  up to 8 times a second in a fight. Cap it to once per game second; hero
  movement is sent separately and stays smooth.