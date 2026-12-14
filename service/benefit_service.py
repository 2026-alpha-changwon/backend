"""현재 배정 범위에서 복지혜택과 신청지원 이력을 조회하고 저장합니다."""

from dataclasses import asdict
from datetime import date, datetime
from typing import Any
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

from psycopg import Connection
from psycopg.types.json import Jsonb

from data.benefit_jurisdiction import LEGAL_DONGS, REFERENCE_DATE, SOURCE_URL
from dto.benefit_dto import (
    BenefitAdministrativeDong, BenefitJurisdiction, BenefitPrecheckStatus, BenefitScreening, BenefitSupportState,
    ClientBenefitActionData, ClientBenefitActionRequest, ClientBenefitListData,
)
from service.benefit_screening import CandidateAssessment, age_on, evaluate_candidate
from service.client_service import VISIBLE_CLIENTS_CTE
from service.contact_service import get_contact_client
from util.errors import ApiError


_CURRENT_GUIDANCE = """
    SELECT bv.id AS benefit_version_id, bv.rule_version, bv.support_target,
           bv.criteria_text, bv.application_method, bv.application_start_rule,
           bv.required_documents, bv.proxy_allowed, bv.proxy_conditions,
           bv.unverified_conditions, bv.source_url, bv.reference_date, bv.reviewed_at, bv.candidate_rules,
           CASE WHEN (bv.rule_version, bv.source_url) IN (
                ('CARE-2026-02', 'https://www.gov.kr/portal/service/serviceInfo/SSE000000050'),
                ('CARE-2026-03', 'https://www.gov.kr/portal/service/serviceInfo/SSE000000050'),
                ('PENSION-2026-01', 'https://m.korea.kr/briefing/pressReleaseView.do?newsId=156737807')
           ) THEN 'VERIFIED' ELSE 'UNVERIFIED' END AS source_status
    FROM benefit_versions bv
    WHERE bv.benefit_id = b.id
      AND bv.effective_from <= (transaction_timestamp() AT TIME ZONE 'Asia/Seoul')::date
      AND (bv.effective_to IS NULL OR (transaction_timestamp() AT TIME ZONE 'Asia/Seoul')::date < bv.effective_to)
      AND bv.reviewed_at <= transaction_timestamp()
"""
_SEOUL = ZoneInfo("Asia/Seoul")
_SCREENING_COLUMNS = """
    bs.benefit_version_id, bv.rule_version, bs.status, bs.reason, bs.missing_conditions,
    bs.screened_at, bs.input_version, bs.input_snapshot
"""
_CONFIRMED_RECEIPTS = """
    COALESCE((
        SELECT jsonb_agg(jsonb_build_object(
            'benefit_id', received.benefit_id, 'source_system', program.source_system,
            'external_id', program.external_id, 'receipt_status', received.receipt_status,
            'receipt_evidence', received.receipt_evidence, 'receipt_verified_at', received.receipt_verified_at,
            'receipt_verified_by', received.receipt_verified_by
        ) ORDER BY received.benefit_id)
        FROM client_benefits received
        JOIN benefits program ON program.id = received.benefit_id
        WHERE received.client_id = c.id AND received.receipt_status = 'CONFIRMED'
    ), '[]'::jsonb) AS confirmed_receipts
"""
_LATEST_PENSION_INPUT = """
    LEFT JOIN LATERAL (
        SELECT id AS profile_id, field_evidence -> 'basic_pension' AS pension_evidence
        FROM client_profiles WHERE client_id = c.id ORDER BY revision DESC LIMIT 1
    ) latest ON true
"""

_SUPPORT_PROGRESS = {
    "NEEDS_REVIEW": 0, "GUIDED": 1, "DOCUMENTS_PREPARING": 2, "APPLICATION_ASSISTED": 3, "APPLIED": 4,
}
_SUPPORT_ACTIONS = {
    "GUIDED": "GUIDED", "DOCUMENTS_PREPARED": "DOCUMENTS_PREPARING",
    "APPLICATION_ASSISTED": "APPLICATION_ASSISTED", "APPLIED": "APPLIED",
}
_RECEIPT_FIELDS = ("receipt_status", "receipt_evidence", "receipt_verified_at", "receipt_verified_by")


