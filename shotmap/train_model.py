"""Train the Prediction tab's "Model 5" from past box scores.

Usage: python train_model.py <site data/land folder>   (run by build.py after the landscape files are written)

For every game, features are built from games BEFORE it only:
  kp      tempo-free expected points (pace x offensive rating x opponent defensive rating, recency-weighted)
  elo     FiveThirtyEight-style Elo spread / 2 (home included)
  home    +1 / -1
  rest, orest, b2b, ob2b
  ros     points per game of the players who actually played, minus the team's usual (captures missing stars)
  oros    the same for the opponent
  rpm     plus-minus per 36 of the players who played (minutes-weighted, shrunk), minus usual
  orpm    the same for the opponent
A ridge regression is fitted on all seasons but the last three and tested on those three; then refitted on all.
Writes model5.json: weights, test scores, per-game predictions (for the history view) and current player ratings.
"""
import json, math, os, sys
from collections import defaultdict, deque

import numpy as np

land = sys.argv[1] if len(sys.argv) > 1 else "_site/shotmap/data/land"
T = json.load(open(os.path.join(land, "teams.json")))
ci = {c: i for i, c in enumerate(T["cols"])}
seasons = sorted({r[ci["season"]] for r in T["rows"]})
P = {}
for s in seasons:
    f = os.path.join(land, f"players_{s}.json")
    if os.path.exists(f):
        P[s] = json.load(open(f))

games_meta = {g[0]: g for g in json.load(open(os.path.join(land, "..", "games.json")))}   # [id,date,season,type,home,away,hs,as,n]

# players of each team in each game
roster = defaultdict(list)          # (gid, team) -> [(pid, min, pts, pm)]
names = {}
for s, d in P.items():
    pc = {c: i for i, c in enumerate(d["cols"])}
    names.update({k: v[0] for k, v in d["names"].items()})
    for r in d["rows"]:
        if r[pc["min"]] > 0:
            roster[(r[pc["g"]], r[pc["team"]])].append((r[pc["pid"]], r[pc["min"]], r[pc["pts"]], r[pc["pm"]]))

def poss(r, o=""):
    return r[ci[o + "fga"]] - r[ci[o + "oreb"]] + r[ci[o + "tov"]] + 0.44 * r[ci[o + "fta"]]

by = defaultdict(list)
for r in T["rows"]:
    by[r[ci["g"]]].append(r)
G = sorted([v for v in by.values() if len(v) == 2 and all(x[ci["pts"]] > 40 for x in v)], key=lambda v: v[0][ci["date"]])

elo, elo_s = {}, {}
TF, tf_s, TL = {}, {}, {"o": 110.0, "p": 99.0}
last = {}
pl = {}                              # player -> {"g","pts","min","pm"} exponentially weighted
team_usual = defaultdict(lambda: {"ros": None, "rpm": None})
X, y, meta = [], [], []
E = lambda t: elo.get(t, 1500.0)
def tf(t):
    return TF.setdefault(t, {"o": TL["o"], "d": TL["o"], "p": TL["p"]})
def prate(pid):
    v = pl.get(pid)
    if not v or v["min"] <= 0:
        return 0.0, 0.0
    ppg = v["pts"] / v["g"]
    pm36 = 36 * v["pm"] / (v["min"] + 300)          # shrink towards 0 with 300 prior minutes
    return ppg, pm36 * (v["min"] / v["g"]) / 36     # plus-minus contribution per game at usual minutes
recent = defaultdict(lambda: deque(maxlen=10))   # team -> sets of players in its last 10 games
def roster_feats(gid, team):
    """Missing regulars: players who played at least 6 of the team's last 10 games but not this one.
    Returns (their points per game, their plus-minus contribution per game) as negatives."""
    here = {p for p, *_ in roster.get((gid, team), [])}
    if not here:
        return 0.0, 0.0
    cnt = defaultdict(int)
    for ps_ in recent[team]:
        for p in ps_:
            cnt[p] += 1
    miss = [p for p, c in cnt.items() if c >= 6 and p not in here]
    return -sum(prate(p)[0] for p in miss), -sum(prate(p)[1] for p in miss)

