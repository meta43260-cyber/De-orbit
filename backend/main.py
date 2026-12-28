"""
Thai Re-entry Predictor v5.0 — Cloud API
Hybrid model: SGP4 entry-interface estimate + MSISE-00 atmospheric flight.
This is an educational/research prototype, not an operational re-entry forecast.
"""
from __future__ import annotations

import math
import json
import os
import http.cookiejar
import threading
import urllib.parse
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

APP_VERSION = "5.5.0-reentry-auto-stop"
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

    # Retry reads once after a transient timeout/network interruption. Never retry
    # writes automatically: a timed-out POST may already have committed in Postgres.
    attempts = 2 if method.upper() in ("GET", "HEAD") else 1
    last_error = None
    for attempt in range(attempts):
        try:
            with urllib.request.urlopen(req, timeout=30) as response:
                raw = response.read().decode("utf-8", errors="replace")
                return raw, dict(response.headers.items())
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")[:500]
            raise HTTPException(status_code=503, detail="Supabase DE-ORBIT: " + detail) from exc
        except (TimeoutError, OSError, urllib.error.URLError) as exc:
            last_error = exc
            if attempt + 1 < attempts:
                time.sleep(1)
                continue
            break
        except Exception as exc:
            last_error = exc
            break

    raise HTTPException(
        status_code=503,
        detail=f"เชื่อมต่อ Supabase DE-ORBIT ไม่สำเร็จ ({method.upper()} {path.split('?')[0]}): "
               + str(last_error)[:240],
    ) from last_error


_OMM_SNAPSHOT_LOCK = threading.RLock()

_REENTRY_STATUS_LOCK = threading.RLock()
_REENTRY_SATCAT_TTL_SECONDS = 24 * 60 * 60
_REENTRY_TIP_TTL_SECONDS = 60 * 60


def _parse_utc_timestamp(value):
    if not value:
        return None
    raw = str(value).strip()
    # Space-Track timestamps may use a space separator and a one-digit hour,
    # e.g. "2026-12-24 0:00:00". fromisoformat rejects that hour format,
    # so accept the documented Space-Track date/time forms explicitly too.
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except (TypeError, ValueError):
        parsed = None
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M",
                    "%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M"):
            try:
                parsed = datetime.strptime(raw, fmt)
                break
            except (TypeError, ValueError):
                continue
        if parsed is None:
            return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _reentry_status_response(row: dict, cache_hit: bool = False) -> dict:
    latest_prediction = row.get("latest_tip")
    confirmed = bool(row.get("reentry_confirmed"))
    return {
        "norad_id": row["norad_id"],
        "object_name": row.get("object_name") or f"NORAD {row['norad_id']}",
        "reentry_confirmed": confirmed,
        "decay_date": row.get("decay_date"),
        "confirmation_source": row.get("confirmation_source"),
        "satcat_record": row.get("satcat_record"),
        "latest_tip": latest_prediction,
        "latest_prediction": latest_prediction,
        "decay_record": row.get("satcat_record"),
        "reentry_type": ("Historical" if confirmed else
                         ("Pending" if row.get("satcat_record") and row.get("decay_date") else
                          ("Prediction" if latest_prediction else "No record"))),
        "checked_at_utc": row.get("checked_at_utc"),
        "tip_checked_at_utc": row.get("tip_checked_at_utc"),
        "cache_hit": cache_hit,
    }


def _get_saved_reentry_status(catalog_id: int):
    raw, _ = _supabase_request(
        "GET",
        f"reentry_status?select=*&norad_id=eq.{catalog_id}&limit=1",
    )
    rows = json.loads(raw or "[]")
    return rows[0] if rows else None


def _upsert_reentry_status(row: dict):
    _supabase_request(
        "POST",
        "reentry_status?on_conflict=norad_id",
        row,
        "resolution=merge-duplicates,return=minimal",
    )


def _fetch_reentry_class(class_name: str, catalog_id: int, limit: int = 1):
    """Fetch a NORAD-specific record from Space-Track decay, SATCAT, or TIP class."""
    if class_name not in ("decay", "satcat", "tip"):
        raise ValueError("Unsupported Space-Track reentry class")
    path = (
        "basicspacedata/query/class/" + class_name
        + "/NORAD_CAT_ID/" + str(catalog_id)
        + "/orderby/MSG_EPOCH%20desc/limit/" + str(limit) + "/format/json"
    )
    raw = _spacetrack_get(path)
    try:
        records = json.loads(raw or "[]")
    except json.JSONDecodeError as exc:
        raise HTTPException(status_code=503, detail=f"Space-Track ส่ง {class_name.upper()} ในรูปแบบ JSON ที่ไม่ถูกต้อง") from exc
    if not isinstance(records, list):
        raise HTTPException(status_code=503, detail=f"รูปแบบข้อมูล {class_name.upper()} จาก Space-Track ไม่ถูกต้อง")
    return records


def _fetch_latest_tip(catalog_id: int):
    records = _fetch_reentry_class("tip", catalog_id, 1)
    return records[0] if records else None


