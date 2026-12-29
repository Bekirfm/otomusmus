#!/usr/bin/env python3
"""
3-Stage Road-Locked & City-Bus Kinematic Smoothing Engine for Isparta Rain Map.

Zero heavy GIS dependencies — pure Python stdlib + numpy + scipy only.
Pipeline:
  Stage 1A: Isparta drivable road graph cache (Overpass API with OpenFreeMap MVT z=14 fallback).
            Projects stops from docs/data/static_cache.json onto directed edges.
  Stage 1B: HMM / Viterbi map-matching with bearing alignment & bounded directed Dijkstra.
  Stage 2:  5 m resampling, 3-point Menger curvature radius R(s), turn speed ceiling
            (a_lat_max = 1.6 m/s^2, v_max = 16.7 m/s), forward/backward accel/brake passes.
  Stage 3:  Time-locked replay with stop/junction dwell distribution, compact delta-integer
            JS export (docs/data/replay_smooth.js), and reusable live_kinematic_step().
"""

from __future__ import annotations

import argparse
import collections
import concurrent.futures
import dataclasses
import datetime
import gzip
import heapq
import json
import math
import shutil
import sqlite3
import struct
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

import numpy as np
from scipy.spatial import cKDTree

# ==============================================================================
# Constants & Local Planar Metric Projection (Isparta)
# ==============================================================================

LAT0 = 37.7648
LON0 = 30.5566
M_PER_DEG_LAT = 111_132.92
M_PER_DEG_LON = 111_319.49 * math.cos(math.radians(LAT0))

# BBox covering all Isparta bus positions & stops with margin
BBOX_SOUTH = 37.740
BBOX_WEST = 30.475
BBOX_NORTH = 37.862
BBOX_EAST = 30.610

TR_TZ = datetime.timezone(datetime.timedelta(hours=3))
UTC_TZ = datetime.timezone.utc

# Kinematics (12 m city bus)
A_LAT_MAX = 1.6      # m/s^2 comfortable lateral acceleration
A_ACC = 1.0          # m/s^2 acceleration
A_BRAKE = 1.5        # m/s^2 comfortable braking
V_GLOBAL_MAX = 16.7  # m/s (~60.1 km/h)
V_FLOOR = 1.5        # m/s travel-time integration floor
RESAMPLE_DS = 5.0    # m

# Map-matching & replay parameters
CANDIDATE_RADIUS_M = 45.0
CANDIDATE_TOP_K = 6
SIGMA_Z = 12.0
MAX_GAP_SEC = 300.0
DRIFT_DIST_M = 15.0

SPEED_LIMIT_BY_CLASS = {
    "motorway": 16.7,
    "motorway_link": 13.9,
    "trunk": 16.7,
    "trunk_link": 12.5,
    "primary": 13.9,
    "primary_link": 11.1,
    "secondary": 13.9,
    "secondary_link": 11.1,
    "tertiary": 12.5,
    "tertiary_link": 9.7,
    "residential": 9.7,
    "minor": 9.7,
    "unclassified": 9.7,
    "living_street": 6.9,
    "service": 6.9,
    "busway": 12.5,
}

EXCLUDED_MVT_CLASSES = {
    "footway", "path", "steps", "cycleway", "pedestrian",
    "track", "bridleway", "rail", "transit", "ferry", "raceway",
    "construction", "pier", "aerialway", "corridor",
}

DEFAULT_REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_GRAPH_PATH = DEFAULT_REPO_ROOT / "data" / "isparta_road_graph.json"
DEFAULT_STATIC_CACHE = DEFAULT_REPO_ROOT / "docs" / "data" / "static_cache.json"
DEFAULT_DB_PATH = Path(r"F:\Antigravitim\otobusmap\otobus_master.db")
DEFAULT_REPLAY_RAW = DEFAULT_REPO_ROOT / "docs" / "data" / "replay_data.js"
DEFAULT_OUT_JS = DEFAULT_REPO_ROOT / "docs" / "data" / "replay_smooth.js"
DEFAULT_LOCAL_OUT_JS = Path(r"F:\Antigravitim\otobusmap\replay_smooth.js")


def latlon_to_xy(lat: float, lon: float) -> tuple[float, float]:
    return (lon - LON0) * M_PER_DEG_LON, (lat - LAT0) * M_PER_DEG_LAT


def xy_to_latlon(x: float, y: float) -> tuple[float, float]:
    return LAT0 + y / M_PER_DEG_LAT, LON0 + x / M_PER_DEG_LON


def bearing_rad(dx: float, dy: float) -> float:
    return math.atan2(dy, dx)


def angle_diff_cos(a: float, b: float) -> float:
    return math.cos(a - b)


def point_to_segment_proj(
    px: float, py: float, ax: float, ay: float, bx: float, by: float
) -> tuple[float, float, float, float, float]:
    """Return (proj_x, proj_y, t_in_[0,1], dist, seg_len)."""
    vx = bx - ax
    vy = by - ay
    seg_len2 = vx * vx + vy * vy
    if seg_len2 < 1e-9:
        d = math.hypot(px - ax, py - ay)
        return ax, ay, 0.0, d, 0.0
    t = ((px - ax) * vx + (py - ay) * vy) / seg_len2
    if t < 0.0:
        t = 0.0
    elif t > 1.0:
        t = 1.0
    qx = ax + t * vx
    qy = ay + t * vy
    return qx, qy, t, math.hypot(px - qx, py - qy), math.sqrt(seg_len2)


# ==============================================================================
# Pure-Python MVT Protobuf Decoder (for OpenFreeMap z=14 fallback)
# ==============================================================================

def _read_varint(buf: bytes, pos: int) -> tuple[int, int]:
    val = 0
    shift = 0
    n = len(buf)
    while pos < n:
        b = buf[pos]
        pos += 1
        val |= (b & 0x7F) << shift
        if not (b & 0x80):
            return val, pos
        shift += 7
    raise ValueError("Truncated varint")


def _zigzag(n: int) -> int:
    return (n >> 1) ^ (-(n & 1))


def _decode_mvt_value(buf: bytes) -> Any:
    pos = 0
    n = len(buf)
    while pos < n:
        tag, pos = _read_varint(buf, pos)
        field = tag >> 3
        wt = tag & 7
        if wt == 2:  # bytes/string
            length, pos = _read_varint(buf, pos)
            val = buf[pos:pos + length]
            pos += length
            if field == 1:
                return val.decode("utf-8", "replace")
        elif wt == 5:  # float32
            val = struct.unpack_from("<f", buf, pos)[0]
            pos += 4
            if field == 2:
                return val
        elif wt == 1:  # double64
            val = struct.unpack_from("<d", buf, pos)[0]
            pos += 8
            if field == 3:
                return val
        elif wt == 0:  # varint
            val, pos = _read_varint(buf, pos)
            if field in (4, 5):
                return val
            if field == 6:
                return _zigzag(val)
            if field == 7:
                return bool(val)
        else:
            break
    return None


def _decode_mvt_linestrings(geom_ints: list[int]) -> list[list[tuple[int, int]]]:
    lines: list[list[tuple[int, int]]] = []
    cur: list[tuple[int, int]] = []
    cx = 0
    cy = 0
    i = 0
    n = len(geom_ints)
    while i < n:
        cmd_int = geom_ints[i]
        i += 1
        cmd = cmd_int & 7
        count = cmd_int >> 3
        if cmd == 1:  # MoveTo
            if len(cur) >= 2:
                lines.append(cur)
            cur = []
            for _ in range(count):
                if i + 1 >= n:
                    break
                cx += _zigzag(geom_ints[i])
                cy += _zigzag(geom_ints[i + 1])
                i += 2
                cur.append((cx, cy))
        elif cmd == 2:  # LineTo
            for _ in range(count):
                if i + 1 >= n:
                    break
                cx += _zigzag(geom_ints[i])
                cy += _zigzag(geom_ints[i + 1])
                i += 2
                cur.append((cx, cy))
        elif cmd == 7:  # ClosePath
            if cur:
                cur.append(cur[0])
                lines.append(cur)
                cur = []
        else:
            break
    if len(cur) >= 2:
        lines.append(cur)
    return lines


