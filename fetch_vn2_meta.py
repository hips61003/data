#!/usr/bin/env python3
"""Fetch high-elo VN2 TFT matches from Riot API and generate comps.json for DataTFT."""

import datetime
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from collections import Counter, defaultdict

API_KEY = os.environ.get("RIOT_API_KEY", "").strip()
PLATFORM_HOST = "https://vn2.api.riotgames.com"
REGIONAL_HOST = "https://sea.api.riotgames.com"  # VN2 uses SEA regional routing

MAX_PLAYERS = int(os.environ.get("MAX_PLAYERS", "25"))
MATCHES_PER_PLAYER = int(os.environ.get("MATCHES_PER_PLAYER", "5"))
MIN_COMP_SAMPLES = int(os.environ.get("MIN_COMP_SAMPLES", "5"))
OUTPUT_PATH = os.environ.get("OUTPUT_PATH", "comps.json")


def riot_get(url: str):
    headers = {
        "X-Riot-Token": API_KEY,
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
        "Accept": "application/json",
    }
    req = urllib.request.Request(url, headers=headers)
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", errors="ignore")
            if e.code == 429:
                wait = int(e.headers.get("Retry-After", "5"))
                print(f"[429] Rate limited, sleeping {wait}s...")
                time.sleep(wait + 1)
                continue
            print(f"[HTTP {e.code}] {url} -> {body[:250]}")
            return None
        except Exception as exc:
            print(f"[ERR] {url}: {exc}")
            time.sleep(1.5)
    return None


RANK_LABELS = {
    "CHALLENGER": "Thách Đấu",
    "GRANDMASTER": "Đại Cao Thủ+",
    "MASTER": "Cao Thủ+",
    "DIAMOND": "Kim Cương+",
    "EMERALD": "Lục Bảo+",
    "PLATINUM": "Bạch Kim+",
    "GOLD": "Vàng+",
    "SILVER": "Bạc+",
    "BRONZE": "Đồng+",
}

def fetch_high_elo_entries():
    collected = []
    for tier in ("challenger", "grandmaster", "master"):
        res = riot_get(f"{PLATFORM_HOST}/tft/league/v1/{tier}")
        entries = res.get("entries", []) if isinstance(res, dict) else []
        if entries:
            print(f"Found {len(entries)} players in VN2 {tier.upper()}.")
            for e in sorted(entries, key=lambda x: x.get("leaguePoints", 0), reverse=True)[:8]:
                e["_rankLabel"] = RANK_LABELS[tier.upper()]
                collected.append(e)
        time.sleep(0.15)

    for tier in ("DIAMOND", "EMERALD", "PLATINUM", "GOLD", "SILVER", "BRONZE"):
        res = riot_get(f"{PLATFORM_HOST}/tft/league/v1/entries/{tier}/I?page=1")
        if isinstance(res, list) and len(res) > 0:
            print(f"Found {len(res)} players in VN2 {tier} I.")
            for e in sorted(res, key=lambda x: x.get("leaguePoints", 0), reverse=True)[:4]:
                e["_rankLabel"] = RANK_LABELS[tier]
                collected.append(e)
        time.sleep(0.15)

    return collected


def parse_patch(info: dict) -> str:
    set_num = info.get("tft_set_number")
    ver = str(info.get("game_version", ""))
    m = re.search(r"(\d+)\.(\d+)", ver)
    if set_num and m:
        return f"{set_num}.{m.group(2)}"
    if m:
        return f"{m.group(1)}.{m.group(2)}"
    return f"{set_num}.1" if set_num else "19.1"


def clean_name(raw_id: str) -> str:
    name = raw_id
    changed = True
    while changed:
        changed = False
        for prefix in ("TFT19_Item_", "TFT19_", "TFT18_", "DA_Item_", "DA_Augment_", "DA_", "TFT_Item_", "TFT_Augment_", "TFT_"):
            if name.startswith(prefix):
                name = name[len(prefix):]
                changed = True
    return name.replace("_", " ").strip()


