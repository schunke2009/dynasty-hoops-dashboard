---
name: wire-watch
description: Find unrostered players having a big game right now in a Yahoo fantasy basketball league (default Hoops 16 Team Dynasty). Use when asked who is popping on the wire, for live waiver targets, or to run the wire watcher.
---

# Wire watch

Answers "who is going off tonight that nobody owns?" for a Yahoo league.

The Yahoo Trade Bot connection only exposes **rostered** players, so the wire
is computed: everyone in today's ESPN box scores minus every rostered player.
You supply the rosters through the connection; `tools/wire_watch.py` does the
rest.

## Steps

1. **Check the roster cache.** Read `fetched_at` in `tools/wire_rosters.json`.
   Refresh it if it is missing, older than ~12 hours, for a different league,
   or the user says a pickup or trade just happened.
2. **Refresh (only when needed).** Call `mcp__Yahoo_Trade_Bot__league_rosters`
   with `league` set and `team` = each team id `1`..`16` (parallel calls; add
   `refresh: true` only if the user reports a very recent move, since it costs
   about a minute per call). Rewrite `tools/wire_rosters.json` as:

   ```json
   {"league": "Hoops 16 Team Dynasty", "league_id": "223886",
    "as_of": "<as_of from the response>", "fetched_at": "<date -u +%FT%TZ>",
    "teams": [{"team_id": "1", "name": "...", "mine": true,
               "players": [{"name": "...", "nba": "PHI", "positions": "PG",
                            "value": 5062.2, "status": "O"}]}]}
   ```

   Copy player names verbatim, diacritics and apostrophes included: the name is
   the join key. `mine` is true only for the user's team (see `list_leagues`).
3. **Run it.** `python3 tools/wire_watch.py` (add `--live-only` when the user
   only cares about games in progress; `--top N` for a longer list).
4. **Report.** Lead with the one best pickup and why, then up to three
   runners-up. For each: the line, the pace, how it compares to his season
   norm, and anything that discounts it (garbage time, foul trouble, a starter
   who is out). Say plainly when nobody clears the bar. Mention the roster
   cache age if it is over a few hours old.

## Reading the output

- `POPPING` / `HEATING UP` come from fantasy points now and projected to a full
  game. `(breakout: N x season norm)` is the signal worth a claim;
  `(this is just who he is)` means a steady player the league is ignoring.
- Fantasy points here are a ranking aid (pts 1, reb 1.2, ast 1.5, stl/blk 3,
  to -1). Judge category fit from the raw line.
- "Left out as probably rostered" lists players whose name nearly matches a
  rostered one. Check those before telling the user someone is available.
- A player traded or signed since the cache was built can show up wrongly.
  Before recommending a claim, confirm with
  `mcp__Yahoo_Trade_Bot__search_players` that the name returns no owner.

## Unattended alerts

`.github/workflows/wire-watch.yml` runs `tools/wire_watch.py --watch` on
GitHub: one poll a minute while games are live, one alert per player per night
at 15 points, a 10-5-5 line, 28 minutes (or a pace for 32 after halftime) or
28 fantasy points (repo variables `WIRE_ALERT_POINTS`, `WIRE_ALERT_LINE`,
`WIRE_ALERT_MINUTES`, `WIRE_ALERT_FP`). GitHub's cron is too unreliable to start it, so a push of
`tools/wire_rosters.json` to `main` (the daily "Refresh wire rosters" task) is
what starts each night's watcher; it then re-dispatches itself until the slate
is final. It reads the committed roster cache, so after refreshing the
cache, commit and get it onto the default branch or the alerts keep using the
old one.

## Requirements

The session's network must allow `site.api.espn.com`. Adding a player is done
by the user in the Yahoo app; the connection cannot make waiver claims.
