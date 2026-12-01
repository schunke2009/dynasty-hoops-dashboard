#!/usr/bin/env python3
"""Who is popping tonight that nobody in the league owns?

Reads today's NBA box scores from ESPN, subtracts every rostered player in the
league (tools/wire_rosters.json, cached from the Yahoo Trade Bot connection),
and ranks whoever is left by how loud their night is.

The Yahoo connection only knows rostered players, so "on the wire" is computed
as "appears in a box score and is on none of the 16 rosters". That makes the
roster cache the thing to keep fresh: a stale cache shows yesterday's pickup as
still available.

Stdlib only. Typical use:

    python3 tools/wire_watch.py                 # live + finished games today
    python3 tools/wire_watch.py --live-only     # only games in progress
    python3 tools/wire_watch.py --json out.json # machine-readable copy
    python3 tools/wire_watch.py --watch         # poll all night, push alerts

--watch is what the GitHub workflow runs: it polls every minute while games
are live and fires one alert per player per night the moment an unrostered
player trips any of these (see alert_reasons):

    15+ points                        --alert-points
    an all-around 10-5-5 line or more --alert-line   (13-6-6 qualifies)
    28+ minutes, or on pace for 32+   --alert-minutes
    28+ fantasy points                --alert-fp     (catches stocks nights)
"""

import argparse
import difflib
import json
import os
import re
import sys
import time
import unicodedata
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_ROSTERS = os.path.join(HERE, "wire_rosters.json")
DEFAULT_VALUES = os.path.join(HERE, "..", "values.json")

ESPN = "https://site.api.espn.com/apis"
SCOREBOARD = ESPN + "/site/v2/sports/basketball/nba/scoreboard"
SUMMARY = ESPN + "/site/v2/sports/basketball/nba/summary?event={}"
OVERVIEW = ESPN + "/common/v3/sports/basketball/nba/athletes/{}/overview"

# Fantasy-point weights (Yahoo-default-ish). Used only to rank a box score
# line; in a category league read the raw line next to it.
W = {"pts": 1.0, "reb": 1.2, "ast": 1.5, "stl": 3.0, "blk": 3.0, "tov": -1.0}

REG_MINUTES = 48.0
MIN_MINUTES = 8          # ignore cameo lines
MIN_ELAPSED = 0.25       # don't project a full game off less than a quarter
STALE_HOURS = 12

# ESPN and Yahoo disagree on a handful of team codes.
TEAM_ALIASES = {
    "GS": "GSW", "SA": "SAS", "NO": "NOP", "NY": "NYK", "UTAH": "UTA",
    "WSH": "WAS", "PHO": "PHX", "BK": "BKN", "BRK": "BKN", "CHO": "CHA",
}
SUFFIXES = {"jr", "sr", "ii", "iii", "iv", "v"}


def norm_name(name):
    """'Luka Dončić' / 'Kel'el Ware' / 'Trey Murphy III' -> comparable keys."""
    s = unicodedata.normalize("NFKD", name)
    s = "".join(c for c in s if not unicodedata.combining(c)).lower()
    s = re.sub(r"[^a-z0-9 ]", "", s.replace("-", " "))
    return " ".join(p for p in s.split() if p not in SUFFIXES)


def norm_team(code):
    code = (code or "").upper()
    return TEAM_ALIASES.get(code, code)


def fetch_json(url, timeout=25):
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r)


def num(x):
    try:
        return float(str(x).replace("+", ""))
    except ValueError:
        return 0.0


def made_att(x):
    a, _, b = str(x).partition("-")
    return num(a), num(b)


def fantasy_points(line):
    return sum(line[k] * w for k, w in W.items())


# ----------------------------------------------------------------- rosters

def load_rosters(path):
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    owned = {}
    for team in data["teams"]:
        for p in team["players"]:
            owned[norm_name(p["name"])] = {
                "name": p["name"], "owner": team["name"],
                "nba": norm_team(p.get("nba")), "mine": bool(team.get("mine")),
            }
    return data, owned


def roster_age_hours(data):
    try:
        t = datetime.fromisoformat(data["fetched_at"].replace("Z", "+00:00"))
    except (KeyError, ValueError):
        return None
    return (datetime.now(timezone.utc) - t).total_seconds() / 3600


