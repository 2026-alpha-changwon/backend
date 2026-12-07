"""기관 연계의 접근 범위와 내부 요청 이력을 관리합니다."""

from typing import Any
from uuid import UUID, uuid4

from psycopg import Connection
from psycopg.types.json import Jsonb
from pydantic import BaseModel

from dto.common_dto import PageData
from dto.referral_dto import (
    ReferralCreateRequest,
    ReferralData,
    ReferralDetailData,
    ReferralListQuery,
    ReferralOrganizationData,
    ReferralOrganizationQuery,
    ReferralStatusRequest,
)
from service.client_service import VISIBLE_CLIENTS_CTE
from service.contact_service import get_contact_client
from util.errors import ApiError


_REFERRAL_FROM = """
    FROM referrals referral
    JOIN contact_records contact ON contact.id = referral.contact_id
    JOIN clients client ON client.id = contact.client_id
    JOIN regions region ON region.id = contact.region_id
    JOIN regions district ON district.id = region.parent_id
    JOIN organizations source ON source.id = contact.organization_id
    JOIN organizations target ON target.id = referral.target_organization_id
    JOIN users sender ON sender.id = referral.requested_by
"""

_REFERRAL_FIELDS = """
    referral.id AS referral_id, referral.version, contact.client_id,
    client.name AS client_name, contact.id AS contact_id,
    region.id AS region_id, region.name AS region_name,
    jsonb_build_object('id', source.id, 'name', source.name) AS source_organization,
    jsonb_build_object('id', target.id, 'name', target.name) AS target_organization,
    jsonb_build_object('id', sender.id, 'name', sender.name) AS requested_by,
    referral.status, referral.reason, referral.requested_action, referral.due_date,
    referral.requested_at, referral.accepted_at, referral.completed_at, referral.rejected_at, referral.result
"""

# 수신기관의 처리 범위는 개인 대상자 조회와 독립적입니다.
_INCOMING_SCOPE = """
    target.is_active
    AND EXISTS (
        SELECT 1 FROM users processor
        WHERE processor.id = %(user_id)s AND processor.is_active
          AND processor.can_process_referrals
          AND processor.role IN ('WORKER', 'ADMIN')
          AND processor.organization_id = target.id
          AND EXISTS (
              SELECT 1 FROM organization_regions allowed
              WHERE allowed.organization_id = processor.organization_id
                AND allowed.region_id IN (region.id, district.id)
          )
          AND EXISTS (
              SELECT 1 FROM user_regions allowed
              WHERE allowed.user_id = processor.id AND allowed.region_id IN (region.id, district.id)
          )
    )
    AND region.valid_from <= (transaction_timestamp() AT TIME ZONE 'Asia/Seoul')::date
    AND (region.valid_to IS NULL OR (transaction_timestamp() AT TIME ZONE 'Asia/Seoul')::date < region.valid_to)
    AND district.valid_from <= (transaction_timestamp() AT TIME ZONE 'Asia/Seoul')::date
    AND (district.valid_to IS NULL OR (transaction_timestamp() AT TIME ZONE 'Asia/Seoul')::date < district.valid_to)
"""

_OUTGOING_SCOPE = """
    EXISTS (
        SELECT 1 FROM visible_clients visible
        WHERE visible.id = contact.client_id AND visible.organization_id = contact.organization_id
    )
"""

_TRANSITIONS = {
    "REQUESTED": {"IN_PROGRESS", "REJECTED"},
    "IN_PROGRESS": {"COMPLETED", "REJECTED"},
}


def list_referral_organizations(
    connection: Connection, user_id: UUID, client_id: UUID, query: ReferralOrganizationQuery,
) -> ReferralOrganizationData:
    contact = _get_source_contact(connection, user_id, client_id, query.contact_id)
    organizations = _eligible_organizations(connection, contact, query.service_type)
    return ReferralOrganizationData(
        contact_id=contact["id"], region_id=contact["region_id"],
        region_name=contact["region_name"], district_name=contact["district_name"], items=organizations,
    )


