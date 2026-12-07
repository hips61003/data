#!/usr/bin/env python3
"""
DataTFT Meta Engine (MetaTFT-style):
- Fetches VN2 ranked matches from Riot API across tiers (Challenger -> Bronze)
- Maintains a rolling 72-hour match cache (history_matches.json) so sample size grows smoothly
- Clusters boards by Jaccard champion similarity (>= 0.50) instead of splitting by single item-holder
- Outputs full comps.json API (patch, updatedAt, comps, items, augments)
"""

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

MAX_PLAYERS = int(os.environ.get("MAX_PLAYERS", "28"))
MATCHES_PER_PLAYER = int(os.environ.get("MATCHES_PER_PLAYER", "5"))
MAX_NEW_MATCHES_PER_RUN = int(os.environ.get("MAX_NEW_MATCHES_PER_RUN", "90"))
ROLLING_HOURS = int(os.environ.get("ROLLING_HOURS", "72"))
MIN_COMP_SAMPLES = int(os.environ.get("MIN_COMP_SAMPLES", "5"))
JACCARD_THRESHOLD = 0.55

HISTORY_PATH = os.environ.get("HISTORY_PATH", "history_matches.json")
OUTPUT_PATH = os.environ.get("OUTPUT_PATH", "comps.json")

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


def riot_get(url: str):
    headers = {
        "X-Riot-Token": API_KEY,
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
        "Accept": "application/json",
    }
    req = urllib.request.Request(url, headers=headers)
    for _ in range(3):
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
            print(f"[HTTP {e.code}] {url} -> {body[:200]}")
            return None
        except Exception as exc:
            print(f"[ERR] {url}: {exc}")
            time.sleep(1.5)
    return None


def fetch_ranked_entries():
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


def load_history():
    if not os.path.exists(HISTORY_PATH):
        return {"patch": "19.1", "matches": {}}
    try:
        with open(HISTORY_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict) and isinstance(data.get("matches"), dict):
            return data
    except Exception:
        pass
    return {"patch": "19.1", "matches": {}}


def jaccard(set_a: set, set_b: set) -> float:
    if not set_a or not set_b:
        return 0.0
    inter = len(set_a & set_b)
    union = len(set_a | set_b)
    return inter / union if union else 0.0


def assign_tier(avg_place: float, pick_rate: float) -> str:
    # MetaTFT-style balanced score (prevents tiny-sample flukes from taking S+)
    if avg_place <= 4.05 and pick_rate >= 2.0:
        return "S+"
    if avg_place <= 4.22 and pick_rate >= 1.0:
        return "S"
    if avg_place <= 4.42:
        return "A"
    if avg_place <= 4.65:
        return "B"
    if avg_place <= 4.90:
        return "C"
    return "D"


