#!/usr/bin/env python3
"""Build the "Physical Performance Desk" dashboard from the FotMob physical CSVs.

    python build_perf_desk.py            # -> ../perf_desk.html  (+ perf_desk_data.json)

Reads data/physical_all_player.csv + data/physical_all_team.csv (season 2026),
collates per-player and per-team season figures in the shape the dashboard's
embedded JS expects, and swaps them into the live page.

The page itself (markup, CSS, JS) is edited on GitHub: the template is
physical-performance-desk.html in the local clone, which update_all.sh pulls
first (3 Dec 2026; before that a separate _perf_desk_shell.html undid page edits).
push_to_github.sh runs this again after its own pull, so an edit made during a
run is kept too.

Positions (GK/DEF/MID/FWD) are read from perf_desk_positions.json, a hand-kept
name->pos map (the FotMob formation-slot codes don't split cleanly, and the
desk carries a manual call for wingers). New names not in the map get a
best-effort guess from position_id and are printed for review so the map can
be topped up.

Re-run whenever new rounds have been scraped; then republish ../perf_desk.html
to the "Physical Performance Desk" artifact.
"""
import datetime as dt
import json
import re
from pathlib import Path

import numpy as np
import pandas as pd

HERE = Path(__file__).resolve().parent
DATA = HERE / "data"
PAGE = HERE.parents[1] / "fatigue-index-dashboards/physical-performance-desk.html"
POSMAP = HERE / "perf_desk_positions.json"
OUT_JSON = HERE / "perf_desk_data.json"
OUT_HTML = HERE.parent / "perf_desk.html"
SEASON = 2026

# raw FotMob club name -> label used in the players table / the teams table
TEAM_PLAYER = {
    "Bournemouth": "Bournemouth", "Brighton and Hove Albion": "Brighton",
    "Manchester City": "Man City", "Manchester United": "Man United",
    "Newcastle United": "Newcastle", "Tottenham Hotspur": "Tottenham",
}
TEAM_TEAMS = {
    "Bournemouth": "AFC Bournemouth", "Brighton and Hove Albion": "Brighton & Hove Albion",
    "Manchester City": "Man City", "Manchester United": "Man United",
    "Newcastle United": "Newcastle", "Tottenham Hotspur": "Tottenham",
}

# English top-flight clubs -- FotMob spells them differently in the player CSV
# ("Bournemouth", "Brighton and Hove Albion") vs the team CSV ("AFC Bournemouth",
# "Brighton & Hove Albion"); both forms are listed. The CL CSV also carries the
# foreign opponents, and this desk is PL-clubs-only.
ENGLISH_CLUBS = {
    "Arsenal", "Aston Villa", "Bournemouth", "AFC Bournemouth", "Brentford",
    "Brighton & Hove Albion", "Brighton and Hove Albion", "Chelsea", "Coventry City",
    "Crystal Palace", "Everton", "Fulham", "Hull City", "Ipswich Town", "Leeds United",
    "Liverpool", "Manchester City", "Manchester United", "Newcastle United",
    "Nottingham Forest", "Sunderland", "Tottenham Hotspur", "West Ham United",
    "Wolverhampton Wanderers",
}


def canonicalise_names(df):
    """One display name per FotMob player_id. FotMob spells some names differently
    between feeds and even from week to week ("Miloš Kerkez" / "Milos Kerkez",
    "Ferdi Kadıoğlu" / "Ferdi Kadioglu" -- the dotless i doesn't ascii-fold, so
    folding alone split him into two rows). The player_id is stable, so key on
    it and show the spelling used most in that player's Premier League rows."""
    pref = df[df["comp"] == "PL"] if (df["comp"] == "PL").any() else df
    canon = pref.groupby("player_id")["player"].agg(lambda s: s.mode().iat[0]).to_dict()
    canon_all = df.groupby("player_id")["player"].agg(lambda s: s.mode().iat[0]).to_dict()
    df = df.copy()
    df["player"] = df["player_id"].map(lambda i: canon.get(i, canon_all[i]))
    return df


