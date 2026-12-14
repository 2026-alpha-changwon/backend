"""기상청 날씨누리의 특보를 창원시의 검증된 지역 ID에 연결해 저장합니다."""

import argparse
import hashlib
import json
import os
import re
import tempfile
from datetime import datetime, timedelta
from html.parser import HTMLParser
from pathlib import Path
from urllib.request import Request, urlopen
from uuid import UUID
from zoneinfo import ZoneInfo

from config.settings import get_settings


WARNING_URL = "https://www.weather.go.kr/w/wnuri-fct/weather/warning.do"
AREA_GUIDE_URL = "https://www.weather.go.kr/w/forecast/guide/wrn-area.do?stn=159"
_SEOUL = ZoneInfo("Asia/Seoul")
_HEADERS = ("특보", "수준", "해당지역", "발표시각", "발효시각", "해제예고")
_TYPE = {"폭염": "HEAT", "한파": "COLD"}
_LEVEL = {"주의보": "ADVISORY", "경보": "WARNING"}
_OTHER_TYPES = {"강풍", "풍랑", "호우", "대설", "건조", "태풍", "황사", "폭풍해일", "지진해일"}
_CHANGWON = {"창원", "창원시"}
_GYEONGNAM = {"경상남도", "경남"}
_OTHER_REGIONS = {
    "서울", "서울특별시", "인천", "인천광역시", "경기도", "강원도", "강원특별자치도",
    "충청북도", "충청남도", "대전", "대전광역시", "세종", "세종특별자치시",
    "경상북도", "대구", "대구광역시", "부산", "부산광역시", "울산", "울산광역시",
    "전라북도", "전북자치도", "전북특별자치도", "전라남도", "광주", "광주광역시",
    "전남광주통합특별시", "제주도", "제주특별자치도", "울릉도.독도", "서해5도",
}
_OTHER_GYEONGNAM_CITIES = re.compile(
    r"(?:양산|김해|밀양|의령|함안|창녕|진주|통영|사천|거제|고성|남해|하동|산청|함양|거창|합천)"
    r"(?:시|군)?(?:동남부|서남부|서북부|북부|남부|중부|동부|서부|평지|산지)?"
)
CHANGWON_AREA_CODE = "KMA_CHANGWON"
_MAX_BYTES = 2_000_000


class _WarningTableParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.tables = []
        self._depth = 0
        self._table = []
        self._row = None
        self._cell = None
        self._attributes = {}

    def handle_starttag(self, tag, attrs):
        if tag == "table":
            self._depth += 1
        if self._depth != 1:
            return
        if tag == "tr":
            self._row = []
        elif tag in ("th", "td") and self._row is not None:
            self._cell = []
            self._attributes = dict(attrs)

    def handle_data(self, data):
        if self._depth == 1 and self._cell is not None:
            self._cell.append(data)

    def handle_endtag(self, tag):
        if self._depth == 1:
            if tag in ("th", "td") and self._cell is not None and self._row is not None:
                text = " ".join("".join(self._cell).split())
                self._row.append((
                    text, self._attributes.get("rowspan", "1"), self._attributes.get("colspan", "1"),
                ))
                self._cell = None
            elif tag == "tr" and self._row is not None:
                self._table.append(self._row)
                self._row = None
            elif tag == "table":
                self.tables.append(self._table)
                self._table = []
        if tag == "table" and self._depth:
            self._depth -= 1


def _table_rows(html: str) -> list[list[str]]:
    parser = _WarningTableParser()
    parser.feed(html)
    parser.close()
    tables = [table for table in parser.tables if table and tuple(cell[0] for cell in table[0]) == _HEADERS]
    if len(tables) != 1 or len(tables[0]) < 2:
        raise ValueError("기상특보 표와 본문 범위를 확인할 수 없습니다.")
    body = tables[0][1:]
    rows = []
    remaining = {}
    for raw_row in body:
        row = {index: text for index, (text, duration) in remaining.items()}
        remaining = {
            index: (text, duration - 1) for index, (text, duration) in remaining.items() if duration > 1
        }
        column = 0
        for text, rowspan, colspan in raw_row:
            while column in row:
                column += 1
            duration = int(rowspan)
            if colspan != "1" or not 1 <= duration <= len(body) or column >= len(_HEADERS):
                raise ValueError("기상특보 표의 행 구성을 확인할 수 없습니다.")
            row[column] = text
            if duration > 1:
                remaining[column] = (text, duration - 1)
            column += 1
        if len(row) != len(_HEADERS):
            raise ValueError("기상특보 표의 필수 항목이 빠졌습니다.")
        rows.append([row[index] for index in range(len(_HEADERS))])
    if remaining:
        raise ValueError("기상특보 표의 일부 행이 빠졌습니다.")
    return rows


