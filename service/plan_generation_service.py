"""위험점수와 최근 연락 기록으로 주간 추천 계획을 생성합니다."""

from datetime import date, datetime
from uuid import UUID, uuid4

from psycopg import Connection
from psycopg.types.json import Jsonb

from dto.plan_dto import PlanGenerationData
from service.client_service import VISIBLE_CLIENTS_CTE
from service.plan_query_service import find_latest_plan_batch
from service.plan_update_service import record_plan_event
from service.risk_calculation_service import recalculate_risk
from util.errors import ApiError


def generate_weekly_plans(
    connection: Connection, user_id: UUID, week_start: date, request_key: str,
) -> PlanGenerationData:
    scope = connection.execute(
        """
        SELECT actor.organization_id
        FROM users actor
        JOIN organizations organization ON organization.id = actor.organization_id AND organization.is_active
        WHERE actor.id = %s AND actor.is_active
        FOR SHARE OF actor
        """,
        (user_id,),
    ).fetchone()
    if scope is None:
        raise ApiError("AUTH_REQUIRED", "현재 담당자를 확인할 수 없습니다.", status_code=401)

    organization_id = scope["organization_id"]
    request_id = uuid4()
    request_payload = {
        "schema_version": 1,
        "target_id": str(organization_id),
        "expected_version": None,
        "body": {"scope_worker_id": str(user_id), "week_start": week_start.isoformat()},
    }
    claimed = connection.execute(
        """
        INSERT INTO mutation_requests (
            id, actor_id, operation, request_key, request_payload, result_payload, completed_at
        )
        VALUES (%s, %s, 'PLAN_GENERATE', %s, %s, '{}'::jsonb, transaction_timestamp())
        ON CONFLICT (actor_id, operation, request_key) DO NOTHING
        RETURNING id
        """,
        (request_id, user_id, request_key, Jsonb(request_payload)),
    ).fetchone()
    if claimed is None:
        previous = connection.execute(
            """
            SELECT request_payload, result_payload FROM mutation_requests
            WHERE actor_id = %s AND operation = 'PLAN_GENERATE' AND request_key = %s
            """,
            (user_id, request_key),
        ).fetchone()
        if previous["request_payload"] != request_payload:
            raise ApiError("REQUEST_KEY_CONFLICT", "같은 요청 키에 다른 입력을 사용할 수 없습니다.", status_code=409)
        return PlanGenerationData.model_validate(previous["result_payload"]["response"])

    connection.execute(
        "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
        (f"care-plans:{organization_id}:{week_start.isoformat()}",),
    )
    current_week = connection.execute(
        "SELECT date_trunc('week', clock_timestamp() AT TIME ZONE 'Asia/Seoul')::date AS current_week",
    ).fetchone()["current_week"]
    if week_start.weekday() != 0 or week_start < current_week:
        raise ApiError("INVALID_REQUEST", "현재 주 또는 이후 주의 월요일을 지정해 주세요.", status_code=422)

    result = _generate(connection, user_id, organization_id, week_start, request_id)
    result_payload = {
        "schema_version": 1,
        "resource_ids": [str(result.batch.id)] if result.batch is not None else [],
        "response": result.model_dump(mode="json"),
    }
    connection.execute(
        """
        UPDATE mutation_requests
        SET result_payload = %s, completed_at = clock_timestamp(), updated_at = clock_timestamp()
        WHERE id = %s
        """,
        (Jsonb(result_payload), request_id),
    )
    return result