@app.get("/api/v1/reentry/{catalog_id}/status")
def get_reentry_status_only(catalog_id: int):
    if not 1 <= catalog_id <= 999999:
        raise HTTPException(status_code=422, detail="Catalog ID ต้องอยู่ในช่วง 1–999999")
    saved = _get_saved_reentry_status(catalog_id)
    return _reentry_status_response(saved, cache_hit=True) if saved else {"norad_id": catalog_id, "reentry_confirmed": False}


@app.post("/api/v1/reentry/{catalog_id}/confirm")
def confirm_reentry_manually(catalog_id: int, payload: dict):
    if not 1 <= catalog_id <= 999999:
        raise HTTPException(status_code=422, detail="Catalog ID ต้องอยู่ในช่วง 1–999999")
    confirmed_at = _parse_utc_timestamp(payload.get("confirmed_at_utc"))
    if not confirmed_at:
        raise HTTPException(status_code=422, detail="ต้องระบุ confirmed_at_utc เป็นเวลา ISO-8601")
    saved = _get_saved_reentry_status(catalog_id) or {}
    now = datetime.now(timezone.utc).isoformat()
    row = {"norad_id": catalog_id, "object_name": saved.get("object_name") or f"NORAD {catalog_id}",
           "reentry_confirmed": True, "decay_date": confirmed_at.isoformat(),
           "confirmation_source": "User-confirmed in DE-ORBIT",
           "satcat_record": saved.get("satcat_record"), "latest_tip": saved.get("latest_tip"),
           "checked_at_utc": now, "tip_checked_at_utc": saved.get("tip_checked_at_utc"),
           "updated_at_utc": now}
    _upsert_reentry_status(row)
    return _reentry_status_response(row, cache_hit=False)


