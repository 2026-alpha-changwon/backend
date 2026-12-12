"""게시 안내의 조건과 확인된 입력으로 혜택 사전 확인 결과를 계산합니다."""

from dataclasses import dataclass, field
from datetime import date, datetime
from operator import eq, ge, le


@dataclass(frozen=True)
class ApplicationTiming:
    age_threshold_month: date
    earliest_application_on: date
    reaches_age_next_month: bool
    status: str


@dataclass(frozen=True)
class CandidateAssessment:
    status: str
    reason: str
    missing_conditions: list[str]
    age: int | None
    evaluated_on: date
    application_timing: ApplicationTiming | None = None
    income_standard_year: int | None = None
    income_check_status: str | None = None
    income_evidence: dict = field(default_factory=dict)


def age_on(birth_date: date | None, evaluated_on: date) -> int | None:
    if birth_date is None or birth_date > evaluated_on:
        return None
    had_birthday = (evaluated_on.month, evaluated_on.day) >= (birth_date.month, birth_date.day)
    return evaluated_on.year - birth_date.year - (not had_birthday)


def evaluate_candidate(
    candidate_rules: dict, unverified_conditions: list[str], birth_date: date | None, evaluated_on: date,
    *, confirmed_receipt_types: frozenset[tuple[str, str]] = frozenset(),
    pension_evidence: dict | None = None, observed_at: datetime | None = None,
) -> CandidateAssessment:
    age = age_on(birth_date, evaluated_on)
    missing = list(unverified_conditions)
    all_rules = candidate_rules.get("all")
    any_rules = candidate_rules.get("any")
    version = candidate_rules.get("schema_version")
    if (
        type(version) is not int
        or version not in (1, 2)
        or not isinstance(all_rules, list)
        or not isinstance(any_rules, list)
        or not (all_rules or any_rules)
    ):
        missing.append("검토된 후보 규칙")
        return CandidateAssessment("INCOMPLETE", "담당자가 안내 조건을 추가 확인해야 합니다.", missing, age, evaluated_on)

    evidence = []
    if version == 2:
        _apply_verified_receipt(candidate_rules.get("receipt_evidence"), confirmed_receipt_types, missing, evidence)
    if age is not None:
        evidence.append(f"기준일의 만 나이는 {age}세입니다.")
    required_results = _evaluate_rules(all_rules, age, missing, evidence)
    alternative_results = _evaluate_rules(any_rules, age, missing, evidence)
    timing = None
    standard_year = None
    income_status = None
    income_evidence = {}
    if version == 2 and "application_timing" in candidate_rules:
        timing_rule = candidate_rules["application_timing"]
        timing = _application_timing(timing_rule, birth_date, evaluated_on)
        if timing is None:
            missing.append("기초연금 사전신청 시점")
    if version == 2 and "income_threshold" in candidate_rules:
        if timing is None:
            income_status = "STANDARD_UNAVAILABLE"
            missing.append("기초연금 선정기준 적용 연도")
        else:
            standard_year = max(evaluated_on.year, timing.age_threshold_month.year)
            income_evidence = _verified_income_evidence(pension_evidence, standard_year, observed_at)
            income_status = _check_income(
                candidate_rules["income_threshold"], standard_year, income_evidence, missing,
            )
            if income_status in ("MET", "NOT_MET"):
                required_results.append(income_status == "MET")
                result_text = "충족했습니다" if income_status == "MET" else "충족하지 않았습니다"
                evidence.append(f"확인된 가구의 소득인정액은 {standard_year}년 소득 기준을 {result_text}.")
    if missing:
        status = "INCOMPLETE"
        evidence.append("담당자가 확인할 조건이 남아 있습니다.")
    elif all(required_results) and (not any_rules or any(alternative_results)):
        status = "CANDIDATE"
        evidence.append("저장된 사전 확인 기준에 맞습니다.")
    else:
        status = "NOT_CANDIDATE"
        evidence.append("저장된 사전 확인 기준을 충족하지 않았습니다.")
    return CandidateAssessment(
        status, " ".join(evidence), list(dict.fromkeys(missing)), age, evaluated_on, timing, standard_year, income_status,
        income_evidence,
    )


def _apply_verified_receipt(rule, confirmed_receipt_types, missing, evidence) -> None:
    if not isinstance(rule, dict):
        return
    source = rule.get("source_system")
    code = rule.get("benefit_external_id")
    condition = rule.get("condition")
    if all(isinstance(value, str) for value in (source, code, condition)) and (
        (source, code) in confirmed_receipt_types and condition in missing
    ):
        missing.remove(condition)
        evidence.append(f"기관이 확인한 기초연금 수급 기록으로 {condition} 조건을 확인했습니다.")


