"""Build and email the weekly gameweek review.

The email body has two tables for the latest finished gameweek:
  - Top performers: the 20 highest scorers.
  - Worst performers: players owned by at least 10% of managers, fewest
    points first (ties: more-owned first). Players who didn't play stay in.
An HTML attachment has one table per match with every player who featured.

Each table shows the points from every scoring category, total points,
form and % owned (as at this refresh).

Points per category come from the official FPL breakdown saved by
fetch_fpl.py ("ex" in the gameweek cache). Older cache files don't have it,
so they are worked out from the stat counts with this season's scoring
rules, and each row is checked against FPL's own total.

Usage:
  python scripts/gw_review.py                 # build, and send if not sent yet
  python scripts/gw_review.py --out DIR       # also write the HTML files to DIR
  python scripts/gw_review.py --dry-run       # build only, never send
  python scripts/gw_review.py --gw 17 --force # a given GW, even if already sent

Sending uses Gmail SMTP and needs two environment variables (repository
secrets in the workflow): REVIEW_EMAIL (sender and recipient) and
GMAIL_APP_PASSWORD. Without them the email is skipped. The address is never
printed. The last GW sent is kept in data/<season>/review_sent.json.
"""
import argparse
import html
import os
import smtplib
import sys
from email.message import EmailMessage

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from fpl_api import ROOT, finished_gws, read_json, season_of, write_json  # noqa: E402

POSITIONS = {1: "GKP", 2: "DEF", 3: "MID", 4: "FWD"}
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


# ---- HTML (inline styles, so Gmail keeps them) ----
# Kept short: the email body must stay under Gmail's ~102 KB clipping limit.
# Font size and centring are set once on the table and inherited.
TH = "padding:3px 4px;background:#37003c;color:#fff"
TD = "padding:2px 4px;border-bottom:1px solid #ddd"
TDL = TD + ";text-align:left"


def cell(v, style=TD):
    return f'<td style="{style}">{"" if v in (0, None, "") else html.escape(str(v))}</td>'


def table(rows, show_min=True):
    heads = ["Player", "Team", "Pos"] + (["Min"] if show_min else []) + [h for h, _, _ in CATS] + ["Pts", "Form", "Own%"]
    titles = {h: t for h, t, _ in CATS}
    out = ['<table style="border-collapse:collapse;font-family:Arial,sans-serif;font-size:12px;text-align:center;margin-bottom:14px" cellspacing="0">', "<tr>"]
    for h in heads:
        out.append(f'<th style="{TH}" title="{html.escape(titles.get(h, h))}">{h}</th>')
    out.append("</tr>")
    for i, p in enumerate(rows):
        bg = "#f6f3f7" if i % 2 else "#ffffff"
        r = [f'<tr style="background:{bg}">', cell(p["name"], TDL), cell(p["team"]), cell(p["pos"])]
        if show_min:
            r.append(cell("didn't play" if not p["min"] else p["min"]) if p["min"] is not None else cell("DGW"))
        r += [cell(p["cats"][h]) for h, _, _ in CATS]
        r.append(f'<td style="{TD};font-weight:bold">{p["pts"]}</td>')
        r += [cell(f'{p["form"]:.1f}'), cell(f'{p["own"]:.1f}')]
        r.append("</tr>")
        out.append("".join(r))
    out.append("</table>")
    return "\n".join(out)


def legend():
    keys = ", ".join(f"<b>{h}</b> {t.lower()}" for h, t, _ in CATS)
    return (f'<p style="font-family:Arial,sans-serif;font-size:11px;color:#666">Columns are points, not counts: {keys}. '
            "Form and % owned are as at this week's refresh. Blank means 0.</p>")


def page(title, body):
    return (f'<!DOCTYPE html><html><head><meta charset="utf-8"><title>{html.escape(title)}</title></head>'
            f'<body style="font-family:Arial,sans-serif;color:#222;margin:12px">{body}</body></html>')


