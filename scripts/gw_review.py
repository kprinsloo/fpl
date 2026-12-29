"""Build the gameweek review data for the dashboard's "Gameweek Reviews" tab.

For the latest finished gameweek it writes docs/data/reviews/<gw>.json with:
  - Top performers: the 20 highest scorers.
  - Worst performers: players owned by at least 10% of managers, fewest
    points first (ties: more-owned first). Players who didn't play stay in.
  - One table per match with every player who featured.
and adds the gameweek to docs/data/reviews/index.json.

Each row has the points from every scoring category, total points, form and
% owned as at the refresh that first built it. An existing file is left
alone (unless --gw names it), so each review keeps its figures from the time.

Points per category come from the official FPL breakdown saved by
fetch_fpl.py ("ex" in the gameweek cache). Older cache files don't have it,
so they are worked out from the stat counts with this season's scoring
rules, and each row is checked against FPL's own total.

Usage:
  python scripts/gw_review.py          # latest finished gameweek
  python scripts/gw_review.py --gw 17  # a given gameweek (rebuilds it)
"""
import argparse
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from fpl_api import ROOT, finished_gws, read_json, write_json  # noqa: E402

POSITIONS = {1: "GKP", 2: "DEF", 3: "MID", 4: "FWD"}
FIRST_GW = 17  # reviews start here (earlier weeks weren't wanted)
TOP_N = 20
WORST_N = 20
WORST_MIN_OWN = 10.0
DC_THRESHOLD = {"GKP": None, "DEF": 10, "MID": 12, "FWD": 12}

# Report columns: (header, title, official identifiers summed into it)
CATS = [
    ("App", "Appearance (minutes)", ["minutes"]),
    ("G", "Goals", ["goals_scored"]),
    ("A", "Assists", ["assists"]),
    ("CS", "Clean sheet", ["clean_sheets"]),
    ("GC", "Goals conceded", ["goals_conceded"]),
    ("Sv", "Saves", ["saves"]),
    ("DC", "Defensive contributions", ["defensive_contribution"]),
    ("Bon", "Bonus", ["bonus"]),
    ("Card", "Yellow and red cards", ["yellow_cards", "red_cards"]),
    ("Oth", "Penalties saved or missed, own goals", ["penalties_saved", "penalties_missed", "own_goals"]),
]
KNOWN = {i for _, _, ids in CATS for i in ids}


