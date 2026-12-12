"""계산과 조회에서 위험점수 외부 자료와 결과 재사용 기준을 공유합니다."""

from dataclasses import replace
from datetime import datetime, timezone
from typing import Any
from zoneinfo import ZoneInfo

from config.settings import get_settings
from data.risk_sources import CachedRiskSource, RiskCacheFiles, load_environment_input, load_weather_input


_SEOUL = ZoneInfo("Asia/Seoul")


def external_sources(
    row: dict[str, Any], *, cache_files: RiskCacheFiles | None = None,
) -> dict[str, CachedRiskSource]:
    cache_dir = get_settings().cache_dir
    if cache_dir is None:
        return {}
    sources = {}
    if row["latitude"] is not None and row["longitude"] is not None:
        try:
            bands = row["normalization_rules"]["ENVIRONMENT"]["parameters"]["bands"]
            radius = max(float(band["max_m"]) for band in bands)
        except (KeyError, TypeError, ValueError, OverflowError):
            radius = 0.0
        if radius > 0:
            environment = load_environment_input(
                cache_dir, float(row["latitude"]), float(row["longitude"]), row["as_of_at"], radius,
                cache_files=cache_files,
            )
            if environment is not None:
                sources["nearest_distance_m"] = _with_location_evidence(row, environment)
    weather = load_weather_input(cache_dir, row["region_id"], row["as_of_at"], cache_files=cache_files)
    if weather is not None:
        sources["weather_alerts"] = weather
    return sources


def _with_location_evidence(row: dict[str, Any], source: CachedRiskSource) -> CachedRiskSource:
    location_source = row.get("location_source") or None
    location_checked_at = row.get("location_checked_at")
    if isinstance(location_checked_at, str):
        try:
            location_checked_at = datetime.fromisoformat(location_checked_at)
        except ValueError:
            location_checked_at = None
    checked_at = None
    if isinstance(location_checked_at, datetime) and location_checked_at.tzinfo is not None:
        checked_at = location_checked_at.astimezone(timezone.utc).isoformat()
    provenance = {"source_label": location_source, "checked_at": checked_at}
    evidence = f"{source.evidence_text} 거주지 좌표 출처는 {location_source or '미확인'}입니다."
    return replace(source, evidence_text=evidence, snapshot={**source.snapshot, "client_location": provenance})


def _comparison_input(item: dict[str, Any]) -> dict[str, Any]:
    """현재 캐시의 유효성은 로더에서 확인합니다. 계산 당시 원본은 수정하지 않습니다."""
    if item.get("status") != "KNOWN" or item.get("field") not in {"weather_alerts", "nearest_distance_m"}:
        return item
    result = item.copy()
    for key in ("dataset", "mapping_dataset"):
        metadata = item.get(key)
        if not isinstance(metadata, dict) or not metadata.get("dataset_version"):
            continue
        meta = metadata.copy()
        meta.pop("last_success_at", None)
        meta.pop("fetched_at", None)
        if key == "dataset" and item["field"] == "weather_alerts":
            meta.pop("source_sha256", None)
            if isinstance(meta.get("coverage"), dict):
                meta["coverage"] = {k: v for k, v in meta["coverage"].items() if k not in ("valid_from", "valid_to")}
        result[key] = meta
    return result


def can_reuse_result(row: dict[str, Any], external_inputs: list[dict[str, Any]]) -> bool:
    previous_at = row["previous_as_of_at"]
    as_of_at = row["as_of_at"]
    if (
        previous_at is None
        or previous_at > as_of_at
        or previous_at.astimezone(_SEOUL).date() != as_of_at.astimezone(_SEOUL).date()
        or row["previous_external_inputs"] is None
        or [_comparison_input(item) for item in row["previous_external_inputs"]]
        != [_comparison_input(item) for item in external_inputs]
    ):
        return False
    last_success = row["last_success_at"]
    if last_success is None:
        return True
    return (
        last_success <= previous_at
        and (previous_at - last_success).total_seconds() // 86_400 == (as_of_at - last_success).total_seconds() // 86_400
    )
