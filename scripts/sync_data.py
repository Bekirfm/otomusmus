#!/usr/bin/env python3
"""Isparta (customer_id=4) bus data sync script using Python stdlib only."""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

TR_TZ = timezone(timedelta(hours=3))
DEFAULT_OUT_DIR = Path(__file__).resolve().parent.parent / "docs" / "data"
USER_AGENT = "Mozilla/5.0 (compatible; IspartaOtobusSync/1.0)"
GROUP_LABELS = {
    "1": "Hafta İçi",
    "2": "Cumartesi",
    "3": "Pazar",
}


def api_base_url(customer_id: int) -> str:
    segment = "iho" if customer_id == 4 else "ds"
    return f"https://oimv2.kentekspress.com.tr/m_api_v2/{segment}/mobil_api.php"


def build_url(customer_id: int, params: dict[str, Any]) -> str:
    query = urllib.parse.urlencode(params)
    return f"{api_base_url(customer_id)}?{query}"


def fetch_json(url: str, timeout: int = 20, retries: int = 2) -> dict[str, Any]:
    last_error: Exception | None = None
    for attempt in range(retries + 1):
        try:
            req = urllib.request.Request(
                url,
                headers={
                    "User-Agent": USER_AGENT,
                    "Accept": "application/json",
                },
            )
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8", errors="replace").strip()
            if raw.endswith("[]") and raw.startswith("{"):
                raw = raw[:-2].rstrip()
            data = json.loads(raw)
            if not isinstance(data, dict):
                raise ValueError(f"Expected JSON object, got {type(data).__name__}")
            return data
        except Exception as exc:  # noqa: BLE001
            last_error = exc
            if attempt < retries:
                time.sleep(2)
    raise RuntimeError(f"Failed to fetch {url}: {last_error}") from last_error


