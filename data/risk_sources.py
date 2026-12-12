"""R06에서 계산 기준시각에 유효한 외부 자료만 읽습니다."""

import json
import math
import os
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from typing import Any
from uuid import UUID
from zoneinfo import ZoneInfo


_SEOUL = ZoneInfo("Asia/Seoul")
_EARTH_RADIUS_M = 6_371_008.8
_ALERT_TYPES = {"HEAT", "COLD"}
_ALERT_LEVELS = {"ADVISORY", "WARNING"}
_ENVIRONMENT_FILE = "elderly_pedestrian_accident_hotspots.json"
_WEATHER_AREAS_FILE = "weather_areas.json"
_WEATHER_ALERTS_FILE = "weather_alerts.json"
RiskCacheFiles = dict[Path, Any]


@dataclass(frozen=True)
class CachedRiskSource:
    value: Any
    source_label: str
    source_url: str
    reference_at: datetime
    evidence_text: str
    snapshot: dict[str, Any]


def load_environment_input(
    cache_dir: Path, latitude: float, longitude: float, as_of_at: datetime, radius_m: float,
    *, cache_files: RiskCacheFiles | None = None,
) -> CachedRiskSource | None:
    try:
        dataset = _load_dataset(cache_dir / _ENVIRONMENT_FILE, as_of_at, cache_files)
        coverage = dataset["coverage"]
        reference_year = coverage["reference_year"]
        published_date = date.fromisoformat(coverage["published_date"]) if coverage.get("published_date") else None
        reference_date = date.fromisoformat(dataset["reference_date"])
        if (
            type(reference_year) is not int
            or not 1 <= reference_year <= reference_date.year
            or (
                published_date is not None
                and not reference_date <= published_date <= as_of_at.astimezone(_SEOUL).date()
            )
        ):
            return None
        latitude = _coordinate(latitude, 90)
        longitude = _coordinate(longitude, 180)
        west, south, east, north = _bounding_box(coverage["bbox"])
        if not _covers_radius(west, south, east, north, latitude, longitude, radius_m):
            return None

        nearest = None
        for record in dataset["records"]:
            point_latitude = _coordinate(record["latitude"], 90)
            point_longitude = _coordinate(record["longitude"], 180)
            source_record_id = _text(record["source_record_id"])
            name = _text(record["name"])
            if type(record["reference_year"]) is not int or record["reference_year"] != reference_year:
                return None
            distance = _distance_m(latitude, longitude, point_latitude, point_longitude)
            if distance > radius_m:
                continue
            if nearest is None or (distance, source_record_id) < (nearest["distance_m"], nearest["source_record_id"]):
                nearest = {
                    "source_record_id": source_record_id, "name": name, "distance_m": distance,
                    "latitude": point_latitude, "longitude": point_longitude, "reference_year": reference_year,
                }
    except (OSError, KeyError, TypeError, ValueError, OverflowError):
        return None

    evidence = (
        f"{reference_year}년 공표 지점 중 가장 가까운 지점은 {nearest['name']}이며 직선거리 {nearest['distance_m']:.1f}m입니다."
        if nearest is not None else f"{reference_year}년 자료에서 반경 {radius_m:g}m 내 공표 지점이 없습니다."
    )
    return CachedRiskSource(
        value=nearest["distance_m"] if nearest is not None else None,
        source_label="보행노인 사고다발지역 자료",
        source_url=dataset["source_url"],
        reference_at=_reference_at(dataset),
        evidence_text=evidence,
        snapshot={
            "field": "nearest_distance_m", "status": "KNOWN", "radius_m": radius_m,
            "dataset": _snapshot_metadata(dataset), "nearest": nearest,
        },
    )


