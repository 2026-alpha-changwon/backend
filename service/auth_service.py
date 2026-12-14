"""계정 검증과 개별 세션의 발급, 조회 및 폐기를 처리합니다."""

import secrets
from hashlib import scrypt, sha256
from threading import BoundedSemaphore
from uuid import UUID, uuid4

from psycopg import Connection

from dto.auth_dto import AllowedRegion, AssignmentData, AssignmentQuery, LoginRequest, UserData
from util.errors import ApiError


# 동시 검증의 메모리 사용량을 제한합니다.
_HASH_SLOTS = BoundedSemaphore(2)
_USER = """
SELECT u.id, u.name, u.role, u.organization_id, o.name AS organization_name,
       u.can_process_referrals
"""
_SESSION = _USER + """
     , s.expires_at
FROM user_sessions s
JOIN users u ON u.id = s.user_id AND u.is_active
JOIN organizations o ON o.id = u.organization_id AND o.is_active
WHERE s.token_hash = %s AND s.revoked_at IS NULL AND s.expires_at > statement_timestamp()
"""
_REGIONS = """
SELECT r.id, r.name, d.id AS district_id, d.name AS district_name
FROM regions r JOIN regions d ON d.id = r.parent_id
WHERE r.level = 'DONG'
  AND r.valid_from <= (statement_timestamp() AT TIME ZONE 'Asia/Seoul')::date
  AND (r.valid_to IS NULL OR r.valid_to > (statement_timestamp() AT TIME ZONE 'Asia/Seoul')::date)
  AND d.valid_from <= (statement_timestamp() AT TIME ZONE 'Asia/Seoul')::date
  AND (d.valid_to IS NULL OR d.valid_to > (statement_timestamp() AT TIME ZONE 'Asia/Seoul')::date)
  AND EXISTS (SELECT 1 FROM organization_regions WHERE organization_id = %s AND region_id IN (r.id, d.id))
  AND EXISTS (SELECT 1 FROM user_regions WHERE user_id = %s AND region_id IN (r.id, d.id))
ORDER BY d.name, r.name, r.id
"""


def _verify(password: str, stored: str | None) -> bool:
    # 잠긴 계정과 존재하지 않는 계정에도 같은 연산을 수행합니다.
    salt, expected = bytes(16), bytes(32)
    valid = False
    try:
        scheme, salt_hex, digest_hex = (stored or "").rsplit("$", 2)
        if scheme == "scrypt$32768$8$3" and len(salt_hex) == 32 and len(digest_hex) == 64:
            raw_salt, digest = bytes.fromhex(salt_hex), bytes.fromhex(digest_hex)
            if len(raw_salt) == 16 and len(digest) == 32:
                salt, expected, valid = raw_salt, digest, True
    except ValueError:
        pass
    actual = scrypt(password.encode(), salt=salt, n=32768, r=8, p=3, dklen=32, maxmem=67108864)
    return secrets.compare_digest(actual, expected) and valid


def _expired():
    return ApiError("AUTH_REQUIRED", "로그인이 필요합니다.", status_code=401)


def _session(connection: Connection, token: str) -> dict:
    row = connection.execute(_SESSION, (sha256(token.encode()).hexdigest(),)).fetchone()
    if not row:
        raise _expired()
    return row


def get_session_user_id(connection: Connection, token: str, *, worker_only: bool = True) -> UUID:
    account = _session(connection, token)
    if worker_only and account["role"] != "WORKER":
        raise ApiError("WORKER_REQUIRED", "담당자 권한이 필요합니다.", status_code=403)
    return account["id"]


def _profile(connection, account):
    regions = [AllowedRegion(**row) for row in connection.execute(
        _REGIONS, (account["organization_id"], account["id"]),
    ).fetchall()]
    return UserData(**account, regions=regions, allowed_region_ids=[r.id for r in regions])


def current_user(connection: Connection, token: str) -> UserData:
    return _profile(connection, _session(connection, token))