def list_client_benefits(connection: Connection, user_id: UUID, client_id: UUID) -> ClientBenefitListData:
    client = connection.execute(
        VISIBLE_CLIENTS_CTE + f"""
        SELECT c.input_version, c.birth_date, c.region_id, c.region_name, latest.profile_id, latest.pension_evidence,
               transaction_timestamp() AS observed_at,
               (transaction_timestamp() AT TIME ZONE 'Asia/Seoul')::date AS evaluated_on,
               {_CONFIRMED_RECEIPTS}
        FROM visible_clients c
        {_LATEST_PENSION_INPUT}
        WHERE c.id = %(client_id)s
        """,
        {"user_id": user_id, "client_id": client_id},
    ).fetchone()
    if client is None:
        raise ApiError("CLIENT_NOT_FOUND", "대상자를 찾을 수 없습니다.", status_code=404)

    rows = connection.execute(
        f"""
        SELECT cb.*, cb.id AS client_benefit_id, b.name, b.type, b.source_system, b.is_active,
               to_jsonb(guidance) AS guidance, to_jsonb(screening) AS screening,
               coalesce(history.actions, '[]'::jsonb) AS action_history
        FROM client_benefits cb
        JOIN benefits b ON b.id = cb.benefit_id
        LEFT JOIN LATERAL ({_CURRENT_GUIDANCE}) guidance ON true
        LEFT JOIN LATERAL (
            SELECT {_SCREENING_COLUMNS}
            FROM benefit_screenings bs
            JOIN benefit_versions bv ON bv.id = bs.benefit_version_id AND bv.benefit_id = b.id
            WHERE bs.client_benefit_id = cb.id AND bs.screened_at <= transaction_timestamp()
            ORDER BY (bs.benefit_version_id = guidance.benefit_version_id) DESC NULLS LAST,
                     bs.input_version DESC, bs.screened_at DESC, bs.id DESC
            LIMIT 1
        ) screening ON true
        LEFT JOIN LATERAL (
            SELECT jsonb_agg(to_jsonb(history_row) ORDER BY history_row.occurred_at DESC, history_row.action_id DESC)
                   AS actions
            FROM (
                SELECT ba.id AS action_id, ba.benefit_version_id, bv.rule_version, ba.actor_id,
                       ba.contact_id, COALESCE(ba.contact_link_status,
                           CASE WHEN ba.contact_id IS NULL THEN 'UNKNOWN' ELSE 'LINKED' END) AS contact_link_status,
                       ba.occurred_at, ba.action, ba.reason, ba.before_state, ba.after_state
                FROM benefit_actions ba
                JOIN benefit_versions bv ON bv.id = ba.benefit_version_id AND bv.benefit_id = b.id
                WHERE ba.client_benefit_id = cb.id
            ) history_row
        ) history ON true
        WHERE cb.client_id = %(client_id)s
        ORDER BY b.name, cb.id
        """,
        {"client_id": client_id},
    ).fetchall()
    for row in rows:
        guidance = row["guidance"]
        saved = _saved_screening(row["screening"], guidance, client)
        preview = _preview_screening(guidance, client) if guidance and (saved is None or saved.stale) else None
        row["screening"] = saved if saved is not None else preview
        row["current_screening"] = preview if saved is not None and saved.stale else None
        row["precheck_status"] = _precheck_status(preview or saved, row["receipt_status"], row["support_status"])

    available = connection.execute(
        f"""
        SELECT b.id AS benefit_id, b.name, b.type, b.source_system,
               to_jsonb(guidance) AS guidance
        FROM benefits b
        JOIN LATERAL ({_CURRENT_GUIDANCE}) guidance ON true
        WHERE b.is_active AND NOT EXISTS (
            SELECT 1 FROM client_benefits cb WHERE cb.benefit_id = b.id AND cb.client_id = %s
        )
        ORDER BY b.name, b.id
        """,
        (client_id,),
    ).fetchall()
    for program in available:
        preview = _preview_screening(program["guidance"], client)
        program.update(preview.model_dump(include={
            "status", "reason", "missing_conditions", "evaluated_on", "age",
            "application_timing", "income_standard_year", "income_check_status",
        }))
        program["precheck_status"] = _precheck_status(preview)
    return ClientBenefitListData(
        client_id=client_id, items=rows, available_guidance=available, jurisdiction=_jurisdiction(connection, client),
    )