def list_client_referrals(
    connection: Connection, user_id: UUID, client_id: UUID, query: ReferralListQuery,
) -> PageData[ReferralData]:
    client = get_contact_client(connection, user_id, client_id)
    return _list_referrals(
        connection, "contact.client_id = %(client_id)s AND source.id = %(organization_id)s",
        {"client_id": client_id, "organization_id": client["organization_id"]}, query,
    )


def list_incoming_referrals(
    connection: Connection, user_id: UUID, query: ReferralListQuery,
) -> PageData[ReferralData]:
    actor = connection.execute(
        """
        SELECT processor.can_process_referrals
        FROM users processor
        JOIN organizations target ON target.id = processor.organization_id AND target.is_active
        WHERE processor.id = %s AND processor.is_active AND processor.role IN ('WORKER', 'ADMIN')
        """,
        (user_id,),
    ).fetchone()
    if not actor or not actor["can_process_referrals"]:
        raise ApiError("REFERRAL_PROCESS_FORBIDDEN", "연계 처리 권한이 필요합니다.", status_code=403)
    return _list_referrals(connection, _INCOMING_SCOPE, {"user_id": user_id}, query)


def get_referral(connection: Connection, user_id: UUID, referral_id: UUID) -> ReferralDetailData:
    row = connection.execute(
        VISIBLE_CLIENTS_CTE + f"""
        SELECT {_REFERRAL_FIELDS} {_REFERRAL_FROM}
        WHERE referral.id = %(referral_id)s AND (({_OUTGOING_SCOPE}) OR ({_INCOMING_SCOPE}))
        """,
        {"user_id": user_id, "referral_id": referral_id},
    ).fetchone()
    if row is None:
        raise _referral_not_found()
    return _with_events(connection, row)


def create_referral(
    connection: Connection, user_id: UUID, client_id: UUID, body: ReferralCreateRequest,
) -> ReferralDetailData:
    contact = _get_source_contact(connection, user_id, client_id, body.contact_id, lock=True)
    request = _claim_request(connection, user_id, "REFERRAL_CREATE", body.request_key, client_id, None, body)
    if isinstance(request, ReferralDetailData):
        return request

    organizations = _eligible_organizations(connection, contact, body.service_type, body.target_organization_id)
    if not organizations:
        raise ApiError(
            "REFERRAL_ORGANIZATION_UNAVAILABLE", "연락 기록의 지역과 업무에 맞는 기관을 선택해 주세요.",
            status_code=422,
        )

    referral_id = uuid4()
    saved = connection.execute(
        """
        INSERT INTO referrals (id, contact_id, requested_by, target_organization_id, reason,
                               requested_action, due_date, requested_at, mutation_request_id)
        VALUES (%s, %s, %s, %s, %s, %s, %s, clock_timestamp(), %s)
        RETURNING version, status, requested_at AS event_at, result
        """,
        (
            referral_id, body.contact_id, user_id, body.target_organization_id,
            body.reason, body.requested_action, body.due_date, request,
        ),
    ).fetchone()
    _record_event(connection, referral_id, user_id, request, saved, None, body.reason)
    return _complete_request(connection, referral_id, request)


