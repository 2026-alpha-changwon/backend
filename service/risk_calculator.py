"""DB 모델 설정과 출처가 확인된 입력으로 R06 점수를 계산합니다."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation, localcontext
from math import isfinite
from typing import Any, Literal
from zoneinfo import ZoneInfo


InputStatus = Literal["KNOWN", "MISSING", "UNCONFIRMED", "UNAVAILABLE"]
_STATUS_PRIORITY = ("UNAVAILABLE", "UNCONFIRMED", "MISSING", "KNOWN")
_SEOUL = ZoneInfo("Asia/Seoul")
_ZERO = Decimal(0)
_MAX_SCORE = Decimal(100)


class RiskConfigurationError(ValueError):
    """게시 모델의 설정을 계산기에 적용할 수 없습니다."""


@dataclass(frozen=True)
class RiskInput:
    value: object
    status: InputStatus
    source_label: str
    source_url: str | None = None
    reference_at: datetime | None = None
    missing_reason: str | None = None
    evidence_text: str | None = None


@dataclass(frozen=True)
class RiskFactorCalculation:
    factor_code: str
    input_status: InputStatus
    raw_input: dict[str, Any]
    normalized_value: Decimal | None
    weight: Decimal
    contribution: Decimal | None
    evidence_text: str
    source_label: str
    source_url: str | None
    reference_at: datetime | None
    missing_reason: str | None


@dataclass(frozen=True)
class RiskCalculation:
    completeness: Literal["COMPLETE", "INCOMPLETE"]
    score: Decimal | None
    grade: str | None
    factors: tuple[RiskFactorCalculation, ...]


class _InvalidInput(ValueError):
    def __init__(self, name: str, reason: str):
        super().__init__(reason)
        self.name = name


class _FactorInputs:
    def __init__(self, inputs: Mapping[str, RiskInput]):
        self._inputs = inputs
        self.used: dict[str, RiskInput] = {}

    def read(self, *names: str) -> list[Any] | None:
        items = []
        for name in names:
            item = self._inputs.get(name)
            if item is None:
                item = RiskInput(None, "MISSING", "입력 자료", missing_reason="자료가 없습니다.")
            if item.status not in _STATUS_PRIORITY:
                item = replace(item, status="UNAVAILABLE", missing_reason="지원하지 않는 자료 상태입니다.")
            self.used[name] = item
            items.append(item)
        if any(item.status != "KNOWN" for item in items):
            return None
        return [item.value for item in items]


def _decimal(value: object) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, (Decimal, int, float, str)):
        raise ValueError("숫자가 필요합니다.")
    try:
        parsed = Decimal(str(value))
    except InvalidOperation as error:
        raise ValueError("숫자 형식을 확인해 주세요.") from error
    if not parsed.is_finite():
        raise ValueError("유한한 숫자가 필요합니다.")
    return parsed


def _number(
    value: object, label: str, lower: Decimal = _ZERO, upper: Decimal | None = None,
) -> Decimal:
    try:
        number = _decimal(value)
    except ValueError as error:
        raise RiskConfigurationError(f"{label} 설정의 숫자 형식을 확인해 주세요.") from error
    if number < lower or (upper is not None and number > upper):
        raise RiskConfigurationError(f"{label} 설정의 값 범위를 확인해 주세요.")
    return number


def _score(value: object, label: str) -> Decimal:
    return _number(value, label, upper=_MAX_SCORE)


def _mapping(value: object, label: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise RiskConfigurationError(f"{label} 설정은 객체여야 합니다.")
    return value


def _rows(value: object, label: str) -> Sequence[Mapping[str, Any]]:
    if not isinstance(value, (list, tuple)) or not value:
        raise RiskConfigurationError(f"{label} 설정은 비어 있지 않은 배열이어야 합니다.")
    return tuple(_mapping(row, label) for row in value)


def _score_map(params: Mapping[str, Any], key: str, codes: tuple[str, ...]) -> dict[str, Decimal]:
    values = _mapping(params.get(key), key)
    if set(values) != set(codes):
        raise RiskConfigurationError(f"{key} 설정의 분류 코드를 확인해 주세요.")
    return {code: _score(values[code], f"{key}.{code}") for code in codes}


def _bands(params: Mapping[str, Any], key: str, bound: str) -> list[tuple[Decimal, Decimal]]:
    rows = _rows(params.get(key), key)
    result = [(_number(row.get(bound), f"{key}.{bound}"), _score(row.get("score"), key)) for row in rows]
    if any(first[0] >= second[0] for first, second in zip(result, result[1:])):
        raise RiskConfigurationError(f"{key}의 경계값은 오름차순이어야 합니다.")
    if bound == "min" and (
        result[0][0] != _ZERO or any(value != value.to_integral_value() for value, _ in result)
    ):
        raise RiskConfigurationError(f"{key}의 경계값은 0부터 시작하는 정수여야 합니다.")
    return result


def _category(scores: Mapping[str, Decimal], value: object, name: str) -> Decimal:
    if not isinstance(value, str) or value not in scores:
        raise _InvalidInput(name, "확인된 분류 코드를 사용할 수 없습니다.")
    return scores[value]


def _boolean(scores: Mapping[str, Decimal], value: object, name: str) -> Decimal:
    if not isinstance(value, bool):
        raise _InvalidInput(name, "확인된 참 또는 거짓 값이 필요합니다.")
    return scores["true" if value else "false"]


def _min_band(bands: list[tuple[Decimal, Decimal]], value: int) -> Decimal:
    return next(score for lower, score in reversed(bands) if lower <= value)


def _income(inputs: _FactorInputs, params: Mapping[str, Any], as_of_at: datetime) -> Decimal | None:
    scores = _score_map(params, "scores", ("GENERAL", "LOW_INCOME"))
    values = inputs.read("income_band")
    return None if values is None else _category(scores, values[0], "income_band")


def _age_household(inputs: _FactorInputs, params: Mapping[str, Any], as_of_at: datetime) -> Decimal | None:
    age_bands = _bands(params, "age_bands", "min")
    household_scores = _score_map(params, "household_scores", ("WITH_FAMILY", "ELDERLY_COUPLE", "SINGLE"))
    values = inputs.read("birth_date", "household_type")
    if values is None:
        return None
    birth_date, household_type = values
    local_date = as_of_at.astimezone(_SEOUL).date()
    if type(birth_date) is not date or birth_date > local_date:
        raise _InvalidInput("birth_date", "계산 기준일 이전의 유효한 생년월일이 필요합니다.")
    age = local_date.year - birth_date.year - ((local_date.month, local_date.day) < (birth_date.month, birth_date.day))
    return min(_MAX_SCORE, _min_band(age_bands, age) + _category(household_scores, household_type, "household_type"))


def _health_fall(inputs: _FactorInputs, params: Mapping[str, Any], as_of_at: datetime) -> Decimal | None:
    fall_scores = _score_map(params, "fall_scores", ("false", "true"))
    mobility_scores = _score_map(params, "mobility_scores", ("INDEPENDENT", "WALKING_AID", "NEEDS_ASSISTANCE"))
    flag_scores = _score_map(params, "health_flag_scores", ("empty", "present"))
    values = inputs.read("fall_history", "mobility", "health_flags")
    if values is None:
        return None
    fall_history, mobility, health_flags = values
    if not isinstance(health_flags, (list, tuple)) or any(not isinstance(flag, str) or not flag for flag in health_flags):
        raise _InvalidInput("health_flags", "확인된 건강 항목 배열이 필요합니다.")
    fall = _boolean(fall_scores, fall_history, "fall_history")
    mobility_score = _category(mobility_scores, mobility, "mobility")
    return min(_MAX_SCORE, fall + mobility_score + flag_scores["present" if health_flags else "empty"])


def _environment(inputs: _FactorInputs, params: Mapping[str, Any], as_of_at: datetime) -> Decimal | None:
    distance_bands = _bands(params, "bands", "max_m")
    otherwise = _score(params.get("otherwise_score"), "otherwise_score")
    values = inputs.read("nearest_distance_m")
    if values is None:
        return None
    if values[0] is None:
        return otherwise
    try:
        distance = _decimal(values[0])
    except ValueError as error:
        raise _InvalidInput("nearest_distance_m", "공표 지점까지의 유효한 거리가 필요합니다.") from error
    if distance < _ZERO:
        raise _InvalidInput("nearest_distance_m", "거리는 0 이상이어야 합니다.")
    return next((score for upper, score in distance_bands if distance <= upper), otherwise)


def _weather(inputs: _FactorInputs, params: Mapping[str, Any], as_of_at: datetime) -> Decimal | None:
    severity_scores = _score_map(params, "severity_scores", ("ADVISORY", "WARNING"))
    vulnerability_scores = _score_map(params, "vulnerability_scores", ("false", "true"))
    none_score = _score(params.get("none_score"), "none_score")
    alert_values = inputs.read("weather_alerts")
    if alert_values is None:
        return None
    alerts = alert_values[0]
    if not isinstance(alerts, (list, tuple)):
        raise _InvalidInput("weather_alerts", "확인된 특보 배열이 필요합니다.")
    if not alerts:
        return none_score
    fields_by_kind = {"HEAT": "cooling_vulnerable", "COLD": "heating_vulnerable"}
    active_alerts = []
    for alert in alerts:
        kind = alert.get("kind") if isinstance(alert, Mapping) else None
        if not isinstance(kind, str) or kind not in fields_by_kind:
            raise _InvalidInput("weather_alerts", "폭염 또는 한파 특보 유형을 확인해 주세요.")
        active_alerts.append((fields_by_kind[kind], _category(severity_scores, alert.get("severity"), "weather_alerts")))
    fields = tuple(dict.fromkeys(name for name, _ in active_alerts))
    vulnerabilities = inputs.read(*fields)
    if vulnerabilities is None:
        return None
    bonuses = {
        name: _boolean(vulnerability_scores, value, name)
        for name, value in zip(fields, vulnerabilities)
    }
    return min(_MAX_SCORE, max(base + bonuses[name] for name, base in active_alerts))


def _contact_gap(inputs: _FactorInputs, params: Mapping[str, Any], as_of_at: datetime) -> Decimal | None:
    elapsed_bands = _bands(params, "bands", "min")
    no_success = _score(params.get("no_success_score"), "no_success_score")
    values = inputs.read("last_success_at")
    if values is None:
        return None
    last_success_at = values[0]
    if last_success_at is None:
        return no_success
    if not isinstance(last_success_at, datetime) or last_success_at.utcoffset() is None:
        raise _InvalidInput("last_success_at", "시간대가 있는 성공 확인 시각이 필요합니다.")
    elapsed = as_of_at.astimezone(timezone.utc) - last_success_at.astimezone(timezone.utc)
    if elapsed.days < 0:
        raise _InvalidInput("last_success_at", "성공 확인 시각은 계산 기준시각 이하여야 합니다.")
    return _min_band(elapsed_bands, elapsed.days)


_METHODS = {
    "INCOME": ("CATEGORY_MAP", _income),
    "AGE_HOUSEHOLD": ("AGE_PLUS_HOUSEHOLD", _age_household),
    "HEALTH_FALL": ("HEALTH_FALL_SUM", _health_fall),
    "ENVIRONMENT": ("DISTANCE_BANDS", _environment),
    "WEATHER": ("MAX_ALERT_PLUS_VULNERABILITY", _weather),
    "CONTACT_GAP": ("ELAPSED_DAY_BANDS", _contact_gap),
}


def _json_value(value: Any) -> Any:
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    if isinstance(value, Decimal) or (isinstance(value, float) and not isfinite(value)):
        return str(value)
    if isinstance(value, (list, tuple)):
        return [_json_value(item) for item in value]
    if isinstance(value, Mapping):
        return {str(key): _json_value(item) for key, item in value.items()}
    return value


def _factor_result(
    code: str, weight: Decimal, rule: object, inputs: Mapping[str, RiskInput], as_of_at: datetime,
) -> RiskFactorCalculation:
    method, calculate = _METHODS[code]
    config = _mapping(rule, code)
    if config.get("method") != method or config.get("missing_policy") != "INCOMPLETE":
        raise RiskConfigurationError(f"{code}의 정규화 방식 또는 누락 정책을 확인해 주세요.")
    selected = _FactorInputs(inputs)
    try:
        normalized = calculate(selected, _mapping(config.get("parameters"), code), as_of_at)
    except _InvalidInput as error:
        selected.used[error.name] = replace(
            selected.used[error.name], status="UNAVAILABLE", missing_reason=str(error),
        )
        normalized = None
    source = next(iter(selected.used.values()))
    status = min((item.status for item in selected.used.values()), key=_STATUS_PRIORITY.index)
    missing = [
        f"{name}: {item.missing_reason or '자료 확인이 필요합니다.'}"
        for name, item in selected.used.items()
        if item.status != "KNOWN"
    ]
    evidence = [item.evidence_text for item in selected.used.values() if item.evidence_text]
    if normalized is not None:
        evidence.append(f"확인된 입력으로 {normalized:f}점을 계산했습니다.")
    evidence.extend(missing)
    return RiskFactorCalculation(
        factor_code=code,
        input_status=status,
        raw_input={
            "schema_version": 1,
            "values": {name: _json_value(item.value) for name, item in selected.used.items()},
            "statuses": {name: item.status for name, item in selected.used.items()},
        },
        normalized_value=normalized,
        weight=weight,
        contribution=normalized * weight if normalized is not None else None,
        evidence_text=" ".join(dict.fromkeys(evidence)),
        source_label=", ".join(dict.fromkeys(item.source_label for item in selected.used.values())),
        source_url=source.source_url,
        reference_at=source.reference_at,
        missing_reason=" ".join(missing) if missing else None,
    )


def _grade_bands(grade_boundaries: Sequence[Mapping[str, object]]) -> list[tuple[Decimal, Decimal, bool, bool, str]]:
    bands = []
    codes = set()
    for row in _rows(grade_boundaries, "grade_boundaries"):
        lower = _score(row.get("lower"), "grade lower")
        upper = _score(row.get("upper"), "grade upper")
        include_lower, include_upper, code = row.get("include_lower"), row.get("include_upper"), row.get("code")
        if (
            not isinstance(code, str) or not code.strip() or code in codes
            or not isinstance(include_lower, bool) or not isinstance(include_upper, bool)
            or lower > upper or (lower == upper and not (include_lower and include_upper))
        ):
            raise RiskConfigurationError("등급 코드와 경계 포함 설정을 확인해 주세요.")
        codes.add(code)
        bands.append((lower, upper, include_lower, include_upper, code))
    bands.sort(key=lambda band: (band[0], band[1]))
    if bands[0][0] != _ZERO or not bands[0][2] or bands[-1][1] != _MAX_SCORE or not bands[-1][3]:
        raise RiskConfigurationError("등급 경계는 0점과 100점을 포함해야 합니다.")
    if any(before[1] != after[0] or before[3] == after[2] for before, after in zip(bands, bands[1:])):
        raise RiskConfigurationError("등급 경계에 겹치거나 빠진 점수가 있습니다.")
    return bands


def calculate_risk(
    as_of_at: datetime,
    inputs: Mapping[str, RiskInput],
    weights: Mapping[str, Decimal],
    normalization_rules: Mapping[str, object],
    grade_boundaries: Sequence[Mapping[str, object]],
) -> RiskCalculation:
    """버전별 규칙으로 입력을 환산하고 가중합을 반올림하기 전에 등급을 판정합니다."""
    if as_of_at.utcoffset() is None:
        raise ValueError("계산 기준시각에는 시간대가 필요합니다.")
    if set(weights) != set(_METHODS) or set(normalization_rules) != set(_METHODS):
        raise RiskConfigurationError("여섯 항목의 가중치와 정규화 규칙이 필요합니다.")
    with localcontext() as context:
        context.prec = 64
        factor_weights = {code: _number(weight, code, upper=Decimal(1)) for code, weight in weights.items()}
        if sum(factor_weights.values(), _ZERO) != Decimal(1):
            raise RiskConfigurationError("항목 가중치의 합계는 1이어야 합니다.")
        grades = _grade_bands(grade_boundaries)
        factors = tuple(
            _factor_result(code, weight, normalization_rules[code], inputs, as_of_at)
            for code, weight in factor_weights.items()
        )
        if any(factor.contribution is None for factor in factors):
            return RiskCalculation("INCOMPLETE", None, None, factors)
        score = sum((factor.contribution for factor in factors if factor.contribution is not None), _ZERO)
        grade = next(
            code
            for lower, upper, include_lower, include_upper, code in grades
            if (lower < score or (include_lower and lower == score))
            and (score < upper or (include_upper and score == upper))
        )
        return RiskCalculation("COMPLETE", score, grade, factors)
