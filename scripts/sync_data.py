#!/usr/bin/env python3
"""Isparta (customer_id=4) full-network bus data sync script (Python stdlib only)."""

from __future__ import annotations

import argparse
import base64
import gzip
import hashlib
import json
import math
import os
import re
import sys
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

TR_TZ = timezone(timedelta(hours=3))
DEFAULT_OUT_DIR = Path(__file__).resolve().parent.parent / "docs" / "data"
USER_AGENT = "Mozilla/5.0 (compatible; IspartaOtobusSync/3.0)"
MAX_WORKERS = 6
OPEN_METEO_URL = (
    "https://api.open-meteo.com/v1/forecast"
    "?latitude=37.7648&longitude=30.5566"
    "&current=temperature_2m,precipitation,rain,snowfall,weather_code,wind_speed_10m"
    "&timezone=Europe%2FIstanbul"
)
ISPARTA_BBOX = (30.475, 37.740, 30.600, 37.860)  # (west, south, east, north)
HERE_FLOW_URL = "https://data.traffic.hereapi.com/v7/flow"
HERE_INCIDENTS_URL = "https://data.traffic.hereapi.com/v7/incidents"
TOMTOM_INCIDENTS_URL = "https://api.tomtom.com/maps/orbis/traffic/incidentDetails"
TOMTOM_ORBIS_FLOW_TILE_URL = "https://api.tomtom.com/maps/orbis/traffic/tile/flow/14/{x}/{y}.pbf"
TOMTOM_Z14_TILES: list[tuple[int, int]] = [
    (9579, 6332), (9579, 6333),
    (9580, 6328), (9580, 6329), (9580, 6330), (9580, 6331), (9580, 6332), (9580, 6333),
    (9581, 6328), (9581, 6329), (9581, 6330), (9581, 6331), (9581, 6332), (9581, 6333), (9581, 6334),
    (9582, 6328), (9582, 6329), (9582, 6330), (9582, 6331), (9582, 6332), (9582, 6333), (9582, 6334),
    (9583, 6329), (9583, 6330), (9583, 6331), (9583, 6332), (9583, 6333), (9583, 6334),
    (9584, 6330), (9584, 6331), (9584, 6332), (9584, 6333), (9584, 6334),
]
TOMTOM_FLOW_URL = "https://api.tomtom.com/traffic/services/4/flowSegmentData/absolute/12/json"
TOMTOM_CORRIDOR_POINTS: list[tuple[str, str, float, float]] = [
    ("belediye_ishani", "Belediye İşhanı / Kaymakkapı", 37.76319, 30.55414),
    ("merkez_telekom", "Merkez Telekom / 6 Mart Atatürk Cd.", 37.76510, 30.55666),
    ("hastane_caddesi", "Hastane Caddesi", 37.76088, 30.55155),
    ("istasyon_cd", "İstasyon Caddesi", 37.76787, 30.55934),
    ("subay_lojmanlari", "Subay Lojmanları / Mimar Sinan Cd.", 37.76813, 30.55311),
    ("eski_gulkent", "Eski Gülkent / Eğirdir Yolu Giriş", 37.77352, 30.55578),
    ("sehir_hastanesi", "Şehir Hastanesi / Eğirdir Yolu", 37.77531, 30.56068),
    ("eski_sanayi", "Eski Sanayi / Süleyman Demirel Blv.", 37.77427, 30.54960),
    ("iyas_carsi", "Iyaş / Süleyman Demirel Blv.", 37.78281, 30.54646),
    ("kolcelik_kavsagi", "Kolçelik Kavşağı", 37.79198, 30.54371),
    ("yeni_otogar", "Yeni Otogar / SDÜ Bulvarı", 37.80880, 30.53576),
    ("cunur_kavsagi", "Çünür Kavşağı", 37.81926, 30.53181),
    ("sdu_kampus", "SDÜ Doğu Kampüs / Tıp Fak.", 37.82907, 30.53652),
    ("fatih_mh", "Fatih / Adnan Menderes Blv.", 37.78583, 30.53488),
    ("hizirbey_mh", "Hızırbey / Batı Çevre Yolu", 37.75569, 30.52868),
    ("davraz_sav_yolu", "Davraz / Sav - Antalya Yolu", 37.75548, 30.57952),
]
GROUP_LABELS = {
    "1": "Hafta İçi",
    "2": "Cumartesi",
    "3": "Pazar",
}
HISTORY_SCHEMA = {
    "version": 4,
    "path_pattern": "{history_dir}/{YYYY-MM-DD}/{HH-MM-SS}[_{tag}].jsonl.gz",
    "snapshots_pattern": "{history_dir}/snapshots/{YYYY-MM-DD}_{static|all_stops|announcements}.{json.gz|json}",
    "traffic_here_pattern": "{history_dir}/traffic/here/{YYYY-MM-DD}/{HH-MM}[_{tag}].json.gz",
    "traffic_tomtom_pattern": "{history_dir}/traffic/tomtom/{YYYY-MM-DD}/{HH-MM}[_{tag}].json.gz",
    "timezone": "Europe/Istanbul (UTC+3)",
    "line_keys": {
        "ts_utc": "ISO-8601 UTC timestamp of snapshot",
        "ts_tr": "Local Turkey timestamp (DD.MM.YYYY HH:MM:SS)",
        "w": "Open-Meteo Isparta weather snapshot {time,temp,prec,rain,snow,code,wind} (optional)",
        "rm": "Map of active route_no -> [cache_age_seconds, filtered_stale_bus_count]",
        "r": "Map of route_no -> list of active bus telemetry objects (empty/skipped routes omitted)",
    },
    "bus_keys": {
        "i": "API vehicle ID",
        "p": "plate (plaka)",
        "c": "corner_no (kose_no)",
        "d": "driver (sofor)",
        "la": "latitude (deg)",
        "ln": "longitude (deg)",
        "t": "GPS last_ts (son_ts)",
        "as": "aktif_durak_sira (raw server stop/geofence ID)",
        "ag": "aktif_durak_son_giris_ts (raw stop entry timestamp)",
        "v": "computed speed_kmh (float or null)",
        "h": "computed compass heading_deg (0-359 or null)",
        "s": "nearest_stop_sira (0-based index or null)",
        "sc": "nearest_stop_code (string or null)",
        "m": "nearest_stop_distance_m (int or null)",
        "f": "gps_fresh (1=new GPS tick, 0=same son_ts as previous)",
        "st": "server status (YAKLASIYOR/GECTI/TERMINAL_BEKLIYOR/MOLA_BEKLIYOR/HAT_DISI_PARK)",
        "nd": "server nearest stop name (en_yakin_durak)",
        "eta": "server eta_dakika (int or null)",
        "vis": "server gosterilir (1=true, 0=false)",
    },
}


def api_base_url(customer_id: int) -> str:
    segment = "iho" if customer_id == 4 else "ds"
    return f"https://oimv2.kentekspress.com.tr/m_api_v2/{segment}/mobil_api.php"


def build_url(customer_id: int, params: dict[str, Any]) -> str:
    query = urllib.parse.urlencode(params)
    return f"{api_base_url(customer_id)}?{query}"


