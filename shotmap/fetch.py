"""Download NBA shot locations from ESPN into compact per-game files.

Writes (relative to this folder), add-only so git history stays small:
  raw/<season>/<gameId>.json   one file per finished game
  raw/scanned_days.json        days already checked, so they are not re-scanned

Each game file:
  {"v": 4, "id", "date", "season", "type", "home", "away", "hs", "as",
   "names": {playerId: [short, full]},
   "types": [shot type names],
   "shots": [[playerId, team(0=away,1=home), quarter, made, value, x, y, seconds, typeIndex, assisterId or ""], ...],
   "score": [[seconds, awayScore, homeScore], ...],
   "box": {"cols": [MIN, FG, 3PT, ...], "rows": {playerId: [team, starter, didNotPlay, *stats]}}}
x/y: tenths of a foot from the basket. seconds: elapsed since tip-off.

build.py turns these into the files the web page reads.
"""
import json, os, statistics, time, urllib.request
from datetime import date, timedelta

FIRST_SEASON_START = date(2009, 10, 1)   # 2009-10 season onwards
ESPN = "https://site.api.espn.com/apis/site/v2/sports/basketball/nba"
KEEP_TYPES = {2: "Regular", 3: "Playoffs", 5: "Play-in"}
PRIORITY_SEASONS = {"2015-16"}   # downloaded before everything else (tracking calibration season)
VERSION = 4   # bump when the file layout changes: older files are downloaded again
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/130.0 Safari/537.36")
MAX_MINUTES = float(os.environ.get("MAX_MINUTES", "300"))  # stop early; the next run continues
T0 = time.time()
os.makedirs("raw", exist_ok=True)


def get(url, tries=3):
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.load(r)
        except Exception:
            if i == tries - 1:
                raise
            time.sleep(2 * (i + 1))


def load_json(path, default):
    try:
        return json.load(open(path))
    except Exception:
        return default


def season_label(year):
    return f"{year - 1}-{str(year)[2:]}"


def elapsed(q, clock):
    """Seconds since tip-off: 12-minute quarters, 5-minute overtimes."""
    try:
        if ":" in clock:
            m, sec = clock.split(":")
            left = int(m) * 60 + float(sec)
        else:
            left = float(clock or 0)
    except ValueError:
        left = 0
    start = (q - 1) * 720 if q <= 4 else 2880 + (q - 5) * 300
    return round(start + (720 if q <= 4 else 300) - left)


def out_of_time():
    return (time.time() - T0) / 60 > MAX_MINUTES


# ---------------------------------------------------------------- which games exist
have, refresh = {}, []
for season in os.listdir("raw"):
    d = os.path.join("raw", season)
    if os.path.isdir(d):
        for f in os.listdir(d):
            g0 = load_json(os.path.join(d, f), {})
            if g0.get("v") == VERSION:
                have[f[:-5]] = season
                if "box" not in g0 or any(len(v) < 3 for v in g0.get("names", {}).values()):   # no box score / jersey numbers yet: download again
                    refresh.append({k: g0[k] for k in ("id", "date", "season", "type", "home", "away", "hs", "as")})

# Days are marked as scanned once their games are listed; listed games that are not downloaded yet stay in
# raw/pending.json until they are (v2: the first version lost games that did not finish in the same run).
scanned = set(load_json("raw/scanned_days_v2.json", []))
pending = {g["id"]: g for g in load_json("raw/pending.json", []) if g["id"] not in have}
today = date.today()
todo = list(pending.values())
d = today   # newest first, so recent games show up on the page first
while d >= FIRST_SEASON_START and (time.time() - T0) / 60 < MAX_MINUTES / 2:   # keep half the time for downloads
    key = d.isoformat()
    if key in scanned or d.month in (7, 8, 9):    # off-season
        d -= timedelta(days=1)
        continue
    try:
        sb = get(f"{ESPN}/scoreboard?dates={d:%Y%m%d}")
    except Exception as e:
        print("scoreboard", key, e)
        d -= timedelta(days=1)
        continue
    all_done = True
    for e in sb.get("events", []):
        st = e["season"].get("type")
        if not e["status"]["type"].get("completed"):
            all_done = False
            continue
        if st not in KEEP_TYPES or e["id"] in have or e["id"] in pending:
            continue
        c = {t["homeAway"]: t for t in e["competitions"][0]["competitors"]}
        todo.append({"id": e["id"], "date": e["date"], "season": season_label(e["season"]["year"]),
                     "type": KEEP_TYPES[st],
                     "home": c["home"]["team"]["abbreviation"], "away": c["away"]["team"]["abbreviation"],
                     "hs": int(c["home"]["score"] or 0), "as": int(c["away"]["score"] or 0)})
    if all_done and d < today - timedelta(days=1):
        scanned.add(key)
    d -= timedelta(days=1)
