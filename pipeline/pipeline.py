"""
UP Liverpool pod dashboard pipeline.

Pulls the live "UP dashboard" Google Sheet (public view-only export), parses:
  - Player Dashboard tab -> season-cumulative per-player stats (was just
                             "Dashboard" until the sheet split it out on
                             2026-09-22 -- same layout, just renamed)
  - one tab per match    -> raw per-player match stats (headers read fresh
                             each run so we never hardcode/guess a metric list)
  - Internationals tab   -> caps/mins/goals/assists

Team Dashboard tab (new alongside the Player Dashboard split) is a team-level
match log, not per-player match stats -- structurally different from
everything else here (Game/Team/Competition/Venue/Date/... columns, one row
per match going back to 2024) and not yet ingested. Currently just excluded
from match-tab detection so it doesn't trip the "no MATCH_META" warning.

Builds a long-format match history + per-metric leaderboards (incl. season
highs) and writes everything to up_pod/data.json for the dashboard artifact
to consume.

Match -> competition/date/opponent/result mapping is hardcoded in
MATCH_META below because the sheet doesn't carry that metadata on the tab
itself. Update this dict each time a new match tab is added.
"""
import datetime as dt
import json
import urllib.request
from pathlib import Path

import openpyxl
from openpyxl.utils import get_column_letter

SHEET_ID = "1In26rV2k23IBQUZS9duTe33JYluri3UHqHq8CRXZEMQ"
EXPORT_URL = f"https://docs.google.com/spreadsheets/d/{SHEET_ID}/export?format=xlsx"

HERE = Path(__file__).parent
XLSX_PATH = HERE / "up_dashboard_live.xlsx"
OUT_PATH = HERE / "data.json"

NON_MATCH_TABS = {"Player Dashboard", "Team Dashboard", "Internationals", "All Matches", "Fatigue Index", "Notes", "Big Goals"}
# Simon's 2025/26 weekly minutes (weeks 1-48), a static copy of his "LFC FI"
# workbook's "2526" tab -- last season doesn't change, so it isn't re-fetched.
FI_2526_PATH = HERE / "lfc_fi_2526.xlsx"
FI_2526_ALIAS = {"Konate": "Ibu"}   # 2526-tab name -> UP sheet name, where they differ
JUNK_HEADERS = {"#ERROR!", "-", "", None}
# sheet spelling -> the key Dr Barts' merge already uses, so one metric doesn't show twice
HEADER_ALIAS = {"EPV Recieved": "EPV Received"}

# tab name -> match metadata. "venue" is "H"/"A"/"N" (neutral).
MATCH_META = {
    "Newcastle a":     dict(opponent="Newcastle United", venue="A", date="2026-08-23", competition="PL",   score_for=2, score_against=2, result="D"),
    "Forest":          dict(opponent="Nottingham Forest", venue="H", date="2026-08-29", competition="PL",  score_for=2, score_against=2, result="D"),
    "Ipswich a":       dict(opponent="Ipswich Town",      venue="A", date="2026-09-04", competition="PL",  score_for=2, score_against=0, result="W"),
    "Atletico Madrid": dict(opponent="Atletico Madrid",   venue="H", date="2026-09-09", competition="UCL", score_for=2, score_against=1, result="W"),
    "Fulham":          dict(opponent="Fulham",            venue="H", date="2026-09-12", competition="PL",  score_for=0, score_against=0, result="D"),
    # Filled from public box score (not tracked by the pod) -- see fill_cup_match.py
    "Tottenham (EFLC)": dict(opponent="Tottenham Hotspur", venue="H", date="2026-09-15", competition="EFLC", score_for=3, score_against=1, result="W"),
    "Bournemouth a":   dict(opponent="Bournemouth",        venue="A", date="2026-09-20", competition="PL",  score_for=1, score_against=0, result="W"),
    # tabs written from Dr Barts' data (19 Oct) -- sheet now the source for these
    "Villarreal": dict(opponent="Villarreal", venue="H", date="2026-10-20", competition="UCL", score_for=4, score_against=3, result="W"),
    "Man City": dict(opponent="Manchester City", venue="H", date="2026-10-11", competition="PL", score_for=0, score_against=3, result="L"),
    "LASK a": dict(opponent="LASK", venue="A", date="2026-10-14", competition="UCL", score_for=6, score_against=3, result="W"),
    "Brentford a": dict(opponent="Brentford", venue="A", date="2026-10-17", competition="PL", score_for=2, score_against=1, result="W"),
    "Brighton": dict(opponent="Brighton & Hove Albion", venue="H", date="2026-10-25", competition="PL", score_for=2, score_against=0, result="W"),
    "Chelsea (EFLC)": dict(opponent="Chelsea", venue="H", date="2026-10-28", competition="EFLC", score_for=1, score_against=1, result="D", note="won 6-5 on pens"),
    "Arsenal": dict(opponent="Arsenal", venue="H", date="2026-11-01", competition="PL", score_for=0, score_against=1, result="L"),
    "Fenerbahce a": dict(opponent="Fenerbahce", venue="A", date="2026-11-04", competition="UCL", score_for=2, score_against=3, result="L"),
    "Club Brugge a": dict(opponent="Club Brugge", venue="A", date="2026-11-25", competition="UCL", score_for=3, score_against=0, result="W", note="from FotMob; no Barts page yet"),
    "Crystal Palace a": dict(opponent="Crystal Palace", venue="A", date="2026-11-08", competition="PL", score_for=3, score_against=1, result="W"),
}

LFC_COMPETITIONS = {"PL", "UCL", "EFLC"}

# (date, sheet player name) -> corrected minutes, for externally sourced rows
# whose minutes are wrong at source. Applied every run, so a re-fetch can't
# restore the bad value; per-90 fields are recomputed from the corrected value.
# Minutes are on Dr Barts' scale (stoppage included: full match = 95 on
# 11 Oct, second-half subs = FBref minute + 2 for first-half stoppage).
MINS_OVERRIDE = {
    # Gravenberch sent off (second yellow) 62' v Man City -- FBref 61', FotMob
    # 62'; Barts listed the full 95.
    ("2026-10-11", "Gravenberch"): 63,
    # Frimpong on at half-time v Brentford, off injured 52' (FBref 6'); Barts
    # listed 51. 7 confirmed by the pod.
    ("2026-10-17", "Frimpong"): 7,
}