def record_client_benefit_action(
    connection: Connection, user_id: UUID, client_id: UUID, benefit_id: UUID,
    body: ClientBenefitActionRequest,
) -> ClientBenefitActionData:
    client = get_contact_client(connection, user_id, client_id, lock=True)
    assignment = _current_assignment(connection, user_id, client_id)
    if body.contact_id is not None:
        contact = connection.execute(
            """
            SELECT result FROM contact_records
            WHERE id = %s AND client_id = %s AND organization_id = %s AND region_id = %s AND worker_id = %s
            """,
            (body.contact_id, client_id, client["organization_id"], client["region_id"], user_id),
        ).fetchone()
        if not contact:
            raise ApiError("CONTACT_NOT_FOUND", "연결 가능한 연락 기록이 없습니다.", status_code=404)
        if contact["result"] != "SUCCESS":
            raise ApiError("CONTACT_NOT_SUCCESSFUL", "성공한 방문 또는 전화만 연결할 수 있습니다.", status_code=422)
    program = connection.execute(
        f"""
        SELECT b.is_active, guidance.*
        FROM benefits b
        LEFT JOIN LATERAL ({_CURRENT_GUIDANCE}) guidance ON true
        WHERE b.id = %s
        """,
        (benefit_id,),
    ).fetchone()
    if program is None:
        raise ApiError("BENEFIT_NOT_FOUND", "복지혜택을 찾을 수 없습니다.", status_code=404)

    request_id = uuid4()
    previous = _claim_request(connection, user_id, client_id, benefit_id, request_id, body)
    if previous is not None:
        return previous
    benefit = connection.execute(
        "SELECT * FROM client_benefits WHERE client_id = %s AND benefit_id = %s FOR NO KEY UPDATE",
        (client_id, benefit_id),
    ).fetchone()
    is_new = benefit is None
    if (None if is_new else benefit["version"]) != body.expected_version:
        raise _version_conflict()
    if is_new and not program["is_active"]:
        raise ApiError("BENEFIT_NOT_FOUND", "현재 안내 가능한 복지혜택을 찾을 수 없습니다.", status_code=404)
    if program["benefit_version_id"] is None:
        raise ApiError("BENEFIT_GUIDANCE_UNAVAILABLE", "현재 적용되는 혜택 안내를 확인해 주세요.", status_code=409)
    if body.benefit_version_id is not None and body.benefit_version_id != program["benefit_version_id"]:
        raise ApiError("BENEFIT_GUIDANCE_CONFLICT", "혜택 안내가 변경되었습니다. 최신 안내를 확인해 주세요.", status_code=409)

    if is_new:
        benefit = connection.execute(
            """
            INSERT INTO client_benefits (id, client_id, benefit_id)
            VALUES (%s, %s, %s)
            ON CONFLICT (client_id, benefit_id) DO NOTHING
            RETURNING *
            """,
            (uuid4(), client_id, benefit_id),
        ).fetchone()
        if benefit is None:
            raise _version_conflict()

    client_benefit_id = benefit["id"]
    now = connection.execute("SELECT clock_timestamp() AS now").fetchone()["now"]
    before = BenefitSupportState.model_validate(benefit)
    after = _next_state(before, body, now, user_id)
    version = connection.execute(
        """
        UPDATE client_benefits
        SET version = version + %(version_increment)s, updated_at = greatest(updated_at, %(now)s),
            support_status = %(support_status)s, resume_status = %(resume_status)s,
            receipt_status = %(receipt_status)s, receipt_evidence = %(receipt_evidence)s,
            receipt_verified_at = %(receipt_verified_at)s, receipt_verified_by = %(receipt_verified_by)s,
            first_discovered_at = %(first_discovered_at)s, first_discovered_by = %(first_discovered_by)s
        WHERE id = %(id)s AND version = %(expected_version)s
        RETURNING version
        """,
        {
            **after.model_dump(), "now": now, "id": client_benefit_id,
            "expected_version": benefit["version"], "version_increment": 0 if is_new else 1,
        },
    ).fetchone()
    if version is None:
        raise _version_conflict()

    if any(getattr(after, field) != getattr(before, field) for field in _RECEIPT_FIELDS):
        connection.execute(
            """
            UPDATE clients
            SET input_version = input_version + 1, updated_at = greatest(updated_at, %s),
                calculation_status = 'PENDING', calculation_run_id = NULL, calculation_started_at = NULL,
                calculation_finished_at = NULL, calculation_error_code = NULL
            WHERE id = %s
            """,
            (now, client_id),
        )

    action = _record_action(
        connection, user_id, client, assignment["id"], client_benefit_id, program["benefit_version_id"],
        request_id, body, now, before, after,
    )
    screening, screening_id = _ensure_current_screening(connection, client_id, client_benefit_id, program)
    result = ClientBenefitActionData(
        benefit_id=benefit_id, client_benefit_id=client_benefit_id, benefit_version_id=program["benefit_version_id"],
        version=version["version"], action_record={**action, "rule_version": program["rule_version"]},
        screening=screening, precheck_status=_precheck_status(screening, after.receipt_status, after.support_status),
        **after.model_dump(),
    )
    resource_ids = [str(client_benefit_id), str(action["action_id"])]
    if screening_id is not None:
        resource_ids.append(str(screening_id))
    connection.execute(
        """
        UPDATE mutation_requests
        SET result_payload = %s, completed_at = clock_timestamp(), updated_at = clock_timestamp()
        WHERE id = %s
        """,
        (
            Jsonb({
                "schema_version": 1, "resource_ids": resource_ids,
                "response": result.model_dump(mode="json"),
            }),
            request_id,
        ),
    )
    return result