def find_owner(name, team, owned):
    """Return (owner_record, how). how is 'exact', 'fuzzy' or None."""
    key = norm_name(name)
    if key in owned:
        return owned[key], "exact"
    parts = key.split()
    if not parts:
        return None, None
    # Same NBA team, same last name, same first initial: 'Nic'/'Nicolas' etc.
    for k, rec in owned.items():
        kp = k.split()
        if (rec["nba"] == team and kp and kp[-1] == parts[-1]
                and kp[0][:1] == parts[0][:1]):
            return rec, "fuzzy"
    close = difflib.get_close_matches(key, list(owned), n=1, cutoff=0.9)
    if close:
        return owned[close[0]], "fuzzy"
    return None, None


# --------------------------------------------------------------- box scores

def game_fraction(period, clock_seconds):
    """Share of a regulation game already played (can exceed 1 in OT)."""
    if period <= 0:
        return 0.0
    if period <= 4:
        return ((period - 1) * 12 + (12 - clock_seconds / 60.0)) / REG_MINUTES
    return 1.0 + ((period - 5) * 5 + (5 - clock_seconds / 60.0)) / REG_MINUTES


def parse_game(event):
    comp = event["competitions"][0]
    status = event["status"]
    teams = {c["homeAway"]: c for c in comp["competitors"]}
    return {
        "id": event["id"],
        "state": status["type"]["state"],          # pre | in | post
        "detail": status["type"]["shortDetail"],
        "period": int(status.get("period") or 0),
        "clock": float(status.get("clock") or 0),
        "away": norm_team(teams["away"]["team"]["abbreviation"]),
        "home": norm_team(teams["home"]["team"]["abbreviation"]),
        "away_score": int(num(teams["away"].get("score") or 0)),
        "home_score": int(num(teams["home"].get("score") or 0)),
    }


def parse_box(summary, game):
    out = []
    for side in summary.get("boxscore", {}).get("players", []):
        team = norm_team(side["team"]["abbreviation"])
        for block in side.get("statistics", []):
            idx = {k: i for i, k in enumerate(block.get("names", []))}
            for a in block.get("athletes", []):
                s = a.get("stats") or []
                if a.get("didNotPlay") or len(s) < len(idx):
                    continue

                def g(k):
                    return s[idx[k]] if k in idx else "0"

                fgm, fga = made_att(g("FG"))
                tpm, tpa = made_att(g("3PT"))
                ftm, fta = made_att(g("FT"))
                line = {
                    "min": num(g("MIN")), "pts": num(g("PTS")),
                    "reb": num(g("REB")), "ast": num(g("AST")),
                    "stl": num(g("STL")), "blk": num(g("BLK")),
                    "tov": num(g("TO")), "pf": num(g("PF")),
                    "fgm": fgm, "fga": fga, "tpm": tpm, "tpa": tpa,
                    "ftm": ftm, "fta": fta, "pm": num(g("+/-")),
                }
                out.append({
                    "espn_id": a["athlete"]["id"],
                    "name": a["athlete"]["displayName"],
                    "pos": (a["athlete"].get("position") or {}).get("abbreviation", ""),
                    "team": team,
                    "opp": game["home"] if team == game["away"] else game["away"],
                    "starter": bool(a.get("starter")),
                    "on_court": bool(a.get("active")) and game["state"] == "in",
                    "game": game,
                    "line": line,
                })
    return out


def season_baseline(espn_id):
    """Season per-game averages, or None if ESPN has nothing useful."""
    try:
        stats = fetch_json(OVERVIEW.format(espn_id))["statistics"]
    except (urllib.error.URLError, KeyError, ValueError, TimeoutError):
        return None
    names = stats.get("names", [])
    for split in stats.get("splits", []):
        if split.get("displayName") == "Regular Season":
            row = dict(zip(names, (num(v) for v in split["stats"])))
            avg = {
                "gp": row.get("gamesPlayed", 0), "min": row.get("avgMinutes", 0),
                "pts": row.get("avgPoints", 0), "reb": row.get("avgRebounds", 0),
                "ast": row.get("avgAssists", 0), "stl": row.get("avgSteals", 0),
                "blk": row.get("avgBlocks", 0), "tov": row.get("avgTurnovers", 0),
            }
            avg["fp"] = round(fantasy_points(avg), 1)
            return avg
    return None


# ------------------------------------------------------------------ ranking

