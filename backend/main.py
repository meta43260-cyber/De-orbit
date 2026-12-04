"""
Thai Re-entry Predictor v5.0 — Cloud API
Hybrid model: SGP4 entry-interface estimate + MSISE-00 atmospheric flight.
This is an educational/research prototype, not an operational re-entry forecast.
"""
from __future__ import annotations

import math
import json
import csv
import io
import os
import socket
import ssl
import urllib.error
import urllib.request
import time
from datetime import datetime, timedelta, timezone
from typing import Optional

import numpy as np
import pymsis
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field
from sgp4.api import Satrec, SGP4_ERRORS, jday, WGS72
from sgp4.omm import initialize as initialize_omm
from sgp4.exporter import export_tle

APP_VERSION = "5.2.0-unified-tle-omm-alpha"
MU = 3.986004418e14          # m^3/s^2
RE = 6378137.0               # WGS-84 equatorial radius, m
J2 = 1.08262668e-3
EARTH_OMEGA = 7.2921150e-5   # rad/s
WGS84_F = 1.0 / 298.257223563
WGS84_E2 = WGS84_F * (2.0 - WGS84_F)
ENTRY_ALT_DEFAULT_KM = 120.0
MSIS_VERSION = 0             # NRLMSISE-00 (not MSIS 2.x)

app = FastAPI(
    title="Thai Re-entry Predictor API",
    version=APP_VERSION,
    description="Cloud computation API for the Thai Re-entry Predictor v5.0 prototype.",
)

origins = os.getenv("ALLOWED_ORIGINS", "*")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"] if origins.strip() == "*" else [x.strip() for x in origins.split(",") if x.strip()],
    allow_credentials=False,
    allow_methods=["GET", "POST", "DELETE"],
    allow_headers=["*"],
)



# DE-ORBIT cloud history storage. Credentials stay on the backend (Render env vars).
def _supabase_config():
    base = os.getenv("SUPABASE_URL", "").strip().rstrip("/")
    # Accept either the Supabase project URL or a URL that already ends in /rest/v1.
    # The REST prefix is added by _supabase_request, so avoid duplicating it.
    if base.lower().endswith("/rest/v1"):
        base = base[:-len("/rest/v1")].rstrip("/")
    key = os.getenv("SUPABASE_SERVICE_ROLE_KEY", "").strip()
    if not base or not key:
        raise HTTPException(status_code=503, detail="ยังไม่ได้ตั้งค่า Supabase สำหรับ DE-ORBIT บน Backend")
    return base, key


def _supabase_request(method: str, path: str, payload=None, prefer: str = "return=minimal"):
    base, key = _supabase_config()
    url = base + "/rest/v1/" + path.lstrip("/")
    body = None if payload is None else json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = {"apikey": key, "Authorization": "Bearer " + key,
               "Accept": "application/json", "Content-Type": "application/json",
               "Prefer": prefer}
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=20) as response:
            raw = response.read().decode("utf-8", errors="replace")
            return raw, dict(response.headers.items())
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[:500]
        raise HTTPException(status_code=503, detail="Supabase DE-ORBIT: " + detail) from exc
    except Exception as exc:
        raise HTTPException(status_code=503, detail="เชื่อมต่อ Supabase DE-ORBIT ไม่สำเร็จ: " + str(exc)[:240]) from exc


def _persist_omm_snapshot(result: dict):
    captured = datetime.now(timezone.utc).isoformat()
    catalog = {"norad_id": result["catalog_id"], "object_name": result["name"],
               "last_seen_at": captured}
    _supabase_request("POST", "satellite_catalog?on_conflict=norad_id", catalog,
                      "resolution=merge-duplicates,return=minimal")
    snapshot = {"norad_id": result["catalog_id"], "object_name": result["name"],
                "epoch_utc": result["epoch_utc"], "captured_at_utc": captured,
                "source": result.get("source", "Unknown"),
                "source_url": result.get("source_url", ""),
                "omm_fields": result["omm_fields"], "raw_response": result}
    _supabase_request("POST", "omm_snapshots", snapshot, "return=minimal")


class AtmosphereRequest(BaseModel):
    time_utc: datetime
    latitude_deg: float = Field(ge=-90, le=90)
    longitude_deg: float = Field(ge=-180, le=180)
    altitude_km: float = Field(ge=0, le=1000)
    f107_sfu: float = Field(default=150.0, ge=50, le=400)
    f107a_sfu: float = Field(default=150.0, ge=50, le=400)
    ap: float = Field(default=15.0, ge=0, le=400)


class SimulationRequest(BaseModel):
    tle_line1: Optional[str] = None
    tle_line2: Optional[str] = None
    omm_fields: Optional[dict] = None
    start_time_utc: datetime
    entry_time_utc: Optional[datetime] = None
    entry_altitude_km: float = Field(default=ENTRY_ALT_DEFAULT_KM, ge=80, le=150)
    max_search_hours: float = Field(default=168.0, ge=1, le=720)
    max_simulation_seconds: int = Field(default=1800, ge=60, le=3600)
    sample_interval_s: float = Field(default=2.0, ge=0.5, le=30)
    mass_kg: float = Field(gt=0, le=100000)
    reference_area_m2: float = Field(gt=0, le=1000)
    drag_coefficient: float = Field(default=2.2, ge=0.1, le=5.0)
    nose_radius_m: float = Field(default=0.5, gt=0.001, le=20)
    f107_sfu: float = Field(default=150.0, ge=50, le=400)
    f107a_sfu: float = Field(default=150.0, ge=50, le=400)
    ap: float = Field(default=15.0, ge=0, le=400)


def as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def tle_checksum_ok(line: str) -> bool:
    line = line.rstrip()
    if len(line) < 69:
        return False
    total = 0
    for char in line[:68]:
        if char.isdigit():
            total += int(char)
        elif char == "-":
            total += 1
    try:
        return total % 10 == int(line[68])
    except ValueError:
        return False


