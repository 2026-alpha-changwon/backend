"""기관과 담당 범위 안에서 보고 기간별 활동 근거와 접수 시간을 집계합니다."""

from collections import Counter
from datetime import timedelta

from dto.report_dto import ActivityReport, CrisisAcceptanceReport, EvidenceReviewReport, ReportReferral
from service.client_service import VISIBLE_CLIENTS_CTE
from service.plan_query_service import _PLAN_ROWS


_CONTACTS = VISIBLE_CLIENTS_CTE + """
SELECT c.id AS contact_id, c.client_id, c.channel, c.result, c.occurred_at,
       c.crisis_detected, c.crisis_recorded_at, c.no_action_reason
FROM contact_records c JOIN visible_clients v ON v.id = c.client_id
WHERE c.worker_id = %(user_id)s AND c.organization_id = v.organization_id
  AND c.occurred_at >= %(period_start)s AND c.occurred_at < %(period_end)s
  AND c.occurred_at <= %(queried_at)s AND c.created_at <= %(queried_at)s
ORDER BY c.occurred_at, c.id
"""

_BENEFITS = VISIBLE_CLIENTS_CTE + """
SELECT cb.client_id, cb.benefit_id, a.id AS action_id, a.action, a.occurred_at, a.contact_id,
       coalesce(a.contact_link_status, CASE WHEN a.contact_id IS NULL THEN 'UNKNOWN' ELSE 'LINKED' END)
           AS contact_link_status,
       c.channel AS contact_channel, c.occurred_at AS contact_occurred_at
FROM benefit_actions a
JOIN client_benefits cb ON cb.id = a.client_benefit_id
JOIN visible_clients v ON v.id = cb.client_id
LEFT JOIN contact_records c ON c.id = a.contact_id AND c.client_id = cb.client_id
                           AND c.organization_id = v.organization_id AND c.result = 'SUCCESS'
WHERE a.actor_id = %(user_id)s AND a.organization_id = v.organization_id
  AND a.occurred_at >= %(period_start)s AND a.occurred_at < %(period_end)s
  AND a.occurred_at <= %(queried_at)s AND a.created_at <= %(queried_at)s
  AND (a.action <> 'DISCOVERED' OR a.id = (
       SELECT first_action.id FROM benefit_actions first_action
       WHERE first_action.client_benefit_id = cb.id AND first_action.action = 'DISCOVERED'
       ORDER BY first_action.occurred_at, first_action.id LIMIT 1
  ))
ORDER BY a.occurred_at, a.id
"""

# 과거 위기 시각 누락은 등록 기간에 누락 수만 표시하고 경과시간에 대입하지 않습니다.
_REFERRALS = VISIBLE_CLIENTS_CTE + """
SELECT r.id AS referral_id, r.contact_id, c.client_id, c.occurred_at, c.crisis_recorded_at,
       r.status, r.requested_at, r.accepted_at, r.completed_at,
       c.crisis_detected IS TRUE AND coalesce(c.crisis_recorded_at, c.created_at) >= %(period_start)s
           AND coalesce(c.crisis_recorded_at, c.created_at) < %(period_end)s AS crisis_in_period
FROM referrals r JOIN contact_records c ON c.id = r.contact_id
JOIN visible_clients v ON v.id = c.client_id
WHERE r.requested_by = %(user_id)s AND c.organization_id = v.organization_id
  AND r.requested_at <= %(queried_at)s AND r.created_at <= %(queried_at)s
  AND ((r.requested_at >= %(period_start)s AND r.requested_at < %(period_end)s)
    OR (r.completed_at >= %(period_start)s AND r.completed_at < %(period_end)s AND r.completed_at <= %(queried_at)s)
    OR (c.crisis_detected IS TRUE AND coalesce(c.crisis_recorded_at, c.created_at) >= %(period_start)s
        AND coalesce(c.crisis_recorded_at, c.created_at) < %(period_end)s))
ORDER BY r.requested_at, r.id
"""

_REVIEWS = _PLAN_ROWS + """
SELECT last_event.evidence_reviewed
FROM plan_rows p
LEFT JOIN LATERAL (
    SELECT e.evidence_reviewed FROM care_plan_events e
    WHERE e.plan_id = p.plan_id AND e.action = 'CONFIRMED' AND e.occurred_at <= %(queried_at)s
    ORDER BY e.plan_version DESC LIMIT 1
) last_event ON true
WHERE p.week_start = %(week_start)s AND p.review_status = 'CONFIRMED'
"""