def login(connection: Connection, body: LoginRequest, ttl: int) -> tuple[UserData, str]:
    if not _HASH_SLOTS.acquire(blocking=False):
        raise ApiError("LOGIN_BUSY", "잠시 후 다시 로그인해 주세요.", status_code=429)
    try:
        account = connection.execute(
            _USER + """
                 , u.password_hash
            FROM users u JOIN organizations o ON o.id = u.organization_id AND o.is_active
            WHERE u.login_id = %s AND u.is_active FOR SHARE OF u, o
            """, (body.login_id,),
        ).fetchone()
        if not _verify(body.password.get_secret_value(), account.pop("password_hash") if account else None):
            raise ApiError("AUTH_INVALID_CREDENTIALS", "아이디 또는 비밀번호를 확인해 주세요.", status_code=401)
    finally:
        _HASH_SLOTS.release()
    token = secrets.token_urlsafe(32)
    account["expires_at"] = connection.execute(
        """
        INSERT INTO user_sessions (id, user_id, token_hash, expires_at)
        VALUES (%s, %s, %s, statement_timestamp() + make_interval(secs => %s))
        RETURNING expires_at
        """, (uuid4(), account["id"], sha256(token.encode()).hexdigest(), ttl),
    ).fetchone()["expires_at"]
    return _profile(connection, account), token


def logout(connection: Connection, token: str) -> None:
    row = connection.execute(
        """
        UPDATE user_sessions s SET revoked_at = statement_timestamp(), updated_at = statement_timestamp(),
                                   version = s.version + 1
        FROM users u JOIN organizations o ON o.id = u.organization_id
        WHERE s.token_hash = %s AND s.revoked_at IS NULL AND s.expires_at > statement_timestamp()
          AND s.user_id = u.id AND u.is_active AND o.is_active
        RETURNING s.id
        """, (sha256(token.encode()).hexdigest(),),
    ).fetchone()
    if row is None:
        raise _expired()


def assignments(connection: Connection, token: str, query: AssignmentQuery) -> AssignmentData:
    account = current_user(connection, token)
    if account.role != "ADMIN" or query.organization_id not in (None, account.organization_id):
        raise ApiError("ASSIGNMENT_FORBIDDEN", "배정 현황 조회 권한이 없습니다.", status_code=403)
    regions = [r for r in account.regions if query.region_id in (None, r.id, r.district_id)]
    if query.region_id is not None and not regions:
        raise ApiError("ASSIGNMENT_FORBIDDEN", "배정 현황 조회 권한이 없습니다.", status_code=403)
    now = connection.execute("SELECT statement_timestamp() AS at").fetchone()["at"]
    rows = connection.execute(
        """
        WITH scoped AS (
            SELECT u.id AS worker_id, u.name AS worker_name, r.id AS region_id, r.name AS region_name,
                   a.client_id
            FROM users u JOIN regions r ON r.id = ANY(%(regions)s::uuid[])
            LEFT JOIN clients c ON c.organization_id = u.organization_id AND c.region_id = r.id
            LEFT JOIN client_assignments a ON a.client_id = c.id AND a.worker_id = u.id
                 AND a.starts_at <= %(now)s AND (a.ends_at IS NULL OR a.ends_at > %(now)s)
            WHERE u.is_active AND u.organization_id = %(organization)s AND u.role = 'WORKER'
              AND EXISTS (SELECT 1 FROM user_regions ur WHERE ur.user_id = u.id
                          AND ur.region_id IN (r.id, r.parent_id))
        )
        SELECT worker_id, worker_name, region_id, region_name, count(DISTINCT client_id) AS assigned_count,
               (SELECT count(DISTINCT client_id) FROM scoped) AS total
        FROM scoped GROUP BY worker_id, worker_name, region_id, region_name
        ORDER BY region_name, region_id, worker_name, worker_id
        """, {"regions": [r.id for r in regions], "organization": account.organization_id, "now": now},
    ).fetchall()
    return AssignmentData(organization_id=account.organization_id, organization_name=account.organization_name,
                          regions=regions, queried_at=now, assigned_count=rows[0]["total"] if rows else 0, items=rows)