from datetime import date as D
for x_, y_ in G:
    gid, dt, season = x_[ci["g"]], x_[ci["date"]], x_[ci["season"]]
    home = games_meta.get(gid, [None] * 5)[4]
    rows = [x_, y_]
    for r in rows:
        t = r[ci["team"]]
        if elo_s.get(t) != season:
            if t in elo_s:
                elo[t] = 0.75 * E(t) + 0.25 * 1505
            elo_s[t] = season
        if tf_s.get(t) != season:
            v = tf(t)
            if t in tf_s:
                for k, m in (("o", TL["o"]), ("d", TL["o"]), ("p", TL["p"])):
                    v[k] += (m - v[k]) / 3
            tf_s[t] = season
    feats = []
    for i in (0, 1):
        A, B = rows[i][ci["team"]], rows[1 - i][ci["team"]]
        a, b = tf(A), tf(B)
        kp = (a["p"] * b["p"] / TL["p"]) * (a["o"] * b["d"] / TL["o"]) / 100
        hA = A == home
        el = (E(A) - E(B) + (100 if hA else -100)) / 28 / 2
        rest = lambda t: min(4, (D.fromisoformat(dt) - D.fromisoformat(last[t])).days) if t in last else 3
        ra, rb = rest(A), rest(B)
        ros_a, rpm_a = roster_feats(gid, A)
        ros_b, rpm_b = roster_feats(gid, B)
        ua, ub = team_usual[A], team_usual[B]
        f = [kp, el, 1 if hA else -1, ra, rb, 1 if ra == 1 else 0, 1 if rb == 1 else 0,
             ros_a, ros_b, rpm_a, rpm_b]
        feats.append((f, ros_a, rpm_a))
        X.append(f); y.append(rows[i][ci["pts"]]); meta.append((gid, dt, season, A, B, hA))
    # updates after the game
    ps = (poss(x_) + poss(y_)) / 2
    for i, r in enumerate(rows):
        t = r[ci["team"]]
        if 60 < ps < 140:
            v = tf(t); o, d = 100 * r[ci["pts"]] / ps, 100 * r[ci["o_pts"]] / ps
            v["o"] += 0.08 * (o - v["o"]); v["d"] += 0.08 * (d - v["d"]); v["p"] += 0.08 * (ps - v["p"])
            TL["o"] += 0.01 * (o - TL["o"])
        last[t] = dt
        u = team_usual[t]
        for k, val in (("ros", feats[i][1]), ("rpm", feats[i][2])):
            u[k] = val if u[k] is None else u[k] + 0.1 * (val - u[k])
        recent[t].append({p for p, *_ in roster.get((gid, t), [])})
        for pid, mn, pts, pm in roster.get((gid, t), []):
            v = pl.setdefault(pid, {"g": 0.0, "pts": 0.0, "min": 0.0, "pm": 0.0})
            for k, val in (("g", 1), ("pts", pts), ("min", mn), ("pm", pm)):
                v[k] = 0.985 * v[k] + val                     # old games fade out (~65-game memory)
    if 60 < ps < 140:
        TL["p"] += 0.01 * (ps - TL["p"])
    p0, p1 = rows
    hp = 100 if p0[ci["team"]] == home else -100
    dp = E(p0[ci["team"]]) + hp - E(p1[ci["team"]])
    win, lose = (p0, p1) if p0[ci["pts"]] > p0[ci["o_pts"]] else (p1, p0)
    ed = dp if win is p0 else -dp
    exp = 1 / (1 + 10 ** (-ed / 400)); mov = abs(p0[ci["pts"]] - p0[ci["o_pts"]])
    sh = 20 * (mov + 3) ** 0.8 / (7.5 + 0.006 * ed) * (1 - exp)
    elo[win[ci["team"]]] = E(win[ci["team"]]) + sh; elo[lose[ci["team"]]] = E(lose[ci["team"]]) - sh

X = np.array(X, float); y = np.array(y, float)
S = np.array([m[2] for m in meta])
names_f = ["kp", "elo", "home", "rest", "orest", "b2b", "ob2b", "ros", "oros", "rpm", "orpm"]
ok = np.isfinite(X).all(1)
first = {s: i for i, s in reversed(list(enumerate(S)))}
# skip each season's first 10 days of games per season (few data), same as the page's 5-game rule roughly
early = np.zeros(len(S), bool)
seen = defaultdict(int)
for i, m in enumerate(meta):
    seen[(m[2], m[3])] += 1
    early[i] = seen[(m[2], m[3])] <= 5
use = ok & ~early

def ridge(Xa, ya, lam=1.0):
    Xb = np.c_[np.ones(len(Xa)), Xa]
    I = np.eye(Xb.shape[1]) * lam; I[0, 0] = 0
    return np.linalg.solve(Xb.T @ Xb + I, Xb.T @ ya)
def pred(w, Xa):
    return np.c_[np.ones(len(Xa)), Xa] @ w

test_seasons = seasons[-3:]
tr = use & ~np.isin(S, test_seasons); te = use & np.isin(S, test_seasons)
def scores(cols, label):
    w = ridge(X[tr][:, cols], y[tr]); p = pred(w, X[te][:, cols])
    r2 = np.corrcoef(p, y[te])[0, 1] ** 2; mae = np.mean(np.abs(p - y[te]))
    # winner: pairs are consecutive rows
    idx = np.where(te)[0]; pi = {j: k for k, j in enumerate(idx)}
    right = n = 0
    for j in idx:
        if j % 2 == 0 and j + 1 in pi:
            n += 1; right += (p[pi[j]] > p[pi[j + 1]]) == (y[j] > y[j + 1])
    print(f"{label:28} R2 {r2:.3f}  MAE {mae:.2f}  winner {100 * right / n:.1f}%  (test {test_seasons[0]}..{test_seasons[-1]}, {n} games)")
    return r2, mae, right / n
base = scores([0, 1, 2], "kp + elo + home (Model 3)")
full = scores(list(range(len(names_f))), "all features incl. roster")

w = ridge(X[use], y[use])
allp = pred(w, X)
out = {"features": names_f, "weights": [round(float(v), 5) for v in w],
       "test": {"seasons": test_seasons, "model3": [round(v, 4) for v in base], "model5": [round(v, 4) for v in full]},
       "pred": {}, "players": {}, "usual": {}}
for i, m in enumerate(meta):
    if ok[i]:
        out["pred"].setdefault(m[0], {})[m[3]] = round(float(allp[i]), 2)
cur = seasons[-1]
for pid, v in pl.items():
    if v["g"] > 0.5:
        ppg, rpm = prate(pid)
        out["players"][pid] = [round(ppg, 2), round(rpm, 3)]
out["usual"] = {t: [round(u["ros"] or 0, 2), round(u["rpm"] or 0, 3)] for t, u in team_usual.items()}
json.dump(out, open(os.path.join(land, "model5.json"), "w"), separators=(",", ":"))
print("weights", dict(zip(["const"] + names_f, out["weights"])))
