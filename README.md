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
