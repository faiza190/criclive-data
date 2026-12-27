#!/usr/bin/env python3
"""Build players_career.json for CricLive from free open data.

Sources (both free + legal, no scraping, no API quota):
- Cricsheet (cricsheet.org) ball-by-ball open data, ODC-BY 1.0 —
  credit to Cricsheet is required and shown in the app. Coverage:
  men's/women's Test/ODI/T20I + Pakistan Super League, 2001 onwards.
- Wikidata (CC0) for date of birth, country and photo, joined exactly
  via ESPNcricinfo ID (Cricsheet people register key_cricinfo ==
  Wikidata property P2697). No name guessing for bio data.

Runs weekly in GitHub Actions (career.yml), completely separate from
the 20-minute score poller, so the CricketData 100/day quota (96/day
already spent on scores) is untouched.

Output: players_career.json in the feed repo root. Compact on purpose:
short keys, zero fields omitted, only players with >= MIN_MATCHES
career matches in covered competitions. The app looks a player up by
normalised name; ambiguous names (two different people, same name)
are kept as a list and the app only uses one when the tapped match's
team matches — otherwise it shows no career stats rather than the
wrong person's.
"""

import csv
import io
import json
import re
import sys
import time
import urllib.parse
import urllib.request
import zipfile
from collections import defaultdict
from datetime import datetime, timezone

# (zip name, format key) — internationals both genders + PSL.
DOWNLOADS = [
    ("tests_male", "test"),
    ("odis_male", "odi"),
    ("t20s_male", "t20i"),
    ("tests_female", "test"),
    ("odis_female", "odi"),
    ("t20s_female", "t20i"),
    ("psl", "psl"),
]
REGISTER_URL = "https://cricsheet.org/register/people.csv"
ZIP_URL = "https://cricsheet.org/downloads/{}_json.zip"
MIN_MATCHES = 3
UA = {"User-Agent": "CricLive-career-stats/1.0 (github.com/faiza190/criclive-data)"}

BOWLER_WICKETS = {
    "bowled", "caught", "caught and bowled", "lbw", "stumped",
    "hit wicket",
}
NOT_DISMISSED = {"retired hurt", "retired not out"}


def fetch(url, timeout=120):
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def blank_format():
    return {
        "m": 0,          # matches (in playing XI)
        "bi": 0, "no": 0, "runs": 0, "balls": 0, "fours": 0,
        "sixes": 0, "hs": 0, "hsno": 0, "fifties": 0,
        "hundreds": 0, "ducks": 0,
        "wi": 0, "wballs": 0, "maidens": 0, "wruns": 0,
        "wkts": 0, "bestw": 0, "bestr": 0, "five": 0,
        "ct": 0, "st": 0, "ro": 0,
    }