def _application_timing(rule, birth_date: date | None, evaluated_on: date) -> ApplicationTiming | None:
    if (
        not isinstance(rule, dict) or rule.get("mode") != "MONTH_BEFORE_AGE_MONTH"
        or type(rule.get("age")) is not int or rule["age"] != 65 or birth_date is None or birth_date > evaluated_on
        or birth_date.year + rule["age"] > date.max.year
    ):
        return None
    threshold_month = date(birth_date.year + rule["age"], birth_date.month, 1)
    application_year = threshold_month.year - (threshold_month.month == 1)
    application_month = 12 if threshold_month.month == 1 else threshold_month.month - 1
    starts_on = date(application_year, application_month, 1)
    return ApplicationTiming(
        threshold_month, starts_on, evaluated_on.replace(day=1) == starts_on,
        "OPEN" if evaluated_on >= starts_on else "UPCOMING",
    )


def _verified_income_evidence(evidence, year: int, observed_at: datetime | None) -> dict:
    if not isinstance(evidence, dict) or observed_at is None:
        return {}
    confirmed = {}
    for key in ("spouse_status", "recognized_income_krw"):
        fact = evidence.get(key)
        if not isinstance(fact, dict):
            continue
        source_label = fact.get("source_label")
        if (
            fact.get("status") != "KNOWN" or fact.get("source_type") != "AGENCY"
            or type(fact.get("year")) is not int or fact["year"] != year
            or not isinstance(source_label, str) or not source_label.strip()
        ):
            continue
        value = fact.get("value")
        if key == "spouse_status" and value not in ("SINGLE", "COUPLE"):
            continue
        if key == "recognized_income_krw" and (type(value) is not int or value < 0):
            continue
        try:
            checked_at = datetime.fromisoformat(fact["checked_at"])
            if checked_at.tzinfo is None or checked_at > observed_at:
                continue
        except (KeyError, TypeError, ValueError, OverflowError):
            continue
        confirmed[key] = {
            "status": "KNOWN", "value": value, "year": year, "checked_at": checked_at.isoformat(),
            "source_type": "AGENCY", "source_label": source_label.strip(),
        }
    return confirmed


def _check_income(rule, year: int, evidence: dict, missing: list[str]) -> str:
    has_standard = isinstance(rule, dict) and type(rule.get("year")) is int and rule["year"] == year and all(
        type(rule.get(key)) is int and rule[key] > 0 for key in ("single_krw", "couple_krw")
    )
    if not has_standard:
        missing.append(f"{year}년 기초연금 선정기준액")
    if "spouse_status" not in evidence:
        missing.append("기관 확인 배우자 유무")
    if "recognized_income_krw" not in evidence:
        missing.append("기관 확인 월 소득인정액")
    if not has_standard:
        return "STANDARD_UNAVAILABLE"
    if len(evidence) < 2:
        return "NEEDS_CONFIRMATION"
    threshold = rule["single_krw" if evidence["spouse_status"]["value"] == "SINGLE" else "couple_krw"]
    return "MET" if evidence["recognized_income_krw"]["value"] <= threshold else "NOT_MET"


def _evaluate_rules(rules: list, age: int | None, missing: list[str], evidence: list[str]) -> list[bool]:
    results = []
    for rule in rules:
        if not isinstance(rule, dict):
            missing.append("검토된 조건 형식")
            continue
        clause = rule.get("source_clause")
        if not isinstance(clause, str) or not clause.strip():
            missing.append("조건의 출처")
            continue
        if rule.get("field") != "age" or age is None:
            missing.append(clause)
            continue
        result = _compare_age(age, rule.get("operator"), rule.get("value"))
        if result is None:
            missing.append(clause)
            continue
        evidence.append(f"{clause}을 {'충족했습니다' if result else '충족하지 않았습니다'}.")
        results.append(result)
    return results


def _compare_age(age: int, operator: object, value: object) -> bool | None:
    if operator == "IN" and isinstance(value, list) and value and all(type(item) is int for item in value):
        return age in value
    if isinstance(operator, str) and type(value) is int:
        comparison = {"EQ": eq, "GTE": ge, "LTE": le}.get(operator)
        if comparison is not None:
            return comparison(age, value)
    return None