@app.get("/api/v1/reentry/{catalog_id}")
def get_reentry_status(catalog_id: int, force: bool = False):
    """Read Space-Track decay and TIP classes; decay class is the confirmation source."""
    if not 1 <= catalog_id <= 999999:
        raise HTTPException(status_code=422, detail="Catalog ID ต้องอยู่ในช่วง 1–999999")

    with _REENTRY_STATUS_LOCK:
        now = datetime.now(timezone.utc)
        saved = _get_saved_reentry_status(catalog_id)
        saved_source = str((saved or {}).get("confirmation_source") or "")
        saved_is_manual = saved_source.startswith("User-confirmed")
        if saved and saved.get("reentry_confirmed") and saved_is_manual:
            return _reentry_status_response(saved, cache_hit=True)
        checked_at = _parse_utc_timestamp(saved.get("checked_at_utc")) if saved else None
        status_fresh = bool(checked_at and 0 <= (now - checked_at).total_seconds() < _REENTRY_SATCAT_TTL_SECONDS)
        tip_checked_at = _parse_utc_timestamp(saved.get("tip_checked_at_utc")) if saved else None
        tip_fresh = bool(tip_checked_at and 0 <= (now - tip_checked_at).total_seconds() < _REENTRY_TIP_TTL_SECONDS)
        saved_tip = saved.get("latest_tip") if saved else None
        saved_confirmation_record = saved.get("satcat_record") if saved else None
        saved_record_type = str((saved_confirmation_record or {}).get("TYPE") or "").strip().lower()
        saved_record_source = str((saved_confirmation_record or {}).get("SOURCE") or "").strip().lower()
        # A TIP_msg / Prediction row must never be served as a cached confirmation.
        saved_prediction_conflict = (saved_record_type == "prediction"
                                      or "tip" in saved_record_source
                                      or "prediction" in saved_record_source)

        # Automatic lifecycle checks need only the authoritative decay class;
        # TIP is fetched separately when the user explicitly requests a full check.
        saved_decay_pending = bool(
            saved and saved.get("satcat_record") and not saved.get("reentry_confirmed")
        )
        # Cache pending evidence briefly (1 hour) rather than querying two
        # rate-limited Space-Track classes on every Update All. This never
        # upgrades a Prediction to Re-entered: pending remains pending until
        # the next authoritative refresh. Automatic confirmations and any
        # confirmation carrying prediction-like evidence are always rechecked.
        pending_checked_fresh = bool(
            saved_decay_pending and checked_at
            and 0 <= (now - checked_at).total_seconds() < min(_REENTRY_SATCAT_TTL_SECONDS, 3600)
        )
        cached_pending_safe = bool(saved and not saved.get("reentry_confirmed")
                                   and (pending_checked_fresh or (status_fresh and not saved_decay_pending)))
        if (saved and not force and (
                cached_pending_safe
                or (status_fresh and not saved_prediction_conflict
                    and not saved.get("reentry_confirmed"))
                or (status_fresh and saved_is_manual)
        )):
            return _reentry_status_response(saved, cache_hit=True)

        # Space-Track exposes completed re-entries through both the dedicated
        # decay class and SATCAT Historical records. Check both: some objects
        # appear in SATCAT but have no decay_msg row.
        # Do not inspect only the newest row: the newest Decay/Reentry entry
        # may be a TIP prediction while the completed SATCAT Historical row is
        # slightly older. Scan a bounded recent window and select the newest
        # qualifying historical record.
        decay_records = _fetch_reentry_class("decay", catalog_id, 50)
        satcat_records = _fetch_reentry_class("satcat", catalog_id, 10)
        def _decay_value(record):
            if not isinstance(record, dict):
                return None
            return (record.get("DECAY_EPOCH") or record.get("DECAY_DATE")
                    or record.get("DECAY") or record.get("DECAY_DATE_UTC"))

        def _is_prediction_record(record):
            if not isinstance(record, dict):
                return False
            record_type = str(record.get("TYPE") or "").strip().lower()
            record_source = str(record.get("SOURCE") or "").strip().lower()
            # Space-Track 60day_msg is a forecast message, just like TIP_msg.
            # It must never confirm re-entry even after its forecast decay epoch passes.
            return (record_type == "prediction" or "tip" in record_source
                    or "prediction" in record_source or "60day" in record_source)

        def _is_confirmed_decay_record(record):
            if not isinstance(record, dict) or _is_prediction_record(record):
                return False
            record_type = str(record.get("TYPE") or "").strip().lower()
            record_source = str(record.get("SOURCE") or "").strip().lower()
            # In the decay class, SOURCE=satcat is the completed SATCAT decay
            # record. It is authoritative when its DECAY_EPOCH is in the past.
            return (record_type == "historical" or "decay_msg" in record_source
                    or record_source == "satcat")

        historical_candidates = []
        for record in decay_records:
            # Only an explicit Historical or decay_msg record is confirmation.
            # A past DECAY_EPOCH alone is not proof: an old TIP prediction may
            # have a forecast date that has since elapsed.
            record_decay_dt = _parse_utc_timestamp(_decay_value(record))
            if (_is_confirmed_decay_record(record) and record_decay_dt
                    and record_decay_dt <= now):
                historical_candidates.append(record)
        decay_record = historical_candidates[0] if historical_candidates else (
            decay_records[0] if decay_records else None
        )

        # SATCAT may return newer non-historical rows before the historical
        # decay confirmation. Prefer the newest qualifying Historical row
        # anywhere in the bounded result set, not merely records[0].
        satcat_historical_candidates = []
        for record in satcat_records:
            record_type = str(record.get("TYPE") or "").strip().lower()
            record_decay_dt = _parse_utc_timestamp(_decay_value(record))
            if record_type == "historical" and record_decay_dt and record_decay_dt <= now:
                satcat_historical_candidates.append(record)
        satcat_record = (satcat_historical_candidates[0] if satcat_historical_candidates
                         else (satcat_records[0] if satcat_records else None))

        # Focused diagnostics for NORAD re-entry source selection.
        print("[REENTRY_DIAG]", json.dumps({
            "norad_id": catalog_id,
            "decay_count": len(decay_records),
            "satcat_count": len(satcat_records),
            "satcat_rows": [{
                "TYPE": r.get("TYPE"), "SOURCE": r.get("SOURCE"),
                "MSG_EPOCH": r.get("MSG_EPOCH"), "DECAY_EPOCH": _decay_value(r),
                "NORAD_CAT_ID": r.get("NORAD_CAT_ID"), "SATNAME": r.get("SATNAME")
            } for r in satcat_records if isinstance(r, dict)],
            "decay_rows": [{
                "TYPE": r.get("TYPE"), "SOURCE": r.get("SOURCE"),
                "MSG_EPOCH": r.get("MSG_EPOCH"), "DECAY_EPOCH": _decay_value(r)
            } for r in decay_records[:5] if isinstance(r, dict)],
            "selected_satcat_type": (satcat_record or {}).get("TYPE"),
            "selected_satcat_decay": _decay_value(satcat_record) if satcat_record else None
        }, ensure_ascii=False), flush=True)

        if force or (saved and saved.get("reentry_confirmed") and not saved_is_manual):
            # Revalidate automatic confirmations against the latest TIP as well;
            # an old prediction must not remain Reentered merely because its
            # predicted decay epoch has since passed.
            tip_records = _fetch_reentry_class("tip", catalog_id, 1)
            latest_prediction = tip_records[0] if tip_records else None
            tip_checked_now = now.isoformat()
        else:
            latest_prediction = saved_tip
            tip_checked_now = (saved or {}).get("tip_checked_at_utc")

        was_confirmed = bool(saved and saved.get("reentry_confirmed"))

        satcat_type = str((satcat_record or {}).get("TYPE") or "").strip().lower()
        satcat_source = str((satcat_record or {}).get("SOURCE") or "satcat").strip()
        satcat_decay_dt = _parse_utc_timestamp(_decay_value(satcat_record))
        satcat_historical = satcat_type == "historical" and bool(satcat_decay_dt)
        decay_date_from_class = _decay_value(decay_record)
        decay_dt_from_class = _parse_utc_timestamp(decay_date_from_class)

        # Historical SATCAT with a past decay epoch is sufficient confirmation.
        if satcat_historical and satcat_decay_dt <= now:
            confirmation_record = satcat_record
            decay_date = _decay_value(satcat_record)
            confirmed = True
            confirmation_source = f"Space-Track SATCAT ({satcat_source}, Historical)"
            object_name = str(satcat_record.get("SATNAME") or satcat_record.get("OBJECT_NAME")
                              or (decay_record or {}).get("SATNAME")
                              or (latest_prediction or {}).get("SATNAME")
                              or (saved or {}).get("object_name") or f"NORAD {catalog_id}").strip()
        elif decay_record and _is_confirmed_decay_record(decay_record):
            # A verified Historical/decay_msg record is object-specific proof of
            # completed decay. A separate TIP Prediction must not downgrade it.
            object_name = str(decay_record.get("SATNAME") or decay_record.get("OBJECT_NAME")
                              or (satcat_record or {}).get("SATNAME")
                              or (latest_prediction or {}).get("SATNAME")
                              or (saved or {}).get("object_name") or f"NORAD {catalog_id}").strip()
            decay_date = decay_date_from_class or (saved or {}).get("decay_date")
            confirmed = bool(decay_dt_from_class and decay_dt_from_class <= now)
            confirmation_source = ("Space-Track class/decay (decay_msg)"
                                   if confirmed else "Space-Track class/decay (future/invalid date; pending)")
            confirmation_record = decay_record
        elif (_is_prediction_record(decay_record) or _is_prediction_record(satcat_record)
              or _is_prediction_record(latest_prediction)):
            # Prediction-only evidence remains pending; it cannot erase a
            # separately verified Historical/decay_msg record for this NORAD.
            prediction_record = (decay_record if _is_prediction_record(decay_record)
                                 else satcat_record if _is_prediction_record(satcat_record)
                                 else latest_prediction)
            object_name = str(prediction_record.get("SATNAME") or prediction_record.get("OBJECT_NAME")
                              or (saved or {}).get("object_name") or f"NORAD {catalog_id}").strip()
            decay_date = _decay_value(prediction_record)
            confirmed = False
            confirmation_source = "Space-Track Prediction (forecast only; pending)"
            confirmation_record = prediction_record
        elif decay_record:
            # A decay-class row without explicit decay_msg/Historical evidence
            # remains pending even if its predicted DECAY_EPOCH is in the past.
            object_name = str(decay_record.get("SATNAME") or decay_record.get("OBJECT_NAME")
                              or (satcat_record or {}).get("SATNAME")
                              or (latest_prediction or {}).get("SATNAME")
                              or (saved or {}).get("object_name") or f"NORAD {catalog_id}").strip()
            decay_date = decay_date_from_class
            confirmed = False
            confirmation_source = "Space-Track decay prediction/ambiguous row (pending)"
            confirmation_record = decay_record
        elif was_confirmed or saved_is_manual:
            object_name = saved.get("object_name") or f"NORAD {catalog_id}"
            decay_date = saved.get("decay_date")
            confirmed = True
            confirmation_source = saved_source
            confirmation_record = saved.get("satcat_record")
        elif satcat_record and satcat_decay_dt:
            object_name = str(satcat_record.get("SATNAME") or satcat_record.get("OBJECT_NAME")
                              or (saved or {}).get("object_name") or f"NORAD {catalog_id}").strip()
            decay_date = _decay_value(satcat_record)
            confirmed = False
            confirmation_source = "Space-Track SATCAT (non-Historical/future; pending)"
            confirmation_record = satcat_record
        else:
            object_name = str((latest_prediction or {}).get("SATNAME")
                              or (saved or {}).get("object_name") or f"NORAD {catalog_id}").strip()
            decay_date = None
            confirmed = False
            confirmation_source = None
            confirmation_record = None

        _supabase_request(
            "POST",
            "satellite_catalog?on_conflict=norad_id",
            {"norad_id": catalog_id, "object_name": object_name, "last_seen_at": now.isoformat()},
            "resolution=merge-duplicates,return=minimal",
        )

        row = {
            "norad_id": catalog_id,
            "object_name": object_name,
            "reentry_confirmed": confirmed,
            "decay_date": decay_date,
            "confirmation_source": confirmation_source,
            "satcat_record": confirmation_record,
            # Store TIP for confirmed and unconfirmed objects alike; this is the
            # existing JSON column, so no Supabase migration is required.
            "latest_tip": latest_prediction,
            "checked_at_utc": now.isoformat(),
            "tip_checked_at_utc": tip_checked_now,
            "updated_at_utc": now.isoformat(),
        }
        _upsert_reentry_status(row)
        return _reentry_status_response(row, cache_hit=False)