def make_satrec(line1: str, line2: str) -> Satrec:
    l1, l2 = line1.strip(), line2.strip()
    if not l1.startswith("1 ") or not l2.startswith("2 "):
        raise HTTPException(status_code=422, detail="TLE ต้องประกอบด้วยบรรทัด 1 และ 2")
    if not tle_checksum_ok(l1) or not tle_checksum_ok(l2):
        raise HTTPException(status_code=422, detail="TLE checksum ไม่ถูกต้อง")
    try:
        return Satrec.twoline2rv(l1, l2, WGS72)
    except Exception as exc:
        raise HTTPException(status_code=422, detail=f"อ่าน TLE ไม่สำเร็จ: {exc}") from exc


def make_satrec_from_request(req: SimulationRequest) -> Satrec:
    if req.omm_fields:
        try:
            fields = {str(k).upper(): v for k, v in req.omm_fields.items()}
            required = ("NORAD_CAT_ID", "EPOCH", "MEAN_MOTION", "ECCENTRICITY", "INCLINATION",
                        "RA_OF_ASC_NODE", "ARG_OF_PERICENTER", "MEAN_ANOMALY")
            missing = [key for key in required if fields.get(key) in (None, "")]
            if missing:
                raise ValueError("OMM fields missing: " + ", ".join(missing))
            fields.setdefault("OBJECT_ID", "0000-000A")
            fields.setdefault("CLASSIFICATION_TYPE", "U")
            fields.setdefault("EPHEMERIS_TYPE", 0)
            fields.setdefault("ELEMENT_SET_NO", 0)
            fields.setdefault("REV_AT_EPOCH", 0)
            fields.setdefault("BSTAR", 0.0)
            fields.setdefault("MEAN_MOTION_DOT", 0.0)
            fields.setdefault("MEAN_MOTION_DDOT", 0.0)
            sat = Satrec()
            initialize_omm(sat, fields)
            if sat.error:
                raise ValueError(SGP4_ERRORS.get(sat.error, "SGP4 OMM initialization error"))
            return sat
        except Exception as exc:
            raise HTTPException(status_code=422, detail=f"อ่าน OMM ไม่สำเร็จ: {exc}") from exc
    if req.tle_line1 and req.tle_line2:
        return make_satrec(req.tle_line1, req.tle_line2)
    raise HTTPException(status_code=422, detail="ต้องส่งข้อมูล TLE หรือ OMM อย่างใดอย่างหนึ่ง")


def julian_parts(when: datetime) -> tuple[float, float]:
    dt = as_utc(when)
    sec = dt.second + dt.microsecond / 1_000_000.0
    return jday(dt.year, dt.month, dt.day, dt.hour, dt.minute, sec)


def gmst_rad(when: datetime) -> float:
    jd, fr = julian_parts(when)
    jd_full = jd + fr
    t = (jd_full - 2451545.0) / 36525.0
    deg = (
        280.46061837
        + 360.98564736629 * (jd_full - 2451545.0)
        + 0.000387933 * t * t
        - (t * t * t) / 38710000.0
    )
    return math.radians(deg % 360.0)


def teme_to_ecef(r_teme_m: np.ndarray, when: datetime) -> np.ndarray:
    theta = gmst_rad(when)
    c, s = math.cos(theta), math.sin(theta)
    x, y, z = r_teme_m
    return np.array([c * x + s * y, -s * x + c * y, z], dtype=float)


def ecef_to_geodetic(ecef_m: np.ndarray) -> tuple[float, float, float]:
    x, y, z = [float(v) for v in ecef_m]
    lon = math.atan2(y, x)
    p = math.hypot(x, y)
    if p < 1e-8:
        lat = math.copysign(math.pi / 2.0, z)
        alt = abs(z) - RE * (1.0 - WGS84_F)
        return math.degrees(lat), math.degrees(lon), alt / 1000.0

    lat = math.atan2(z, p * (1.0 - WGS84_E2))
    alt = 0.0
    for _ in range(8):
        sin_lat = math.sin(lat)
        n = RE / math.sqrt(1.0 - WGS84_E2 * sin_lat * sin_lat)
        cos_lat = math.cos(lat)
        alt = p / max(abs(cos_lat), 1e-12) - n
        denom = p * (1.0 - WGS84_E2 * n / (n + alt))
        lat = math.atan2(z, denom)
    return math.degrees(lat), math.degrees(lon), alt / 1000.0


def propagate_tle(sat: Satrec, when: datetime) -> tuple[np.ndarray, np.ndarray, tuple[float, float, float]]:
    jd, fr = julian_parts(when)
    error, position_km, velocity_km_s = sat.sgp4(jd, fr)
    if error:
        message = SGP4_ERRORS.get(error, "SGP4 propagation error")
        raise HTTPException(status_code=422, detail=f"SGP4: {message}")
    r = np.asarray(position_km, dtype=float) * 1000.0
    v = np.asarray(velocity_km_s, dtype=float) * 1000.0
    lat, lon, alt_km = ecef_to_geodetic(teme_to_ecef(r, when))
    return r, v, (lat, lon, alt_km)


def find_entry_state(req: SimulationRequest, sat: Satrec):
    start = as_utc(req.start_time_utc)
    target = req.entry_altitude_km
    if req.entry_time_utc is not None:
        entry_time = as_utc(req.entry_time_utc)
        r, v, geo = propagate_tle(sat, entry_time)
        if not (70.0 <= geo[2] <= 180.0):
            raise HTTPException(
                status_code=422,
                detail=f"TLE ณ entry_time อยู่ที่ {geo[2]:.1f} km; ต้องอยู่ในช่วง 70–180 km เพื่อเริ่มจำลอง",
            )
        if float(np.dot(r, v)) >= 0.0:
            raise HTTPException(status_code=422, detail="สถานะ ณ entry_time ไม่ได้กำลังลดระดับลง")
        return entry_time, r, v, geo, "user_supplied_entry_time"

    prev_time = start
    prev = propagate_tle(sat, prev_time)
    prev_alt = prev[2][2]
    if 70.0 <= prev_alt <= 180.0:
        if float(np.dot(prev[0], prev[1])) >= 0.0:
            raise HTTPException(status_code=422, detail="วัตถุอยู่ในช่วงความสูง Re-entry แต่กำลังไต่ระดับขึ้น ไม่ใช่ขาลง")
        return prev_time, prev[0], prev[1], prev[2], "start_state_already_in_entry_region"
    if prev_alt < 70.0:
        raise HTTPException(status_code=422, detail="วัตถุต่ำกว่า 70 km แล้ว; ไม่สามารถเริ่มจาก entry interface ได้")

    search_seconds = int(req.max_search_hours * 3600)
    step_seconds = 60
    elapsed = 0
    while elapsed < search_seconds:
        elapsed = min(elapsed + step_seconds, search_seconds)
        current_time = start + timedelta(seconds=elapsed)
        current = propagate_tle(sat, current_time)
        current_alt = current[2][2]
        if prev_alt > target and current_alt <= target:
            lo, hi = elapsed - step_seconds, elapsed
            # Refine the crossing time without assuming a straight ground track.
            for _ in range(18):
                mid = (lo + hi) / 2.0
                mid_state = propagate_tle(sat, start + timedelta(seconds=mid))
                if mid_state[2][2] > target:
                    lo = mid
                else:
                    hi = mid
            entry_time = start + timedelta(seconds=(lo + hi) / 2.0)
            r, v, geo = propagate_tle(sat, entry_time)
            return entry_time, r, v, geo, "sgp4_predicted_entry_interface"
        prev_time, prev, prev_alt = current_time, current, current_alt

    raise HTTPException(
        status_code=422,
        detail=f"ไม่พบการผ่านระดับ {target:.0f} km ภายใน {req.max_search_hours:g} ชั่วโมงจาก TLE ชุดนี้",
    )


