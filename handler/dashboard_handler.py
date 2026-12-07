"""R04 담당자 업무 요약 요청을 처리합니다."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query
from psycopg import Connection

from config.database import get_connection
from dto.common_dto import ErrorResponse
from dto.dashboard_dto import DashboardQuery, DashboardResponse
from service import dashboard_service
from util.authentication import get_current_user_id
from util.response import success_response


router = APIRouter(
    prefix="/dashboard",
    tags=["Dashboard"],
    responses={
        401: {"model": ErrorResponse, "description": "로그인이 필요합니다."},
        422: {"model": ErrorResponse, "description": "입력 내용을 확인해주세요."},
        503: {"model": ErrorResponse, "description": "DB 연결 실패"},
    },
)

CurrentUser = Annotated[UUID, Depends(get_current_user_id)]
Database = Annotated[Connection, Depends(get_connection)]


@router.get(
    "",
    response_model=DashboardResponse,
    operation_id="getDashboard",
    summary="담당자 대시보드 조회",
    description="선택 주간의 담당 대상자, 위험등급, 확인 현황, 계획과 혜택 확인 필요 인원을 조회합니다.",
)
def get_dashboard(user_id: CurrentUser, connection: Database, query: Annotated[DashboardQuery, Query()]):
    return success_response(dashboard_service.get_dashboard(connection, user_id, query))
