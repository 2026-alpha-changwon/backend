"""R06 계산 입력을 고정하고 결과와 기여도를 함께 저장합니다."""

import logging
from datetime import datetime
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

from psycopg import Connection, DataError, IntegrityError
from psycopg.types.json import Jsonb

from data.risk_sources import CachedRiskSource
from service.client_service import VISIBLE_CLIENTS_CTE
from service.contact_service import get_contact_client
from service.risk_calculator import RiskCalculation, RiskConfigurationError, RiskInput, calculate_risk
from service.risk_inputs import can_reuse_result, external_sources
from util.errors import ApiError


logger = logging.getLogger(__name__)
_PROFILE_FIELDS = (
    "income_band", "household_type", "fall_history", "mobility",
    "health_flags", "cooling_vulnerable", "heating_vulnerable",
)
_INPUTS_SQL = VISIBLE_CLIENTS_CTE + """
SELECT c.id, c.input_version, c.birth_date, c.region_id, c.source_label, c.basic_info_checked_at,
       c.latitude, c.longitude, c.location_source, c.location_checked_at,
       statement_timestamp() AS as_of_at, to_jsonb(profile) AS profile,
       contact.id AS contact_id, contact.occurred_at AS last_success_at,
       model.id AS model_id, model.normalization_rules, model.grade_boundaries,
       coalesce(factors.items, '[]'::jsonb) AS model_factors,
       previous.as_of_at AS previous_as_of_at,
       previous.input_snapshot -> 'external_inputs' AS previous_external_inputs
FROM visible_clients c
LEFT JOIN LATERAL (
    SELECT id, revision, income_band, household_type, fall_history, mobility, health_flags,
           cooling_vulnerable, heating_vulnerable, field_evidence
    FROM client_profiles WHERE client_id = c.id
    ORDER BY revision DESC LIMIT 1
) profile ON true
LEFT JOIN LATERAL (
    SELECT id, occurred_at FROM contact_records
    WHERE client_id = c.id AND result = 'SUCCESS' AND occurred_at <= statement_timestamp()
    ORDER BY occurred_at DESC, created_at DESC, id DESC LIMIT 1
) contact ON true
LEFT JOIN LATERAL (
    SELECT id, normalization_rules, grade_boundaries FROM risk_models
    WHERE status = 'PUBLISHED' AND published_at <= transaction_timestamp()
    ORDER BY published_at DESC, id DESC LIMIT 1
) model ON true
LEFT JOIN LATERAL (
    SELECT jsonb_agg(jsonb_build_object('code', factor_code, 'weight', weight::text)
                     ORDER BY sort_order, factor_code) AS items
    FROM risk_model_factors WHERE risk_model_id = model.id
) factors ON true
LEFT JOIN risk_snapshots previous
  ON c.calculation_status IN ('COMPLETE', 'INCOMPLETE')
 AND previous.run_id = c.calculation_run_id AND previous.client_id = c.id
 AND previous.input_version = c.input_version AND previous.risk_model_id = model.id
WHERE c.id = %(client_id)s
"""


def recalculate_risk(
    connection: Connection,
    user_id: UUID,
    client_id: UUID,
    *,
    force: bool = False,
    skip_if_unpublished: bool = False,
) -> None:
    """기존 쓰기 트랜잭션에서 대상자 단위로 계산을 직렬화합니다."""
    get_contact_client(connection, user_id, client_id, lock=True)
    row = connection.execute(_INPUTS_SQL, {"user_id": user_id, "client_id": client_id}).fetchone()
    if row is None:
        raise ApiError("CLIENT_NOT_FOUND", "대상자를 찾을 수 없습니다.", status_code=404)
    if row["model_id"] is None:
        if skip_if_unpublished:
            return
        raise ApiError("RISK_MODEL_UNPUBLISHED", "게시된 위험점수 산식이 없습니다.", status_code=409)
    sources = external_sources(row)
    external_inputs = [item.snapshot for item in sources.values()]
    if not force and can_reuse_result(row, external_inputs):
        return

    run_id = uuid4()
    connection.execute(
        """
        UPDATE clients
        SET calculation_status = 'RUNNING', calculation_run_id = %s, calculation_started_at = %s,
            calculation_finished_at = NULL, calculation_error_code = NULL
        WHERE id = %s AND input_version = %s
        """,
        (run_id, row["as_of_at"], client_id, row["input_version"]),
    )
    try:
        result = calculate_risk_for_row(row, sources)
    except RiskConfigurationError:
        logger.warning("게시된 위험점수 산식의 설정을 사용할 수 없습니다. model_id=%s", row["model_id"])
        _finish_run(connection, row, run_id, "FAILED", "RISK_MODEL_INVALID")
        return
    except Exception as error:
        logger.error("위험점수 계산에 실패했습니다. error_type=%s", type(error).__name__)
        _finish_run(connection, row, run_id, "FAILED", "RISK_CALCULATION_FAILED")
        return

    try:
        with connection.transaction():
            _save_result(connection, row, run_id, result, external_inputs)
            _finish_run(connection, row, run_id, result.completeness)
    except (DataError, IntegrityError) as error:
        logger.error("위험점수 결과를 저장할 수 없습니다. error_type=%s", type(error).__name__)
        _finish_run(connection, row, run_id, "FAILED", "RISK_CALCULATION_FAILED")