def _generate(
    connection: Connection, user_id: UUID, organization_id: UUID, week_start: date, request_id: UUID,
) -> PlanGenerationData:
    assignments = _lock_assignments(connection, user_id)
    existing = _lock_plans(connection, week_start, list(assignments))
    policy = _ranking_policy(user_id)
    preserved_count = 0
    skipped_count = 0
    editable = {}
    calculation_clients = []
    for client_id, assignment in assignments.items():
        plan = existing.get(client_id)
        if plan is not None and not _can_refresh(plan, user_id):
            same_assignment = plan["assignment_id"] == assignment["assignment_id"]
            if same_assignment and _is_visible_batch(plan["batch_policy"], user_id):
                preserved_count += 1
                calculation_clients.append(client_id)
            continue
        if plan is None and assignment["has_multiple_assignments"]:
            skipped_count += 1
            continue
        editable[client_id] = assignment["assignment_id"]
        calculation_clients.append(client_id)

    for client_id in calculation_clients:
        recalculate_risk(connection, user_id, client_id, skip_if_unpublished=True)

    as_of_at = connection.execute("SELECT clock_timestamp() AS as_of_at").fetchone()["as_of_at"]
    batch = find_latest_plan_batch(connection, user_id, organization_id, week_start, as_of_at)
    candidates = _recommendation_inputs(connection, list(editable), as_of_at)
    recommendations = _rank_recommendations(candidates, editable, week_start)
    needs_new_batch = bool(recommendations or preserved_count) and (
        batch is None or batch["ranking_policy"] != policy or any(
            not _matches_recommendation(existing.get(row["client_id"]), batch["id"], row)
            for row in recommendations
        )
    )

    created_count = 0
    refreshed_count = 0
    if needs_new_batch:
        batch = _insert_batch(connection, organization_id, week_start, as_of_at, policy)
        for recommendation in recommendations:
            previous = existing.get(recommendation["client_id"])
            updated = _save_plan(connection, recommendation, week_start, batch["id"], previous)
            record_plan_event(
                connection, plan_before=previous, plan_after=updated, actor_id=None, request_id=request_id,
                action="GENERATED" if previous is None else "REGENERATED",
            )
            created_count += previous is None
            refreshed_count += previous is not None

    batch_info = {key: batch[key] for key in ("id", "as_of_at", "generation")} if batch is not None else None
    return PlanGenerationData(
        week_start=week_start, batch=batch_info, created_count=created_count, refreshed_count=refreshed_count,
        preserved_count=preserved_count, skipped_ambiguous_count=skipped_count,
    )


def _lock_assignments(connection: Connection, user_id: UUID) -> dict:
    # 검토와 현장 기록도 대상자부터 잠그므로, 다건 생성은 UUID 순으로 같은 잠금을 잡습니다.
    locked = connection.execute(
        VISIBLE_CLIENTS_CTE + """
        SELECT client.id
        FROM clients client JOIN visible_clients visible ON visible.id = client.id
        ORDER BY client.id
        FOR NO KEY UPDATE OF client
        """,
        {"user_id": user_id},
    ).fetchall()
    if not locked:
        return {}

    rows = connection.execute(
        VISIBLE_CLIENTS_CTE + """
        SELECT visible.id AS client_id, assignment.id AS assignment_id,
               EXISTS (
                   SELECT 1 FROM client_assignments other
                   WHERE other.client_id = visible.id AND other.worker_id <> %(user_id)s
                     AND other.starts_at <= transaction_timestamp()
                     AND (other.ends_at IS NULL OR transaction_timestamp() < other.ends_at)
               ) AS has_multiple_assignments
        FROM visible_clients visible
        JOIN client_assignments assignment ON assignment.client_id = visible.id
                                          AND assignment.worker_id = %(user_id)s
        WHERE visible.id = ANY(%(client_ids)s)
          AND assignment.starts_at <= transaction_timestamp()
          AND (assignment.ends_at IS NULL OR transaction_timestamp() < assignment.ends_at)
        ORDER BY visible.id, assignment.starts_at DESC, assignment.id ASC
        FOR SHARE OF assignment
        """,
        {"user_id": user_id, "client_ids": [row["id"] for row in locked]},
    ).fetchall()
    assignments = {}
    for row in rows:
        assignments.setdefault(row["client_id"], row)
    return assignments


