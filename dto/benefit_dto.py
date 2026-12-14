"""R08 복지혜택 조회와 지원 행동의 요청 및 응답입니다."""

import re
from datetime import date, datetime, timezone
from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StringConstraints, field_validator, model_validator

from dto.client_dto import BenefitAction, ReceiptStatus, SupportStatus
from dto.common_dto import SuccessResponse

BenefitType = Literal["CASH", "CARE", "COUNSELING", "HEALTH", "TRANSPORT", "RESOURCE"]
BenefitPrecheckStatus = Literal["RECEIVING", "ON_HOLD", "CHECK_REQUIRED", "NOT_CANDIDATE", "CANDIDATE"]
BenefitIncomeCheckStatus = Literal["MET", "NOT_MET", "NEEDS_CONFIRMATION", "STANDARD_UNAVAILABLE"]
BenefitRequestKey = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=128, pattern=r"^[^\x00]*$"),
]
BenefitNote = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, pattern=r"^[^\x00]*$")]


class ClientBenefitActionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    request_key: BenefitRequestKey = Field(description="같은 행동을 재시도할 때 유지하는 요청 키")
    expected_version: Annotated[int, Field(ge=1, le=2**63 - 1, strict=True)] | None = Field(
        description="연결된 혜택은 현재 version, 처음 연결하는 혜택은 null",
    )
    benefit_version_id: UUID | None = Field(default=None, description="화면에서 확인한 현재 안내 버전 ID")
    contact_id: UUID | None = Field(None, description="현장 행동은 해당 성공 연락 ID, 별도 상담은 생략")
    action: BenefitAction
    reason: BenefitNote | None = None
    receipt_status: Literal["CONFIRMED", "NOT_RECEIVING"] | None = None
    receipt_evidence: BenefitNote | None = None
    receipt_verified_at: AwareDatetime | None = Field(default=None, description="시간대를 포함한 수급 확인 일시")

    @field_validator("receipt_verified_at", mode="before")
    @classmethod
    def validate_verification_datetime(cls, value: object) -> object:
        if value is None or isinstance(value, datetime):
            return value
        if isinstance(value, str) and re.match(r"[0-9]{4}-[0-9]{2}-[0-9]{2}[Tt ]", value):
            return value
        raise ValueError("receipt_verified_at은 시간대를 포함한 ISO 8601 일시여야 합니다.")

    @field_validator("receipt_verified_at")
    @classmethod
    def normalize_verification_datetime(cls, value: datetime | None) -> datetime | None:
        try:
            return value.astimezone(timezone.utc) if value is not None else None
        except OverflowError as error:
            raise ValueError("receipt_verified_at이 처리 가능한 일시 범위를 벗어났습니다.") from error

    @model_validator(mode="after")
    def validate_action_fields(self) -> Self:
        receipt_fields = (self.receipt_status, self.receipt_evidence, self.receipt_verified_at)
        if self.action in ("RECEIPT_VERIFIED", "RECEIPT_CORRECTED"):
            if any(value is None for value in receipt_fields):
                raise ValueError("수급 확인에는 실제 수급 상태, 근거, 확인 일시가 필요합니다.")
        elif any(value is not None for value in receipt_fields):
            raise ValueError("수급 확인 행동에만 수급 상태, 근거, 확인 일시를 입력할 수 있습니다.")
        if self.action == "DEFERRED" and self.reason is None:
            raise ValueError("보류에는 사유가 필요합니다.")
        if self.action == "RECEIPT_CORRECTED":
            if self.expected_version is None or self.reason is None:
                raise ValueError("수급 정정에는 현재 버전과 정정 사유가 필요합니다.")
            if self.receipt_status != "NOT_RECEIVING":
                raise ValueError("수급 정정의 상태는 NOT_RECEIVING이어야 합니다.")
        return self


class BenefitSupportState(BaseModel):
    support_status: SupportStatus
    resume_status: SupportStatus | None
    receipt_status: ReceiptStatus
    receipt_evidence: str | None
    receipt_verified_at: AwareDatetime | None
    receipt_verified_by: UUID | None
    first_discovered_at: AwareDatetime | None
    first_discovered_by: UUID | None