def calculate_risk_for_row(
    row: dict[str, Any], sources: dict[str, CachedRiskSource], *, require_known_at: datetime | None = None,
) -> RiskCalculation:
    inputs = _risk_inputs(row, sources)
    if require_known_at is not None:
        for field, item in inputs.items():
            if item.reference_at is not None and item.reference_at > require_known_at:
                inputs[field] = RiskInput(None, "UNAVAILABLE", item.source_label, item.source_url,
                                          missing_reason="기준시각 이후 확인한 자료입니다.")
    return calculate_risk(
        row["as_of_at"], inputs,
        {factor["code"]: Decimal(factor["weight"]) for factor in row["model_factors"]},
        row["normalization_rules"], row["grade_boundaries"],
    )


def _risk_inputs(row: dict[str, Any], sources: dict[str, CachedRiskSource]) -> dict[str, RiskInput]:
    profile = row["profile"] or {}
    inputs = {field: _profile_input(profile, field) for field in _PROFILE_FIELDS}
    birth_date = row["birth_date"]
    inputs["birth_date"] = RiskInput(
        value=birth_date, status="KNOWN" if birth_date is not None else "MISSING",
        source_label=row["source_label"], reference_at=row["basic_info_checked_at"],
        missing_reason="생년월일 자료가 없습니다." if birth_date is None else None,
    )
    inputs["last_success_at"] = RiskInput(
        value=row["last_success_at"], status="KNOWN",
        source_label="방문 및 전화 기록", reference_at=row["last_success_at"],
    )
    has_location = row["latitude"] is not None and row["longitude"] is not None
    inputs["nearest_distance_m"] = RiskInput(
        value=None, status="UNAVAILABLE" if has_location else "MISSING",
        source_label="보행노인 사고다발지역 자료",
        missing_reason=(
            "완전한 사고다발지역 자료가 없습니다." if has_location else "거주지 좌표 자료가 없습니다."
        ),
    )
    inputs["weather_alerts"] = RiskInput(
        value=None, status="UNAVAILABLE", source_label="기상특보 자료",
        missing_reason="거주 지역의 유효한 기상특보 자료가 없습니다.",
    )
    for field, source in sources.items():
        inputs[field] = RiskInput(
            source.value, "KNOWN", source.source_label, source.source_url, source.reference_at,
            evidence_text=source.evidence_text,
        )
    return inputs


def _profile_input(profile: dict[str, Any], field: str) -> RiskInput:
    evidence = profile.get("field_evidence", {}).get(field)
    if not isinstance(evidence, dict):
        evidence = {}
    value = profile.get(field)
    status = evidence.get("status")
    if status not in ("KNOWN", "UNCONFIRMED", "UNAVAILABLE") or (status == "KNOWN" and value is None):
        status = "MISSING"
    checked_at = _parse_checked_at(evidence.get("checked_at"))
    return RiskInput(
        value=value if status == "KNOWN" else None, status=status,
        source_label=evidence.get("source_label") or "대상자 프로필", source_url=evidence.get("source_url"),
        reference_at=checked_at,
        missing_reason=(evidence.get("missing_reason") or "확인된 프로필 자료가 없습니다.") if status != "KNOWN" else None,
    )


