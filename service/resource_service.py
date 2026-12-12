"""공개 자료의 지도 검색 및 경로 링크와 권한 내 방문지 거리 계산입니다."""

from collections import Counter
from functools import cache
from urllib.parse import quote
from uuid import UUID

from psycopg import Connection

from data.public_data import coordinate_source, get_region, in_region, snapshot, source, supplemental_source
from dto.resource_dto import (
    Facility, FacilityList, FacilityQuery, MapQuery, NearbyQuery, NearbyResources, RouteLink, RouteQuery,
    StopList, StopQuery,
)
from service.client_service import VISIBLE_CLIENTS_CTE
from util.errors import ApiError
from util.geo import distance_m


@cache
def _facilities() -> dict[str, dict]:
    rows = [
        {**r, "facility_id": f"SC-202602-{r['source_row']}", "source": source("centers"),
         "coordinate_source": coordinate_source() if r["coordinate_status"] == "MATCHED" else None}
        for r in snapshot("centers")["items"]
    ]
    for row in snapshot("public_centers")["items"]:
        meta = supplemental_source("public_centers", row)
        rows.append({**row, "source": meta, "coordinate_source": meta})
    counts = Counter((r["latitude"], r["longitude"]) for r in rows if r["coordinate_status"] == "MATCHED")
    for row in rows:
        row["shared_location"] = counts[row["latitude"], row["longitude"]] > 1
        reasons = {}
        if row["coordinate_status"] != "MATCHED":
            reasons["coordinates"] = "명부와 좌표 자료의 일치 여부를 확인할 수 없습니다."
        if not row["phone"]:
            reasons["phone"] = "공개자료에 시설 전화번호가 없습니다."
        if not row["opening_hours"]:
            reasons["opening_hours"] = "공개자료에 운영시간이 없습니다."
        row["missing_reasons"] = reasons
    return {row["facility_id"]: row for row in rows}


@cache
def _stops() -> dict[str, dict]:
    return {r["stop_id"]: r for r in snapshot("stops")["items"]}


def _matches(row: dict, search: str | None) -> bool:
    if not search:
        return True
    term = "".join(search.casefold().split())
    return any(term in "".join(value.casefold().split()) for value in (row["name"], row.get("type", "")))


def _in_bounds(row: dict, query: MapQuery) -> bool:
    if query.west is None:
        return True
    return (row["latitude"] is not None and query.south <= row["latitude"] <= query.north
            and query.west <= row["longitude"] <= query.east)


def _page(rows: list, query: MapQuery) -> dict:
    offset = (query.page - 1) * query.page_size
    return {"page": query.page, "page_size": query.page_size, "total": len(rows),
            "items": rows[offset:offset + query.page_size]}


def list_facilities(query: FacilityQuery) -> FacilityList:
    if query.region_code:
        get_region(query.region_code)
    rows = _facilities().values()
    candidates = [
        row for row in rows if (not query.region_code or in_region(row, query.region_code))
        and (not query.facility_type or row["type"] == query.facility_type) and _matches(row, query.search)
    ]
    matches = [row for row in candidates if _in_bounds(row, query)
               and (not query.mapped_only or row["coordinate_status"] == "MATCHED")]
    return FacilityList(
        **_page(matches, query), available_types=sorted({row["type"] for row in rows}),
        unmapped_count=sum(row["coordinate_status"] != "MATCHED" for row in candidates),
    )


def get_facility(facility_id: str) -> Facility:
    row = _facilities().get(facility_id)
    if row is None:
        raise ApiError("FACILITY_NOT_FOUND", "시설을 찾을 수 없습니다.", status_code=404)
    return Facility.model_validate(row)


def _located(point: dict) -> dict:
    if point["latitude"] is None or point["longitude"] is None:
        raise ApiError("COORDINATES_UNAVAILABLE", "공개 지점의 좌표가 없습니다.", status_code=422)
    return point


def _nearest(origin: dict, rows, radius: int | None = None, limit: int | None = None) -> list[dict]:
    distances = []
    for row in rows:
        if row["latitude"] is None or row["longitude"] is None:
            continue
        meters = distance_m(float(origin["latitude"]), float(origin["longitude"]), row["latitude"], row["longitude"])
        if radius is None or meters <= radius:
            distances.append((meters, row.get("facility_id") or row["stop_id"], row))
    distances.sort(key=lambda item: item[:2])
    return [{**row, "distance_m": round(meters, 1)} for meters, _, row in distances[:limit]]


def list_stops(query: StopQuery) -> StopList:
    rows = [row for row in _stops().values() if _matches(row, query.search) and _in_bounds(row, query)]
    if query.facility_id:
        origin = _located(get_facility(query.facility_id).model_dump())
        rows = _nearest(origin, rows)
    return StopList(
        **_page(rows, query), source=source("stops"), coverage=snapshot("stops")["definition"],
        distance_method="STRAIGHT_LINE" if query.facility_id else None,
    )


def nearby(connection: Connection, user_id: UUID, client_id: UUID, query: NearbyQuery) -> NearbyResources:
    client = connection.execute(
        VISIBLE_CLIENTS_CTE + "SELECT latitude, longitude FROM visible_clients WHERE id = %(client_id)s",
        {"client_id": client_id, "user_id": user_id},
    ).fetchone()
    if client is None:
        raise ApiError("CLIENT_NOT_FOUND", "대상자를 찾을 수 없습니다.", status_code=404)
    located = client["latitude"] is not None and client["longitude"] is not None
    return NearbyResources(
        location_status="AVAILABLE" if located else "UNAVAILABLE",
        missing_reason=None if located else "대상자 위치를 확인할 수 없습니다.",
        facilities=_nearest(client, _facilities().values(), query.radius_m, query.limit) if located else [],
        stops=_nearest(client, _stops().values(), query.radius_m, query.limit) if located else [],
        stop_source=source("stops"), coverage=snapshot("stops")["definition"],
    )


def _point_segment(point_id: str) -> str:
    point = _facilities().get(point_id) or _stops().get(point_id)
    if point is None:
        raise ApiError("PUBLIC_POINT_NOT_FOUND", "등록된 공개 지점을 찾을 수 없습니다.", status_code=404)
    _located(point)
    return f"{quote(point['name'], safe='')},{point['latitude']},{point['longitude']}"


def route_link(query: RouteQuery) -> RouteLink:
    if query.origin_id == query.destination_id:
        raise ApiError("INVALID_REQUEST", "서로 다른 공개 지점을 선택해주세요.", status_code=422)
    start = _point_segment(query.origin_id)
    end = _point_segment(query.destination_id)
    return RouteLink(**query.model_dump(), url=f"https://map.kakao.com/link/by/{query.mode}/{start}/{end}")
