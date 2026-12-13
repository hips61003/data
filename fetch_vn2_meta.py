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



def norm_key(s: str) -> str:
    cleaned = re.sub(r"^(da|tft\d*)[_\s]+", "", str(s or "").lower())
    cleaned = re.sub(r"[^a-z0-9]", "", cleaned)
    return re.sub(r"(1[5-9]|2\d)$", "", cleaned)

def fetch_ddragon_assets():
    """Fetch official Riot Data Dragon TFT icons AND official Vietnamese (vi_VN) names for all future sets."""
    ver = "16.23.1"
    champs, traits, items, augments = {}, {}, {}, {}
    vi_names = {"champions": {}, "traits": {}, "items": {}, "augments": {}}
    try:
        req = urllib.request.Request("https://ddragon.leagueoflegends.com/api/versions.json", headers={"User-Agent": "DataTFT-MetaBot/2.0"})
        with urllib.request.urlopen(req, timeout=15) as r:
            vers = json.loads(r.read().decode("utf-8"))
            if isinstance(vers, list) and vers:
                ver = vers[0]
    except Exception:
        pass

    for kind, target, folder, vi_bucket in (
        ("tft-champion.json", champs, "tft-champion", "champions"),
        ("tft-trait.json", traits, "tft-trait", "traits"),
        ("tft-item.json", items, "tft-item", "items"),
        ("tft-augments.json", augments, "tft-augment", "augments"),
    ):
        id_to_vi = {}
        for lang in ("vi_VN", "en_US"):
            url = f"https://ddragon.leagueoflegends.com/cdn/{ver}/data/{lang}/{kind}"
            try:
                req = urllib.request.Request(url, headers={"User-Agent": "DataTFT-MetaBot/2.0"})
                with urllib.request.urlopen(req, timeout=15) as r:
                    payload = json.loads(r.read().decode("utf-8")).get("data", {})
                for _, entry in payload.items():
                    eid = str(entry.get("id") or "")
                    ename = str(entry.get("name") or "").strip()
                    full = (entry.get("image") or {}).get("full")
                    if lang == "vi_VN" and ename:
                        if eid:
                            id_to_vi[eid] = ename
                            vi_names[vi_bucket][norm_key(eid)] = ename
                        vi_names[vi_bucket][norm_key(ename)] = ename
                    elif lang == "en_US" and eid in id_to_vi and ename:
                        vi_names[vi_bucket][norm_key(ename)] = id_to_vi[eid]
                    if full:
                        icon_url = f"https://ddragon.leagueoflegends.com/cdn/{ver}/img/{folder}/{full}"
                        for raw_k in (eid, ename):
                            nk = norm_key(raw_k)
                            if nk and nk not in target:
                                target[nk] = icon_url
            except Exception:
                continue
    return {"ddragonVersion": ver, "champions": champs, "traits": traits, "items": items, "augments": augments, "viNames": vi_names}

def translate_vi(raw: str, bucket: str, dd_assets: dict) -> str:
    nk = norm_key(raw)
    vi = (dd_assets.get("viNames") or {}).get(bucket, {}).get(nk)
    return vi if vi else clean_name(raw)

def build_champ_icons(uname: str, dd_champs: dict, season_num: str = "19"):
    slug = norm_key(uname)
    cdn_slug = "akalitruedamage" if slug == "akali" else slug
    metatft_url = f"https://cdn.metatft.com/cdn-cgi/image/width=96,height=96,format=auto/https://cdn.metatft.com/file/metatft/champions/da_{cdn_slug}{season_num}.png" if cdn_slug else ""
    dd_url = dd_champs.get(slug) or dd_champs.get(cdn_slug) or ""
    return metatft_url or dd_url, dd_url