def _persist_omm_snapshot(result: dict) -> bool:
    """Persist one immutable snapshot per NORAD ID + OMM epoch.

    Object names are descriptive metadata, not part of snapshot identity:
    providers may change spelling/casing without publishing a new orbital epoch.
    The database unique constraint is the cross-process race guard.
    """
    captured = datetime.now(timezone.utc).isoformat()
    catalog = {"norad_id": result["catalog_id"], "object_name": result["name"],
               "last_seen_at": captured}
    _supabase_request("POST", "satellite_catalog?on_conflict=norad_id", catalog,
                      "resolution=merge-duplicates,return=minimal")

    epoch = str(result["epoch_utc"])
    # Encode the UTC offset's '+' so it is not interpreted as a query-space.
    epoch_filter = urllib.parse.quote(epoch, safe="")
    with _OMM_SNAPSHOT_LOCK:
        existing_raw, _ = _supabase_request(
            "GET",
            f"omm_snapshots?select=id&norad_id=eq.{result['catalog_id']}"
            f"&epoch_utc=eq.{epoch_filter}&limit=1",
        )
        if json.loads(existing_raw or "[]"):
            return False

        snapshot = {"norad_id": result["catalog_id"], "object_name": result["name"],
                    "epoch_utc": epoch, "captured_at_utc": captured,
                    "source": result.get("source", "Unknown"),
                    "source_url": result.get("source_url", ""),
                    "omm_fields": result["omm_fields"], "raw_response": result}
        # The unique (norad_id, epoch_utc) index makes this safe across
        # multiple Render workers/instances. A concurrent duplicate is ignored.
        inserted_raw, _ = _supabase_request(
            "POST",
            "omm_snapshots?on_conflict=norad_id,epoch_utc",
            snapshot,
            "resolution=ignore-duplicates,return=representation",
        )
        return bool(json.loads(inserted_raw or "[]"))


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