def _percent(count, total):
    return round(100 * count / total, 2) if total else None


def review_report(connection, params):
    rows = connection.execute(_REVIEWS, params).fetchall()
    counts = Counter(row["evidence_reviewed"] for row in rows)
    return EvidenceReviewReport(
        denominator=len(rows), numerator=counts[True], unmeasured_count=counts[None],
        rate_percent=None if counts[None] else _percent(counts[True], len(rows)),
        status="UNMEASURED" if counts[None] else "AVAILABLE" if rows else "UNAVAILABLE",
    )


_LIMIT = timedelta(hours=72)


def _hours(start, end):
    if start is None or end is None or end < start:
        return None
    return (end - start).total_seconds() / 3600


def _measurement(row, now):
    if not row["crisis_in_period"]:
        return None
    start, accepted = row["crisis_recorded_at"], row["accepted_at"]
    if start is None:
        return "MISSING_TIME"
    if not row["occurred_at"] <= start <= row["requested_at"]:
        return "INVALID_ORDER"
    if accepted is None:
        if row["status"] == "REJECTED":
            return "REJECTED_BEFORE_ACCEPTANCE"
        return "PENDING" if row["status"] == "REQUESTED" else "MISSING_TIME"
    if not row["requested_at"] <= accepted <= now:
        return "INVALID_ORDER"
    return "MEASURED"


def referral_metrics(rows, now):
    counts = Counter()
    elapsed = []
    evidence = []
    for row in rows:
        start, accepted = row["crisis_recorded_at"], row["accepted_at"]
        measurement = _measurement(row, now)
        counts[measurement] += 1
        within = None
        if measurement == "MEASURED":
            elapsed.append(accepted - start)
            within = elapsed[-1] <= _LIMIT
            counts["WITHIN"] += int(within)
        elif measurement == "PENDING" and now - start > _LIMIT:
            counts["OVERDUE"] += 1
        evidence.append(ReportReferral(
            **row, crisis_measurement=measurement, within_72_hours=within,
            crisis_to_acceptance_hours=_hours(start, accepted) if measurement == "MEASURED" else None,
            contact_to_acceptance_hours=_hours(row["occurred_at"], accepted),
            request_to_acceptance_hours=_hours(row["requested_at"], accepted),
        ))
    return evidence, CrisisAcceptanceReport(
        numerator=counts["WITHIN"], denominator=len(elapsed),
        rate_percent=_percent(counts["WITHIN"], len(elapsed)), status="AVAILABLE" if elapsed else "UNMEASURED",
        average_hours=sum(elapsed, timedelta()).total_seconds() / 3600 / len(elapsed) if elapsed else None,
        pending_count=counts["PENDING"], overdue_pending_count=counts["OVERDUE"],
        rejected_before_acceptance_count=counts["REJECTED_BEFORE_ACCEPTANCE"],
        missing_time_count=counts["MISSING_TIME"], invalid_order_count=counts["INVALID_ORDER"],
    )


def activity_report(connection, params):
    def in_period(when):
        return when is not None and params["period_start"] <= when < params["period_end"] and when <= params["queried_at"]

    contacts = connection.execute(_CONTACTS, params).fetchall()
    actions = connection.execute(_BENEFITS, params).fetchall()
    referrals, crisis = referral_metrics(connection.execute(_REFERRALS, params).fetchall(), params["queried_at"])
    requested = [r for r in referrals if in_period(r.requested_at)]
    completed = sum(r.completed_at is not None and r.completed_at <= params["queried_at"] for r in requested)
    successes = Counter(c["channel"] for c in contacts if c["result"] == "SUCCESS")
    discovered = [a for a in actions if a["action"] == "DISCOVERED"]
    assisted = {(a["client_id"], a["benefit_id"]) for a in actions if a["action"] == "APPLICATION_ASSISTED"}
    return ActivityReport(
        visit_count=successes["VISIT"], phone_count=successes["PHONE"],
        crisis_count=sum(c["crisis_detected"] is True for c in contacts),
        no_action_count=sum(bool(c["no_action_reason"]) for c in contacts),
        discovered_count=len(discovered),
        visit_discovered_count=sum(a["contact_channel"] == "VISIT" for a in discovered),
        application_assisted_count=len(assisted), referral_requested_count=len(requested),
        referral_completed_count=sum(in_period(r.completed_at) for r in referrals),
        requested_then_completed_count=completed, referral_completion_rate_percent=_percent(completed, len(requested)),
        crisis_acceptance=crisis, contacts=contacts, benefit_actions=actions, referrals=referrals,
    )