def _lock_plans(connection: Connection, week_start: date, client_ids: list[UUID]) -> dict:
    if not client_ids:
        return {}
    rows = connection.execute(
        """
        SELECT plan.*, batch.ranking_policy AS batch_policy
        FROM care_plans plan JOIN plan_batches batch ON batch.id = plan.batch_id
        WHERE plan.client_id = ANY(%s) AND plan.week_start = %s
        ORDER BY plan.client_id
        FOR NO KEY UPDATE OF plan
        """,
        (client_ids, week_start),
    ).fetchall()
    return {row["client_id"]: row for row in rows}


def _can_refresh(plan: dict, user_id: UUID) -> bool:
    return (
        plan["review_status"] == "RECOMMENDED"
        and plan["execution_status"] == "NOT_STARTED"
        and plan["batch_policy"].get("source") == "AUTO"
        and _is_visible_batch(plan["batch_policy"], user_id)
    )


def _is_visible_batch(policy: dict, user_id: UUID) -> bool:
    return policy.get("source") != "AUTO" or policy.get("scope_worker_id") == str(user_id)


def _recommendation_inputs(connection: Connection, client_ids: list[UUID], as_of_at: datetime) -> list[dict]:
    if not client_ids:
        return []
    return connection.execute(
        """
        WITH current_model AS (
            SELECT id FROM risk_models
            WHERE status = 'PUBLISHED' AND published_at <= transaction_timestamp()
            ORDER BY published_at DESC, id DESC LIMIT 1
        )
        SELECT client.id AS client_id, snapshot.id AS risk_snapshot_id,
               snapshot.score, snapshot.grade, latest_contact.next_check_date,
               EXISTS (SELECT 1 FROM client_benefits b WHERE b.client_id = client.id
                       AND b.support_status = 'NEEDS_REVIEW') AS needs_benefit_review
        FROM clients client
        LEFT JOIN risk_snapshots snapshot ON snapshot.client_id = client.id
                                         AND snapshot.run_id = client.calculation_run_id
                                         AND snapshot.input_version = client.input_version
                                         AND snapshot.risk_model_id = (SELECT id FROM current_model)
                                         AND client.calculation_status = 'COMPLETE'
                                         AND snapshot.completeness = 'COMPLETE'
                                         AND snapshot.as_of_at <= %(as_of_at)s
                                         AND snapshot.calculated_at <= %(as_of_at)s
                                         AND snapshot.created_at <= %(as_of_at)s
                                         AND snapshot.grade IN ('LOW', 'MEDIUM', 'HIGH')
                                         AND snapshot.score BETWEEN 0 AND 100
        LEFT JOIN LATERAL (
            SELECT contact.next_check_date FROM contact_records contact
            WHERE contact.client_id = client.id AND contact.occurred_at <= %(as_of_at)s
              AND contact.created_at <= %(as_of_at)s
            ORDER BY contact.occurred_at DESC, contact.created_at DESC, contact.id DESC LIMIT 1
        ) latest_contact ON true
        WHERE client.id = ANY(%(client_ids)s)
        """,
        {"client_ids": client_ids, "as_of_at": as_of_at},
    ).fetchall()


def _ranking_policy(user_id: UUID) -> dict:
    return {
        "version": "R05_WEEKLY_V2",
        "source": "AUTO",
        "scope_worker_id": str(user_id),
        "sort_keys": [{"field": "score", "direction": "DESC", "nulls": "LAST"}],
        "tie_breaker": "client_id",
    }


def _rank_recommendations(candidates: list[dict], assignments: dict[UUID, UUID], week_start: date) -> list[dict]:
    ranked = sorted(candidates, key=lambda row: (row["score"] is None, -(row["score"] or 0), row["client_id"]))
    recommendations = []
    for rank, candidate in enumerate(ranked, start=1):
        channel, reason = _recommendation(candidate, week_start)
        client_id = candidate["client_id"]
        recommendations.append({
            "client_id": client_id,
            "assignment_id": assignments[client_id],
            "risk_snapshot_id": candidate["risk_snapshot_id"],
            "recommended_channel": channel,
            "rank": rank,
            "recommendation_reason": reason,
        })
    return recommendations