def assess(p):
    line, game = p["line"], p["game"]
    fp = fantasy_points(line)
    p["fp"] = round(fp, 1)
    if game["state"] == "in":
        frac = max(game_fraction(game["period"], game["clock"]), MIN_ELAPSED)
        p["proj_fp"] = round(fp / min(frac, 1.0) if frac < 1 else fp, 1)
        p["proj_min"] = round(min(line["min"] / min(frac, 1.0), 44), 0)
    else:
        p["proj_fp"], p["proj_min"] = p["fp"], line["min"]

    flags = []
    margin = abs(game["away_score"] - game["home_score"])
    if game["state"] == "in":
        flags.append("ON COURT" if p["on_court"] else "on bench")
        if game["period"] >= 4 and margin >= 20:
            flags.append("blowout/garbage time")
        if line["pf"] >= 5 or (line["pf"] >= 4 and game["period"] <= 3):
            flags.append("foul trouble (%d)" % line["pf"])
    if p["starter"]:
        flags.append("starter")
    if line["fga"] >= 6 and line["fgm"] / line["fga"] >= 0.65:
        flags.append("hot shooting %d-%d" % (line["fgm"], line["fga"]))
    if line["tpm"] >= 4:
        flags.append("%d threes" % line["tpm"])
    if line["stl"] + line["blk"] >= 4:
        flags.append("%d stocks" % (line["stl"] + line["blk"]))
    p["flags"] = flags
    return p


def verdict(p):
    base = p.get("season")
    fp, proj = p["fp"], p["proj_fp"]
    over = None
    if base and base["gp"] >= 3 and base["fp"] > 0:
        over = proj / base["fp"]
        p["vs_season"] = round(over, 2)
    if fp >= 30 or (proj >= 38 and p["line"]["min"] >= 12):
        tier = "POPPING"
    elif fp >= 20 or proj >= 28:
        tier = "HEATING UP"
    else:
        tier = "meh"
    # A big night that is just his normal night is a roster-check problem, not
    # a breakout; a big night at 2x his norm is the thing worth a claim.
    if tier != "meh" and over is not None:
        if over >= 1.6:
            tier += " (breakout: %.1fx season norm)" % over
        elif over < 1.15:
            tier += " (this is just who he is)"
    return tier


def fmt_line(l):
    s = "%d pts, %d reb, %d ast" % (l["pts"], l["reb"], l["ast"])
    for k, lab in (("stl", "stl"), ("blk", "blk"), ("tpm", "3pm"), ("tov", "to")):
        if l[k]:
            s += ", %d %s" % (l[k], lab)
    return s + " | %d-%d FG | %d min" % (l["fgm"], l["fga"], l["min"])


# -------------------------------------------------------------------- watch

def alert_reasons(p, args):
    """Every reason this line is worth a push, loudest first. Empty = quiet."""
    l, g = p["line"], p["game"]
    why = []
    if l["pts"] >= args.alert_points:
        why.append("%d pts" % l["pts"])
    lp, lr, la = args.alert_line
    if l["pts"] >= lp and l["reb"] >= lr and l["ast"] >= la:
        why.append("%d-%d-%d line" % (l["pts"], l["reb"], l["ast"]))
    if l["min"] >= args.alert_minutes:
        why.append("%d min" % l["min"])
    elif g["state"] == "in" and g["period"] >= 3:
        # Don't wait for the 4th quarter to learn he is playing starter
        # minutes; the pace bar sits above the real one to keep it honest.
        frac = min(game_fraction(g["period"], g["clock"]), 1.0)
        pace = l["min"] / frac if frac else 0
        if pace >= args.alert_minutes + 4:
            why.append("%d min, on pace for ~%d" % (l["min"], min(pace, 44)))
    if not why and fantasy_points(l) >= args.alert_fp:
        why.append("%.0f fantasy points" % fantasy_points(l))
    return why