def msis_density(when: datetime, lat: float, lon: float, alt_km: float, req) -> tuple[float, float]:
    # Explicit solar/geomagnetic inputs avoid hidden assumptions about future index data.
    dt = as_utc(when).replace(tzinfo=None)
    dates = np.array([np.datetime64(dt.isoformat())])
    output = pymsis.calculate(
        dates,
        np.array([lon]),
        np.array([lat]),
        np.array([max(0.1, min(1000.0, alt_km))]),
        f107s=np.array([req.f107_sfu]),
        f107as=np.array([req.f107a_sfu]),
        aps=np.array([req.ap]),
        version=MSIS_VERSION,
    )
    flat = np.asarray(output).reshape(-1, 11)[0]
    return max(0.0, float(flat[0])), float(flat[10])


def gravity_j2(r: np.ndarray) -> np.ndarray:
    x, y, z = r
    r2 = float(np.dot(r, r))
    radius = math.sqrt(r2)
    base = -MU / (radius ** 3) * r
    z2_r2 = (z * z) / r2
    factor = 1.5 * J2 * MU * RE * RE / (radius ** 5)
    perturb = factor * np.array([
        x * (5.0 * z2_r2 - 1.0),
        y * (5.0 * z2_r2 - 1.0),
        z * (5.0 * z2_r2 - 3.0),
    ])
    return base + perturb


def state_diagnostics(when: datetime, y: np.ndarray, req):
    r, v = y[:3], y[3:]
    lat, lon, alt_km = ecef_to_geodetic(teme_to_ecef(r, when))
    rho, temp = msis_density(when, lat, lon, alt_km, req)
    v_atm = np.cross(np.array([0.0, 0.0, EARTH_OMEGA]), r)
    v_rel = v - v_atm
    speed_rel = float(np.linalg.norm(v_rel))
    drag_acc = -0.5 * rho * req.drag_coefficient * req.reference_area_m2 / req.mass_kg * speed_rel * v_rel
    decel = float(np.linalg.norm(drag_acc))
    q_dyn = 0.5 * rho * speed_rel * speed_rel
    heat_flux = 1.83e-4 * math.sqrt(max(rho, 0.0) / req.nose_radius_m) * speed_rel ** 3
    return {
        "latitude_deg": lat,
        "longitude_deg": lon,
        "altitude_km": alt_km,
        "speed_inertial_km_s": float(np.linalg.norm(v)) / 1000.0,
        "speed_relative_km_s": speed_rel / 1000.0,
        "density_kg_m3": rho,
        "temperature_K": temp,
        "dynamic_pressure_Pa": q_dyn,
        "drag_deceleration_m_s2": decel,
        "convective_heat_flux_W_m2": heat_flux,
        "drag_acceleration_m_s2": drag_acc.tolist(),
    }


def acceleration(when: datetime, y: np.ndarray, req):
    r, v = y[:3], y[3:]
    diag = state_diagnostics(when, y, req)
    drag = np.asarray(diag["drag_acceleration_m_s2"], dtype=float)
    return np.concatenate((v, gravity_j2(r) + drag)), diag


def choose_step(alt_km: float) -> float:
    if alt_km > 105.0:
        return 1.0
    if alt_km > 85.0:
        return 0.25
    if alt_km > 60.0:
        return 0.05
    return 0.02


