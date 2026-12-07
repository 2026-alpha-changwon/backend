"""R04 담당자 업무 요약의 요청과 응답입니다."""

import re
from datetime import date
from typing import Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator

from dto.common_dto import SuccessResponse


class DashboardQuery(BaseModel):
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
        if value.weekday() != 0:
            raise ValueError("week_start는 한국 날짜 기준 월요일이어야 합니다.")
        return value


class DashboardRiskGradeCounts(BaseModel):
    LOW: int = Field(ge=0)
    MEDIUM: int = Field(ge=0)
    HIGH: int = Field(ge=0)
    UNKNOWN: int = Field(ge=0, description="현재 유효한 완성 위험등급이 없는 인원")


class DashboardPlanCounts(BaseModel):
    VISIT: int = Field(ge=0)
    PHONE: int = Field(ge=0)
    MONITOR: int = Field(ge=0)


class DashboardData(BaseModel):
    week_start: date
    queried_at: AwareDatetime
    assignment_scope: Literal["CURRENT_ASSIGNMENT"] = "CURRENT_ASSIGNMENT"
    assigned_count: int = Field(ge=0, description="조회 기준시각에 담당자에게 배정된 대상자 수")
    risk_grade_counts: DashboardRiskGradeCounts
    unchecked_count: int = Field(ge=0, description="선택 주간에 성공 확인이 없는 담당 대상자 수")
    unchecked_rule: Literal["NO_SUCCESS_IN_SELECTED_WEEK"] = "NO_SUCCESS_IN_SELECTED_WEEK"
    plan_counts: DashboardPlanCounts
    needs_benefit_review_count: int = Field(ge=0, description="혜택 확인이 필요한 담당 대상자 수")
    data_mode: Literal["DEMO"] = "DEMO"


DashboardResponse = SuccessResponse[DashboardData]