def download_sheet():
    urllib.request.urlretrieve(EXPORT_URL, XLSX_PATH)
    print(f"downloaded live sheet -> {XLSX_PATH}")


def sheet_headers(ws, max_col):
    """Read row1 headers, folding in row2 sub-headers (Total/P90 style
    groupings) where row2 has a value directly under a row1 header's
    column span. Returns {col_idx: header_str}, skipping junk/empty."""
    row1 = [ws.cell(row=1, column=c).value for c in range(1, max_col + 1)]
    row2 = [ws.cell(row=2, column=c).value for c in range(1, max_col + 1)]

    headers = {}
    last_group = None
    for i in range(max_col):
        h1 = row1[i]
        if h1 is not None:
            last_group = h1
        h2 = row2[i]
        label = h1
        if h2 not in (None, "") and last_group is not None:
            label = f"{last_group} ({h2})"
        elif h1 in JUNK_HEADERS:
            label = None
        if label in JUNK_HEADERS:
            label = None
        headers[i + 1] = HEADER_ALIAS.get(label, label)
    return headers


def dedupe_headers(headers):
    """Safety net: if two columns resolve to the same label (either a
    genuine duplicate header in the sheet, or a Total/P90-style column our
    merge heuristic didn't disambiguate), suffix every occurrence with its
    column letter so no metric silently overwrites another."""
    counts = {}
    for label in headers.values():
        if label:
            counts[label] = counts.get(label, 0) + 1
    out = {}
    for c, label in headers.items():
        if label and counts[label] > 1:
            out[c] = f"{label} [{get_column_letter(c)}]"
        else:
            out[c] = label
    return out


def parse_match_tab(ws):
    headers = dedupe_headers(sheet_headers(ws, ws.max_column))
    players = {}
    for r in range(3, ws.max_row + 1):
        name = ws.cell(row=r, column=1).value
        if not name:
            continue
        stats = {}
        for c, label in headers.items():
            if label is None or c == 1:
                continue
            v = ws.cell(row=r, column=c).value
            if v is not None:
                stats[label] = v
        # full-squad tabs list everyone; only a player who got minutes made an
        # appearance (unused / injured / suspended rows would count as games)
        mins = stats.get("Mins")
        if not isinstance(mins, (int, float)) or mins <= 0:
            continue
        players[name] = stats
    return players


def parse_dashboard_tab(ws):
    # Dashboard has a single header row (row1); row2+ is player data, so
    # unlike match tabs there is no "Total"/"P90" sub-header row to fold in.
    headers = {
        c: ws.cell(row=1, column=c).value
        for c in range(1, ws.max_column + 1)
    }
    headers = {c: (h if h not in JUNK_HEADERS else None) for c, h in headers.items()}
    headers = dedupe_headers(headers)

    players = {}
    for r in range(2, ws.max_row + 1):
        # player name column varies (D on this sheet) -- detect by scanning
        # the row for the one non-numeric, non-date string cell.
        name = None
        for c in range(1, ws.max_column + 1):
            v = ws.cell(row=r, column=c).value
            if isinstance(v, str) and v.strip():
                name = v.strip()
                break
        # the sheet's squad-total row isn't a player (it topped every leaderboard)
        if not name or name.lower() in ("total", "totals", "team total", "squad"):
            continue
        stats = {}
        for c, label in headers.items():
            if label is None:
                continue
            v = ws.cell(row=r, column=c).value
            if v is not None and v != name:
                stats[label] = v
        players[name] = stats
    return players


def _shown(v):
    """A cell as the sheet shows it: dates dd/mm/yyyy, times HH:MM, whole numbers without .0."""
    if v is None:
        return ""
    if isinstance(v, dt.datetime):
        return v.strftime("%d/%m/%Y")
    if isinstance(v, dt.time):
        return v.strftime("%H:%M")
    if isinstance(v, float) and v.is_integer():
        return str(int(v))
    return str(v)


def parse_team_dashboard_tab(ws):
    """"Team Dashboard" tab (30 Nov 2026): one row per game, 2024/25 on, A:BN as
    shown, in sheet order. The page parses it (Team trends tab)."""
    width = 66                                   # A:BN
    header = [_shown(ws.cell(1, c).value) for c in range(1, width + 1)]
    rows = []
    for r in range(2, ws.max_row + 1):
        cells = [_shown(ws.cell(r, c).value) for c in range(1, width + 1)]
        if any(cells):
            rows.append(cells)
    while rows and not any(rows[-1]):
        rows.pop()
    return {"source": "Team Dashboard tab", "header": header, "rows": rows}


def parse_big_goals_tab(ws):
    """"Big Goals" tab (23 Nov 2026): row 1 from F numbers the games; each player
    row has the name in A, Simon's totals in B-E (G+A, BG, BA, games with G/A) and
    a code per game from F: G big goal, g goal, A big assist, a assist (a cell can
    hold several, e.g. "Ga"). Only players with at least one code are kept."""
    games = {c: int(v) for c in range(6, ws.max_column + 1)
             if isinstance(v := _num(ws.cell(1, c).value), (int, float))}
    players = []
    for r in range(3, ws.max_row + 1):
        name = ws.cell(r, 1).value
        if not name:
            continue
        cells = {str(g): str(ws.cell(r, c).value).strip() for c, g in games.items()
                 if ws.cell(r, c).value not in (None, "")}
        if not cells:
            continue
        tot = lambda c: int(_num(ws.cell(r, c).value) or 0)
        players.append({"player": str(name).strip(), "ga": tot(2), "bg": tot(3), "ba": tot(4),
                        "games_ga": tot(5), "cells": cells})
    return {"source": "Big Goals tab", "players": players}


