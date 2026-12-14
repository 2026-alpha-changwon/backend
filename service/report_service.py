"""기존 주초 명단을 읽고 주간 성공 기록을 고유 대상자 단위로 집계합니다."""

from datetime import date, timedelta
from uuid import UUID

from psycopg import Connection

from dto.report_dto import MonthlyReportData, MonthlyReportQuery, WeeklyReportData, WeeklyReportQuery
from service.activity_service import activity_report, review_report
from util.errors import ApiError


_REPORT_CONTEXT = """
SELECT worker.organization_id, statement_timestamp() AS queried_at,
       %(week_start)s::date::timestamp AT TIME ZONE 'Asia/Seoul' AS period_start,
       %(end_date)s::date::timestamp AT TIME ZONE 'Asia/Seoul' AS period_end
FROM users worker JOIN organizations organization ON organization.id = worker.organization_id
WHERE worker.id = %(user_id)s AND worker.is_active AND organization.is_active
"""

_REPORT_COUNTS = """
WITH baseline AS (
    SELECT id, baseline_at, period_start, period_end, policy_version
    FROM weekly_snapshots
    WHERE organization_id = %(organization_id)s AND worker_id = %(user_id)s
      AND week_start = %(week_start)s AND baseline_at <= %(queried_at)s
), members AS (
    SELECT member.client_id, member.rank, member.selected_top20, member.exclusion_reason
    FROM weekly_members member JOIN baseline ON baseline.id = member.weekly_snapshot_id
), totals AS (
    SELECT count(*) AS assigned_count,
           count(*) FILTER (WHERE members.rank IS NOT NULL) AS eligible_count,
           count(*) FILTER (WHERE members.rank IS NULL) AS excluded_count,
           count(*) FILTER (WHERE members.selected_top20) AS denominator,
           count(*) FILTER (
               WHERE members.selected_top20 AND EXISTS (
                   SELECT 1 FROM contact_records contact
                   WHERE contact.client_id = members.client_id
                     AND contact.channel IN ('VISIT', 'PHONE') AND contact.result = 'SUCCESS'
                     AND contact.occurred_at >= baseline.period_start
                     AND contact.occurred_at < baseline.period_end
                     AND contact.occurred_at <= %(queried_at)s
                     AND contact.created_at <= %(queried_at)s
               )
           ) AS numerator
    FROM members CROSS JOIN baseline
), exclusions AS (
    SELECT coalesce(exclusion_reason, 'UNKNOWN') AS reason, count(*) AS excluded
    FROM members WHERE rank IS NULL GROUP BY 1
)
SELECT baseline.id AS snapshot_id, baseline.baseline_at, baseline.policy_version,
       baseline.period_start, baseline.period_end, totals.*,
       coalesce((SELECT jsonb_object_agg(reason, excluded) FROM exclusions), '{}'::jsonb) AS exclusion_counts
FROM baseline CROSS JOIN totals
"""


def get_weekly_report(connection: Connection, user_id: UUID, query: WeeklyReportQuery) -> WeeklyReportData:
    params = {"user_id": user_id, "week_start": query.week_start, "end_date": query.week_start + timedelta(days=7)}
    context = connection.execute(_REPORT_CONTEXT, params).fetchone()
    if context is None:
        raise ApiError("AUTH_REQUIRED", "로그인이 필요합니다.", status_code=401)

    queried_at = context["queried_at"]
    params.update(context)
    activity = activity_report(connection, params)
    reviews = review_report(connection, params)
    baseline = connection.execute(_REPORT_COUNTS, params).fetchone()
    if baseline is None:
        return WeeklyReportData(
            activity=activity, evidence_review=reviews,
            week_start=query.week_start, period_start=context["period_start"], period_end=context["period_end"],
            queried_at=queried_at, snapshot_id=None, baseline_at=None, policy_version=None, assigned_count=None,
            eligible_count=None, excluded_count=None, exclusion_counts=None, numerator=None, denominator=None,
            rate_percent=None, status="UNAVAILABLE", unavailable_reason="NO_BASELINE",
        )

    denominator = baseline["denominator"]
    rate_percent = round(baseline["numerator"] * 100 / denominator, 2) if denominator else None
    return WeeklyReportData(
        activity=activity, evidence_review=reviews,
        week_start=query.week_start, queried_at=queried_at, rate_percent=rate_percent,
        status="AVAILABLE" if denominator else "UNAVAILABLE",
        unavailable_reason=None if denominator else "NO_ELIGIBLE_MEMBERS", **baseline,
    )


def get_monthly_report(connection: Connection, user_id: UUID, query: MonthlyReportQuery) -> MonthlyReportData:
    start = date.fromisoformat(query.month + "-01")
    end = date(start.year + int(start.month == 12), start.month % 12 + 1, 1)
    params = {"user_id": user_id, "week_start": start, "end_date": end}
    context = connection.execute(_REPORT_CONTEXT, params).fetchone()
    if context is None:
        raise ApiError("AUTH_REQUIRED", "로그인이 필요합니다.", status_code=401)
    return MonthlyReportData(
        month=query.month, period_start=context["period_start"], period_end=context["period_end"],
        queried_at=context["queried_at"], activity=activity_report(connection, {**params, **context}),
    )
