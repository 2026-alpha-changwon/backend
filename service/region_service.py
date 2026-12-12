"""R10 공개 지표는 고정 자료로, 담당 인원은 조회 시점의 업무 권한으로 집계합니다."""

from collections import defaultdict
from uuid import UUID

from psycopg import Connection

from data.public_data import coordinate_source, get_region, in_region, regions, snapshot, source, supplemental_source
from dto.region_dto import (
    AssignmentSummary, Indicator, IndicatorQuery, Region, RegionIndicators, RegionList, RegionQuery,
)
from service.client_service import VISIBLE_CLIENTS_CTE, current_risk_grade
from service.dashboard_service import assignment_rows
from util.errors import ApiError


_SCOPE_CODES = VISIBLE_CLIENTS_CTE + """
SELECT DISTINCT c.region_id, rc.code_system, rc.code
FROM visible_clients c JOIN region_codes rc ON rc.region_id = c.region_id
WHERE rc.code_system IN ('MOIS_ADMIN_DONG', 'MOIS_LEGAL_DONG')
  AND rc.valid_from <= (transaction_timestamp() AT TIME ZONE 'Asia/Seoul')::date
  AND (rc.valid_to IS NULL OR rc.valid_to > (transaction_timestamp() AT TIME ZONE 'Asia/Seoul')::date)
  AND rc.reference_date <= (transaction_timestamp() AT TIME ZONE 'Asia/Seoul')::date
"""


def _dong_codes(connection: Connection, user_id: UUID) -> dict[UUID, set[str]]:
    direct, indirect = defaultdict(set), defaultdict(set)
    legal = defaultdict(set)
    for row in snapshot("codes")["items"]:
        legal[row["legal_code"]].add(row["dong_code"])
    for row in connection.execute(_SCOPE_CODES, {"user_id": user_id}).fetchall():
        code = row["code"]
        if row["code_system"] == "MOIS_ADMIN_DONG":
            if regions().get(code, {}).get("level") == "EUP_MYEON_DONG":
                direct[row["region_id"]].add(code)
        else:
            indirect[row["region_id"]].update(legal[code])
    return {**indirect, **direct}


def _region(row: dict, scope: dict[UUID, set[str]]) -> Region:
    ids = [key for key, codes in scope.items() if codes == {row["code"]}]
    return Region(**row, pilot=row["code"] in snapshot("population")["pilot_dong_codes"],
                  region_id=ids[0] if len(ids) == 1 else None)


def list_regions(connection: Connection, user_id: UUID, query: RegionQuery) -> RegionList:
    scope = _dong_codes(connection, user_id)
    mappings = [row for row in snapshot("codes")["items"]
                if not query.legal_code or row["legal_code"] == query.legal_code]
    matching = {row["dong_code"] for row in mappings}
    items = [
        _region(row, scope) for row in regions().values()
        if (not query.parent_code or row["parent_code"] == query.parent_code)
        and (not query.level or row["level"] == query.level)
        and (not query.pilot_only or row["code"] in snapshot("population")["pilot_dong_codes"])
        and (not query.legal_code or row["code"] in matching)
    ]
    selected = {item.code for item in items}
    return RegionList(
        code_system=snapshot("population")["code_system"], source=source("population"),
        mapping_source=source("codes"), items=items,
        mappings=[row for row in mappings if row["dong_code"] in selected],
    )


def _assignment(connection, user_id, region, scope) -> AssignmentSummary:
    context = connection.execute(
        "SELECT statement_timestamp() AS queried_at FROM users WHERE id = %s AND is_active", (user_id,),
    ).fetchone()
    if not context:
        raise ApiError("AUTH_REQUIRED", "현재 담당자를 확인할 수 없습니다.", status_code=401)
    now = context["queried_at"]
    assigned = high = unknown = ambiguous = 0
    cache_files = {}
    for row in assignment_rows(connection, user_id, now):
        codes = scope.get(row["region_id"], set())
        if region.level == "EUP_MYEON_DONG":
            if region.code not in codes:
                continue
            if len(codes) > 1:
                ambiguous += 1
                continue
        elif region.level == "DISTRICT":
            if {regions()[code]["parent_code"] for code in codes} != {region.code}:
                continue
        elif not codes:
            continue
        assigned += 1
        grade = current_risk_grade(row, cache_files=cache_files)
        high += grade == "HIGH"
        unknown += grade == "UNKNOWN"
    return AssignmentSummary(queried_at=now, assigned_count=assigned, high_risk_count=high,
                             unknown_risk_count=unknown, ambiguous_count=ambiguous)