def simulate_entry(req: SimulationRequest):
    sat = make_satrec_from_request(req)
    entry_time, r0, v0, entry_geo, entry_source = find_entry_state(req, sat)
    y = np.concatenate((r0, v0))
    t = 0.0
    points = []
    last_saved = -1e9
    impact = False
    status = "time_limit"
    steps = 0
    max_steps = 25000
    current_time = entry_time
    _, last_diag = acceleration(current_time, y, req)

    while t < req.max_simulation_seconds and steps < max_steps:
        alt = last_diag["altitude_km"]
        dt = min(choose_step(alt), req.max_simulation_seconds - t)

        # Explicit midpoint (RK2) with density recomputed at the midpoint.
        k1, _ = acceleration(current_time, y, req)
        y_mid = y + 0.5 * dt * k1
        mid_time = current_time + timedelta(seconds=0.5 * dt)
        k2, mid_diag = acceleration(mid_time, y_mid, req)
        y_new = y + dt * k2
        next_time = current_time + timedelta(seconds=dt)
        _, next_diag = acceleration(next_time, y_new, req)

        if next_diag["altitude_km"] <= 0.0:
            h0 = max(0.0, last_diag["altitude_km"])
            h1 = next_diag["altitude_km"]
            frac = h0 / max(h0 - h1, 1e-9)
            y = y + frac * (y_new - y)
            t += frac * dt
            current_time = current_time + timedelta(seconds=frac * dt)
            _, last_diag = acceleration(current_time, y, req)
            last_diag["altitude_km"] = 0.0
            impact = True
            status = "ground_intersection"
            steps += 1
            break

        y = y_new
        t += dt
        current_time = next_time
        last_diag = next_diag
        steps += 1

        if t - last_saved >= req.sample_interval_s or steps == 1:
            points.append({
                "elapsed_s": round(t, 3),
                "time_utc": current_time.isoformat(),
                **{k: round(v, 8) if isinstance(v, float) else v for k, v in last_diag.items() if k != "drag_acceleration_m_s2"},
            })
            last_saved = t

    if steps >= max_steps:
        status = "step_limit"
    if not impact and t >= req.max_simulation_seconds:
        status = "time_limit"

    if not points or (impact and points[-1].get("elapsed_s") != round(t, 3)):
        points.append({
            "elapsed_s": round(t, 3),
            "time_utc": current_time.isoformat(),
            **{k: round(v, 8) if isinstance(v, float) else v for k, v in last_diag.items() if k != "drag_acceleration_m_s2"},
        })

    peak_q = max((p["dynamic_pressure_Pa"] for p in points), default=0.0)
    peak_heat = max((p["convective_heat_flux_W_m2"] for p in points), default=0.0)
    peak_decel = max((p["drag_deceleration_m_s2"] for p in points), default=0.0)

    return {
        "api_version": APP_VERSION,
        "model": {
            "orbit_initialization": "SGP4 / TEME",
            "atmosphere": "NRLMSISE-00 (pymsis version=0)",
            "dynamics": "Earth gravity + J2 + aerodynamic drag",
            "integration": "explicit midpoint RK2 with altitude-dependent step",
            "atmosphere_rotation": "rigid co-rotation; winds omitted",
            "mass_model": "constant mass and reference area; ablation/fragmentation not included",
            "heating_model": "Sutton-Graves convective estimate; not a thermal-survival solver",
        },
        "entry_interface": {
            "source": entry_source,
            "time_utc": entry_time.isoformat(),
            "latitude_deg": entry_geo[0],
            "longitude_deg": entry_geo[1],
            "altitude_km": entry_geo[2],
            "velocity_km_s": float(np.linalg.norm(v0)) / 1000.0,
        },
        "inputs": {
            "mass_kg": req.mass_kg,
            "reference_area_m2": req.reference_area_m2,
            "drag_coefficient": req.drag_coefficient,
            "nose_radius_m": req.nose_radius_m,
            "f107_sfu": req.f107_sfu,
            "f107a_sfu": req.f107a_sfu,
            "ap": req.ap,
            "solar_geomagnetic_inputs": "user/default scenario values; not fetched live",
        },
        "status": status,
        "impact": impact,
        "elapsed_simulation_s": round(t, 3),
        "steps": steps,
        "peak_dynamic_pressure_Pa": peak_q,
        "peak_convective_heat_flux_W_m2": peak_heat,
        "peak_drag_deceleration_m_s2": peak_decel,
        "track": points,
        "limitations": [
            "Entry-interface time and state are initialized from the supplied TLE using SGP4.",
            "TLE propagation uncertainty is not removed by the atmospheric integration.",
            "The atmosphere is assumed to co-rotate with Earth; neutral winds are omitted.",
            "Mass, area and drag coefficient are held constant; breakup, ablation and debris clouds are not modeled.",
            "The result is a scenario simulation, not an operational prediction or certified impact point.",
        ],
    }


@app.get("/")
def root():
    return {"name": "Thai Re-entry Predictor API", "version": APP_VERSION, "docs": "/docs", "health": "/health"}


@app.get("/health")
def health():
    return {"status": "ok", "version": APP_VERSION, "atmosphere_model": "NRLMSISE-00"}


# In-memory cache: CelesTrak asks clients not to poll GP data more often than every 2 hours.
_TLE_SOURCE_CACHE: dict[int, tuple[float, dict]] = {}
_TLE_CACHE_TTL_SECONDS = 7200


def _tle_epoch(line1: str) -> datetime:
    if len(line1) < 32:
        raise ValueError("TLE line 1 is too short to contain an Epoch")
    field = line1[18:32]
    yy = int(field[:2])
    year = 1900 + yy if yy >= 57 else 2000 + yy
    day_of_year = float(field[2:])
    if not 1.0 <= day_of_year < 367.0:
        raise ValueError("TLE Epoch day is outside its valid range")
    return datetime(year, 1, 1, tzinfo=timezone.utc) + timedelta(days=day_of_year - 1)


def _parse_tle_text(raw: str, norad_id: int) -> tuple[str, str, str]:
    lines = [line.strip() for line in raw.splitlines() if line.strip()]
    for i, line in enumerate(lines):
        if line.startswith("1 ") and i + 1 < len(lines) and lines[i + 1].startswith("2 "):
            l1, l2 = line, lines[i + 1]
            if len(l1) < 69 or len(l2) < 69:
                continue
            try:
                id1, id2 = int(l1[2:7]), int(l2[2:7])
            except ValueError:
                continue
            if id1 == norad_id and id2 == norad_id:
                if not tle_checksum_ok(l1) or not tle_checksum_ok(l2):
                    raise ValueError("TLE checksum mismatch")
                name = lines[i - 1] if i > 0 and not lines[i - 1].startswith(("1 ", "2 ")) else f"NORAD {norad_id}"
                _tle_epoch(l1)
                return name, l1, l2
    raise ValueError(f"No valid 2-line element set for NORAD {norad_id}")


def _fetch_tle_candidate(url: str, source: str, norad_id: int, headers: dict) -> dict:
    request = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(request, timeout=6) as response:
        raw = response.read().decode("utf-8", errors="replace")
    name, line1, line2 = _parse_tle_text(raw, norad_id)
    epoch = _tle_epoch(line1)
    return {
        "norad_id": norad_id, "name": name, "line1": line1, "line2": line2,
        "epoch_utc": epoch.isoformat(), "epoch_timestamp": epoch.timestamp(),
        "source": source, "source_url": url, "validation": "passed",
    }


