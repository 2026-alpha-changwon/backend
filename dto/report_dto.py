"""R11 주간 확인율의 요청과 응답입니다."""

import re
from datetime import date, timedelta
from typing import Literal
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator

from dto.common_dto import SuccessResponse


class WeeklyReportQuery(BaseModel):
    model_config = ConfigDict(extra="forbid")

    week_start: date = Field(description="한국 날짜 기준 선택 주간의 월요일")

    @field_validator("week_start", mode="before")
    @classmethod
    def validate_week_start(cls, value: object) -> object:
        if type(value) is date or (isinstance(value, str) and re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value)):
            return value
        raise ValueError("week_start는 YYYY-MM-DD 형식의 날짜여야 합니다.")

    @field_validator("week_start")
    @classmethod
    def validate_monday(cls, value: date) -> date:
        if value.weekday() != 0 or value > date.max - timedelta(days=7):
            raise ValueError("week_start는 한국 날짜 기준 월요일이어야 하며 다음 주를 계산할 수 있어야 합니다.")
        return value


class WeeklyReportData(BaseModel):
    week_start: date
    period_start: AwareDatetime = Field(description="포함하는 주간 시작 시각")
    period_end: AwareDatetime = Field(description="포함하지 않는 다음 주 시작 시각")
    queried_at: AwareDatetime = Field(description="조회 시각까지 등록된 성공 확인을 집계하는 기준시각")
    snapshot_id: UUID | None = Field(description="고정한 주초 명단 ID")
    baseline_at: AwareDatetime | None = Field(description="명단 선정의 기준시각")
    policy_version: str | None
    assigned_count: int | None = Field(ge=0, description="주초에 담당 범위에 속한 고유 대상자 수")
    eligible_count: int | None = Field(ge=0, description="주초에 유효 점수가 있어 순위에 포함한 인원")
    excluded_count: int | None = Field(ge=0, description="주초에 유효 점수가 없어 순위에서 제외한 인원")
    exclusion_counts: dict[str, int] | None = Field(description="미산정과 만료 등 저장된 제외 사유별 인원")
    numerator: int | None = Field(ge=0, description="선정 명단에서 주간 방문 또는 전화에 성공한 고유 대상자 수")
    denominator: int | None = Field(ge=0, description="주초에 확정한 상위 20% 인원")
    rate_percent: float | None = Field(ge=0, le=100, description="확인율을 0에서 100 사이 백분율로 표시. 산출 불가 시 null")
    status: Literal["AVAILABLE", "UNAVAILABLE"]
    unavailable_reason: Literal["NO_BASELINE", "NO_ELIGIBLE_MEMBERS"] | None
    data_mode: Literal["DEMO"] = "DEMO"


WeeklyReportResponse = SuccessResponse[WeeklyReportData]
