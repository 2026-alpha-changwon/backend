"""기관 연계 조회, 요청 및 처리의 요청과 응답입니다."""

from datetime import date
from typing import Annotated, Literal
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StringConstraints

from dto.client_dto import OrganizationInfo, ReferralStatus, WorkerInfo
from dto.common_dto import PageData, PaginationQuery, SuccessResponse

ReferralText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, pattern=r"^[^\x00]*$")]
RequestKey = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=128, pattern=r"^[^\x00]*$"),
]


class ReferralOrganizationQuery(BaseModel):
    model_config = ConfigDict(extra="forbid")

    contact_id: UUID
    service_type: ReferralText | None = None


class OrganizationService(BaseModel):
    service_type: str
    service_description: str


class ReferralOrganization(OrganizationInfo):
    phone: str | None
    services: list[OrganizationService]


class ReferralOrganizationData(BaseModel):
    contact_id: UUID
    region_id: UUID
    region_name: str
    district_name: str
    items: list[ReferralOrganization]


class ReferralListQuery(PaginationQuery):
    status: ReferralStatus | None = None


class ReferralCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    request_key: RequestKey
    contact_id: UUID
    target_organization_id: UUID
    service_type: ReferralText | None = None
    reason: ReferralText
    requested_action: ReferralText
    due_date: date | None = None


class ReferralStatusRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    request_key: RequestKey
    expected_version: int = Field(ge=1, le=2**63 - 1, strict=True)
    status: Literal["IN_PROGRESS", "COMPLETED", "REJECTED"]
    reason: ReferralText | None = None
    result: ReferralText | None = None


class ReferralData(BaseModel):
    referral_id: UUID
    version: int
    client_id: UUID
    client_name: str
    contact_id: UUID
    region_id: UUID
    region_name: str
    source_organization: OrganizationInfo
    target_organization: OrganizationInfo
    requested_by: WorkerInfo
    status: ReferralStatus
    reason: str
    requested_action: str
    due_date: date | None
    requested_at: AwareDatetime
    accepted_at: AwareDatetime | None
    completed_at: AwareDatetime | None
    rejected_at: AwareDatetime | None
    result: str | None
    demo: Literal[True] = True
    delivery_status: Literal["NOT_SENT"] = "NOT_SENT"


class ReferralEvent(BaseModel):
    event_id: UUID
    version: int
    actor: WorkerInfo
    occurred_at: AwareDatetime
    from_status: ReferralStatus | None
    to_status: ReferralStatus
    reason: str | None
    result: str | None


class ReferralDetailData(ReferralData):
    events: list[ReferralEvent]


ReferralOrganizationsResponse = SuccessResponse[ReferralOrganizationData]
ReferralListResponse = SuccessResponse[PageData[ReferralData]]
ReferralDetailResponse = SuccessResponse[ReferralDetailData]