@app.get("/api/v1/tle/{norad_id}")
def get_latest_tle(norad_id: int):
    """Compare available public GP/SupGP TLE feeds and select the newest valid Epoch."""
    if not 1 <= norad_id <= 99999:
        raise HTTPException(
            status_code=422,
            detail="TLE แบบ 2-line รองรับ NORAD ID 1–99999 เท่านั้น; วัตถุที่มี Catalog ID 6 หลักต้องใช้ OMM/JSON",
        )

    now = time.time()
    cached = _TLE_SOURCE_CACHE.get(norad_id)
    if cached and now - cached[0] < _TLE_CACHE_TTL_SECONDS:
        result = dict(cached[1])
        result["cache"] = {"hit": True, "age_seconds": round(now - cached[0]), "ttl_seconds": _TLE_CACHE_TTL_SECONDS}
        return result

    headers = {"User-Agent": "Thai-Reentry-Predictor/5.1 (educational research tool)"}
    source_specs = [
        ("CelesTrak GP", f"https://celestrak.org/NORAD/elements/gp.php?CATNR={norad_id}&FORMAT=tle",
         "CelesTrak data service; primary GP feed"),
        ("CelesTrak SupGP", f"https://celestrak.org/NORAD/elements/supplemental/sup-gp.php?CATNR={norad_id}&FORMAT=tle",
         "CelesTrak supplemental feed; not an independent tracking network"),
    ]
    candidates = []
    source_status = []

    for source, url, relationship in source_specs:
        started = time.monotonic()
        try:
            candidate = _fetch_tle_candidate(url, source, norad_id, headers)
            candidate["relationship"] = relationship
            candidate["latency_ms"] = round((time.monotonic() - started) * 1000)
            candidates.append(candidate)
            source_status.append({
                "source": source, "status": "ok", "epoch_utc": candidate["epoch_utc"],
                "latency_ms": candidate["latency_ms"], "relationship": relationship,
            })
        except urllib.error.HTTPError as exc:
            source_status.append({"source": source, "status": "error", "error": f"HTTP {exc.code}",
                                  "latency_ms": round((time.monotonic() - started) * 1000),
                                  "relationship": relationship})
        except Exception as exc:
            source_status.append({"source": source, "status": "error", "error": str(exc)[:240],
                                  "latency_ms": round((time.monotonic() - started) * 1000),
                                  "relationship": relationship})

    mirror_url = f"https://tle.ivanstanojevic.me/api/tle/{norad_id}"
    started = time.monotonic()
    mirror_relationship = "Community mirror; documented as CelesTrak-derived, not an independent tracking network"
    try:
        request = urllib.request.Request(mirror_url, headers=headers)
        with urllib.request.urlopen(request, timeout=6) as response:
            payload = json.loads(response.read().decode("utf-8", errors="replace"))
        returned_id = int(payload.get("satelliteId", payload.get("satellite_id", norad_id)))
        if returned_id != norad_id:
            raise ValueError(f"Mirror returned NORAD ID {returned_id}, expected {norad_id}")
        name = str(payload.get("name") or f"NORAD {norad_id}")
        line1, line2 = str(payload.get("line1") or "").strip(), str(payload.get("line2") or "").strip()
        if not tle_checksum_ok(line1) or not tle_checksum_ok(line2):
            raise ValueError("Mirror TLE checksum mismatch")
        if int(line1[2:7]) != norad_id or int(line2[2:7]) != norad_id:
            raise ValueError("Mirror TLE catalog number mismatch")
        epoch = _tle_epoch(line1)
        candidates.append({
            "norad_id": norad_id, "name": name, "line1": line1, "line2": line2,
            "epoch_utc": epoch.isoformat(), "epoch_timestamp": epoch.timestamp(),
            "source": "TLE API mirror", "source_url": mirror_url, "validation": "passed",
            "relationship": mirror_relationship,
            "latency_ms": round((time.monotonic() - started) * 1000),
        })
        source_status.append({"source": "TLE API mirror", "status": "ok", "epoch_utc": epoch.isoformat(),
                              "latency_ms": round((time.monotonic() - started) * 1000),
                              "relationship": mirror_relationship})
    except urllib.error.HTTPError as exc:
        source_status.append({"source": "TLE API mirror", "status": "error", "error": f"HTTP {exc.code}",
                              "latency_ms": round((time.monotonic() - started) * 1000),
                              "relationship": mirror_relationship})
    except Exception as exc:
        source_status.append({"source": "TLE API mirror", "status": "error", "error": str(exc)[:240],
                              "latency_ms": round((time.monotonic() - started) * 1000),
                              "relationship": mirror_relationship})

    if not candidates:
        raise HTTPException(status_code=503, detail={
            "message": f"ไม่พบ TLE ที่ผ่านการตรวจสอบสำหรับ NORAD {norad_id}",
            "sources_checked": source_status,
        })

    candidates.sort(key=lambda item: item["epoch_timestamp"], reverse=True)
    selected = candidates[0]
    fetched_at = datetime.now(timezone.utc).isoformat()
    age_hours = (datetime.now(timezone.utc) - _tle_epoch(selected["line1"])).total_seconds() / 3600.0
    result = {
        "norad_id": norad_id, "name": selected["name"],
        "line1": selected["line1"], "line2": selected["line2"],
        "epoch_utc": selected["epoch_utc"], "source": selected["source"],
        "source_url": selected["source_url"], "fetched_at_utc": fetched_at,
        "selected_source": selected["source"],
        "selection_method": "newest_valid_epoch",
        "epoch_age_hours": round(age_hours, 2),
        "freshness": "stale_over_72h" if age_hours > 72 else "stale_over_24h" if age_hours > 24 else "under_24h",
        "candidates": [
            {k: v for k, v in item.items() if k != "epoch_timestamp"}
            for item in candidates
        ],
        "sources_checked": source_status,
        "source_independence_note": "These feeds are not three independent tracking networks. CelesTrak GP and SupGP are CelesTrak products; the community mirror is CelesTrak-derived.",
        "cache": {"hit": False, "ttl_seconds": _TLE_CACHE_TTL_SECONDS},
    }
    _TLE_SOURCE_CACHE[norad_id] = (now, result)
    return result



# OMM catalog feed: accepts five- and six-digit catalog IDs and preserves full OMM fields.
_OMM_SOURCE_CACHE: dict[int, tuple[float, dict]] = {}
_CELESTRAK_DIAGNOSTIC_CACHE: tuple[float, dict] | None = None
_CELESTRAK_DIAGNOSTIC_TTL_SECONDS = 900