def _decode_mvt_layer(buf: bytes, target_layer: str) -> tuple[int, list[tuple[dict[str, Any], list[list[tuple[int, int]]]]]] | None:
    pos = 0
    n = len(buf)
    name = ""
    extent = 4096
    keys: list[str] = []
    values: list[Any] = []
    raw_features: list[bytes] = []

    while pos < n:
        tag, pos = _read_varint(buf, pos)
        field = tag >> 3
        wt = tag & 7
        if field == 1 and wt == 2:
            length, pos = _read_varint(buf, pos)
            name = buf[pos:pos + length].decode("utf-8", "replace")
            pos += length
            if name != target_layer:
                return None
        elif field == 2 and wt == 2:
            length, pos = _read_varint(buf, pos)
            raw_features.append(buf[pos:pos + length])
            pos += length
        elif field == 3 and wt == 2:
            length, pos = _read_varint(buf, pos)
            keys.append(buf[pos:pos + length].decode("utf-8", "replace"))
            pos += length
        elif field == 4 and wt == 2:
            length, pos = _read_varint(buf, pos)
            values.append(_decode_mvt_value(buf[pos:pos + length]))
            pos += length
        elif field == 5 and wt == 0:
            extent, pos = _read_varint(buf, pos)
        elif wt == 0:
            _, pos = _read_varint(buf, pos)
        elif wt == 2:
            length, pos = _read_varint(buf, pos)
            pos += length
        elif wt == 5:
            pos += 4
        elif wt == 1:
            pos += 8
        else:
            break

    if name != target_layer:
        return None

    features: list[tuple[dict[str, Any], list[list[tuple[int, int]]]]] = []
    for fbuf in raw_features:
        fpos = 0
        fn = len(fbuf)
        geom_type = 0
        tags: list[int] = []
        geom_ints: list[int] = []
        while fpos < fn:
            tag, fpos = _read_varint(fbuf, fpos)
            field = tag >> 3
            wt = tag & 7
            if field == 2 and wt == 2:
                length, fpos = _read_varint(fbuf, fpos)
                end = fpos + length
                while fpos < end:
                    tv, fpos = _read_varint(fbuf, fpos)
                    tags.append(tv)
            elif field == 2 and wt == 0:
                tv, fpos = _read_varint(fbuf, fpos)
                tags.append(tv)
            elif field == 3 and wt == 0:
                geom_type, fpos = _read_varint(fbuf, fpos)
            elif field == 4 and wt == 2:
                length, fpos = _read_varint(fbuf, fpos)
                end = fpos + length
                while fpos < end:
                    gv, fpos = _read_varint(fbuf, fpos)
                    geom_ints.append(gv)
            elif field == 4 and wt == 0:
                gv, fpos = _read_varint(fbuf, fpos)
                geom_ints.append(gv)
            elif wt == 0:
                _, fpos = _read_varint(fbuf, fpos)
            elif wt == 2:
                length, fpos = _read_varint(fbuf, fpos)
                fpos += length
            elif wt == 5:
                fpos += 4
            elif wt == 1:
                fpos += 8
            else:
                break

        if geom_type != 2:  # LINESTRING only
            continue
        props: dict[str, Any] = {}
        for i in range(0, len(tags) - 1, 2):
            ki, vi = tags[i], tags[i + 1]
            if ki < len(keys) and vi < len(values):
                props[keys[ki]] = values[vi]
        lines = _decode_mvt_linestrings(geom_ints)
        if lines:
            features.append((props, lines))

    return extent, features


def decode_mvt_transportation(raw_pbf: bytes) -> tuple[int, list[tuple[dict[str, Any], list[list[tuple[int, int]]]]]]:
    if raw_pbf[:2] == b"\x1f\x8b":
        raw_pbf = gzip.decompress(raw_pbf)
    pos = 0
    n = len(raw_pbf)
    while pos < n:
        tag, pos = _read_varint(raw_pbf, pos)
        field = tag >> 3
        wt = tag & 7
        if field == 3 and wt == 2:
            length, pos = _read_varint(raw_pbf, pos)
            lbuf = raw_pbf[pos:pos + length]
            pos += length
            res = _decode_mvt_layer(lbuf, "transportation")
            if res is not None:
                return res
        elif wt == 0:
            _, pos = _read_varint(raw_pbf, pos)
        elif wt == 2:
            length, pos = _read_varint(raw_pbf, pos)
            pos += length
        elif wt == 5:
            pos += 4
        elif wt == 1:
            pos += 8
        else:
            break
    return 4096, []


def _tile_xy_from_latlon(lat: float, lon: float, z: int) -> tuple[int, int]:
    n = 1 << z
    tx = int((lon + 180.0) / 360.0 * n)
    lat_r = math.radians(lat)
    ty = int((1.0 - math.asinh(math.tan(lat_r)) / math.pi) / 2.0 * n)
    return tx, ty


def _tile_px_to_latlon(tx: int, ty: int, z: int, px: float, py: float, extent: int) -> tuple[float, float]:
    n = 1 << z
    lon = (tx + px / extent) / n * 360.0 - 180.0
    lat_rad = math.atan(math.sinh(math.pi * (1.0 - 2.0 * (ty + py / extent) / n)))
    return math.degrees(lat_rad), lon


# ==============================================================================
# Stage 1A: Road Graph Acquisition & Topological Assembly
# ==============================================================================

def _fetch_overpass_polylines() -> list[dict[str, Any]] | None:
    query = (
        f'[out:json][timeout:18];'
        f'way({BBOX_SOUTH},{BBOX_WEST},{BBOX_NORTH},{BBOX_EAST})'
        f'[highway~"^(motorway|trunk|primary|secondary|tertiary|residential|unclassified|service|living_street)(_link)?$"];'
        f'out body;>;out skel qt;'
    )
    data = urllib.parse.urlencode({"data": query}).encode("utf-8")
    req = urllib.request.Request(
        "https://overpass-api.de/api/interpreter",
        data=data,
        headers={"User-Agent": "IspartaBusMap/1.0"},
    )
    try:
        with urllib.request.urlopen(req, timeout=14) as resp:
            obj = json.loads(resp.read().decode("utf-8"))
        nodes: dict[int, tuple[float, float]] = {}
        ways = []
        for el in obj.get("elements", []):
            if el.get("type") == "node":
                nodes[el["id"]] = (el["lat"], el["lon"])
            elif el.get("type") == "way":
                ways.append(el)
        if not ways:
            return None

        polylines: list[dict[str, Any]] = []
        for w in ways:
            tags = w.get("tags", {})
            hw = tags.get("highway", "unclassified")
            oneway_raw = str(tags.get("oneway", "")).lower()
            roundabout = tags.get("junction") == "roundabout"
            if roundabout or oneway_raw in ("yes", "1", "true"):
                oneway = 1
            elif oneway_raw == "-1":
                oneway = -1
            else:
                oneway = 0

            maxspeed_mps = SPEED_LIMIT_BY_CLASS.get(hw, 11.1)
            ms_tag = str(tags.get("maxspeed", "")).strip()
            if ms_tag.isdigit():
                maxspeed_mps = min(V_GLOBAL_MAX, float(ms_tag) / 3.6)

            pts = []
            for nid in w.get("nodes", []):
                if nid in nodes:
                    lat, lon = nodes[nid]
                    pts.append(latlon_to_xy(lat, lon))
            if len(pts) >= 2:
                polylines.append({
                    "xy": pts,
                    "highway": hw,
                    "oneway": oneway,
                    "roundabout": roundabout,
                    "maxspeed_mps": maxspeed_mps,
                })
        print(f"[Graph] Overpass API returned {len(polylines)} road polylines.")
        return polylines
    except Exception as exc:
        print(f"[Graph] Overpass unavailable ({exc}); switching to OpenFreeMap z=14 MVT fallback...")
        return None