def _population_metrics(region: Region) -> list[Indicator]:
    population = get_region(region.code)
    households = {row["code"]: row for row in snapshot("households")["regions"]}
    totals = households[region.code]
    metrics = []
    for field, label, dataset, row, unit in (
        ("population_total", "전체 주민등록인구", "population", population, "명"),
        ("age65_plus", "65세 이상 주민등록인구", "population", population, "명"),
        ("single_households", "전체 주민등록 1인세대", "households", totals, "세대"),
        ("age65_single_households", "65세 이상 주민등록 1인세대", "households", totals, "세대"),
    ):
        metrics.append(Indicator(metric=field, label=label, definition=label, value=row[field],
                                 unit=unit, source=source(dataset)))

    peers = [row for row in regions().values() if row["level"] == region.level]
    for field, label, dataset, rows, numerator, denominator, definition in (
        ("age65_percent", "고령인구 비율", "population", regions(), "age65_plus", "population_total",
         "전체 주민등록인구 중 만 65세 이상 인구의 비율"),
        ("age65_single_percent", "1인세대 중 고령층 비율", "households", households,
         "age65_single_households", "single_households", "전체 주민등록 1인세대 중 만 65세 이상 1인세대의 비율"),
    ):
        row = rows[region.code]
        ratios = {r["code"]: rows[r["code"]][numerator] / rows[r["code"]][denominator]
                  for r in peers if rows[r["code"]][denominator]}
        ratio = ratios.get(region.code)
        metrics.append(Indicator(
            metric=field, label=label, definition=definition, unit="%", source=source(dataset),
            value=round(100 * ratio, 2) if ratio is not None else None,
            numerator=row[numerator], denominator=row[denominator],
            missing_reason="분모가 0입니다." if ratio is None else None,
            rank=1 + sum(v > ratio for v in ratios.values()) if ratio is not None else None,
            ranked_regions=len(ratios),
        ))
    return metrics


def get_indicators(connection: Connection, user_id: UUID, code: str, query: IndicatorQuery) -> RegionIndicators:
    row = get_region(code)
    if query.reference_month != snapshot("population")["reference_month"]:
        raise ApiError("REFERENCE_MONTH_UNAVAILABLE", "해당 월의 주민등록 통계가 없습니다.", status_code=404)
    scope = _dong_codes(connection, user_id)
    region = _region(row, scope)
    centers = [row for row in snapshot("centers")["items"] if in_region(row, code)]
    metrics = _population_metrics(region)
    metrics.extend([
        Indicator(metric="senior_centers", label="경로당", definition="창원시 경로당 명부에 등록된 시설 수",
                  unit="곳", value=len(centers), source=source("centers")),
        Indicator(metric="mapped_senior_centers", label="좌표 확인 경로당",
                  definition="명부와 표준자료에서 좌표를 확인한 경로당 수", unit="곳",
                  value=sum(row["coordinate_status"] == "MATCHED" for row in centers), source=coordinate_source()),
    ])
    metrics.extend(_additional_metrics(code))
    return RegionIndicators(region=region, reference_month=query.reference_month, public_indicators=metrics,
                            assignment=_assignment(connection, user_id, region, scope))


def _additional_metrics(code: str) -> list[Indicator]:
    # 동과 구의 발표값을 별개로 취급합니다. 동 합계로 구의 누락값을 채우지 않습니다.
    rows = snapshot("seongsan_indicators")["items"]
    labels = {r["metric"]: (r["label"], r["unit"]) for r in rows}
    selected = {r["metric"]: r for r in rows if (r["dong_code"] or r["district_code"]) == code}
    result = []
    for key, (label, unit) in labels.items():
        row = selected.get(key)
        result.append(Indicator(
            metric=key, label=label, unit=unit, definition=row["description"] if row else label,
            value=row["value"] if row else None,
            source=supplemental_source("seongsan_indicators", row) if row else None,
            missing_reason=None if row else "해당 지역 단위의 공개자료가 없습니다.",
        ))
    return result