def r(x, n):
    if x is None or (isinstance(x, float) and (np.isnan(x) or np.isinf(x))):
        return None
    return round(float(x), n)


def guess_pos(pid, is_gk):
    if is_gk or pid in (0, 11):
        return "GK"
    if pid in (1, 2, 3):           # generic slot on sub appearances -> unknown-ish
        return "MID"
    if 31 <= pid <= 59:
        return "DEF"
    if 60 <= pid <= 89:
        return "MID"
    if pid >= 90:
        return "FWD"
    return "MID"


def per90(total, minutes):
    return r(total / minutes * 90, 2) if minutes else None


def build_players(pl, posmap):
    pl = pl.copy()
    pl["is_gk"] = pl["is_gk"].map(lambda v: str(v).strip().lower() in ("true", "1"))
    for c in ("minutes", "dist_m", "running_m", "sprint_m", "sprints", "top_speed_kmh"):
        pl[c] = pd.to_numeric(pl[c], errors="coerce")

    rows, new_names = [], []
    for _pid, g in pl.groupby("player_id"):
        name = g["player"].iat[0]
        mins = g["minutes"].sum()
        if mins <= 0:
            continue
        club_raw = g["team"].mode().iat[0]
        pos = posmap.get(name)
        if pos is None:
            pid = int(g["position_id"].mode().iat[0]) if len(g["position_id"].mode()) else 0
            pos = guess_pos(pid, bool(g["is_gk"].mode().iat[0]))
            new_names.append((name, club_raw, pos))

        dist_km = g["dist_m"].sum() / 1000
        run_km = g["running_m"].sum() / 1000
        # per the source: sprint fields read "—" for GKs and very short cameos
        # (the `sprints` column is blank). Those appearances are dropped from the
        # per-90 sprint rates rather than counted as zero.
        spr_g = g[g["sprints"].notna()]
        spr_mins = spr_g["minutes"].sum()
        spr_dist = spr_g["sprint_m"].sum()
        spr_cnt = spr_g["sprints"].sum()
        sprints_total = g["sprints"].fillna(0).sum()
        spr_dist_total = g["sprint_m"].fillna(0).sum()

        rows.append(dict(
            name=name, team=TEAM_PLAYER.get(club_raw, club_raw), pos=pos,
            apps=int(g["match_id"].nunique()), minutes=r(mins, 0),
            topSpeed=r(g["top_speed_kmh"].max(), 1),
            distance=r(dist_km, 2), distancePer90=per90(dist_km, mins),
            running=r(run_km, 2), runningPer90=per90(run_km, mins),
            sprintDist=r(spr_dist_total, 0),
            sprintDistPer90=(r(spr_dist / spr_mins * 90, 1) if spr_mins else None),
            sprints=r(sprints_total, 0),
            sprintsPer90=(r(spr_cnt / spr_mins * 90, 1) if spr_mins else None),
            sprintIntensity=r(sprints_total / dist_km, 2) if dist_km else 0.0,
        ))
    rows.sort(key=lambda x: x["name"])
    return rows, new_names


def build_teams(tm):
    tm = tm.copy()
    for c in ("dist_m", "running_m", "sprint_m", "sprints"):
        tm[c] = pd.to_numeric(tm[c], errors="coerce")
    rows = []
    for club_raw, g in tm.groupby("team"):
        n = g["match_id"].nunique()
        dist_km = g["dist_m"].sum() / 1000
        run_km = g["running_m"].sum() / 1000
        spr_km = g["sprint_m"].sum() / 1000
        sprints = g["sprints"].sum()
        rows.append(dict(
            team=TEAM_TEAMS.get(club_raw, club_raw), matches=int(n),
            distance=r(dist_km, 1), distanceAvg=r(dist_km / n, 1),
            running=r(run_km, 1), runningAvg=r(run_km / n, 1),
            hsrPct=r(run_km / dist_km * 100, 1) if dist_km else 0.0,
            sprintDistKm=r(spr_km, 1), sprintDistKmAvg=r(spr_km / n, 1),
            sprints=r(sprints, 0), sprintsAvg=r(sprints / n, 1),
            sprintIntensity=r(sprints / dist_km, 2) if dist_km else 0.0,
        ))
    rows.sort(key=lambda x: -(x["distanceAvg"] or 0))
    return rows