def parse_internationals_tab(ws):
    players = {}
    for r in range(2, ws.max_row + 1):
        name = ws.cell(row=r, column=1).value
        if not name:
            continue
        mins = ws.cell(row=r, column=2).value
        goals = ws.cell(row=r, column=3).value
        assists = ws.cell(row=r, column=4).value
        if mins is None and goals is None and assists is None:
            continue
        players[name] = {"Mins": mins, "Goals": goals, "Assists": assists}
    return players


def build_leaderboards(match_records):
    """For every metric, across all match_records entries, build a sorted
    leaderboard (desc) of {player, match, value, competition, date} and flag
    the top entry as the season high."""
    by_metric = {}
    for rec in match_records:
        for metric, value in rec["stats"].items():
            if not isinstance(value, (int, float)):
                continue
            by_metric.setdefault(metric, []).append({
                "player": rec["player"],
                "match": rec["match"],
                "competition": rec["competition"],
                "date": rec["date"],
                "value": value,
            })
    leaderboards = {}
    for metric, entries in by_metric.items():
        entries_sorted = sorted(entries, key=lambda e: e["value"], reverse=True)
        leaderboards[metric] = entries_sorted
    return leaderboards


def build_season_high_events(match_records):
    """Chronologically replay every match; whenever a player's value for a
    metric exceeds the running max seen so far *for that metric*, record it
    as a season-high event -- this is what flags "X set a season high in Y
    during this match" on the match view. Ties don't re-flag (must strictly
    exceed the prior max) so the event always names the match that *first*
    reached that height."""
    order = sorted(
        {(r["match"], r["date"]) for r in match_records},
        key=lambda t: t[1],
    )
    match_order = {m: i for i, (m, _) in enumerate(order)}

    by_metric = {}
    for rec in match_records:
        for metric, value in rec["stats"].items():
            if not isinstance(value, (int, float)):
                continue
            by_metric.setdefault(metric, []).append(rec | {"metric": metric, "value": value})

    events = []
    for metric, recs in by_metric.items():
        recs_sorted = sorted(recs, key=lambda r: match_order.get(r["match"], 0))
        running_max = None
        for r in recs_sorted:
            if running_max is None or r["value"] > running_max:
                running_max = r["value"]
                events.append({
                    "metric": metric,
                    "player": r["player"],
                    "match": r["match"],
                    "date": r["date"],
                    "competition": r["competition"],
                    "opponent": r["opponent"],
                    "value": r["value"],
                })
    events.sort(key=lambda e: match_order.get(e["match"], 0))
    return events


OFFBALL_KEYS = ["EPV Received", "EPV Created", "EPV Faced", "EPV Lost %", "Total Presses",
                "PAdj Presses", "Successful Presses", "Failed Presses", "Counter Presses"]


def merge_barts(matches_meta, match_records):
    barts_path = HERE / "barts_matches.json"
    if not barts_path.exists():
        return matches_meta, match_records
    barts = json.loads(barts_path.read_text())
    sheet_dates = {m["date"] for m in matches_meta if "source" not in m}

    # Off-ball columns the sheet doesn't track: add them to every sheet match
    # too, matched on date + player, never overwriting a sheet value.
    tab_by_date = {m["date"]: m["tab"] for m in barts["matches_meta"]}
    extra = {}
    for r in barts["match_records"]:
        if r["match"] == tab_by_date.get(r["date"]):
            extra[(r["date"], r["player"])] = {k: r["stats"][k] for k in OFFBALL_KEYS if k in r["stats"]}
    for r in match_records:
        for k, v in extra.get((r["date"], r["player"]), {}).items():
            r["stats"].setdefault(k, v)
    added = []
    for m in barts["matches_meta"]:
        if m["date"] in sheet_dates:
            continue
        # drop any lighter external entry (cup_matches.json) for the same date
        stale = {x["tab"] for x in matches_meta if x["date"] == m["date"]}
        matches_meta = [x for x in matches_meta if x["tab"] not in stale]
        match_records = [r for r in match_records if r["match"] not in stale]
        matches_meta.append(m)
        match_records.extend(r for r in barts["match_records"] if r["match"] == m["tab"])
        added.append(f"{m['date']} {m['opponent']}")
    if added:
        print("added from Dr Barts: " + ", ".join(added))
    return matches_meta, match_records


UCL_PHYS = HERE.parent / "uefa_physical" / "data" / "ucl_physical_player.csv"


