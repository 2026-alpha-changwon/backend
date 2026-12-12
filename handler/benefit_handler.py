"""R08 복지혜택 조회와 지원 행동 저장을 서비스에 연결합니다."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends
from psycopg import Connection

from config.database import get_connection, get_write_connection
from dto.benefit_dto import ClientBenefitActionRequest, ClientBenefitActionResponse, ClientBenefitListResponse
from dto.common_dto import ErrorResponse
from service import benefit_service
from util.authentication import get_current_user_id, get_current_writer_id
from util.response import success_response

router = APIRouter(
    prefix="/clients/{client_id}/benefits",
    tags=["Benefits"],
    responses={
        401: {"model": ErrorResponse, "description": "로그인이 필요합니다."},
        404: {"model": ErrorResponse, "description": "대상자 또는 혜택을 찾을 수 없습니다."},
        422: {"model": ErrorResponse, "description": "입력 내용을 확인해 주세요."},
        503: {"model": ErrorResponse, "description": "DB 연결 실패"},
    },
)

CurrentUser = Annotated[UUID, Depends(get_current_user_id)]
CurrentWriter = Annotated[UUID, Depends(get_current_writer_id)]
Database = Annotated[Connection, Depends(get_connection)]
WriteDatabase = Annotated[Connection, Depends(get_write_connection, scope="function")]


@router.get(
    "",
    response_model=ClientBenefitListResponse,
    operation_id="listClientBenefits",
    summary="대상자 복지혜택 조회",
    description="대상자의 혜택 지원, 수급, 행동 이력과 현재 안내 기준의 후보 확인 결과를 조회합니다. "
    "조회 미리보기의 screened_at은 null입니다. 오래된 저장 판정은 유지하고 현재 미리보기를 함께 반환합니다.",
)
def list_client_benefits(client_id: UUID, user_id: CurrentUser, connection: Database):
    return success_response(benefit_service.list_client_benefits(connection, user_id, client_id))


@router.post(
    "/{benefit_id}/actions",
    response_model=ClientBenefitActionResponse,
    operation_id="recordClientBenefitAction",
    summary="복지혜택 지원 행동 기록",
    description="지원 행동, 기관 확인 수급, 수급 정정을 기록합니다. 첫 기록에서 대상자와 혜택을 연결합니다. "
    "기관 확인 수급 상태를 바꿀 때는 수급 정정의 사유와 근거 및 일시를 제출합니다. "
    "유효한 후보 확인 기록이 없으면 행동과 함께 저장합니다.",
    responses={409: {"model": ErrorResponse, "description": "버전, 요청 키 또는 현재 혜택 상태가 충돌합니다."}},
)
def record_client_benefit_action(
    client_id: UUID, benefit_id: UUID, payload: ClientBenefitActionRequest,
    user_id: CurrentWriter, connection: WriteDatabase,
):
    result = benefit_service.record_client_benefit_action(connection, user_id, client_id, benefit_id, payload)
    return success_response(result.model_dump(mode="json", exclude_unset=True))