def _preview_screening(guidance: dict[str, Any], client: dict[str, Any]) -> BenefitScreening:
    return _render_screening(guidance, _evaluate_guidance(guidance, client))


def _evaluate_guidance(guidance: dict[str, Any], client: dict[str, Any]) -> CandidateAssessment:
    receipts = _screening_receipts(guidance, client)
    return evaluate_candidate(
        guidance["candidate_rules"], guidance["unverified_conditions"], client["birth_date"], client["evaluated_on"],
        confirmed_receipt_types=frozenset((row["source_system"], row["external_id"]) for row in receipts),
        pension_evidence=client.get("pension_evidence"), observed_at=client.get("observed_at"),
    )


def _render_screening(guidance: dict[str, Any], evaluation: CandidateAssessment) -> BenefitScreening:
    return BenefitScreening(
        benefit_version_id=guidance["benefit_version_id"], rule_version=guidance["rule_version"],
        status=evaluation.status, reason=evaluation.reason, missing_conditions=evaluation.missing_conditions,
        screened_at=None, stale=False, evaluated_on=evaluation.evaluated_on, age=evaluation.age,
        application_timing=asdict(evaluation.application_timing) if evaluation.application_timing else None,
        income_standard_year=evaluation.income_standard_year, income_check_status=evaluation.income_check_status,
    )


def _screening_receipts(guidance: dict[str, Any], client: dict[str, Any]) -> list[dict[str, Any]]:
    rule = guidance["candidate_rules"].get("receipt_evidence")
    if not isinstance(rule, dict) or rule.get("condition") not in guidance["unverified_conditions"]:
        return []
    return [
        receipt for receipt in client.get("confirmed_receipts", [])
        if receipt["receipt_status"] == "CONFIRMED"
        and receipt["external_id"] == rule.get("benefit_external_id")
        and receipt["source_system"] == rule.get("source_system")
    ]


def _precheck_status(
    screening: BenefitScreening | None, receipt_status: str = "UNKNOWN", support_status: str = "NEEDS_REVIEW",
) -> BenefitPrecheckStatus:
    if receipt_status == "CONFIRMED":
        return "RECEIVING"
    if support_status == "DEFERRED":
        return "ON_HOLD"
    if screening is None or screening.stale or screening.status == "INCOMPLETE":
        return "CHECK_REQUIRED"
    return screening.status