json.dump(sorted(scanned), open("raw/scanned_days_v2.json", "w"), separators=(",", ":"))
print(f"{len(have)} games already saved, {len(todo)} to download")


# ---------------------------------------------------------------- one game
def download(g):
    s = get(f"{ESPN}/summary?event={g['id']}")
    side = {}
    for t in s["boxscore"]["teams"]:
        side[t["team"]["id"]] = 1 if t["team"]["abbreviation"] == g["home"] else 0
    names, box = {}, {"cols": [], "rows": {}}
    for tp in s["boxscore"].get("players", []):
        ti = side.get(tp.get("team", {}).get("id"), 0)
        for stt in tp["statistics"]:
            if not box["cols"]:
                box["cols"] = stt.get("labels") or stt.get("names") or []
            for a in stt["athletes"]:
                ath = a["athlete"]
                first, _, last = ath["displayName"].partition(" ")
                names[ath["id"]] = [f"{first[:1]}. {last}" if last else first, ath["displayName"], str(ath.get("jersey", ""))]
                # [team (0 away, 1 home), starter, did not play, *stats as ESPN gives them, e.g. "8-15"]
                box["rows"][ath["id"]] = [ti, 1 if a.get("starter") else 0, 1 if a.get("didNotPlay") else 0,
                                          *(a.get("stats") or [])]

    plays = s.get("plays", [])
    score, last = [[0, 0, 0]], (0, 0)
    raw = []
    for p in plays:
        q = p.get("period", {}).get("number", 1)
        e = elapsed(q, p.get("clock", {}).get("displayValue", ""))
        try:
            sc = (int(p.get("awayScore", 0)), int(p.get("homeScore", 0)))
            if sc != last and sc >= last:
                score.append([e, *sc])
                last = sc
        except (TypeError, ValueError):
            pass
        txt = p.get("text", "").lower()
        if not p.get("shootingPlay") or "free throw" in txt:
            continue
        co = p.get("coordinate") or {}
        x, y = co.get("x"), co.get("y")
        if x is None or y is None or abs(x) > 200 or abs(y) > 200 or (x == 0 and y == 0):
            continue
        parts = p.get("participants") or [{}]
        pid = parts[0].get("athlete", {}).get("id")
        ast = parts[1].get("athlete", {}).get("id", "") if len(parts) > 1 and p.get("scoringPlay") else ""
        if not pid:
            continue
        raw.append({"x": x, "y": y, "txt": txt, "pid": pid, "t": side.get(p.get("team", {}).get("id"), 0),
                    "q": q, "m": 1 if p.get("scoringPlay") else 0, "v": 3 if "three point" in txt else 2,
                    "e": e, "d": p.get("type", {}).get("text", ""), "a": ast})
    shots, types = [], []
    if len(raw) >= 40:   # games without usable coordinates are kept, but with no shots
        near = [r for r in raw if any(k in r["txt"] for k in ("dunk", "layup", "tip"))] or raw
        rx = statistics.median(r["x"] for r in near)
        ry = statistics.median(r["y"] for r in near)
        sign = 1 if statistics.median(r["y"] for r in raw) >= ry else -1
        for r in raw:
            if r["d"] not in types:
                types.append(r["d"])
            sx, sy = round((r["x"] - rx) * 10), round((r["y"] - ry) * 10 * sign)
            v = 3 if (sx * sx + sy * sy) ** .5 >= 240 or (abs(sx) >= 220 and sy <= 90) else r["v"]   # beyond the arc / corner: a three (ESPN often labels it a two)
            shots.append([r["pid"], r["t"], r["q"], r["m"], v, sx, sy, r["e"], types.index(r["d"]), r["a"]])
    used = {r[0] for r in shots} | {r[9] for r in shots if r[9]} | set(box["rows"])
    return {"v": VERSION, **g, "names": {k: v for k, v in names.items() if k in used},
            "types": types, "shots": shots, "score": score, "box": box}