def _recommendation(candidate: dict, week_start: date) -> tuple[str, str]:
    due = candidate["next_check_date"]
    if candidate["score"] is None:
        if due is None:
            return "PHONE", "현재 위험점수와 연락 이력을 확인할 수 없어 전화로 추가 확인이 필요합니다."
        return "PHONE", "현재 사용할 수 있는 위험점수가 없어 전화로 추가 확인이 필요합니다."
    if due is None:
        return "PHONE", "연락 이력이 없어 전화로 추가 확인이 필요합니다."
    if (due - week_start).days > 6:
        if candidate.get("needs_benefit_review"):
            return "PHONE", f"다음 확인일({due.isoformat()})은 선택 주간 이후이나 복지혜택 확인이 필요해 전화로 추천합니다."
        return "MONITOR", f"다음 확인일({due.isoformat()})이 선택 주간 이후입니다."
    due_reason = f"선택 주간 종료까지 확인이 필요한 대상자입니다. 다음 확인일은 {due.isoformat()}입니다."
    if candidate["grade"] == "HIGH":
        return "VISIT", f"{due_reason} 현재 위험등급이 높음입니다."
    grade = {"LOW": "낮음", "MEDIUM": "보통"}[candidate["grade"]]
    return "PHONE", f"{due_reason} 현재 위험등급이 {grade}입니다."


def _matches_recommendation(plan: dict | None, batch_id: UUID, recommendation: dict) -> bool:
    return plan is not None and plan["batch_id"] == batch_id and all(
        plan[column] == value for column, value in recommendation.items()
    )


def _insert_batch(
    connection: Connection, organization_id: UUID, week_start: date, as_of_at: datetime, policy: dict,
) -> dict:
    return connection.execute(
        """
        INSERT INTO plan_batches (id, organization_id, week_start, as_of_at, generation, ranking_policy, created_at)
        SELECT %(id)s, %(organization_id)s, %(week_start)s, %(as_of_at)s,
               coalesce(max(generation), 0) + 1, %(ranking_policy)s, statement_timestamp()
        FROM plan_batches
        WHERE organization_id = %(organization_id)s AND week_start = %(week_start)s
        RETURNING id, as_of_at, generation
        """,
        {
            "id": uuid4(), "organization_id": organization_id, "week_start": week_start,
            "as_of_at": as_of_at, "ranking_policy": Jsonb(policy),
        },
    ).fetchone()


def _save_plan(
    connection: Connection, recommendation: dict, week_start: date, batch_id: UUID, previous: dict | None,
) -> dict:
    values = {**recommendation, "week_start": week_start, "batch_id": batch_id}
    if previous is None:
        return connection.execute(
            """
            INSERT INTO care_plans (
                id, client_id, assignment_id, week_start, batch_id, risk_snapshot_id,
                recommended_channel, channel, rank, recommendation_reason, created_at, updated_at
            )
            VALUES (
                %(id)s, %(client_id)s, %(assignment_id)s, %(week_start)s, %(batch_id)s, %(risk_snapshot_id)s,
                %(recommended_channel)s, %(recommended_channel)s, %(rank)s, %(recommendation_reason)s,
                statement_timestamp(), statement_timestamp()
            )
            RETURNING *
            """,
            {**values, "id": uuid4()},
        ).fetchone()

    return connection.execute(
        """
        UPDATE care_plans
        SET assignment_id = %(assignment_id)s, batch_id = %(batch_id)s, risk_snapshot_id = %(risk_snapshot_id)s,
            recommended_channel = %(recommended_channel)s, channel = %(recommended_channel)s,
            rank = %(rank)s, recommendation_reason = %(recommendation_reason)s,
            version = version + 1, updated_at = greatest(updated_at, clock_timestamp())
        WHERE id = %(id)s
        RETURNING *
        """,
        {**values, "id": previous["id"]},
    ).fetchone()
