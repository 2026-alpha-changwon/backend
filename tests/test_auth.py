"""로그인 쿠키, 계정 범위, 세션 만료와 브라우저 요청 검증입니다."""

import asyncio
import json
import secrets
import unittest
from datetime import datetime, timedelta, timezone
from hashlib import scrypt, sha256
from http.cookies import SimpleCookie
from unittest.mock import Mock, patch
from uuid import uuid4

from config.database import get_connection, get_write_connection
from config.settings import get_settings
from main import app
from service import auth_service


class AuthTests(unittest.TestCase):
    def setUp(self):
        self.connection = Mock()
        self.enterContext(patch.dict(app.dependency_overrides, {
            get_connection: lambda: self.connection,
            get_write_connection: lambda: self.connection,
        }))
        self.account = dict(id=uuid4(), name="시험", role="WORKER", organization_id=uuid4(),
                            organization_name="시험 기관", can_process_referrals=False)
        self.now = datetime.now(timezone.utc)
        self.sessions = {}
        self.connection.execute.side_effect = self.execute

    def execute(self, sql, args=()):
        cursor = Mock()
        if "u.password_hash" in sql:
            cursor.fetchone.return_value = dict(self.account, password_hash=self.stored)
        elif "INSERT INTO user_sessions" in sql:
            expiry = self.now + timedelta(seconds=args[-1])
            self.sessions[args[-2]] = expiry
            cursor.fetchone.return_value = {"expires_at": expiry}
        elif "FROM user_sessions" in sql:
            expiry = self.sessions.get(args[0])
            cursor.fetchone.return_value = dict(self.account, expires_at=expiry) if expiry and expiry > self.now else None
        elif "UPDATE user_sessions" in sql:
            cursor.fetchone.return_value = self.sessions.pop(args[0], None)
        elif "FROM regions" in sql:
            cursor.fetchall.return_value = []
        else:
            raise AssertionError("예상하지 못한 쿼리입니다.")
        return cursor

    def call(self, path, *, body=None, cookie=None, origin=None, mime="application/json"):
        method = "POST" if body is not None or path == "/auth/logout" else "GET"
        headers = []
        if body is not None:
            headers.append((b"content-type", mime.encode()))
        if cookie:
            headers.append((b"cookie", cookie.encode()))
        if origin:
            headers.append((b"origin", origin.encode()))
        messages = []

        async def receive():
            return {"type": "http.request", "body": json.dumps(body).encode() if body is not None else b""}

        async def send(message):
            messages.append(message)

        asyncio.run(app({
            "type": "http", "asgi": {"version": "3.0"}, "method": method, "scheme": "https",
            "path": path, "root_path": "", "query_string": b"", "headers": headers,
            "client": ("127.0.0.1", 1234), "server": ("test", 443), "http_version": "1.1",
        }, receive, send))
        response = messages[0]
        output = dict(response["headers"])
        self.assertEqual(output.get(b"cache-control"), b"no-store")
        payload = b"".join(part.get("body", b"") for part in messages)
        return response["status"], output, json.loads(payload) if payload else None

    def test_session_cookie_and_independent_logout(self):
        password = secrets.token_urlsafe()
        salt = secrets.token_bytes(16)
        digest = scrypt(password.encode(), salt=salt, n=32768, r=8, p=3, maxmem=67108864, dklen=32)
        self.stored = f"scrypt$32768$8$3${salt.hex()}${digest.hex()}"
        body = dict(login_id="fixture", password=password)
        cookies = []
        for _ in range(2):
            status, headers, response = self.call("/auth/login", body=body)
            self.assertEqual(status, 200)
            morsel = SimpleCookie(headers[b"set-cookie"].decode())[get_settings().session_cookie_name]
            self.assertTrue(morsel["secure"] and morsel["httponly"])
            self.assertEqual((morsel["samesite"], morsel["path"]), ("none", "/"))
            self.assertEqual(int(morsel["max-age"]), get_settings().session_ttl_seconds)
            self.assertTrue(sha256(morsel.value.encode()).hexdigest() in self.sessions)
            self.assertTrue(all(value not in str(response) for value in (password, self.stored, morsel.value)))
            cookies.append(f"{morsel.key}={morsel.value}")
        self.assertEqual(len(self.sessions), 2)
        self.assertEqual(self.call("/auth/me", cookie=cookies[0])[0], 200)
        self.assertEqual(self.call("/admin/assignments", cookie=cookies[0])[0], 403)
        status, headers, data = self.call("/auth/logout", cookie=cookies[0])
        self.assertEqual((status, data), (204, None))
        self.assertTrue(b"Max-Age=0" in headers[b"set-cookie"])
        self.assertEqual(self.call("/auth/me", cookie=cookies[0])[0], 401)
        self.assertEqual(self.call("/auth/me", cookie=cookies[1])[0], 200)
        self.account["role"] = "ADMIN"
        self.assertEqual(self.call("/clients", cookie=cookies[1])[0], 403)
        self.now += timedelta(seconds=get_settings().session_ttl_seconds)
        self.assertEqual(self.call("/auth/me", cookie=cookies[1])[0], 401)

    def test_no_implicit_user_or_origin(self):
        for path in ("/auth/me", "/clients", "/admin/assignments", "/auth/logout"):
            self.assertEqual(self.call(path)[0], 401)
        self.assertEqual(self.call("/plans/generate", body={})[0], 401)
        self.assertEqual(self.call("/auth/login", body={}, mime="text/plain")[0], 415)
        for origin in ("null", "https://unauthorized.invalid"):
            self.assertEqual(self.call("/auth/login", body={}, origin=origin)[0], 403)
            self.assertEqual(self.call("/auth/logout", origin=origin)[0], 403)
        self.connection.execute.assert_not_called()

    def test_malformed_or_inactive_credentials(self):
        for password in ("", " ", None):
            self.assertEqual(self.call("/auth/login", body=dict(login_id="fixture", password=password))[0], 422)
        with patch.object(auth_service, "scrypt", return_value=bytes(32)) as derive:
            for stored in (None, "!", "invalid"):
                self.assertFalse(auth_service._verify(secrets.token_urlsafe(), stored))
            self.assertEqual(derive.call_count, 3)
        self.stored = "!"
        status, headers, output = self.call("/auth/login", body=dict(login_id="fixture", password=secrets.token_urlsafe()))
        self.assertEqual((status, output["error"]["code"]), (401, "AUTH_INVALID_CREDENTIALS"))
        self.assertNotIn(b"set-cookie", headers)
