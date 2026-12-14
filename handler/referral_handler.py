"""기관 연계 조회, 요청 및 처리 API입니다."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query, status
from psycopg import Connection

from config.database import get_connection, get_write_connection
from dto.common_dto import ErrorResponse
from dto.referral_dto import (
    ReferralCreateRequest,
    ReferralDetailResponse,
    ReferralListQuery,
    ReferralListResponse,
    ReferralOrganizationQuery,
    ReferralOrganizationsResponse,
    ReferralStatusRequest,
)
from service import referral_service
from util.authentication import (
    get_current_user_id,
    get_current_writer_id,
    get_referral_inbox_user_id,
    get_referral_processor_id,
)
from util.response import success_response


router = APIRouter(
    tags=["Referrals"],
    responses={
        401: {"model": ErrorResponse, "description": "로그인이 필요합니다."},
        404: {"model": ErrorResponse, "description": "요청한 기록이 없거나 접근 권한이 없습니다."},
        422: {"model": ErrorResponse, "description": "입력 내용을 확인해 주세요."},
        503: {"model": ErrorResponse, "description": "DB 연결 실패"},
    },
)

CurrentUser = Annotated[UUID, Depends(get_current_user_id)]
CurrentWriter = Annotated[UUID, Depends(get_current_writer_id)]
ReferralInboxUser = Annotated[UUID, Depends(get_referral_inbox_user_id)]
ReferralProcessor = Annotated[UUID, Depends(get_referral_processor_id)]
Database = Annotated[Connection, Depends(get_connection)]
WriteDatabase = Annotated[Connection, Depends(get_write_connection, scope="function")]


@router.get(
    "/clients/{client_id}/referral-organizations",
    response_model=ReferralOrganizationsResponse,
    operation_id="listReferralOrganizations",
    summary="근거 연락의 지역에 맞는 연계 기관 조회",
)
def list_referral_organizations(
    client_id: UUID, user_id: CurrentUser, connection: Database,
    query: Annotated[ReferralOrganizationQuery, Query()],
):
    return success_response(referral_service.list_referral_organizations(connection, user_id, client_id, query))


@router.get(
    "/clients/{client_id}/referrals",
    response_model=ReferralListResponse,
    operation_id="listClientReferrals",
    summary="대상자의 연계 상태 목록 조회",
)
def list_client_referrals(
    client_id: UUID, user_id: CurrentUser, connection: Database,
    query: Annotated[ReferralListQuery, Query()],
):
    return success_response(referral_service.list_client_referrals(connection, user_id, client_id, query))


@router.post(
    "/clients/{client_id}/referrals",
    response_model=ReferralDetailResponse,
    status_code=status.HTTP_201_CREATED,
    operation_id="createReferral",
    summary="내부 데모 연계 요청 저장",
    responses={409: {"model": ErrorResponse, "description": "요청 키가 충돌합니다."}},
)
def create_referral(
    client_id: UUID, payload: ReferralCreateRequest, user_id: CurrentWriter, connection: WriteDatabase,
):
    saved = referral_service.create_referral(connection, user_id, client_id, payload)
    return success_response(saved, status_code=status.HTTP_201_CREATED)


@router.get(
    "/referrals/inbox",
    response_model=ReferralListResponse,
    operation_id="listIncomingReferrals",
    summary="수신기관의 연계 요청 목록 조회",
    responses={403: {"model": ErrorResponse, "description": "연계 처리 권한이 필요합니다."}},
)
def list_incoming_referrals(
    user_id: ReferralInboxUser, connection: Database, query: Annotated[ReferralListQuery, Query()],
):
    return success_response(referral_service.list_incoming_referrals(connection, user_id, query))


@router.get(
    "/referrals/{referral_id}",
    response_model=ReferralDetailResponse,
    operation_id="getReferral",
    summary="연계 상태 및 처리 이력 조회",
)
def get_referral(referral_id: UUID, user_id: ReferralInboxUser, connection: Database):
    return success_response(referral_service.get_referral(connection, user_id, referral_id))


@router.post(
    "/referrals/{referral_id}/status",
    response_model=ReferralDetailResponse,
    operation_id="updateReferralStatus",
    summary="수신기관 담당자의 진행, 완료 또는 반려 등록",
    responses={409: {"model": ErrorResponse, "description": "버전, 요청 키 또는 연계 상태가 충돌합니다."}},
)
def update_referral_status(
    referral_id: UUID, payload: ReferralStatusRequest, user_id: ReferralProcessor, connection: WriteDatabase,
):
    return success_response(referral_service.update_referral_status(connection, user_id, referral_id, payload))