def last_fixture(df):
    df = df.copy()
    df["date"] = pd.to_datetime(df["date"])
    last = df.sort_values("date").iloc[-1]
    home, away = ((last["team"], last["opponent"]) if last["h_a"] == "h"
                  else (last["opponent"], last["team"]))
    return f"{home} v {away}", last["date"].strftime("%-d %b %Y")


def pl_round_meta(pl):
    n = pl["match_id"].nunique()
    rounds, part = n // 10, n % 10
    rng = f"1–{rounds}" + (f" + {part} of {rounds + 1}" if part else "")
    fixture, last_dt = last_fixture(pl)
    return dict(round=f"PL rounds {rng}", matches=int(n), last_dt=last_dt,
               chip=f"Premier League rounds {rng} &middot; last {fixture}, {last_dt}",
               note=f"current through Premier League round {rng} ({fixture}, {last_dt})")


def cl_round_meta(pl):
    eng = pl[pl["team"].isin(ENGLISH_CLUBS)]
    n = eng["match_id"].nunique()
    clubs = eng["team"].nunique()
    fixture, last_dt = last_fixture(eng)
    md = f"Matchday {n // clubs}" if clubs and n % max(clubs, 1) == 0 else f"{n} matches"
    return dict(round=f"CL {md}", matches=int(n), last_dt=last_dt,
               chip=f"Champions League {md} &middot; {n} PL-club matches &middot; last {fixture}, {last_dt}",
               note=f"Champions League {md} ({n} matches involving PL clubs, latest {fixture}, {last_dt})")


def build_scope(pl, tm, posmap, english_only):
    if english_only:
        pl = pl[pl["team"].isin(ENGLISH_CLUBS)]
        tm = tm[tm["team"].isin(ENGLISH_CLUBS)]
    players, new_names = build_players(pl, posmap)
    teams = build_teams(tm)
    return dict(players=players, teams=teams), new_names


def fill_page(html, payload, status, rounds_note):
    """The live page with its data block, status chip and source note replaced."""
    data = json.dumps(payload, separators=(",", ":")).replace("</", "<\\/")
    pat = re.compile(r'(<script id="dashboard-data" type="application/json">).*?(</script>)', re.S)
    if len(pat.findall(html)) != 1:
        raise SystemExit(f'{PAGE.name} needs exactly one <script id="dashboard-data"> block')
    html = pat.sub(lambda m: m.group(1) + data + m.group(2), html)
    for what, pats in (
        ("status chip", [(r'(<span id="status-text">).*?(</span>)', status)]),
        ("source note", [(r'(<span id="rounds-note">).*?(</span>)', rounds_note),
                         # first run on a page without the span: find the sentence and add it
                         (r'(\(fotmob_physical_scraper\.py\) &mdash; ).*?(\. Player sprint fields)',
                          f'<span id="rounds-note">{rounds_note}</span>')])):
        for rx, new in pats:
            html, n = re.subn(rx, lambda m, new=new: m.group(1) + new + m.group(2), html, count=1, flags=re.S)
            if n:
                break
        else:
            print(f"WARN: no {what} found in {PAGE.name}, left as it is")
    return html