def _network_error_kind(exc: Exception) -> str:
    """Classify transport failures without exposing credentials or environment values."""
    reason = exc.reason if isinstance(exc, urllib.error.URLError) else exc
    if isinstance(reason, socket.gaierror):
        return "dns"
    if isinstance(reason, (TimeoutError, socket.timeout)):
        return "timeout"
    if isinstance(reason, ValueError):
        return "validation_error"
    if isinstance(reason, ssl.SSLError):
        return "tls"
    if isinstance(reason, ConnectionRefusedError):
        return "connection_refused"
    if isinstance(reason, (ConnectionResetError, BrokenPipeError)):
        return "connection_reset"
    return "network_error"


def _probe_transport(host: str) -> dict:
    """Check DNS, TCP/443 and TLS independently; return only non-sensitive diagnostics."""
    result = {
        "host": host,
        "dns": {"status": "error", "latency_ms": None},
        "tcp": {"status": "not_run", "latency_ms": None},
        "tls": {"status": "not_run", "latency_ms": None},
    }
    started = time.monotonic()
    try:
        addresses = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
        result["dns"] = {
            "status": "ok",
            "latency_ms": round((time.monotonic() - started) * 1000),
            "address_count": len(addresses),
            "addresses": list(dict.fromkeys(item[4][0] for item in addresses))[:8],
        }
    except Exception as exc:
        result["dns"].update({"error_kind": _network_error_kind(exc), "error": str(exc)[:200],
                              "latency_ms": round((time.monotonic() - started) * 1000)})
        return result

    family, socktype, proto, _, sockaddr = addresses[0]
    raw_sock = None
    try:
        started = time.monotonic()
        raw_sock = socket.socket(family, socktype, proto)
        raw_sock.settimeout(5)
        raw_sock.connect(sockaddr)
        result["tcp"] = {"status": "ok", "latency_ms": round((time.monotonic() - started) * 1000)}
    except Exception as exc:
        result["tcp"] = {"status": "error", "error_kind": _network_error_kind(exc),
                         "error": str(exc)[:200],
                         "latency_ms": round((time.monotonic() - started) * 1000)}
        if raw_sock:
            raw_sock.close()
        return result

    tls_sock = None
    try:
        started = time.monotonic()
        raw_sock.settimeout(5)
        tls_sock = ssl.create_default_context().wrap_socket(raw_sock, server_hostname=host)
        result["tls"] = {
            "status": "ok",
            "latency_ms": round((time.monotonic() - started) * 1000),
            "protocol": tls_sock.version(),
        }
    except Exception as exc:
        result["tls"] = {"status": "error", "error_kind": _network_error_kind(exc),
                         "error": str(exc)[:200],
                         "latency_ms": round((time.monotonic() - started) * 1000)}
    finally:
        if tls_sock:
            tls_sock.close()
        elif raw_sock:
            raw_sock.close()
    return result


def _probe_http(url: str, headers: dict, max_bytes: int = 4096) -> dict:
    started = time.monotonic()
    result = {"status": "error", "http_status": None, "latency_ms": None}
    try:
        request = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(request, timeout=8) as response:
            body = response.read(max_bytes)
            result.update({
                "status": "ok" if 200 <= response.status < 300 else "http_error",
                "http_status": response.status,
                "content_type": response.headers.get("Content-Type"),
                "bytes_read": len(body),
                "latency_ms": round((time.monotonic() - started) * 1000),
            })
            return result, body
    except urllib.error.HTTPError as exc:
        result.update({"status": "http_error", "http_status": exc.code,
                       "latency_ms": round((time.monotonic() - started) * 1000),
                       "error": f"HTTP {exc.code}"})
        try:
            result["response_excerpt"] = exc.read(300).decode("utf-8", errors="replace")
        except Exception:
            pass
    except Exception as exc:
        result.update({"error_kind": _network_error_kind(exc), "error": str(exc)[:240],
                       "latency_ms": round((time.monotonic() - started) * 1000)})
    return result, b""


@app.get("/api/v1/diagnostics/celestrak")
def diagnose_celestrak(refresh: bool = False):
    """Read-only DNS/TCP/TLS/HTTP diagnostics; refresh=1 bypasses cache; never stores snapshots."""
    global _CELESTRAK_DIAGNOSTIC_CACHE
    now = time.time()
    if (not refresh and _CELESTRAK_DIAGNOSTIC_CACHE
            and now - _CELESTRAK_DIAGNOSTIC_CACHE[0] < _CELESTRAK_DIAGNOSTIC_TTL_SECONDS):
        cached = dict(_CELESTRAK_DIAGNOSTIC_CACHE[1])
        cached["cache"] = {
            "hit": True,
            "age_seconds": round(now - _CELESTRAK_DIAGNOSTIC_CACHE[0]),
            "ttl_seconds": _CELESTRAK_DIAGNOSTIC_TTL_SECONDS,
        }
        return cached

    catalog_id = 25544
    host = "celestrak.org"
    gp_url = f"https://{host}/NORAD/elements/gp.php?CATNR={catalog_id}&FORMAT=CSV"
    supgp_url = f"https://{host}/NORAD/elements/supplemental/sup-gp.php?CATNR={catalog_id}&FORMAT=CSV"
    headers = {
        "User-Agent": "DE-ORBIT/1.0 (read-only connectivity diagnostic)",
        "Accept": "text/csv",
        "Accept-Encoding": "identity",
    }
    result = {
        "diagnostic": "celestrak_gp_csv",
        "checked_at_utc": datetime.now(timezone.utc).isoformat(),
        "catalog_id_tested": catalog_id,
        "status": "error",
        "phases": _probe_transport(host),
        "primary": {
            "source": "CelesTrak GP OMM (CSV)",
            "url": gp_url,
            "latency_ms": None,
            "http_status": None,
            "content_type": None,
            "csv_header_valid": False,
            "omm_record_valid": False,
        },
        "independent_probe": {
            "source": "GitHub API (independent host)",
            "phases": _probe_transport("api.github.com"),
        },
        "supplemental": {
            "source": "CelesTrak SupGP OMM (CSV)",
            "url": supgp_url,
            "tested": False,
            "note": "Not requested. GP and SupGP are products of the same provider, not independent networks.",
        },
        "cors": {
            "configured": True,
            "mode": "wildcard" if os.getenv("ALLOWED_ORIGINS", "*").strip() == "*" else "allowlist",
            "allow_credentials": False,
            "configured_origins": [x.strip() for x in os.getenv("ALLOWED_ORIGINS", "*").split(",") if x.strip()],
        },
        "snapshot_written": False,
        "cache": {"hit": False, "forced_refresh": bool(refresh),
                  "ttl_seconds": _CELESTRAK_DIAGNOSTIC_TTL_SECONDS},
    }

    primary_http, raw = _probe_http(gp_url, headers, 256 * 1024)
    result["primary"].update(primary_http)
    if raw:
        try:
            decoded = raw.decode("utf-8-sig", errors="replace")
            reader = csv.DictReader(io.StringIO(decoded))
            result["primary"]["csv_header_valid"] = bool(
                reader.fieldnames and "NORAD_CAT_ID" in
                {str(name).strip().upper() for name in reader.fieldnames}
            )
            if not result["primary"]["csv_header_valid"]:
                raise ValueError("HTTP response received, but CSV header does not contain NORAD_CAT_ID")
            parsed = _parse_omm_csv(decoded, catalog_id)
            result["primary"]["omm_record_valid"] = parsed.get("validation") == "passed"
            result["primary"]["epoch_utc"] = parsed.get("epoch_utc")
            result["primary"]["object_name"] = parsed.get("name")
            result["status"] = "ok" if result["primary"]["omm_record_valid"] else "error"
        except Exception as exc:
            result["primary"]["error_kind"] = "validation_error"
            result["primary"]["error"] = str(exc)[:240]

    independent_http, _ = _probe_http(
        "https://api.github.com/",
        {"User-Agent": "DE-ORBIT/1.0 (read-only connectivity diagnostic)",
         "Accept": "application/vnd.github+json"},
        512,
    )
    result["independent_probe"]["http"] = independent_http
    result["checked_at_utc"] = datetime.now(timezone.utc).isoformat()
    _CELESTRAK_DIAGNOSTIC_CACHE = (time.time(), result)
    return result