ids = {t["id"] for t in todo}
todo += [g for g in refresh if g["id"] not in ids]
print(f"{len(refresh)} saved games get their box score added")
n, saved = 0, set()
for g in sorted(todo, key=lambda g: (g["season"] in PRIORITY_SEASONS, g["date"]), reverse=True):   # newest first
    if out_of_time():
        print("time limit reached; the next run continues from here")
        break
    try:
        data = download(g)
    except Exception as e:
        print("skip", g["id"], e)
        g["tries"] = g.get("tries", 0) + 1
        continue
    os.makedirs(f"raw/{g['season']}", exist_ok=True)
    json.dump(data, open(f"raw/{g['season']}/{g['id']}.json", "w"), separators=(",", ":"))
    n += 1
    saved.add(g["id"])
    if n % 100 == 1:
        print(f"[{n}/{len(todo)}] {g['date'][:10]} {g['away']}@{g['home']}: {len(data['shots'])} shots")
    time.sleep(0.1)
print(f"downloaded {n} games in {(time.time() - T0) / 60:.1f} min")
# keep what is still to do (new games, not refreshes of saved ones); give up on a game after 3 failed tries
left = [g for g in todo if g["id"] not in saved and g["id"] not in have and g.get("tries", 0) < 3]
json.dump(left, open("raw/pending.json", "w"), separators=(",", ":"))
print(f"{len(left)} games pending for the next run")


# ---------------------------------------------------------------- MVP ladder top 2 (default players in Compare players)
# raw/mvp.json keeps the last good result; if NBA.com cannot be reached or parsed, it is left as it is.
def update_mvp():
    import re, html
    try:
        req = urllib.request.Request("https://www.nba.com/mvp-ladder", headers={"User-Agent": UA})
        page = urllib.request.urlopen(req, timeout=30).read().decode("utf-8", "ignore")
        links = re.findall(r'href="(/news/kia-mvp-ladder-[a-z0-9-]+)"', page)
        if not links:
            return print("mvp: no ladder link found")
        req = urllib.request.Request("https://www.nba.com" + links[0], headers={"User-Agent": UA})
        art = html.unescape(urllib.request.urlopen(req, timeout=30).read().decode("utf-8", "ignore"))
        text = re.sub(r"<[^>]+>", "\n", art)
        top = []
        for rank in ("1", "2"):
            m = re.search(r"(?m)^\s*" + rank + r"\.\s+([A-Z][\w'.\- \u00C0-\u017F]+?),\s", text)
            if m:
                top.append(m.group(1).strip())
        if len(top) == 2:
            json.dump({"updated": date.today().isoformat(), "source": "NBA.com Kia MVP Ladder " + links[0], "top": top},
                      open("raw/mvp.json", "w"))
            print("mvp:", top)
        else:
            print("mvp: could not read the top 2 from", links[0])
    except Exception as e:
        print("mvp: not updated", e)


update_mvp()

# ---------------------------------------------------------------- player heights (for the 3D view)
# raw/heights.json: {playerId: height in inches}; 0 = looked up, not found. Only new players are fetched.
heights = load_json("raw/heights.json", {})
need = set()
for season in os.listdir("raw"):
    d = os.path.join("raw", season)
    if os.path.isdir(d):
        for f in os.listdir(d):
            need.update(load_json(os.path.join(d, f), {}).get("names", {}))
need -= set(heights)
print(f"{len(need)} players without a height")


def height_of(pid):
    for url in (f"https://site.web.api.espn.com/apis/common/v3/sports/basketball/nba/athletes/{pid}",
                f"https://sports.core.api.espn.com/v2/sports/basketball/leagues/nba/athletes/{pid}"):
        try:
            d = get(url, tries=2)
        except Exception:
            continue
        a = d.get("athlete", d)
        h = a.get("height")
        if isinstance(h, (int, float)) and 60 <= h <= 96:
            return int(round(h))
        disp = str(a.get("displayHeight", ""))          # e.g. 6' 8"
        if "'" in disp:
            ft, _, inch = disp.partition("'")
            try:
                return int(ft.strip()) * 12 + int(inch.replace('"', "").strip() or 0)
            except ValueError:
                pass
    return 0


done = 0
for pid in sorted(need):
    if (time.time() - T0) / 60 > MAX_MINUTES + 8:   # a few extra minutes; the next run continues
        break
    heights[pid] = height_of(pid)
    done += 1
    time.sleep(0.05)
json.dump(heights, open("raw/heights.json", "w"), separators=(",", ":"))
print(f"heights: looked up {done}, {sum(1 for v in heights.values() if v)} known")