def main():
    pl_all = pd.read_csv(DATA / "physical_all_player.csv")
    tm_all = pd.read_csv(DATA / "physical_all_team.csv")
    pl_all = pl_all[pl_all["season"] == SEASON]
    tm_all = tm_all[tm_all["season"] == SEASON]
    if "comp" not in pl_all.columns:            # pre-migration fallback
        pl_all["comp"] = "PL"; tm_all["comp"] = "PL"
    pl_all = canonicalise_names(pl_all)
    posmap = json.loads(POSMAP.read_text()) if POSMAP.exists() else {}
    today = dt.date.today().strftime("%-d %b %Y")

    pl_p, pl_t = pl_all[pl_all.comp == "PL"], tm_all[tm_all.comp == "PL"]
    cl_p, cl_t = pl_all[pl_all.comp == "UCL"], tm_all[tm_all.comp == "UCL"]
    has_cl = len(cl_p) > 0

    scopes, all_new = {}, []
    s, nn = build_scope(pl_p, pl_t, posmap, english_only=False)
    scopes["pl"] = s; all_new += nn
    if has_cl:
        s, nn = build_scope(cl_p, cl_t, posmap, english_only=True); scopes["cl"] = s; all_new += nn
        # "Both": every 2026 row for a PL club, PL + CL together
        s, nn = build_scope(pl_all, tm_all, posmap, english_only=True); scopes["all"] = s; all_new += nn

    plm = pl_round_meta(pl_p)
    comp_meta = {"pl": plm}
    if has_cl:
        clm = cl_round_meta(cl_p)
        comp_meta["cl"] = clm
        comp_meta["all"] = dict(
            round="PL + Champions League",
            matches=int(pl_all[pl_all.team.isin(ENGLISH_CLUBS)]["match_id"].nunique()),
            chip=f"{plm['round']} + {clm['round']} &middot; both competitions combined",
            note=f"{plm['note']}; plus {clm['note'].lower()}")
    for m in comp_meta.values():                       # entity-encode dashes for the no-charset shell
        for k in ("round", "chip", "note"):
            m[k] = m[k].replace("–", "&ndash;")
    meta = dict(
        source="FotMob Opta Vision (via fotmob_physical_scraper.py, nightly on your Mac)",
        pulled=today, has_cl=has_cl,
        comp_labels={"pl": "Premier League", "cl": "Champions League", "all": "Both"},
        comp_meta=comp_meta,
    )

    payload = dict(scopes=scopes, meta=meta)
    OUT_JSON.write_text(json.dumps(payload, separators=(",", ":")))

    status = f"{comp_meta['pl']['chip']} &middot; refreshed nightly"
    rounds_note = comp_meta["pl"]["note"]
    if has_cl:
        rounds_note += f"; {comp_meta['cl']['note']}"
    html = fill_page(PAGE.read_text(encoding="utf-8"), payload, status, rounds_note)
    OUT_HTML.write_text(html, encoding="utf-8")

    print(f"PL: {len(scopes['pl']['players'])} players / {len(scopes['pl']['teams'])} teams "
          f"({pl_p['match_id'].nunique()} matches)")
    if has_cl:
        print(f"CL: {len(scopes['cl']['players'])} players / {len(scopes['cl']['teams'])} teams "
              f"({cl_p[cl_p.team.isin(ENGLISH_CLUBS)]['match_id'].nunique()} PL-club matches)")
        print(f"Both: {len(scopes['all']['players'])} players / {len(scopes['all']['teams'])} teams")
    print(f"wrote {OUT_JSON.name} + {OUT_HTML}  ({len(html)/1024:.0f} KB)")
    seen = set()
    dedup = [(n, c, p) for n, c, p in all_new if not (n in seen or seen.add(n))]
    if dedup:
        print(f"\n{len(dedup)} new name(s) auto-assigned a position "
              f"(add to {POSMAP.name} to override):")
        for name, club, pos in dedup:
            print(f"  {name:28} {club:26} -> {pos}")


if __name__ == "__main__":
    main()
