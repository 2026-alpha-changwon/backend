"""공개 시설, 창원BIS 정류장과 길찾기 요청입니다."""

from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from dto.common_dto import PageData, PaginationQuery
from dto.region_dto import PublicSource, RegionCode


Search = Annotated[str, StringConstraints(strip_whitespace=True, max_length=100)]
PublicId = Annotated[str, StringConstraints(min_length=1, max_length=100)]
Mode = Literal["walk", "traffic", "car"]


class MapQuery(PaginationQuery):
    search: Search | None = None
    west: float | None = Field(None, ge=-180, le=180)
    south: float | None = Field(None, ge=-90, le=90)
    east: float | None = Field(None, ge=-180, le=180)
    north: float | None = Field(None, ge=-90, le=90)

    @model_validator(mode="after")
    def check_bounds(self) -> Self:
        values = (self.west, self.south, self.east, self.north)
        if any(v is not None for v in values) and (
            None in values or self.west > self.east or self.south > self.north
        ):
            raise ValueError("지도 범위의 동서남북 좌표를 모두 올바르게 입력해주세요.")
        return self


class FacilityQuery(MapQuery):
    region_code: RegionCode | None = Field(None, description="시, 구 또는 읍면동 행정기관코드")
    facility_type: Search | None = Field(None, description="경로당 등 자료의 시설 유형")
    mapped_only: bool = False


class StopQuery(MapQuery):
    facility_id: PublicId | None = Field(None, description="공개 시설에서 가까운 순서로 조회")


class NearbyQuery(BaseModel):
    model_config = ConfigDict(extra="forbid")
    limit: int = Field(5, ge=1, le=30, description="가까운 시설과 정류장 각각의 최대 개수")
    radius_m: int | None = Field(None, ge=1, le=50000)


class RouteQuery(BaseModel):
    model_config = ConfigDict(extra="forbid")
    origin_id: PublicId
    destination_id: PublicId
    mode: Mode


class Facility(BaseModel):
    facility_id: str
    name: str
    type: str
    district_code: str | None
    dong_code: str | None
    road_address: str
    latitude: float | None
    longitude: float | None
    coordinate_status: str
    coordinate_source: PublicSource | None
    shared_location: bool
    phone: str | None
    opening_hours: str | None
    opening_hours_source_url: str | None = None
    dong_source_url: str | None = None
    missing_reasons: dict[str, str]
    source: PublicSource
    distance_m: float | None = None


class Stop(BaseModel):
    stop_id: str
    mobile_code: str | None
    name: str
    latitude: float
    longitude: float
    distance_m: float | None = None


class FacilityList(PageData[Facility]):
    available_types: list[str]
    unmapped_count: int = Field(description="지역과 검색 조건에 맞는 전체 시설 중 좌표가 없는 개수")


class StopList(PageData[Stop]):
    source: PublicSource
    distance_method: Literal["STRAIGHT_LINE"] | None
    coverage: str


class NearbyResources(BaseModel):
    data_mode: Literal["DEMO"] = "DEMO"
    location_status: Literal["AVAILABLE", "UNAVAILABLE"]
    missing_reason: str | None = None
    distance_method: Literal["STRAIGHT_LINE"] = "STRAIGHT_LINE"
    facilities: list[Facility]
    stops: list[Stop]
    stop_source: PublicSource
    coverage: str


class RouteLink(BaseModel):
    origin_id: str
    destination_id: str
    mode: Mode
    url: str
    provider: Literal["KAKAO_MAP"] = "KAKAO_MAP"