# Space-Track GP data is queried at most once per object per hour.
_TLE_SOURCE_CACHE: dict[int, tuple[float, dict]] = {}
_OMM_SOURCE_CACHE: dict[int, tuple[float, dict]] = {}
_TLE_CACHE_TTL_SECONDS = 3600
_SPACETRACK_COOKIE_JAR = http.cookiejar.CookieJar()
_SPACETRACK_OPENER = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(_SPACETRACK_COOKIE_JAR))
_SPACETRACK_LOCK = threading.RLock()
_SPACETRACK_AUTHENTICATED = False
_SPACETRACK_LAST_REQUEST = 0.0
_SPACETRACK_MIN_REQUEST_INTERVAL = 12.1


# Background OMM batch jobs. A single Space-Track GP query can return the latest
# records for many NORAD IDs, avoiding one rate-limited request per object.
_OMM_BATCH_JOBS: dict[str, dict] = {}
_OMM_BATCH_JOBS_LOCK = threading.RLock()
_OMM_BATCH_ACTIVE_JOB: Optional[str] = None


class OMMBatchRequest(BaseModel):
    catalog_ids: list[int] = Field(min_length=1, max_length=1000)
    force: bool = False


def _run_omm_batch_job(job_id: str, catalog_ids: list[int], force: bool = False):
    global _OMM_BATCH_ACTIVE_JOB
    job = _OMM_BATCH_JOBS[job_id]
    try:
        eligible = []
        for catalog_id in catalog_ids:
            try:
                status = get_reentry_status(catalog_id, force=False)
                if status.get("reentry_confirmed"):
                    job["items"][str(catalog_id)] = {
                        "status": "skipped_reentered",
                        "message": "ยืนยัน Re-entry แล้ว · หยุดติดตาม",
                        "reentry": status,
                    }
                else:
                    cached = _OMM_SOURCE_CACHE.get(catalog_id)
                    if cached and not force and time.time() - cached[0] < _TLE_CACHE_TTL_SECONDS:
                        cached_result = cached[1]
                        job["items"][str(catalog_id)] = {
                            "status": "success",
                            "name": cached_result.get("name"),
                            "epoch_utc": cached_result.get("epoch_utc"),
                            "snapshot_saved": False,
                            "snapshot_status": "cached",
                        }
                    else:
                        eligible.append(catalog_id)
                        job["items"][str(catalog_id)] = {"status": "queued"}
            except Exception as exc:
                job["items"][str(catalog_id)] = {
                    "status": "error",
                    "message": "ตรวจสอบ Re-entry ไม่สำเร็จ จึงข้ามการดึง OMM เพื่อความปลอดภัย: " + str(exc)[:180],
                }
            job["completed"] = sum(1 for v in job["items"].values()
                                   if v.get("status") not in ("queued", "running"))
        job["phase"] = "fetching_omm"
        # Keep chunks modest: the filter is an OR-list of exact catalog IDs,
        # not a broad catalog download. Each chunk is one Space-Track request.
        for start in range(0, len(eligible), 25):
            chunk = eligible[start:start + 25]
            for catalog_id in chunk:
                job["items"][str(catalog_id)] = {"status": "running"}
            ids_csv = ",".join(str(x) for x in chunk)
            path = ("basicspacedata/query/class/gp/NORAD_CAT_ID/" + ids_csv
                    + "/orderby/EPOCH%20desc/format/json")
            try:
                raw = _spacetrack_get(path)
                records = json.loads(raw or "[]")
                if not isinstance(records, list):
                    raise ValueError("Space-Track ส่งข้อมูล GP ไม่ใช่รายการ JSON")
            except Exception as exc:
                for catalog_id in chunk:
                    job["items"][str(catalog_id)] = {"status": "error", "message": str(exc)[:180]}
                    job["completed"] += 1
                continue

            for catalog_id in chunk:
                key = str(catalog_id)
                try:
                    now = time.time()
                    cached = _OMM_SOURCE_CACHE.get(catalog_id)
                    if cached and not force and now - cached[0] < _TLE_CACHE_TTL_SECONDS:
                        result = dict(cached[1])
                        result["snapshot_saved"] = False
                        result["snapshot_status"] = "cached"
                        result["cache"] = {"hit": True,
                                           "age_seconds": round(now - cached[0]),
                                           "ttl_seconds": _TLE_CACHE_TTL_SECONDS}
                    else:
                        selected = _parse_omm_payload(json.dumps(records), catalog_id)
                        selected.update({
                            "source": "Space-Track GP OMM (JSON)",
                            "source_url": "https://www.space-track.org/" + path,
                            "relationship": "Official Space-Track GP catalog",
                            "latency_ms": None,
                        })
                        result = {
                            "catalog_id": catalog_id, "norad_id": catalog_id,
                            "format": "OMM", "name": selected["name"],
                            "epoch_utc": selected["epoch_utc"],
                            "omm_fields": selected["omm_fields"],
                            "tle_export": selected["tle_export"],
                            "source": selected["source"], "source_url": selected["source_url"],
                            "selected_source": selected["source"],
                            "selection_method": "validated_spacetrack_gp_bulk",
                            "candidates": [{"source": selected["source"],
                                            "epoch_utc": selected["epoch_utc"],
                                            "validation": "passed"}],
                            "sources_checked": [{"source": selected["source"],
                                                "status": "ok",
                                                "epoch_utc": selected["epoch_utc"]}],
                            "source_independence_note": "Single source configured: Space-Track GP.",
                            "fetched_at_utc": datetime.now(timezone.utc).isoformat(),
                            "cache": {"hit": False, "ttl_seconds": _TLE_CACHE_TTL_SECONDS},
                        }
                        result["snapshot_saved"] = _persist_omm_snapshot(result)
                        result["snapshot_status"] = "saved" if result["snapshot_saved"] else "unchanged"
                        _OMM_SOURCE_CACHE[catalog_id] = (now, result)
                    job["items"][key] = {
                        "status": "success",
                        "name": result["name"],
                        "epoch_utc": result["epoch_utc"],
                        "snapshot_saved": bool(result.get("snapshot_saved")),
                        "snapshot_status": result.get("snapshot_status"),
                    }
                except Exception as exc:
                    job["items"][key] = {"status": "error", "message": str(exc)[:240]}
                job["completed"] += 1
        job["phase"] = "finished"
    except Exception as exc:
        job["phase"] = "failed"
        job["error"] = str(exc)[:300]
    finally:
        job["finished_at_utc"] = datetime.now(timezone.utc).isoformat()
        job["done"] = True
        with _OMM_BATCH_JOBS_LOCK:
            if _OMM_BATCH_ACTIVE_JOB == job_id:
                _OMM_BATCH_ACTIVE_JOB = None


