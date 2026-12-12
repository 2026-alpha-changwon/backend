"""위도와 경도 사이의 구면 직선거리를 미터로 계산합니다."""

import math

EARTH_RADIUS_M = 6_371_008.8


def distance_m(latitude: float, longitude: float, point_latitude: float, point_longitude: float) -> float:
    latitude_delta = math.radians(point_latitude - latitude)
    longitude_delta = math.radians(point_longitude - longitude)
    haversine = math.sin(latitude_delta / 2) ** 2 + (
        math.cos(math.radians(latitude)) * math.cos(math.radians(point_latitude)) * math.sin(longitude_delta / 2) ** 2
    )
    return 2 * EARTH_RADIUS_M * math.asin(math.sqrt(min(haversine, 1.0)))