def render(r):
    gw = r["gw"]
    h2 = 'style="font-family:Arial,sans-serif;color:#37003c;font-size:16px;margin:16px 0 6px"'
    intro = ""
    if r["avg"] is not None:
        intro += f'Manager average {r["avg"]}, highest {r["high"]}.'
    body = [f'<h1 style="font-family:Arial,sans-serif;color:#37003c;font-size:20px">FPL Gameweek {gw} review</h1>',
            f'<p style="font-size:13px">{html.escape(intro)} The match-by-match tables are in the attachment.</p>',
            f"<h2 {h2}>Top {TOP_N} performers</h2>", table(r["top"]),
            f"<h2 {h2}>Worst performers (owned by {WORST_MIN_OWN:.0f}% or more)</h2>",
            f'<p style="font-size:12px;color:#555">{r["pool"]} players were owned by {WORST_MIN_OWN:.0f}% or more; '
            f"the {min(WORST_N, r['pool'])} with the fewest points are shown, more-owned first on ties.</p>",
            table(r["worst"]), legend(),
            '<p style="font-size:11px;color:#666">Dashboard: <a href="https://kprinsloo.github.io/fpl/">kprinsloo.github.io/fpl</a></p>']
    email = page(f"FPL GW{gw} review", "\n".join(body))
    att = [f'<h1 style="color:#37003c;font-size:20px">FPL Gameweek {gw}: match tables</h1>', legend()]
    for title, rows in r["matches"]:
        att.append(f"<h2 {h2}>{html.escape(title)}</h2>")
        att.append(table(rows, show_min=True))
    attachment = page(f"FPL GW{gw} match tables", "\n".join(att))
    return email, attachment


def send(subject, email_html, att_html, att_name):
    addr, pw = os.environ.get("REVIEW_EMAIL", "").strip(), os.environ.get("GMAIL_APP_PASSWORD", "").replace(" ", "")
    if not addr or not pw:
        return "skipped (REVIEW_EMAIL / GMAIL_APP_PASSWORD secrets not set)"
    msg = EmailMessage()
    msg["Subject"], msg["From"], msg["To"] = subject, addr, addr
    msg.set_content("Your FPL gameweek review. Open this email in a client that shows HTML.")
    msg.add_alternative(email_html, subtype="html")
    msg.add_attachment(att_html.encode("utf-8"), maintype="text", subtype="html", filename=att_name)
    with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=60) as s:
        s.login(addr, pw)
        s.send_message(msg)
    return "sent"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--gw", type=int)
    ap.add_argument("--out")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--force", action="store_true")
    args = ap.parse_args()

    season = None
    data = os.path.join(ROOT, "data")
    for d in sorted(os.listdir(data), reverse=True):
        if os.path.exists(os.path.join(data, d, "bootstrap.json")):
            season = d
            break
    season_dir = os.path.join(data, season)
    boot = read_json(os.path.join(season_dir, "bootstrap.json"))
    season = season_of(boot)
    gws = finished_gws(boot)
    gw = args.gw or (gws[-1] if gws else None)
    if not gw:
        print("No finished gameweek yet")
        return
    r = build(season_dir, gw)
    if r["mismatches"]:
        print(f"Warning: {len(r['mismatches'])} rows didn't add up (difference put in Oth):")
        for m in r["mismatches"][:20]:
            print("  " + m)
    email_html, att_html = render(r)
    print(f"GW{gw}: email {len(email_html.encode()) / 1024:.0f} KB, attachment {len(att_html.encode()) / 1024:.0f} KB, "
          f"{len(r['matches'])} matches, {sum(len(x) for _, x in r['matches'])} match rows")
    if args.out:
        os.makedirs(args.out, exist_ok=True)
        with open(os.path.join(args.out, f"gw{gw}-review.html"), "w", encoding="utf-8") as f:
            f.write(email_html)
        with open(os.path.join(args.out, f"gw{gw}-match-tables.html"), "w", encoding="utf-8") as f:
            f.write(att_html)
    if args.dry_run:
        return
    marker = os.path.join(season_dir, "review_sent.json")
    sent = read_json(marker, {})
    status = f"already sent for GW{gw}"
    if args.force or sent.get("gw") != gw:
        try:
            status = send(f"FPL Gameweek {gw} review", email_html, att_html, f"gw{gw}-match-tables.html")
        except Exception as e:  # keep the refresh going; report in the log
            status = f"failed: {type(e).__name__}: {e}"
            addr = os.environ.get("REVIEW_EMAIL", "").strip()
            if addr:
                status = status.replace(addr, "<address>")
        if status == "sent":
            write_json(marker, {"gw": gw})
    print(f"Review email {status}")
    summary_file = os.environ.get("SUMMARY_FILE")
    if summary_file:
        with open(summary_file, "a", encoding="utf-8") as f:
            f.write(f"Gameweek review email: {status}\n")
    if status.startswith("failed"):
        sys.exit(1)


if __name__ == "__main__":
    main()