@app.post("/api/v1/omm/batch/jobs")
def start_omm_batch_job(payload: OMMBatchRequest):
    global _OMM_BATCH_ACTIVE_JOB
    ids = list(dict.fromkeys(int(x) for x in payload.catalog_ids))
    if any(x < 1 or x > 999999 for x in ids):
        raise HTTPException(status_code=422, detail="Catalog ID ต้องอยู่ในช่วง 1–999999")
    with _OMM_BATCH_JOBS_LOCK:
        if _OMM_BATCH_ACTIVE_JOB and not _OMM_BATCH_JOBS.get(_OMM_BATCH_ACTIVE_JOB, {}).get("done"):
            raise HTTPException(status_code=409, detail="มีงาน Update All กำลังทำงานอยู่แล้ว")
        job_id = __import__("uuid").uuid4().hex
        job = {
            "job_id": job_id, "total": len(ids), "completed": 0,
            "phase": "checking_reentry", "done": False, "items": {},
            "started_at_utc": datetime.now(timezone.utc).isoformat(),
        }
        _OMM_BATCH_JOBS[job_id] = job
        _OMM_BATCH_ACTIVE_JOB = job_id
        # Retain only the most recent 20 jobs.
        for old_id in list(_OMM_BATCH_JOBS)[:-20]:
            _OMM_BATCH_JOBS.pop(old_id, None)
        thread = threading.Thread(target=_run_omm_batch_job, args=(job_id, ids, payload.force), daemon=True)
        thread.start()
    return {"job_id": job_id, "total": len(ids), "status": "started"}


@app.get("/api/v1/omm/batch/jobs/{job_id}")
def get_omm_batch_job(job_id: str):
    with _OMM_BATCH_JOBS_LOCK:
        job = _OMM_BATCH_JOBS.get(job_id)
        if not job:
            raise HTTPException(status_code=404, detail="ไม่พบงาน Update All นี้ หรือ Backend ถูกเริ่มระบบใหม่")
        return dict(job)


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


def _spacetrack_credentials():
    identity = os.getenv("SPACETRACK_IDENTITY", "").strip()
    password = os.getenv("SPACETRACK_PASSWORD", "")
    if not identity or not password:
        raise HTTPException(
            status_code=503,
            detail="ยังไม่ได้ตั้งค่า SPACETRACK_IDENTITY และ SPACETRACK_PASSWORD ใน Render Environment",
        )
    return identity, password


