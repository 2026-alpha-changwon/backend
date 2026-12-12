"""창원 공개 통계와 현재 업무 배정을 구분합니다."""

from datetime import date, datetime
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

RegionCode = Annotated[str, Field(pattern=r"^[0-9]{10}$")]
Level = Literal["CITY", "DISTRICT", "EUP_MYEON_DONG"]


class PublicSource(BaseModel):
    source: str
    source_url: str
    reference_date: date | None = None
    reference_month: str | None = None
    source_sha256: str | None = None
    hash_scope: str | None = None
    snapshot_sha256: str | None = None


class RegionQuery(BaseModel):
    model_config = ConfigDict(extra="forbid")
    level: Level | None = None
    parent_code: RegionCode | None = None
    legal_code: RegionCode | None = Field(None, description="법정구역 코드와 연결되는 모든 행정동")
    pilot_only: bool = False


class Region(BaseModel):
    code: str
    name: str
    level: Level
    parent_code: str | None
    pilot: bool
    region_id: UUID | None = Field(description="담당 범위 내 한 동으로 연결할 수 있는 R03과 R05 필터 ID")


class LegalMapping(BaseModel):
    district_code: str
    dong_code: str
    dong_name: str
    legal_code: str
    legal_name: str
    valid_from: date
    multiple_dongs: bool


class RegionList(BaseModel):
    code_system: str
    source: PublicSource
    mapping_source: PublicSource
    items: list[Region]
    mappings: list[LegalMapping]


class IndicatorQuery(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reference_month: str = Field("2026-11", pattern=r"^[0-9]{4}-(0[1-9]|1[0-2])$", description="주민등록 통계 기준월")


class Indicator(BaseModel):
    metric: str
    label: str
    value: int | float | None
    unit: str
    numerator: int | None = None
    denominator: int | None = None
    definition: str
    source: PublicSource | None = None
    missing_reason: str | None = None
    rank: int | None = Field(None, description="같은 단계 창원 지역 중 내림차순 공동 순위")
    ranked_regions: int | None = None


class AssignmentSummary(BaseModel):
    data_mode: Literal["DEMO"] = "DEMO"
    scope: Literal["CURRENT_ASSIGNMENT"] = "CURRENT_ASSIGNMENT"
    queried_at: datetime
    assigned_count: int
    high_risk_count: int
    unknown_risk_count: int
    ambiguous_count: int = Field(description="해당 코드와 연결되나 동이 불분명하여 동별 집계에서 제외한 인원")


class RegionIndicators(BaseModel):
    region: Region
    reference_month: str
    public_indicators: list[Indicator]
    assignment: AssignmentSummary