def main():
    if not API_KEY:
        print("Missing RIOT_API_KEY environment variable.", file=sys.stderr)
        sys.exit(1)

    now_ts = int(time.time())
    cutoff_ts = now_ts - ROLLING_HOURS * 3600

    history = load_history()
    matches_db = {
        mid: m for mid, m in history.get("matches", {}).items()
        if m.get("ts", now_ts) >= cutoff_ts
    }
    print(f"Loaded {len(matches_db)} cached matches within last {ROLLING_HOURS}h.")

    print("1/4 Fetching VN2 ranked ladder...")
    raw_entries = fetch_ranked_entries()
    if not raw_entries and not matches_db:
        print("Could not fetch any VN2 ranked players.", file=sys.stderr)
        sys.exit(1)

    entries = raw_entries[:MAX_PLAYERS]
    new_match_ranks = defaultdict(set)

    print(f"2/4 Collecting match IDs for {len(entries)} VN2 players...")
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
                new_match_ranks[mid].add(rlabel)
        time.sleep(0.18)

    to_fetch = [mid for mid in new_match_ranks if mid not in matches_db][:MAX_NEW_MATCHES_PER_RUN]
    print(f"3/4 Fetching {len(to_fetch)} brand-new matches (skipping {len(new_match_ranks) - len(to_fetch)} cached)...")

    detected_patch = history.get("patch", "19.1")
    for mid in to_fetch:
        match = riot_get(f"{REGIONAL_HOST}/tft/match/v1/matches/{mid}")
        time.sleep(0.18)
        if not match or "info" not in match:
            continue
        info = match["info"]
        detected_patch = parse_patch(info)
        game_ts = int(info.get("game_datetime", now_ts * 1000) / 1000)
        boards = []
        for p in info.get("participants", []):
            units = p.get("units", [])
            traits = [t for t in p.get("traits", []) if t.get("style", 0) > 0]
            if len(units) < 5 or not traits:
                continue
            boards.append({
                "pl": p.get("placement", 4),
                "lv": p.get("level", 8),
                "tr": [[clean_name(t["name"]), t.get("num_units", 1), t.get("style", 1)] for t in traits],
                "un": [[clean_name(u["character_id"]), u.get("tier", 1), u.get("rarity", 0), u.get("itemNames", [])] for u in units],
                "au": p.get("augments", []),
            })
        if boards:
            matches_db[mid] = {
                "ts": game_ts,
                "patch": detected_patch,
                "ranks": sorted(list(new_match_ranks.get(mid, {"Đồng+"}))),
                "boards": boards,
            }

    # Save rolling 72h cache (cap at 500 newest matches to keep repo light)
    newest_ids = sorted(matches_db.keys(), key=lambda k: matches_db[k].get("ts", 0), reverse=True)[:500]
    matches_db = {k: matches_db[k] for k in newest_ids}
    with open(HISTORY_PATH, "w", encoding="utf-8") as f:
        json.dump({"patch": detected_patch, "matches": matches_db}, f, ensure_ascii=False)

    # 4/4 Cluster boards by Jaccard champion similarity (MetaTFT-style!)
    all_boards = []
    item_stats = defaultdict(lambda: {"placements": [], "holders": Counter()})
    aug_stats = defaultdict(lambda: {"placements": [], "raw": ""})

    for mdata in matches_db.values():
        mranks = mdata.get("ranks", ["Đồng+"])
        for b in mdata.get("boards", []):
            unit_set = {u[0] for u in b["un"]}
            all_boards.append((b, unit_set, mranks))
            for raw_aug in b.get("au", []):
                aname = clean_name(raw_aug)
                aug_stats[aname]["placements"].append(b["pl"])
                aug_stats[aname]["raw"] = raw_aug
            for u in b["un"]:
                for raw_it in u[3]:
                    item_stats[raw_it]["placements"].append(b["pl"])
                    item_stats[raw_it]["holders"][u[0]] += 1

    total_boards = len(all_boards)
    print(f"4/4 Clustering {total_boards} boards across {len(matches_db)} matches (Patch {detected_patch})...")

    # Greedy prototype clustering by Jaccard unit overlap
    clusters = []  # each: { proto: set, boards: [], ranks: set }
    for b, unit_set, mranks in all_boards:
        best_idx = -1
        best_sim = 0.0
        for idx, cl in enumerate(clusters):
            sim = jaccard(unit_set, cl["proto"])
            if sim >= JACCARD_THRESHOLD and sim > best_sim:
                best_sim = sim
                best_idx = idx
        if best_idx >= 0:
            clusters[best_idx]["boards"].append(b)
            clusters[best_idx]["ranks"].update(mranks)
        else:
            clusters.append({"proto": set(unit_set), "boards": [b], "ranks": set(mranks)})

    # Build final MetaTFT-style comps
    comps_out = []
    used_names = set()
    adaptive_min = 3 if total_boards < 1500 else MIN_COMP_SAMPLES
    for cl in sorted(clusters, key=lambda x: len(x["boards"]), reverse=True):
        n = len(cl["boards"])
        if n < adaptive_min:
            continue

        placements = [b["pl"] for b in cl["boards"]]
        levels = [b["lv"] for b in cl["boards"]]
        trait_counter = Counter()
        trait_style_score = Counter()
        unit_counter = Counter()
        unit_stars = defaultdict(list)
        unit_rarity = {}
        unit_items = defaultdict(Counter)
        aug_counter = Counter()

        for b in cl["boards"]:
            for tname, tnum, tstyle in b["tr"]:
                trait_counter[f"{tname} {tnum}"] += 1
                trait_style_score[tname] += tstyle * tnum
            for uname, ustar, urar, uitems in b["un"]:
                unit_counter[uname] += 1
                unit_stars[uname].append(ustar)
                unit_rarity[uname] = max(unit_rarity.get(uname, 0), urar)
                for raw_it in uitems:
                    unit_items[uname][raw_it] += 1
            for raw_aug in b.get("au", []):
                aug_counter[clean_name(raw_aug)] += 1

        avg = round(sum(placements) / n, 2)
        pick = round((n / max(total_boards, 1)) * 100, 1)
        win = round((sum(1 for x in placements if x == 1) / n) * 100, 1)
        top4 = round((sum(1 for x in placements if x <= 4) / n) * 100, 1)
        avg_lvl = sum(levels) / n
        playstyle = "Fast 9" if avg_lvl >= 8.6 else "Fast 8" if avg_lvl >= 7.7 else "Cấp 7" if avg_lvl >= 6.8 else "Cấp 6"

        # Top 4 item holders -> Core; remaining -> Flex
        raw_top = unit_counter.most_common(9)
        raw_top.sort(key=lambda pair: (len(unit_items[pair[0]]) > 0, sum(unit_items[pair[0]].values()), pair[1]), reverse=True)
        core, flex = [], []
        for idx, (uname, cnt) in enumerate(raw_top):
            rate = int(round((cnt / n) * 100))
            stars = max(set(unit_stars[uname]), key=unit_stars[uname].count)
            items = [it for it, _ in unit_items[uname].most_common(3)]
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

        # Clean MetaTFT-style comp title: [Top Trait] + [Main Carry] (+ [2nd Carry] if duplicate)
        top_trait_name = trait_style_score.most_common(1)[0][0] if trait_style_score else "Meta"
        carry1 = core[0]["name"] if core else "Carry"
        carry2 = core[1]["name"] if len(core) > 1 else ""
        comp_name = f"{top_trait_name} {carry1}"
        if comp_name in used_names and carry2:
            comp_name = f"{top_trait_name} {carry1} {carry2}"
        used_names.add(comp_name)

        top_traits = [t for t, _ in trait_counter.most_common(8)]
        top_augs = [a for a, _ in aug_counter.most_common(3)]
        slug = re.sub(r"[^a-z0-9]+", "-", comp_name.lower()).strip("-")

        comps_out.append({
            "id": f"vn-{slug}",
            "name": comp_name,
            "patch": detected_patch,
            "tier": assign_tier(avg, pick),
            "ranks": sorted(list(cl["ranks"])),
            "playstyle": playstyle,
            "difficulty": "Khó" if playstyle == "Fast 9" else "Trung bình",
            "gold": 96 if playstyle == "Fast 9" else 84,
            "splashChamp": carry1,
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
            "tips": f"Tổng hợp tự động từ {n} bàn đấu trong 3 ngày gần nhất tại máy chủ Việt Nam (Bản {detected_patch}).",
        })

    # Item API stats
    items_out = []
    for raw_it, idata in item_stats.items():
        cnt = len(idata["placements"])
        if cnt < 4:
            continue
        avg = round(sum(idata["placements"]) / cnt, 2)
        top4 = round((sum(1 for x in idata["placements"] if x <= 4) / cnt) * 100, 1)
        items_out.append({
            "id": raw_it,
            "name": clean_name(raw_it),
            "games": cnt,
            "avg": avg,
            "top4": top4,
            "holders": [h for h, _ in idata["holders"].most_common(3)],
        })
    items_out.sort(key=lambda x: x["avg"])

    # Augment API stats
    augs_out = []
    for aname, adata in aug_stats.items():
        cnt = len(adata["placements"])
        if cnt < 3:
            continue
        avg = round(sum(adata["placements"]) / cnt, 2)
        top4 = round((sum(1 for x in adata["placements"] if x <= 4) / cnt) * 100, 1)
        augs_out.append({
            "id": adata["raw"],
            "name": aname,
            "games": cnt,
            "avg": avg,
            "top4": top4,
        })
    augs_out.sort(key=lambda x: x["avg"])

    # MetaTFT.com-style relative 5-tier ranking (S, A, B, C, D) by composite score (Avg Place + Pick Rate stability)
    if comps_out:
        comps_out.sort(key=lambda c: (c["statsVN2"]["avg"] - min(c["statsVN2"]["pick"], 8.0) * 0.03))
        total_c = len(comps_out)
        for i, c in enumerate(comps_out):
            pct = i / max(total_c, 1)
            if pct < 0.15:
                c["tier"] = "S"
            elif pct < 0.40:
                c["tier"] = "A"
            elif pct < 0.65:
                c["tier"] = "B"
            elif pct < 0.85:
                c["tier"] = "C"
            else:
                c["tier"] = "D"
        tier_rank = {"S": 0, "A": 1, "B": 2, "C": 3, "D": 4}
        comps_out.sort(key=lambda c: (tier_rank.get(c["tier"], 9), c["statsVN2"]["avg"]))

    # Compute real MetaTFT-style power trend (up2/up/down/down2 + hot) vs previous comps.json
    prev_avg_map = {}
    if os.path.exists(OUTPUT_PATH):
        try:
            prev_data = json.load(open(OUTPUT_PATH, "r", encoding="utf-8"))
            prev_list = prev_data if isinstance(prev_data, list) else prev_data.get("comps", [])
            for pc in prev_list:
                pavg = (pc.get("statsVN2") or pc.get("stats") or {}).get("avg")
                if pavg is not None:
                    prev_avg_map[pc.get("id", "")] = float(pavg)
        except Exception:
            pass

    for c in comps_out:
        st = c["statsVN2"]
        c["hot"] = bool(st["win"] >= 18.0 or st["pick"] >= 5.0)
        prev_avg = prev_avg_map.get(c["id"])
        if prev_avg is not None:
            delta = prev_avg - st["avg"]  # positive = improved placement!
            if delta >= 0.12:
                c["trend"] = "up2"
            elif delta >= 0.04:
                c["trend"] = "up"
            elif delta <= -0.12:
                c["trend"] = "down2"
            elif delta <= -0.04:
                c["trend"] = "down"
            else:
                c["trend"] = ""
        else:
            c["trend"] = "up" if c["tier"] == "S" else ("down" if c["tier"] == "D" else "")

    vn_tz = datetime.timezone(datetime.timedelta(hours=7))
    updated_str = datetime.datetime.now(vn_tz).strftime("%H:%M %d/%m")
    payload = {
        "patch": detected_patch,
        "updatedAt": updated_str,
        "totalBoards": total_boards,
        "comps": comps_out[:45],
        "items": items_out[:60],
        "augments": augs_out[:60],
    }
    with open(OUTPUT_PATH, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    print(f"Saved {len(comps_out[:45])} clustered comps from {total_boards} boards to {OUTPUT_PATH}")


if __name__ == "__main__":
    main()
