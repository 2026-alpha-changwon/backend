"""R09 통합 검증. R09_ROLLBACK_TEST=1을 설정한 기존 창원 개발 DB에서 실행합니다."""

import asyncio
import json
import os
import unittest
from unittest.mock import patch
from urllib.parse import urlencode
from uuid import UUID, uuid4

import psycopg
from psycopg.rows import dict_row

from config.database import get_connection, get_write_connection
from config.settings import get_settings
from main import app
from util.authentication import (
    get_current_user_id, get_current_writer_id, get_referral_inbox_user_id, get_referral_processor_id,
)


CLIENT_ID = UUID("21ecb97b-ebc5-5a07-b88d-85511ebe793a")
CONTACT_ID = UUID("d10330a4-cba9-503c-95f6-cc7b694983be")
SENDER_ID = UUID("bedfe465-7ea8-5356-a760-785d68f2252a")
PROCESSOR_ID = UUID("d4d7aa74-6aa4-53e3-a91b-7252e571eccb")
TARGET_ID = UUID("8ef15bbb-8a24-5721-a076-848571d1759c")


@unittest.skipUnless(os.getenv("R09_ROLLBACK_TEST") == "1", "R09 롤백 통합 검증은 명시적으로 실행합니다.")
class ReferralDatabaseTests(unittest.TestCase):
    def test_referral_workflow_and_rollback(self):
        settings = get_settings()
        self.assertTrue(settings.database_url, "기존 API의 DATABASE_URL이 필요합니다.")
        self.keys = [str(uuid4()) for _ in range(7)]
        baseline = self.snapshot()
        try:
            with self.connect() as connection:
                self.connection = connection
                with (
                    connection.transaction(force_rollback=True),
                    patch.dict(app.dependency_overrides, {
                        get_current_user_id: lambda: SENDER_ID,
                        get_current_writer_id: lambda: SENDER_ID,
                        get_referral_inbox_user_id: lambda: PROCESSOR_ID,
                        get_referral_processor_id: lambda: PROCESSOR_ID,
                        get_connection: self.reuse_connection,
                        get_write_connection: self.reuse_connection,
                    }),
                ):
                    connection.execute("SET LOCAL lock_timeout = '2s'")
                    connection.execute("SET LOCAL statement_timeout = '5s'")
                    self.check_workflow()
        finally:
            self.assertEqual(self.snapshot(), baseline)

    def check_workflow(self):
        referrals = f"/clients/{CLIENT_ID}/referrals"
        organizations = f"/clients/{CLIENT_ID}/referral-organizations"
        query = {"contact_id": CONTACT_ID, "service_type": "WELFARE_CONSULTATION"}
        candidates = self.request("GET", organizations, params=query)["items"]
        self.assertIn(str(TARGET_ID), [item["id"] for item in candidates])
        unavailable = self.request("GET", organizations, params={**query, "service_type": f"R09-{uuid4()}"})
        self.assertEqual(unavailable["items"], [])
        self.request("GET", organizations, 404, params={**query, "contact_id": uuid4()})

        create = {
            "request_key": self.keys[0], "contact_id": str(CONTACT_ID),
            "target_organization_id": str(TARGET_ID), "service_type": "WELFARE_CONSULTATION",
            "reason": "R09 롤백 검증", "requested_action": "내부 데모 상담 요청",
        }
        self.assertEqual(self.request("POST", referrals, 422, {**create, "target_organization_id": str(uuid4())}),
                         "REFERRAL_ORGANIZATION_UNAVAILABLE")
        created = self.request("POST", referrals, 201, create)
        self.assertEqual(created["status"], "REQUESTED")
        self.assertTrue(created["demo"])
        self.assertEqual(created["delivery_status"], "NOT_SENT")
        self.assertEqual(self.request("POST", referrals, 201, create), created)
        self.assertEqual(self.request("POST", referrals, 409, {**create, "reason": "변경"}), "REQUEST_KEY_CONFLICT")
        self.assertEqual(created["events"][0]["actor"]["id"], str(SENDER_ID))
        referral_id = created["referral_id"]
        detail = f"/referrals/{referral_id}"
        status_path = f"{detail}/status"
        self.assertEqual(self.request("GET", detail), created)
        self.assertIn(referral_id, [item["referral_id"] for item in self.request("GET", referrals)["items"]])
        inbox = self.request("GET", "/referrals/inbox", params={"status": "REQUESTED"})["items"]
        self.assertIn(referral_id, [item["referral_id"] for item in inbox])
        self.assertNotIn("phone", next(item for item in inbox if item["referral_id"] == referral_id))

        accept = {"request_key": self.keys[1], "expected_version": 1, "status": "IN_PROGRESS"}
        app.dependency_overrides[get_referral_processor_id] = lambda: SENDER_ID
        app.dependency_overrides[get_referral_inbox_user_id] = lambda: SENDER_ID
        self.assertEqual(self.request("POST", status_path, 404, accept), "REFERRAL_NOT_FOUND")
        self.assertEqual(self.request("GET", "/referrals/inbox", 403), "REFERRAL_PROCESS_FORBIDDEN")
        app.dependency_overrides[get_referral_processor_id] = lambda: PROCESSOR_ID
        app.dependency_overrides[get_referral_inbox_user_id] = lambda: PROCESSOR_ID
        self.assertEqual(self.request("GET", detail), created)
        with self.connection.transaction(force_rollback=True):
            self.connection.execute("UPDATE organizations SET is_active = false WHERE id = %s", (TARGET_ID,))
            self.assertEqual(self.request("GET", "/referrals/inbox", 403), "REFERRAL_PROCESS_FORBIDDEN")
            self.assertEqual(self.request("POST", status_path, 404, accept), "REFERRAL_NOT_FOUND")
            self.assertEqual(self.request("GET", detail, 404), "REFERRAL_NOT_FOUND")
            app.dependency_overrides[get_referral_inbox_user_id] = lambda: SENDER_ID
            self.assertEqual(self.request("GET", detail), created)

        invalid = {"request_key": self.keys[2], "expected_version": 1, "status": "COMPLETED", "result": "완료"}
        self.assertEqual(self.request("POST", status_path, 409, invalid), "REFERRAL_STATE_CONFLICT")
        accepted = self.request("POST", status_path, payload=accept)
        self.assertEqual(accepted["status"], "IN_PROGRESS")
        self.assertEqual(accepted["events"][1]["actor"]["id"], str(PROCESSOR_ID))
        self.assertEqual(self.request("POST", status_path, 409, {**accept, "request_key": self.keys[3]}),
                         "VERSION_CONFLICT")

        complete = {"request_key": self.keys[4], "expected_version": 2, "status": "COMPLETED"}
        self.assertEqual(self.request("POST", status_path, 422, complete), "INVALID_REQUEST")
        completed = self.request("POST", status_path, payload={**complete, "result": "상담 완료"})
        self.assertEqual(completed["accepted_at"], accepted["accepted_at"])
        self.assertIsNotNone(completed["completed_at"])
        self.assertEqual(completed["version"], 3)
        self.assertEqual(self.request("POST", status_path, payload=accept), accepted)
        self.assertEqual(self.request("GET", detail), completed)

        history = self.request("GET", f"/clients/{CLIENT_ID}/history", params={"page_size": 100})
        referral_events = [
            item for item in history["items"]
            if item["detail"].get("referral_id") == referral_id
        ]
        self.assertEqual([item["event_type"] for item in referral_events].count("REFERRAL_REQUEST"), 1)
        self.assertEqual([item["event_type"] for item in referral_events].count("REFERRAL_STATUS_CHANGE"), 2)

        requested = self.request("POST", referrals, 201, {**create, "request_key": self.keys[5]})
        rejected = self.request("POST", f"/referrals/{requested['referral_id']}/status", payload={
            "request_key": self.keys[6], "expected_version": 1, "status": "REJECTED", "result": "처리 대상 아님",
        })
        self.assertEqual(rejected["status"], "REJECTED")
        self.assertIsNone(rejected["accepted_at"])
        self.assertIsNotNone(rejected["rejected_at"])

    @staticmethod
    def connect():
        return psycopg.connect(
            get_settings().database_url, autocommit=True, row_factory=dict_row, connect_timeout=5,
        )

    def snapshot(self):
        with self.connect() as connection, connection.transaction():
            connection.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            self.assertEqual(connection.execute("SELECT current_database() AS name").fetchone()["name"], "changwon_dev")
            return connection.execute(
                """
                SELECT (
                    SELECT jsonb_agg(to_jsonb(referral) ORDER BY referral.id) FROM referrals referral
                    WHERE referral.contact_id = %(contact_id)s
                ) AS referrals, (
                    SELECT jsonb_agg(to_jsonb(event) ORDER BY event.id) FROM referral_events event
                    JOIN referrals referral ON referral.id = event.referral_id
                    WHERE referral.contact_id = %(contact_id)s
                ) AS events, (
                    SELECT jsonb_agg(to_jsonb(request) ORDER BY request.id) FROM mutation_requests request
                    WHERE request.request_key = ANY(%(keys)s)
                ) AS requests, (
                    SELECT is_active FROM organizations WHERE id = %(target_id)s
                ) AS target_active
                """,
                {"contact_id": CONTACT_ID, "keys": self.keys, "target_id": TARGET_ID},
            ).fetchone()

    def reuse_connection(self):
        yield self.connection

    def request(self, method, path, expected=200, payload=None, *, params=None):
        async def call():
            messages = []
            headers = [] if payload is None else [(b"content-type", b"application/json")]

            async def receive():
                body = b"" if payload is None else json.dumps(payload).encode()
                return {"type": "http.request", "body": body, "more_body": False}

            async def send(message):
                messages.append(message)

            await app(
                {
                    "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1",
                    "method": method, "scheme": "http", "path": path, "root_path": "",
                    "query_string": urlencode(params or {}).encode(), "headers": headers,
                    "client": ("127.0.0.1", 12345), "server": ("test", 80),
                },
                receive, send,
            )
            status = next(message["status"] for message in messages if message["type"] == "http.response.start")
            body = json.loads(b"".join(
                message.get("body", b"") for message in messages if message["type"] == "http.response.body"
            ))
            return status, body

        with self.connection.transaction(force_rollback=expected >= 400):
            status, body = asyncio.run(call())
            self.assertEqual(status, expected, body)
        return body["error"]["code"] if expected >= 400 else body["data"]