def seen_today(day):
    """Alerts already filed for this slate, so a restarted run stays quiet."""
    token, repo = os.environ.get("GITHUB_TOKEN"), os.environ.get("GITHUB_REPOSITORY")
    if not token or not repo:
        return set()
    url = ("https://api.github.com/repos/%s/issues?state=all&per_page=100"
           "&since=%sT00:00:00Z" % (repo, day))
    req = urllib.request.Request(url, headers={
        "Authorization": "Bearer " + token,
        "Accept": "application/vnd.github+json", "User-Agent": "wire-watch"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            titles = [i["title"] for i in json.load(r)]
    except (urllib.error.URLError, ValueError, OSError) as e:
        print("could not read earlier alerts: %s" % e, file=sys.stderr)
        return set()
    prefix = "Wire alert %s: " % day
    return {t[len(prefix):].split(" (")[0] for t in titles if t.startswith(prefix)}


def send_alert(p, day, why, age):
    import brownie_monitor as notify   # shares the repo's issue + push plumbing
    g, l = p["game"], p["line"]
    title = "Wire alert %s: %s (%s) %s" % (day, p["name"], p["team"], why)
    status = "%s@%s %d-%d, %s" % (g["away"], g["home"], g["away_score"],
                                  g["home_score"], g["detail"])
    message = "%s. %s. %s" % (fmt_line(l), status, " · ".join(p["flags"]) or "no flags")
    link = "https://www.espn.com/nba/boxscore/_/gameId/%s" % g["id"]
    body = ("**%s** (%s, %s) is unrostered in %s and is going off.\n\n"
            "- Line: %s\n- Game: %s\n- %.1f fantasy points now%s\n- Notes: %s\n"
            "- Box score: %s\n\nRoster cache is %s old: check he is still "
            "available in Yahoo before you celebrate.\n" % (
                p["name"], p["team"], p["pos"], p["league"], fmt_line(l), status,
                p["fp"], ", on pace for ~%.0f" % p["proj_fp"] if g["state"] == "in" else "",
                " · ".join(p["flags"]) or "none", link,
                "%.0fh" % age if age is not None else "an unknown time"))
    print("ALERT: " + title + " | " + message, flush=True)
    hook = os.environ.get("ALERT_WEBHOOK") or ""
    if "discord.com/api/webhooks" in hook.lower() or "discordapp.com/api/webhooks" in hook.lower():
        # A webhook post only buzzes a phone if the channel notifies on every
        # message; an explicit mention pings regardless.
        who = (os.environ.get("WIRE_DISCORD_MENTION") or "").strip()
        payload = {"content": "%s:basketball: **%s**\n%s\n<%s>" % (
            "<@%s> " % who if who.isdigit() else "", title, message, link)}
        if who.isdigit():
            payload["allowed_mentions"] = {"users": [who]}
        notify.post(hook, json.dumps(payload).encode("utf-8"),
                    {"Content-Type": "application/json"}, "discord")
        notify.push_pushover(title, message, link)
    else:
        notify.push_alert(title, message, link)
    notify.open_issue(title, body)


def set_output(key, value):
    """Tell the workflow something (no-op outside GitHub Actions)."""
    path = os.environ.get("GITHUB_OUTPUT")
    if path:
        with open(path, "a", encoding="utf-8") as f:
            f.write("%s=%s\n" % (key, value))


def watch(args, roster_data, owned, age):
    deadline = time.time() + args.max_hours * 3600
    alerted, seeded_day = set(), None
    while time.time() < deadline:
        try:
            board = fetch_json(SCOREBOARD)
            day = (board.get("day") or {}).get("date") or datetime.now(
                timezone.utc).strftime("%Y-%m-%d")
            events = board.get("events", [])
            games = [parse_game(e) for e in events]
        except (urllib.error.URLError, ValueError, KeyError, TimeoutError) as e:
            print("scoreboard failed (%s), retrying" % e, flush=True)
            time.sleep(args.interval)
            continue
        if day != seeded_day:
            alerted, seeded_day = seen_today(day), day
        live = [g for g in games if g["state"] == "in"]
        if not live:
            tips = []
            for e, g in zip(events, games):
                if g["state"] == "pre":
                    try:
                        tips.append(datetime.fromisoformat(e["date"].replace("Z", "+00:00")))
                    except (KeyError, ValueError):
                        pass
            if not tips:
                print("No games live or still to come. Done for the night.")
                return
            wait = (min(tips) - datetime.now(timezone.utc)).total_seconds()
            if wait > args.idle_exit_minutes * 60:
                print("Next tip is %.0f min away; leaving it to a later run." % (wait / 60))
                return
            print("Nothing live yet, next tip in %.0f min" % max(wait / 60, 0), flush=True)
            if args.once:
                return
            time.sleep(min(max(wait, 30), 300))
            continue

        fired = 0
        for g in live:
            try:
                box = parse_box(fetch_json(SUMMARY.format(g["id"])), g)
            except (urllib.error.URLError, ValueError, KeyError, TimeoutError) as e:
                print("box %s@%s failed: %s" % (g["away"], g["home"], e), flush=True)
                continue
            for p in box:
                if p["name"] in alerted:
                    continue
                reasons = alert_reasons(p, args)
                if not reasons:
                    continue
                if find_owner(p["name"], p["team"], owned)[1]:
                    continue
                assess(p)
                p["league"] = roster_data.get("league", "the league")
                why = ", ".join(reasons)
                alerted.add(p["name"])
                fired += 1
                try:
                    send_alert(p, day, why, age)
                except Exception as e:  # one bad push must not end the night
                    print("alert for %s failed: %s" % (p["name"], e), file=sys.stderr)
        print("%s  %d live, %d new alert(s), %d so far today" % (
            datetime.now(timezone.utc).strftime("%H:%M:%SZ"), len(live), fired,
            len(alerted)), flush=True)
        if args.once:
            return
        time.sleep(args.interval)
    # The loop only keeps going while games are live or still to come, so
    # running out of clock means the slate is unfinished: ask for a successor.
    print("Hit the %.1fh limit with games still to play; handing over." % args.max_hours)
    set_output("more", "true")


def load_values(path):
    try:
        with open(path, encoding="utf-8") as f:
            players = json.load(f)["players"]
    except (OSError, ValueError, KeyError):
        return {}
    return {norm_name(p["name"]): p for p in players if p.get("value") is not None}


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--rosters", default=DEFAULT_ROSTERS)
    ap.add_argument("--values", default=DEFAULT_VALUES,
                    help="dashboard values.json, for dynasty value context")
    ap.add_argument("--date", help="YYYYMMDD (default: ESPN's current slate)")
    ap.add_argument("--live-only", action="store_true",
                    help="skip games that already finished")
    ap.add_argument("--top", type=int, default=10)
    ap.add_argument("--min-minutes", type=float, default=MIN_MINUTES)
    ap.add_argument("--json", metavar="PATH", help="also write results as JSON")
    ap.add_argument("--watch", action="store_true",
                    help="poll while games are live and push an alert per player")
    ap.add_argument("--once", action="store_true", help="with --watch: one pass")
    ap.add_argument("--alert-points", type=float,
                    default=float(os.environ.get("WIRE_ALERT_POINTS") or 15))
    ap.add_argument("--alert-line", default=os.environ.get("WIRE_ALERT_LINE") or "10-5-5",
                    help="PTS-REB-AST floor for an all-around line")
    ap.add_argument("--alert-minutes", type=float,
                    default=float(os.environ.get("WIRE_ALERT_MINUTES") or 28))
    ap.add_argument("--alert-fp", type=float,
                    default=float(os.environ.get("WIRE_ALERT_FP") or 28))
    ap.add_argument("--interval", type=int, default=60, help="seconds between polls")
    ap.add_argument("--max-hours", type=float, default=5.5)
    ap.add_argument("--idle-exit-minutes", type=float,
                    default=float(os.environ.get("WIRE_IDLE_EXIT_MINUTES") or 45),
                    help="quit instead of waiting when the next tip is further off")
    args = ap.parse_args()

    try:
        roster_data, owned = load_rosters(args.rosters)
    except (OSError, ValueError, KeyError) as e:
        sys.exit("Roster cache unreadable (%s): %s\nRefresh it from the Yahoo "
                 "Trade Bot connection first; see .claude/skills/wire-watch/SKILL.md." % (args.rosters, e))
    age = roster_age_hours(roster_data)
    try:
        args.alert_line = tuple(float(x) for x in args.alert_line.split("-"))
        assert len(args.alert_line) == 3
    except (ValueError, AssertionError):
        sys.exit("--alert-line must look like 10-5-5 (points-rebounds-assists)")
    if args.watch:
        print("Watching %s: alert at %d pts, a %d-%d-%d line, %d min or %d FP; "
              "%d rostered, cache %s old" % (
            roster_data.get("league"), args.alert_points, *args.alert_line,
            args.alert_minutes, args.alert_fp, len(owned),
            "%.1fh" % age if age is not None else "unknown"), flush=True)
        return watch(args, roster_data, owned, age)
    values = load_values(args.values)

    url = SCOREBOARD + ("?dates=" + args.date if args.date else "")
    try:
        events = fetch_json(url).get("events", [])
    except (urllib.error.URLError, ValueError, TimeoutError) as e:
        sys.exit("Could not reach ESPN scoreboard: %s" % e)
    games = [parse_game(e) for e in events]
    want = ("in",) if args.live_only else ("in", "post")
    active = [g for g in games if g["state"] in want]

    print("League: %s  (%d rostered players across %d teams)" % (
        roster_data.get("league", "?"), len(owned), len(roster_data["teams"])))
    if age is None:
        print("Roster cache age: unknown")
    else:
        print("Roster cache age: %.1fh%s" % (
            age, "  ** STALE: refresh before trusting 'available' **"
            if age > STALE_HOURS else ""))
    print("Slate: " + "  ".join("%s@%s %s" % (g["away"], g["home"], g["detail"])
                                 for g in games) if games else "Slate: no games")
    if not active:
        print("\nNo games %s right now. Nobody is popping; go outside."
              % ("in progress" if args.live_only else "started"))
        return

    def load(g):
        try:
            return parse_box(fetch_json(SUMMARY.format(g["id"])), g)
        except (urllib.error.URLError, ValueError, KeyError, TimeoutError) as e:
            print("  (box score for %s@%s failed: %s)" % (g["away"], g["home"], e))
            return []

    with ThreadPoolExecutor(max_workers=6) as ex:
        players = [p for box in ex.map(load, active) for p in box]

    wire, maybe_owned = [], []
    for p in players:
        if p["line"]["min"] < args.min_minutes:
            continue
        rec, how = find_owner(p["name"], p["team"], owned)
        if how == "exact":
            continue
        assess(p)
        if how == "fuzzy":
            p["looks_like"] = "%s (%s)" % (rec["name"], rec["owner"])
            maybe_owned.append(p)
        else:
            wire.append(p)

    # Rank on the better of "what he has" and a discounted projection so a
    # monster first half outranks a quiet finished game without letting a
    # hot six minutes win the night.
    wire.sort(key=lambda p: max(p["fp"], 0.8 * p["proj_fp"]), reverse=True)
    top = wire[:args.top]
    with ThreadPoolExecutor(max_workers=6) as ex:
        for p, base in zip(top, ex.map(lambda q: season_baseline(q["espn_id"]), top)):
            p["season"] = base
    for p in top:
        p["verdict"] = verdict(p)
        v = values.get(norm_name(p["name"]))
        p["dynasty_value"] = v["value"] if v else None
        p["age"] = v.get("age") if v else None

    print("\n=== Unrostered and making noise (%d wire players logged %d+ min) ==="
          % (len(wire), args.min_minutes))
    if not top:
        print("Nothing. The wire is as empty as it looks.")
    for i, p in enumerate(top, 1):
        g = p["game"]
        print("\n%d. %s  %s %s  [%s]" % (i, p["name"], p["team"], p["pos"], p["verdict"]))
        print("   %s  (%s@%s %d-%d, %s)" % (
            fmt_line(p["line"]), g["away"], g["home"],
            g["away_score"], g["home_score"], g["detail"]))
        pace = "   %.1f FP now" % p["fp"]
        if g["state"] == "in":
            pace += ", on pace for ~%.0f in ~%d min" % (p["proj_fp"], p["proj_min"])
        b = p.get("season")
        if b:
            pace += " | season: %.1f FP, %.1f min over %d GP" % (b["fp"], b["min"], b["gp"])
        print(pace)
        extra = []
        if p["dynasty_value"] is not None:
            extra.append("dynasty value %d%s" % (
                p["dynasty_value"], ", age %d" % p["age"] if p["age"] else ""))
        extra += p["flags"]
        if extra:
            print("   " + " · ".join(extra))

    if maybe_owned:
        print("\n--- Left out as probably rostered (name spelled differently) ---")
        for p in sorted(maybe_owned, key=lambda q: -q["fp"])[:8]:
            print("   %s %s -> %s" % (p["name"], p["team"], p["looks_like"]))

    if args.json:
        slim = [{k: v for k, v in p.items() if k != "game"} | {
            "game": "%s@%s" % (p["game"]["away"], p["game"]["home"]),
            "game_status": p["game"]["detail"]} for p in top]
        with open(args.json, "w", encoding="utf-8") as f:
            json.dump({"generated_at": datetime.now(timezone.utc).isoformat(),
                       "league": roster_data.get("league"),
                       "roster_cache_age_hours": age, "candidates": slim}, f, indent=1)
        print("\nWrote %s" % args.json)


if __name__ == "__main__":
    main()