def load_weather_input(
    cache_dir: Path, region_id: UUID, as_of_at: datetime, *, cache_files: RiskCacheFiles | None = None,
) -> CachedRiskSource | None:
    try:
        areas = _load_dataset(cache_dir / _WEATHER_AREAS_FILE, as_of_at, cache_files)
        alerts = _load_dataset(cache_dir / _WEATHER_ALERTS_FILE, as_of_at, cache_files)
        region_key = str(region_id)
        if region_key not in _codes(areas["coverage"]["region_ids"]):
            return None
        mapped = [
            record for record in areas["records"]
            if record["region_id"] == region_key and _contains(
                _mapping_time(record["valid_from"]), _mapping_time(record["valid_to"]), as_of_at,
            )
        ]
        area_codes = {_text(record["area_code"]) for record in mapped}
        for record in mapped:
            _text(record["mapping_source"])
        coverage = alerts["coverage"]
        if (
            not area_codes
            or not area_codes <= _codes(coverage["area_codes"])
            or not _ALERT_TYPES <= _codes(coverage["alert_types"])
            or not _contains(_timestamp(coverage["valid_from"]), _timestamp(coverage["valid_to"]), as_of_at)
        ):
            return None

        active = []
        for record in alerts["records"]:
            if record["area_code"] not in area_codes:
                continue
            kind, severity = record["type"], record["level"]
            if kind not in _ALERT_TYPES or severity not in _ALERT_LEVELS or record["is_synthetic"] is not False:
                return None
            issued_at = _timestamp(record["issued_at"])
            effective_at = _timestamp(record["effective_at"])
            ended_at = _timestamp(record["ended_at"]) if record["ended_at"] is not None else None
            if issued_at > effective_at or (ended_at is not None and ended_at <= effective_at):
                return None
            if issued_at <= as_of_at and _contains(effective_at, ended_at, as_of_at):
                active.append({
                    "alert_id": _text(record["alert_id"]), "kind": kind, "severity": severity,
                    "area_code": record["area_code"], "source_url": _text(record["source_url"]),
                    "source_region": record.get("source_region"),
                    "issued_at": issued_at.isoformat(), "effective_at": effective_at.isoformat(),
                    "ended_at": ended_at.isoformat() if ended_at is not None else None,
                })
    except (OSError, KeyError, TypeError, ValueError, OverflowError):
        return None

    active.sort(key=lambda record: (record["area_code"], record["alert_id"]))
    return CachedRiskSource(
        value=[{"kind": record["kind"], "severity": record["severity"]} for record in active],
        source_label="기상특보 자료", source_url=alerts["source_url"],
        reference_at=_timestamp(alerts["last_success_at"]),
        evidence_text=(
            f"거주 지역의 발효 중인 폭염 또는 한파 특보 {len(active)}건을 확인했습니다."
            if active else "거주 지역에 발효 중인 폭염과 한파 특보가 없습니다."
        ),
        snapshot={
            "field": "weather_alerts", "status": "KNOWN",
            "dataset": _snapshot_metadata(alerts), "mapping_dataset": _snapshot_metadata(areas),
            "mapped_areas": mapped, "active_alerts": active,
        },
    )


def capture_risk_cache_files(cache_dir: Path, baseline: datetime) -> RiskCacheFiles:
    """기준시각까지 디스크에 게시된 수집 파일을 한 번씩 고정합니다."""
    return {
        cache_dir / name: _read_dataset_file(cache_dir / name, available_at=baseline)
        for name in (_ENVIRONMENT_FILE, _WEATHER_AREAS_FILE, _WEATHER_ALERTS_FILE)
    }


def weather_input_expired(
    cache_dir: Path, region_id: UUID, as_of_at: datetime, *, cache_files: RiskCacheFiles,
) -> bool:
    try:
        alerts = _load_dataset(cache_dir / _WEATHER_ALERTS_FILE, as_of_at, cache_files)
        expires_at = _timestamp(alerts["coverage"]["valid_to"])
        return expires_at <= as_of_at and load_weather_input(
            cache_dir, region_id, expires_at - timedelta(microseconds=1), cache_files=cache_files,
        ) is not None
    except (OSError, KeyError, TypeError, ValueError, OverflowError):
        return False


def _read_dataset_file(path: Path, *, available_at: datetime | None = None) -> Any:
    try:
        with path.open(encoding="utf-8") as stream:
            if available_at is None:
                return json.load(stream)
            before = os.fstat(stream.fileno())
            recorded_ns = max(before.st_mtime_ns, before.st_ctime_ns)
            limit_ns = int(available_at.timestamp()) * 10**9 + available_at.microsecond * 1000
            if recorded_ns > limit_ns:
                return None
            dataset = json.load(stream)
            after = os.fstat(stream.fileno())
            if max(after.st_mtime_ns, after.st_ctime_ns) != recorded_ns or not isinstance(dataset, dict):
                return None
            return {**dataset, "cache_available_at": datetime.fromtimestamp(recorded_ns / 10**9, timezone.utc).isoformat()}
    except (OSError, ValueError):
        return None