def _spacetrack_login(force: bool = False):
    global _SPACETRACK_AUTHENTICATED
    identity, password = _spacetrack_credentials()
    if _SPACETRACK_AUTHENTICATED and not force:
        return
    if force:
        _SPACETRACK_COOKIE_JAR.clear()
        _SPACETRACK_AUTHENTICATED = False
    payload = urllib.parse.urlencode({"identity": identity, "password": password}).encode("utf-8")
    request = urllib.request.Request(
        "https://www.space-track.org/ajaxauth/login",
        data=payload,
        headers={"Content-Type": "application/x-www-form-urlencoded",
                 "User-Agent": "DE-ORBIT/1.0 (Space-Track GP OMM client)"},
        method="POST",
    )
    try:
        with _SPACETRACK_OPENER.open(request, timeout=20) as response:
            message = response.read(4096).decode("utf-8", errors="replace")
        if "login failed" in message.lower() or "failed" == message.strip().lower():
            raise ValueError("Space-Track rejected the account credentials")
        _SPACETRACK_AUTHENTICATED = True
    except Exception as exc:
        _SPACETRACK_AUTHENTICATED = False
        raise HTTPException(
            status_code=503,
            detail="เข้าสู่ระบบ Space-Track ไม่สำเร็จ ตรวจสอบบัญชีและการเชื่อมต่อของ Backend",
        ) from exc


def _spacetrack_get(path: str) -> str:
    global _SPACETRACK_LAST_REQUEST
    with _SPACETRACK_LOCK:
        _spacetrack_login()
        wait = _SPACETRACK_MIN_REQUEST_INTERVAL - (time.monotonic() - _SPACETRACK_LAST_REQUEST)
        if wait > 0:
            time.sleep(wait)
        url = "https://www.space-track.org/" + path.lstrip("/")
        request = urllib.request.Request(
            url,
            headers={"Accept": "application/json",
                     "User-Agent": "DE-ORBIT/1.0 (Space-Track GP OMM client)"},
        )
        try:
            with _SPACETRACK_OPENER.open(request, timeout=25) as response:
                raw = response.read().decode("utf-8", errors="replace")
            _SPACETRACK_LAST_REQUEST = time.monotonic()
            if "login failed" in raw[:500].lower():
                _spacetrack_login(force=True)
                with _SPACETRACK_OPENER.open(request, timeout=25) as response:
                    raw = response.read().decode("utf-8", errors="replace")
                _SPACETRACK_LAST_REQUEST = time.monotonic()
            return raw
        except urllib.error.HTTPError as exc:
            _SPACETRACK_LAST_REQUEST = time.monotonic()
            if exc.code in (401, 403):
                _spacetrack_login(force=True)
                try:
                    with _SPACETRACK_OPENER.open(request, timeout=25) as response:
                        raw = response.read().decode("utf-8", errors="replace")
                    _SPACETRACK_LAST_REQUEST = time.monotonic()
                    return raw
                except Exception as retry_exc:
                    raise HTTPException(status_code=503, detail="Space-Track ปฏิเสธคำขอหลังเข้าสู่ระบบใหม่") from retry_exc
            raise HTTPException(status_code=503, detail=f"Space-Track ตอบ HTTP {exc.code}") from exc
        except HTTPException:
            raise
        except Exception as exc:
            _SPACETRACK_LAST_REQUEST = time.monotonic()
            raise HTTPException(status_code=503, detail="เชื่อมต่อ Space-Track ไม่สำเร็จ: " + str(exc)[:180]) from exc


def _fetch_spacetrack_omm(catalog_id: int) -> dict:
    path = (
        "basicspacedata/query/class/gp/NORAD_CAT_ID/"
        + str(catalog_id)
        + "/orderby/EPOCH%20desc/limit/1/format/json"
    )
    raw = _spacetrack_get(path)
    try:
        item = _parse_omm_payload(raw, catalog_id)
    except Exception as exc:
        raise HTTPException(
            status_code=503,
            detail=f"Space-Track ไม่มี OMM ที่ผ่านการตรวจสอบสำหรับ Catalog ID {catalog_id}: {str(exc)[:180]}",
        ) from exc
    item.update({
        "source": "Space-Track GP OMM (JSON)",
        "source_url": "https://www.space-track.org/" + path,
        "relationship": "Official Space-Track GP catalog",
        "latency_ms": None,
    })
    return item