def fill_ucl_distance(match_records):
    """Champions League distance is the sheet's where it has one (Simon's own
    per-match figures, 5 Nov 2026). A blank cell, or a game with no tab yet, gets
    UEFA's tracking (season totals diffed snapshot to snapshot,
    ../uefa_physical/build_uefa_physical.py). UCL rows only. Distance (P90) uses
    the row's own Mins so it matches the sheet's scale."""
    if not UCL_PHYS.exists():
        return
    import csv
    from decimal import ROUND_HALF_UP, Decimal
    from fetch_barts_matches import sheet_name
    known = sorted({r["player"] for r in match_records})
    dist = {}
    with open(UCL_PHYS, newline="", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            if row["team"] == "Liverpool" and row["dist_m"]:
                dist[(row["date"][:10], sheet_name(row["player"], known))] = float(row["dist_m"]) / 1000
    filled = 0
    for r in match_records:
        if r["competition"] != "UCL":
            continue
        # the sheet's Distance (Simon's own CL figures) wins; UEFA only fills a blank
        km = r["stats"].get("Distance (Total)")
        if not isinstance(km, (int, float)):
            km = dist.get((r["date"], r["player"]))
        else:
            km = float(km)
            mins = r["stats"].get("Mins")
            if isinstance(mins, (int, float)) and mins > 0:
                r["stats"]["Distance (P90)"] = round(km / mins * 90, 2)
            continue
        if km is None:
            continue
        # half-up, like UEFA's own display (1.15 km -> 1.2, not float round's 1.1)
        r["stats"]["Distance (Total)"] = float(Decimal(str(km)).quantize(Decimal("0.1"), ROUND_HALF_UP))
        mins = r["stats"].get("Mins")
        if isinstance(mins, (int, float)) and mins > 0:
            r["stats"]["Distance (P90)"] = round(km / mins * 90, 2)
        filled += 1
    if filled:
        print(f"UEFA distance added to {filled} Champions League player-matches")


XT100 = "xT per 100 touches"
EPV_ADDED = "EPV added"            # per match: EPV created minus EPV received
EPV_ADDED_P90 = "EPV added p90"    # season: the same, per 90 of the minutes in those matches
XT100_MATCH_MIN_TOUCHES = 20    # per match: a 5-touch cameo would swamp the leaderboard
XT100_SEASON_MIN_TOUCHES = 100  # season: below this the page shows the player unranked


def add_xt_per_100(match_records, dashboard):
    """xT per 100 touches = Dr Barts' XT / Touches x 100 (Simon, 6 Nov 2026; before
    that this metric was EPV-based). EPV added = EPV Created - EPV Received, raw per
    match and per 90 for the season. Per match onto each record's stats; for the
    season the parts are summed over the player's matches before dividing, and
    written into the season totals so the season leaderboard can pick them."""
    tot, epv = {}, {}
    for r in match_records:
        s = r["stats"]
        xt, t = s.get("XT"), s.get("Touches")
        if all(isinstance(v, (int, float)) for v in (xt, t)) and t > 0:
            if t >= XT100_MATCH_MIN_TOUCHES:
                s[XT100] = round(xt / t * 100, 2)
            a = tot.setdefault(r["player"], [0.0, 0])
            a[0] += xt; a[1] += t
        c, rv, m = s.get("EPV Created"), s.get("EPV Received"), s.get("Mins")
        if all(isinstance(v, (int, float)) for v in (c, rv)):
            s[EPV_ADDED] = round(c - rv, 2)
            if isinstance(m, (int, float)) and m > 0:
                e = epv.setdefault(r["player"], [0.0, 0.0])
                e[0] += c - rv; e[1] += m
    out = {}
    for p, (xt, t) in tot.items():
        v = round(xt / t * 100, 2)
        out[p] = {"value": v, "xt": round(xt, 2), "touches": t, "ranked": t >= XT100_SEASON_MIN_TOUCHES}
        if p in dashboard:
            dashboard[p][XT100] = v
    for p, (net, m) in epv.items():
        if p in dashboard:
            dashboard[p][EPV_ADDED_P90] = round(net / m * 90, 2)
    return out


def _num(v):
    if v is None or v == "":
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return v
    return int(f) if f.is_integer() else f


# "Fatigue Index" tab: rows 1-4 are headers, players from row 5 (name in B).
# D..BZ hold minutes per game. Row 1 labels the first column of each week (the
# unlabelled columns after it are the same week), row 2 numbers Liverpool's
# games (columns with no game number are internationals), row 3 marks the game
# ("A" away, a number = CL matchday, Rd3/QF/... = cup round). CB onwards are
# per-player summaries labelled in row 1 (CB..DC) or row 4 (DD..DT).
FI_GAME_COLS = range(4, 79)   # D..BZ
FI_APPS = {"full90": "CD", "sub_on": "CE", "sub_off": "CF", "sub_off_inj": "CG",
           "sent_off": "CH", "unused": "CI", "not_selected": "CJ", "injuries": "CK",
           "injured_games": "CL", "pl_injured": "CM", "suspended": "CN"}
FI_METRICS = {"season_mins": "CB", "lfc_mins": "CC", "pct_started": "CO", "games": "CP",
              "mins_as_sub": "CQ", "pct_completed": "CW", "unavailable": "DC",
              "weekly_ave": "DD", "pct_vs_3yr": "DE", "mins_vs_2526": "DF",
              "pct_vs_career_max": "DG", "vs_optimal": "DH", "risk_factor": "DI"}
FI_SEASONS = {"16/17": "DJ", "17/18": "DK", "18/19": "DL", "19/20": "DM", "20/21": "DN",
              "21/22": "DO", "22/23": "DP", "23/24": "DQ", "24/25": "DR", "25/26": "DS",
              "26/27 proj": "DT"}


def parse_fatigue_tab(ws):
    from openpyxl.utils import column_index_from_string as ci
    week, cols = None, []
    for c in FI_GAME_COLS:
        w = _num(ws.cell(1, c).value)
        week = w if isinstance(w, int) else week
        if week is not None:
            cols.append((c, week, _num(ws.cell(2, c).value), _num(ws.cell(3, c).value)))
    out = {}
    for r in range(5, ws.max_row + 1):
        name = ws.cell(r, 2).value
        if not name:
            continue
        games, weekly = [], {}
        for c, wk, n, marker in cols:
            mins = _num(ws.cell(r, c).value)
            if mins is None:
                continue
            games.append({"n": n, "week": wk, "marker": marker, "mins": mins,
                          **({} if n else {"intl": True})})
            weekly[wk] = weekly.get(wk, 0) + mins
        pick = lambda m: {k: _num(ws.cell(r, ci(col)).value) for k, col in m.items()}
        metrics, seasons = pick(FI_METRICS), pick(FI_SEASONS)
        if not games and metrics["season_mins"] is None:
            continue   # academy rows with nothing filled in yet
        out[str(name).strip()] = {
            "squads": _num(ws.cell(r, 3).value),
            "games": games,
            "weekly": weekly,
            "season_totals": seasons,
            "apps": pick(FI_APPS),
            "metrics": metrics,
        }
    # weekly series run to the latest week anyone has played, 0 for a week off
    last = max((g["week"] for p in out.values() for g in p["games"]), default=0)
    for p in out.values():
        p["weekly"] = [{"week": w, "mins": p["weekly"].get(w, 0)} for w in range(1, last + 1)]
    return out


# Simon's "Fatigue Index historic data" sheet: one tab per season (17/18 ..
# 25/26), weekly all-competition minutes per player. Tab layouts vary (names in
# A or B; 20/21 is one pasted tab-separated cell), so each grid is normalised
# and the name column is the one just left of the "1, 2, ..." week header.
HISTORY_ID = "1K0uzekDTn-1nu2alldGJYUCLj0HbNjDRlCDwr2kyEs4"
HISTORY_PATH = HERE / "fi_history_live.xlsx"
HISTORY_ALIAS = {"Jomez": "Gomez", "Tsimikas": "Tsimi", "Mamar": "Mamardashvilli",
                 "Konate": "Ibu", "Bejatic": "Bajetic"}


def parse_weekly_history():
    try:
        urllib.request.urlretrieve(
            f"https://docs.google.com/spreadsheets/d/{HISTORY_ID}/export?format=xlsx", HISTORY_PATH)
    except Exception as e:   # keep the last download rather than lose the history
        print(f"WARNING: historic weekly sheet not refreshed ({e}); using cached copy")
    if not HISTORY_PATH.exists():
        return {}
    out = {}
    for ws in openpyxl.load_workbook(HISTORY_PATH, data_only=True).worksheets:
        rows = [list(r) for r in ws.iter_rows(values_only=True) if any(v not in (None, "") for v in r)]
        if len(rows) == 1 and isinstance(rows[0][0], str) and "\t" in rows[0][0]:
            rows = [[c if c != "" else None for c in line.split("\t")] for line in rows[0][0].split("\n")]
        if not rows:
            continue
        hdr = rows[0]
        c0 = next((i for i in range(len(hdr) - 1) if _num(hdr[i]) == 1 and _num(hdr[i + 1]) == 2), None)
        if not c0:
            print(f"WARNING: no week header in historic tab '{ws.title}', skipping")
            continue
        weeks = [(i, _num(v)) for i, v in enumerate(hdr) if i >= c0 and isinstance(_num(v), int)]
        t = ws.title.replace("/", "")
        season = f"{t[:2]}/{t[2:]}"
        for r in rows[1:]:
            name = r[c0 - 1] if c0 - 1 < len(r) else None
            if not isinstance(name, str) or not name.strip():
                continue
            name = HISTORY_ALIAS.get(name.strip(), name.strip())
            pts = [{"week": w, "mins": _num(r[i]) if i < len(r) else None} for i, w in weeks]
            while pts and pts[-1]["mins"] is None:   # trailing blanks = season over
                pts.pop()
            out.setdefault(name, {})[season] = spread_world_cup(season, pts)
    return out


WC_SEASON, WC_WEEK, WC_WEEKS = "25/26", 43, 6


def spread_world_cup(season, pts):
    """25/26 week 43 holds some players' whole 2026 World Cup as one lump (Mac
    801, Wirtz 498, ...) with weeks 44-48 left blank. Spread it evenly over the
    six tournament weeks so the rolling line isn't one spike; flagged "wc"."""
    if season != WC_SEASON or len(pts) != WC_WEEK or (pts[-1]["mins"] or 0) <= 300:
        return pts
    each = round(pts[-1]["mins"] / WC_WEEKS, 1)
    return pts[:-1] + [{"week": WC_WEEK + k, "mins": each, "wc": True} for k in range(WC_WEEKS)]


# Career match logs from FBref (fetch_career_logs.py -> career_logs.csv, cached
# pages only, never re-scraped here) fill the seasons Simon's sheet doesn't have.
CAREER_LOGS = HERE / "career_logs.csv"
CLUB_FIXTURES = HERE / "club_fixtures.csv"
FBREF_UPLIFT = 1.04   # FBref counts 90 a game; Simon's sheet is actual minutes (his own +4% rule for signings)
# week 1 = Monday of the week of Liverpool's first competitive match (Community
# Shield included) -- the rule Simon's sheet uses; other clubs use their own first match
LFC_SEASON_START = {"2017-2018": "2017-08-12", "2018-2019": "2018-08-12", "2019-2020": "2019-08-04",
                    "2020-2021": "2020-08-29", "2021-2022": "2021-08-14", "2022-2023": "2022-07-30",
                    "2023-2024": "2023-08-13", "2024-2025": "2024-08-17", "2025-2026": "2025-08-10",
                    "2026-2027": "2026-08-23"}


def _season_week1(g, seg, fixtures):
    """Monday of the week of the club's first competitive match: Liverpool's from
    LFC_SEASON_START (Simon's rule), any other club's from its FBref fixture list."""
    import pandas as pd
    club = g[~g["is_national"]].sort_values("date")
    tids = list(dict.fromkeys(club["team_id"].dropna()))
    first_fx = fixtures.get((tids[0], seg), [None])[0] if tids else None
    start = (pd.Timestamp(LFC_SEASON_START[seg]) if "Liverpool" in set(club["team"]) and seg in LFC_SEASON_START
             else first_fx if first_fx is not None
             else club["date"].min() if len(club) else g["date"].min())
    return start - pd.Timedelta(days=start.weekday())


def build_career(names, weekly, spells_by_name):
    """Extends `weekly` (sheet weekly history, {name: {"17/18": pts}}) in place with
    FBref-derived seasons the sheet lacks, and returns (meta, table):
      meta  {name: {season: {source: sheet|fbref, clubs: [..]}}}
      table {name: [{season, clubs, apps, starts, mins, club_matches, pct_available, injury_days, source}]}"""
    import datetime as dt
    import pandas as pd
    if not CAREER_LOGS.exists():
        return {}, {}
    logs = pd.read_csv(CAREER_LOGS, dtype={"fbref_id": str, "team_id": str})
    logs["date"] = pd.to_datetime(logs["date"])
    fx = pd.read_csv(CLUB_FIXTURES, dtype=str) if CLUB_FIXTURES.exists() else pd.DataFrame(columns=["team_id", "season", "date"])
    fx["date"] = pd.to_datetime(fx["date"])
    fixtures = {k: sorted(g["date"]) for k, g in fx.groupby(["team_id", "season"])}
    meta, table = {}, {}
    for name in names:
        fid = FI_IDS.get(name)
        if not fid:
            continue
        mine = logs[logs["fbref_id"] == fid].copy()
        # FBref files July tournament games (Euro/Copa quarter-finals on, Club World
        # Cup) under the next season; they belong at the end of the one before, as in
        # Simon's sheet (VVD 23/24 week 48 = Euro 2024 QF/SF)
        w1 = {seg: _season_week1(g, seg, fixtures) for seg, g in mine.groupby("season")}
        prev = {f"{int(s[:4]) + 1}-{int(s[:4]) + 2}": s for s in w1}
        early = [i for i, r in mine.iterrows()
                 if r["season"] in prev and r["date"] < w1[r["season"]] and r["date"].month in (6, 7)]
        mine.loc[early, "season"] = mine.loc[early, "season"].map(prev)
        for seg, g in mine.groupby("season"):
            short = f"{seg[2:4]}/{seg[7:9]}"
            club = g[~g["is_national"]].sort_values("date")
            clubs = list(dict.fromkeys(club["team"]))
            in_sheet = short in weekly.get(name, {})
            # each club's fixtures while he was there: a mid-season move splits the season
            # at his first match for the new club
            tids = list(dict.fromkeys(club["team_id"].dropna()))
            firsts = [club[club["team_id"] == tid]["date"].min() for tid in tids]
            avail = []
            for k, tid in enumerate(tids):
                lo = firsts[k] if k else pd.Timestamp.min
                hi = firsts[k + 1] if k + 1 < len(tids) else pd.Timestamp.max
                avail += [d for d in fixtures.get((tid, seg), []) if lo <= d < hi]
            pre_club = None
            if short != "26/27":
                week1 = w1[seg]
                played = g[g["min"] > 0]
                wk = (played["date"] - week1).dt.days // 7 + 1
                # FBref files a summer tournament before the club's first match (e.g.
                # Copa America 2024) under the new season; it isn't part of that season's weeks
                per = played[wk >= 1].groupby(wk[wk >= 1])["min"].sum() * FBREF_UPLIFT
                # run to his club's last fixture, not his last appearance (an injured
                # spring is weeks of 0, not a shorter season)
                ends = ([club["date"].max()] if len(club) else []) + ([max(avail)] if avail else [])
                end = max(ends) if ends else None
                last = int(max(per.index.max() if len(per) else 0, ((end - week1).days // 7 + 1) if end is not None else 0))
                if not in_sheet:
                    weekly.setdefault(name, {})[short] = [{"week": w, "mins": round(per.get(w, 0))} for w in range(1, last + 1)]
                elif clubs and clubs[0] != "Liverpool":
                    # before he joined (a mid-season arrival, or a whole season at his old
                    # club that Simon only part-logged) the sheet is blank or 0; FBref fills
                    # those weeks from his old club and internationals. From his first
                    # Liverpool game on, the sheet stands as entered.
                    lfc = club[club["team"] == "Liverpool"]["date"]
                    w_arrive = (lfc.min() - week1).days // 7 + 1 if len(lfc) else 10 ** 6
                    pts = weekly[name][short]
                    have = {pt["week"] for pt in pts}
                    pts += [{"week": w, "mins": None} for w in range(1, min(last, w_arrive - 1) + 1) if w not in have]
                    pts.sort(key=lambda pt: pt["week"])
                    filled = 0
                    for pt in pts:
                        if pt["week"] < w_arrive and not pt["mins"] and per.get(pt["week"], 0):
                            pt["mins"], pt["fb"] = round(per[pt["week"]]), True
                            filled += 1
                        elif pt["mins"] is None and pt["week"] < w_arrive:
                            pt["mins"] = 0
                    pre_club = clubs[0] if filled else None
            meta.setdefault(name, {})[short] = {"source": ("sheet+fbref" if pre_club else "sheet") if in_sheet else "fbref",
                                                "clubs": clubs, **({"pre_club": pre_club} if pre_club else {})}
            # season table: every competition incl. internationals for apps/starts/mins;
            # % available = club minutes / (his clubs' competitive fixtures while there x 90)
            y0 = int(seg[:4])
            s_from, s_to = dt.date(y0, 7, 1), dt.date(y0 + 1, 6, 30)
            inj = 0
            for s in spells_by_name.get(name, []):
                a = max(dt.date.fromisoformat(s["from"]), s_from)
                b = min(dt.date.fromisoformat(s["until"]) if s["until"] else dt.date.fromisoformat(s.get("as_of") or s["from"]), s_to)
                inj += max(0, (b - a).days + 1)
            club_played = club[club["min"] > 0]
            table.setdefault(name, []).append({
                "season": short, "clubs": clubs,
                "apps": int((g["min"] > 0).sum()), "starts": int(g["started"].sum()),
                # minutes on Simon's actual-minutes basis: his sheet where he has the
                # season, FBref (which counts 90 a game) +4% otherwise
                "mins": (round(sum(pt["mins"] or 0 for pt in weekly[name][short])) if in_sheet
                         else round(g["min"].sum() * FBREF_UPLIFT)), "club_matches": len(avail),
                "pct_available": round(club_played["min"].sum() / (len(avail) * 90) * 100) if avail else None,
                "injury_days": inj, "source": meta[name][short]["source"]})
        # 26/27 from the UP sheet's Fatigue Index tab (current, unlike the cached FBref page)
        fi = names[name] if isinstance(names, dict) else {}
        if fi and (fi.get("metrics") or {}).get("season_mins") is not None:
            games, m, a = fi.get("games", []), fi["metrics"], fi.get("apps") or {}
            lfc_games = max((g["n"] for p in names.values() for g in p.get("games", []) if g.get("n")), default=0)
            apps = sum(1 for g in games if (g["mins"] or 0) > 0)
            row = {"season": "26/27", "clubs": ["Liverpool"], "apps": apps,
                   "starts": max(0, apps - (a.get("sub_on") or 0)), "mins": int(m["season_mins"] or 0),
                   "club_matches": lfc_games,
                   "pct_available": round((m.get("lfc_mins") or 0) / (lfc_games * 90) * 100) if lfc_games else None,
                   "injury_days": next((r["injury_days"] for r in table.get(name, []) if r["season"] == "26/27"), 0),
                   "source": "up_sheet"}
            table[name] = [r for r in table.get(name, []) if r["season"] != "26/27"] + [row]
            meta.setdefault(name, {})["26/27"] = {"source": "up_sheet", "clubs": ["Liverpool"]}
        table.get(name, []).sort(key=lambda r: r["season"])
    return meta, table


def parse_fi_2526():
    if not FI_2526_PATH.exists():
        return {}
    ws = openpyxl.load_workbook(FI_2526_PATH, data_only=True)["2526"]
    weeks = [(c, _num(ws.cell(1, c).value)) for c in range(2, ws.max_column + 1)]
    out = {}
    for r in range(2, ws.max_row + 1):
        name = ws.cell(r, 1).value
        if name:
            name = str(name).strip()
            out[FI_2526_ALIAS.get(name, name)] = [
                {"week": w, "mins": _num(ws.cell(r, c).value)} for c, w in weeks if isinstance(w, int)]
    return out


# UP sheet short name -> FBref id, the key the Fatigue Index dashboard uses
FI_IDS = {
    "Alisson": "7a2e46a8", "Mamardashvilli": "d4b73232", "Woodman": "19e50035",
    "Frimpong": "74f2e748", "Bradley": "bbd67769", "Tsimi": "f315ca93", "Kerkez": "0ad53bdc",
    "Gomez": "7a11550b", "Araujo": "2bef2bca", "Jacquet": "cef70c94", "VVD": "e06683ca",
    "Chambers": "7d6af698", "Endo": "c149016b", "Mac": "83d074ff", "Gravenberch": "b8e740fb",
    "Szobo": "934e1968", "Barcola": "a0d55a09", "Munoz": "f8b5680f", "Chiesa": "b0f7e36c",
    "Gakpo": "1971591f", "Wirtz": "e7fcf289", "Ekiike": "5b92d896", "Isak": "8e92be30",
    "Nyoni": "1d3b3d77", "Rio": "022eca88", "McConnell": "bf973eeb", "Koumas": "d77edba6",
    "Leoni": "570888ce",
}
FATIGUE_DIR = HERE.parent / "fatigue"


FI_COMPONENT_INPUTS = {   # the raw reading behind each component, as the FI drawer shows it
    "season_load": "proj_pct", "min_acwr": "min_acwr", "hi_acwr": "hi_acwr",
    "sprint_spike": "sprint_acwr", "hi_pct_swing": "hi_pct_delta", "travel": "travel_km",
    "congestion": "days_since",
}


def build_fi_published(names):
    """The published Fatigue Index output per Liverpool player, from the Fatigue
    Index dashboard's own data: today's score, band and component breakdown
    (raw 0-100 score and points after the same renormalisation build.py uses),
    the weekly snapshot history, and the injury history -- the same merged spells
    (Transfermarkt + refreshes + injury_manual.csv) that feed injury_score(), with
    this season's club games missed from the Injuries tab."""
    import sys
    import pandas as pd
    sys.path.insert(0, str(FATIGUE_DIR))
    import build as fib
    core = json.loads((FATIGUE_DIR / "data" / "fatigue_data.json").read_text())
    as_of = pd.Timestamp(core["as_of"])
    players = {p["fbref_id"]: p for p in core["players"]}
    weights = core["weights"]
    want = {FI_IDS[nm] for nm in names if nm in FI_IDS}
    history = [(day, {q["fbref_id"]: q for q in s["players"] if q["fbref_id"] in want})
               for day, s in sorted(core["snapshots"].items())]
    inj_tab = json.loads((FATIGUE_DIR / "slim" / "fatigue-data" / "core.json").read_text())["inj_tab"]
    club_gm = {(s["f"], s["from"]): s.get("gs") for s in inj_tab["spells"]}
    inj = fib.load_injuries()
    d = lambda t: None if pd.isna(t) else t.date().isoformat()
    n = lambda v: None if pd.isna(v) else int(v)
    out = {}
    for name in names:
        fid = FI_IDS.get(name)
        if not fid:
            continue
        sp = inj[(inj["fbref_id"] == fid) & (inj["from"] <= as_of)].sort_values("from", ascending=False)
        spells = [{"from": d(s["from"]), "until": d(s["until"]), "injury": s["injury"],
                   "days": n(s["days"]), "games_missed": n(s["games_missed"]),
                   "club_games_missed": club_gm.get((fid, d(s["from"]))),
                   "current": bool(pd.isna(s["until"]) or s["until"] >= as_of)}
                  for _, s in sp.iterrows()]
        rets = sp.loc[sp["until"].notna() & (sp["until"] < as_of), "until"]
        p = players.get(fid, {})
        raw = dict(zip(fib.SCORE_ORDER, p.get("s") or []))
        present = {k: v for k, v in raw.items() if v is not None}
        wsum = sum(weights[k] for k in present)
        components = [{"key": k, "score": v, "weight": weights[k],
                       "points": round(v * weights[k] / wsum, 1) if wsum and v is not None else None,
                       "input": p.get(FI_COMPONENT_INPUTS[k]) if k in FI_COMPONENT_INPUTS else None}
                      for k, v in raw.items()]
        out[name] = {
            "fbref_id": fid, "as_of": core["as_of"],
            # scored the day before Liverpool's next fixture (build.py pre_match_players)
            "scored_as_of": p.get("fx_as_of") or core["as_of"], "next_fixture": p.get("fx_date"),
            "next_opp": p.get("fx_opp"), "next_venue": p.get("fx_venue"),
            "fi_index": p.get("index"), "fi_band": p.get("band"), "ranked": bool(p.get("q")),
            "components": components,
            "resp_nudge": round((p.get("resp_score") or 0) / 100 * core["resp_max_nudge"], 1),
            # one point the day before each Liverpool game (build.py prematch_history);
            # the weekly snapshots are the fallback for a build without it
            "history": core.get("prematch_hist", {}).get(fid) or
                       [{"d": snap[fid].get("fx_as_of") or day, "index": snap[fid]["index"], "band": snap[fid]["band"]}
                        for day, snap in history if fid in snap],
            "prior_injury_score": fib.injury_score(sp, as_of) if len(sp) else 0.0,
            "career_spells": len(sp),
            "spells_last_365": int((sp["from"] >= as_of - pd.Timedelta(days=365)).sum()),
            "last_return": d(rets.max()) if len(rets) else None,
            "current": next((s for s in spells if s["current"]), None),
            "spells": spells,
        }
    return out


FI_SERIES = FATIGUE_DIR / "slim" / "fatigue-data" / "series.json"


def add_running_weekly():
    """Weekly distance / HSR / sprint per player for the Running load charts:
    up_running_weekly.py reads the Fatigue Index's per-match series and writes
    a `running_weekly` key into data.json in place."""
    import subprocess
    import sys
    subprocess.run([sys.executable, str(HERE / "up_running_weekly.py"), str(FI_SERIES), str(OUT_PATH)], check=True)


def main():
    download_sheet()
    wb = openpyxl.load_workbook(XLSX_PATH, data_only=True)

    dashboard = parse_dashboard_tab(wb["Player Dashboard"]) if "Player Dashboard" in wb.sheetnames else {}
    internationals = parse_internationals_tab(wb["Internationals"]) if "Internationals" in wb.sheetnames else {}
    big_goals = parse_big_goals_tab(wb["Big Goals"]) if "Big Goals" in wb.sheetnames else None
    team_dashboard = parse_team_dashboard_tab(wb["Team Dashboard"]) if "Team Dashboard" in wb.sheetnames else None

    barts_path = HERE / "barts_matches.json"
    barts_meta = {m["tab"]: {k: m[k] for k in ("opponent", "venue", "date", "competition", "score_for", "score_against", "result")}
                  for m in json.loads(barts_path.read_text())["matches_meta"]} if barts_path.exists() else {}
    match_tabs = [n for n in wb.sheetnames if n not in NON_MATCH_TABS]
    match_records = []
    matches_meta = []
    for tab in match_tabs:
        # a new tab falls back on what fetch_barts_matches.py read off Barts' page
        meta = MATCH_META.get(tab) or barts_meta.get(tab)
        if not meta:
            print(f"WARNING: no MATCH_META entry for tab '{tab}', skipping")
            continue
        players = parse_match_tab(wb[tab])
        if not players:
            # tab exists but hasn't been filled yet -- leave the date to Dr Barts
            print(f"NOTE: tab '{tab}' is empty, skipping (Dr Barts fills it if available)")
            continue
        matches_meta.append({"tab": tab, **meta, "player_count": len(players)})
        for player, stats in players.items():
            match_records.append({
                "player": player,
                "match": tab,
                "competition": meta["competition"],
                "date": meta["date"],
                "opponent": meta["opponent"],
                "venue": meta["venue"],
                "stats": stats,
            })

    # include externally-sourced cup match if present (merged in by fill_cup_match.py)
    cup_path = HERE / "cup_matches.json"
    if cup_path.exists():
        cup_data = json.loads(cup_path.read_text())
        # a sheet tab for the same date wins over the lighter public box score
        sheet_dates = {m["date"] for m in matches_meta}
        cup_tabs = {m["tab"] for m in cup_data["matches_meta"] if m["date"] not in sheet_dates}
        matches_meta.extend(m for m in cup_data["matches_meta"] if m["tab"] in cup_tabs)
        match_records.extend(r for r in cup_data["match_records"] if r["match"] in cup_tabs)

    # Fill matches the sheet has no tab for yet from Dr Barts' public match
    # dashboards (written by fetch_barts_matches.py). A sheet tab for the same
    # date always wins; a Barts match replaces the lighter FotMob box score in
    # cup_matches.json for the same date.
    matches_meta, match_records = merge_barts(matches_meta, match_records)

    fill_ucl_distance(match_records)

    for r in match_records:
        mins = MINS_OVERRIDE.get((r["date"], r["player"]))
        if mins is None:
            continue
        st = r["stats"]
        print(f"minutes override: {r['player']} {r['date']} {st.get('Mins')} -> {mins}")
        st["Mins"] = mins
        if isinstance(st.get("PC"), (int, float)):
            st["PC90"] = round(st["PC"] / mins * 90, 2)

    xt100 = add_xt_per_100(match_records, dashboard)
    leaderboards = build_leaderboards(match_records)
    season_high_events = build_season_high_events(match_records)

    out = {
        "generated_from": EXPORT_URL,
        "dashboard_season_totals": dashboard,
        "internationals": internationals,
        **({"big_goals": big_goals} if big_goals else {}),
        **({"team_dashboard": team_dashboard} if team_dashboard else {}),
        "matches_meta": matches_meta,
        "match_records": match_records,
        "leaderboards": leaderboards,
        "season_high_events": season_high_events,
        "lfc_competitions": sorted(LFC_COMPETITIONS),
        "xt100": xt100,
        "fatigue_index": parse_fatigue_tab(wb["Fatigue Index"]) if "Fatigue Index" in wb.sheetnames else {},
        "weekly_2526": parse_fi_2526(),
    }
    out["fi_published"] = build_fi_published(out["fatigue_index"])
    # current squad only: departed players' history isn't shown anywhere
    out["weekly_history"] = {n: s for n, s in parse_weekly_history().items() if n in out["fatigue_index"]}
    spells = {n: [{**s, "as_of": p["as_of"]} for s in p["spells"]] for n, p in out["fi_published"].items()}
    out["career_meta"], out["career_table"] = build_career(out["fatigue_index"], out["weekly_history"], spells)
    OUT_PATH.write_text(json.dumps(out, default=str, separators=(",", ":")))
    print(f"wrote {OUT_PATH} ({len(match_records)} match_records, {len(leaderboards)} metrics)")
    add_running_weekly()


if __name__ == "__main__":
    main()