def _fetch_openfreemap_polylines() -> list[dict[str, Any]]:
    tile_url_tmpl = "https://tiles.openfreemap.org/planet/20261227_080001_pt/{z}/{x}/{y}.pbf"
    for attempt in range(3):
        try:
            tj_req = urllib.request.Request("https://tiles.openfreemap.org/planet", headers={"User-Agent": "IspartaBusMap/1.0"})
            with urllib.request.urlopen(tj_req, timeout=10) as resp:
                tj = json.loads(resp.read().decode("utf-8"))
            if tj.get("tiles"):
                tile_url_tmpl = tj["tiles"][0]
                break
        except Exception as exc:
            print(f"[Graph] OpenFreeMap TileJSON attempt {attempt + 1} failed ({exc}); retrying...")
            time.sleep(1.0 * (attempt + 1))

    z = 14
    tx_min, ty_min = _tile_xy_from_latlon(BBOX_NORTH, BBOX_WEST, z)
    tx_max, ty_max = _tile_xy_from_latlon(BBOX_SOUTH, BBOX_EAST, z)
    coords = [(tx, ty) for tx in range(tx_min, tx_max + 1) for ty in range(ty_min, ty_max + 1)]
    print(f"[Graph] Fetching {len(coords)} OpenFreeMap z={z} MVT tiles ({tx_min}..{tx_max}, {ty_min}..{ty_max})...")

    def fetch_one(tx_ty: tuple[int, int]) -> list[dict[str, Any]]:
        tx, ty = tx_ty
        url = tile_url_tmpl.replace("{z}", str(z)).replace("{x}", str(tx)).replace("{y}", str(ty))
        raw = None
        for attempt in range(3):
            try:
                req = urllib.request.Request(url, headers={"User-Agent": "IspartaBusMap/1.0"})
                with urllib.request.urlopen(req, timeout=12) as resp:
                    raw = resp.read()
                break
            except Exception:
                if attempt == 2:
                    return []
                time.sleep(0.5 * (attempt + 1))
        if not raw:
            return []
        extent, features = decode_mvt_transportation(raw)
        out: list[dict[str, Any]] = []
        for props, lines in features:
            cls = str(props.get("class", "")).lower()
            subcls = str(props.get("subclass", "")).lower()
            if not cls or cls in EXCLUDED_MVT_CLASSES or subcls in EXCLUDED_MVT_CLASSES:
                continue
            if cls not in SPEED_LIMIT_BY_CLASS:
                if cls == "primary_link" or props.get("ramp"):
                    hw = f"{cls}_link" if f"{cls}_link" in SPEED_LIMIT_BY_CLASS else "secondary_link"
                else:
                    continue
            else:
                hw = f"{cls}_link" if props.get("ramp") and f"{cls}_link" in SPEED_LIMIT_BY_CLASS else cls

            oneway_val = props.get("oneway", 0)
            try:
                oneway = int(oneway_val)
            except Exception:
                oneway = 1 if str(oneway_val).lower() in ("yes", "true") else 0
            if oneway not in (-1, 0, 1):
                oneway = 0
            roundabout = bool(props.get("roundabout") or subcls == "roundabout")
            if roundabout and oneway == 0:
                oneway = 1

            maxspeed_mps = SPEED_LIMIT_BY_CLASS.get(hw, 11.1)
            for line in lines:
                pts_xy: list[tuple[float, float]] = []
                in_bbox = False
                for px, py in line:
                    # Clip slight MVT buffer outside tile boundary to avoid duplicate overlaps
                    cpx = max(0.0, min(float(extent), float(px)))
                    cpy = max(0.0, min(float(extent), float(py)))
                    lat, lon = _tile_px_to_latlon(tx, ty, z, cpx, cpy, extent)
                    if BBOX_SOUTH - 0.002 <= lat <= BBOX_NORTH + 0.002 and BBOX_WEST - 0.002 <= lon <= BBOX_EAST + 0.002:
                        in_bbox = True
                    xy = latlon_to_xy(lat, lon)
                    if not pts_xy or math.hypot(xy[0] - pts_xy[-1][0], xy[1] - pts_xy[-1][1]) >= 0.4:
                        pts_xy.append(xy)
                if in_bbox and len(pts_xy) >= 2:
                    # Heuristic roundabout detection for short closed loops
                    is_rb = roundabout
                    if not is_rb and len(pts_xy) >= 5 and math.hypot(pts_xy[0][0] - pts_xy[-1][0], pts_xy[0][1] - pts_xy[-1][1]) < 4.0:
                        total_len = sum(math.hypot(pts_xy[i + 1][0] - pts_xy[i][0], pts_xy[i + 1][1] - pts_xy[i][1]) for i in range(len(pts_xy) - 1))
                        if 25.0 <= total_len <= 280.0:
                            is_rb = True
                            oneway = 1
                    out.append({
                        "xy": pts_xy,
                        "highway": hw,
                        "oneway": oneway,
                        "roundabout": is_rb,
                        "maxspeed_mps": maxspeed_mps,
                    })
        return out

    polylines: list[dict[str, Any]] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as ex:
        for res in ex.map(fetch_one, coords):
            polylines.extend(res)
    print(f"[Graph] OpenFreeMap MVT decoded {len(polylines)} drivable road polylines.")
    return polylines


class _UnionFind:
    def __init__(self, n: int) -> None:
        self.parent = list(range(n))

    def find(self, x: int) -> int:
        p = self.parent
        while p[x] != x:
            p[x] = p[p[x]]
            x = p[x]
        return x

    def union(self, a: int, b: int) -> None:
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            if ra < rb:
                self.parent[rb] = ra
            else:
                self.parent[ra] = rb


