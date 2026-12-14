"""창원 기상특보 조회 응답입니다."""

from datetime import date, datetime
from typing import Literal

from pydantic import BaseModel, Field


class WeatherAlert(BaseModel):
    alert_id: str
    kind: Literal["HEAT", "COLD"]
    severity: Literal["ADVISORY", "WARNING"]
    area_code: str
    source_region: str | None
    issued_at: datetime
    effective_at: datetime
    ended_at: datetime | None = Field(description="공식 해제 시각이 확인된 경우에만 제공합니다.")
    source_url: str


class RegionWeather(BaseModel):
    region_code: str
    region_name: str
    area_code: str
    area_name: str
    supported_types: list[Literal["HEAT", "COLD"]]
    source_url: str
    area_source_url: str
    as_of_at: datetime
    reference_date: date | None
    last_success_at: datetime | None
    last_attempt_at: datetime | None
    valid_until: datetime | None
    fetch_status: Literal["SUCCESS", "DELAYED", "FAILED", "UNAVAILABLE"]
    alert_status: Literal["ACTIVE", "NONE", "UNKNOWN"]
    active_alerts: list[WeatherAlert] | None = Field(description="수집 상태를 확인할 수 없으면 null입니다.")
    scheduled_alerts: list[WeatherAlert] | None
    released_alerts: list[WeatherAlert] | None = Field(description="현재 원자료에 해제 시각이 있는 건만 포함합니다.")