def redact_url(url: str) -> str:
    return re.sub(r"([?&](?:apiKey|key)=)[^&]+", r"\1***", url)


def sanitize_source_tag(tag: str) -> str:
    return re.sub(r"[^a-zA-Z0-9_-]", "", str(tag or "").strip())[:16]


def probe_kentekspress(customer_id: int, timeout: float = 5.0) -> bool:
    url = build_url(
        customer_id,
        {"islem": "guzergahlar", "schema": 2, "customer_id": customer_id},
    )
    try:
        data = fetch_json(url, timeout=timeout, retries=0)  # type: ignore[arg-type]
        return not bool(data.get("error"))
    except Exception:  # noqa: BLE001
        return False


def fetch_json(
    url: str,
    timeout: int = 20,
    retries: int = 2,
    data: bytes | None = None,
    content_type: str | None = None,
) -> dict[str, Any]:
    last_error: Exception | None = None
    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "application/json",
    }
    if content_type:
        headers["Content-Type"] = content_type
    for attempt in range(retries + 1):
        try:
            req = urllib.request.Request(url, data=data, headers=headers)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8", errors="replace").strip()
            if raw.endswith("[]") and raw.startswith("{"):
                raw = raw[:-2].rstrip()
            parsed = json.loads(raw)
            if not isinstance(parsed, dict):
                raise ValueError(f"Expected JSON object, got {type(parsed).__name__}")
            return parsed
        except Exception as exc:  # noqa: BLE001
            last_error = exc
            if attempt < retries:
                time.sleep(1.5)
    raise RuntimeError(f"Failed to fetch {redact_url(url)}: {redact_url(str(last_error))}") from None