def _build_topological_graph(polylines: list[dict[str, Any]], static_cache_path: Path) -> dict[str, Any]:
    """Snap vertices within 1.5 m, split at intersections, build directed graph & project stops."""
    all_pts: list[tuple[float, float]] = []
    poly_pt_indices: list[list[int]] = []
    for pl in polylines:
        idxs = []
        for x, y in pl["xy"]:
            idxs.append(len(all_pts))
            all_pts.append((x, y))
        poly_pt_indices.append(idxs)

    pts_arr = np.asarray(all_pts, dtype=np.float64)
    tree = cKDTree(pts_arr)
    uf = _UnionFind(len(all_pts))

    # Snap shared intersections and MVT tile-boundary endpoints within 1.8 m
    for a, b in tree.query_pairs(r=1.8):
        uf.union(a, b)

    root_to_nid: dict[int, int] = {}
    node_xy_sum: list[list[float]] = []
    node_cnt: list[int] = []
    pt_to_nid = [0] * len(all_pts)

    for i, (x, y) in enumerate(all_pts):
        r = uf.find(i)
        nid = root_to_nid.get(r)
        if nid is None:
            nid = len(node_xy_sum)
            root_to_nid[r] = nid
            node_xy_sum.append([x, y])
            node_cnt.append(1)
        else:
            node_xy_sum[nid][0] += x
            node_xy_sum[nid][1] += y
            node_cnt[nid] += 1
        pt_to_nid[i] = nid

    raw_node_xy = [(s[0] / c, s[1] / c) for s, c in zip(node_xy_sum, node_cnt)]

    # Compute undirected adjacency degree to locate topological split nodes
    undir_neighbors: list[set[int]] = [set() for _ in range(len(raw_node_xy))]
    poly_nids: list[list[int]] = []
    endpoints: set[int] = set()
    for idxs in poly_pt_indices:
        nids: list[int] = []
        for pi in idxs:
            nid = pt_to_nid[pi]
            if not nids or nids[-1] != nid:
                nids.append(nid)
        if len(nids) < 2:
            poly_nids.append([])
            continue
        endpoints.add(nids[0])
        endpoints.add(nids[-1])
        for k in range(len(nids) - 1):
            a, b = nids[k], nids[k + 1]
            if a != b:
                undir_neighbors[a].add(b)
                undir_neighbors[b].add(a)
        poly_nids.append(nids)

    # Split polylines at endpoints or degree != 2 vertices (intersections / dead ends)
    split_nodes = {nid for nid in range(len(raw_node_xy)) if nid in endpoints or len(undir_neighbors[nid]) >= 3}

    seen_undir: set[tuple[int, int, int, int]] = set()
    compact_nid_map: dict[int, int] = {}
    nodes_out: list[dict[str, Any]] = []

    def get_compact_nid(raw_nid: int) -> int:
        cn = compact_nid_map.get(raw_nid)
        if cn is None:
            cn = len(nodes_out)
            compact_nid_map[raw_nid] = cn
            x, y = raw_node_xy[raw_nid]
            nodes_out.append({"x": round(x, 2), "y": round(y, 2), "type": "pass"})
        return cn

    edges_out: list[dict[str, Any]] = []
    deg_counter: collections.Counter[int] = collections.Counter()

    def add_directed_edge(u_raw: int, v_raw: int, xy_seq: list[tuple[float, float]], hw: str, ow: int, rb: bool, ms: float) -> None:
        length_m = sum(math.hypot(xy_seq[i + 1][0] - xy_seq[i][0], xy_seq[i + 1][1] - xy_seq[i][1]) for i in range(len(xy_seq) - 1))
        if length_m < 1.5:
            return
        u = get_compact_nid(u_raw)
        v = get_compact_nid(v_raw)
        # Deduplicate near-identical overlapping tile-clipped edges
        mx, my = xy_seq[len(xy_seq) // 2]
        sig = (min(u, v), max(u, v), int(round(mx / 2.0)), int(round(my / 2.0)))
        if sig in seen_undir:
            return
        seen_undir.add(sig)
        deg_counter[u] += 1
        deg_counter[v] += 1

        xy_round = [[round(p[0], 2), round(p[1], 2)] for p in xy_seq]
        if ow == -1:
            edges_out.append({
                "id": len(edges_out), "u": v, "v": u, "xy": list(reversed(xy_round)),
                "length_m": round(length_m, 2), "highway": hw, "oneway": 1,
                "roundabout": rb, "maxspeed_mps": round(ms, 2),
            })
        elif ow == 1 or rb:
            edges_out.append({
                "id": len(edges_out), "u": u, "v": v, "xy": xy_round,
                "length_m": round(length_m, 2), "highway": hw, "oneway": 1,
                "roundabout": rb, "maxspeed_mps": round(ms, 2),
            })
        else:
            edges_out.append({
                "id": len(edges_out), "u": u, "v": v, "xy": xy_round,
                "length_m": round(length_m, 2), "highway": hw, "oneway": 0,
                "roundabout": False, "maxspeed_mps": round(ms, 2),
            })
            edges_out.append({
                "id": len(edges_out), "u": v, "v": u, "xy": list(reversed(xy_round)),
                "length_m": round(length_m, 2), "highway": hw, "oneway": 0,
                "roundabout": False, "maxspeed_mps": round(ms, 2),
            })

    for pl, nids in zip(polylines, poly_nids):
        if len(nids) < 2:
            continue
        start_i = 0
        for i in range(1, len(nids)):
            if i == len(nids) - 1 or nids[i] in split_nodes:
                seg_nids = nids[start_i:i + 1]
                xy_seq = [raw_node_xy[nid] for nid in seg_nids]
                add_directed_edge(
                    seg_nids[0], seg_nids[-1], xy_seq,
                    pl["highway"], pl["oneway"], pl["roundabout"], pl["maxspeed_mps"],
                )
                start_i = i

    # Assign topological node types
    dead_ends = 0
    junctions = 0
    for nid, nobj in enumerate(nodes_out):
        d = deg_counter[nid]
        if d <= 1:
            nobj["type"] = "dead_end"
            dead_ends += 1
        elif d >= 3:
            nobj["type"] = "junction"
            junctions += 1
        else:
            nobj["type"] = "pass"

    # Project static_cache.json stops onto nearest directed edge within 45 m
    edge_stops: dict[str, list[list[Any]]] = {}
    unique_stops: dict[str, tuple[float, float, str, str]] = {}
    if static_cache_path.exists():
        sc = json.loads(static_cache_path.read_text(encoding="utf-8"))
        for rinfo in sc.get("routes", {}).values():
            for st in rinfo.get("stops", []):
                sc_code = str(st.get("stop_code") or st.get("id") or "")
                lat = st.get("lat")
                lon = st.get("lng")
                if sc_code and lat is not None and lon is not None:
                    unique_stops[sc_code] = (float(lat), float(lon), sc_code, str(st.get("name", "")))

    if unique_stops and edges_out:
        sample_pts = []
        sample_meta = []
        for e in edges_out:
            xy = e["xy"]
            cum = 0.0
            for i in range(len(xy) - 1):
                ax, ay = xy[i]
                bx, by = xy[i + 1]
                sl = math.hypot(bx - ax, by - ay)
                nstep = max(1, int(math.ceil(sl / 20.0)))
                for k in range(nstep + 1):
                    frac = k / nstep
                    sample_pts.append((ax + frac * (bx - ax), ay + frac * (by - ay)))
                    sample_meta.append((e["id"], i, cum))
                cum += sl
        stree = cKDTree(np.asarray(sample_pts, dtype=np.float64))
        for lat, lon, code, name in unique_stops.values():
            sx, sy = latlon_to_xy(lat, lon)
            dists, idxs = stree.query((sx, sy), k=min(12, len(sample_pts)), distance_upper_bound=CANDIDATE_RADIUS_M)
            if np.isscalar(dists):
                dists, idxs = [float(dists)], [int(idxs)]
            best_d = 1e9
            best_eid = -1
            best_off = 0.0
            checked: set[int] = set()
            for d, idx in zip(dists, idxs):
                if not math.isfinite(d) or idx >= len(sample_meta):
                    continue
                eid = sample_meta[idx][0]
                if eid in checked:
                    continue
                checked.add(eid)
                off, dp, _ = _project_onto_edge(sx, sy, edges_out[eid])
                if dp < best_d:
                    best_d = dp
                    best_eid = eid
                    best_off = off
            if best_eid >= 0 and best_d <= CANDIDATE_RADIUS_M:
                edge_stops.setdefault(str(best_eid), []).append([round(best_off, 1), code, name])
        for lst in edge_stops.values():
            lst.sort(key=lambda item: item[0])

    print(
        f"[Graph] Built topology: {len(nodes_out)} nodes "
        f"(dead_end={dead_ends}, junction={junctions}), "
        f"{len(edges_out)} directed edges, "
        f"{sum(len(v) for v in edge_stops.values())} projected stops."
    )
    return {
        "origin": {"lat": LAT0, "lon": LON0},
        "bbox": {"south": BBOX_SOUTH, "west": BBOX_WEST, "north": BBOX_NORTH, "east": BBOX_EAST},
        "nodes": nodes_out,
        "edges": edges_out,
        "edge_stops": edge_stops,
    }


def load_or_build_graph(
    graph_path: Path,
    static_cache_path: Path,
    refresh: bool = False,
    skip_overpass: bool = False,
) -> dict[str, Any]:
    if graph_path.exists() and not refresh:
        g = json.loads(graph_path.read_text(encoding="utf-8"))
        print(f"[Graph] Loaded cached {graph_path.name}: {len(g['nodes'])} nodes, {len(g['edges'])} directed edges.")
        return g

    polylines = None if skip_overpass else _fetch_overpass_polylines()
    source = "overpass"
    if not polylines:
        polylines = _fetch_openfreemap_polylines()
        source = "openfreemap_mvt_z14"
    if not polylines:
        raise RuntimeError("Failed to acquire Isparta road graph from both Overpass and OpenFreeMap.")

    graph = _build_topological_graph(polylines, static_cache_path)
    graph["source"] = source
    graph_path.parent.mkdir(parents=True, exist_ok=True)
    graph_path.write_text(json.dumps(graph, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    print(f"[Graph] Saved {graph_path} ({graph_path.stat().st_size / (1024*1024):.2f} MB)")
    return graph


# ==============================================================================
# Road Graph Helper Structure & Stage 1B: HMM / Viterbi Map-Matching
# ==============================================================================

def _project_onto_edge(px: float, py: float, edge: dict[str, Any]) -> tuple[float, float, float]:
    """Return (offset_m, d_perp_m, seg_bearing_rad)."""
    xy = edge["xy"]
    best_d = 1e12
    best_off = 0.0
    best_brg = 0.0
    cum = 0.0
    for i in range(len(xy) - 1):
        ax, ay = xy[i]
        bx, by = xy[i + 1]
        _, _, t, d, sl = point_to_segment_proj(px, py, ax, ay, bx, by)
        if d < best_d:
            best_d = d
            best_off = cum + t * sl
            best_brg = bearing_rad(bx - ax, by - ay)
        cum += sl
    return best_off, best_d, best_brg


def _sample_edge_at_offset(edge: dict[str, Any], offset_m: float) -> tuple[float, float]:
    xy = edge["xy"]
    if offset_m <= 0.0:
        return xy[0][0], xy[0][1]
    cum = 0.0
    for i in range(len(xy) - 1):
        ax, ay = xy[i]
        bx, by = xy[i + 1]
        sl = math.hypot(bx - ax, by - ay)
        if cum + sl >= offset_m and sl > 1e-9:
            f = (offset_m - cum) / sl
            return ax + f * (bx - ax), ay + f * (by - ay)
        cum += sl
    return xy[-1][0], xy[-1][1]


class RoadGraphIndex:
    def __init__(self, graph: dict[str, Any]) -> None:
        self.nodes = graph["nodes"]
        self.edges = graph["edges"]
        self.edge_stops: dict[int, list[tuple[float, str, str]]] = {
            int(k): [(float(a), str(b), str(c)) for a, b, c in v]
            for k, v in graph.get("edge_stops", {}).items()
        }
        self.adj: list[list[tuple[int, int, float]]] = [[] for _ in range(len(self.nodes))]
        for e in self.edges:
            self.adj[e["u"]].append((e["v"], e["id"], e["length_m"]))

        # Spatial index of sub-segments sampled every ~20 m
        pts = []
        eids = []
        for e in self.edges:
            xy = e["xy"]
            for i in range(len(xy) - 1):
                ax, ay = xy[i]
                bx, by = xy[i + 1]
                sl = math.hypot(bx - ax, by - ay)
                nstep = max(1, int(math.ceil(sl / 20.0)))
                for k in range(nstep):
                    f = k / nstep
                    pts.append((ax + f * (bx - ax), ay + f * (by - ay)))
                    eids.append(e["id"])
            pts.append((xy[-1][0], xy[-1][1]))
            eids.append(e["id"])
        self.sample_eids = np.asarray(eids, dtype=np.int32)
        self.kdtree = cKDTree(np.asarray(pts, dtype=np.float64))
        # Bounded shortest-path LRU cache: (u, v) -> (dist_m, edge_id_tuple) | None
        self._sp_cache: collections.OrderedDict[tuple[int, int], tuple[float, tuple[int, ...]] | None] = collections.OrderedDict()
        self._sp_cache_max = 120_000

    def query_candidates(self, x: float, y: float, radius: float = CANDIDATE_RADIUS_M, top_k: int = CANDIDATE_TOP_K) -> list[tuple[int, float, float, float]]:
        """Return up to top_k closest distinct directed edges: (edge_id, offset_m, d_perp, bearing_rad)."""
        idxs = self.kdtree.query_ball_point((x, y), r=radius)
        if not idxs:
            return []
        unique_eids = set(int(self.sample_eids[i]) for i in idxs)
        cands = []
        for eid in unique_eids:
            off, dp, brg = _project_onto_edge(x, y, self.edges[eid])
            if dp <= radius:
                cands.append((eid, off, dp, brg))
        cands.sort(key=lambda c: c[2])
        return cands[:top_k]

    def shortest_path(self, u: int, v: int, max_dist: float) -> tuple[float, tuple[int, ...]] | None:
        if u == v:
            return 0.0, ()
        key = (u, v)
        if key in self._sp_cache:
            val = self._sp_cache[key]
            self._sp_cache.move_to_end(key)
            if val is None or val[0] <= max_dist:
                return val
            return None

        tx = self.nodes[v]["x"]
        ty = self.nodes[v]["y"]
        pq: list[tuple[float, float, int]] = [(math.hypot(self.nodes[u]["x"] - tx, self.nodes[u]["y"] - ty), 0.0, u)]
        best: dict[int, float] = {u: 0.0}
        prev: dict[int, tuple[int, int]] = {}
        pops = 0
        found = False
        while pq and pops < 900:
            _, g, cur = heapq.heappop(pq)
            if cur == v:
                found = True
                break
            if g > best.get(cur, 1e12):
                continue
            pops += 1
            for nxt, eid, elen in self.adj[cur]:
                ng = g + elen
                if ng > max_dist:
                    continue
                if ng < best.get(nxt, 1e12):
                    best[nxt] = ng
                    prev[nxt] = (cur, eid)
                    h = math.hypot(self.nodes[nxt]["x"] - tx, self.nodes[nxt]["y"] - ty)
                    if ng + h <= max_dist * 1.15:
                        heapq.heappush(pq, (ng + h, ng, nxt))

        if found:
            path_eids: list[int] = []
            c = v
            while c != u:
                pc, eid = prev[c]
                path_eids.append(eid)
                c = pc
            path_eids.reverse()
            res: tuple[float, tuple[int, ...]] | None = (best[v], tuple(path_eids))
        else:
            res = None

        self._sp_cache[key] = res
        if len(self._sp_cache) > self._sp_cache_max:
            self._sp_cache.popitem(last=False)
        return res


def viterbi_match_episode(
    rg: RoadGraphIndex,
    obs: list[tuple[float, float, float]],  # (t_sec, x, y)
) -> tuple[list[tuple[int, float, float, float] | None], int]:
    """
    Match a contiguous GPS episode using HMM / Viterbi.
    Returns (chosen_list, matched_count).
      chosen[k] = (edge_id, offset_m, d_perp, bearing) or None for off-graph fallback.
    """
    n = len(obs)
    if n == 0:
        return [], 0

    cands_all: list[list[tuple[int, float, float, float]]] = []
    for _, x, y in obs:
        cands_all.append(rg.query_candidates(x, y))

    # Precompute observation step bearings for direction alignment
    step_brg: list[float | None] = [None] * n
    for k in range(n):
        if k + 1 < n and math.hypot(obs[k + 1][1] - obs[k][1], obs[k + 1][2] - obs[k][2]) >= DRIFT_DIST_M:
            step_brg[k] = bearing_rad(obs[k + 1][1] - obs[k][1], obs[k + 1][2] - obs[k][2])
        elif k > 0 and math.hypot(obs[k][1] - obs[k - 1][1], obs[k][2] - obs[k - 1][2]) >= DRIFT_DIST_M:
            step_brg[k] = bearing_rad(obs[k][1] - obs[k - 1][1], obs[k][2] - obs[k - 1][2])

    dp: list[list[float]] = []
    bp: list[list[int]] = []

    def emission_score(c: tuple[int, float, float, float], k: int) -> float:
        _, _, d_perp, e_brg = c
        sc = -0.5 * (d_perp / SIGMA_Z) ** 2
        sb = step_brg[k]
        if sb is not None:
            cs = angle_diff_cos(e_brg, sb)
            sc += 1.4 * cs
            if cs < -0.4:
                sc -= 3.5  # strong wrong-way penalty
        return sc

    # Initialize
    last_matched_k = -1
    chosen: list[tuple[int, float, float, float] | None] = [None] * n
    matched_indices: list[int] = []

    for k in range(n):
        cands = cands_all[k]
        if not cands:
            dp.append([])
            bp.append([])
            continue
        em = [emission_score(c, k) for c in cands]
        if last_matched_k < 0 or (obs[k][0] - obs[last_matched_k][0]) > MAX_GAP_SEC:
            dp.append(em)
            bp.append([-1] * len(cands))
        else:
            pk = last_matched_k
            prev_cands = cands_all[pk]
            prev_dp = dp[pk]
            d_euclid = math.hypot(obs[k][1] - obs[pk][1], obs[k][2] - obs[pk][2])
            max_sp = max(150.0, 2.8 * d_euclid + 150.0)
            cur_dp = [-1e12] * len(cands)
            cur_bp = [-1] * len(cands)
            for j, cj in enumerate(cands):
                ej_id, sj, _, _ = cj
                ej = rg.edges[ej_id]
                best_val = -1e12
                best_i = -1
                for i, ci in enumerate(prev_cands):
                    ei_id, si, _, _ = ci
                    ei = rg.edges[ei_id]
                    if ei_id == ej_id:
                        if sj >= si - 12.0:
                            d_route = max(0.0, sj - si)
                            pen = -abs(d_route - d_euclid) / 25.0
                        else:
                            # Backward on same edge -> likely GPS jitter or illegal U-turn
                            d_back = si - sj
                            pen = -d_back / 8.0 - 4.0
                    else:
                        sp = rg.shortest_path(ei["v"], ej["u"], max_sp)
                        if sp is None:
                            # Soft disconnect penalty so graph breaks don't collapse whole track
                            pen = -14.0 - d_euclid / 40.0
                        else:
                            d_route = (ei["length_m"] - si) + sp[0] + sj
                            pen = -abs(d_route - d_euclid) / 25.0
                            # Penalize dead-end reversal
                            if rg.nodes[ei["v"]]["type"] == "dead_end" and ej["v"] == ei["u"]:
                                pen -= 5.0
                    val = prev_dp[i] + pen + em[j]
                    if val > best_val:
                        best_val = val
                        best_i = i
                cur_dp[j] = best_val
                cur_bp[j] = best_i
            dp.append(cur_dp)
            bp.append(cur_bp)
        last_matched_k = k
        matched_indices.append(k)

    if not matched_indices:
        return chosen, 0

    # Backtrack matched indices
    idx_pos = len(matched_indices) - 1
    k = matched_indices[idx_pos]
    best_j = int(np.argmax(dp[k]))
    while idx_pos >= 0:
        k = matched_indices[idx_pos]
        if best_j < 0 or best_j >= len(cands_all[k]):
            best_j = int(np.argmax(dp[k]))
        chosen[k] = cands_all[k][best_j]
        best_j = bp[k][best_j]
        idx_pos -= 1

    return chosen, len(matched_indices)


# ==============================================================================
# Stage 2: Curvature & City-Bus Kinematics + Stage 3: Time-Locked Replay
# ==============================================================================

def _build_1d_axis_for_pair(
    rg: RoadGraphIndex,
    c0: tuple[int, float, float, float],
    c1: tuple[int, float, float, float],
    x0: float, y0: float, x1: float, y1: float,
) -> tuple[list[tuple[float, float]], list[float], list[tuple[float, str]]]:
    """
    Construct continuous road polyline between two matched states c0 -> c1.
    Returns (xy_pts, speed_limits_per_seg, events[(s_offset, 'stop'|'junction')]).
    """
    e0_id, s0, _, _ = c0
    e1_id, s1, _, _ = c1
    e0 = rg.edges[e0_id]
    e1 = rg.edges[e1_id]
    d_euclid = math.hypot(x1 - x0, y1 - y0)

    def slice_edge_xy(edge: dict[str, Any], a_off: float, b_off: float) -> list[tuple[float, float]]:
        if b_off < a_off:
            a_off, b_off = b_off, a_off
        pts = [_sample_edge_at_offset(edge, a_off)]
        xy = edge["xy"]
        cum = 0.0
        for i in range(len(xy) - 1):
            ax, ay = xy[i]
            bx, by = xy[i + 1]
            sl = math.hypot(bx - ax, by - ay)
            cum += sl
            if a_off + 0.5 < cum < b_off - 0.5:
                pts.append((bx, by))
        pts.append(_sample_edge_at_offset(edge, b_off))
        return pts

    edge_chain: list[tuple[int, float, float]] = []
    if e0_id == e1_id:
        if s1 >= s0:
            edge_chain.append((e0_id, s0, s1))
        else:
            edge_chain.append((e0_id, s1, s0))
            pts = list(reversed(slice_edge_xy(e0, s1, s0)))
            return pts, [e0["maxspeed_mps"]] * (len(pts) - 1), []
    else:
        max_sp = max(150.0, 2.8 * d_euclid + 150.0)
        sp = rg.shortest_path(e0["v"], e1["u"], max_sp)
        if sp is None:
            # Disconnected graph segment: snap straight between matched road points
            p0 = _sample_edge_at_offset(e0, s0)
            p1 = _sample_edge_at_offset(e1, s1)
            return [p0, p1], [min(e0["maxspeed_mps"], e1["maxspeed_mps"])], []
        edge_chain.append((e0_id, s0, e0["length_m"]))
        for mid_eid in sp[1]:
            edge_chain.append((mid_eid, 0.0, rg.edges[mid_eid]["length_m"]))
        edge_chain.append((e1_id, 0.0, s1))

    full_pts: list[tuple[float, float]] = []
    seg_limits: list[float] = []
    events: list[tuple[float, str]] = []
    cum_s = 0.0

    for idx, (eid, a_off, b_off) in enumerate(edge_chain):
        e = rg.edges[eid]
        if b_off - a_off < 0.2:
            continue
        sub = slice_edge_xy(e, a_off, b_off)
        # Collect projected stops on this edge slice
        for st_off, _, _ in rg.edge_stops.get(eid, []):
            if a_off + 2.0 < st_off < b_off - 2.0:
                events.append((cum_s + (st_off - a_off), "stop"))
        start_k = 0 if not full_pts else 1
        if not full_pts:
            full_pts.append(sub[0])
        for k in range(1, len(sub)):
            seg_d = math.hypot(sub[k][0] - full_pts[-1][0], sub[k][1] - full_pts[-1][1])
            if seg_d >= 0.4:
                full_pts.append(sub[k])
                seg_limits.append(e["maxspeed_mps"])
                cum_s += seg_d
        # Mark junction node between edges
        if idx < len(edge_chain) - 1 and rg.nodes[e["v"]]["type"] == "junction":
            events.append((cum_s, "junction"))

    if len(full_pts) < 2:
        p0 = _sample_edge_at_offset(e0, s0)
        p1 = _sample_edge_at_offset(e1, s1)
        return [p0, p1], [min(e0["maxspeed_mps"], e1["maxspeed_mps"])], []
    return full_pts, seg_limits, events


def compute_kinematic_profile(
    pts: list[tuple[float, float]],
    seg_limits: list[float],
    ds: float = RESAMPLE_DS,
) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """
    Resample polyline at ~ds m, compute Menger curvature radius R(s),
    turn ceiling v_turn(s), and forward/backward accel/brake velocity profile v_kin(s).
    Returns (s, x, y, R, v_turn, v_kin).
    """
    cum = [0.0]
    for i in range(len(pts) - 1):
        cum.append(cum[-1] + math.hypot(pts[i + 1][0] - pts[i][0], pts[i + 1][1] - pts[i][1]))
    total_s = cum[-1]
    if total_s < 1e-3:
        return (
            np.array([0.0]), np.array([pts[0][0]]), np.array([pts[0][1]]),
            np.array([10_000.0]), np.array([V_GLOBAL_MAX]), np.array([V_GLOBAL_MAX]),
        )

    n_samp = max(2, int(math.ceil(total_s / ds)) + 1)
    s = np.linspace(0.0, total_s, n_samp)
    cum_arr = np.asarray(cum, dtype=np.float64)
    px = np.interp(s, cum_arr, [p[0] for p in pts])
    py = np.interp(s, cum_arr, [p[1] for p in pts])

    # Per-sample road speed limit
    lim = np.empty(n_samp, dtype=np.float64)
    seg_idx = np.searchsorted(cum_arr[1:], s, side="left")
    seg_idx = np.clip(seg_idx, 0, max(0, len(seg_limits) - 1))
    for i in range(n_samp):
        lim[i] = min(V_GLOBAL_MAX, seg_limits[int(seg_idx[i])] if seg_limits else V_GLOBAL_MAX)

    # 3-point Menger curvature radius R(s) with 2-step window (~10 m chord)
    R = np.full(n_samp, 10_000.0, dtype=np.float64)
    win = 2 if n_samp >= 5 else 1
    if n_samp >= 3:
        for i in range(win, n_samp - win):
            x1, y1 = px[i - win], py[i - win]
            x2, y2 = px[i], py[i]
            x3, y3 = px[i + win], py[i + win]
            a = math.hypot(x2 - x1, y2 - y1)
            b = math.hypot(x3 - x2, y3 - y2)
            c = math.hypot(x3 - x1, y3 - y1)
            area2 = abs((x2 - x1) * (y3 - y1) - (y2 - y1) * (x3 - x1))
            if area2 > 1e-3 and a * b * c > 1e-3:
                rad = (a * b * c) / (2.0 * area2)
                R[i] = max(6.0, min(10_000.0, rad))

    v_turn = np.minimum(np.sqrt(A_LAT_MAX * R), lim)
    v_turn = np.minimum(v_turn, V_GLOBAL_MAX)
    v_turn = np.maximum(v_turn, V_FLOOR)

    # Forward acceleration pass & backward braking pass
    v_kin = v_turn.copy()
    for i in range(1, n_samp):
        d = s[i] - s[i - 1]
        v_max_acc = math.sqrt(v_kin[i - 1] ** 2 + 2.0 * A_ACC * d)
        if v_max_acc < v_kin[i]:
            v_kin[i] = v_max_acc
    for i in range(n_samp - 2, -1, -1):
        d = s[i + 1] - s[i]
        v_max_brk = math.sqrt(v_kin[i + 1] ** 2 + 2.0 * A_BRAKE * d)
        if v_max_brk < v_kin[i]:
            v_kin[i] = v_max_brk
    v_kin = np.maximum(v_kin, V_FLOOR)
    return s, px, py, R, v_turn, v_kin


def _decimate_subsegment(
    t_arr: list[float],
    x_arr: list[float],
    y_arr: list[float],
    spd_arr: list[float],
    R_arr: list[float],
) -> list[tuple[float, float, float, float]]:
    """Keep anchors, dwell transitions, sharp curves (R < 60m), lateral dev > 2.0m, or spd delta > 2.5 km/h."""
    m = len(t_arr)
    if m <= 2:
        return [(t_arr[i], x_arr[i], y_arr[i], spd_arr[i]) for i in range(m)]
    keep = [0]
    last_i = 0
    for i in range(1, m - 1):
        is_curve = R_arr[i] < 60.0
        spd_diff = abs(spd_arr[i] - spd_arr[last_i]) > 2.5
        _, _, _, dev, _ = point_to_segment_proj(
            x_arr[i], y_arr[i], x_arr[last_i], y_arr[last_i], x_arr[i + 1], y_arr[i + 1]
        )
        if dev > 2.0 or (is_curve and math.hypot(x_arr[i] - x_arr[last_i], y_arr[i] - y_arr[last_i]) >= 9.0) or spd_diff:
            keep.append(i)
            last_i = i
    keep.append(m - 1)
    return [(t_arr[i], x_arr[i], y_arr[i], spd_arr[i]) for i in keep]


def smooth_track_episode(
    rg: RoadGraphIndex,
    obs: list[tuple[float, float, float]],  # (t_sec, x, y)
    metrics: dict[str, Any],
) -> list[tuple[float, float, float, float]]:
    """Return smoothed samples (t_sec, lat, lon, spd_kmh) for one episode."""
    chosen, matched_cnt = viterbi_match_episode(rg, obs)
    metrics["total_gps"] += len(obs)
    metrics["matched_gps"] += matched_cnt

    out_pts: list[tuple[float, float, float, float]] = []
    if not obs:
        return out_pts

    def anchor_xy(k: int) -> tuple[float, float]:
        ck = chosen[k]
        if ck is not None:
            return _sample_edge_at_offset(rg.edges[ck[0]], ck[1])
        return obs[k][1], obs[k][2]

    # Single-point episode
    if len(obs) == 1:
        ax, ay = anchor_xy(0)
        la, lo = xy_to_latlon(ax, ay)
        return [(obs[0][0], la, lo, 0.0)]

    for k in range(len(obs) - 1):
        t0, ox0, oy0 = obs[k]
        t1, ox1, oy1 = obs[k + 1]
        dt = t1 - t0
        if dt <= 0.0 or dt > MAX_GAP_SEC:
            continue

        c0, c1 = chosen[k], chosen[k + 1]
        ax0, ay0 = anchor_xy(k)
        ax1, ay1 = anchor_xy(k + 1)

        if c0 is not None and c1 is not None:
            raw_pts, seg_limits, events = _build_1d_axis_for_pair(rg, c0, c1, ox0, oy0, ox1, oy1)
        else:
            raw_pts, seg_limits, events = [(ax0, ay0), (ax1, ay1)], [13.9], []

        s_arr, px, py, R_arr, v_turn, v_kin = compute_kinematic_profile(raw_pts, seg_limits, RESAMPLE_DS)
        total_s = float(s_arr[-1])

        # Drift suppression: Δs < 15 m holds stationary until t1
        if total_s < DRIFT_DIST_M:
            la0, lo0 = xy_to_latlon(ax0, ay0)
            if not out_pts or abs(out_pts[-1][0] - t0) > 1e-3:
                out_pts.append((t0, la0, lo0, 0.0))
            out_pts.append((t1, la0, lo0, 0.0))
            metrics["anchors_checked"] += 1
            continue

        # Free kinematic travel time integration
        seg_dt = np.empty(len(s_arr) - 1, dtype=np.float64)
        for i in range(len(s_arr) - 1):
            v_mid = max(V_FLOOR, 0.5 * (v_kin[i] + v_kin[i + 1]))
            seg_dt[i] = (s_arr[i + 1] - s_arr[i]) / v_mid
        t_kin = float(seg_dt.sum())

        # Stop & junction dwell allocation when Δt exceeds free kinematic time by > 8 s
        dwell_map: dict[int, float] = {}
        total_dwell = 0.0
        t_excess = dt - t_kin
        if t_excess > 8.0 and events:
            valid_ev = [(es, etype) for es, etype in events if 5.0 < es < total_s - 5.0]
            if valid_ev:
                # Deduplicate close events (< 25 m) and pick up to 2 (stops prioritized 2:1)
                valid_ev.sort(key=lambda e: (0 if e[1] == "stop" else 1, e[0]))
                picked: list[tuple[float, str]] = []
                for es, etype in valid_ev:
                    if all(abs(es - ps) >= 25.0 for ps, _ in picked):
                        picked.append((es, etype))
                        if len(picked) >= 2:
                            break
                picked.sort(key=lambda e: e[0])
                budget = 0.75 * t_excess
                weights = [2.0 if et == "stop" else 1.0 for _, et in picked]
                wsum = sum(weights)
                for (es, _), w in zip(picked, weights):
                    idx = int(np.searchsorted(s_arr, es, side="left"))
                    idx = max(1, min(len(s_arr) - 2, idx))
                    d_sec = budget * (w / wsum)
                    if d_sec >= 2.0:
                        dwell_map[idx] = dwell_map.get(idx, 0.0) + d_sec
                        total_dwell += d_sec

        t_move = max(0.5, dt - total_dwell)
        scale = t_move / max(1e-6, t_kin)

        t_seq: list[float] = []
        x_seq: list[float] = []
        y_seq: list[float] = []
        s_seq_kmh: list[float] = []
        r_seq: list[float] = []

        cur_t = t0
        for i in range(len(s_arr)):
            v_mps = float(v_kin[i]) / max(1e-6, scale)
            v_mps = min(v_mps, V_GLOBAL_MAX * 1.45)  # cap extreme GPS outlier spikes for physics stats
            if i in dwell_map:
                # Enter dwell
                t_seq.append(cur_t)
                x_seq.append(float(px[i]))
                y_seq.append(float(py[i]))
                s_seq_kmh.append(0.0)
                r_seq.append(float(R_arr[i]))
                # Exit dwell
                cur_t += dwell_map[i]
                t_seq.append(cur_t)
                x_seq.append(float(px[i]))
                y_seq.append(float(py[i]))
                s_seq_kmh.append(0.0)
                r_seq.append(float(R_arr[i]))
            else:
                t_seq.append(cur_t)
                x_seq.append(float(px[i]))
                y_seq.append(float(py[i]))
                s_seq_kmh.append(v_mps * 3.6)
                r_seq.append(float(R_arr[i]))
                # Physics metrics (exclude dwell & non-overspeed pairs where scale >= 0.95)
                if c0 is not None and c1 is not None and scale >= 0.95:
                    metrics["phys_samples"] += 1
                    if v_mps <= float(v_turn[i]) + 0.15:
                        metrics["phys_ok"] += 1
                    if R_arr[i] > 200.0:
                        metrics["straight_spd_sum"] += v_mps * 3.6
                        metrics["straight_spd_cnt"] += 1
                    elif R_arr[i] < 40.0:
                        metrics["turn_spd_sum"] += v_mps * 3.6
                        metrics["turn_spd_cnt"] += 1
            if i < len(seg_dt):
                cur_t += float(seg_dt[i]) * scale

        # Enforce exact anchor time lock on t1
        t_seq[-1] = t1
        x_seq[0], y_seq[0] = ax0, ay0
        x_seq[-1], y_seq[-1] = ax1, ay1

        dec = _decimate_subsegment(t_seq, x_seq, y_seq, s_seq_kmh, r_seq)
        for ti, xi, yi, spdi in dec:
            la, lo = xy_to_latlon(xi, yi)
            if out_pts and abs(ti - out_pts[-1][0]) < 0.05 and len(out_pts) > 0:
                if abs(spdi - out_pts[-1][3]) < 0.5:
                    continue
            out_pts.append((ti, la, lo, spdi))

        # Verify anchor lock
        end_la, end_lo = xy_to_latlon(ax1, ay1)
        err_t = abs(out_pts[-1][0] - t1)
        err_m = math.hypot((out_pts[-1][1] - end_la) * M_PER_DEG_LAT, (out_pts[-1][2] - end_lo) * M_PER_DEG_LON)
        if err_t > 0.05 or err_m > 1.0:
            metrics["teleports"] += 1
        metrics["max_anchor_t_err"] = max(metrics["max_anchor_t_err"], err_t)
        metrics["anchors_checked"] += 1

    return out_pts


# ==============================================================================
# Reusable Live Kinematic Stepper (for real-time bus feeds)
# ==============================================================================

@dataclasses.dataclass
class LiveKinematicState:
    s: float = 0.0
    v: float = 0.0
    s_err: float = 0.0
    catchup_rem: float = 0.0


def live_kinematic_step(
    state: LiveKinematicState,
    dt: float,
    s_grid: np.ndarray,
    v_turn: np.ndarray,
    stop_or_deadend_ahead_s: float | None = None,
    new_gps_s: float | None = None,
    catchup_sec: float = 4.0,
) -> LiveKinematicState:
    """
    Advance a live bus smoothly along its 1D metric axis s without overshooting walls
    (dead_end / unconfirmed junction) and gently catching up over 3-5 s when a new GPS arrives.
    """
    dt = max(0.0, float(dt))
    if new_gps_s is not None:
        state.s_err = float(new_gps_s) - state.s
        state.catchup_rem = max(0.5, float(catchup_sec))

    s_max = float(s_grid[-1])
    s_clamped = max(0.0, min(s_max, state.s))
    v_lim = float(np.interp(s_clamped, s_grid, v_turn))

    # Braking ceiling toward upcoming dead-end or unconfirmed junction
    if stop_or_deadend_ahead_s is not None:
        d_ahead = max(0.0, float(stop_or_deadend_ahead_s) - state.s)
        v_safe = math.sqrt(2.0 * A_BRAKE * d_ahead)
        v_lim = min(v_lim, v_safe)

    if state.v < v_lim:
        state.v = min(v_lim, state.v + A_ACC * dt)
    else:
        state.v = max(v_lim, state.v - A_BRAKE * dt)

    step_s = state.v * dt

    # Smooth residual catch-up blending (zero jump)
    if state.catchup_rem > 1e-6 and abs(state.s_err) > 1e-6:
        frac = min(1.0, dt / state.catchup_rem)
        blend = state.s_err * frac
        step_s += blend
        state.s_err -= blend
        state.catchup_rem = max(0.0, state.catchup_rem - dt)

    state.s = state.s + step_s
    if stop_or_deadend_ahead_s is not None and state.s > stop_or_deadend_ahead_s:
        state.s = float(stop_or_deadend_ahead_s)
        state.v = 0.0
    state.s = max(0.0, min(s_max, state.s))
    return state


def _run_live_kinematic_tests() -> dict[str, Any]:
    s_grid = np.linspace(0.0, 400.0, 81)
    v_turn = np.full_like(s_grid, 13.9)

    # Test 1: approaching dead-end at 200 m -> must stop without overshoot
    st = LiveKinematicState(s=0.0, v=12.0)
    for _ in range(400):
        live_kinematic_step(st, 0.1, s_grid, v_turn, stop_or_deadend_ahead_s=200.0)
    deadend_ok = (199.0 <= st.s <= 200.001) and (st.v <= 0.25)

    # Test 2: 40 m catch-up over 4.0 s -> smooth monotonic blend, zero jump
    st2 = LiveKinematicState(s=100.0, v=8.0)
    live_kinematic_step(st2, 0.1, s_grid, v_turn, new_gps_s=140.0, catchup_sec=4.0)
    first_step = st2.s - 100.0
    for _ in range(39):
        live_kinematic_step(st2, 0.1, s_grid, v_turn)
    catchup_ok = (first_step < 3.5) and (abs(st2.s_err) < 0.01)

    return {
        "deadend_stop_ok": deadend_ok,
        "deadend_final_s": round(st.s, 3),
        "deadend_final_v": round(st.v, 3),
        "catchup_blend_ok": catchup_ok,
        "catchup_first_step_m": round(first_step, 3),
        "catchup_rem_err_m": round(st2.s_err, 4),
    }


# ==============================================================================
# Input Track Loader & Delta-Integer JS Exporter
# ==============================================================================

def _parse_utc_iso(ts_str: str) -> int | None:
    try:
        dt = datetime.datetime.fromisoformat(ts_str.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC_TZ)
        return int(dt.timestamp())
    except Exception:
        return None


def load_tracks_from_inputs(db_path: Path, replay_raw_js: Path) -> tuple[int, int, list[dict[str, Any]], list[tuple[str, str, list[tuple[float, float, float]]]]]:
    """Return (t0, t1, routes_meta_from_replay, [(route_no, plate, [(dt_sec, x, y), ...])])."""
    routes_meta = []
    if replay_raw_js.exists():
        raw_txt = replay_raw_js.read_text(encoding="utf-8")
        prefix = "window.BUS_REPLAY_DATA = "
        if raw_txt.startswith(prefix):
            rdata = json.loads(raw_txt[len(prefix):].rstrip(";\r\n "))
            routes_meta = rdata.get("routes", [])
            t0 = int(rdata["t0"])
            t1 = int(rdata["t1"])
            # Load raw tracks directly from replay_data.js so route indices match 1:1
            tracks_out = []
            for tr in rdata.get("tracks", []):
                ridx = int(tr["r"])
                rno = routes_meta[ridx]["no"] if ridx < len(routes_meta) else str(ridx)
                plate = str(tr["p"])
                obs = []
                for pt in tr.get("pts", []):
                    dt_s, lat, lon = float(pt[0]), float(pt[1]), float(pt[2])
                    x, y = latlon_to_xy(lat, lon)
                    obs.append((dt_s, x, y))
                if obs:
                    tracks_out.append((rno, plate, obs, ridx))
            return t0, t1, routes_meta, tracks_out

    if not db_path.exists():
        raise RuntimeError(f"Neither {replay_raw_js} nor {db_path} found.")

    conn = sqlite3.connect(str(db_path))
    grouped: dict[tuple[str, str], list[tuple[int, float, float]]] = collections.defaultdict(list)
    min_t = None
    max_t = None
    for gps_ep, cap_utc, rno, plate, la, lo in conn.execute(
        "SELECT gps_epoch, captured_at_utc, route_no, plate, lat, lon FROM bus_positions ORDER BY gps_epoch ASC"
    ):
        cap_ep = _parse_utc_iso(cap_utc) or gps_ep
        if abs(cap_ep - gps_ep) > 3600:
            continue
        x, y = latlon_to_xy(float(la), float(lo))
        grouped[(str(rno), str(plate))].append((int(gps_ep), x, y))
        min_t = gps_ep if min_t is None else min(min_t, gps_ep)
        max_t = gps_ep if max_t is None else max(max_t, gps_ep)
    conn.close()
    assert min_t is not None and max_t is not None
    all_rnos = sorted({r for r, _ in grouped})
    ridx_map = {r: i for i, r in enumerate(all_rnos)}
    routes_meta = [{"no": r, "name": r, "color": f"hsl({int((i*137.508)%360)},85%,60%)", "path": []} for i, r in enumerate(all_rnos)]
    tracks_out = []
    for (rno, plate), pts in sorted(grouped.items()):
        tracks_out.append((rno, plate, [(float(t - min_t), x, y) for t, x, y in pts], ridx_map[rno]))
    return int(min_t), int(max_t), routes_meta, tracks_out


def export_delta_smooth_js(
    out_path: Path,
    t0: int,
    t1: int,
    encoded_tracks: list[dict[str, Any]],
    total_pts: int,
    stats: dict[str, Any],
) -> float:
    payload = {
        "meta": {
            "generated_at_tr": datetime.datetime.now(TR_TZ).strftime("%Y-%m-%d %H:%M:%S TR"),
            "t0": t0,
            "t1": t1,
            "duration_sec": t1 - t0,
            "total_points": total_pts,
            "track_count": len(encoded_tracks),
            "encoding": "delta_i32_t10_latE5_lonE5_spd10",
            "stats": stats,
        },
        "tracks": encoded_tracks,
    }
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with open(out_path, "w", encoding="utf-8") as f:
        f.write("window.BUS_REPLAY_SMOOTH = ")
        json.dump(payload, f, ensure_ascii=False, separators=(",", ":"))
        f.write(";\n")
    return out_path.stat().st_size / (1024 * 1024)


def run_pipeline(args: argparse.Namespace) -> int:
    t_start = time.time()
    graph = load_or_build_graph(
        args.graph,
        args.static_cache,
        refresh=args.refresh_graph,
        skip_overpass=args.skip_overpass,
    )
    rg = RoadGraphIndex(graph)
    t0, t1, _routes_meta, raw_tracks = load_tracks_from_inputs(args.db, args.replay_raw)

    metrics: dict[str, Any] = {
        "total_gps": 0,
        "matched_gps": 0,
        "anchors_checked": 0,
        "teleports": 0,
        "nan_count": 0,
        "max_anchor_t_err": 0.0,
        "phys_samples": 0,
        "phys_ok": 0,
        "straight_spd_sum": 0.0,
        "straight_spd_cnt": 0,
        "turn_spd_sum": 0.0,
        "turn_spd_cnt": 0,
    }

    encoded_tracks: list[dict[str, Any]] = []
    total_out_pts = 0

    for idx_tr, (rno, plate, obs, ridx) in enumerate(raw_tracks):
        # Split into contiguous episodes (gap > MAX_GAP_SEC)
        episodes: list[list[tuple[float, float, float]]] = []
        cur_ep: list[tuple[float, float, float]] = []
        for pt in obs:
            if cur_ep and (pt[0] - cur_ep[-1][0]) > MAX_GAP_SEC:
                episodes.append(cur_ep)
                cur_ep = [pt]
            elif not cur_ep or pt[0] > cur_ep[-1][0]:
                cur_ep.append(pt)
        if cur_ep:
            episodes.append(cur_ep)

        flat_d: list[int] = []
        gap_indices: list[int] = []
        pt_count = 0
        pt_prev_t = 0
        pt_prev_la = 0
        pt_prev_lo = 0

        for ep_i, ep in enumerate(episodes):
            sm_pts = smooth_track_episode(rg, ep, metrics)
            if not sm_pts:
                continue
            if pt_count > 0:
                gap_indices.append(pt_count)
            for j, (t_s, la, lo, spd) in enumerate(sm_pts):
                if not (math.isfinite(t_s) and math.isfinite(la) and math.isfinite(lo) and math.isfinite(spd)):
                    metrics["nan_count"] += 1
                    continue
                t10 = int(round(t_s * 10.0))
                la5 = int(round(la * 100_000.0))
                lo5 = int(round(lo * 100_000.0))
                sp10 = int(round(max(0.0, spd) * 10.0))
                if pt_count == 0 or j == 0:
                    flat_d.extend((t10, la5, lo5, sp10))
                else:
                    flat_d.extend((t10 - pt_prev_t, la5 - pt_prev_la, lo5 - pt_prev_lo, sp10))
                pt_prev_t, pt_prev_la, pt_prev_lo = t10, la5, lo5
                pt_count += 1

        if pt_count > 0:
            encoded_tracks.append({"r": ridx, "p": plate, "g": gap_indices, "d": flat_d})
            total_out_pts += pt_count

        if (idx_tr + 1) % 40 == 0 or (idx_tr + 1) == len(raw_tracks):
            pct = 100.0 * metrics["matched_gps"] / max(1, metrics["total_gps"])
            print(f"[Match] {idx_tr + 1}/{len(raw_tracks)} tracks processed | matched={pct:.1f}% | out_pts={total_out_pts}")

    match_rate = 100.0 * metrics["matched_gps"] / max(1, metrics["total_gps"])
    phys_rate = 100.0 * metrics["phys_ok"] / max(1, metrics["phys_samples"])
    avg_straight = metrics["straight_spd_sum"] / max(1, metrics["straight_spd_cnt"])
    avg_turn = metrics["turn_spd_sum"] / max(1, metrics["turn_spd_cnt"])
    live_test = _run_live_kinematic_tests()

    summary = {
        "graph_source": graph.get("source", "cache"),
        "graph_nodes": len(graph["nodes"]),
        "graph_edges": len(graph["edges"]),
        "graph_stops_projected": sum(len(v) for v in graph.get("edge_stops", {}).values()),
        "total_gps": metrics["total_gps"],
        "matched_gps": metrics["matched_gps"],
        "match_rate_pct": round(match_rate, 2),
        "out_points": total_out_pts,
        "anchors_checked": metrics["anchors_checked"],
        "teleports": metrics["teleports"],
        "nan_count": metrics["nan_count"],
        "max_anchor_t_err_s": round(metrics["max_anchor_t_err"], 4),
        "phys_compliance_pct": round(phys_rate, 2),
        "avg_straight_kmh": round(avg_straight, 2),
        "avg_turn_kmh": round(avg_turn, 2),
        "live_test": live_test,
        "elapsed_sec": round(time.time() - t_start, 2),
    }

    size_mb = export_delta_smooth_js(args.out_js, t0, t1, encoded_tracks, total_out_pts, summary)
    summary["output_js_mb"] = round(size_mb, 2)

    if args.local_copy and args.local_copy.parent.exists():
        shutil.copy2(args.out_js, args.local_copy)

    print("\n=== ROAD KINEMATIC SMOOTHER VERIFICATION REPORT ===")
    print(json.dumps(summary, indent=2, ensure_ascii=False))
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="Isparta 3-stage road-locked & city-bus kinematic smoother.")
    ap.add_argument("--graph", type=Path, default=DEFAULT_GRAPH_PATH)
    ap.add_argument("--static-cache", type=Path, default=DEFAULT_STATIC_CACHE)
    ap.add_argument("--db", type=Path, default=DEFAULT_DB_PATH)
    ap.add_argument("--replay-raw", type=Path, default=DEFAULT_REPLAY_RAW)
    ap.add_argument("--out-js", type=Path, default=DEFAULT_OUT_JS)
    ap.add_argument("--local-copy", type=Path, default=DEFAULT_LOCAL_OUT_JS)
    ap.add_argument("--refresh-graph", action="store_true")
    ap.add_argument("--skip-overpass", action="store_true")
    args = ap.parse_args()
    return run_pipeline(args)


if __name__ == "__main__":
    raise SystemExit(main())