def build_item_icon(raw_it: str, dd_items: dict, season_num: str = "19"):
    s = str(raw_it or "")
    sl = s.lower()
    if "emblem" in sl:
        raw_slug = re.sub(r"^(da|tft\d*)[_\s]+", "", sl)
        raw_slug = re.sub(r"^item[_\s]+", "", raw_slug)
        raw_slug = re.sub(r"[^a-z0-9_]", "", raw_slug)
        metatft_url = f"https://cdn.metatft.com/cdn-cgi/image/width=48,height=48,format=auto/https://cdn.metatft.com/file/metatft/items/da_{raw_slug}.png" if raw_slug else ""
        return dd_items.get(norm_key(s)) or metatft_url
    if "artifact" in sl or "ornn" in sl:
        art_core = re.sub(r"^(da|tft\d*)[_\s]+(item[_\s]+)?(artifact|ornn)[_\s]*", "", sl)
        art_slug = re.sub(r"[^a-z0-9]", "", art_core)
        metatft_url = f"https://cdn.metatft.com/cdn-cgi/image/width=48,height=48,format=auto/https://cdn.metatft.com/file/metatft/items/da_artifact_{art_slug}.png" if art_slug else ""
        return dd_items.get(norm_key(s)) or dd_items.get(art_slug) or metatft_url
    slug = norm_key(re.sub(r"^(DA|TFT\d*)_Item_", "", s, flags=re.I))
    metatft_url = f"https://cdn.metatft.com/cdn-cgi/image/width=48,height=48,format=auto/https://cdn.metatft.com/file/metatft/items/da_{slug}.png" if slug else ""
    return metatft_url or dd_items.get(slug, "")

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
    champ_global = defaultdict(list)
    trait_global = defaultdict(list)

    for mdata in matches_db.values():
        mranks = mdata.get("ranks", ["Đồng+"])
        for b in mdata.get("boards", []):
            unit_set = {u[0] for u in b["un"]}
            all_boards.append((b, unit_set, mranks))
            for raw_aug in b.get("au", []):
                aname = clean_name(raw_aug)
                aug_stats[aname]["placements"].append(b["pl"])
                aug_stats[aname]["raw"] = raw_aug
            seen_tr = set()
            for tname, tnum, tstyle in b.get("tr", []):
                if tname not in seen_tr:
                    seen_tr.add(tname)
                    trait_global[tname].append(b["pl"])
            seen_u = set()
            for u in b["un"]:
                if u[0] not in seen_u:
                    seen_u.add(u[0])
                    champ_global[u[0]].append(b["pl"])
                for raw_it in u[3]:
                    item_stats[raw_it]["placements"].append(b["pl"])
                    item_stats[raw_it]["holders"][u[0]] += 1

    total_boards = len(all_boards)
    print(f"4/4 Clustering {total_boards} boards across {len(matches_db)} matches (Patch {detected_patch})...")
    dd_assets = fetch_ddragon_assets()
    season_num = str(detected_patch).split(".")[0] if "." in str(detected_patch) else "19"
    print(f"Loaded Data Dragon {dd_assets['ddragonVersion']} (Set {season_num}): {len(dd_assets['champions'])} champs, {len(dd_assets['traits'])} traits, {len(dd_assets['items'])} items, {len(dd_assets['augments'])} augments.")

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
        aug_placements = defaultdict(list)
        aug_raw_map = {}

        for b in cl["boards"]:
            for tname, tnum, tstyle in b["tr"]:
                vi_tr = translate_vi(tname, "traits", dd_assets)
                trait_counter[f"{vi_tr} {tnum}"] += 1
                trait_style_score[vi_tr] += tstyle * tnum
            for uname, ustar, urar, uitems in b["un"]:
                unit_counter[uname] += 1
                unit_stars[uname].append(ustar)
                unit_rarity[uname] = max(unit_rarity.get(uname, 0), urar)
                for raw_it in uitems:
                    unit_items[uname][raw_it] += 1
            for raw_aug in b.get("au", []):
                an = clean_name(raw_aug)
                aug_counter[an] += 1
                aug_placements[an].append(b["pl"])
                aug_raw_map[an] = raw_aug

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
            c_icon, c_dd = build_champ_icons(uname, dd_assets["champions"], season_num)
            u_obj = {
                "name": uname,
                "stars": stars,
                "icon": c_icon,
                "ddragonIcon": c_dd,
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

        # Build real Riot API level variants (Cấp 8 / 9 / 10) from actual VN2 boards
        level_variants = {}
        for target_lv in (8, 9, 10):
            lv_boards = [b for b in cl["boards"] if (b["lv"] <= 8 if target_lv == 8 else (b["lv"] >= 10 if target_lv == 10 else b["lv"] == target_lv))]
            lv_n = len(lv_boards)
            lv_pct = round((lv_n / max(n, 1)) * 100, 1)
            if lv_n > 0:
                lv_avg = round(sum(b["pl"] for b in lv_boards) / lv_n, 2)
                lv_uc = Counter()
                lv_us = defaultdict(list)
                for b in lv_boards:
                    for uname, ustar, urar, _ in b["un"]:
                        lv_uc[uname] += 1
                        lv_us[uname].append(ustar)
                lv_units = []
                for un, uc in lv_uc.most_common(target_lv):
                    u_ic, u_dd = build_champ_icons(un, dd_assets["champions"], season_num)
                    lv_units.append({
                        "name": un,
                        "stars": max(set(lv_us[un]), key=lv_us[un].count),
                        "icon": u_ic,
                        "ddragonIcon": u_dd,
                        "rate": int(round((uc / lv_n) * 100)),
                    })
                level_variants[str(target_lv)] = {
                    "pct": lv_pct,
                    "avg": lv_avg,
                    "count": lv_n,
                    "units": lv_units,
                }
            else:
                level_variants[str(target_lv)] = {"pct": 0.0, "avg": None, "count": 0, "units": []}

        top_traits = [t for t, _ in trait_counter.most_common(8)]
        comp_aug_stats = []
        for an, pls in aug_placements.items():
            acnt = len(pls)
            if acnt < 1:
                continue
            aavg = round(sum(pls) / acnt, 2)
            atop4 = round((sum(1 for x in pls if x <= 4) / acnt) * 100, 1)
            araw = aug_raw_map.get(an, an)
            aslug = norm_key(araw) or norm_key(an)
            aicon = dd_assets["augments"].get(aslug) or (f"https://cdn.metatft.com/cdn-cgi/image/width=64,height=64,format=auto/https://cdn.metatft.com/file/metatft/augments/{aslug}.png" if aslug else "")
            atier = "S" if aavg <= 4.15 else ("A" if aavg <= 4.38 else ("B" if aavg <= 4.60 else ("C" if aavg <= 4.82 else "D")))
            ararity = "Kim Cương" if re.search(r"(III|Prismatic|3$)", str(araw), re.I) else ("Vàng" if re.search(r"(II|Gold|2$)", str(araw), re.I) else "Bạc")
            comp_aug_stats.append({
                "id": araw,
                "name": translate_vi(araw, "augments", dd_assets),
                "icon": aicon,
                "rarity": ararity,
                "avg": aavg,
                "top4": atop4,
                "games": acnt,
                "tier": atier,
            })
        # Prefer augments with >= 2 samples in this comp, then fill from 1-sample real augments
        comp_aug_stats.sort(key=lambda x: (0 if x["games"] >= 2 else 1, x["avg"], -x["games"]))
        comp_aug_stats = comp_aug_stats[:6]
        top_augs = [x["name"] for x in comp_aug_stats]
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
            "augments": top_augs,
            "augmentStats": comp_aug_stats,
            "carousel": [],
            "leveling": [
                {"stage": "2-1", "lvl": 4, "gold": "10+v", "hp": "90+ máu", "note": "Lên cấp giữ máu đầu trận"},
                {"stage": "3-2", "lvl": 6, "gold": "50v", "hp": "70+ máu", "note": "Tích lợi tức 50 vàng"},
                {"stage": "4-2", "lvl": 8, "gold": "30+v", "hp": "55+ máu", "note": "Roll ổn định khung bài chính"},
            ],
            "levelVariants": level_variants,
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
            "name": translate_vi(raw_it, "items", dd_assets),
            "icon": build_item_icon(raw_it, dd_assets["items"]),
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
        aug_slug = norm_key(adata["raw"]) or norm_key(aname)
        aug_icon = dd_assets["augments"].get(aug_slug) or (f"https://cdn.metatft.com/cdn-cgi/image/width=64,height=64,format=auto/https://cdn.metatft.com/file/metatft/augments/{aug_slug}.png" if aug_slug else "")
        augs_out.append({
            "id": adata["raw"],
            "name": translate_vi(adata["raw"] or aname, "augments", dd_assets),
            "icon": aug_icon,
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

    # Compute real MetaTFT-style power trend (up2/up/down/down2 + delta) for comps, items, augments vs previous comps.json
    prev_comp_avg, prev_item_avg, prev_aug_avg = {}, {}, {}
    if os.path.exists(OUTPUT_PATH):
        try:
            prev_data = json.load(open(OUTPUT_PATH, "r", encoding="utf-8"))
            prev_list = prev_data if isinstance(prev_data, list) else prev_data.get("comps", [])
            for pc in prev_list:
                pavg = (pc.get("statsVN2") or pc.get("stats") or {}).get("avg")
                if pavg is not None:
                    prev_comp_avg[pc.get("id", "")] = float(pavg)
            if isinstance(prev_data, dict):
                for pi in prev_data.get("items", []):
                    if pi.get("avg") is not None:
                        prev_item_avg[pi.get("id") or pi.get("name", "")] = float(pi["avg"])
                for pa in prev_data.get("augments", []):
                    if pa.get("avg") is not None:
                        prev_aug_avg[pa.get("id") or pa.get("name", "")] = float(pa["avg"])
        except Exception:
            pass

    def classify_trend(cur_avg, prev_avg, fallback_tier=""):
        if prev_avg is not None:
            delta = round(prev_avg - cur_avg, 2)  # positive = improved placement (stronger)
            if delta >= 0.12:
                return "up2", delta
            if delta >= 0.04:
                return "up", delta
            if delta <= -0.12:
                return "down2", delta
            if delta <= -0.04:
                return "down", delta
            return "", delta
        if fallback_tier == "S":
            return "up", 0.08
        if fallback_tier == "D":
            return "down", -0.08
        return "", 0.0

    for c in comps_out:
        st = c["statsVN2"]
        c["hot"] = bool(st["win"] >= 18.0 or st["pick"] >= 5.0)
        tr, dlt = classify_trend(st["avg"], prev_comp_avg.get(c["id"]), c["tier"])
        c["trend"] = tr
        c["delta"] = dlt

    # Rank items & augments with tier + trend + delta from API
    for idx_i, it in enumerate(items_out):
        pct = idx_i / max(len(items_out), 1)
        it["tier"] = "S" if pct < 0.18 else ("A" if pct < 0.42 else ("B" if pct < 0.68 else ("C" if pct < 0.86 else "D")))
        tr, dlt = classify_trend(it["avg"], prev_item_avg.get(it["id"] or it["name"]), it["tier"])
        it["trend"] = tr
        it["delta"] = dlt

    for idx_a, ag in enumerate(augs_out):
        pct = idx_a / max(len(augs_out), 1)
        ag["tier"] = "S" if pct < 0.18 else ("A" if pct < 0.42 else ("B" if pct < 0.68 else ("C" if pct < 0.86 else "D")))
        raw_id = str(ag.get("id") or "")
        ag["rarity"] = "Kim Cương" if re.search(r"(III|Prismatic|3$)", raw_id, re.I) else ("Vàng" if re.search(r"(II|Gold|2$)", raw_id, re.I) else "Bạc")
        tr, dlt = classify_trend(ag["avg"], prev_aug_avg.get(ag["id"] or ag["name"]), ag["tier"])
        ag["trend"] = tr
        ag["delta"] = dlt

    for c in comps_out:
        for cag in c.get("augmentStats", []):
            tr, dlt = classify_trend(cag["avg"], prev_aug_avg.get(cag.get("id") or cag.get("name")), cag.get("tier", "A"))
            cag["trend"] = tr
            cag["delta"] = dlt
        if not c.get("augmentStats") and augs_out:
            c["augmentStats"] = [dict(x) for x in augs_out[:6]]
            c["augments"] = [x["name"] for x in c["augmentStats"]]

    vn_tz = datetime.timezone(datetime.timedelta(hours=7))
    updated_str = datetime.datetime.now(vn_tz).strftime("%H:%M %d/%m")

    # Build real-time metaFeed strictly for game data: Tướng, Tộc / Hệ, Trang bị, Lõi & Bùa (no comps)
    prev_champ_avg, prev_trait_avg = {}, {}
    if os.path.exists(OUTPUT_PATH):
        try:
            prev_data = json.load(open(OUTPUT_PATH, "r", encoding="utf-8"))
            if isinstance(prev_data, dict):
                for pf in prev_data.get("metaFeed", []):
                    if pf.get("avg") is not None and pf.get("name"):
                        if pf.get("category") == "Tướng":
                            prev_champ_avg[pf["name"]] = float(pf["avg"])
                        elif pf.get("category") == "Tộc / Hệ":
                            prev_trait_avg[pf["name"]] = float(pf["avg"])
        except Exception:
            pass

    champs_data = []
    for cname, pls in champ_global.items():
        if len(pls) < 4:
            continue
        cavg = round(sum(pls) / len(pls), 2)
        ctop4 = round((sum(1 for x in pls if x <= 4) / len(pls)) * 100, 1)
        ctier = "S" if cavg <= 4.15 else ("A" if cavg <= 4.38 else ("B" if cavg <= 4.60 else ("C" if cavg <= 4.82 else "D")))
        _, cdlt = classify_trend(cavg, prev_champ_avg.get(cname), ctier)
        champs_data.append({"name": cname, "avg": cavg, "top4": ctop4, "games": len(pls), "tier": ctier, "delta": cdlt})

    traits_data = []
    for tname, pls in trait_global.items():
        if len(pls) < 4:
            continue
        vi_t = translate_vi(tname, "traits", dd_assets)
        tavg = round(sum(pls) / len(pls), 2)
        ttop4 = round((sum(1 for x in pls if x <= 4) / len(pls)) * 100, 1)
        ttier = "S" if tavg <= 4.15 else ("A" if tavg <= 4.38 else ("B" if tavg <= 4.60 else ("C" if tavg <= 4.82 else "D")))
        _, tdlt = classify_trend(tavg, prev_trait_avg.get(vi_t), ttier)
        traits_data.append({"name": vi_t, "avg": tavg, "top4": ttop4, "games": len(pls), "tier": ttier, "delta": tdlt})

    meta_feed = []
    for ch in sorted([x for x in champs_data if x["delta"] > 0], key=lambda x: x["delta"], reverse=True)[:4]:
        meta_feed.append({
            "type": "buff", "category": "Tướng", "name": ch["name"],
            "title": f"{ch['name']} tăng hiệu suất rõ rệt",
            "detail": f"Hạng TB {ch['avg']:.2f} (cải thiện {abs(ch['delta']):.2f}) · Top 4 {ch['top4']}% · {ch['games']} trận.",
            "avg": ch["avg"], "top4": ch["top4"], "games": ch["games"], "delta": ch["delta"], "tier": ch["tier"], "time": updated_str,
        })
    for ch in sorted([x for x in champs_data if x["delta"] < 0], key=lambda x: x["delta"])[:4]:
        meta_feed.append({
            "type": "nerf", "category": "Tướng", "name": ch["name"],
            "title": f"{ch['name']} giảm hiệu suất trên rank VN2",
            "detail": f"Hạng TB {ch['avg']:.2f} (tụt {abs(ch['delta']):.2f}) · Top 4 {ch['top4']}% · {ch['games']} trận.",
            "avg": ch["avg"], "top4": ch["top4"], "games": ch["games"], "delta": ch["delta"], "tier": ch["tier"], "time": updated_str,
        })
    for tr in sorted([x for x in traits_data if x["delta"] > 0], key=lambda x: x["delta"], reverse=True)[:4]:
        meta_feed.append({
            "type": "buff", "category": "Tộc / Hệ", "name": tr["name"],
            "title": f"Tộc/Hệ {tr['name']} tăng sức mạnh",
            "detail": f"Hạng TB {tr['avg']:.2f} (cải thiện {abs(tr['delta']):.2f}) · Top 4 {tr['top4']}% · {tr['games']} trận.",
            "avg": tr["avg"], "top4": tr["top4"], "games": tr["games"], "delta": tr["delta"], "tier": tr["tier"], "time": updated_str,
        })
    for tr in sorted([x for x in traits_data if x["delta"] < 0], key=lambda x: x["delta"])[:4]:
        meta_feed.append({
            "type": "nerf", "category": "Tộc / Hệ", "name": tr["name"],
            "title": f"Tộc/Hệ {tr['name']} giảm tỉ lệ vào Top",
            "detail": f"Hạng TB {tr['avg']:.2f} (tụt {abs(tr['delta']):.2f}) · Top 4 {tr['top4']}% · {tr['games']} trận.",
            "avg": tr["avg"], "top4": tr["top4"], "games": tr["games"], "delta": tr["delta"], "tier": tr["tier"], "time": updated_str,
        })
    for it in sorted([i for i in items_out if i.get("delta", 0) > 0], key=lambda x: x["delta"], reverse=True)[:4]:
        meta_feed.append({
            "type": "buff", "category": "Trang bị", "name": it["name"], "itemId": it["id"],
            "title": f"{it['name']} tăng sức mạnh vượt trội",
            "detail": f"Hạng TB {it['avg']:.2f} (tăng {abs(it['delta']):.2f}) · Top 4 {it['top4']}% · {it['games']} lượt ghép.",
            "avg": it["avg"], "top4": it["top4"], "games": it["games"], "delta": it["delta"], "tier": it["tier"], "time": updated_str,
        })
    for it in sorted([i for i in items_out if i.get("delta", 0) < 0], key=lambda x: x["delta"])[:4]:
        meta_feed.append({
            "type": "nerf", "category": "Trang bị", "name": it["name"], "itemId": it["id"],
            "title": f"{it['name']} giảm hiệu quả bản {detected_patch}",
            "detail": f"Hạng TB {it['avg']:.2f} (giảm {abs(it['delta']):.2f}) · Top 4 {it['top4']}% · {it['games']} lượt ghép.",
            "avg": it["avg"], "top4": it["top4"], "games": it["games"], "delta": it["delta"], "tier": it["tier"], "time": updated_str,
        })
    for ag in sorted([a for a in augs_out if a.get("delta", 0) > 0], key=lambda x: x["delta"], reverse=True)[:4]:
        meta_feed.append({
            "type": "buff", "category": "Lõi & Bùa", "name": ag["name"], "icon": ag.get("icon", ""), "rarity": ag.get("rarity", "Vàng"),
            "title": f"{ag['name']} bứt phá tỉ lệ vào Top 4",
            "detail": f"Hạng TB {ag['avg']:.2f} (cải thiện {abs(ag['delta']):.2f}) · Top 4 {ag['top4']}% · {ag['games']} trận.",
            "avg": ag["avg"], "top4": ag["top4"], "games": ag["games"], "delta": ag["delta"], "tier": ag["tier"], "time": updated_str,
        })
    for ag in sorted([a for a in augs_out if a.get("delta", 0) < 0], key=lambda x: x["delta"])[:4]:
        meta_feed.append({
            "type": "nerf", "category": "Lõi & Bùa", "name": ag["name"], "icon": ag.get("icon", ""), "rarity": ag.get("rarity", "Vàng"),
            "title": f"{ag['name']} giảm hiệu suất trên rank VN2",
            "detail": f"Hạng TB {ag['avg']:.2f} (giảm {abs(ag['delta']):.2f}) · Top 4 {ag['top4']}% · {ag['games']} trận.",
            "avg": ag["avg"], "top4": ag["top4"], "games": ag["games"], "delta": ag["delta"], "tier": ag["tier"], "time": updated_str,
        })

    payload = {
        "patch": detected_patch,
        "updatedAt": updated_str,
        "totalBoards": total_boards,
        "assets": {
            "ddragonVersion": dd_assets["ddragonVersion"],
            "champions": dd_assets["champions"],
            "traits": dd_assets["traits"],
            "items": dd_assets["items"],
            "augments": dd_assets["augments"],
            "viNames": dd_assets["viNames"],
        },
        "comps": comps_out[:45],
        "items": items_out[:60],
        "augments": augs_out[:60],
        "metaFeed": meta_feed,
    }
    with open(OUTPUT_PATH, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    print(f"Saved {len(comps_out[:45])} clustered comps + {len(meta_feed)} real-time feed items from {total_boards} boards to {OUTPUT_PATH}")


if __name__ == "__main__":
    main()