def _jurisdiction(connection: Connection, client: dict[str, Any]) -> BenefitJurisdiction:
    codes = connection.execute(
        """
        SELECT code, code_system, source_url, reference_date FROM region_codes
        WHERE region_id = %(region_id)s AND code_system IN ('MOIS_ADMIN_DONG', 'MOIS_LEGAL_DONG')
          AND valid_from <= %(evaluated_on)s AND (valid_to IS NULL OR %(evaluated_on)s < valid_to)
          AND reference_date <= %(evaluated_on)s
        """,
        client,
    ).fetchall()
    legal_codes = {row["code"] for row in codes if row["code_system"] == "MOIS_LEGAL_DONG"}
    legal_code = next(iter(legal_codes)) if len(legal_codes) == 1 else None
    admin_codes = [row for row in codes if row["code_system"] == "MOIS_ADMIN_DONG"]
    if len(admin_codes) == 1:
        known = admin_codes[0]
        return BenefitJurisdiction(
            status="RESOLVED", legal_dong_code=legal_code,
            administrative_dongs=[BenefitAdministrativeDong(code=known["code"], name=client["region_name"])],
            source_url=known["source_url"], reference_date=known["reference_date"],
        )
    mappings = LEGAL_DONGS.get(legal_code) if legal_code and client["evaluated_on"] >= REFERENCE_DATE else None
    if not mappings:
        return BenefitJurisdiction(status="UNKNOWN", legal_dong_code=legal_code)
    return BenefitJurisdiction(
        status="RESOLVED" if len(mappings) == 1 else "AMBIGUOUS", legal_dong_code=legal_code,
        administrative_dongs=[BenefitAdministrativeDong(code=code, name=name) for code, name in mappings],
        source_url=SOURCE_URL, reference_date=REFERENCE_DATE,
    )


def _saved_screening(
    row: dict[str, Any] | None, guidance: dict[str, Any] | None, client: dict[str, Any],
) -> BenefitScreening | None:
    if row is None:
        return None
    screened_at = row["screened_at"]
    if isinstance(screened_at, str):
        screened_at = datetime.fromisoformat(screened_at)
    evaluated_on = screened_at.astimezone(_SEOUL).date()
    snapshot = row["input_snapshot"]
    saved_client = snapshot.get("client")
    birth_date = client["birth_date"]
    if isinstance(saved_client, dict) and "birth_date" in saved_client:
        try:
            birth_date = date.fromisoformat(saved_client["birth_date"])
        except (TypeError, ValueError):
            birth_date = None
    age = age_on(birth_date, evaluated_on)
    rules = guidance.get("candidate_rules", {}) if guidance else {}
    assessment = snapshot.get("assessment")
    profile_id = client.get("profile_id")
    profile_id = str(profile_id) if profile_id is not None else None
    saved_profile_id = saved_client.get("profile_id") if isinstance(saved_client, dict) else None
    stale = (
        guidance is None
        or str(row["benefit_version_id"]) != str(guidance["benefit_version_id"])
        or row["input_version"] != client["input_version"]
        or age != age_on(client["birth_date"], client["evaluated_on"])
        or (rules.get("schema_version") == 2 and not isinstance(assessment, dict))
        or ("application_timing" in rules and evaluated_on.replace(day=1) != client["evaluated_on"].replace(day=1))
        or ("income_threshold" in rules and profile_id != saved_profile_id)
    )
    if not isinstance(assessment, dict):
        assessment = {}
    return BenefitScreening.model_validate({
        **row, **{key: assessment.get(key) for key in ("application_timing", "income_standard_year", "income_check_status")},
        "evaluated_on": evaluated_on, "age": age, "stale": stale,
    })


