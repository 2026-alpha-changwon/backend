"""도로교통공단의 공표 자료를 R06 환경 입력 캐시로 가져옵니다."""

import argparse
import csv
import hashlib
import io
import json
import math
from datetime import datetime, timezone
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.request import urlopen

from config.settings import get_settings

SOURCE_URL = "https://opendata.koroad.or.kr/api/down/oldmandown.jsp"
CODE_TABLE_URL = "https://opendata.koroad.or.kr/api/down/accidenthazard_codelist_down.jsp"
REFERENCE_YEAR = 2025
RELEASE_CODE = "2026121"
RELEASE_RECORD_COUNT = 291
MAX_CSV_BYTES = 16 * 1024 * 1024


def build_hotspot_dataset(payload: bytes, fetched_at: datetime) -> dict:
    reader = csv.DictReader(io.StringIO(payload.decode("cp949"), newline=""), strict=True)
    required = {"사고다발지fid", "사고다발지id", "법정동코드", "지점명", "경도", "위도"}
    if not required.issubset(reader.fieldnames or []):
        raise ValueError("공식 CSV의 필수 열을 찾을 수 없습니다.")

    records = []
    for row in reader:
        if row["사고다발지id"] != RELEASE_CODE:
            continue
        if None in row or any(not row.get(key) for key in required):
            raise ValueError("공식 CSV에 필수값이 빠진 지점이 있습니다.")
        longitude = float(row["경도"])
        latitude = float(row["위도"])
        if not (math.isfinite(latitude) and -90 <= latitude <= 90 and -180 <= longitude <= 180):
            raise ValueError("공식 CSV의 지점 좌표를 확인할 수 없습니다.")
        records.append({
            "source_record_id": row["사고다발지fid"],
            "name": row["지점명"],
            "legal_dong_code": row["법정동코드"],
            "latitude": latitude,
            "longitude": longitude,
            "reference_year": REFERENCE_YEAR,
        })
    if len(records) != RELEASE_RECORD_COUNT or len({row["source_record_id"] for row in records}) != len(records):
        raise ValueError("공식 CSV의 대상 연도 지점 수 또는 식별자가 확인된 값과 다릅니다.")

    records.sort(key=lambda row: row["source_record_id"])
    digest = hashlib.sha256(json.dumps(records, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
    return {
        "schema_version": 1,
        "dataset_version": f"KOROAD-{REFERENCE_YEAR}-{digest}",
        "source_id": "KOROAD_OLDMAN_ACCIDENT_HOTSPOTS",
        "source_url": SOURCE_URL,
        "reference_date": f"{REFERENCE_YEAR}-12-31",
        "fetched_at": fetched_at.isoformat(),
        "fetch_status": "SUCCESS",
        "last_success_at": fetched_at.isoformat(),
        "error_code": None,
        "coverage": {
            "complete": True,
            "bbox": [127.5, 34.5, 129.5, 36.0],
            "scope": "창원과 인접 지역이 포함된 범위. 지점은 전국 자료를 보관합니다.",
            "reference_year": REFERENCE_YEAR,
            "release_code": RELEASE_CODE,
            "release_code_source_url": CODE_TABLE_URL,
            "source_sha256": hashlib.sha256(payload).hexdigest(),
            "record_count": len(records),
        },
        "records": records,
    }


def refresh_environment_cache(cache_dir: Path) -> int:
    with urlopen(SOURCE_URL, timeout=15) as response:
        payload = response.read(MAX_CSV_BYTES + 1)
    if len(payload) > MAX_CSV_BYTES:
        raise ValueError("공식 CSV가 예상 크기를 초과했습니다.")
    dataset = build_hotspot_dataset(payload, datetime.now(timezone.utc))
    cache_dir.mkdir(parents=True, exist_ok=True)
    destination = cache_dir / "elderly_pedestrian_accident_hotspots.json"
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=cache_dir, delete=False) as stream:
        temporary = Path(stream.name)
        try:
            json.dump(dataset, stream, ensure_ascii=False)
            stream.close()
            temporary.replace(destination)
        finally:
            temporary.unlink(missing_ok=True)
    return len(dataset["records"])


def main() -> None:
    parser = argparse.ArgumentParser(description="공식 보행노인 사고다발지역 CSV의 캐시를 갱신합니다.")
    parser.add_argument("--cache-dir", type=Path, default=get_settings().cache_dir)
    args = parser.parse_args()
    if args.cache_dir is None:
        parser.error("CACHE_DIR 또는 --cache-dir을 지정해 주세요.")
    try:
        count = refresh_environment_cache(args.cache_dir)
    except (OSError, ValueError, csv.Error) as error:
        parser.exit(1, f"환경 자료 갱신 실패. {error}\n")
    print(f"{REFERENCE_YEAR}년 공식 자료 {count}건을 저장했습니다.")


if __name__ == "__main__":
    main()