def _parse_omm_payload(raw: str, catalog_id: int) -> dict:
    payload = json.loads(raw)
    records = payload if isinstance(payload, list) else [payload]
    for record in records:
        if not isinstance(record, dict):
            continue
        fields = {str(k).upper(): v for k, v in record.items()}
        raw_id = fields.get("NORAD_CAT_ID", fields.get("NORAD_CATID", fields.get("CATALOG_NUMBER")))
        if raw_id is None or int(raw_id) != catalog_id:
            continue
        required = ("EPOCH", "MEAN_MOTION", "ECCENTRICITY", "INCLINATION",
                    "RA_OF_ASC_NODE", "ARG_OF_PERICENTER", "MEAN_ANOMALY")
        if any(fields.get(k) in (None, "") for k in required):
            continue
        epoch = datetime.fromisoformat(str(fields["EPOCH"]).replace("Z", "+00:00"))
        if epoch.tzinfo is None:
            epoch = epoch.replace(tzinfo=timezone.utc)
        else:
            epoch = epoch.astimezone(timezone.utc)
        numeric = {k: float(fields[k]) for k in required if k != "EPOCH"}
        if not (0 < numeric["MEAN_MOTION"] < 20 and 0 <= numeric["ECCENTRICITY"] < 1
                and 0 <= numeric["INCLINATION"] <= 180):
            raise ValueError("OMM orbital elements are outside accepted ranges")
        fields["NORAD_CAT_ID"] = str(catalog_id)
        fields["EPOCH"] = epoch.isoformat().replace("+00:00", "Z")
        fields.setdefault("OBJECT_ID", "0000-000A")
        fields.setdefault("CLASSIFICATION_TYPE", "U")
        fields.setdefault("EPHEMERIS_TYPE", 0)
        fields.setdefault("ELEMENT_SET_NO", 0)
        fields.setdefault("REV_AT_EPOCH", 0)
        fields.setdefault("BSTAR", 0.0)
        fields.setdefault("MEAN_MOTION_DOT", 0.0)
        fields.setdefault("MEAN_MOTION_DDOT", 0.0)
        sat = Satrec()
        initialize_omm(sat, fields)
        if sat.error:
            raise ValueError(SGP4_ERRORS.get(sat.error, "SGP4 OMM initialization error"))
        tle_lines = None
        if catalog_id <= 99999:
            line1, line2 = export_tle(sat)
            if not tle_checksum_ok(line1) or not tle_checksum_ok(line2):
                raise ValueError("OMM-to-TLE export failed checksum validation")
            tle_lines = {"line1": line1, "line2": line2}
        return {
            "catalog_id": catalog_id,
            "name": str(fields.get("OBJECT_NAME") or fields.get("OBJECT_ID") or f"CATALOG {catalog_id}"),
            "epoch_utc": epoch.isoformat(),
            "epoch_timestamp": epoch.timestamp(),
            "omm_fields": fields,
            "tle_export": tle_lines,
            "validation": "passed",
        }
    raise ValueError(f"No valid OMM record for catalog ID {catalog_id}")


def _parse_omm_csv(raw: str, catalog_id: int) -> dict:
    """Parse CelesTrak CSV while retaining its original OMM field names and values."""
    reader = csv.DictReader(io.StringIO(raw.lstrip("\ufeff")))
    if not reader.fieldnames:
        raise ValueError("CelesTrak CSV response has no header")
    records = [{str(k).strip(): v for k, v in row.items() if k is not None}
               for row in reader]
    return _parse_omm_payload(json.dumps(records), catalog_id)