def assign_tier(avg_place: float, pick_rate: float) -> str:
    if avg_place <= 3.85 and pick_rate >= 1.5:
        return "S+"
    if avg_place <= 4.10:
        return "S"
    if avg_place <= 4.35:
        return "A"
    if avg_place <= 4.60:
        return "B"
    if avg_place <= 4.90:
        return "C"
    return "D"


def main():
    if not API_KEY:
        print("Missing RIOT_API_KEY environment variable.", file=sys.stderr)
        sys.exit(1)

    if not API_KEY.startswith("RGAPI-"):
        print(f"Warning: RIOT_API_KEY does not start with 'RGAPI-' (len={len(API_KEY)}).")

    print("1/4 Fetching highest populated VN2 ranked ladder...")
    raw_entries = fetch_high_elo_entries()
    if not raw_entries:
        print("Could not fetch any VN2 ranked players.", file=sys.stderr)
        sys.exit(1)

    entries = raw_entries[:MAX_PLAYERS]
    match_ranks = defaultdict(set)

    print(f"2/4 Collecting match IDs for {len(entries)} VN2 players across ranks...")
    for entry in entries:
        puuid = entry.get("puuid")
        rlabel = entry.get("_rankLabel", "Đồng+")
        if not puuid:
            summ_id = entry.get("summonerId")
            if summ_id:
                summ = riot_get(f"{PLATFORM_HOST}/tft/summoner/v1/summoners/{summ_id}")
                puuid = summ.get("puuid") if summ else None
                time.sleep(0.15)
        if not puuid:
            continue

        ids = riot_get(f"{REGIONAL_HOST}/tft/match/v1/matches/by-puuid/{puuid}/ids?count={MATCHES_PER_PLAYER}")
        if ids:
            for mid in ids:
                match_ranks[mid].add(rlabel)
        time.sleep(0.2)
    match_ids = set(match_ranks.keys())

    print(f"3/4 Fetching {len(match_ids)} unique matches...")
    clusters = defaultdict(lambda: {
        "placements": [],
        "traits": Counter(),
        "units": Counter(),
        "unit_stars": defaultdict(list),
        "unit_items": defaultdict(Counter),
        "augments": Counter(),
        "ranks": set(),
        "levels": [],
    })
    total_boards = 0
    detected_patch = "19.1"

    for mid in list(match_ids)[:120]:
        match = riot_get(f"{REGIONAL_HOST}/tft/match/v1/matches/{mid}")
        time.sleep(0.18)
        if not match or "info" not in match:
            continue
        info = match["info"]
        detected_patch = parse_patch(info)
        for p in info.get("participants", []):
            units = p.get("units", [])
            traits = [t for t in p.get("traits", []) if t.get("style", 0) > 0]
            if not units or not traits:
                continue
            total_boards += 1

            top_trait = max(traits, key=lambda t: (t.get("style", 0), t.get("num_units", 0)))
            carry = max(units, key=lambda u: (len(u.get("itemNames", [])), u.get("rarity", 0), u.get("tier", 1)))
            t_name = clean_name(top_trait["name"])
            c_name = clean_name(carry["character_id"])
            sig = f"{t_name} {c_name}"

            c = clusters[sig]
            c["placements"].append(p.get("placement", 4))
            c["levels"].append(p.get("level", 8))
            c["ranks"].update(match_ranks.get(mid, {"Đồng+"}))
            for aug in p.get("augments", []):
                c["augments"][clean_name(aug)] += 1
            for t in traits:
                c["traits"][f"{clean_name(t['name'])} {t.get('num_units', 1)}"] += 1
            for u in units:
                uname = clean_name(u["character_id"])
                c["units"][uname] += 1
                c["unit_stars"][uname].append(u.get("tier", 1))
                for it in u.get("itemNames", []):
                    c["unit_items"][uname][clean_name(it)] += 1

    print(f"4/4 Aggregating {total_boards} boards (Patch {detected_patch}) into {OUTPUT_PATH}...")
    comps_out = []
    for sig, data in clusters.items():
        n = len(data["placements"])
        if n < MIN_COMP_SAMPLES:
            continue

        avg = round(sum(data["placements"]) / n, 2)
        pick = round((n / max(total_boards, 1)) * 100, 1)
        win = round((sum(1 for x in data["placements"] if x == 1) / n) * 100, 1)
        top4 = round((sum(1 for x in data["placements"] if x <= 4) / n) * 100, 1)
        avg_lvl = sum(data["levels"]) / n
        playstyle = "Fast 9" if avg_lvl >= 8.7 else "Fast 8" if avg_lvl >= 7.8 else "Cấp 7" if avg_lvl >= 6.8 else "Cấp 6"

        # Sort units so item-holders come first in Core (max 4), remaining go to Flex (max 5)
        raw_top = data["units"].most_common(9)
        raw_top.sort(key=lambda pair: (len(data["unit_items"][pair[0]]), pair[1]), reverse=True)
        core, flex = [], []
        for idx, (uname, cnt) in enumerate(raw_top):
            rate = int(round((cnt / n) * 100))
            stars = max(set(data["unit_stars"][uname]), key=data["unit_stars"][uname].count)
            items = [it for it, _ in data["unit_items"][uname].most_common(3)]
            is_core = idx < 4
            u_obj = {
                "name": uname,
                "stars": stars,
                "items": items if is_core else [],
                "row": 0 if idx % 2 == 0 else 3,
                "col": idx % 7,
                "rate": rate,
            }
            (core if is_core else flex).append(u_obj)

        top_traits = [t for t, _ in data["traits"].most_common(8)]
        top_augs = [a for a, _ in data["augments"].most_common(3)]
        slug = re.sub(r"[^a-z0-9]+", "-", sig.lower()).strip("-")
        comps_out.append({
            "id": f"vn2-{slug}",
            "name": sig,
            "patch": detected_patch,
            "tier": assign_tier(avg, pick),
            "ranks": sorted(list(data["ranks"])),
            "playstyle": playstyle,
            "difficulty": "Khó" if playstyle == "Fast 9" else "Trung bình",
            "gold": 96 if playstyle == "Fast 9" else 84,
            "splashChamp": core[0]["name"] if core else "",
            "stats": {"avg": avg, "pick": pick, "win": win, "top4": top4},
            "statsVN2": {"avg": avg, "pick": pick, "win": win, "top4": top4},
            "traits": top_traits,
            "core": core,
            "flex": flex,
            "augments": top_augs or ["Lõi Kinh Tế", "Huy Hiệu Tộc/Hệ", "Cầu Hồi Phục"],
            "carousel": [],
            "leveling": [
                {"stage": "2-1", "lvl": 4, "gold": "10+v", "hp": "90+ máu", "note": "Lên cấp giữ máu đầu trận"},
                {"stage": "3-2", "lvl": 6, "gold": "50v", "hp": "70+ máu", "note": "Tích lợi tức 50 vàng"},
                {"stage": "4-2", "lvl": 8, "gold": "30+v", "hp": "55+ máu", "note": "Roll ổn định khung bài chính"},
            ],
            "tips": f"Tổng hợp tự động từ {n} trận rank cao máy chủ VN2 (Bản {detected_patch}).",
        })

    comps_out.sort(key=lambda c: c["statsVN2"]["avg"])
    vn_tz = datetime.timezone(datetime.timedelta(hours=7))
    updated_str = datetime.datetime.now(vn_tz).strftime("%H:%M %d/%m")
    payload = {
        "patch": detected_patch,
        "updatedAt": updated_str,
        "comps": comps_out[:25],
    }
    with open(OUTPUT_PATH, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    print(f"Saved {len(comps_out[:25])} VN2 comps (Patch {detected_patch}) to {OUTPUT_PATH}")


if __name__ == "__main__":
    main()