def update_referral_status(
    connection: Connection, user_id: UUID, referral_id: UUID, body: ReferralStatusRequest,
) -> ReferralDetailData:
    params = {"referral_id": referral_id, "user_id": user_id}
    lock = connection.execute(
        f"""
        SELECT referral.id {_REFERRAL_FROM}
        WHERE referral.id = %(referral_id)s AND ({_INCOMING_SCOPE})
        FOR NO KEY UPDATE OF referral
        FOR SHARE OF target
        """,
        params,
    ).fetchone()
    if lock is None:
        raise _referral_not_found()

    # 잠금 대기 중 상태 또는 권한이 변경됐을 수 있습니다.
    previous = connection.execute(
        f"""
        SELECT referral.version, referral.status {_REFERRAL_FROM}
        WHERE referral.id = %(referral_id)s AND ({_INCOMING_SCOPE})
        """,
        params,
    ).fetchone()
    if previous is None:
        raise _referral_not_found()
    request = _claim_request(
        connection, user_id, "REFERRAL_UPDATE", body.request_key, referral_id, body.expected_version, body,
    )
    if isinstance(request, ReferralDetailData):
        return request
    if previous["version"] != body.expected_version:
        raise ApiError("VERSION_CONFLICT", "연계 정보가 변경되었습니다. 최신 정보를 확인해 주세요.", status_code=409)
    if body.status not in _TRANSITIONS.get(previous["status"], ()):
        raise ApiError("REFERRAL_STATE_CONFLICT", "현재 상태에서 요청한 상태로 바꿀 수 없습니다.", status_code=409)
    if body.status in {"COMPLETED", "REJECTED"} and body.result is None:
        raise ApiError("INVALID_REQUEST", "완료 결과 또는 반려 사유를 입력해 주세요.", status_code=422)

    saved = connection.execute(
        """
        WITH event_time AS (
            SELECT greatest(clock_timestamp(), updated_at, requested_at, accepted_at) AS at
            FROM referrals WHERE id = %(referral_id)s
        )
        UPDATE referrals referral
        SET status = %(status)s, version = version + 1, updated_at = event_time.at,
            accepted_at = CASE WHEN %(status)s = 'IN_PROGRESS' THEN event_time.at ELSE accepted_at END,
            completed_at = CASE WHEN %(status)s = 'COMPLETED' THEN event_time.at ELSE completed_at END,
            rejected_at = CASE WHEN %(status)s = 'REJECTED' THEN event_time.at ELSE rejected_at END,
            result = %(result)s
        FROM event_time WHERE referral.id = %(referral_id)s
        RETURNING version, status, updated_at AS event_at, result
        """,
        {"referral_id": referral_id, "status": body.status, "result": body.result},
    ).fetchone()
    _record_event(connection, referral_id, user_id, request, saved, previous["status"], body.reason)
    return _complete_request(connection, referral_id, request)


def _get_source_contact(
    connection: Connection, user_id: UUID, client_id: UUID, contact_id: UUID, *, lock: bool = False,
) -> dict[str, Any]:
    client = get_contact_client(connection, user_id, client_id, lock=lock)
    contact = connection.execute(
        """
        SELECT contact.id, contact.region_id, region.name AS region_name,
               district.id AS district_id, district.name AS district_name
        FROM contact_records contact
        JOIN regions region ON region.id = contact.region_id
        JOIN regions district ON district.id = region.parent_id
        WHERE contact.id = %s AND contact.client_id = %s AND contact.organization_id = %s
        """,
        (contact_id, client_id, client["organization_id"]),
    ).fetchone()
    if contact is None:
        raise ApiError("CONTACT_NOT_FOUND", "근거 연락 기록을 찾을 수 없습니다.", status_code=404)
    return contact


def _eligible_organizations(
    connection: Connection, contact: dict[str, Any], service_type: str | None, target_id: UUID | None = None,
) -> list[dict[str, Any]]:
    return connection.execute(
        """
        SELECT organization.id, organization.name, organization.phone,
               jsonb_agg(
                   jsonb_build_object('service_type', service.service_type,
                                      'service_description', service.service_description)
                   ORDER BY service.service_type
               ) AS services
        FROM organizations organization
        JOIN organization_service_types service ON service.organization_id = organization.id
        WHERE organization.is_active
          AND (%(target_id)s::uuid IS NULL OR organization.id = %(target_id)s)
          AND (%(service_type)s::text IS NULL OR service.service_type = %(service_type)s)
          AND EXISTS (
              SELECT 1 FROM organization_regions allowed
              WHERE allowed.organization_id = organization.id
                AND allowed.region_id IN (%(region_id)s, %(district_id)s)
          )
        GROUP BY organization.id
        ORDER BY organization.name, organization.id
        """,
        {
            "target_id": target_id, "service_type": service_type,
            "region_id": contact["region_id"], "district_id": contact["district_id"],
        },
    ).fetchall()


