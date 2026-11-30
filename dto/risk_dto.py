"""R06 위험점수와 계산 근거의 응답 형식입니다."""

from typing import Literal
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, Field, JsonValue

from dto.common_dto import SuccessResponse

CalculationStatus = Literal["PENDING", "RUNNING", "COMPLETE", "INCOMPLETE", "FAILED"]
RiskCompleteness = Literal["COMPLETE", "INCOMPLETE"]
RiskFactorCode = Literal["INCOME", "AGE_HOUSEHOLD", "HEALTH_FALL", "ENVIRONMENT", "WEATHER", "CONTACT_GAP"]


class RiskFactorData(BaseModel):
    factor_code: RiskFactorCode
    input_status: Literal["KNOWN", "MISSING", "UNCONFIRMED", "UNAVAILABLE"]
    raw_input: dict[str, JsonValue]
    normalized_value: float | None
    weight: float
    contribution: float | None
    evidence_text: str
    source_label: str
    source_url: str | None
    reference_at: AwareDatetime | None
    missing_reason: str | None


class RiskSnapshotData(BaseModel):
    snapshot_id: UUID
    run_id: UUID
    risk_model_id: UUID
    model_version: str
    input_version: int = Field(ge=1)
    as_of_at: AwareDatetime
    calculated_at: AwareDatetime
    completeness: RiskCompleteness
    score: float | None
    grade: str | None
    stale: bool
    factors: list[RiskFactorData]
    missing_factors: list[RiskFactorCode]


class RiskDetailData(BaseModel):
    client_id: UUID
    input_version: int = Field(ge=1)
    calculation_status: CalculationStatus
    calculation_error_code: str | None
    current_model_version: str | None
    snapshot: RiskSnapshotData | None


RiskDetailResponse = SuccessResponse[RiskDetailData]
