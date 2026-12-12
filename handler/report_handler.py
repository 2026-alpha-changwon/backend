"""R11 주간 확인율 조회 API입니다."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query
from psycopg import Connection

from config.database import get_connection
from dto.common_dto import ErrorResponse
from dto.report_dto import WeeklyReportQuery, WeeklyReportResponse
from service import report_service
from util.authentication import get_current_user_id
from util.response import success_response


router = APIRouter(
    prefix="/reports",
    tags=["Reports"],
    responses={
        401: {"model": ErrorResponse, "description": "로그인이 필요합니다."},
        422: {"model": ErrorResponse, "description": "입력 내용을 확인해주세요."},
        503: {"model": ErrorResponse, "description": "DB 연결 실패"},
    },
)

CurrentUser = Annotated[UUID, Depends(get_current_user_id)]
Database = Annotated[Connection, Depends(get_connection)]


@router.get(
    "/weekly",
    response_model=WeeklyReportResponse,
    operation_id="getWeeklyReport",
    summary="주간 상위 20% 확인율 조회",
    description="담당자의 고정된 주초 명단을 기준으로 해당 주에 방문 또는 전화 확인에 성공한 인원을 조회합니다. "
    "기준 명단이나 분모가 없으면 산출 불가로 반환합니다.",
)
def get_weekly_report(user_id: CurrentUser, connection: Database, query: Annotated[WeeklyReportQuery, Query()]):
    return success_response(report_service.get_weekly_report(connection, user_id, query))
