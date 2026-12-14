"""창원 행정구역에 공통으로 적용되는 기상청 특보구역을 조회합니다."""

from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from data.public_data import get_region
from data.risk_sources import read_weather_area
from data.risk_weather import AREA_GUIDE_URL, CHANGWON_AREA_CODE, WARNING_URL
from dto.weather_dto import RegionWeather


def get_region_weather(code: str, cache_dir: Path | None, *, now: datetime | None = None) -> RegionWeather:
    region = get_region(code)
    as_of_at = now or datetime.now(ZoneInfo("Asia/Seoul"))
    result = read_weather_area(cache_dir, CHANGWON_AREA_CODE, as_of_at)
    return RegionWeather(
        region_code=code, region_name=region["name"], area_code=CHANGWON_AREA_CODE,
        area_name="창원", supported_types=["HEAT", "COLD"], source_url=WARNING_URL,
        area_source_url=AREA_GUIDE_URL, as_of_at=as_of_at, **result,
    )
