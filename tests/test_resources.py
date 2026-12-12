"""공개 지점 범위, 좌표 결측과 배정 위치의 외부 노출 방지를 검증합니다."""

from unittest.mock import MagicMock, patch
from urllib.parse import unquote
from uuid import uuid4

from config.database import get_connection
from data.public_data import snapshot
from main import app
from tests.test_clients import APIRequestCase


class ResourceTests(APIRequestCase):
    def test_facility_coverage_and_shared_locations(self):
        data = self.get_data("/facilities")
        self.assertEqual((data["total"], data["unmapped_count"]), (1046, 58))
        self.assertEqual(self.get_data("/facilities", {"mapped_only": True})["total"], 988)
        for code, total in zip(snapshot("population")["pilot_dong_codes"], (12, 18, 20)):
            data = self.get_data("/facilities", {"region_code": code, "facility_type": "경로당"})
            self.assertEqual(data["total"], total)
        rows = self.get_data("/facilities", {"search": "사파대동"})["items"]
        self.assertEqual({r["facility_id"] for r in rows}, {"SC-202602-307", "SC-202602-308"})
        self.assertTrue(all(r["shared_location"] for r in rows))
        missing = self.get_data("/facilities/SC-202602-37")
        self.assertIsNone(missing["latitude"])
        self.assertEqual(set(missing["missing_reasons"]), {"phone", "opening_hours", "coordinates"})
        self.assert_error("/facilities/absent", 404, "FACILITY_NOT_FOUND")

    def test_map_bounds_and_source(self):
        params = {"south": 35.2169, "north": 35.217, "west": 128.705, "east": 128.706}
        data = self.get_data("/facilities", {**params, "search": "노인복지관"})
        self.assertEqual(data["total"], 1)
        item = data["items"][0]
        self.assertEqual(item["facility_id"], "WC-SEONGSAN")
        self.assertTrue(item["opening_hours_source_url"].endswith("guide_01.php"))
        for bad in ({"west": 120}, {**params, "east": 120}, {**params, "north": "nan"}):
            self.assert_error("/facilities", 422, "INVALID_REQUEST", bad)

    def test_stop_search_and_distance(self):
        stops = self.get_data("/bus-stops", {"search": "중앙동행정복지센터"})
        self.assertEqual({r["stop_id"] for r in stops["items"]}, {"CWB379000890", "CWB379000908"})
        self.assertIsNone(stops["items"][0]["distance_m"])
        nearest = self.get_data("/bus-stops", {"facility_id": "WC-SEONGSAN", "page_size": 3})
        self.assertEqual(nearest["total"], 3555)
        distances = [r["distance_m"] for r in nearest["items"]]
        self.assertEqual(distances, sorted(distances))
        self.assertAlmostEqual(distances[0], 146.3, places=1)
        self.assert_error("/bus-stops", 422, "COORDINATES_UNAVAILABLE", {"facility_id": "SC-202602-37"})

    def test_only_server_resolved_public_points_in_link(self):
        params = {"origin_id": "WC-SEONGSAN", "destination_id": "CWB379000890", "mode": "walk"}
        for mode in ("walk", "car", "traffic"):
            url = self.get_data("/routes/link", {**params, "mode": mode})["url"]
            self.assertTrue(url.startswith(f"https://map.kakao.com/link/by/{mode}/%"))
            self.assertIn("성산노인종합복지관,35.216904,128.705203/", unquote(url))
        for extra in ({"client_id": str(uuid4())}, {"latitude": 35}, {"address": "개인주소"},
                      {"mode": "flight"}, {"destination_id": "WC-SEONGSAN"}):
            self.assert_error("/routes/link", 422, "INVALID_REQUEST", params | extra)
        self.assert_error("/routes/link", 422, "INVALID_REQUEST", [*params.items(), ("mode", "traffic")])
        self.assert_error("/routes/link", 404, "PUBLIC_POINT_NOT_FOUND", params | {"origin_id": str(uuid4())})
        self.assert_error("/routes/link", 422, "COORDINATES_UNAVAILABLE", params | {"origin_id": "SC-202602-37"})

    def test_private_nearby_is_local_and_permission_scoped(self):
        connection = MagicMock()
        app.dependency_overrides[get_connection] = lambda: connection
        client_id = uuid4()
        path = f"/clients/{client_id}/nearby"
        row = connection.execute.return_value
        row.fetchone.return_value = None
        self.assert_error(path, 404, "CLIENT_NOT_FOUND")
        self.assertEqual(connection.execute.call_args.args[1], {"client_id": client_id, "user_id": self.user_id})
        row.fetchone.return_value = {"latitude": None, "longitude": None}
        self.assertEqual(self.get_data(path)["location_status"], "UNAVAILABLE")
        row.fetchone.return_value = {"latitude": 35.2169041, "longitude": 128.7052031}
        with patch("socket.socket.connect", side_effect=AssertionError("외부 연결")):
            data = self.get_data(path, {"radius_m": 10, "limit": 1})
        self.assertEqual(data["facilities"][0]["facility_id"], "WC-SEONGSAN")
        self.assertEqual(data["stops"], [])
        for private in (str(client_id), "35.2169041", "128.7052031"):
            self.assertNotIn(private, str(data))
        self.assert_error(path, 422, "INVALID_REQUEST", {"latitude": 35})