def computed_points(s, pos, rules):
    """Points per official identifier, worked out from stat counts."""
    m = s.get("minutes", 0)
    if m <= 0:
        return {}
    pts = {"minutes": rules["long_play"] if m >= 60 else rules["short_play"]}
    pts["goals_scored"] = s.get("goals_scored", 0) * rules["goals_scored"][pos]
    pts["assists"] = s.get("assists", 0) * rules["assists"]
    pts["clean_sheets"] = (s.get("clean_sheets", 0) * rules["clean_sheets"][pos]) if m >= 60 else 0
    pts["goals_conceded"] = (s.get("goals_conceded", 0) // 2) * rules["goals_conceded"][pos]
    pts["saves"] = (s.get("saves", 0) // 3) * rules["saves"]
    th = DC_THRESHOLD.get(pos)
    pts["defensive_contribution"] = rules["defensive_contribution"][pos] if th and s.get("defensive_contribution", 0) >= th else 0
    pts["bonus"] = s.get("bonus", 0) * rules["bonus"]
    for k in ("yellow_cards", "red_cards", "penalties_saved", "penalties_missed", "own_goals"):
        pts[k] = s.get(k, 0) * rules[k]
    return {k: int(v) for k, v in pts.items() if v}


def to_cats(pts):
    row = {h: 0 for h, _, _ in CATS}
    for h, _, ids in CATS:
        row[h] = sum(pts.get(i, 0) for i in ids)
    extra = sum(v for k, v in pts.items() if k not in KNOWN)  # any new FPL category
    if extra:
        row["Oth"] += extra
    return row


def build(season_dir, gw):
    boot = read_json(os.path.join(season_dir, "bootstrap.json"))
    fixtures = read_json(os.path.join(season_dir, "fixtures.json"), [])
    gd = read_json(os.path.join(season_dir, "gw", f"{gw}.json"))
    if not gd:
        raise SystemExit(f"No cached data for GW{gw}")
    rules = boot["game_config"]["scoring"]
    teams = {t["id"]: t for t in boot["teams"]}
    els = {str(e["id"]): e for e in boot["elements"]}
    fxs = sorted((f for f in fixtures if f.get("event") == gw and f.get("finished")),
                 key=lambda f: (f.get("kickoff_time") or "", f["id"]))
    fx_ids = {f["id"] for f in fxs}

    players, by_fixture, mismatches = [], {f["id"]: [] for f in fxs}, []
    for pid, s in gd["players"].items():
        el = els.get(pid)
        if not el:
            continue
        pos = POSITIONS.get(el["element_type"], "MID")
        base = {"name": el["web_name"], "team": teams[el["team"]]["short_name"], "pos": pos,
                "form": float(el.get("form") or 0), "own": float(el.get("selected_by_percent") or 0)}
        total = int(s.get("total_points", 0))
        mins = int(s.get("minutes", 0))
        ex = gd.get("ex", {}).get(pid)
        if ex:
            per_fx = [(fid, pts) for fid, pts in ex if fid in fx_ids or not fx_ids]
        else:
            fids = gd.get("fx", {}).get(pid) or [f["id"] for f in fxs if el["team"] in (f["team_h"], f["team_a"])]
            if len(fids) > 1 and mins > 0:
                per_fx = [(None, computed_points(s, pos, rules))]  # double GW without a split
            else:
                per_fx = [(fids[0] if fids else None, computed_points(s, pos, rules))]
        whole = {}
        for _, pts in per_fx:
            for k, v in pts.items():
                whole[k] = whole.get(k, 0) + v
        cats = to_cats(whole)
        if sum(cats.values()) != total:
            mismatches.append(f'{base["name"]} ({base["team"]}): categories {sum(cats.values())}, FPL {total}')
            cats["Oth"] += total - sum(cats.values())
        players.append({**base, "min": mins, "pts": total, "cats": cats})
        if mins > 0:
            for fid, pts in per_fx:
                if fid in by_fixture and (pts or len(per_fx) == 1):
                    c = to_cats(pts)
                    by_fixture[fid].append({**base, "min": None if len(per_fx) > 1 else mins,
                                            "pts": sum(c.values()), "cats": c})
    top = sorted(players, key=lambda p: (-p["pts"], -p["own"]))[:TOP_N]
    pool = [p for p in players if p["own"] >= WORST_MIN_OWN]
    worst = sorted(pool, key=lambda p: (p["pts"], -p["own"]))[:WORST_N]
    matches = []
    for f in fxs:
        h, a = teams[f["team_h"]]["short_name"], teams[f["team_a"]]["short_name"]
        title = f'{h} {f.get("team_h_score")}–{f.get("team_a_score")} {a}'
        rows = sorted(by_fixture[f["id"]], key=lambda p: (-p["pts"], p["team"] != h, p["name"]))
        matches.append((title, rows))
    return {"gw": gw, "top": top, "worst": worst, "pool": len(pool), "matches": matches,
            "mismatches": mismatches, "avg": next((e.get("average_entry_score") for e in boot["events"] if e["id"] == gw), None),
            "high": next((e.get("highest_score") for e in boot["events"] if e["id"] == gw), None)}


def row(p):
    return {"n": p["name"], "t": p["team"], "p": p["pos"], "m": p["min"], "c": [p["cats"][h] for h, _, _ in CATS],
            "pts": p["pts"], "f": p["form"], "o": p["own"]}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--gw", type=int)
    args = ap.parse_args()

    data = os.path.join(ROOT, "data")
    season = next(d for d in sorted(os.listdir(data), reverse=True)
                  if os.path.exists(os.path.join(data, d, "bootstrap.json")))
    season_dir = os.path.join(data, season)
    gws = finished_gws(read_json(os.path.join(season_dir, "bootstrap.json")))
    gw = args.gw or (gws[-1] if gws else None)
    if not gw or (gw < FIRST_GW and not args.gw):
        print(f"No gameweek review to build (latest finished GW: {gw}, reviews start at GW{FIRST_GW})")
        return
    out_dir = os.path.join(ROOT, "docs", "data", "reviews")
    if os.path.exists(os.path.join(out_dir, f"{gw}.json")) and not args.gw:
        print(f"GW{gw} review already built; leaving it as it was")
        return
    r = build(season_dir, gw)
    if r["mismatches"]:
        print(f"Warning: {len(r['mismatches'])} rows didn't add up (difference put in Oth):")
        for m in r["mismatches"][:20]:
            print("  " + m)
    write_json(os.path.join(out_dir, f"{gw}.json"), {
        "season": season, "gw": gw, "avg": r["avg"], "high": r["high"],
        "min_own": WORST_MIN_OWN, "pool": r["pool"],
        "top": [row(p) for p in r["top"]], "worst": [row(p) for p in r["worst"]],
        "matches": [{"title": t, "rows": [row(p) for p in rows]} for t, rows in r["matches"]],
    })
    idx_path = os.path.join(out_dir, "index.json")
    idx = read_json(idx_path, {})
    if idx.get("season") != season:
        idx = {"season": season, "gws": []}
    idx["gws"] = sorted(set(idx["gws"]) | {gw})
    idx["cats"] = [[h, t] for h, t, _ in CATS]
    write_json(idx_path, idx)
    print(f"GW{gw} review: {len(r['matches'])} matches, {sum(len(x) for _, x in r['matches'])} match rows")


if __name__ == "__main__":
    main()