def write_json_atomic(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    text = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    tmp_path.write_text(text, encoding="utf-8")
    os.replace(tmp_path, path)


def now_timestamps() -> tuple[str, str]:
    now_utc = datetime.now(timezone.utc)
    now_tr = now_utc.astimezone(TR_TZ)
    return (
        now_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
        now_tr.strftime("%d.%m.%Y %H:%M:%S"),
    )


def safe_float(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        num = float(str(value).strip())
    except (ValueError, TypeError):
        return None
    if math.isnan(num) or math.isinf(num):
        return None
    return num


def safe_int(value: Any, default: int = 0) -> int:
    if value is None or value == "":
        return default
    try:
        return int(float(str(value).strip()))
    except (ValueError, TypeError):
        return default


def resolve_sk_id(route_item: dict[str, Any]) -> int:
    sk_id = safe_int(route_item.get("sk_id"), 0)
    if sk_id > 0:
        return sk_id
    return safe_int(route_item.get("ID"), 0)


def haversine_m(lat1: float, lng1: float, lat2: float, lng2: float) -> int:
    r = 6371000.0
    p1 = math.radians(lat1)
    p2 = math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lng2 - lng1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return int(round(2 * r * math.atan2(math.sqrt(a), math.sqrt(max(0.0, 1.0 - a)))))


def find_nearest_stop(
    lat: float, lng: float, stops: list[dict[str, Any]]
) -> dict[str, Any] | None:
    best_stop: dict[str, Any] | None = None
    best_dist: int | None = None
    for stop in stops:
        s_lat = safe_float(stop.get("lat"))
        s_lng = safe_float(stop.get("lng"))
        if s_lat is None or s_lng is None:
            continue
        dist = haversine_m(lat, lng, s_lat, s_lng)
        if best_dist is None or dist < best_dist:
            best_dist = dist
            best_stop = stop
    if best_stop is None or best_dist is None:
        return None
    return {
        "nearest_stop_name": best_stop.get("name"),
        "nearest_stop_code": best_stop.get("stop_code"),
        "nearest_stop_sira": best_stop.get("sira"),
        "nearest_stop_distance_m": best_dist,
    }


def fetch_route_index(customer_id: int) -> dict[str, dict[str, Any]]:
    url = build_url(
        customer_id,
        {"islem": "guzergahlar", "schema": 2, "customer_id": customer_id},
    )
    data = fetch_json(url)
    if data.get("error"):
        raise RuntimeError(f"guzergahlar returned error: {data}")
    index: dict[str, dict[str, Any]] = {}
    for item in data.get("list") or []:
        code = str(item.get("guzergah_no", "")).strip().upper()
        if code:
            index[code] = item
    return index


def sync_static(
    customer_id: int, route_codes: list[str], out_dir: Path
) -> dict[str, Any]:
    route_index = fetch_route_index(customer_id)
    routes_out: dict[str, Any] = {}
    route_order: list[str] = []

    for raw_code in route_codes:
        code = raw_code.strip().upper()
        if not code:
            continue
        meta = route_index.get(code)
        if meta is None:
            print(f"[static] WARN: route {code} not found in guzergahlar", file=sys.stderr)
            continue

        sk_id = resolve_sk_id(meta)
        route_id = safe_int(meta.get("ID"), 0)
        name = str(meta.get("adi") or f"Hat {code}").strip()

        detay_url = build_url(
            customer_id,
            {
                "islem": "guzergah_detay",
                "hat_no": code,
                "customer_id": customer_id,
                "schema": 4,
            },
        )
        detay = fetch_json(detay_url)
        stops: list[dict[str, Any]] = []
        for s in detay.get("durak_list") or []:
            lat = safe_float(s.get("lat"))
            lng = safe_float(s.get("lng"))
            if lat is None or lng is None:
                continue
            stops.append(
                {
                    "id": safe_int(s.get("ID"), 0),
                    "route_stop_id": s.get("route_stop_id"),
                    "stop_code": str(s.get("stop_code") or "").strip(),
                    "name": str(s.get("adi") or "").strip(),
                    "lat": round(lat, 6),
                    "lng": round(lng, 6),
                    "sira": safe_int(s.get("sira"), 0),
                    "target_sira": s.get("target_sira"),
                }
            )
        stops.sort(key=lambda item: item["sira"])

        raw_poly = detay.get("poligon_list") or detay.get("polyline") or []
        polyline: list[list[float]] = []
        for p in raw_poly:
            lat = safe_float(p.get("lat"))
            lng = safe_float(p.get("lng"))
            if lat is not None and lng is not None:
                polyline.append([round(lat, 6), round(lng, 6)])

        sefer_url = build_url(
            customer_id,
            {
                "islem": "sefer_saatleri",
                "hat_no": code,
                "customer_id": customer_id,
            },
        )
        sefer = fetch_json(sefer_url)
        schedules: dict[str, list[dict[str, str]]] = {}
        schedule_labels: dict[str, str] = {}
        for item in sefer.get("list") or []:
            gid = str(item.get("calisma_saati_grubuID", 1))
            sefer_saati = str(item.get("sefer_saati") or "").strip()
            if not sefer_saati:
                continue
            note = str(item.get("aciklamalar") or "").strip()
            schedules.setdefault(gid, []).append({"time": sefer_saati, "note": note})
            schedule_labels[gid] = GROUP_LABELS.get(gid, f"Grup {gid}")

        for gid in list(schedules.keys()):
            schedules[gid].sort(key=lambda x: x["time"])

        route_order.append(code)
        routes_out[code] = {
            "route_no": code,
            "id": route_id,
            "sk_id": sk_id,
            "name": name,
            "stop_count": len(stops),
            "stops": stops,
            "polyline": polyline,
            "schedule_labels": schedule_labels,
            "schedules": schedules,
            "schedule_notes": str(sefer.get("notlar") or "").strip(),
        }
        total_trips = sum(len(v) for v in schedules.values())
        print(
            f"[static] route={code} sk_id={sk_id} stops={len(stops)} "
            f"polyline={len(polyline)} trips={total_trips}"
        )

    if not routes_out:
        raise RuntimeError("No routes were synced into static_cache.json")

    updated_utc, updated_tr = now_timestamps()
    payload: dict[str, Any] = {
        "schema_version": 1,
        "customer_id": customer_id,
        "city": "Isparta" if customer_id == 4 else f"Bölge {customer_id}",
        "updated_at_utc": updated_utc,
        "updated_at_tr": updated_tr,
        "route_order": route_order,
        "routes": routes_out,
    }
    out_file = out_dir / "static_cache.json"
    write_json_atomic(out_file, payload)
    print(f"[static] wrote {out_file} ({out_file.stat().st_size} bytes)")
    return payload


def load_static_cache(out_dir: Path) -> dict[str, Any] | None:
    path = out_dir / "static_cache.json"
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("routes"), dict):
            return data
    except Exception:  # noqa: BLE001
        return None
    return None


def sync_live(
    customer_id: int,
    route_codes: list[str],
    out_dir: Path,
    static_data: dict[str, Any] | None = None,
) -> int:
    if static_data is None:
        static_data = load_static_cache(out_dir)

    fallback_index: dict[str, dict[str, Any]] | None = None
    routes_out: dict[str, Any] = {}
    route_order: list[str] = []
    ok_count = 0

    for raw_code in route_codes:
        code = raw_code.strip().upper()
        if not code:
            continue

        static_route = (static_data or {}).get("routes", {}).get(code)
        sk_id = 0
        route_name = f"Hat {code}"
        stops: list[dict[str, Any]] = []

        if isinstance(static_route, dict):
            sk_id = safe_int(static_route.get("sk_id"), 0)
            route_name = str(static_route.get("name") or route_name)
            stops = static_route.get("stops") or []

        if sk_id <= 0:
            if fallback_index is None:
                fallback_index = fetch_route_index(customer_id)
            meta = fallback_index.get(code)
            if meta is None:
                routes_out[code] = {
                    "route_no": code,
                    "name": route_name,
                    "sk_id": 0,
                    "ok": False,
                    "error": f"Route {code} not found",
                    "bus_count": 0,
                    "buses": [],
                }
                route_order.append(code)
                continue
            sk_id = resolve_sk_id(meta)
            route_name = str(meta.get("adi") or route_name).strip()

        route_order.append(code)
        try:
            url = build_url(
                customer_id,
                {
                    "islem": "hat_otobusleri",
                    "sk_id": sk_id,
                    "customer_id": customer_id,
                },
            )
            data = fetch_json(url)
            if data.get("error"):
                raise RuntimeError(str(data.get("mesaj") or "API returned error=true"))

            buses: list[dict[str, Any]] = []
            for b in data.get("otobus_list") or []:
                lat = safe_float(b.get("lat"))
                lng = safe_float(b.get("lng"))
                if lat is None or lng is None or (lat == 0.0 and lng == 0.0):
                    continue
                nearest = find_nearest_stop(lat, lng, stops) if stops else None
                bus_entry: dict[str, Any] = {
                    "id": str(b.get("ID") or "").strip(),
                    "plate": str(b.get("plaka") or "").strip(),
                    "corner_no": str(b.get("kose_no") or "").strip(),
                    "lat": round(lat, 6),
                    "lng": round(lng, 6),
                    "last_ts": str(b.get("son_ts") or "").strip(),
                    "aktif_durak_sira": str(b.get("aktif_durak_sira") or "").strip(),
                    "aktif_durak_son_giris_ts": str(
                        b.get("aktif_durak_son_giris_ts") or ""
                    ).strip(),
                    "nearest_stop_name": nearest["nearest_stop_name"] if nearest else None,
                    "nearest_stop_code": nearest["nearest_stop_code"] if nearest else None,
                    "nearest_stop_sira": nearest["nearest_stop_sira"] if nearest else None,
                    "nearest_stop_distance_m": (
                        nearest["nearest_stop_distance_m"] if nearest else None
                    ),
                }
                buses.append(bus_entry)

            routes_out[code] = {
                "route_no": code,
                "name": route_name,
                "sk_id": sk_id,
                "ok": True,
                "bus_count": len(buses),
                "cache_source": data.get("cache_source"),
                "cache_age_seconds": data.get("cache_age_seconds"),
                "cache_stale": data.get("cache_stale"),
                "buses": buses,
            }
            ok_count += 1
            print(f"[live] route={code} sk_id={sk_id} buses={len(buses)}")
        except Exception as exc:  # noqa: BLE001
            routes_out[code] = {
                "route_no": code,
                "name": route_name,
                "sk_id": sk_id,
                "ok": False,
                "error": str(exc),
                "bus_count": 0,
                "buses": [],
            }
            print(f"[live] ERROR route={code}: {exc}", file=sys.stderr)

    updated_utc, updated_tr = now_timestamps()
    payload: dict[str, Any] = {
        "schema_version": 1,
        "customer_id": customer_id,
        "updated_at_utc": updated_utc,
        "updated_at_tr": updated_tr,
        "route_order": route_order,
        "routes": routes_out,
    }
    out_file = out_dir / "live.json"
    write_json_atomic(out_file, payload)
    print(f"[live] wrote {out_file} ({out_file.stat().st_size} bytes)")
    return 0 if ok_count > 0 else 1


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Sync Isparta bus static cache and live locations."
    )
    parser.add_argument(
        "--mode",
        choices=["static", "live", "both"],
        default="both",
        help="What to sync: static, live, or both (default: both).",
    )
    parser.add_argument(
        "--customer-id",
        type=int,
        default=4,
        help="Kentekspress customer_id (default: 4 for Isparta).",
    )
    parser.add_argument(
        "--routes",
        type=str,
        default="11,37",
        help="Comma-separated route numbers (default: 11,37).",
    )
    parser.add_argument(
        "--out-dir",
        type=str,
        default=str(DEFAULT_OUT_DIR),
        help="Output directory for JSON files (default: docs/data).",
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    route_codes = [c.strip().upper() for c in args.routes.split(",") if c.strip()]
    if not route_codes:
        print("No valid route codes provided.", file=sys.stderr)
        return 1

    out_dir = Path(args.out_dir)
    static_data: dict[str, Any] | None = None

    if args.mode in ("static", "both"):
        static_data = sync_static(args.customer_id, route_codes, out_dir)

    if args.mode in ("live", "both"):
        return sync_live(args.customer_id, route_codes, out_dir, static_data=static_data)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