@app.get("/api/v1/tle/{norad_id}")
def get_latest_tle(norad_id: int):
    """Return a legacy two-line export derived only from the validated Space-Track GP OMM."""
    if not 1 <= norad_id <= 99999:
        raise HTTPException(
            status_code=422,
            detail="TLE แบบ 2-line รองรับ NORAD ID 1–99999 เท่านั้น; ใช้ OMM สำหรับ Catalog ID 6 หลัก",
        )
    now = time.time()
    cached = _TLE_SOURCE_CACHE.get(norad_id)
    if cached and now - cached[0] < _TLE_CACHE_TTL_SECONDS:
        result = dict(cached[1])
        result["cache"] = {"hit": True, "age_seconds": round(now - cached[0]), "ttl_seconds": _TLE_CACHE_TTL_SECONDS}
        return result

    omm_result = get_latest_omm(norad_id)
    tle = omm_result.get("tle_export")
    if not tle:
        raise HTTPException(status_code=503, detail="Space-Track OMM ไม่มีข้อมูลเพียงพอสำหรับส่งออก TLE")
    age_hours = (datetime.now(timezone.utc) - datetime.fromisoformat(omm_result["epoch_utc"])).total_seconds() / 3600.0
    result = {
        "norad_id": norad_id,
        "name": omm_result["name"],
        "line1": tle["line1"],
        "line2": tle["line2"],
        "epoch_utc": omm_result["epoch_utc"],
        "source": omm_result["source"],
        "source_url": omm_result["source_url"],
        "fetched_at_utc": datetime.now(timezone.utc).isoformat(),
        "selected_source": omm_result["source"],
        "selection_method": "validated_spacetrack_gp_omm",
        "epoch_age_hours": round(age_hours, 2),
        "freshness": "stale_over_72h" if age_hours > 72 else "stale_over_24h" if age_hours > 24 else "under_24h",
        "cache": {"hit": False, "ttl_seconds": _TLE_CACHE_TTL_SECONDS},
    }
    _TLE_SOURCE_CACHE[norad_id] = (now, result)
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
        # sgp4.initialize_omm expects an ISO timestamp without a trailing UTC designator.
        # Keep the canonical UTC timestamp separately in the API response below.
        fields["EPOCH"] = epoch.strftime("%Y-%m-%dT%H:%M:%S.%f")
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


@app.get("/api/v1/omm/{catalog_id}")
def get_latest_omm(catalog_id: int):
    """Fetch and validate the latest Space-Track GP OMM, then append an immutable snapshot."""
    if not 1 <= catalog_id <= 999999:
        raise HTTPException(status_code=422, detail="Catalog ID ต้องอยู่ในช่วง 1–999999")
    saved_status = _get_saved_reentry_status(catalog_id)
    if saved_status and saved_status.get("reentry_confirmed"):
        raise HTTPException(status_code=410, detail="วัตถุนี้ได้รับการยืนยัน Re-entry แล้ว (Space-Track หรือผู้ใช้) ระบบหยุดติดตาม OMM")
    now = time.time()
    cached = _OMM_SOURCE_CACHE.get(catalog_id)
    if cached and now - cached[0] < _TLE_CACHE_TTL_SECONDS:
        result = dict(cached[1])
        result["snapshot_saved"] = False
        result["snapshot_status"] = "cached"
        result["cache"] = {"hit": True, "age_seconds": round(now - cached[0]), "ttl_seconds": _TLE_CACHE_TTL_SECONDS}
        return result

    # Restore the one-hour GP cache from the latest persisted snapshot after a Render restart.
    cached_raw, _ = _supabase_request(
        "GET",
        f"omm_snapshots?select=captured_at_utc,raw_response&norad_id=eq.{catalog_id}"
        "&order=captured_at_utc.desc&limit=1",
    )
    cached_rows = json.loads(cached_raw or "[]")
    if cached_rows:
        saved = cached_rows[0]
        try:
            captured_at = datetime.fromisoformat(str(saved["captured_at_utc"]).replace("Z", "+00:00"))
            if captured_at.tzinfo is None:
                captured_at = captured_at.replace(tzinfo=timezone.utc)
            age_seconds = (datetime.now(timezone.utc) - captured_at.astimezone(timezone.utc)).total_seconds()
            if (0 <= age_seconds < _TLE_CACHE_TTL_SECONDS
                    and isinstance(saved.get("raw_response"), dict)
                    and saved["raw_response"].get("source") == "Space-Track GP OMM (JSON)"):
                result = dict(saved["raw_response"])
                result["snapshot_saved"] = False
                result["snapshot_status"] = "cached"
                result["cache"] = {
                    "hit": True,
                    "age_seconds": round(age_seconds),
                    "ttl_seconds": _TLE_CACHE_TTL_SECONDS,
                    "persistent": True,
                }
                _OMM_SOURCE_CACHE[catalog_id] = (now, result)
                return result
        except (KeyError, TypeError, ValueError):
            pass

    selected = _fetch_spacetrack_omm(catalog_id)
    result = {
        "catalog_id": catalog_id,
        "norad_id": catalog_id,
        "format": "OMM",
        "name": selected["name"],
        "epoch_utc": selected["epoch_utc"],
        "omm_fields": selected["omm_fields"],
        "tle_export": selected["tle_export"],
        "source": selected["source"],
        "source_url": selected["source_url"],
        "selected_source": selected["source"],
        "selection_method": "validated_spacetrack_gp",
        "candidates": [{
            "source": selected["source"],
            "epoch_utc": selected["epoch_utc"],
            "validation": "passed",
        }],
        "sources_checked": [{
            "source": selected["source"],
            "status": "ok",
            "epoch_utc": selected["epoch_utc"],
        }],
        "source_independence_note": "Single source configured: Space-Track GP.",
        "fetched_at_utc": datetime.now(timezone.utc).isoformat(),
        "cache": {"hit": False, "ttl_seconds": _TLE_CACHE_TTL_SECONDS},
    }
    snapshot_saved = _persist_omm_snapshot(result)
    result["snapshot_saved"] = snapshot_saved
    result["snapshot_status"] = "saved" if snapshot_saved else "unchanged"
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