def _region_groups(text: str) -> list[str]:
    groups = []
    letter_start = 0
    depth = 0
    for index, char in enumerate(text):
        if char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
        elif char == "," and depth == 0:
            groups.append(text[letter_start:index])
            letter_start = index + 1
        if depth < 0:
            raise ValueError("특보 지역의 범위를 확인할 수 없습니다.")
    if depth != 0:
        raise ValueError("특보 지역의 범위를 확인할 수 없습니다.")
    return groups + [text[letter_start:]]


def _covers_changwon(text: str) -> bool:
    covers = False
    for group in _region_groups("".join(text.split())):
        match = re.fullmatch(r"([^(),]+)(?:\((.+)\))?", group)
        if match is None:
            raise ValueError("특보 지역의 범위를 확인할 수 없습니다.")
        name, listed_places = match.groups()
        if name in _CHANGWON or name == "전국":
            if listed_places is not None:
                raise ValueError("특보가 적용되는 창원 지역의 정확한 범위를 확인할 수 없습니다.")
            covers = True
        elif name in _GYEONGNAM:
            if listed_places is None:
                covers = True
                continue
            for place in _region_groups(listed_places):
                if place in _CHANGWON:
                    covers = True
                elif not _OTHER_GYEONGNAM_CITIES.fullmatch(place):
                    raise ValueError("특보가 적용되는 경남 지역을 현재 자료에서 확인할 수 없습니다.")
        elif name not in _OTHER_REGIONS or "창원" in group:
            raise ValueError("특보가 적용되는 지역을 현재 자료에서 확인할 수 없습니다.")
    return covers


def parse_warnings(html: str, fetched_at: datetime) -> list[dict]:
    records = {}
    for kind, level, region, issued, effective, _release_forecast in _table_rows(html):
        if kind in _OTHER_TYPES:
            continue
        if kind not in _TYPE:
            raise ValueError("기상특보 종류를 확인할 수 없습니다.")
        if level == "예비":
            continue
        if not _covers_changwon(region):
            continue
        if level not in _LEVEL:
            raise ValueError("창원 지역의 특보 수준을 위험점수 모델에 연결할 수 없습니다.")
        issued_at = datetime.strptime(issued, "%Y-%m-%d %H:%M").replace(tzinfo=_SEOUL)
        effective_at = datetime.strptime(effective, "%Y-%m-%d %H:%M").replace(tzinfo=_SEOUL)
        if issued_at > fetched_at or effective_at < issued_at:
            raise ValueError("기상특보의 발표시각 또는 발효시각을 확인할 수 없습니다.")
        alert_id = hashlib.sha256(f"{kind}:{level}:{issued_at}:{effective_at}".encode()).hexdigest()
        records[alert_id] = {
            "alert_id": alert_id, "type": _TYPE[kind], "level": _LEVEL[level], "area_code": CHANGWON_AREA_CODE,
            "source_region": region, "issued_at": issued_at.isoformat(), "effective_at": effective_at.isoformat(),
            "ended_at": None, "source_url": WARNING_URL, "is_synthetic": False,
        }
    return list(records.values())


