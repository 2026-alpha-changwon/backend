"""R06의 최신 위험점수와 항목별 근거를 조회합니다."""

from uuid import UUID

from psycopg import Connection

from dto.risk_dto import RiskDetailData, RiskSnapshotData
from service.client_service import RISK_SNAPSHOT_JOINS, RISK_STALE_EXPRESSION, VISIBLE_CLIENTS_CTE, risk_snapshot_is_stale
from util.errors import ApiError

_RISK_QUERY = VISIBLE_CLIENTS_CTE + f"""
SELECT c.id AS client_id, c.input_version, c.calculation_status, c.calculation_error_code,
       c.latitude, c.longitude, c.location_source, c.location_checked_at, c.region_id,
       current_model.normalization_rules,
       statement_timestamp() AS risk_observed_at,
       (
           SELECT max(occurred_at) FROM contact_records
           WHERE client_id = c.id AND result = 'SUCCESS' AND occurred_at <= statement_timestamp()
       ) AS last_success_at,
       current_model.version_code AS current_model_version,
       to_jsonb(snapshot) AS snapshot_row, snapshot_model.version_code AS snapshot_model_version,
       {RISK_STALE_EXPRESSION} AS risk_stale,
       coalesce(factors.items, '[]'::jsonb) AS items
FROM visible_clients c
{RISK_SNAPSHOT_JOINS}
LEFT JOIN LATERAL (
    SELECT jsonb_agg(to_jsonb(factor) ORDER BY model_factor.sort_order, factor.factor_code) AS items
    FROM risk_factors factor
    LEFT JOIN risk_model_factors model_factor
        ON model_factor.risk_model_id = snapshot.risk_model_id AND model_factor.factor_code = factor.factor_code
    WHERE factor.risk_snapshot_id = snapshot.id
) factors ON true
WHERE c.id = %(client_id)s
"""


def get_risk_detail(connection: Connection, user_id: UUID, client_id: UUID) -> RiskDetailData:
    row = connection.execute(_RISK_QUERY, {"user_id": user_id, "client_id": client_id}).fetchone()
    if row is None:
        raise ApiError("CLIENT_NOT_FOUND", "대상자가 없거나 열람 권한이 없습니다.", status_code=404)

    snapshot_row = row.pop("snapshot_row")
    snapshot_model_version = row.pop("snapshot_model_version")
    factors = row.pop("items")
    snapshot = None
    if snapshot_row is not None:
        snapshot = RiskSnapshotData(
            **snapshot_row, snapshot_id=snapshot_row["id"], model_version=snapshot_model_version,
            stale=risk_snapshot_is_stale(row, snapshot_row), factors=factors,
            missing_factors=[factor["factor_code"] for factor in factors if factor["input_status"] != "KNOWN"],
        )
    return RiskDetailData(**row, snapshot=snapshot)
