"""요청 쿠키로 개인 업무와 기관 연계의 사용자 범위를 확인합니다."""

from typing import Annotated
from uuid import UUID

from fastapi import Depends, Security
from fastapi.security import APIKeyCookie
from psycopg import Connection

from config.database import get_connection, get_write_connection
from config.settings import get_settings
from service.auth_service import get_session_user_id
from util.errors import ApiError

session_cookie = APIKeyCookie(
    name=get_settings().session_cookie_name, scheme_name="CookieAuth", auto_error=False,
)


def get_session_token(token: Annotated[str | None, Security(session_cookie)]) -> str:
    if not token:
        raise ApiError("AUTH_REQUIRED", "로그인이 필요합니다.", status_code=401)
    return token


Token = Annotated[str, Depends(get_session_token)]
Database = Annotated[Connection, Depends(get_connection)]
WriteDatabase = Annotated[Connection, Depends(get_write_connection, scope="function")]


def get_current_user_id(token: Token, connection: Database) -> UUID:
    return get_session_user_id(connection, token)


def get_current_writer_id(token: Token, connection: WriteDatabase) -> UUID:
    return get_session_user_id(connection, token)


def get_referral_processor_id(token: Token, connection: WriteDatabase) -> UUID:
    return get_session_user_id(connection, token, worker_only=False)


def get_referral_inbox_user_id(token: Token, connection: Database) -> UUID:
    return get_session_user_id(connection, token, worker_only=False)
