"""R07 현장 기록 요청을 서비스에 연결합니다."""

import logging
from contextlib import contextmanager
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, BackgroundTasks, Depends, status
from psycopg import Connection

from config.database import get_connection, get_write_connection
from dto.common_dto import ErrorResponse
from dto.contact_dto import ContactCreatedResponse, ContactCreateRequest, ContactFormResponse
from dto.contact_dto import ContactRecommendationsResponse
from service.contact_recommendation_service import get_recommendations
from service import contact_service, contact_write_service, risk_calculation_service
from util.authentication import get_current_user_id, get_current_writer_id
from util.response import success_response

router = APIRouter(
    prefix="/clients",
    tags=["Contacts"],
    responses={
        401: {"model": ErrorResponse, "description": "로그인이 필요합니다."},
        404: {"model": ErrorResponse, "description": "대상자가 없거나 권한이 없습니다."},
        422: {"model": ErrorResponse, "description": "입력 내용을 확인해주세요."},
        503: {"model": ErrorResponse, "description": "DB 또는 체크리스트를 사용할 수 없습니다."},
    },
)

CurrentUser = Annotated[UUID, Depends(get_current_user_id)]
CurrentWriter = Annotated[UUID, Depends(get_current_writer_id)]
Database = Annotated[Connection, Depends(get_connection)]
WriteDatabase = Annotated[Connection, Depends(get_write_connection, scope="function")]


@router.get(
    "/{client_id}/contact-form",
    response_model=ContactFormResponse,
    operation_id="getContactForm",
    summary="현장 기록 양식 조회",
)
def get_contact_form(client_id: UUID, user_id: CurrentUser, connection: Database):
    return success_response(contact_service.get_contact_form(connection, user_id, client_id))


@router.post(
    "/{client_id}/contacts",
    response_model=ContactCreatedResponse,
    status_code=status.HTTP_201_CREATED,
    operation_id="createContact",
    summary="현장 기록 저장",
    responses={
        409: {"model": ErrorResponse, "description": "대상자나 양식 버전, 계획 상태나 이력, 또는 요청 키가 충돌합니다."},
    },
)
def create_contact(
    client_id: UUID,
    payload: ContactCreateRequest,
    user_id: CurrentWriter,
    connection: WriteDatabase,
    background_tasks: BackgroundTasks,
):
    saved = contact_write_service.create_contact(connection, user_id, client_id, payload)
    background_tasks.add_task(_refresh_saved_contact_risk, user_id, client_id)
    return success_response(saved, status_code=status.HTTP_201_CREATED)


def _refresh_saved_contact_risk(user_id: UUID, client_id: UUID) -> None:
    try:
        # 요청의 쓰기 연결은 응답과 후속 계산 전에 커밋됩니다.
        with contextmanager(get_write_connection)() as connection:
            risk_calculation_service.recalculate_risk(connection, user_id, client_id, skip_if_unpublished=True)
    except Exception as error:
        logging.getLogger(__name__).warning("현장 기록 저장 후 점수를 갱신하지 못했습니다. %s", type(error).__name__)


@router.get(
    "/{client_id}/contacts/{contact_id}/recommendations",
    response_model=ContactRecommendationsResponse,
    operation_id="getContactRecommendations",
    summary="현장 기록의 다음 확인 권장일과 기관별 추천 조치 조회",
    description="가상 시연 규칙입니다. 입력한 다음 확인일과 권장일을 함께 반환합니다. 기관 요청은 별도로 제출합니다.",
)
def get_contact_recommendations(client_id: UUID, contact_id: UUID, user_id: CurrentUser, connection: Database):
    return success_response(get_recommendations(connection, user_id, client_id, contact_id))