def _load_dataset(path: Path, as_of_at: datetime, cache_files: RiskCacheFiles | None) -> dict[str, Any]:
    if cache_files is not None and path in cache_files:
        dataset = cache_files[path]
    else:
        dataset = _read_dataset_file(path)
        if cache_files is not None:
            cache_files[path] = dataset
    if not isinstance(dataset, dict):
        raise ValueError("자료 파일을 읽을 수 없습니다.")
    records = dataset["records"]
    coverage = dataset["coverage"]
    if not isinstance(coverage, dict):
        raise ValueError("수집 범위를 확인할 수 없습니다.")
    declared_count = coverage.get("record_count")
    if (
        type(dataset["schema_version"]) is not int
        or dataset["schema_version"] != 1
        or dataset["fetch_status"] != "SUCCESS"
        or dataset["error_code"] is not None
        or coverage["complete"] is not True
        or not isinstance(records, list)
        or (declared_count is not None and (type(declared_count) is not int or declared_count != len(records)))
        or _timestamp(dataset["fetched_at"]) > as_of_at
        or _timestamp(dataset["last_success_at"]) > as_of_at
        or date.fromisoformat(dataset["reference_date"]) > as_of_at.astimezone(_SEOUL).date()
    ):
        raise ValueError("완전한 자료가 없습니다.")
    for key in ("source_id", "source_url", "dataset_version"):
        _text(dataset[key])
    return dataset


def _snapshot_metadata(dataset: dict[str, Any]) -> dict[str, Any]:
    return {
        key: dataset[key] for key in (
            "dataset_version", "source_id", "source_url", "reference_date", "last_success_at", "coverage",
        )
    }


def _reference_at(dataset: dict[str, Any]) -> datetime:
    return datetime.combine(date.fromisoformat(dataset["reference_date"]), time.min, tzinfo=_SEOUL)


def _text(value: object) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("문자 자료가 필요합니다.")
    return value


def _codes(values: object) -> set[str]:
    if not isinstance(values, list):
        raise ValueError("수집 범위의 코드 목록이 필요합니다.")
    return {_text(value) for value in values}


def _timestamp(value: str) -> datetime:
    timestamp = datetime.fromisoformat(value)
    if timestamp.tzinfo is None:
        raise ValueError("시각에 시간대가 필요합니다.")
    return timestamp


def _mapping_time(value: str | None) -> datetime | None:
    if value is None:
        return None
    if len(value) == 10:
        return datetime.combine(date.fromisoformat(value), time.min, tzinfo=_SEOUL)
    return _timestamp(value)


def _contains(starts_at: datetime | None, ends_at: datetime | None, as_of_at: datetime) -> bool:
    return starts_at is not None and starts_at <= as_of_at and (ends_at is None or as_of_at < ends_at)


def _coordinate(value: object, limit: int) -> float:
    if type(value) not in (int, float) or not -limit <= value <= limit:
        raise ValueError("WGS84 좌표가 필요합니다.")
    return float(value)


def _bounding_box(value: object) -> tuple[float, float, float, float]:
    if not isinstance(value, list) or len(value) != 4:
        raise ValueError("수집 경계 좌표가 필요합니다.")
    return (_coordinate(value[0], 180), _coordinate(value[1], 90),
            _coordinate(value[2], 180), _coordinate(value[3], 90))


def _covers_radius(
    west: float, south: float, east: float, north: float, latitude: float, longitude: float, radius_m: float,
) -> bool:
    if not math.isfinite(radius_m) or radius_m <= 0:
        return False
    angular_radius = radius_m / _EARTH_RADIUS_M
    latitude_span = math.degrees(angular_radius)
    if abs(latitude) + latitude_span >= 90:
        return False
    longitude_span = math.degrees(math.asin(math.sin(angular_radius) / math.cos(math.radians(latitude))))
    radius_west = longitude - longitude_span
    radius_east = longitude + longitude_span
    return (
        -180 <= west <= radius_west and radius_east <= east <= 180
        and south <= latitude - latitude_span and latitude + latitude_span <= north
    )


def _distance_m(latitude: float, longitude: float, point_latitude: float, point_longitude: float) -> float:
    latitude_delta = math.radians(point_latitude - latitude)
    longitude_delta = math.radians(point_longitude - longitude)
    haversine = math.sin(latitude_delta / 2) ** 2 + (
        math.cos(math.radians(latitude)) * math.cos(math.radians(point_latitude)) * math.sin(longitude_delta / 2) ** 2
    )
    return 2 * _EARTH_RADIUS_M * math.asin(math.sqrt(min(haversine, 1.0)))
