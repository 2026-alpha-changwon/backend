"""창원시 기상특보 공개 조회입니다."""

from fastapi import APIRouter

from config.settings import get_settings
from dto.common_dto import ErrorResponse, SuccessResponse
from dto.region_dto import RegionCode
from dto.weather_dto import RegionWeather
from service.weather_service import get_region_weather
from util.response import success_response

router = APIRouter(tags=["Regions"])


@router.get(
    "/regions/{code}/weather", operation_id="getRegionWeather",
    summary="창원시 폭염과 한파 특보 및 수집 상태 조회",
    description="행정기관코드로 창원 특보구역의 주의보와 경보를 조회합니다. "
                "수집 지연, 실패, 자료 부재 시 현재 발효 여부는 UNKNOWN입니다.",
    response_model=SuccessResponse[RegionWeather],
    responses={404: {"model": ErrorResponse}, 422: {"model": ErrorResponse}},
)
def region_weather(code: RegionCode):
    data = get_region_weather(code, get_settings().cache_dir)
    return success_response(data, headers={"Cache-Control": "no-store"})