def aggregate(zips):
    """zips: list of (format_key, zip_bytes). Returns {person_id: entry}."""
    players = {}

    def player(pid, name):
        p = players.get(pid)
        if p is None:
            p = players[pid] = {
                "name": name, "teams": set(), "last": "",
                "formats": defaultdict(blank_format),
            }
        return p

    for fmt, blob in zips:
        zf = zipfile.ZipFile(io.BytesIO(blob))
        for fname in zf.namelist():
            if not fname.endswith(".json"):
                continue
            match = json.loads(zf.read(fname))
            info = match.get("info", {})
            registry = info.get("registry", {}).get("people", {})
            date = (info.get("dates") or [""])[0]
            xi = info.get("players", {})

            # Matches + teams from the playing XIs.
            for team, names in xi.items():
                for name in names:
                    pid = registry.get(name)
                    if not pid:
                        continue
                    p = player(pid, name)
                    p["formats"][fmt]["m"] += 1
                    if fmt != "psl":
                        p["teams"].add(team)
                    if date > p["last"]:
                        p["last"] = date

            for innings in match.get("innings", []):
                # Per-innings batting/bowling tallies, keyed by person id.
                bat = defaultdict(lambda: {"runs": 0, "balls": 0,
                                           "fours": 0, "sixes": 0,
                                           "out": False, "batted": False})
                bowl = defaultdict(lambda: {"balls": 0, "runs": 0,
                                            "wkts": 0})
                for over in innings.get("overs", []):
                    over_bowler_runs = defaultdict(int)
                    over_legal = defaultdict(int)
                    for d in over.get("deliveries", []):
                        batter = registry.get(d.get("batter", ""))
                        bowler = registry.get(d.get("bowler", ""))
                        non_striker = registry.get(d.get("non_striker", ""))
                        runs = d.get("runs", {})
                        extras = d.get("extras", {})
                        if batter:
                            b = bat[batter]
                            b["batted"] = True
                            b["runs"] += runs.get("batter", 0)
                            if "wides" not in extras:
                                b["balls"] += 1
                            if not runs.get("non_boundary"):
                                if runs.get("batter") == 4:
                                    b["fours"] += 1
                                elif runs.get("batter") == 6:
                                    b["sixes"] += 1
                            player(batter, d["batter"])
                        if non_striker:
                            bat[non_striker]["batted"] = True
                            player(non_striker, d["non_striker"])
                        if bowler:
                            w = bowl[bowler]
                            conceded = runs.get("total", 0) \
                                - extras.get("byes", 0) \
                                - extras.get("legbyes", 0) \
                                - extras.get("penalty", 0)
                            w["runs"] += conceded
                            over_bowler_runs[bowler] += conceded
                            if "wides" not in extras \
                                    and "noballs" not in extras:
                                w["balls"] += 1
                                over_legal[bowler] += 1
                            player(bowler, d["bowler"])
                        for wk in d.get("wickets", []):
                            kind = wk.get("kind", "")
                            out_pid = registry.get(wk.get("player_out", ""))
                            if out_pid:
                                bat[out_pid]["batted"] = True
                                if kind not in NOT_DISMISSED:
                                    bat[out_pid]["out"] = True
                                player(out_pid, wk["player_out"])
                            if bowler and kind in BOWLER_WICKETS:
                                bowl[bowler]["wkts"] += 1
                            fielders = [registry.get(f.get("name", ""))
                                        for f in wk.get("fielders", [])]
                            fielders = [f for f in fielders if f]
                            if kind == "caught":
                                for f in fielders[:1]:
                                    player(f, "")["formats"][fmt]["ct"] += 1
                            elif kind == "caught and bowled" and bowler:
                                player(bowler, "")["formats"][fmt]["ct"] += 1
                            elif kind == "stumped":
                                for f in fielders[:1]:
                                    player(f, "")["formats"][fmt]["st"] += 1
                            elif kind == "run out":
                                for f in fielders:
                                    player(f, "")["formats"][fmt]["ro"] += 1
                    for pid, conceded in over_bowler_runs.items():
                        if conceded == 0 and over_legal[pid] >= 6:
                            player(pid, "")["formats"][fmt]["maidens"] += 1
                for pid, b in bat.items():
                    if not b["batted"]:
                        continue
                    f = player(pid, "")["formats"][fmt]
                    f["bi"] += 1
                    if not b["out"]:
                        f["no"] += 1
                    f["runs"] += b["runs"]
                    f["balls"] += b["balls"]
                    f["fours"] += b["fours"]
                    f["sixes"] += b["sixes"]
                    if b["runs"] > f["hs"] or (
                            b["runs"] == f["hs"] and not b["out"]):
                        f["hs"] = b["runs"]
                        f["hsno"] = 0 if b["out"] else 1
                    if b["runs"] >= 100:
                        f["hundreds"] += 1
                    elif b["runs"] >= 50:
                        f["fifties"] += 1
                    if b["runs"] == 0 and b["out"]:
                        f["ducks"] += 1
                for pid, w in bowl.items():
                    f = player(pid, "")["formats"][fmt]
                    f["wi"] += 1
                    f["wballs"] += w["balls"]
                    f["wruns"] += w["runs"]
                    f["wkts"] += w["wkts"]
                    if w["wkts"] > f["bestw"] or (
                            w["wkts"] == f["bestw"] and w["wkts"] > 0
                            and w["runs"] < f["bestr"]):
                        f["bestw"] = w["wkts"]
                        f["bestr"] = w["runs"]
                    if w["wkts"] >= 5:
                        f["five"] += 1
    return players


def load_register():
    """person_id -> (name, unique_name, espncricinfo_id)"""
    text = fetch(REGISTER_URL).decode("utf-8", "replace")
    register = {}
    for row in csv.DictReader(io.StringIO(text)):
        register[row["identifier"]] = (
            row["name"], row["unique_name"], row.get("key_cricinfo", ""))
    return register


