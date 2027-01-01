#!/usr/bin/env python3
"""
Build compact, PII-free learned ETA & routing model for Isparta ("Nasıl Gitmeliyim?").
Reads static_cache.json, isparta_road_graph.json, otomusmus-data history, and phone master_archive.db.
Outputs: docs/data/transit_brain_model.json (minified, zero plates/driver names, pure Python + numpy).
"""

from __future__ import annotations

import gzip
import json
import math
import re
import sqlite3
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
import numpy as np

ROOT = Path(__file__).resolve().parent.parent
WORKSPACE_ROOT = ROOT.parent
STATIC_PATH = ROOT / "docs" / "data" / "static_cache.json"
ROAD_GRAPH_PATH = ROOT / "data" / "isparta_road_graph.json"
HIST_DIR = WORKSPACE_ROOT / "otomusmus-data" / "history"
PHONE_DB = WORKSPACE_ROOT / "url_snapshot_archiver" / "data" / "master_archive.db"
OUT_PATH = ROOT / "docs" / "data" / "transit_brain_model.json"

TR_TZ = timezone(timedelta(hours=3))
HOLIDAY_DATES = {"2027-01-01"}  # Official holiday dates separated from weekday baselines
LAT0, LNG0 = 37.7648, 30.5566
M_PER_LAT = 111320.0
M_PER_LNG = 111320.0 * math.cos(math.radians(LAT0))


def to_xy(lat: float, lng: float) -> tuple[float, float]:
    return ((lng - LNG0) * M_PER_LNG, (lat - LAT0) * M_PER_LAT)


def angle_diff_deg(a: float, b: float) -> float:
    return abs((a - b + 180.0) % 360.0 - 180.0)


def bearing_deg_xy(x1: float, y1: float, x2: float, y2: float) -> float:
    return (math.degrees(math.atan2(x2 - x1, y2 - y1)) + 360.0) % 360.0


def parse_tr_ts(s: str | None) -> float | None:
    if not s:
        return None
    s = str(s).strip()
    for fmt in ("%d.%m.%Y %H:%M:%S", "%Y-%m-%d %H:%M:%S"):
        try:
            return datetime.strptime(s, fmt).replace(tzinfo=TR_TZ).timestamp()
        except ValueError:
            continue
    return None


