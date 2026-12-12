"""한국시간 주초에 담당자별 확인율의 기준 명단을 고정합니다."""

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from typing import Literal
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

from psycopg import Connection
from psycopg.types.json import Jsonb

from config.settings import get_settings
from data.risk_sources import RiskCacheFiles, capture_risk_cache_files, weather_input_expired
from service.risk_calculation_service import calculate_risk_for_row
from service.risk_inputs import external_sources


SEOUL = ZoneInfo("Asia/Seoul")
POLICY_VERSION = "WEEKLY_TOP20_V1"
_POLICY = {
    "timezone": "Asia/Seoul",
    "week_start_rule": "MONDAY_00:00",
    "top_fraction": 0.2,
    "rounding": "CEIL",
    "tie_rule": ["SCORE_DESC", "LAST_SUCCESS_KST_DATE_ASC_NULLS_FIRST", "CLIENT_ID_ASC"],
    "missing_rule": "EXCLUDE_UNSCORED_OR_EXPIRED",
    "assignment_attribution": "BASELINE_WORKER_WITH_SUCCESS_AFTER_HANDOFF",
    "successful_results": ["SUCCESS"],
    "source_rule": "COLLECTED_AND_VALID_AT_BASELINE",
}

_MODEL_SQL = """
SELECT model.id AS model_id, model.version_code, model.normalization_rules, model.grade_boundaries,
       (SELECT jsonb_agg(jsonb_build_object('code', factor_code, 'weight', weight::text)
                         ORDER BY sort_order, factor_code)
        FROM risk_model_factors WHERE risk_model_id = model.id AND created_at <= %(baseline)s) AS model_factors
FROM risk_models model
WHERE status = 'PUBLISHED' AND created_at <= %(baseline)s AND published_at <= %(baseline)s
ORDER BY published_at DESC, id DESC
LIMIT 1
"""
_WORKERS_SQL = """
SELECT worker.id AS worker_id, worker.organization_id,
       greatest(worker.updated_at, organization.updated_at) > %(baseline)s AS uncertain_scope
FROM users worker JOIN organizations organization ON organization.id = worker.organization_id
WHERE worker.is_active AND organization.is_active
  AND worker.created_at <= %(baseline)s AND organization.created_at <= %(baseline)s
  AND NOT EXISTS (
      SELECT 1 FROM weekly_snapshots snapshot
      WHERE snapshot.worker_id = worker.id AND snapshot.organization_id = worker.organization_id
        AND snapshot.week_start = %(week_start)s
  )
ORDER BY worker.organization_id, worker.id
"""
_ROSTER_SQL = """
WITH assignments AS (
    SELECT c.id AS client_id, c.region_id, a.id AS assignment_id,
           c.birth_date, c.source_label, c.basic_info_checked_at, c.location_source, c.location_checked_at,
           CASE WHEN c.location_checked_at IS NULL OR c.location_checked_at <= %(baseline)s THEN c.latitude END AS latitude,
           CASE WHEN c.location_checked_at IS NULL OR c.location_checked_at <= %(baseline)s THEN c.longitude END AS longitude,
           greatest(c.updated_at, a.updated_at, region.updated_at, district.updated_at) > %(baseline)s AS uncertain_scope,
           a.starts_at
    FROM client_assignments a
    JOIN clients c ON c.id = a.client_id
    JOIN regions region ON region.id = c.region_id
    JOIN regions district ON district.id = region.parent_id
    WHERE a.worker_id = %(worker_id)s AND a.created_at <= %(baseline)s AND c.created_at <= %(baseline)s
      AND c.organization_id = %(organization_id)s
      AND a.starts_at <= %(baseline)s AND (a.ends_at IS NULL OR a.ends_at > %(baseline)s)
      AND region.valid_from <= %(week_start)s AND (region.valid_to IS NULL OR region.valid_to > %(week_start)s)
      AND district.valid_from <= %(week_start)s AND (district.valid_to IS NULL OR district.valid_to > %(week_start)s)
      AND EXISTS (
          SELECT 1 FROM organization_regions allowed
          WHERE allowed.organization_id = c.organization_id
            AND allowed.region_id IN (region.id, district.id)
            AND allowed.created_at <= %(baseline)s
      )
      AND EXISTS (
          SELECT 1 FROM user_regions allowed
          WHERE allowed.user_id = a.worker_id AND allowed.region_id IN (region.id, district.id)
            AND allowed.created_at <= %(baseline)s
      )
)
SELECT DISTINCT ON (a.client_id) a.*, to_jsonb(profile) AS profile, contact.last_success_at
FROM assignments a
LEFT JOIN LATERAL (
    SELECT p.id, p.income_band, p.household_type, p.fall_history, p.mobility, p.health_flags,
           p.cooling_vulnerable, p.heating_vulnerable, p.field_evidence
    FROM client_profiles p
    WHERE p.client_id = a.client_id AND p.created_at <= %(baseline)s
    ORDER BY p.revision DESC, p.id DESC LIMIT 1
) profile ON true
LEFT JOIN LATERAL (
    SELECT max(occurred_at) AS last_success_at
    FROM contact_records
    WHERE client_id = a.client_id AND result = 'SUCCESS'
      AND occurred_at < %(baseline)s AND created_at <= %(baseline)s
) contact ON true
ORDER BY a.client_id, a.uncertain_scope DESC, a.starts_at DESC, a.assignment_id ASC
"""
_INSERT_BASELINE = """
INSERT INTO weekly_snapshots (id, organization_id, worker_id, week_start,
                              period_start, period_end, baseline_at, policy_version, policy_snapshot)
VALUES (%(snapshot_id)s, %(organization_id)s, %(worker_id)s, %(week_start)s,
        %(baseline)s, %(period_end)s, %(baseline)s, %(policy_version)s, %(policy)s)
ON CONFLICT (organization_id, worker_id, week_start) DO NOTHING
RETURNING id
"""
_INSERT_MEMBER = """
INSERT INTO weekly_members (id, weekly_snapshot_id, client_id, assignment_id, region_id,
                            score, grade, rank, selected_top20, exclusion_reason)
VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
"""


