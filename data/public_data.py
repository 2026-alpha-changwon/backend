"""R10 고정 자료입니다. 원본 파일과 별도로 배포하는 추출본의 SHA-256을 검증합니다."""

import hashlib
import json
from functools import cache
from pathlib import Path

from util.errors import ApiError


_FOLDER = Path(__file__).with_name("public")
_DIGESTS = {
    "public_centers": "83e642589c153c13718bf74720edb665750e11ed2cae9ce76e18c53d0f5d97d9",
    "seongsan_indicators": "fb441e4e858bcf070567d20e593a1726efda1e0f84c5ffc384cd40f4bd68999b",
    "population": "aa03816b6ce2f40c71883ef67bd230c7773e6593b8e5ed3d55d29cf74415ea1a",
    "households": "70eaaef177e181defc7713b16b6181baec41db6db3cc38f07b440592f477593a",
    "codes": "bf9cd3922c550e5c532bcb4501763f2f6900791905440a8f40db328e95b1745d",
    "centers": "3be27afd74d7bf3bcd3491f7ce08f2513a7d779e1bf06f96e2a72397410dba9a",
    "stops": "c971ed6b6aeaf78eab48c5381908b4608bdb4f01098d7e0c994069087a0ef911",
}


@cache
def snapshot(name: str) -> dict:
    digest = _DIGESTS[name]
    try:
        raw = (_FOLDER / f"{name}.json").read_bytes()
        if hashlib.sha256(raw).hexdigest() != digest:
            raise ValueError(name)
        return json.loads(raw)
    except (OSError, ValueError) as error:
        raise ApiError("PUBLIC_DATA_UNAVAILABLE", "공개자료를 확인할 수 없습니다.", status_code=503) from error


def source(name: str) -> dict:
    doc = snapshot(name)
    return {
        "source": doc["source"], "source_url": doc["source_url"],
        "reference_date": doc.get("reference_date"), "reference_month": doc.get("reference_month"),
        "source_sha256": doc.get("source_sha256") or doc["archive_sha256"],
        "snapshot_sha256": _DIGESTS[name],
    }


def coordinate_source() -> dict:
    # 전국 표준자료에서 창원시가 제공한 원본 조회 결과의 해시입니다.
    return {
        **snapshot("centers")["coordinate_source"],
        "source_sha256": "3576d9d6b76391b9d638963c5172871551be64a1c29f4fef108488b7f2c555a1",
        "snapshot_sha256": _DIGESTS["centers"],
    }


@cache
def regions() -> dict[str, dict]:
    return {row["code"]: row for row in snapshot("population")["regions"]}


def get_region(code: str) -> dict:
    if code not in regions():
        raise ApiError("REGION_NOT_FOUND", "행정기관코드를 찾을 수 없습니다.", status_code=404)
    return regions()[code]


def in_region(row: dict, code: str) -> bool:
    return code in ("4812000000", row["district_code"], row["dong_code"])


def supplemental_source(name: str, row: dict) -> dict:
    url = row["source_url"].split("#")[0]
    meta = next(item for item in snapshot(name)["sources"] if item["source_url"] == url)
    return {
        "source": row["source"], "source_url": row["source_url"], "reference_date": row["reference_date"],
        "source_sha256": meta["sha256"], "hash_scope": meta["hash_scope"], "snapshot_sha256": _DIGESTS[name],
    }
