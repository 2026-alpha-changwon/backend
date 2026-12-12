"""기존 API 컨테이너에서 주간 확인율 기준 명단을 생성합니다."""

import logging
from contextlib import contextmanager

from config.database import get_snapshot_write_connection
from service.weekly_baseline_service import capture_weekly_baselines


def main() -> int:
    logging.basicConfig(level=logging.INFO)
    logger = logging.getLogger(__name__)
    with contextmanager(get_snapshot_write_connection)() as connection:
        result = capture_weekly_baselines(connection)
    logger.info(
        "weekly_baseline status=%s week=%s created=%s uncertain=%s",
        result.status, result.week_start, result.created_count, result.uncertain_count,
    )
    return int(result.status != "CAPTURED" or result.uncertain_count > 0)


if __name__ == "__main__":
    raise SystemExit(main())