@dataclass(frozen=True)
class BaselineCapture:
    status: Literal["CAPTURED", "OUTSIDE_CAPTURE_WINDOW", "MODEL_UNAVAILABLE"]
    week_start: date | None = None
    created_count: int = 0
    uncertain_count: int = 0


@dataclass(frozen=True)
class Candidate:
    client_id: UUID
    assignment_id: UUID
    region_id: UUID
    score: Decimal | None
    grade: str | None
    last_success_on: date | None
    exclusion_reason: str | None


def capture_weekly_baselines(connection: Connection, *, captured_at: datetime | None = None) -> BaselineCapture:
    """호출자가 읽기 스냅샷과 기준 명단 저장을 하나의 거래로 관리합니다."""
    if captured_at is None:
        captured_at = connection.execute("SELECT transaction_timestamp() AS captured_at").fetchone()["captured_at"]
    captured_at = captured_at.astimezone(SEOUL)
    week_start = captured_at.date()
    baseline = datetime.combine(week_start, time.min, tzinfo=SEOUL)
    if week_start.weekday() != 0 or captured_at >= baseline + timedelta(minutes=1):
        return BaselineCapture("OUTSIDE_CAPTURE_WINDOW")

    params = {"baseline": baseline, "week_start": week_start, "period_end": baseline + timedelta(days=7)}
    workers = connection.execute(_WORKERS_SQL, params).fetchall()
    if not workers:
        return BaselineCapture("CAPTURED", week_start)
    model = connection.execute(_MODEL_SQL, params).fetchone()
    if model is None or not model["model_factors"]:
        return BaselineCapture("MODEL_UNAVAILABLE", week_start)

    cache_dir = get_settings().cache_dir
    cache_files = capture_risk_cache_files(cache_dir, baseline) if cache_dir is not None else {}
    created_count = 0
    uncertain_count = 0
    for worker in workers:
        scope = {**params, **worker}
        if worker["uncertain_scope"]:
            uncertain_count += 1
            continue
        rows = connection.execute(_ROSTER_SQL, scope).fetchall()
        if any(row["uncertain_scope"] for row in rows):
            uncertain_count += 1
            continue
        candidates, sources = _assess_roster(rows, model, baseline, cache_files)
        policy = {
            **_POLICY, "baseline_at": baseline.isoformat(), "risk_model_id": str(model["model_id"]),
            "risk_model_version": model["version_code"], "external_sources": sources,
        }
        snapshot_id = uuid4()
        baseline_row = connection.execute(
            _INSERT_BASELINE,
            {**scope, "snapshot_id": snapshot_id, "policy_version": POLICY_VERSION, "policy": Jsonb(policy)},
        ).fetchone()
        if baseline_row is not None:
            records = _member_records(snapshot_id, candidates)
            if records:
                with connection.cursor() as cursor:
                    cursor.executemany(_INSERT_MEMBER, records)
            created_count += 1
    return BaselineCapture("CAPTURED", week_start, created_count, uncertain_count)


def _assess_roster(
    rows: Iterable[dict], model: dict, baseline: datetime, cache_files: RiskCacheFiles,
) -> tuple[list[Candidate], list[dict]]:
    cache_dir = get_settings().cache_dir
    candidates = []
    dataset_info = {}
    for row in rows:
        inputs = {**row, **model, "as_of_at": baseline}
        sources = external_sources(inputs, cache_files=cache_files)
        result = calculate_risk_for_row(inputs, sources, require_known_at=baseline)
        exclusion = None
        if result.completeness != "COMPLETE":
            expired = cache_dir is not None and "weather_alerts" not in sources and weather_input_expired(
                cache_dir, row["region_id"], baseline, cache_files=cache_files,
            )
            exclusion = "EXPIRED" if expired else "NOT_CALCULATED"
        last_success = row["last_success_at"]
        candidates.append(Candidate(
            row["client_id"], row["assignment_id"], row["region_id"], result.score, result.grade,
            last_success.astimezone(SEOUL).date() if last_success else None, exclusion,
        ))
        for source in sources.values():
            for key in ("dataset", "mapping_dataset"):
                metadata = source.snapshot.get(key)
                if metadata:
                    dataset_info[metadata["source_id"]] = {
                        name: metadata[name] for name in ("source_id", "dataset_version", "last_success_at")
                    }
    for dataset in cache_files.values():
        if isinstance(dataset, dict) and isinstance(source_id := dataset.get("source_id"), str):
            if source_id in dataset_info:
                dataset_info[source_id].update(
                    fetched_at=dataset["fetched_at"], cache_available_at=dataset.get("cache_available_at"),
                )
    return candidates, [dataset_info[key] for key in sorted(dataset_info)]


def _member_records(snapshot_id: UUID, candidates: list[Candidate]) -> list[tuple]:
    eligible = sorted(
        (row for row in candidates if row.score is not None),
        key=lambda row: (-(row.score or Decimal(0)), row.last_success_on or date.min, row.client_id),
    )
    ranks = {row.client_id: rank for rank, row in enumerate(eligible, start=1)}
    top_count = (len(eligible) + 4) // 5
    records = []
    for row in candidates:
        rank = ranks.get(row.client_id)
        records.append((
            uuid4(), snapshot_id, row.client_id, row.assignment_id, row.region_id,
            row.score, row.grade, rank, rank is not None and rank <= top_count, row.exclusion_reason,
        ))
    return records