def wikidata_bio(espn_ids):
    """espncricinfo_id -> {dob, country, photo}. Batch SPARQL, polite."""
    bio = {}
    ids = sorted({i for i in espn_ids if i and i.isdigit()})
    for start in range(0, len(ids), 400):
        batch = ids[start:start + 400]
        values = " ".join(f'"{i}"' for i in batch)
        query = (
            "SELECT ?espn ?dob ?image ?countryLabel WHERE { "
            f"VALUES ?espn {{ {values} }} "
            "?item wdt:P2697 ?espn. "
            "OPTIONAL { ?item wdt:P569 ?dob } "
            "OPTIONAL { ?item wdt:P18 ?image } "
            "OPTIONAL { ?item wdt:P27 ?country } "
            'SERVICE wikibase:label { bd:serviceParam '
            'wikibase:language "en". } }'
        )
        url = "https://query.wikidata.org/sparql?" + urllib.parse.urlencode(
            {"query": query, "format": "json"})
        try:
            data = json.loads(fetch(url, timeout=90))
        except Exception as e:  # noqa: BLE001 - bio is best-effort
            print("wikidata batch failed:", e, file=sys.stderr)
            continue
        for row in data["results"]["bindings"]:
            espn = row["espn"]["value"]
            entry = bio.setdefault(espn, {})
            if "dob" in row and "dob" not in entry:
                entry["dob"] = row["dob"]["value"][:10]
            if "countryLabel" in row and "country" not in entry:
                entry["country"] = row["countryLabel"]["value"]
            if "image" in row and "photo" not in entry:
                entry["photo"] = row["image"]["value"] + "?width=400"
        time.sleep(1)  # polite rate limit
    return bio


def normalise(name):
    return re.sub(r"[^a-z0-9 ]", "", name.lower()).strip()


def build():
    zips = []
    for zip_name, fmt in DOWNLOADS:
        blob = fetch(ZIP_URL.format(zip_name))
        print(zip_name, len(blob), "bytes")
        zips.append((fmt, blob))
    players = aggregate(zips)
    register = load_register()
    print("aggregated players:", len(players))

    kept = {}
    for pid, p in players.items():
        total_matches = sum(f["m"] for f in p["formats"].values())
        if total_matches < MIN_MATCHES:
            continue
        name, unique_name, espn = register.get(pid, (p["name"], "", ""))
        kept[pid] = (p, name or p["name"], unique_name, espn)
    print("kept (>=", MIN_MATCHES, "matches):", len(kept))

    bio = wikidata_bio([espn for _, _, _, espn in kept.values()])
    print("wikidata bio rows:", len(bio))

    out_players = {}
    for pid, (p, name, unique_name, espn) in kept.items():
        entry = {"name": name}
        if p["teams"]:
            entry["teams"] = sorted(p["teams"])
        entry.update(bio.get(espn, {}))
        formats = {}
        for fmt, f in p["formats"].items():
            if f["m"] == 0 and f["bi"] == 0 and f["wi"] == 0:
                continue
            # Only fields the app displays (keeps the file phone-sized:
            # ~2.3MB raw / ~0.45MB gzipped for ~7k players).
            keep = ("m", "bi", "no", "runs", "balls", "hs", "hsno",
                    "fifties", "hundreds", "wi", "wballs", "wruns",
                    "wkts", "bestw", "bestr", "five", "ct", "st")
            formats[fmt] = {k: f[k] for k in keep if f[k]}
        entry["formats"] = formats
        # Index by normalised register name AND the name as it appears
        # in match data (feed scorecards use full names; Cricsheet
        # often uses initials, e.g. "KP Pietersen").
        keys = {normalise(name), normalise(p["name"])}
        if unique_name:
            keys.add(normalise(re.sub(r"\s*\(.*\)$", "", unique_name)))
        for key in keys:
            if not key:
                continue
            existing = out_players.get(key)
            if existing is None:
                out_players[key] = entry
            elif isinstance(existing, list):
                if entry not in existing:
                    existing.append(entry)
            elif existing is not entry:
                out_players[key] = [existing, entry]

    payload = {
        "status": "success",
        "fetched_at": datetime.now(timezone.utc).isoformat(),
        "source": "Cricsheet open data (ODC-BY 1.0), cricsheet.org; "
                  "bio: Wikidata (CC0)",
        "coverage": "International (Test/ODI/T20I) + PSL matches "
                    "from 2001, as covered by Cricsheet",
        "data": out_players,
    }
    with open("players_career.json", "w", encoding="utf-8") as fh:
        json.dump(payload, fh, separators=(",", ":"), ensure_ascii=False)
    print("players_career.json written, name keys:", len(out_players))


if __name__ == "__main__":
    build()
