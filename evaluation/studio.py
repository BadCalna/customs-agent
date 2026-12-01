"""Score immutable Studio candidates using the real engine protocol."""
from time import perf_counter
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, model_validator
from rq.timeouts import JobTimeoutException

from adapters.engines.mock import EngineTechnicalError
from adapters.engines.protocols import ExecutionContext, ExpertCheckOutput, RecommendInput
from apps.api.schemas import ExpertFinding, ExpertVerdict, ResultMode

from .expert.cases import ExpertEvalCase, ExpertGoldSuite, fixed_cases
from .expert.runner import case_payload, evaluate_cases


class ValidationModel(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


class PrecheckCase(ValidationModel):
    id: str = Field(min_length=1, max_length=100, pattern=r"^[a-z0-9][a-z0-9_-]*$")
    name: str = Field(min_length=1, max_length=1000)
    attributes: dict[str, str] = Field(default_factory=dict, max_length=40)
    elements_text: str = Field(default="", max_length=10000)
    query_basis: dict[str, str] = Field(default_factory=dict, max_length=4)
    expected_hs: Annotated[str, Field(pattern=r"^[0-9]{10}$")] | None
    expected_missing: list[str] = Field(default_factory=list, max_length=20)


class PrecheckThresholds(ValidationModel):
    min_accuracy: float = Field(ge=0, le=1)
    min_gap_hit_rate: float = Field(ge=0, le=1)


class ValidationSuite(ValidationModel):
    id: str = Field(max_length=100, pattern=r"^[a-z0-9][a-z0-9_-]*$")
    label: str = Field(min_length=1, max_length=100)
    synthetic: bool = Field(strict=True)
    precheck: list[PrecheckCase] = Field(min_length=1, max_length=100)
    precheck_thresholds: PrecheckThresholds | None = None
    expert_gold: ExpertGoldSuite | None = None

    @model_validator(mode="after")
    def require_reviewed_expectations(self):
        ids = [case.id for case in self.precheck]
        if len(set(ids)) != len(ids):
            raise ValueError("duplicate precheck case id")
        if not self.synthetic and (
            self.precheck_thresholds is None or self.expert_gold is None
            or not any(case.expected_missing for case in self.precheck)
            or len(self.expert_gold.cases) > 100
        ):
            raise ValueError("reviewed suite requires precheck thresholds, missing-fact cases and expert gold cases")
        return self


def smoke_suite() -> ValidationSuite:
    return ValidationSuite(
        id="studio-smoke", label="合成流程验证", synthetic=True,
        precheck=[PrecheckCase(id="sparse", name="合成部件", expected_hs=None, expected_missing=["material", "usage"])],
    )


def _recommend_input(case: PrecheckCase) -> RecommendInput:
    return RecommendInput(
        context=ExecutionContext(
            task_id="studio-evaluation-task", version_id="studio-evaluation-version",
            item_id=f"studio-evaluation-{case.id}", run_id="studio-evaluation-run", input_revision=1,
            result_mode=ResultMode.LIVE,
        ), name=case.name, attributes=case.attributes, elements_text=case.elements_text,
        query_basis=case.query_basis,
    )


def score_profile(suite: ValidationSuite, engine, *, before_case, execute) -> dict:
    """Use expected answers only for scoring; retain only coded summaries."""
    started = perf_counter()
    bad_cases = []
    correct = expected_gaps = hit_gaps = errors = 0
    for case in suite.precheck:
        before_case()
        when = perf_counter()
        expected = set(case.expected_missing)
        expected_gaps += len(expected)
        try:
            output = execute(engine.recommend, _recommend_input(case))
        except JobTimeoutException:
            raise
        except Exception as exc:
            errors += 1
            code = exc.code if isinstance(exc, EngineTechnicalError) else "execution_failed"
            bad_cases.append({"stage": "precheck", "id": case.id, "reasons": [code],
                              "elapsed_ms": round((perf_counter() - when) * 1000)})
            continue
        actual = {issue.field for issue in output.gaps if issue.field and issue.code == "MODEL_FACTS_PENDING"}
        hit_gaps += len(expected & actual)
        correct += int(output.suggested_hs == case.expected_hs)
        if output.suggested_hs != case.expected_hs or expected != actual:
            bad_cases.append({
                "stage": "precheck", "id": case.id, "expected_hs": case.expected_hs, "actual_hs": output.suggested_hs,
                "missing_expected": sorted(expected - actual), "missing_unexpected": sorted(actual - expected),
                "elapsed_ms": round((perf_counter() - when) * 1000),
            })

    expert_errors = {}
    expert_timings = {}

    def run_expert(case: ExpertEvalCase):
        before_case()
        when = perf_counter()
        payload = case_payload(case, fixture_evidence=False)
        payload.context.result_mode = ResultMode.LIVE
        try:
            output = execute(engine.expert_check, payload)
        except JobTimeoutException:
            raise
        except Exception as exc:
            expert_errors[case.id] = exc.code if isinstance(exc, EngineTechnicalError) else "execution_failed"
            output = ExpertCheckOutput(target_hs=case.submitted_hs, findings=[
                ExpertFinding(aspect=aspect, verdict=ExpertVerdict.UNKNOWN, reason="评测调用失败")
                for aspect in ("elements", "images", "tax", "regulatory")
            ])
        expert_timings[case.id] = round((perf_counter() - when) * 1000)
        return output, {finding.aspect: finding.verdict.value for finding in output.findings}

    gold = suite.expert_gold if not suite.synthetic else None
    expert_cases = None if gold else fixed_cases()
    expert = evaluate_cases(expert_cases, gold_suite=gold, case_runner=run_expert)
    for case in expert["case_results"]:
        case_id = case["id"]
        if not case["passed"] or case_id in expert_errors:
            bad_cases.append({"stage": "expert", "id": case_id, "elapsed_ms": expert_timings[case_id],
                              "reasons": [expert_errors[case_id]] if case_id in expert_errors else case["failure_reasons"],
                              "expected_verdicts": case["expected_verdicts"], "actual_verdicts": case["actual_verdicts"]})
    expert_accuracy = expert["metrics"]["overall_aspect_accuracy"]
    accuracy = correct / len(suite.precheck)
    gap_rate = hit_gaps / expected_gaps if expected_gaps else None
    threshold = suite.precheck_thresholds
    qualified = bool(
        gold and threshold and not errors and not expert_errors
        and gap_rate is not None and gap_rate >= threshold.min_gap_hit_rate and accuracy >= threshold.min_accuracy
        and expert["threshold_verdict"]["status"] == "passed"
    )
    return {
        "gold_standard": bool(gold), "qualified": qualified, "precheck_accuracy": accuracy,
        "gap_hit_rate": gap_rate, "expert_accuracy": expert_accuracy,
        "expert_threshold_status": expert["threshold_verdict"]["status"],
        "elapsed_ms": round((perf_counter() - started) * 1000),
        "evaluated_rows": len(suite.precheck) + len(expert_timings),
        "error_count": errors + len(expert_errors), "bad_cases": bad_cases,
    }
