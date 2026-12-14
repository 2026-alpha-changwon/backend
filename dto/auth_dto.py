"""로그인과 현재 계정 및 배정 현황 조회 계약입니다."""

from typing import Literal
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, SecretStr, field_validator

from dto.common_dto import SuccessResponse


class LoginRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    login_id: str = Field(min_length=1, max_length=128)
    password: SecretStr = Field(min_length=1, max_length=256)

    @field_validator("login_id", "password")
    @classmethod
    def check_text(cls, value):
        text = value.get_secret_value() if isinstance(value, SecretStr) else value
        if not text.strip() or "\x00" in text or any(0xD800 <= ord(c) <= 0xDFFF for c in text):
            raise ValueError("입력값을 확인해 주세요.")
        return value


class AllowedRegion(BaseModel):
    id: UUID
    name: str
    district_id: UUID
    district_name: str


class UserData(BaseModel):
    id: UUID
    name: str
    role: Literal["WORKER", "ADMIN"]
    organization_id: UUID
    organization_name: str
    can_process_referrals: bool
    allowed_region_ids: list[UUID]
    regions: list[AllowedRegion]
    expires_at: AwareDatetime


class AssignmentQuery(BaseModel):
    model_config = ConfigDict(extra="forbid")
    organization_id: UUID | None = None
    region_id: UUID | None = Field(None, description="허용된 동 또는 그 상위 구 ID")


class WorkerAssignment(BaseModel):
    worker_id: UUID
    worker_name: str
    region_id: UUID
    region_name: str
    assigned_count: int


class AssignmentData(BaseModel):
    organization_id: UUID
    organization_name: str
    regions: list[AllowedRegion]
    queried_at: AwareDatetime
    assigned_count: int = Field(description="조회 범위의 고유 배정 인원")
    items: list[WorkerAssignment]


UserResponse = SuccessResponse[UserData]
AssignmentResponse = SuccessResponse[AssignmentData]