class BenefitGuidance(BaseModel):
    benefit_version_id: UUID
    rule_version: str
    support_target: str
    criteria_text: str
    application_method: str
    application_start_rule: str | None
    required_documents: list[str] | None
    proxy_allowed: bool | None
    proxy_conditions: str | None
    unverified_conditions: list[str]
    source_url: str
    source_status: Literal["VERIFIED", "UNVERIFIED"] = Field(
        default="UNVERIFIED", description="공식 안내 원문의 검토 상태. 개인의 최종 자격은 별도로 결정됩니다.",
    )
    reference_date: date | None
    reviewed_at: AwareDatetime


class BenefitApplicationTiming(BaseModel):
    age_threshold_month: date = Field(description="연령 조건에 도달하는 달의 1일")
    earliest_application_on: date = Field(description="연령 기준에 따른 사전신청 안내 시작일")
    reaches_age_next_month: bool
    status: Literal["OPEN", "UPCOMING"]


class BenefitScreening(BaseModel):
    benefit_version_id: UUID
    rule_version: str
    status: Literal["CANDIDATE", "NOT_CANDIDATE", "INCOMPLETE"]
    reason: str
    missing_conditions: list[str]
    screened_at: AwareDatetime | None = Field(description="저장된 판정 일시. 조회용 미리보기에는 null")
    evaluated_on: date
    age: int | None = Field(description="평가일의 만 나이. 출생일 자료가 없으면 null")
    application_timing: BenefitApplicationTiming | None = None
    income_standard_year: int | None = None
    income_check_status: BenefitIncomeCheckStatus | None = None
    stale: bool = Field(description="현재 안내 규칙, 대상자의 입력 또는 나이와 맞지 않는 저장 판정")


class BenefitActionRecord(BaseModel):
    contact_id: UUID | None = None
    contact_link_status: Literal["LINKED", "STANDALONE", "UNKNOWN"] = "UNKNOWN"
    action_id: UUID
    benefit_version_id: UUID
    rule_version: str
    actor_id: UUID
    occurred_at: AwareDatetime
    action: BenefitAction
    reason: str | None
    before_state: BenefitSupportState
    after_state: BenefitSupportState


class ClientBenefitItem(BenefitSupportState):
    client_benefit_id: UUID
    benefit_id: UUID
    name: str
    type: BenefitType
    source_system: str
    is_active: bool
    version: int
    precheck_status: BenefitPrecheckStatus
    guidance: BenefitGuidance | None
    screening: BenefitScreening | None
    current_screening: BenefitScreening | None = Field(
        description="저장된 screening이 오래된 경우 함께 제공하는 현재 평가 미리보기",
    )
    action_history: list[BenefitActionRecord]


class BenefitCandidateAssistance(BaseModel):
    benefit_id: UUID
    name: str
    type: BenefitType
    source_system: str
    guidance: BenefitGuidance
    status: Literal["CANDIDATE", "NOT_CANDIDATE", "INCOMPLETE"]
    reason: str
    missing_conditions: list[str]
    evaluated_on: date
    age: int | None
    precheck_status: BenefitPrecheckStatus
    application_timing: BenefitApplicationTiming | None = None
    income_standard_year: int | None = None
    income_check_status: BenefitIncomeCheckStatus | None = None


class BenefitAdministrativeDong(BaseModel):
    code: str
    name: str


class BenefitJurisdiction(BaseModel):
    status: Literal["RESOLVED", "AMBIGUOUS", "UNKNOWN"]
    legal_dong_code: str | None = None
    administrative_dongs: list[BenefitAdministrativeDong] = Field(default_factory=list)
    source_url: str | None = None
    reference_date: date | None = None


class ClientBenefitListData(BaseModel):
    client_id: UUID
    data_mode: Literal["DEMO"] = "DEMO"
    items: list[ClientBenefitItem]
    available_guidance: list[BenefitCandidateAssistance]
    jurisdiction: BenefitJurisdiction


class ClientBenefitActionData(BenefitSupportState):
    benefit_id: UUID
    client_benefit_id: UUID
    benefit_version_id: UUID
    version: int
    action_record: BenefitActionRecord
    precheck_status: BenefitPrecheckStatus | None = None
    screening: BenefitScreening | None = Field(default=None, description="행동 저장 후 현재 후보 판정")


ClientBenefitListResponse = SuccessResponse[ClientBenefitListData]
ClientBenefitActionResponse = SuccessResponse[ClientBenefitActionData]
