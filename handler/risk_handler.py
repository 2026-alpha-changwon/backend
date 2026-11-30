"""R06 위험점수 조회와 다시 계산할 요청을 서비스에 연결합니다."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends
from psycopg import Connection

from config.database import get_connection, get_write_connection
from dto.common_dto import ErrorResponse
from dto.risk_dto import RiskDetailResponse
from service import risk_calculation_service, risk_query_service
from util.authentication import get_current_user_id, get_current_writer_id
from util.response import success_response

router = APIRouter(
    prefix="/clients/{client_id}/risk",
    tags=["Risk"],
    responses={
        401: {"model": ErrorResponse, "description": "로그인이 필요합니다."},
        404: {"model": ErrorResponse, "description": "대상자가 없거나 권한이 없습니다."},
        422: {"model": ErrorResponse, "description": "입력 내용을 확인해 주세요."},
        503: {"model": ErrorResponse, "description": "DB 연결 실패"},
    },
)

CurrentUser = Annotated[UUID, Depends(get_current_user_id)]
CurrentWriter = Annotated[UUID, Depends(get_current_writer_id)]
Database = Annotated[Connection, Depends(get_connection)]
WriteDatabase = Annotated[Connection, Depends(get_write_connection, scope="function")]


@router.get(
    "", response_model=RiskDetailResponse, operation_id="getClientRisk", summary="대상자 위험점수 상세 조회",
)
def get_client_risk(client_id: UUID, user_id: CurrentUser, connection: Database):
    return success_response(risk_query_service.get_risk_detail(connection, user_id, client_id))


@router.post(
    "/recalculate", response_model=RiskDetailResponse, operation_id="recalculateClientRisk",
    summary="대상자 위험점수 다시 계산",
    responses={409: {"model": ErrorResponse, "description": "게시된 위험점수 모델이 없습니다."}},
)
def recalculate_client_risk(client_id: UUID, user_id: CurrentWriter, connection: WriteDatabase):
    risk_calculation_service.recalculate_risk(connection, user_id, client_id, force=True)
    return success_response(risk_query_service.get_risk_detail(connection, user_id, client_id))