def _ensure_current_screening(
    connection: Connection, client_id: UUID, client_benefit_id: UUID, guidance: dict[str, Any],
) -> tuple[BenefitScreening, UUID | None]:
    client = connection.execute(
        f"""
        SELECT c.birth_date, c.region_id, c.input_version, latest.profile_id, latest.pension_evidence,
               transaction_timestamp() AS observed_at,
               (transaction_timestamp() AT TIME ZONE 'Asia/Seoul')::date AS evaluated_on,
               CASE WHEN cb.receipt_status <> 'UNKNOWN' THEN jsonb_build_object(
                   'benefit_id', cb.benefit_id, 'receipt_status', cb.receipt_status,
                   'receipt_evidence', cb.receipt_evidence, 'receipt_verified_at', cb.receipt_verified_at,
                   'receipt_verified_by', cb.receipt_verified_by
               ) END AS receipt, {_CONFIRMED_RECEIPTS}
        FROM clients c
        JOIN client_benefits cb ON cb.client_id = c.id
        {_LATEST_PENSION_INPUT}
        WHERE c.id = %s AND cb.id = %s
        """,
        (client_id, client_benefit_id),
    ).fetchone()
    row = connection.execute(
        f"""
        SELECT {_SCREENING_COLUMNS}
        FROM benefit_screenings bs
        JOIN benefit_versions bv ON bv.id = bs.benefit_version_id
        WHERE bs.client_benefit_id = %s AND bs.benefit_version_id = %s AND bs.input_version = %s
          AND bs.screened_at <= transaction_timestamp()
        ORDER BY bs.screened_at DESC, bs.id DESC
        LIMIT 1
        """,
        (client_benefit_id, guidance["benefit_version_id"], client["input_version"]),
    ).fetchone()
    current = _saved_screening(row, guidance, client)
    if current is not None and not current.stale:
        return current, None

    evaluation = _evaluate_guidance(guidance, client)
    screening = _render_screening(guidance, evaluation).model_copy(update={"screened_at": client["observed_at"]})
    screening_id = uuid4()
    receipts = _screening_receipts(guidance, client)
    if client["receipt"] is not None:
        receipts.append(client["receipt"])
    snapshot = {
        "schema_version": 1,
        "client": {
            "id": str(client_id), "input_version": client["input_version"],
            "birth_date": client["birth_date"].isoformat() if client["birth_date"] else None,
            "region_id": str(client["region_id"]),
            "profile_id": str(client["profile_id"]) if client["profile_id"] else None,
        },
        "evaluation": {"age": screening.age, "evaluated_on": screening.evaluated_on.isoformat()},
        "receipts": receipts,
        "contacts": [],
        "external_inputs": [],
    }
    if guidance["candidate_rules"].get("schema_version") == 2:
        snapshot["assessment"] = screening.model_dump(
            mode="json", include={"application_timing", "income_standard_year", "income_check_status"},
        )
    if evaluation.income_evidence:
        snapshot["verified_income_evidence"] = evaluation.income_evidence
    connection.execute(
        """
        INSERT INTO benefit_screenings (
            id, client_benefit_id, benefit_version_id, input_version, screened_at, status, reason,
            missing_conditions, input_snapshot
        )
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
        """,
        (
            screening_id, client_benefit_id, screening.benefit_version_id, client["input_version"],
            screening.screened_at, screening.status, screening.reason, screening.missing_conditions, Jsonb(snapshot),
        ),
    )
    return screening, screening_id


def _current_assignment(connection: Connection, user_id: UUID, client_id: UUID) -> dict[str, Any]:
    assignment = connection.execute(
        """
        SELECT id FROM client_assignments
        WHERE worker_id = %s AND client_id = %s AND starts_at <= transaction_timestamp()
          AND (ends_at IS NULL OR transaction_timestamp() < ends_at)
        ORDER BY starts_at DESC, id
        LIMIT 1
        FOR SHARE
        """,
        (user_id, client_id),
    ).fetchone()
    if assignment is None:
        raise ApiError("CLIENT_NOT_FOUND", "대상자를 찾을 수 없습니다.", status_code=404)
    return assignment


def _claim_request(
    connection: Connection, user_id: UUID, client_id: UUID, benefit_id: UUID, request_id: UUID,
    body: ClientBenefitActionRequest,
) -> ClientBenefitActionData | None:
    request_payload = {
        "schema_version": 1, "target_id": str(benefit_id), "expected_version": body.expected_version,
        "body": {
            "client_id": str(client_id),
            **body.model_dump(mode="json", exclude={"request_key", "expected_version"}, exclude_none=True),
        },
    }
    claimed = connection.execute(
        """
        INSERT INTO mutation_requests (
            id, actor_id, operation, request_key, request_payload, result_payload, completed_at
        )
        VALUES (%s, %s, 'BENEFIT_UPDATE', %s, %s, '{}'::jsonb, transaction_timestamp())
        ON CONFLICT (actor_id, operation, request_key) DO NOTHING
        RETURNING id
        """,
        (request_id, user_id, body.request_key, Jsonb(request_payload)),
    ).fetchone()
    if claimed is not None:
        return None
    previous = connection.execute(
        """
        SELECT request_payload, result_payload FROM mutation_requests
        WHERE actor_id = %s AND operation = 'BENEFIT_UPDATE' AND request_key = %s
        """,
        (user_id, body.request_key),
    ).fetchone()
    if previous["request_payload"] != request_payload:
        raise ApiError("REQUEST_KEY_CONFLICT", "같은 요청 키에 다른 입력을 사용할 수 없습니다.", status_code=409)
    return ClientBenefitActionData.model_validate(previous["result_payload"]["response"])