def _parse_checked_at(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        timestamp = datetime.fromisoformat(value)
    except ValueError:
        return None
    return timestamp if timestamp.tzinfo is not None else None


def _input_snapshot(row: dict[str, Any], external_inputs: list[dict[str, Any]]) -> dict:
    profile = row["profile"]
    birth_date = row["birth_date"]
    contacts = []
    if row["contact_id"] is not None:
        contacts.append({
            "id": str(row["contact_id"]), "occurred_at": row["last_success_at"].isoformat(), "result": "SUCCESS",
        })
    return {
        "schema_version": 1,
        "client": {
            "id": str(row["id"]), "input_version": row["input_version"],
            "profile_id": profile["id"] if profile else None,
            "birth_date": birth_date.isoformat() if birth_date else None, "region_id": str(row["region_id"]),
        },
        "profile": profile, "receipts": [], "contacts": contacts, "external_inputs": external_inputs,
    }


def _save_result(
    connection: Connection, row: dict[str, Any], run_id: UUID, result: RiskCalculation,
    external_inputs: list[dict[str, Any]],
) -> None:
    snapshot_id = uuid4()
    connection.execute(
        """
        INSERT INTO risk_snapshots (
            id, client_id, input_version, risk_model_id, run_id, as_of_at, started_at, calculated_at,
            completeness, score, grade, input_snapshot
        )
        VALUES (%s, %s, %s, %s, %s, %s, %s, greatest(%s, clock_timestamp()), %s, %s, %s, %s)
        """,
        (
            snapshot_id, row["id"], row["input_version"], row["model_id"], run_id,
            row["as_of_at"], row["as_of_at"], row["as_of_at"],
            result.completeness, result.score, result.grade, Jsonb(_input_snapshot(row, external_inputs)),
        ),
    )
    with connection.cursor() as cursor:
        cursor.executemany(
            """
            INSERT INTO risk_factors (
                id, risk_snapshot_id, factor_code, input_status, raw_input, normalized_value,
                weight, contribution, evidence_text, source_label, source_url, reference_at, missing_reason
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            """,
            [
                (
                    uuid4(), snapshot_id, factor.factor_code, factor.input_status, Jsonb(factor.raw_input),
                    factor.normalized_value, factor.weight, factor.contribution, factor.evidence_text,
                    factor.source_label, factor.source_url, factor.reference_at, factor.missing_reason,
                )
                for factor in result.factors
            ],
        )


def _finish_run(
    connection: Connection, row: dict[str, Any], run_id: UUID, status: str, error_code: str | None = None,
) -> None:
    updated = connection.execute(
        """
        WITH model_state AS (
            SELECT (
                SELECT id FROM risk_models
                WHERE status = 'PUBLISHED' AND published_at <= statement_timestamp()
                ORDER BY published_at DESC, id DESC LIMIT 1
            ) = %(model_id)s AS matches
        )
        UPDATE clients AS client
        SET calculation_status = CASE WHEN model_state.matches THEN %(status)s::text ELSE 'PENDING' END,
            calculation_run_id = CASE WHEN model_state.matches THEN client.calculation_run_id END,
            calculation_started_at = CASE WHEN model_state.matches THEN client.calculation_started_at END,
            calculation_finished_at = CASE WHEN model_state.matches
                THEN greatest(client.calculation_started_at, clock_timestamp()) END,
            calculation_error_code = CASE WHEN model_state.matches THEN %(error_code)s::text END,
            updated_at = greatest(client.updated_at, clock_timestamp())
        FROM model_state
        WHERE client.id = %(id)s AND client.input_version = %(input_version)s
          AND client.calculation_run_id = %(run_id)s AND client.calculation_status = 'RUNNING'
        """,
        {
            "status": status, "error_code": error_code, "id": row["id"], "input_version": row["input_version"],
            "model_id": row["model_id"], "run_id": run_id,
        },
    )
    if updated.rowcount != 1:
        raise ApiError("RISK_RUN_CONFLICT", "위험점수 입력이 변경되었습니다. 다시 시도해 주세요.", status_code=409)