def _list_referrals(
    connection: Connection, scope: str, params: dict[str, Any], query: ReferralListQuery,
) -> PageData[ReferralData]:
    where = f" WHERE ({scope}) AND (%(status)s::text IS NULL OR referral.status = %(status)s)"
    params = {**params, "status": query.status}
    total = connection.execute("SELECT count(*) AS total " + _REFERRAL_FROM + where, params).fetchone()["total"]
    offset = (query.page - 1) * query.page_size
    rows = []
    if offset < total:
        rows = connection.execute(
            f"""
            SELECT {_REFERRAL_FIELDS} {_REFERRAL_FROM} {where}
            ORDER BY referral.requested_at DESC, referral.id ASC LIMIT %(limit)s OFFSET %(offset)s
            """,
            {**params, "limit": query.page_size, "offset": offset},
        ).fetchall()
    return PageData[ReferralData](
        items=[ReferralData.model_validate(row) for row in rows],
        page=query.page, page_size=query.page_size, total=total,
    )


def _with_events(connection: Connection, row: dict[str, Any]) -> ReferralDetailData:
    events = connection.execute(
        """
        SELECT event.id AS event_id, event.referral_version AS version,
               jsonb_build_object('id', actor.id, 'name', actor.name) AS actor, event.occurred_at,
               event.from_status, event.to_status, event.reason, event.result
        FROM referral_events event JOIN users actor ON actor.id = event.actor_id
        WHERE event.referral_id = %s
        ORDER BY event.referral_version
        """,
        (row["referral_id"],),
    ).fetchall()
    return ReferralDetailData(**row, events=events)


def _claim_request(
    connection: Connection, user_id: UUID, operation: str, request_key: str,
    target_id: UUID, expected_version: int | None, body: BaseModel,
) -> UUID | ReferralDetailData:
    payload = {
        "schema_version": 1, "target_id": str(target_id), "expected_version": expected_version,
        "body": body.model_dump(mode="json", exclude={"request_key", "expected_version"}),
    }
    request_id = uuid4()
    claimed = connection.execute(
        """
        INSERT INTO mutation_requests (
            id, actor_id, operation, request_key, request_payload, result_payload, completed_at
        )
        VALUES (%s, %s, %s, %s, %s, '{}'::jsonb, transaction_timestamp())
        ON CONFLICT (actor_id, operation, request_key) DO NOTHING
        RETURNING id
        """,
        (request_id, user_id, operation, request_key, Jsonb(payload)),
    ).fetchone()
    if claimed is not None:
        return request_id

    previous = connection.execute(
        """
        SELECT request_payload, result_payload FROM mutation_requests
        WHERE actor_id = %s AND operation = %s AND request_key = %s
        """,
        (user_id, operation, request_key),
    ).fetchone()
    if previous["request_payload"] != payload:
        raise ApiError("REQUEST_KEY_CONFLICT", "같은 요청 키에 다른 입력을 사용할 수 없습니다.", status_code=409)
    return ReferralDetailData.model_validate(previous["result_payload"]["response"])


def _record_event(
    connection: Connection, referral_id: UUID, user_id: UUID, request_id: UUID,
    saved: dict[str, Any], from_status: str | None, reason: str | None,
) -> None:
    connection.execute(
        """
        INSERT INTO referral_events (
            id, referral_id, referral_version, actor_id, occurred_at,
            from_status, to_status, reason, result, mutation_request_id
        ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        """,
        (
            uuid4(), referral_id, saved["version"], user_id, saved["event_at"],
            from_status, saved["status"], reason, saved["result"], request_id,
        ),
    )


def _complete_request(connection: Connection, referral_id: UUID, request_id: UUID) -> ReferralDetailData:
    row = connection.execute(
        f"SELECT {_REFERRAL_FIELDS} {_REFERRAL_FROM} WHERE referral.id = %s",
        (referral_id,),
    ).fetchone()
    result = _with_events(connection, row)
    payload = {
        "schema_version": 1, "resource_ids": [str(referral_id)], "response": result.model_dump(mode="json"),
    }
    connection.execute(
        """
        UPDATE mutation_requests
        SET result_payload = %s, completed_at = clock_timestamp(), updated_at = clock_timestamp()
        WHERE id = %s
        """,
        (Jsonb(payload), request_id),
    )
    return result


def _referral_not_found() -> ApiError:
    return ApiError("REFERRAL_NOT_FOUND", "연계 요청을 찾을 수 없습니다.", status_code=404)