@app.get("/api/v1/omm/{catalog_id}")
def get_latest_omm(catalog_id: int):
    """Fetch and validate OMM fields from CelesTrak CSV; use SupGP only if GP fails."""
    if not 1 <= catalog_id <= 999999:
        raise HTTPException(status_code=422, detail="Catalog ID ต้องอยู่ในช่วง 1–999999")
    now = time.time()
    cached = _OMM_SOURCE_CACHE.get(catalog_id)
    if cached and now - cached[0] < _TLE_CACHE_TTL_SECONDS:
        result = dict(cached[1])
        result["cache"] = {"hit": True, "age_seconds": round(now - cached[0]), "ttl_seconds": _TLE_CACHE_TTL_SECONDS}
        # A cache hit must not create a duplicate history snapshot.
        return result

    headers = {
        "User-Agent": "Thai-Reentry-Predictor/5.2 (educational research tool)",
        "Accept": "text/csv",
    }
    specs = [
        ("CelesTrak GP OMM (CSV)", f"https://celestrak.org/NORAD/elements/gp.php?CATNR={catalog_id}&FORMAT=CSV",
         "CelesTrak GP CSV/OMM"),
        ("CelesTrak SupGP OMM (CSV)", f"https://celestrak.org/NORAD/elements/supplemental/sup-gp.php?CATNR={catalog_id}&FORMAT=CSV",
         "CelesTrak supplemental; same provider, not an independent tracking network"),
    ]
    candidates, statuses = [], []
    for source, url, relationship in specs:
        started = time.monotonic()
        try:
            request = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(request, timeout=12) as response:
                raw = response.read().decode("utf-8-sig", errors="replace")
            item = _parse_omm_csv(raw, catalog_id)
            item.update({"source": source, "source_url": url, "relationship": relationship,
                         "latency_ms": round((time.monotonic() - started) * 1000)})
            candidates.append(item)
            statuses.append({"source": source, "status": "ok", "epoch_utc": item["epoch_utc"],
                             "latency_ms": item["latency_ms"], "relationship": relationship})
            # GP is the primary feed. Do not query the supplemental feed after success.
            break
        except urllib.error.HTTPError as exc:
            statuses.append({"source": source, "status": "error", "error": f"HTTP {exc.code}",
                             "latency_ms": round((time.monotonic() - started) * 1000),
                             "relationship": relationship})
            # Respect upstream rate-limit/server errors; do not immediately query it again.
            if exc.code in (429, 500, 502, 503, 504):
                break
        except Exception as exc:
            statuses.append({"source": source, "status": "error", "error": str(exc)[:240],
                             "latency_ms": round((time.monotonic() - started) * 1000),
                             "relationship": relationship})

    if not candidates:
        raise HTTPException(status_code=503, detail={
            "message": f"ไม่พบ OMM ที่ผ่านการตรวจสอบสำหรับ Catalog ID {catalog_id}",
            "format_requested": "CSV",
            "sources_checked": statuses,
        })
    selected = candidates[0]
    result = {
        "catalog_id": catalog_id, "norad_id": catalog_id, "format": "OMM",
        "name": selected["name"], "epoch_utc": selected["epoch_utc"],
        "omm_fields": selected["omm_fields"], "tle_export": selected["tle_export"],
        "source": selected["source"], "source_url": selected["source_url"],
        "selected_source": selected["source"], "selection_method": "validated_primary_feed",
        "candidates": [{k: v for k, v in item.items() if k != "epoch_timestamp"} for item in candidates],
        "sources_checked": statuses,
        "source_independence_note": "GP and SupGP are both CelesTrak feeds, not independent tracking networks.",
        "fetched_at_utc": datetime.now(timezone.utc).isoformat(),
        "cache": {"hit": False, "ttl_seconds": _TLE_CACHE_TTL_SECONDS},
    }
    _persist_omm_snapshot(result)
    _OMM_SOURCE_CACHE[catalog_id] = (now, result)
    return result


@app.get("/api/v1/omm-catalog")
def list_omm_catalog():
    raw, _ = _supabase_request("GET", "satellite_catalog?select=norad_id,object_name,first_seen_at,last_seen_at&order=last_seen_at.desc")
    return {"items": json.loads(raw or "[]")}


@app.get("/api/v1/omm/{catalog_id}/history")
def get_omm_history(catalog_id: int, limit: int = 100, offset: int = 0):
    if not 1 <= catalog_id <= 999999:
        raise HTTPException(status_code=422, detail="Catalog ID ต้องอยู่ในช่วง 1–999999")
    if not 1 <= limit <= 500 or offset < 0:
        raise HTTPException(status_code=422, detail="limit ต้องอยู่ระหว่าง 1–500 และ offset ต้องไม่ติดลบ")
    query = (f"omm_snapshots?select=id,norad_id,object_name,epoch_utc,captured_at_utc,source,source_url,omm_fields,raw_response"
             f"&norad_id=eq.{catalog_id}&order=captured_at_utc.desc&limit={limit}&offset={offset}")
    raw, headers = _supabase_request("GET", query, prefer="count=exact")
    content_range = next((v for k, v in headers.items() if k.lower() == "content-range"), "")
    try:
        total = int(content_range.rsplit("/", 1)[1])
    except Exception:
        total = len(json.loads(raw or "[]"))
    items = json.loads(raw or "[]")
    return {"items": items, "total": total, "limit": limit, "offset": offset,
            "has_more": offset + len(items) < total}


@app.delete("/api/v1/omm/catalog/{catalog_id}")
def delete_omm_catalog_item(catalog_id: int):
    if not 1 <= catalog_id <= 999999:
        raise HTTPException(status_code=422, detail="Catalog ID ต้องอยู่ในช่วง 1–999999")
    _supabase_request("DELETE", f"satellite_catalog?norad_id=eq.{catalog_id}")
    return {"deleted": True, "norad_id": catalog_id}

@app.post("/api/v1/atmosphere")
def atmosphere(req: AtmosphereRequest):
    try:
        rho, temp = msis_density(
            as_utc(req.time_utc), req.latitude_deg, req.longitude_deg, req.altitude_km, req
        )
        return {
            "model": "NRLMSISE-00",
            "time_utc": as_utc(req.time_utc).isoformat(),
            "latitude_deg": req.latitude_deg,
            "longitude_deg": req.longitude_deg,
            "altitude_km": req.altitude_km,
            "mass_density_kg_m3": rho,
            "temperature_K": temp,
            "solar_geomagnetic_inputs": {
                "f107_sfu": req.f107_sfu,
                "f107a_sfu": req.f107a_sfu,
                "ap": req.ap,
                "source": "request values / defaults; not live observations",
            },
        }
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=503, detail=f"MSISE-00 calculation failed: {exc}") from exc


@app.post("/api/v1/simulate")
def simulate(req: SimulationRequest):
    try:
        return simulate_entry(req)
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Simulation failed: {exc}") from exc
