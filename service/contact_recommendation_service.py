"""가상 사례용 권장일과 담당자가 검토할 기관별 조치를 조회합니다."""

from datetime import timedelta
from uuid import UUID
from zoneinfo import ZoneInfo

from psycopg import Connection

from dto.contact_dto import ContactRecommendations, NextCheckAdvice, ReferralAdvice
from service.referral_service import _eligible_organizations, _get_source_contact
from service.risk_query_service import get_risk_detail


_SERVICES = {
    "SAFETY-CHECK-2026-02": {
        "FALL": ("VISITING_HEALTH", "낙상", "방문건강 상담"),
        "COOLING": ("CLIMATE_SUPPORT", "냉방", "냉난방 지원"),
        "HEATING": ("CLIMATE_SUPPORT", "난방", "냉난방 지원"),
        "LIGHTING": ("HOUSING_IMPROVEMENT", "조명", "주거환경 개선"),
        "WALKING": ("MOBILITY_SUPPORT", "보행", "이동지원"),
        "MEAL": ("MEAL_SUPPORT", "식사", "급식 지원"),
        "EMERGENCY_CONTACT": ("WELLBEING_CHECK", "연락망", "안부 확인"),
    }
}


def next_check(contact, risk) -> NextCheckAdvice:
    def unavailable(status, reason):
        return NextCheckAdvice(status=status, reason=reason, recommended_next_check_date=None, interval_days=None)

    if contact["result"] != "SUCCESS":
        return unavailable("NOT_APPLICABLE", "성공한 방문과 전화에만 다음 확인일을 권장합니다.")
    snapshot_id = grade = None
    if contact["crisis_detected"]:
        days, reason = 1, "위기 표시가 있어 다음 날 확인을 권장합니다."
    elif not contact["latest_success"]:
        return unavailable("CHECK_REQUIRED", "이후 성공한 연락이 있어 최신 연락 기록에서 권장일을 확인해 주세요.")
    elif risk.calculation_status in ("PENDING", "RUNNING"):
        return unavailable("PENDING", "위험점수를 계산 중입니다.")
    else:
        snapshot = risk.snapshot
        if (risk.calculation_status != "COMPLETE" or not snapshot or snapshot.stale
                or snapshot.completeness != "COMPLETE" or snapshot.grade not in ("HIGH", "MEDIUM", "LOW")):
            return unavailable("CHECK_REQUIRED", "현재 유효한 위험등급이 없어 추가 확인이 필요합니다.")
        if not contact["matches_snapshot"]:
            return unavailable("CHECK_REQUIRED", "위험점수의 근거 연락과 조회한 연락이 달라 추가 확인이 필요합니다.")
        snapshot_id, grade = snapshot.snapshot_id, snapshot.grade
        days, label = {"HIGH": (3, "높음"), "MEDIUM": (7, "보통"), "LOW": (14, "낮음")}[grade]
        reason = f"위험등급이 {label}이므로 연락일에서 {days}일 뒤 확인을 권장합니다."
    on = contact["occurred_at"].astimezone(ZoneInfo("Asia/Seoul")).date()
    recommended = on + timedelta(days=days)
    return NextCheckAdvice(status="RECOMMENDED", recommended_next_check_date=recommended,
                           is_overdue=recommended < contact["as_of_at"].astimezone(ZoneInfo("Asia/Seoul")).date(),
                           interval_days=days, reason=reason, risk_grade=grade, risk_snapshot_id=snapshot_id)


def referral_advice(version_code, codes, organizations):
    mapping = _SERVICES.get(version_code, {})
    grouped = {}
    manual = []
    for code in codes:
        matched = False
        if code in mapping:
            service_type, label, action = mapping[code]
            for org in organizations:
                for service in org["services"]:
                    if service["service_type"] != service_type:
                        continue
                    matched = True
                    group = grouped.setdefault((org["id"], service_type), {
                        "organization_name": org["name"], "service_description": service["service_description"],
                        "question_codes": [], "labels": [], "action": action,
                    })
                    group["question_codes"].append(code)
                    group["labels"].append(label)
        if not matched:
            manual.append(code)
    items = [
        ReferralAdvice(
            target_organization_id=org_id, organization_name=group["organization_name"],
            service_type=service_type, service_description=group["service_description"],
            question_codes=group["question_codes"],
            reason=f"{', '.join(group['labels'])} 항목에서 위험을 확인했습니다.",
            requested_action=f"{group['action']} 가능 여부를 확인해 주세요.",
        ) for (org_id, service_type), group in grouped.items()
    ]
    return items, manual


def get_recommendations(connection: Connection, user_id: UUID, client_id: UUID, contact_id: UUID):
    contact = _get_source_contact(connection, user_id, client_id, contact_id)
    row = connection.execute(
        """
        SELECT c.id AS contact_id, c.checklist_version_id, v.version_code, c.result, c.occurred_at,
               c.crisis_detected, c.crisis_recorded_at, c.next_check_date, statement_timestamp() AS as_of_at,
               c.id = (SELECT recent.id FROM contact_records recent
                       WHERE recent.client_id = c.client_id AND recent.result = 'SUCCESS'
                         AND recent.occurred_at <= statement_timestamp()
                       ORDER BY recent.occurred_at DESC, recent.created_at DESC, recent.id DESC LIMIT 1)
                   AS latest_success,
               ARRAY(
                   SELECT q.question_code FROM contact_answers a
                   JOIN checklist_questions q ON q.id = a.question_id AND q.checklist_version_id = c.checklist_version_id
                   WHERE a.contact_id = c.id AND a.answer_code = 'RISK_FOUND' AND c.result = 'SUCCESS'
                   ORDER BY q.sort_order
               ) AS codes
        FROM contact_records c JOIN checklist_versions v ON v.id = c.checklist_version_id
        WHERE c.id = %s
        """, (contact_id,),
    ).fetchone()
    risk = None
    if row["result"] == "SUCCESS" and not row["crisis_detected"] and row["latest_success"]:
        risk = get_risk_detail(connection, user_id, client_id)
        row["matches_snapshot"] = risk.snapshot is not None and connection.execute(
            """
            SELECT input_snapshot #>> '{contacts,0,id}' = %s AS matches
            FROM risk_snapshots WHERE id = %s AND client_id = %s
            """, (str(contact_id), risk.snapshot.snapshot_id, client_id),
        ).fetchone()["matches"]
    organizations = _eligible_organizations(connection, contact, None) if row["codes"] else []
    referrals, manual = referral_advice(row["version_code"], row["codes"], organizations)
    return ContactRecommendations(**row, next_check=next_check(row, risk),
                                  referrals=referrals, manual_question_codes=manual)
