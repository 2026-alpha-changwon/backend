"""게시 안내의 조건과 확인된 입력으로 혜택 사전 확인 결과를 계산합니다."""

from dataclasses import dataclass
from datetime import date
from operator import eq, ge, le


@dataclass(frozen=True)
class CandidateAssessment:
    status: str
    reason: str
    missing_conditions: list[str]
    age: int | None
    evaluated_on: date


def age_on(birth_date: date | None, evaluated_on: date) -> int | None:
    if birth_date is None or birth_date > evaluated_on:
        return None
    had_birthday = (evaluated_on.month, evaluated_on.day) >= (birth_date.month, birth_date.day)
    return evaluated_on.year - birth_date.year - (not had_birthday)


def evaluate_candidate(
    candidate_rules: dict, unverified_conditions: list[str], birth_date: date | None, evaluated_on: date,
) -> CandidateAssessment:
    age = age_on(birth_date, evaluated_on)
    missing = list(unverified_conditions)
    all_rules = candidate_rules.get("all")
    any_rules = candidate_rules.get("any")
    if (
        type(candidate_rules.get("schema_version")) is not int
        or candidate_rules["schema_version"] != 1
        or not isinstance(all_rules, list)
        or not isinstance(any_rules, list)
        or not (all_rules or any_rules)
    ):
        missing.append("검토된 후보 규칙")
        return CandidateAssessment("INCOMPLETE", "담당자가 안내 조건을 추가 확인해야 합니다.", missing, age, evaluated_on)

    evidence = []
    if age is not None:
        evidence.append(f"기준일의 만 나이는 {age}세입니다.")
    required_results = _evaluate_rules(all_rules, age, missing, evidence)
    alternative_results = _evaluate_rules(any_rules, age, missing, evidence)
    if missing:
        status = "INCOMPLETE"
        evidence.append("담당자가 확인할 조건이 남아 있습니다.")
    elif all(required_results) and (not any_rules or any(alternative_results)):
        status = "CANDIDATE"
        evidence.append("저장된 사전 확인 기준에 맞습니다.")
    else:
        status = "NOT_CANDIDATE"
        evidence.append("저장된 사전 확인 기준을 충족하지 않았습니다.")
    return CandidateAssessment(status, " ".join(evidence), list(dict.fromkeys(missing)), age, evaluated_on)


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
