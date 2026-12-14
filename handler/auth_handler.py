"""로그인, 현재 세션 확인, 로그아웃과 관리자 배정 조회입니다."""

from typing import Annotated

from fastapi import APIRouter, Query

from config.settings import get_settings
from dto.auth_dto import AssignmentQuery, AssignmentResponse, LoginRequest, UserResponse
from dto.common_dto import ErrorResponse
from service import auth_service
from util.authentication import Database, Token, WriteDatabase
from util.response import success_response

router = APIRouter(tags=["Auth"], responses={
    401: {"model": ErrorResponse, "description": "계정 확인 실패 또는 세션 만료"},
    403: {"model": ErrorResponse, "description": "허용되지 않은 출처 또는 권한 범위"},
    422: {"model": ErrorResponse, "description": "입력 확인 필요"},
    503: {"model": ErrorResponse, "description": "DB 연결 실패"},
})


_WRITE_ERRORS = {
    403: {"model": ErrorResponse, "description": "허용되지 않은 브라우저 출처는 ORIGIN_FORBIDDEN"},
    415: {"model": ErrorResponse, "description": "본문은 application/json만 허용합니다. 오류 코드는 JSON_REQUIRED"},
}


def _cookie_header(description: str):
    return {"Set-Cookie": {"description": description, "schema": {"type": "string"}}}


@router.post(
    "/auth/login", response_model=UserResponse, operation_id="login", summary="로그인",
    description="허용된 프론트에서 자격 증명을 포함해 호출합니다. 동시 로그인을 허용합니다.",
    responses={
        **_WRITE_ERRORS,
        200: {"description": "현재 사용자와 권한", "headers": _cookie_header(
            "현재 세션을 Secure, HttpOnly, SameSite=None, Path=/ 쿠키로 설정합니다."
        )},
        429: {"model": ErrorResponse, "description": "동시 로그인 처리 한도 초과"},
    },
)
def login(body: LoginRequest, connection: WriteDatabase):
    settings = get_settings()
    profile, token = auth_service.login(connection, body, settings.session_ttl_seconds)
    response = success_response(profile)
    response.set_cookie(settings.session_cookie_name, token, max_age=settings.session_ttl_seconds,
                        httponly=True, secure=True, path="/", samesite="none")
    return response


@router.get("/auth/me", response_model=UserResponse, operation_id="getCurrentUser", summary="현재 세션과 권한 조회")
def current_user(token: Token, connection: Database):
    return success_response(auth_service.current_user(connection, token))


@router.post(
    "/auth/logout", status_code=204, operation_id="logout", summary="현재 세션 로그아웃",
    responses={
        **_WRITE_ERRORS,
        204: {"description": "현재 세션 폐기", "headers": _cookie_header("같은 경로의 세션 쿠키를 삭제합니다.")},
    },
)
def logout(token: Token, connection: WriteDatabase):
    auth_service.logout(connection, token)
    response = success_response(status_code=204)
    response.delete_cookie(get_settings().session_cookie_name, path="/", httponly=True, secure=True, samesite="none")
    return response


@router.get("/admin/assignments", response_model=AssignmentResponse, operation_id="getAssignments",
            summary="관리자 소속 기관의 허용 지역별 담당자와 배정 인원 조회")
def assignments(token: Token, connection: Database, query: Annotated[AssignmentQuery, Query()]):
    return success_response(auth_service.assignments(connection, token, query))
