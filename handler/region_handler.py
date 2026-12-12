"""R10 공개 지역 자료와 담당자별 방문 지원 조회입니다."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request
from psycopg import Connection

from config.database import get_connection
from dto.common_dto import ErrorResponse, SuccessResponse
from dto.region_dto import IndicatorQuery, RegionCode, RegionIndicators, RegionList, RegionQuery
from dto.resource_dto import (
    Facility, FacilityList, FacilityQuery, NearbyQuery, NearbyResources, RouteLink, RouteQuery, StopList, StopQuery,
)
from service import region_service, resource_service
from util.authentication import get_current_user_id
from util.errors import ApiError
from util.response import success_response


router = APIRouter(tags=["Regions"], responses={
    404: {"model": ErrorResponse, "description": "지역, 공개 지점 또는 허용된 대상자를 찾을 수 없습니다."},
    422: {"model": ErrorResponse, "description": "요청 오류 또는 공개 지점 좌표 미확인"},
    503: {"model": ErrorResponse, "description": "자료를 확인할 수 없습니다."},
})

CurrentUser = Annotated[UUID, Depends(get_current_user_id)]
Database = Annotated[Connection, Depends(get_connection)]


@router.get("/regions", response_model=SuccessResponse[RegionList], operation_id="listRegions",
            summary="창원시 행정구역과 법정구역 대응 조회")
def list_regions(connection: Database, user_id: CurrentUser, query: Annotated[RegionQuery, Query()]):
    return success_response(region_service.list_regions(connection, user_id, query))


@router.get("/regions/{code}/indicators", response_model=SuccessResponse[RegionIndicators],
            operation_id="getRegionIndicators", summary="지역별 공개 지표와 현재 담당 배정 조회",
            description="주민등록 통계 기준월을 지정합니다. 시설 및 수급 등은 각 출처의 기준일을 따릅니다.")
def get_indicators(code: RegionCode, connection: Database, user_id: CurrentUser,
                   query: Annotated[IndicatorQuery, Query()]):
    return success_response(region_service.get_indicators(connection, user_id, code, query))


@router.get("/facilities", response_model=SuccessResponse[FacilityList], operation_id="listFacilities",
            summary="지역과 유형, 이름 및 지도 범위로 시설 검색")
def list_facilities(query: Annotated[FacilityQuery, Query()]):
    return success_response(resource_service.list_facilities(query))


@router.get("/facilities/{facility_id}", response_model=SuccessResponse[Facility], operation_id="getFacility",
            summary="공개 시설 상세 조회")
def get_facility(facility_id: str):
    return success_response(resource_service.get_facility(facility_id))


@router.get("/bus-stops", response_model=SuccessResponse[StopList], operation_id="listBusStops",
            summary="창원BIS 정류장 검색과 공개 시설 기준 거리순 조회")
def list_stops(query: Annotated[StopQuery, Query()]):
    return success_response(resource_service.list_stops(query))


@router.get("/clients/{client_id}/nearby", response_model=SuccessResponse[NearbyResources],
            operation_id="getNearbyResources", summary="배정된 방문 대상자 주변 시설과 정류장 조회",
            description="위치를 서버 안에서만 사용합니다. 거리는 미터 단위의 직선거리입니다.")
def nearby(client_id: UUID, connection: Database, user_id: CurrentUser, query: Annotated[NearbyQuery, Query()]):
    return success_response(resource_service.nearby(connection, user_id, client_id, query),
                            headers={"Cache-Control": "private, no-store"})


@router.get("/routes/link", response_model=SuccessResponse[RouteLink], operation_id="getPublicRouteLink",
            summary="공개 지점 사이의 카카오맵 길찾기 링크",
            description="출발지와 목적지에는 공개 시설 ID 또는 정류장 ID만 사용합니다.")
def route_link(request: Request, query: Annotated[RouteQuery, Query()]):
    if len(request.query_params.multi_items()) != 3:
        raise ApiError("INVALID_REQUEST", "경로 파라미터는 각각 한 번씩 지정해주세요.", status_code=422)
    return success_response(resource_service.route_link(query))