def refresh_weather(cache_dir: Path, changwon_region_ids: list[UUID], validity: timedelta) -> int:
    if not changwon_region_ids or validity <= timedelta():
        raise ValueError("검증된 창원 행정동과 양수의 캐시 유효시간이 필요합니다.")
    try:
        source, html, fetched_at = _fetch_warnings(validity)
        alerts = parse_warnings(html, fetched_at)
    except (OSError, ValueError, LookupError, OverflowError):
        _mark_weather_failed(cache_dir / "weather_alerts.json")
        raise
    fetched = fetched_at.isoformat()
    # 원문은 매 요청마다 달라질 수 있어 검증된 창원 특보 내용으로 버전을 매깁니다.
    alerts.sort(key=lambda row: row["alert_id"])
    payload = json.dumps(alerts, sort_keys=True, separators=(",", ":")).encode()
    version = "KMA-CHANGWON-1-" + hashlib.sha256(payload).hexdigest()
    region_ids = sorted({str(region_id) for region_id in changwon_region_ids})
    reference_date = fetched_at.date().isoformat()
    base = {
        "schema_version": 1, "fetch_status": "SUCCESS", "fetched_at": fetched,
        "last_success_at": fetched, "reference_date": reference_date, "error_code": None,
    }
    area_data = {
        **base, "dataset_version": hashlib.sha256(",".join(region_ids).encode()).hexdigest(),
        "source_id": "KMA_WARNING_AREA_CHANGWON", "source_url": AREA_GUIDE_URL,
        "coverage": {"complete": True, "region_ids": region_ids},
        "records": [
            {"area_code": CHANGWON_AREA_CODE, "name": "창원", "region_id": region_id, "valid_from": reference_date,
             "valid_to": None, "mapping_source": AREA_GUIDE_URL}
            for region_id in region_ids
        ],
    }
    alert_data = {
        **base, "dataset_version": version, "source_sha256": hashlib.sha256(source).hexdigest(),
        "source_id": "KMA_CURRENT_WARNINGS", "source_url": WARNING_URL,
        "coverage": {
            "complete": True, "area_codes": [CHANGWON_AREA_CODE], "alert_types": sorted(_TYPE.values()),
            "valid_from": fetched, "valid_to": (fetched_at + validity).isoformat(),
        },
        "records": alerts,
    }
    cache_dir.mkdir(parents=True, exist_ok=True)
    _replace_json(cache_dir / "weather_areas.json", area_data)
    _replace_json(cache_dir / "weather_alerts.json", alert_data)
    return len(alerts)


def _fetch_warnings(validity: timedelta) -> tuple[bytes, str, datetime]:
    request = Request(WARNING_URL, headers={"User-Agent": "meonjeogayo-changwon weather", "Cache-Control": "no-cache"})
    with urlopen(request, timeout=8) as response:
        if response.geturl() != WARNING_URL or response.headers.get_content_type() != "text/html":
            raise ValueError("기상청 특보 원문 응답을 확인할 수 없습니다.")
        source = response.read(_MAX_BYTES + 1)
        age = timedelta(seconds=int(response.headers.get("Age", "0")))
        if len(source) > _MAX_BYTES or not timedelta() <= age < validity:
            raise ValueError("기상청 특보 원문 크기 또는 갱신 시각을 확인해 주세요.")
        fetched_at = datetime.now(_SEOUL) - age
        return source, source.decode(response.headers.get_content_charset() or "utf-8"), fetched_at


def _mark_weather_failed(path: Path) -> None:
    try:
        dataset = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        dataset = {}
    if not isinstance(dataset, dict):
        dataset = {}
    dataset.update(fetch_status="FAILED", error_code="KMA_REFRESH_FAILED",
                   refresh_checked_at=datetime.now(_SEOUL).isoformat())
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        _replace_json(path, dataset)
    except OSError:
        return


def _replace_json(path: Path, dataset: dict) -> None:
    temp = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as stream:
            temp = Path(stream.name)
            json.dump(dataset, stream, ensure_ascii=False, allow_nan=False)
        temp.chmod(0o644)
        os.replace(temp, path)
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cache-dir", type=Path, default=get_settings().cache_dir)
    parser.add_argument("--changwon-region-id", type=UUID, required=True, action="append", help="검증된 창원시 행정동의 DB ID")
    parser.add_argument("--valid-minutes", type=int, required=True, help="운영자가 지정하는 특보 캐시 유효시간")
    args = parser.parse_args()
    if args.cache_dir is None:
        parser.error("CACHE_DIR 또는 --cache-dir을 지정해 주세요.")
    try:
        count = refresh_weather(args.cache_dir, args.changwon_region_id, timedelta(minutes=args.valid_minutes))
    except (OSError, ValueError, LookupError, OverflowError) as error:
        parser.exit(1, f"기상특보 캐시를 갱신하지 못했습니다. {error}\n")
    print(f"창원시 기상특보 {count}건을 저장했습니다.")


if __name__ == "__main__":
    main()
