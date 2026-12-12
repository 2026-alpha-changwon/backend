"""R04 담당자의 대상자와 주간 업무를 같은 DB 스냅샷에서 집계합니다."""

from datetime import date, datetime
from uuid import UUID

from psycopg import Connection

from data.risk_sources import RiskCacheFiles
from dto.dashboard_dto import DashboardData, DashboardPlanCounts, DashboardQuery, DashboardRiskGradeCounts
from service.client_service import (
    RISK_SNAPSHOT_JOINS,
    RISK_STALE_EXPRESSION,
    VISIBLE_CLIENTS_CTE,
    current_risk_grade,
    unchecked_week_condition,
)
from service.plan_query_service import count_weekly_plans_by_channel
from util.errors import ApiError


_DASHBOARD_ROWS = VISIBLE_CLIENTS_CTE + f"""
SELECT c.region_id, c.latitude, c.longitude, c.location_source, c.location_checked_at,
       c.calculation_status, to_jsonb(snapshot) AS risk_snapshot,
       {RISK_STALE_EXPRESSION} AS risk_stale, current_model.normalization_rules,
       %(queried_at)s::timestamptz AS risk_observed_at,
       (
           SELECT max(contact.occurred_at) FROM contact_records contact
           WHERE contact.client_id = c.id AND contact.result = 'SUCCESS' AND contact.occurred_at <= %(queried_at)s
       ) AS last_success_at,
       {unchecked_week_condition("c.id")} AS unchecked_this_week,
       EXISTS (
           SELECT 1 FROM client_benefits benefit
           WHERE benefit.client_id = c.id AND benefit.support_status = 'NEEDS_REVIEW'
       ) AS needs_benefit_review
FROM visible_clients c
{RISK_SNAPSHOT_JOINS}
"""


def assignment_rows(connection: Connection, user_id: UUID, queried_at: datetime, week_start: date | None = None):
    """대시보드와 지역 현황에서 동일한 현재 배정 및 위험점수 입력을 읽습니다."""
    params = {"user_id": user_id, "unchecked_week_start": week_start, "queried_at": queried_at}
    return connection.execute(_DASHBOARD_ROWS, params).fetchall()


def get_dashboard(connection: Connection, user_id: UUID, query: DashboardQuery) -> DashboardData:
    context = connection.execute(
        "SELECT organization_id, transaction_timestamp() AS queried_at FROM users WHERE id = %s AND is_active",
        (user_id,),
    ).fetchone()
    if context is None:
        raise ApiError("AUTH_REQUIRED", "로그인이 필요합니다.", status_code=401)

    queried_at = context["queried_at"]
    clients = assignment_rows(connection, user_id, queried_at, query.week_start)
    risk_counts = dict.fromkeys(("LOW", "MEDIUM", "HIGH", "UNKNOWN"), 0)
    cache_files: RiskCacheFiles = {}
    for client in clients:
        risk_counts[current_risk_grade(client, cache_files=cache_files)] += 1

    plan_counts = count_weekly_plans_by_channel(
        connection, user_id, context["organization_id"], query.week_start, queried_at,
    )

    return DashboardData(
        week_start=query.week_start, queried_at=queried_at, assigned_count=len(clients),
        risk_grade_counts=DashboardRiskGradeCounts(**risk_counts),
        unchecked_count=sum(client["unchecked_this_week"] for client in clients),
        plan_counts=DashboardPlanCounts(**plan_counts),
        needs_benefit_review_count=sum(client["needs_benefit_review"] for client in clients),
    )