def clean_canonical_stops(static_data: dict) -> tuple[list[dict], dict[str, str]]:
    routes = static_data.get("routes", {})
    stop_records: dict[str, dict] = {}
    bearings_by_code: dict[str, list[float]] = defaultdict(list)
    same_route_pairs: set[tuple[str, str]] = set()

    for rcode, robj in routes.items():
        stops = robj.get("stops") or []
        pts = []
        for s in stops:
            sc = str(s.get("stop_code") or s.get("id") or "").strip()
            lat, lng = s.get("lat"), s.get("lng")
            if not sc or lat is None or lng is None:
                continue
            x, y = to_xy(float(lat), float(lng))
            pts.append((sc, x, y, str(s.get("name") or "").strip(), float(lat), float(lng)))
            if sc not in stop_records:
                stop_records[sc] = {
                    "names": Counter(),
                    "lat": float(lat),
                    "lng": float(lng),
                    "x": x,
                    "y": y,
                    "routes": set(),
                }
            stop_records[sc]["names"][str(s.get("name") or "").strip()] += 1
            stop_records[sc]["routes"].add(rcode)

        for i in range(len(pts)):
            sc_i, xi, yi, _, _, _ = pts[i]
            if len(pts) >= 2:
                if i == 0:
                    b = bearing_deg_xy(xi, yi, pts[1][1], pts[1][2])
                elif i == len(pts) - 1:
                    b = bearing_deg_xy(pts[i - 1][1], pts[i - 1][2], xi, yi)
                else:
                    b = bearing_deg_xy(pts[i - 1][1], pts[i - 1][2], pts[i + 1][1], pts[i + 1][2])
                bearings_by_code[sc_i].append(b)
            for j in range(i + 1, len(pts)):
                sc_j = pts[j][0]
                if sc_i != sc_j:
                    a, b_code = (sc_i, sc_j) if sc_i < sc_j else (sc_j, sc_i)
                    same_route_pairs.add((a, b_code))

    mean_bearing: dict[str, float | None] = {}
    for sc, blist in bearings_by_code.items():
        if not blist:
            mean_bearing[sc] = None
        else:
            sx = sum(math.sin(math.radians(b)) for b in blist)
            cx = sum(math.cos(math.radians(b)) for b in blist)
            mean_bearing[sc] = (math.degrees(math.atan2(sx, cx)) + 360.0) % 360.0

    codes = sorted(stop_records.keys())
    n = len(codes)
    parent = list(range(n))

    def find(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    pairs = []
    for i in range(n):
        ri = stop_records[codes[i]]
        for j in range(i + 1, n):
            rj = stop_records[codes[j]]
            dist = math.hypot(ri["x"] - rj["x"], ri["y"] - rj["y"])
            if dist <= 35.0:
                pairs.append((dist, i, j))
    pairs.sort()

    cluster_members: dict[int, list[int]] = {i: [i] for i in range(n)}
    for _, i, j in pairs:
        ci, cj = find(i), find(j)
        if ci == cj:
            continue
        ok = True
        for mi in cluster_members[ci]:
            for mj in cluster_members[cj]:
                ca, cb = codes[mi], codes[mj]
                pk = (ca, cb) if ca < cb else (cb, ca)
                if pk in same_route_pairs:
                    ok = False
                    break
                d_ij = math.hypot(
                    stop_records[ca]["x"] - stop_records[cb]["x"],
                    stop_records[ca]["y"] - stop_records[cb]["y"],
                )
                if d_ij > 40.0:
                    ok = False
                    break
                bi, bj = mean_bearing.get(ca), mean_bearing.get(cb)
                if bi is not None and bj is not None and angle_diff_deg(bi, bj) > 50.0:
                    ok = False
                    break
            if not ok:
                break
        if ok:
            parent[cj] = ci
            cluster_members[ci].extend(cluster_members[cj])
            del cluster_members[cj]

    code_to_canon: dict[str, str] = {}
    stops_out = []
    for idx, (_, members) in enumerate(sorted(cluster_members.items(), key=lambda kv: codes[kv[0]]), 1):
        cid = f"C{idx:03d}"
        m_codes = [codes[m] for m in members]
        all_names = Counter()
        all_routes = set()
        for mc in m_codes:
            all_names.update(stop_records[mc]["names"])
            all_routes.update(stop_records[mc]["routes"])
            code_to_canon[mc] = cid
        best_name = all_names.most_common(1)[0][0]
        lat_c = round(float(np.mean([stop_records[mc]["lat"] for mc in m_codes])), 5)
        lng_c = round(float(np.mean([stop_records[mc]["lng"] for mc in m_codes])), 5)
        stops_out.append({
            "id": cid,
            "n": best_name,
            "la": lat_c,
            "ln": lng_c,
            "r": sorted(all_routes),
        })
    return stops_out, code_to_canon


def build_route_geometries(static_data: dict, code_to_canon: dict[str, str]) -> dict[str, dict]:
    junction_xy = []
    roundabout_xy = []
    if ROAD_GRAPH_PATH.exists():
        rg = json.loads(ROAD_GRAPH_PATH.read_text(encoding="utf-8"))
        deg = Counter()
        for e in rg.get("edges", []):
            deg[e["u"]] += 1
            deg[e["v"]] += 1
            if e.get("roundabout"):
                for pt in e.get("xy", []):
                    roundabout_xy.append((float(pt[0]), float(pt[1])))
        nodes = rg.get("nodes", [])
        for nid, cnt in deg.items():
            if cnt >= 6 and 0 <= nid < len(nodes):
                junction_xy.append((float(nodes[nid]["x"]), float(nodes[nid]["y"])))
    j_arr = np.array(junction_xy, dtype=np.float64) if junction_xy else np.zeros((0, 2))
    r_arr = np.array(roundabout_xy, dtype=np.float64) if roundabout_xy else np.zeros((0, 2))

    route_models = {}
    for rcode, robj in static_data.get("routes", {}).items():
        stops = robj.get("stops") or []
        poly = robj.get("polyline") or []
        if len(stops) < 2:
            continue
        if len(poly) >= 2:
            pxy = np.array([to_xy(p[0], p[1]) for p in poly], dtype=np.float64)
        else:
            pxy = np.array([to_xy(s["lat"], s["lng"]) for s in stops], dtype=np.float64)

        seg_vecs = pxy[1:] - pxy[:-1]
        seg_lens = np.hypot(seg_vecs[:, 0], seg_vecs[:, 1])
        keep = np.concatenate([[True], seg_lens > 0.5])
        pxy = pxy[keep]
        if len(pxy) < 2:
            continue
        if len(pxy) >= 10 and math.hypot(float(pxy[0, 0] - pxy[-1, 0]), float(pxy[0, 1] - pxy[-1, 1])) <= 450.0:
            s0x, s0y = to_xy(float(stops[0]["lat"]), float(stops[0]["lng"]))
            s1x, s1y = to_xy(float(stops[1]["lat"]), float(stops[1]["lng"]))
            dists0 = np.hypot(pxy[:, 0] - s0x, pxy[:, 1] - s0y)
            k0 = int(np.argmin(dists0))
            k1 = int(np.argmin(np.hypot(pxy[:, 0] - s1x, pxy[:, 1] - s1y)))
            n_loop = len(pxy) - 1
            fwd_after_k0 = (k1 - k0) % n_loop
            if 0 < k0 < n_loop and float(dists0[k0]) <= 60.0 and float(dists0[k0]) + 35.0 < float(dists0[0]) and fwd_after_k0 < k1:
                pxy = np.vstack([pxy[k0:-1], pxy[: k0 + 1]])
        seg_vecs = pxy[1:] - pxy[:-1]
        seg_lens = np.hypot(seg_vecs[:, 0], seg_vecs[:, 1])
        cum_s = np.concatenate([[0.0], np.cumsum(seg_lens)])
        seg_bearings = (np.degrees(np.arctan2(seg_vecs[:, 0], seg_vecs[:, 1])) + 360.0) % 360.0

        stop_s = []
        stop_canon = []
        stop_xy = []
        stop_coords = []
        stop_names = []
        min_seg_idx = 0
        for s in stops:
            lat_f, lng_f = float(s["lat"]), float(s["lng"])
            sx, sy = to_xy(lat_f, lng_f)
            stop_xy.append((sx, sy))
            stop_coords.append([round(lat_f, 5), round(lng_f, 5)])
            stop_names.append(str(s.get("name") or "").strip())
            sc = str(s.get("stop_code") or s.get("id") or "").strip()
            stop_canon.append(code_to_canon.get(sc, sc))
            best_s = cum_s[min_seg_idx]
            best_d = 1e9
            best_idx = min_seg_idx
            max_search = min(len(seg_lens), min_seg_idx + max(45, len(seg_lens) // 2))
            for lo, hi in ((min_seg_idx, max_search), (0, len(seg_lens))):
                for k in range(lo, hi):
                    ax, ay = pxy[k]
                    vx, vy = seg_vecs[k]
                    L2 = seg_lens[k] ** 2
                    t = max(0.0, min(1.0, ((sx - ax) * vx + (sy - ay) * vy) / max(L2, 1e-6)))
                    px, py = ax + t * vx, ay + t * vy
                    d = math.hypot(sx - px, sy - py)
                    score = d + 0.015 * abs((cum_s[k] + t * seg_lens[k]) - cum_s[min_seg_idx])
                    if score < best_d:
                        best_d = score
                        best_s = cum_s[k] + t * seg_lens[k]
                        best_idx = k
                if best_d < 90.0:
                    break
            if stop_s and best_s <= stop_s[-1] + 5.0:
                best_s = stop_s[-1] + max(25.0, math.hypot(sx - stop_xy[-2][0], sy - stop_xy[-2][1]))
            else:
                min_seg_idx = best_idx
            stop_s.append(float(best_s))

        links = []
        for i in range(len(stops) - 1):
            s0, s1 = stop_s[i], stop_s[i + 1]
            length_m = max(25.0, s1 - s0)
            crow_m = max(15.0, math.hypot(stop_xy[i + 1][0] - stop_xy[i][0], stop_xy[i + 1][1] - stop_xy[i][1]))
            i0 = max(0, int(np.searchsorted(cum_s, s0)) - 1)
            i1 = min(len(seg_bearings) - 1, int(np.searchsorted(cum_s, s1)))
            turn_sum = 0.0
            for k in range(i0, i1):
                da = angle_diff_deg(float(seg_bearings[k + 1]), float(seg_bearings[k]))
                if da > 8.0:
                    turn_sum += da
            pts_slice = pxy[i0 : i1 + 2]
            n_junc = 0
            has_rbt = 0
            if len(pts_slice) > 0 and len(j_arr) > 0:
                for pt in pts_slice[:: max(1, len(pts_slice) // 8)]:
                    if np.min(np.hypot(j_arr[:, 0] - pt[0], j_arr[:, 1] - pt[1])) <= 22.0:
                        n_junc += 1
                    if len(r_arr) > 0 and np.min(np.hypot(r_arr[:, 0] - pt[0], r_arr[:, 1] - pt[1])) <= 25.0:
                        has_rbt = 1
            links.append({
                "length_m": round(length_m, 1),
                "circuity": round(length_m / crow_m, 3),
                "turn_deg": round(turn_sum, 1),
                "junctions": min(n_junc, 6),
                "roundabout": has_rbt,
            })

        sched_compact: dict[str, list[str]] = {}
        last_dep: dict[str, str] = {}
        for g_key, items in (robj.get("schedules") or {}).items():
            times = []
            for it in items or []:
                tm = str((it or {}).get("time") or "").strip()
                if re.match(r"^\d{2}:\d{2}$", tm):
                    times.append(tm)
            times = sorted(set(times))
            if times:
                sched_compact[str(g_key)] = times
                last_dep[str(g_key)] = times[-1]

        route_models[rcode] = {
            "route_no": rcode,
            "name": str(robj.get("name") or "").strip(),
            "pxy": pxy,
            "seg_vecs": seg_vecs,
            "seg_lens": seg_lens,
            "cum_s": cum_s,
            "seg_bearings": seg_bearings,
            "stop_s": np.array(stop_s, dtype=np.float64),
            "stop_canon": stop_canon,
            "stop_coords": stop_coords,
            "stop_names": stop_names,
            "links": links,
            "schedules": sched_compact,
            "last_dep": last_dep,
        }
    return route_models


def project_ping_to_route(
    rm: dict,
    x: float,
    y: float,
    heading_deg: float | None = None,
    prev_s: float | None = None,
    dt_sec: float = 0.0,
) -> tuple[float, float]:
    pxy = rm["pxy"]
    vecs = rm["seg_vecs"]
    lens = rm["seg_lens"]
    dx = x - pxy[:-1, 0]
    dy = y - pxy[:-1, 1]
    L2 = np.maximum(lens * lens, 1e-6)
    t = np.clip((dx * vecs[:, 0] + dy * vecs[:, 1]) / L2, 0.0, 1.0)
    proj_x = pxy[:-1, 0] + t * vecs[:, 0]
    proj_y = pxy[:-1, 1] + t * vecs[:, 1]
    dists = np.hypot(x - proj_x, y - proj_y)
    cand_s = rm["cum_s"][:-1] + t * lens

    score = dists.copy()
    if heading_deg is not None:
        adiff = np.abs((rm["seg_bearings"] - heading_deg + 180.0) % 360.0 - 180.0)
        score = score + np.where(adiff > 75.0, 400.0 + adiff, 0.25 * adiff)
    if prev_s is not None and 0.0 < dt_sec <= 600.0:
        ds = cand_s - prev_s
        max_fwd = max(250.0, 26.0 * dt_sec + 180.0)
        bad_jump = (ds < -70.0) | (ds > max_fwd)
        score = score + np.where(bad_jump, 350.0, 0.0)
    k = int(np.argmin(score))
    return (float(cand_s[k]), float(dists[k]))


def collect_link_samples(route_models: dict[str, dict]) -> tuple[int, list[tuple[str, float, int, float, int]]]:
    dedup_map: dict[tuple[str, str, int], tuple[float, float, float, str]] = {}

    if HIST_DIR.exists():
        for fp in sorted(HIST_DIR.glob("202*/*.jsonl.gz")):
            with gzip.open(fp, "rt", encoding="utf-8") as f:
                for line in f:
                    if not line.strip():
                        continue
                    rec = json.loads(line)
                    for rcode, buses in (rec.get("r") or {}).items():
                        if rcode not in route_models:
                            continue
                        for b in buses:
                            lat, lng = b.get("la"), b.get("ln")
                            plate = str(b.get("p") or b.get("i") or "").strip()
                            ep = parse_tr_ts(b.get("t"))
                            if not plate or lat is None or lng is None or ep is None:
                                continue
                            key = (rcode, plate, int(round(ep)))
                            if key not in dedup_map:
                                dedup_map[key] = (ep, float(lat), float(lng), str(b.get("st") or ""))

    if PHONE_DB.exists():
        conn = sqlite3.connect(str(PHONE_DB))
        for (gz_blob,) in conn.execute("SELECT data_gz FROM bus_ticks ORDER BY captured_at_utc ASC"):
            d = json.loads(gzip.decompress(gz_blob).decode("utf-8"))
            for rcode, buses in (d.get("routes") or {}).items():
                if rcode not in route_models:
                    continue
                for b in buses:
                    lat, lng = b.get("lat"), b.get("lng")
                    plate = str(b.get("plaka") or "").strip()
                    ep = parse_tr_ts(b.get("son_ts"))
                    if not plate or lat is None or lng is None or ep is None:
                        continue
                    key = (rcode, plate, int(round(ep)))
                    if key not in dedup_map:
                        dedup_map[key] = (ep, float(lat), float(lng), str(b.get("durum") or ""))
        conn.close()

    by_veh: dict[tuple[str, str], list] = defaultdict(list)
    for (rcode, plate, _), val in dedup_map.items():
        by_veh[(rcode, plate)].append(val)

    trip_count = 0
    link_samples: list[tuple[str, float, int, float, int]] = []

    for (rcode, _plate), pts in by_veh.items():
        pts.sort(key=lambda r: r[0])
        rm = route_models[rcode]
        stop_s = rm["stop_s"]

        raw_xy = []
        for ep, lat, lng, st in pts:
            if st in ("HAT_DISI_PARK", "MOLA_BEKLIYOR"):
                continue
            x, y = to_xy(lat, lng)
            if raw_xy:
                dt = ep - raw_xy[-1][0]
                if dt <= 1.0:
                    continue
                dist = math.hypot(x - raw_xy[-1][1], y - raw_xy[-1][2])
                if dt < 600.0 and (dist / dt) > 30.0:
                    continue
            raw_xy.append((ep, x, y))

        headings: list[float | None] = [None] * len(raw_xy)
        for i in range(len(raw_xy)):
            x0, y0, t0 = raw_xy[i][1], raw_xy[i][2], raw_xy[i][0]
            h_val = None
            for j in range(i + 1, min(len(raw_xy), i + 6)):
                if raw_xy[j][0] - t0 > 300.0:
                    break
                if math.hypot(raw_xy[j][1] - x0, raw_xy[j][2] - y0) >= 15.0:
                    h_val = bearing_deg_xy(x0, y0, raw_xy[j][1], raw_xy[j][2])
                    break
            if h_val is None:
                for j in range(i - 1, max(-1, i - 6), -1):
                    if t0 - raw_xy[j][0] > 300.0:
                        break
                    if math.hypot(x0 - raw_xy[j][1], y0 - raw_xy[j][2]) >= 15.0:
                        h_val = bearing_deg_xy(raw_xy[j][1], raw_xy[j][2], x0, y0)
                        break
            headings[i] = h_val

        filtered = []
        prev_s = None
        prev_t = 0.0
        for i, (ep, x, y) in enumerate(raw_xy):
            dt_prev = (ep - prev_t) if prev_s is not None else 0.0
            if dt_prev > 900.0:
                prev_s = None
            s_val, perp_d = project_ping_to_route(rm, x, y, headings[i], prev_s, dt_prev)
            if perp_d > 120.0:
                continue
            if prev_s is not None and (s_val < prev_s - 180.0):
                s_st, perp_d2 = project_ping_to_route(rm, x, y, headings[i], None, 0.0)
                if perp_d2 <= 120.0:
                    s_val, perp_d = s_st, perp_d2
            prev_s = s_val
            prev_t = ep
            filtered.append((ep, s_val))

        if len(filtered) < 4:
            continue

        cur = [filtered[0]]
        segs = []
        for p in filtered[1:]:
            if (p[0] - cur[-1][0]) > 900.0 or (p[1] - cur[-1][1]) < -180.0:
                if len(cur) >= 4:
                    segs.append(cur)
                cur = [p]
            else:
                cur.append(p)
        if len(cur) >= 4:
            segs.append(cur)

        for seg in segs:
            t_arr = np.array([p[0] for p in seg], dtype=np.float64)
            s_arr = np.array([p[1] for p in seg], dtype=np.float64)
            after_orig = np.where(s_arr > float(stop_s[0]) + 65.0)[0]
            if len(after_orig) == 0:
                continue
            start_k = max(0, int(after_orig[0]) - 1)
            before_dest = np.where(s_arr >= float(stop_s[-1]) - 50.0)[0]
            end_k = int(before_dest[0]) if len(before_dest) > 0 else len(seg) - 1
            if end_k - start_k < 3:
                continue
            t_sub = t_arr[start_k : end_k + 1]
            s_sub = np.maximum.accumulate(s_arr[start_k : end_k + 1])
            if (s_sub[-1] - s_sub[0]) < 600.0:
                continue
            trip_count += 1

            n_stops = len(stop_s)
            t_cross = np.full(n_stops, np.nan)
            r_buf = 22.0
            for idx_s, s0 in enumerate(stop_s):
                if s0 < s_sub[0] - r_buf or s0 > s_sub[-1] + r_buf:
                    continue
                in_b = np.where((s_sub >= s0 - r_buf) & (s_sub <= s0 + r_buf))[0]
                if len(in_b) > 0:
                    t_cross[idx_s] = 0.5 * (t_sub[in_b[0]] + t_sub[in_b[-1]])
                else:
                    pos = int(np.searchsorted(s_sub, s0))
                    if 0 < pos < len(s_sub) and (s_sub[pos] - s_sub[pos - 1]) > 1.0:
                        dt_gap = t_sub[pos] - t_sub[pos - 1]
                        if dt_gap <= 240.0:
                            w = (s0 - s_sub[pos - 1]) / (s_sub[pos] - s_sub[pos - 1])
                            t_cross[idx_s] = t_sub[pos - 1] + w * dt_gap

            for li in range(n_stops - 1):
                if not np.isnan(t_cross[li]) and not np.isnan(t_cross[li + 1]):
                    dt_link = float(t_cross[li + 1] - t_cross[li])
                    L_link = rm["links"][li]["length_m"]
                    v_mps = L_link / max(dt_link, 1e-3)
                    min_v = 3.33 if li == 0 else 0.6
                    max_dt = 300.0 if li == 0 else 600.0
                    if min_v <= v_mps <= 26.0 and 6.0 <= dt_link <= max_dt:
                        dt_mid = datetime.fromtimestamp(0.5 * (t_cross[li] + t_cross[li + 1]), tz=TR_TZ)
                        h_mid = dt_mid.hour + dt_mid.minute / 60.0
                        is_hol = 1 if (dt_mid.strftime("%Y-%m-%d") in HOLIDAY_DATES or dt_mid.weekday() >= 5) else 0
                        link_samples.append((rcode, h_mid, li, dt_link, is_hol))

    return trip_count, link_samples


def main() -> None:
    static_data = json.loads(STATIC_PATH.read_text(encoding="utf-8"))
    stops_out, code_to_canon = clean_canonical_stops(static_data)
    route_models = build_route_geometries(static_data, code_to_canon)
    trip_count, link_samples = collect_link_samples(route_models)

    def feat_vec(rm: dict, li: int, h: float, is_hol: int = 0) -> np.ndarray:
        lk = rm["links"][li]
        rad = 2.0 * math.pi * h / 24.0
        peak_pm = 1.0 if (16.0 <= h <= 19.0 and not is_hol) else 0.0
        peak_am = 1.0 if (7.5 <= h <= 9.5 and not is_hol) else 0.0
        return np.array([
            1.0,
            math.log(max(lk["length_m"], 20.0)),
            lk["turn_deg"] / 180.0,
            float(lk["junctions"]),
            float(lk["roundabout"]),
            max(0.0, lk["circuity"] - 1.0),
            math.sin(rad),
            math.cos(rad),
            peak_am,
            peak_pm,
            float(is_hol),
        ], dtype=np.float64)

    X = np.array([feat_vec(route_models[r], li, h, is_hol) for (r, h, li, _, is_hol) in link_samples])
    y = np.array([math.log(dt) for (_, _, _, dt, _) in link_samples])

    reg = np.eye(X.shape[1]) * 5.0
    reg[0, 0] = 1e-6
    beta = np.linalg.solve(X.T @ X + reg, X.T @ y)
    res_prior = y - (X @ beta)

    # Keep per-link Empirical Bayes residuals purely from weekday/non-holiday traversals
    # so holiday/weekend regimes never dilute weekday link baselines
    rl_vals: dict[tuple[str, int], list[float]] = defaultdict(list)
    weekday_links = 0
    holiday_links = 0
    for idx, (r, _, li, _, is_hol) in enumerate(link_samples):
        if is_hol:
            holiday_links += 1
        else:
            weekday_links += 1
            rl_vals[(r, li)].append(float(res_prior[idx]))

    lam = 6.0
    routes_export: dict[str, dict] = {}
    for rcode in sorted(route_models.keys()):
        rm = route_models[rcode]
        link_sec_base = []
        link_std = []
        for li in range(len(rm["links"])):
            base_log = float(feat_vec(rm, li, 12.0, 0) @ beta)
            vals = rl_vals.get((rcode, li), [])
            n_obs = len(vals)
            eb_res = (n_obs / (n_obs + lam)) * float(np.mean(vals)) if n_obs > 0 else 0.0
            var = ((n_obs * float(np.var(vals)) + lam * 0.08) / (n_obs + lam)) if n_obs > 0 else 0.14
            std = float(np.clip(math.sqrt(max(var, 0.01)), 0.12, 0.55))
            sec = float(np.clip(math.exp(base_log + eb_res + 0.5 * min(var, 0.25)), 8.0, 600.0))
            if not math.isfinite(sec):
                sec = max(12.0, rm["links"][li]["length_m"] / 6.0)
            link_sec_base.append(round(sec, 1))
            link_std.append(round(std, 2))

        wk_last = rm["last_dep"].get("1", "")
        evening_active = bool(wk_last and wk_last >= "17:00")
        routes_export[rcode] = {
            "name": rm["name"],
            "stop_s": [round(float(v), 0) for v in rm["stop_s"]],
            "stop_ids": rm["stop_canon"],
            "stop_coords": rm["stop_coords"],
            "stop_names": rm["stop_names"],
            "link_sec_base": link_sec_base,
            "link_std": link_std,
            "evening_active_after_17": evening_active,
            "schedules": rm["schedules"],
            "last_dep": rm["last_dep"],
        }

    now_tr = datetime.now(TR_TZ).strftime("%d.%m.%Y %H:%M")
    rush_pm_mult = round(float(math.exp(beta[9])), 3)
    rush_am_mult = round(float(math.exp(beta[8])), 3)
    holiday_mult = round(float(math.exp(beta[10])), 3)

    payload = {
        "schema_version": 2,
        "generated_at_tr": now_tr,
        "training_trips": trip_count,
        "training_links": len(link_samples),
        "weekday_links": weekday_links,
        "holiday_links": holiday_links,
        "default_walk_kmh": 5.0,
        "beta": {
            "intercept": round(float(beta[0]), 4),
            "log_length_m": round(float(beta[1]), 4),
            "turn_180_units": round(float(beta[2]), 4),
            "major_junctions": round(float(beta[3]), 4),
            "roundabout": round(float(beta[4]), 4),
            "circuity_excess": round(float(beta[5]), 4),
            "sin_h": round(float(beta[6]), 4),
            "cos_h": round(float(beta[7]), 4),
            "rush_am": round(float(beta[8]), 4),
            "rush_pm": round(float(beta[9]), 4),
            "holiday": round(float(beta[10]), 4),
        },
        "rush_am_mult": rush_am_mult,
        "rush_pm_mult": rush_pm_mult,
        "holiday_mult": holiday_mult,
        "holiday_dates": sorted(HOLIDAY_DATES),
        "stops": stops_out,
        "routes": routes_export,
    }

    OUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    assert "32 HO" not in text, "Privacy check failed: plate detected!"
    assert "NaN" not in text and "Infinity" not in text, "Invalid float detected!"
    OUT_PATH.write_text(text, encoding="utf-8")
    size_kb = OUT_PATH.stat().st_size / 1024.0
    print(f"[transit_brain] wrote {OUT_PATH} ({size_kb:.1f} KB)")
    print(f"  stops={len(stops_out)}, routes={len(routes_export)}, trips={trip_count}, links={len(link_samples)} (weekday={weekday_links}, holiday={holiday_links})")
    print(f"  rush_am_mult={rush_am_mult}, rush_pm_mult={rush_pm_mult}, holiday_mult={holiday_mult}, turn_180_beta={payload['beta']['turn_180_units']}")


if __name__ == "__main__":
    main()