def _next_state(
    before: BenefitSupportState, body: ClientBenefitActionRequest, now: datetime, actor_id: UUID,
) -> BenefitSupportState:
    changes = {}
    if body.action == "DISCOVERED":
        if before.first_discovered_at is not None:
            raise ApiError("BENEFIT_STATE_CONFLICT", "이미 발굴한 혜택입니다.", status_code=409)
        changes = {"first_discovered_at": now, "first_discovered_by": actor_id}
    elif body.action in ("RECEIPT_VERIFIED", "RECEIPT_CORRECTED"):
        if body.action == "RECEIPT_CORRECTED" and before.receipt_status != "CONFIRMED":
            raise ApiError("BENEFIT_STATE_CONFLICT", "기관 확인 수급 상태만 정정할 수 있습니다.", status_code=409)
        if body.action == "RECEIPT_VERIFIED" and before.receipt_status == "CONFIRMED" and body.receipt_status != "CONFIRMED":
            raise ApiError(
                "BENEFIT_RECEIPT_CORRECTION_REQUIRED", "기관 확인 수급 상태를 바꾸려면 수급 정정을 기록해 주세요.",
                status_code=409,
            )
        if body.receipt_verified_at > now:
            raise ApiError("INVALID_REQUEST", "수급 확인 일시에 미래 시각을 입력할 수 없습니다.", status_code=422)
        if before.receipt_verified_at is not None and body.receipt_verified_at < before.receipt_verified_at:
            raise ApiError("BENEFIT_STATE_CONFLICT", "최근 수급 확인보다 앞선 확인 일시입니다.", status_code=409)
        changes = {
            "receipt_status": body.receipt_status, "receipt_evidence": body.receipt_evidence,
            "receipt_verified_at": body.receipt_verified_at, "receipt_verified_by": actor_id,
        }
    elif body.action == "RESUMED":
        if before.support_status != "DEFERRED":
            raise ApiError("BENEFIT_STATE_CONFLICT", "보류 중인 혜택만 다시 진행할 수 있습니다.", status_code=409)
        changes = {"support_status": before.resume_status, "resume_status": None}
    elif body.action == "DEFERRED":
        if before.support_status == "DEFERRED":
            raise ApiError("BENEFIT_STATE_CONFLICT", "이미 보류 중인 혜택입니다.", status_code=409)
        changes = {"support_status": "DEFERRED", "resume_status": before.support_status}
    else:
        if before.support_status == "DEFERRED":
            raise ApiError("BENEFIT_STATE_CONFLICT", "보류를 해제한 뒤 지원 상태를 진행해 주세요.", status_code=409)
        next_status = _SUPPORT_ACTIONS[body.action]
        if _SUPPORT_PROGRESS[next_status] > _SUPPORT_PROGRESS[before.support_status]:
            changes = {"support_status": next_status}
    return BenefitSupportState.model_validate({**before.model_dump(), **changes})


def _record_action(
    connection: Connection, user_id: UUID, client: dict[str, Any], assignment_id: UUID,
    client_benefit_id: UUID, benefit_version_id: UUID, request_id: UUID, body: ClientBenefitActionRequest,
    now: datetime, before: BenefitSupportState, after: BenefitSupportState,
) -> dict[str, Any]:
    return connection.execute(
        """
        INSERT INTO benefit_actions (
            id, client_benefit_id, benefit_version_id, actor_id, organization_id, region_id,
            assignment_id, occurred_at, action, before_state, after_state, reason, mutation_request_id, action_index,
            contact_id, contact_link_status
        )
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 1, %s, %s)
        RETURNING contact_id, contact_link_status, id AS action_id, benefit_version_id, actor_id, occurred_at, action, reason, before_state, after_state
        """,
        (
            uuid4(), client_benefit_id, benefit_version_id, user_id,
            client["organization_id"], client["region_id"], assignment_id, now, body.action,
            Jsonb(before.model_dump(mode="json")), Jsonb(after.model_dump(mode="json")), body.reason, request_id,
            body.contact_id, "LINKED" if body.contact_id else "STANDALONE",
        ),
    ).fetchone()


def _version_conflict() -> ApiError:
    return ApiError("VERSION_CONFLICT", "혜택 지원 정보가 변경되었습니다. 최신 정보를 확인해 주세요.", status_code=409)
