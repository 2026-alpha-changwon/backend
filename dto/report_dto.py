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


class MonthlyReportQuery(BaseModel):
    model_config = ConfigDict(extra="forbid")
    month: str = Field(pattern=r"^[0-9]{4}-(?:0[1-9]|1[0-2])$", description="한국 날짜 기준 YYYY-MM")

    @field_validator("month")
    @classmethod
    def valid_month(cls, value: str) -> str:
        if value.startswith("0000") or value == "9999-12":
            raise ValueError("다음 달을 계산할 수 있는 연월이 필요합니다.")
        return value


class EvidenceReviewReport(BaseModel):
    numerator: int
    denominator: int
    unmeasured_count: int
    rate_percent: float | None
    status: Literal["AVAILABLE", "UNAVAILABLE", "UNMEASURED"]


class ReportContact(BaseModel):
    client_id: UUID
    contact_id: UUID
    channel: str
    result: str
    occurred_at: AwareDatetime
    crisis_detected: bool | None
    crisis_recorded_at: AwareDatetime | None
    no_action_reason: str | None


class ReportBenefitAction(BaseModel):
    client_id: UUID
    benefit_id: UUID
    action_id: UUID
    action: str
    occurred_at: AwareDatetime
    contact_id: UUID | None
    contact_link_status: Literal["LINKED", "STANDALONE", "UNKNOWN"]
    contact_channel: str | None
    contact_occurred_at: AwareDatetime | None


class ReportReferral(BaseModel):
    client_id: UUID
    contact_id: UUID
    referral_id: UUID
    status: str
    occurred_at: AwareDatetime
    crisis_recorded_at: AwareDatetime | None
    requested_at: AwareDatetime
    accepted_at: AwareDatetime | None
    completed_at: AwareDatetime | None
    crisis_measurement: Literal["MEASURED", "PENDING", "REJECTED_BEFORE_ACCEPTANCE",
                                "MISSING_TIME", "INVALID_ORDER"] | None
    within_72_hours: bool | None
    crisis_to_acceptance_hours: float | None
    contact_to_acceptance_hours: float | None
    request_to_acceptance_hours: float | None


class CrisisAcceptanceReport(BaseModel):
    numerator: int
    denominator: int
    rate_percent: float | None
    status: Literal["AVAILABLE", "UNMEASURED"]
    average_hours: float | None
    pending_count: int
    overdue_pending_count: int
    rejected_before_acceptance_count: int
    missing_time_count: int
    invalid_order_count: int


class ActivityReport(BaseModel):
    visit_count: int
    phone_count: int
    crisis_count: int
    no_action_count: int
    discovered_count: int
    visit_discovered_count: int
    application_assisted_count: int
    referral_requested_count: int
    referral_completed_count: int = Field(description="기간 안에 완료된 요청 수")
    requested_then_completed_count: int = Field(description="기간 안에 요청하고 조회 시점까지 완료된 수")
    referral_completion_rate_percent: float | None
    crisis_acceptance: CrisisAcceptanceReport
    contacts: list[ReportContact]
    benefit_actions: list[ReportBenefitAction]
    referrals: list[ReportReferral]


class MonthlyReportData(BaseModel):
    month: str
    period_start: AwareDatetime
    period_end: AwareDatetime
    queried_at: AwareDatetime
    activity: ActivityReport
    data_mode: Literal["DEMO"] = "DEMO"


MonthlyReportResponse = SuccessResponse[MonthlyReportData]


class WeeklyReportData(BaseModel):
    activity: ActivityReport
    evidence_review: EvidenceReviewReport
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