def write_json_atomic(path: Path, payload: dict[str, Any], indent: int | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    if indent is None:
        text = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    else:
        text = json.dumps(payload, ensure_ascii=False, indent=indent)
    tmp_path.write_text(text, encoding="utf-8")
    os.replace(tmp_path, path)


def write_json_gz_atomic(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    with gzip.open(tmp_path, "wb", compresslevel=9) as gz:
        gz.write(raw)
    os.replace(tmp_path, path)


def write_jsonl_gz_atomic(path: Path, records: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    with gzip.open(tmp_path, "wt", encoding="utf-8", compresslevel=9, newline="\n") as gz:
        for rec in records:
            gz.write(json.dumps(rec, ensure_ascii=False, separators=(",", ":")) + "\n")
    os.replace(tmp_path, path)


def snapshot_if_changed(
    snapshots_dir: Path,
    name: str,
    tr_date: str,
    payload: dict[str, Any],
    hash_target: Any,
    gzip_output: bool = True,
) -> bool:
    snapshots_dir.mkdir(parents=True, exist_ok=True)
    canonical = json.dumps(
        hash_target, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    digest = hashlib.sha256(canonical).hexdigest()
    sha_path = snapshots_dir / f"{name}_latest.sha256"
    if sha_path.exists():
        try:
            if sha_path.read_text(encoding="utf-8").strip() == digest:
                return False
        except Exception:  # noqa: BLE001
            pass
    ext = ".json.gz" if gzip_output else ".json"
    out_path = snapshots_dir / f"{tr_date}_{name}{ext}"
    if gzip_output:
        write_json_gz_atomic(out_path, payload)
    else:
        write_json_atomic(out_path, payload)
    tmp_sha = sha_path.with_suffix(sha_path.suffix + ".tmp")
    tmp_sha.write_text(digest + "\n", encoding="utf-8")
    os.replace(tmp_sha, sha_path)
    print(f"[snapshot] saved {out_path} ({out_path.stat().st_size} bytes)")
    return True


def ensure_history_schema(history_dir: Path) -> None:
    schema_path = history_dir / "schema.json"
    if schema_path.exists():
        try:
            existing = json.loads(schema_path.read_text(encoding="utf-8"))
            if isinstance(existing, dict) and existing.get("version") == HISTORY_SCHEMA["version"]:
                return
        except Exception:  # noqa: BLE001
            pass
    write_json_atomic(schema_path, HISTORY_SCHEMA, indent=2)


def append_jsonl(path: Path, record: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(record, ensure_ascii=False, separators=(",", ":"))
    with path.open("a", encoding="utf-8", newline="\n") as fh:
        fh.write(line + "\n")


def now_timestamps() -> tuple[str, str, str, str, datetime]:
    now_utc = datetime.now(timezone.utc)
    now_tr = now_utc.astimezone(TR_TZ)
    return (
        now_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
        now_tr.strftime("%d.%m.%Y %H:%M:%S"),
        now_tr.strftime("%Y-%m-%d"),
        now_tr.strftime("%H"),
        now_tr,
    )


def natural_route_key(code: str) -> tuple[int, str, str]:
    m = re.match(r"^(\d+)(.*)$", code.strip().upper())
    if m:
        return (int(m.group(1)), m.group(2), code)
    return (999999, code, code)


def parse_tr_ts(ts_str: str | None) -> float | None:
    if not ts_str:
        return None
    cleaned = str(ts_str).strip()
    for fmt in ("%d.%m.%Y %H:%M:%S", "%Y-%m-%d %H:%M:%S"):
        try:
            dt = datetime.strptime(cleaned, fmt).replace(tzinfo=TR_TZ)
            return dt.timestamp()
        except ValueError:
            continue
    return None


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


def bearing_deg(lat1: float, lng1: float, lat2: float, lng2: float) -> int:
    p1 = math.radians(lat1)
    p2 = math.radians(lat2)
    dl = math.radians(lng2 - lng1)
    y = math.sin(dl) * math.cos(p2)
    x = math.cos(p1) * math.sin(p2) - math.sin(p1) * math.cos(p2) * math.cos(dl)
    deg = math.degrees(math.atan2(y, x))
    return int(round((deg + 360.0) % 360.0)) % 360


def compute_kinematics(
    prev_bus: dict[str, Any] | None,
    curr_lat: float,
    curr_lng: float,
    curr_ts_epoch: float | None,
) -> tuple[float | None, int | None, bool]:
    if prev_bus is None:
        return None, None, True

    prev_ts_epoch = parse_tr_ts(prev_bus.get("last_ts"))
    prev_lat = safe_float(prev_bus.get("lat"))
    prev_lng = safe_float(prev_bus.get("lng"))
    prev_speed = safe_float(prev_bus.get("speed_kmh"))
    prev_heading_raw = prev_bus.get("heading_deg")
    prev_heading = (
        safe_int(prev_heading_raw)
        if prev_heading_raw is not None and prev_heading_raw != ""
        else None
    )

    if prev_ts_epoch is None or curr_ts_epoch is None or prev_lat is None or prev_lng is None:
        return None, None, True

    dt = curr_ts_epoch - prev_ts_epoch
    if dt == 0:
        return prev_speed, prev_heading, False

    if 5 <= dt <= 600:
        dist_m = haversine_m(prev_lat, prev_lng, curr_lat, curr_lng)
        if dist_m < 5:
            return 0.0, prev_heading, True
        spd = round((dist_m / dt) * 3.6, 1)
        if spd > 130.0:
            return None, None, True
        return spd, bearing_deg(prev_lat, prev_lng, curr_lat, curr_lng), True

    return None, None, True


def is_route_scheduled_now(
    static_route: dict[str, Any] | None,
    now_tr: datetime,
    pre_min: int = 20,
    post_min: int = 90,
) -> tuple[bool, str]:
    if not isinstance(static_route, dict):
        return True, "no_schedule_data"
    schedules = static_route.get("schedules")
    if not isinstance(schedules, dict) or not any(schedules.values()):
        return True, "no_schedule_data"

    wd = now_tr.weekday()
    group_id = "1" if wd < 5 else ("2" if wd == 5 else "3")
    day_list = schedules.get(group_id) or []
    if not day_list:
        return False, f"no_service_group_{group_id}"

    mins: list[int] = []
    for item in day_list:
        t_str = str(item.get("time") or "").strip() if isinstance(item, dict) else str(item).strip()
        m = re.match(r"^(\d{1,2}):(\d{2})$", t_str)
        if m:
            hh = int(m.group(1)) % 24
            mm = int(m.group(2))
            mins.append(hh * 60 + mm)

    if not mins:
        return True, "unparsed_schedule"

    min_m = min(mins)
    max_m = max(mins)
    start = min_m - pre_min
    end = max_m + post_min
    cur = now_tr.hour * 60 + now_tr.minute

    if (
        (start <= cur <= end)
        or (end >= 1440 and cur <= (end - 1440))
        or (start < 0 and cur >= (1440 + start))
    ):
        return True, "in_window"

    min_t = f"{min_m // 60:02d}:{min_m % 60:02d}"
    max_t = f"{max_m // 60:02d}:{max_m % 60:02d}"
    return False, f"outside_{min_t}_{max_t}"


def fetch_isparta_weather() -> dict[str, Any] | None:
    try:
        data = fetch_json(OPEN_METEO_URL, timeout=12, retries=1)
        cur = data.get("current")
        if not isinstance(cur, dict):
            return None
        return {
            "time": cur.get("time"),
            "temp": cur.get("temperature_2m"),
            "prec": cur.get("precipitation"),
            "rain": cur.get("rain"),
            "snow": cur.get("snowfall"),
            "code": cur.get("weather_code"),
            "wind": cur.get("wind_speed_10m"),
        }
    except Exception as exc:  # noqa: BLE001
        print(f"[weather] WARN: {exc}", file=sys.stderr)
        return None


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


def match_route_code(raw_code: str, available_codes: dict[str, Any]) -> str | None:
    code = raw_code.strip().upper()
    if not code:
        return None
    if code in available_codes:
        return code
    if code.isdigit():
        padded = code.zfill(2)
        if padded in available_codes:
            return padded
        stripped = str(int(code))
        if stripped in available_codes:
            return stripped
    return None


def resolve_target_codes(route_spec: str, available_codes: dict[str, Any]) -> list[str]:
    spec = route_spec.strip()
    if not spec or spec.upper() == "ALL":
        return sorted(available_codes.keys(), key=natural_route_key)
    seen: set[str] = set()
    result: list[str] = []
    for raw in spec.split(","):
        matched = match_route_code(raw, available_codes)
        if matched is None:
            print(f"[warn] route {raw.strip()} not found in index", file=sys.stderr)
            continue
        if matched not in seen:
            seen.add(matched)
            result.append(matched)
    return result


def fetch_static_route(
    customer_id: int, code: str, meta: dict[str, Any]
) -> dict[str, Any]:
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

    return {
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


def sync_all_stops(customer_id: int, out_dir: Path) -> dict[str, Any]:
    url = build_url(
        customer_id,
        {"islem": "tum_duraklar", "schema": 4, "customer_id": customer_id},
    )
    data = fetch_json(url, timeout=30)
    if data.get("error"):
        raise RuntimeError(f"tum_duraklar returned error: {data.get('mesaj')}")

    stops_out: list[dict[str, Any]] = []
    for item in data.get("list") or []:
        lat = safe_float(item.get("lat"))
        lng = safe_float(item.get("lng"))
        if lat is None or lng is None:
            continue
        routes_list: list[dict[str, Any]] = []
        for g in item.get("guzergahlar") or []:
            route_no = str(g.get("adi") or "").strip().upper()
            if not route_no:
                continue
            routes_list.append(
                {
                    "route_no": route_no,
                    "stop_code": str(g.get("stop_code") or "").strip(),
                    "target_sira": g.get("target_sira"),
                }
            )
        stops_out.append(
            {
                "id": str(item.get("id") or "").strip(),
                "stop_code": str(item.get("stop_code") or "").strip(),
                "name": str(item.get("adi") or "").strip(),
                "lat": round(lat, 6),
                "lng": round(lng, 6),
                "routes": routes_list,
            }
        )

    stops_out.sort(key=lambda s: (s["name"], s["stop_code"]))
    updated_utc, updated_tr, _, _, _ = now_timestamps()
    payload: dict[str, Any] = {
        "schema_version": 1,
        "customer_id": customer_id,
        "city": "Isparta" if customer_id == 4 else f"Bölge {customer_id}",
        "updated_at_utc": updated_utc,
        "updated_at_tr": updated_tr,
        "stop_count": len(stops_out),
        "stops": stops_out,
    }
    out_file = out_dir / "all_stops.json"
    write_json_atomic(out_file, payload)
    print(f"[all_stops] wrote {out_file} ({len(stops_out)} stops, {out_file.stat().st_size} bytes)")
    return payload


def sync_announcements(customer_id: int, out_dir: Path) -> dict[str, Any]:
    url = "https://oimv2.kentekspress.com.tr/m_api_v2/yolcu/Duyurular"
    body = urllib.parse.urlencode({"hash": "0", "isletmeID": str(customer_id)}).encode("utf-8")
    data = fetch_json(
        url,
        timeout=20,
        retries=1,
        data=body,
        content_type="application/x-www-form-urlencoded",
    )
    if data.get("error"):
        raise RuntimeError(f"Duyurular returned error: {data.get('mesaj')}")

    items_out: list[dict[str, Any]] = []
    for item in data.get("list") or []:
        items_out.append(
            {
                "id": str(item.get("ID") or "").strip(),
                "title": str(item.get("baslik") or "").strip(),
                "detail_html": str(item.get("detay") or "").strip(),
                "image": item.get("resim"),
                "link": item.get("link"),
                "ts": str(item.get("ts") or "").strip(),
            }
        )

    updated_utc, updated_tr, _, _, _ = now_timestamps()
    payload: dict[str, Any] = {
        "schema_version": 1,
        "customer_id": customer_id,
        "updated_at_utc": updated_utc,
        "updated_at_tr": updated_tr,
        "count": len(items_out),
        "items": items_out,
    }
    out_file = out_dir / "announcements.json"
    write_json_atomic(out_file, payload)
    print(
        f"[announcements] wrote {out_file} ({len(items_out)} items, {out_file.stat().st_size} bytes)"
    )
    return payload


def _load_traffic_state(state_path: Path) -> dict[str, Any]:
    if not state_path.exists():
        return {}
    try:
        data = json.loads(state_path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def _save_traffic_state(state_path: Path, state: dict[str, Any]) -> None:
    write_json_atomic(state_path, state, indent=2)


def _compact_here_points(location: dict[str, Any]) -> list[list[list[float]]]:
    shape = location.get("shape") or {}
    links_out: list[list[list[float]]] = []
    for link in shape.get("links") or []:
        pts: list[list[float]] = []
        for p in link.get("points") or []:
            lat = safe_float(p.get("lat"))
            lng = safe_float(p.get("lng"))
            if lat is not None and lng is not None:
                pts.append([round(lat, 5), round(lng, 5)])
        if pts:
            links_out.append(pts)
    return links_out


def sync_here_traffic(
    history_dir: Path,
    api_key: str,
    min_interval_sec: int = 1200,
    monthly_cap: int = 4500,
    source_tag: str = "",
) -> bool:
    if not api_key:
        return False
    try:
        tag = sanitize_source_tag(source_tag)
        tag_suffix = f"_{tag}" if tag else ""
        updated_utc, updated_tr, tr_date, _, now_tr = now_timestamps()
        tr_month = now_tr.strftime("%Y-%m")
        hh_mm = now_tr.strftime("%H-%M")
        now_epoch = time.time()

        state_path = history_dir / "traffic" / f"_state{tag_suffix}.json"
        state = _load_traffic_state(state_path)

        last_epoch = safe_float(state.get("here_last_epoch")) or 0.0
        if last_epoch > 0 and (now_epoch - last_epoch) < max(60, min_interval_sec - 90):
            return False

        month_calls = safe_int(state.get("here_month_calls"), 0)
        if state.get("here_month") != tr_month:
            month_calls = 0

        if month_calls + 2 > monthly_cap:
            print(
                f"[traffic:here] WARN: monthly cap reached ({month_calls}/{monthly_cap})",
                file=sys.stderr,
            )
            return False

        w, s, e, n = ISPARTA_BBOX
        bbox_param = f"bbox:{w},{s},{e},{n}"
        base_params = {
            "in": bbox_param,
            "locationReferencing": "shape",
            "apiKey": api_key,
        }
        flow_raw = fetch_json(
            f"{HERE_FLOW_URL}?{urllib.parse.urlencode(base_params)}", timeout=20, retries=1
        )
        inc_raw = fetch_json(
            f"{HERE_INCIDENTS_URL}?{urllib.parse.urlencode(base_params)}", timeout=20, retries=1
        )

        flow_items: list[dict[str, Any]] = []
        for item in flow_raw.get("results") or []:
            loc = item.get("location") or {}
            cf = item.get("currentFlow") or {}
            flow_items.append(
                {
                    "desc": loc.get("description"),
                    "len": loc.get("length"),
                    "sp": cf.get("speed"),
                    "su": cf.get("speedUncapped"),
                    "ff": cf.get("freeFlow"),
                    "jf": cf.get("jamFactor"),
                    "cf": cf.get("confidence"),
                    "tr": cf.get("traversability"),
                    "pts": _compact_here_points(loc),
                }
            )

        inc_items: list[dict[str, Any]] = []
        for item in inc_raw.get("results") or []:
            loc = item.get("location") or {}
            det = item.get("incidentDetails") or {}
            desc_obj = det.get("description")
            desc_val = desc_obj.get("value") if isinstance(desc_obj, dict) else desc_obj
            inc_items.append(
                {
                    "id": det.get("id"),
                    "type": det.get("type"),
                    "crit": det.get("criticality"),
                    "closed": det.get("roadClosed"),
                    "start": det.get("startTime"),
                    "end": det.get("endTime"),
                    "desc": desc_val,
                    "loc_desc": loc.get("description"),
                    "len": loc.get("length"),
                    "pts": _compact_here_points(loc),
                }
            )

        payload = {
            "source": "here_v7",
            "ts_utc": updated_utc,
            "ts_tr": updated_tr,
            "bbox": list(ISPARTA_BBOX),
            "flow_count": len(flow_items),
            "incident_count": len(inc_items),
            "flow": flow_items,
            "incidents": inc_items,
        }
        out_path = history_dir / "traffic" / "here" / tr_date / f"{hh_mm}{tag_suffix}.json.gz"
        write_json_gz_atomic(out_path, payload)

        state["here_last_epoch"] = round(now_epoch, 1)
        state["here_month"] = tr_month
        state["here_month_calls"] = month_calls + 2
        _save_traffic_state(state_path, state)

        print(
            f"[traffic:here] wrote {out_path} "
            f"(flow={len(flow_items)}, incidents={len(inc_items)}, "
            f"month_calls={state['here_month_calls']}/{monthly_cap})"
        )
        return True
    except Exception as exc:  # noqa: BLE001
        print(f"[traffic:here] WARN: {redact_url(str(exc))}", file=sys.stderr)
        return False


def _fetch_tomtom_flow_point(
    api_key: str, point_id: str, name: str, lat: float, lng: float
) -> dict[str, Any]:
    params = urllib.parse.urlencode(
        {"key": api_key, "point": f"{lat},{lng}", "unit": "KMPH"}
    )
    data = fetch_json(f"{TOMTOM_FLOW_URL}?{params}", timeout=15, retries=1)
    seg = data.get("flowSegmentData") or {}
    return {
        "id": point_id,
        "name": name,
        "frc": seg.get("frc"),
        "cs": seg.get("currentSpeed"),
        "ffs": seg.get("freeFlowSpeed"),
        "ctt": seg.get("currentTravelTime"),
        "fftt": seg.get("freeFlowTravelTime"),
        "cf": seg.get("confidence"),
        "closed": seg.get("roadClosure"),
    }


def _fetch_tomtom_orbis_tile(api_key: str, x: int, y: int) -> tuple[str, bytes, int]:
    params = urllib.parse.urlencode({"apiVersion": "1", "key": api_key})
    url = f"{TOMTOM_ORBIS_FLOW_TILE_URL.format(x=x, y=y)}?{params}"
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept-Encoding": "gzip",
        },
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        raw = resp.read()
        enc = (resp.headers.get("Content-Encoding") or "").lower()
    dec = gzip.decompress(raw) if (enc == "gzip" or raw[:2] == b"\x1f\x8b") else raw
    return (f"{x}_{y}", dec, len(raw))


def sync_tomtom_traffic(
    history_dir: Path,
    api_key: str,
    min_interval_sec: int = 600,
    daily_cap: int = 2300,
    tile_daily_cap: int = 45000,
    source_tag: str = "",
) -> bool:
    if not api_key:
        return False
    try:
        tag = sanitize_source_tag(source_tag)
        tag_suffix = f"_{tag}" if tag else ""
        updated_utc, updated_tr, tr_date, _, now_tr = now_timestamps()
        hh_mm = now_tr.strftime("%H-%M")
        now_epoch = time.time()

        state_path = history_dir / "traffic" / f"_state{tag_suffix}.json"
        state = _load_traffic_state(state_path)

        last_epoch = safe_float(state.get("tomtom_last_epoch")) or 0.0
        if last_epoch > 0 and (now_epoch - last_epoch) < max(60, min_interval_sec - 90):
            return False

        day_calls = safe_int(state.get("tomtom_day_calls"), 0)
        day_tile_calls = safe_int(state.get("tomtom_day_tile_calls"), 0)
        if state.get("tomtom_day") != tr_date:
            day_calls = 0
            day_tile_calls = 0

        needed_non_tile = 1
        needed_tiles = len(TOMTOM_Z14_TILES)
        if day_calls + needed_non_tile > daily_cap:
            print(
                f"[traffic:tomtom] WARN: daily non-tile cap reached ({day_calls}/{daily_cap})",
                file=sys.stderr,
            )
            return False
        if day_tile_calls + needed_tiles > tile_daily_cap:
            print(
                f"[traffic:tomtom] WARN: daily tile cap reached ({day_tile_calls}/{tile_daily_cap})",
                file=sys.stderr,
            )
            return False

        w, s, e, n = ISPARTA_BBOX
        inc_params = urllib.parse.urlencode(
            {
                "key": api_key,
                "bbox": f"{w},{s},{e},{n}",
                "language": "tr-TR",
                "timeValidityFilter": "present",
                "apiVersion": "1",
                "fields": (
                    "{incidents{type,geometry{type,coordinates},"
                    "properties{id,iconCategory,magnitudeOfDelay,"
                    "events{description,code,iconCategory},"
                    "startTime,endTime,from,to,length,delay,roadNumbers}}}"
                ),
            }
        )
        non_tile_made = 0
        tile_made = 0
        incidents: list[dict[str, Any]] = []
        try:
            inc_raw = fetch_json(
                f"{TOMTOM_INCIDENTS_URL}?{inc_params}", timeout=20, retries=1
            )
            non_tile_made += 1
            incidents = inc_raw.get("incidents") or []
        except Exception as exc:  # noqa: BLE001
            non_tile_made += 1
            print(
                f"[traffic:tomtom] WARN incidents: {redact_url(str(exc))}", file=sys.stderr
            )

        tiles_pbf_b64: dict[str, str] = {}
        wire_bytes = 0
        with ThreadPoolExecutor(max_workers=8) as executor:
            futures = {
                executor.submit(_fetch_tomtom_orbis_tile, api_key, tx, ty): (tx, ty)
                for tx, ty in TOMTOM_Z14_TILES
            }
            for fut in as_completed(futures):
                tx, ty = futures[fut]
                tile_made += 1
                try:
                    tkey, pbf_bytes, wlen = fut.result()
                    tiles_pbf_b64[tkey] = base64.b64encode(pbf_bytes).decode("ascii")
                    wire_bytes += wlen
                except Exception as exc:  # noqa: BLE001
                    print(
                        f"[traffic:tomtom] WARN tile={tx}_{ty}: {redact_url(str(exc))}",
                        file=sys.stderr,
                    )

        payload = {
            "source": "tomtom_orbis_v1",
            "ts_utc": updated_utc,
            "ts_tr": updated_tr,
            "z": 14,
            "bbox": list(ISPARTA_BBOX),
            "tile_count": len(tiles_pbf_b64),
            "incident_count": len(incidents),
            "wire_bytes": wire_bytes,
            "incidents": incidents,
            "tiles_pbf_b64": tiles_pbf_b64,
        }
        out_path = history_dir / "traffic" / "tomtom" / tr_date / f"{hh_mm}{tag_suffix}.json.gz"
        write_json_gz_atomic(out_path, payload)

        state["tomtom_last_epoch"] = round(now_epoch, 1)
        state["tomtom_day"] = tr_date
        state["tomtom_day_calls"] = day_calls + non_tile_made
        state["tomtom_day_tile_calls"] = day_tile_calls + tile_made
        _save_traffic_state(state_path, state)

        print(
            f"[traffic:tomtom] wrote {out_path} "
            f"(tiles={len(tiles_pbf_b64)}/{needed_tiles}, incidents={len(incidents)}, "
            f"wire={wire_bytes/1024:.1f}KB, "
            f"day_calls={state['tomtom_day_calls']}/{daily_cap}, "
            f"tile_calls={state['tomtom_day_tile_calls']}/{tile_daily_cap})"
        )
        return True
    except Exception as exc:  # noqa: BLE001
        print(f"[traffic:tomtom] WARN: {redact_url(str(exc))}", file=sys.stderr)
        return False


def sync_static(
    customer_id: int,
    route_spec: str,
    out_dir: Path,
    history_dir: Path,
    write_history: bool = True,
) -> dict[str, Any]:
    route_index = fetch_route_index(customer_id)
    target_codes = resolve_target_codes(route_spec, route_index)
    if not target_codes:
        raise RuntimeError(f"No routes matched --routes={route_spec!r}")

    routes_out: dict[str, Any] = {}
    failed: list[str] = []

    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as executor:
        futures = {
            executor.submit(fetch_static_route, customer_id, code, route_index[code]): code
            for code in target_codes
        }
        for fut in as_completed(futures):
            code = futures[fut]
            try:
                routes_out[code] = fut.result()
            except Exception as exc:  # noqa: BLE001
                failed.append(code)
                print(f"[static] ERROR route={code}: {exc}", file=sys.stderr)

    if not routes_out:
        raise RuntimeError("No routes were synced into static_cache.json")

    route_order = [c for c in target_codes if c in routes_out]
    total_stops = sum(r["stop_count"] for r in routes_out.values())
    total_trips = sum(
        sum(len(v) for v in r["schedules"].values()) for r in routes_out.values()
    )
    print(
        f"[static] synced {len(route_order)}/{len(target_codes)} routes "
        f"(route_stops_sum={total_stops}, trips={total_trips}"
        + (f", failed={failed}" if failed else "")
        + ")"
    )

    updated_utc, updated_tr, tr_date, _, _ = now_timestamps()
    payload: dict[str, Any] = {
        "schema_version": 2,
        "customer_id": customer_id,
        "city": "Isparta" if customer_id == 4 else f"Bölge {customer_id}",
        "updated_at_utc": updated_utc,
        "updated_at_tr": updated_tr,
        "route_count": len(route_order),
        "route_order": route_order,
        "routes": {c: routes_out[c] for c in route_order},
    }
    out_file = out_dir / "static_cache.json"
    write_json_atomic(out_file, payload)
    print(f"[static] wrote {out_file} ({out_file.stat().st_size} bytes)")

    all_stops_payload: dict[str, Any] | None = None
    try:
        all_stops_payload = sync_all_stops(customer_id, out_dir)
    except Exception as exc:  # noqa: BLE001
        print(f"[all_stops] ERROR: {exc}", file=sys.stderr)

    ann_payload: dict[str, Any] | None = None
    try:
        ann_payload = sync_announcements(customer_id, out_dir)
    except Exception as exc:  # noqa: BLE001
        print(f"[announcements] ERROR: {exc}", file=sys.stderr)

    if write_history:
        ensure_history_schema(history_dir)
        snapshots_dir = history_dir / "snapshots"
        snapshot_if_changed(
            snapshots_dir, "static", tr_date, payload, payload["routes"], gzip_output=True
        )
        if all_stops_payload is not None:
            snapshot_if_changed(
                snapshots_dir,
                "all_stops",
                tr_date,
                all_stops_payload,
                all_stops_payload["stops"],
                gzip_output=True,
            )
        if ann_payload is not None:
            snapshot_if_changed(
                snapshots_dir,
                "announcements",
                tr_date,
                ann_payload,
                ann_payload["items"],
                gzip_output=False,
            )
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


def load_prev_buses(out_dir: Path) -> dict[tuple[str, str], dict[str, Any]]:
    path = out_dir / "live.json"
    prev: dict[tuple[str, str], dict[str, Any]] = {}
    if not path.exists():
        return prev
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        routes = data.get("routes") if isinstance(data, dict) else None
        if not isinstance(routes, dict):
            return prev
        for code, route_obj in routes.items():
            for bus in (route_obj or {}).get("buses") or []:
                plate = str(bus.get("plate") or "").strip()
                if plate:
                    prev[(str(code).upper(), plate)] = bus
    except Exception:  # noqa: BLE001
        return {}
    return prev


def _build_route_result_from_list(
    code: str,
    sk_id: int,
    route_name: str,
    stops: list[dict[str, Any]],
    prev_snapshot: dict[str, dict[str, Any]],
    data: dict[str, Any],
) -> dict[str, Any]:
    buses: list[dict[str, Any]] = []
    history_items: list[dict[str, Any]] = []

    for b in data.get("otobus_list") or []:
        lat = safe_float(b.get("lat"))
        lng = safe_float(b.get("lng"))
        if lat is None or lng is None or (lat == 0.0 and lng == 0.0):
            continue

        plate = str(b.get("plaka") or "").strip()
        last_ts = str(b.get("son_ts") or "").strip()
        curr_ts_epoch = parse_tr_ts(last_ts)
        prev_bus = prev_snapshot.get(plate) if plate else None

        speed_kmh, heading_deg, gps_fresh = compute_kinematics(
            prev_bus, lat, lng, curr_ts_epoch
        )
        nearest = find_nearest_stop(lat, lng, stops) if stops else None
        driver = str(b.get("sofor") or "").strip()
        bus_id = str(b.get("ID") or "").strip()
        aktif_durak_sira = str(b.get("aktif_durak_sira") or "").strip()
        aktif_durak_son_giris_ts = str(b.get("aktif_durak_son_giris_ts") or "").strip()

        status = str(b.get("durum") or "").strip() or None
        srv_nearest = str(b.get("en_yakin_durak") or "").strip() or None
        srv_sira = b.get("sira")
        srv_dist = b.get("mesafe")
        eta_min = b.get("eta_dakika")
        eta_text = str(b.get("eta") or "").strip() or None
        visible = b.get("gosterilir")

        bus_entry: dict[str, Any] = {
            "id": bus_id,
            "plate": plate,
            "corner_no": str(b.get("kose_no") or "").strip(),
            "driver": driver,
            "lat": round(lat, 6),
            "lng": round(lng, 6),
            "last_ts": last_ts,
            "speed_kmh": speed_kmh,
            "heading_deg": heading_deg,
            "gps_fresh": gps_fresh,
            "aktif_durak_sira": aktif_durak_sira,
            "aktif_durak_son_giris_ts": aktif_durak_son_giris_ts,
            "nearest_stop_name": nearest["nearest_stop_name"] if nearest else srv_nearest,
            "nearest_stop_code": nearest["nearest_stop_code"] if nearest else None,
            "nearest_stop_sira": (
                nearest["nearest_stop_sira"] if nearest else srv_sira
            ),
            "nearest_stop_distance_m": (
                nearest["nearest_stop_distance_m"] if nearest else srv_dist
            ),
        }
        if status is not None:
            bus_entry["status"] = status
        if srv_nearest is not None:
            bus_entry["server_nearest_stop"] = srv_nearest
        if srv_sira is not None:
            bus_entry["server_sira"] = srv_sira
        if srv_dist is not None:
            bus_entry["server_dist_m"] = srv_dist
        if eta_min is not None:
            bus_entry["eta_min"] = eta_min
        if eta_text is not None:
            bus_entry["eta_text"] = eta_text
        if visible is not None:
            bus_entry["visible"] = bool(visible)
        buses.append(bus_entry)

        hist_item: dict[str, Any] = {
            "i": bus_id,
            "p": plate,
            "c": bus_entry["corner_no"],
            "d": driver,
            "la": bus_entry["lat"],
            "ln": bus_entry["lng"],
            "t": last_ts,
            "as": aktif_durak_sira,
            "ag": aktif_durak_son_giris_ts,
            "v": speed_kmh,
            "h": heading_deg,
            "s": bus_entry["nearest_stop_sira"],
            "sc": bus_entry["nearest_stop_code"],
            "m": bus_entry["nearest_stop_distance_m"],
            "f": 1 if gps_fresh else 0,
        }
        if status is not None:
            hist_item["st"] = status
        if srv_nearest is not None:
            hist_item["nd"] = srv_nearest
        if eta_min is not None:
            hist_item["eta"] = eta_min
        if visible is not None:
            hist_item["vis"] = 1 if visible else 0
        history_items.append(hist_item)

    cache_age = data.get("cache_age_seconds")
    stale_filtered = data.get("filtered_stale_bus_count")

    return {
        "route_no": code,
        "name": route_name,
        "sk_id": sk_id,
        "ok": True,
        "skipped": False,
        "bus_count": len(buses),
        "cache_source": data.get("cache_source"),
        "cache_age_seconds": cache_age,
        "cache_stale": data.get("cache_stale"),
        "filtered_stale_bus_count": stale_filtered,
        "buses": buses,
        "_history": history_items,
        "_meta": [cache_age, stale_filtered],
    }


def fetch_live_batch(
    customer_id: int,
    tasks: list[tuple[str, int, str, list[dict[str, Any]], dict[str, dict[str, Any]]]],
) -> dict[str, dict[str, Any]]:
    """Fetch all scheduled routes in a single POST canli_otobusler_toplu call."""
    items = []
    task_map: dict[str, tuple[str, int, str, list[dict[str, Any]], dict[str, dict[str, Any]]]] = {}
    for code, sk_id, route_name, stops, prev_snapshot in tasks:
        st0 = stops[0] if stops else {}
        items.append(
            {
                "anahtar": str(code),
                "hat_no": str(code),
                "sk_id": int(sk_id),
                "durak_adi": str(st0.get("name") or ""),
                "stop_code": str(st0.get("stop_code") or ""),
                "target_sira": safe_int(st0.get("target_sira"), 0),
                "target_lat": safe_float(st0.get("lat")) or 37.7648,
                "target_lng": safe_float(st0.get("lng")) or 30.5566,
            }
        )
        task_map[str(code)] = (code, sk_id, route_name, stops, prev_snapshot)

    url = build_url(
        customer_id,
        {"islem": "canli_otobusler_toplu", "customer_id": customer_id},
    )
    body = json.dumps({"istekler": items}, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    resp = fetch_json(url, data=body, content_type="application/json; charset=utf-8", timeout=20.0)
    if resp.get("error"):
        raise RuntimeError(str(resp.get("mesaj") or "Batch API returned error=true"))

    results_list = resp.get("sonuclar") or resp.get("results") or []
    out: dict[str, dict[str, Any]] = {}
    for entry in results_list:
        if not isinstance(entry, dict) or entry.get("error"):
            continue
        key = str(entry.get("anahtar") or entry.get("hat_no") or "").strip()
        if key not in task_map:
            continue
        code, sk_id, route_name, stops, prev_snapshot = task_map[key]
        out[code] = _build_route_result_from_list(
            code, sk_id, route_name, stops, prev_snapshot, entry
        )
    return out


def fetch_live_route(
    customer_id: int,
    code: str,
    sk_id: int,
    route_name: str,
    stops: list[dict[str, Any]],
    prev_snapshot: dict[str, dict[str, Any]],
) -> dict[str, Any]:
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
    return _build_route_result_from_list(
        code, sk_id, route_name, stops, prev_snapshot, data
    )


def sync_live_once(
    customer_id: int,
    route_spec: str,
    out_dir: Path,
    history_dir: Path,
    run_hist_file: Path,
    run_history_records: list[dict[str, Any]],
    static_data: dict[str, Any] | None,
    prev_buses: dict[tuple[str, str], dict[str, Any]],
    fallback_index: dict[str, dict[str, Any]] | None,
    samples_in_run: int,
    sample_interval_sec: int,
    write_history: bool,
    ignore_schedule: bool,
    weather: dict[str, Any] | None,
) -> tuple[int, dict[str, dict[str, Any]] | None]:
    updated_utc, updated_tr, _, _, now_tr = now_timestamps()
    static_routes = (static_data or {}).get("routes") or {}
    available: dict[str, Any] = dict(static_routes)

    spec_upper = route_spec.strip().upper()
    need_index = (not available) or (
        spec_upper != "ALL"
        and any(match_route_code(c, available) is None for c in route_spec.split(",") if c.strip())
    )
    if need_index:
        if fallback_index is None:
            fallback_index = fetch_route_index(customer_id)
        for k, v in fallback_index.items():
            available.setdefault(k, v)

    target_codes = resolve_target_codes(route_spec, available)
    if not target_codes:
        print(f"[live] ERROR: no routes matched --routes={route_spec!r}", file=sys.stderr)
        return 1, fallback_index

    tasks: list[tuple[str, int, str, list[dict[str, Any]], dict[str, dict[str, Any]]]] = []
    routes_out: dict[str, Any] = {}
    skipped_count = 0

    for code in target_codes:
        static_route = static_routes.get(code)
        sk_id = 0
        route_name = f"Hat {code}"
        stops: list[dict[str, Any]] = []
        if isinstance(static_route, dict):
            sk_id = safe_int(static_route.get("sk_id"), 0)
            route_name = str(static_route.get("name") or route_name)
            stops = static_route.get("stops") or []
        if sk_id <= 0 and fallback_index is not None and code in fallback_index:
            sk_id = resolve_sk_id(fallback_index[code])
            route_name = str(fallback_index[code].get("adi") or route_name).strip()
        if sk_id <= 0:
            routes_out[code] = {
                "route_no": code,
                "name": route_name,
                "sk_id": 0,
                "ok": False,
                "skipped": False,
                "error": f"No sk_id for route {code}",
                "bus_count": 0,
                "buses": [],
            }
            continue

        if not ignore_schedule:
            scheduled, reason = is_route_scheduled_now(static_route, now_tr)
            if not scheduled:
                skipped_count += 1
                routes_out[code] = {
                    "route_no": code,
                    "name": route_name,
                    "sk_id": sk_id,
                    "ok": True,
                    "skipped": True,
                    "skip_reason": reason,
                    "bus_count": 0,
                    "buses": [],
                }
                continue

        prev_snapshot = {
            plate: bus for (rc, plate), bus in prev_buses.items() if rc == code
        }
        tasks.append((code, sk_id, route_name, stops, prev_snapshot))

    history_routes: dict[str, list[dict[str, Any]]] = {}
    route_meta: dict[str, list[Any]] = {}
    ok_count = 0
    total_buses = 0
    active_routes = 0

    def _accept_route_result(code: str, res: dict[str, Any]) -> None:
        nonlocal ok_count, total_buses, active_routes
        hist_items = res.pop("_history", [])
        meta_pair = res.pop("_meta", [None, None])
        routes_out[code] = res
        ok_count += 1
        total_buses += res["bus_count"]
        if res["bus_count"] > 0:
            active_routes += 1
            history_routes[code] = hist_items
            route_meta[code] = meta_pair
        for bus_entry in res["buses"]:
            plate = bus_entry["plate"]
            if not plate:
                continue
            prev_bus = prev_buses.get((code, plate))
            prev_ts = parse_tr_ts(prev_bus.get("last_ts")) if prev_bus else None
            curr_ts = parse_tr_ts(bus_entry.get("last_ts"))
            if (
                prev_bus is None
                or prev_ts is None
                or (curr_ts is not None and curr_ts > prev_ts)
            ):
                prev_buses[(code, plate)] = bus_entry

    batch_ok = 0
    fallback_tasks = tasks
    if tasks:
        try:
            batch_results = fetch_live_batch(customer_id, tasks)
            for code, res in batch_results.items():
                _accept_route_result(code, res)
                batch_ok += 1
            fallback_tasks = [t for t in tasks if t[0] not in batch_results]
        except Exception as exc:  # noqa: BLE001
            print(f"[live] WARN batch canli_otobusler_toplu failed ({exc}); falling back to hat_otobusleri", file=sys.stderr)
            fallback_tasks = tasks

    if fallback_tasks:
        with ThreadPoolExecutor(max_workers=MAX_WORKERS) as executor:
            futures = {
                executor.submit(fetch_live_route, customer_id, code, sk_id, rname, stops, ps): (
                    code,
                    sk_id,
                    rname,
                )
                for code, sk_id, rname, stops, ps in fallback_tasks
            }
            for fut in as_completed(futures):
                code, sk_id, rname = futures[fut]
                try:
                    _accept_route_result(code, fut.result())
                except Exception as exc:  # noqa: BLE001
                    routes_out[code] = {
                        "route_no": code,
                        "name": rname,
                        "sk_id": sk_id,
                        "ok": False,
                        "skipped": False,
                        "error": str(exc),
                        "bus_count": 0,
                        "buses": [],
                    }
                    print(f"[live] ERROR route={code}: {exc}", file=sys.stderr)

    ordered_routes = {c: routes_out[c] for c in target_codes if c in routes_out}
    payload: dict[str, Any] = {
        "schema_version": 4,
        "customer_id": customer_id,
        "updated_at_utc": updated_utc,
        "updated_at_tr": updated_tr,
        "sample_interval_sec": sample_interval_sec,
        "samples_in_run": samples_in_run,
        "route_count": len(target_codes),
        "skipped_routes": skipped_count,
        "active_routes": active_routes,
        "total_buses": total_buses,
        "weather": weather,
        "route_order": target_codes,
        "routes": ordered_routes,
    }
    out_file = out_dir / "live.json"
    write_json_atomic(out_file, payload)

    if write_history and (ok_count > 0 or total_buses > 0):
        ensure_history_schema(history_dir)
        hist_record: dict[str, Any] = {
            "ts_utc": updated_utc,
            "ts_tr": updated_tr,
            "rm": route_meta,
            "r": history_routes,
        }
        if weather is not None:
            hist_record["w"] = weather
        run_history_records.append(hist_record)
        write_jsonl_gz_atomic(run_hist_file, run_history_records)
        print(
            f"[history] wrote {run_hist_file} "
            f"(samples={len(run_history_records)}, {run_hist_file.stat().st_size} bytes, "
            f"{active_routes} active routes, {total_buses} buses, {skipped_count} skipped)"
        )

    print(
        f"[live] polled={len(tasks)} ok={ok_count} (batch={batch_ok}, fallback={len(fallback_tasks)}) skipped={skipped_count} "
        f"active_routes={active_routes} total_buses={total_buses} "
        f"wrote={out_file} ({out_file.stat().st_size} bytes)"
    )
    success = (ok_count > 0) or (skipped_count == len(target_codes))
    return (0 if success else 1), fallback_index


def sync_live(
    customer_id: int,
    route_spec: str,
    out_dir: Path,
    history_dir: Path,
    static_data: dict[str, Any] | None = None,
    samples: int = 1,
    interval: int = 60,
    write_history: bool = True,
    ignore_schedule: bool = False,
    here_interval: int = 1200,
    tomtom_interval: int = 600,
    source_tag: str = "",
) -> int:
    if static_data is None:
        static_data = load_static_cache(out_dir)

    tag = sanitize_source_tag(source_tag)
    tag_suffix = f"_{tag}" if tag else ""

    samples = max(1, samples)
    interval = max(1, interval)
    prev_buses = load_prev_buses(out_dir)
    weather = fetch_isparta_weather() if customer_id == 4 else None
    if weather is not None:
        print(
            f"[weather] temp={weather.get('temp')}C rain={weather.get('rain')}mm "
            f"snow={weather.get('snow')}cm code={weather.get('code')}"
        )

    if customer_id == 4 and write_history:
        here_key = os.environ.get("HERE_API_KEY", "").strip()
        if here_key:
            sync_here_traffic(
                history_dir, here_key, min_interval_sec=here_interval, source_tag=tag
            )
        tomtom_key = os.environ.get("TOMTOM_API_KEY", "").strip()
        if tomtom_key:
            sync_tomtom_traffic(
                history_dir, tomtom_key, min_interval_sec=tomtom_interval, source_tag=tag
            )

    _, _, tr_date, _, start_tr = now_timestamps()
    run_stamp = start_tr.strftime("%H-%M-%S")
    run_hist_file = history_dir / tr_date / f"{run_stamp}{tag_suffix}.jsonl.gz"
    run_history_records: list[dict[str, Any]] = []

    fallback_index: dict[str, dict[str, Any]] | None = None
    any_ok = False

    for idx in range(samples):
        loop_start = time.monotonic()
        if samples > 1:
            print(f"[live] sample {idx + 1}/{samples} (interval={interval}s)")
        rc, fallback_index = sync_live_once(
            customer_id=customer_id,
            route_spec=route_spec,
            out_dir=out_dir,
            history_dir=history_dir,
            run_hist_file=run_hist_file,
            run_history_records=run_history_records,
            static_data=static_data,
            prev_buses=prev_buses,
            fallback_index=fallback_index,
            samples_in_run=samples,
            sample_interval_sec=interval,
            write_history=write_history,
            ignore_schedule=ignore_schedule,
            weather=weather,
        )
        if rc == 0:
            any_ok = True
        if idx + 1 < samples:
            elapsed = time.monotonic() - loop_start
            sleep_for = max(1.0, interval - elapsed)
            time.sleep(sleep_for)

    return 0 if any_ok else 1


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Sync Isparta bus static cache, all stops, announcements, and live locations."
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
        default="ALL",
        help="Comma-separated route numbers or ALL (default: ALL).",
    )
    parser.add_argument(
        "--samples",
        type=int,
        default=1,
        help="Number of live snapshots to collect per run (default: 1).",
    )
    parser.add_argument(
        "--interval",
        type=int,
        default=60,
        help="Seconds between live samples when --samples > 1 (default: 60).",
    )
    parser.add_argument(
        "--no-history",
        action="store_true",
        help="Do not append live snapshots to history JSONL.",
    )
    parser.add_argument(
        "--history-dir",
        type=str,
        default="",
        help="Directory for gzipped JSONL history (default: <out-dir>/history).",
    )
    parser.add_argument(
        "--here-interval",
        type=int,
        default=1200,
        help="Minimum seconds between HERE Traffic API calls (default: 1200).",
    )
    parser.add_argument(
        "--tomtom-interval",
        type=int,
        default=600,
        help="Minimum seconds between TomTom Traffic API calls (default: 600).",
    )
    parser.add_argument(
        "--source-tag",
        type=str,
        default="",
        help="Optional suffix tag (e.g. pc, gha) for conflict-free parallel filenames.",
    )
    parser.add_argument(
        "--allow-bus-unreachable",
        action="store_true",
        help="Fast-probe Kentekspress (5s); if unreachable, skip bus polling cleanly (exit 0).",
    )
    parser.add_argument(
        "--ignore-schedule",
        action="store_true",
        help="Poll all routes even when outside their timetable window.",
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
    out_dir = Path(args.out_dir)
    history_dir = Path(args.history_dir) if args.history_dir.strip() else (out_dir / "history")
    write_history = not args.no_history
    source_tag = sanitize_source_tag(args.source_tag)
    static_data: dict[str, Any] | None = None

    if args.allow_bus_unreachable:
        if not probe_kentekspress(args.customer_id, timeout=5.0):
            print(
                "[probe] Kentekspress unreachable from this host (5s timeout); "
                "skipping bus sync cleanly."
            )
            if args.mode in ("live", "both") and args.customer_id == 4 and write_history:
                here_key = os.environ.get("HERE_API_KEY", "").strip()
                tomtom_key = os.environ.get("TOMTOM_API_KEY", "").strip()
                if here_key or tomtom_key:
                    ensure_history_schema(history_dir)
                if here_key:
                    sync_here_traffic(
                        history_dir,
                        here_key,
                        min_interval_sec=args.here_interval,
                        source_tag=source_tag,
                    )
                if tomtom_key:
                    sync_tomtom_traffic(
                        history_dir,
                        tomtom_key,
                        min_interval_sec=args.tomtom_interval,
                        source_tag=source_tag,
                    )
            return 0

    if args.mode in ("static", "both"):
        static_data = sync_static(
            args.customer_id,
            args.routes,
            out_dir,
            history_dir,
            write_history=write_history,
        )

    if args.mode in ("live", "both"):
        return sync_live(
            customer_id=args.customer_id,
            route_spec=args.routes,
            out_dir=out_dir,
            history_dir=history_dir,
            static_data=static_data,
            samples=args.samples,
            interval=args.interval,
            write_history=write_history,
            ignore_schedule=args.ignore_schedule,
            here_interval=args.here_interval,
            tomtom_interval=args.tomtom_interval,
            source_tag=source_tag,
        )

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
