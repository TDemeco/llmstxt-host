import json
import pathlib
import sys
from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from api.orm import LlmCall, Site
from llmstxt_core.describe import ParsedDescriptions
from support import TEST_DB_URL

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / "scripts"))

import evaluate_models as ev  # noqa: E402

CASES = pathlib.Path(__file__).resolve().parent / "fixtures" / "model_eval" / "cases.json"


def test_load_cases_is_deterministic_and_ordered():
    first = ev.load_cases(CASES)
    second = ev.load_cases(CASES)
    assert [case.name for case in first] == [case.name for case in second]
    # Cases sorted by name and every page sorted by URL, so a re-run of the same
    # models feeds identical inputs in identical order.
    assert [case.name for case in first] == sorted(case.name for case in first)
    for case in first:
        urls = [page.url for page in case.pages]
        assert urls == sorted(urls)
    # The corpus clears the design's 30 page floor and keeps every category.
    total_pages = sum(len(case.pages) for case in first)
    assert total_pages >= 30
    assert {case.category for case in first} >= {
        "documentation",
        "product",
        "duplicate_metadata",
        "non_english",
        "sparse",
        "hostile",
    }


def test_blind_order_is_a_stable_permutation():
    labels = ["m3", "glm", "nano"]
    once = ev.blind_order(labels, seed=7)
    twice = ev.blind_order(labels, seed=7)
    assert once == twice
    assert sorted(once) == sorted(labels)
    # A different seed is allowed to differ, but the result is always a
    # permutation of the input labels.
    other = ev.blind_order(labels, seed=8)
    assert sorted(other) == sorted(labels)


def test_schema_metrics_aggregate_attempts_and_outcomes():
    rows = [
        ev.CallRecord("op-a", 1, "failed", None, None, None, 300),
        ev.CallRecord("op-a", 2, "succeeded", 120, 30, 45, 500),
        ev.CallRecord("op-b", 1, "succeeded", 80, 20, 30, 200),
        ev.CallRecord("op-c", 1, "budget_skipped", None, None, None, None),
    ]
    metrics = ev.aggregate_calls(rows)
    assert metrics.ops_total == 3
    assert metrics.ops_succeeded == 2
    assert metrics.ops_failed == 0
    assert metrics.ops_budget_skipped == 1
    assert metrics.dispatches == 3
    assert metrics.max_attempts == 2
    assert metrics.input_tokens == 200
    assert metrics.output_tokens == 50
    assert metrics.cost_micros == 75
    assert metrics.median_latency_ms == 300
    # A budget skip means the model never got to answer, so the candidate did
    # not clear the schema gate over the whole corpus.
    assert metrics.schema_valid is False


def test_schema_valid_when_every_attempted_operation_succeeds():
    rows = [
        ev.CallRecord("op-a", 1, "failed", 10, 0, 0, 100),
        ev.CallRecord("op-a", 2, "succeeded", 120, 30, 45, 500),
        ev.CallRecord("op-b", 1, "succeeded", 80, 20, 30, 200),
    ]
    metrics = ev.aggregate_calls(rows)
    assert metrics.ops_failed == 0
    assert metrics.schema_valid is True


def test_project_cost_matches_the_candidate_rates():
    # MiniMax M3 describe rates ($0.30 in, $1.20 out per million) over the
    # canonical 100 page describe volume land on the documented $0.0255.
    cost = ev.project_cost(
        input_tokens=45_000,
        output_tokens=10_000,
        input_micros_per_million=300_000,
        output_micros_per_million=1_200_000,
    )
    assert cost == Decimal("0.025500")


def test_quality_gate_rejects_one_unfaithful_description():
    report = ev.evaluate_report(
        describe_scores=[2, 2, 0],
        schema_valid=True,
        unsupported_claims=0,
        synthesis_cases=["better", "same", "better", "same", "better"],
        projected_cost=Decimal("0.12"),
        median_latency_ms=12_000,
    )
    assert report.passed is False
    assert "description score 0" in report.failures


def test_quality_gate_accepts_required_thresholds():
    report = ev.evaluate_report(
        describe_scores=[2, 2, 2, 2, 1, 1],
        schema_valid=True,
        unsupported_claims=0,
        synthesis_cases=["better", "same", "better", "same", "better"],
        projected_cost=Decimal("0.18"),
        median_latency_ms=20_000,
    )
    assert report.passed is True
    assert report.failures == ()


def test_quality_gate_flags_cost_and_latency_ceilings():
    report = ev.evaluate_report(
        describe_scores=[2, 2, 2],
        schema_valid=True,
        unsupported_claims=0,
        synthesis_cases=["better", "better", "better", "same", "same"],
        projected_cost=Decimal("0.25"),
        median_latency_ms=31_000,
    )
    assert report.passed is False
    assert any("cost" in failure for failure in report.failures)
    assert any("latency" in failure for failure in report.failures)


def test_quality_gate_flags_schema_and_synthesis_shortfalls():
    report = ev.evaluate_report(
        describe_scores=[2, 2, 2],
        schema_valid=False,
        unsupported_claims=1,
        synthesis_cases=["worse", "worse", "same", "same", "better"],
        projected_cost=Decimal("0.05"),
        median_latency_ms=5_000,
    )
    assert report.passed is False
    assert any("schema" in failure for failure in report.failures)
    assert any("unsupported" in failure for failure in report.failures)
    # Two worse sites break the four of five no worse rule and the three better
    # rule at once.
    assert any("worse" in failure for failure in report.failures)
    assert any("better" in failure for failure in report.failures)


def _candidate(label: str) -> ev.Candidate:
    return ev.Candidate(
        label=label,
        model=label.lower(),
        mode="prompt_json",
        base_url="",
        api_key="",
        input_micros_per_million=0,
        output_micros_per_million=0,
    )


def _passing_metrics() -> ev.CandidateMetrics:
    return ev.CandidateMetrics(
        ops_total=3,
        ops_succeeded=3,
        ops_failed=0,
        ops_budget_skipped=0,
        dispatches=3,
        max_attempts=1,
        input_tokens=0,
        output_tokens=0,
        cost_micros=0,
        latencies=(1000,),
        median_latency_ms=1000,
        schema_valid=True,
    )


# Blind labels are asymmetric on purpose: describe-1 and synthesize-1 map to the
# low scored models, describe-2 and synthesize-2 to the high scored ones. A join
# bug that credited a blind label to the wrong real model would flip which pair
# passes, which every assertion below would catch.
DESCRIBE_BLIND = ["B", "A"]
SYNTHESIZE_BLIND = ["SB", "SA"]


def _asymmetric_scores() -> dict:
    good_verdicts = ["better", "better", "better", "same", "same"]
    return {
        "describe": {
            "describe-1": {"cases": {"c": {f"u{i}": {"score": 0} for i in range(3)}}},
            "describe-2": {"cases": {"c": {f"u{i}": {"score": 2} for i in range(3)}}},
        },
        "synthesize": {
            "synthesize-1": {"cases": {f"c{i}": {"verdict": "worse"} for i in range(5)}},
            "synthesize-2": {"cases": {f"c{i}": {"verdict": v} for i, v in enumerate(good_verdicts)}},
        },
    }


def test_evaluate_pairs_credits_scores_to_the_right_real_model():
    describe_runs = [
        ev.DescribeRun(candidate=_candidate("A"), metrics=_passing_metrics(), projected_cost=Decimal("0.05")),
        ev.DescribeRun(candidate=_candidate("B"), metrics=_passing_metrics(), projected_cost=Decimal("0.05")),
    ]
    synthesize_runs = [
        ev.SynthesizeRun(candidate=_candidate("SA"), metrics=_passing_metrics(), projected_cost=Decimal("0.05")),
        ev.SynthesizeRun(candidate=_candidate("SB"), metrics=_passing_metrics(), projected_cost=Decimal("0.05")),
    ]
    pairs = ev.evaluate_pairs(
        describe_runs=describe_runs,
        synthesize_runs=synthesize_runs,
        describe_blind=DESCRIBE_BLIND,
        synthesize_blind=SYNTHESIZE_BLIND,
        scores=_asymmetric_scores(),
    )
    by_pair = {(pair["describe"], pair["synthesize"]): pair for pair in pairs}
    # A and SA carried the high scores, so their pairing is the only one that clears.
    assert by_pair[("A", "SA")]["passed"] is True
    assert by_pair[("B", "SA")]["passed"] is False
    assert "description score 0" in by_pair[("B", "SA")]["failures"]
    assert by_pair[("A", "SB")]["passed"] is False
    assert any("better" in failure or "worse" in failure for failure in by_pair[("A", "SB")]["failures"])
    # B's zeros must not leak onto A through a mislabeled join.
    assert "description score 0" not in by_pair[("A", "SA")]["failures"]
    assert "description score 0" not in by_pair[("A", "SB")]["failures"]


def _recorded_metrics() -> dict:
    return {
        "ops_total": 3,
        "ops_succeeded": 3,
        "ops_failed": 0,
        "ops_budget_skipped": 0,
        "dispatches": 3,
        "max_attempts": 1,
        "input_tokens": 0,
        "output_tokens": 0,
        "cost_micros": 0,
        "median_latency_ms": 1000,
        "schema_valid": True,
    }


def _recorded_artifact() -> dict:
    base_output = {
        "generated_at": "2026-07-18T00:00:00+00:00",
        "seed": 1,
        "max_spend_micros": 1_000_000,
        "corpus": {"cases": 1, "pages": 1, "needy": 0},
        "describe": [
            {"label": "A", "model": "a", "mode": "prompt_json", "projected_100_page_cost": "0.05", "metrics": _recorded_metrics()},
            {"label": "B", "model": "b", "mode": "prompt_json", "projected_100_page_cost": "0.05", "metrics": _recorded_metrics()},
        ],
        "synthesize": [
            {"label": "SA", "model": "sa", "mode": "prompt_json", "strict_lint_clean": True, "projected_100_page_cost": "0.05", "metrics": _recorded_metrics()},
            {"label": "SB", "model": "sb", "mode": "prompt_json", "strict_lint_clean": True, "projected_100_page_cost": "0.05", "metrics": _recorded_metrics()},
        ],
        "blind": {"describe": DESCRIBE_BLIND, "synthesize": SYNTHESIZE_BLIND},
    }
    return {
        "output": base_output,
        "describe_outputs": {"A": {}, "B": {}},
        "synthesize_outputs": {"SA": {}, "SB": {}},
        "deterministic": {},
    }


def test_finalize_scores_from_the_recorded_artifact_without_dispatching(tmp_path, monkeypatch):
    # Any engine creation would mean a re-measurement, so make it fatal: the
    # scoring pass must rank pairs from the artifact alone.
    def _no_engine(*args, **kwargs):
        raise AssertionError("finalize must not create an engine or dispatch")

    monkeypatch.setattr(ev, "create_async_engine", _no_engine)
    artifact = _recorded_artifact()
    artifact_path = tmp_path / "eval.artifact.json"
    artifact_path.write_text(json.dumps(artifact))
    scores = _asymmetric_scores()
    scores["artifact_digest"] = ev._artifact_digest(artifact)
    scores_path = tmp_path / "eval.scores.json"
    scores_path.write_text(json.dumps(scores))
    output_path = tmp_path / "eval.final.json"
    args = ev._parse_args(
        ["--scores", str(scores_path), "--artifact", str(artifact_path), "--output", str(output_path)]
    )
    assert ev._finalize(args) == 0
    result = json.loads(output_path.read_text())
    passing = [(pair["describe"], pair["synthesize"]) for pair in result["pairs"] if pair["passed"]]
    assert passing == [("A", "SA")]
    assert result["selected"] == [pair for pair in result["pairs"] if pair["passed"]]


def test_finalize_refuses_without_the_artifact_flag(tmp_path):
    scores_path = tmp_path / "eval.scores.json"
    scores_path.write_text(json.dumps({"describe": {}, "synthesize": {}}))
    output_path = tmp_path / "eval.final.json"
    with pytest.raises(SystemExit):
        ev._parse_args(["--scores", str(scores_path), "--output", str(output_path)])
    assert not output_path.exists()


def test_finalize_refuses_when_the_artifact_file_is_missing(tmp_path):
    scores_path = tmp_path / "eval.scores.json"
    scores_path.write_text(json.dumps({"describe": {}, "synthesize": {}}))
    output_path = tmp_path / "eval.final.json"
    args = ev._parse_args([
        "--scores", str(scores_path),
        "--artifact", str(tmp_path / "missing.artifact.json"),
        "--output", str(output_path),
    ])
    with pytest.raises(SystemExit):
        ev._finalize(args)
    assert not output_path.exists()


def test_finalize_refuses_a_scores_file_bound_to_another_artifact(tmp_path):
    # A foreign or stale scores file carries a digest that does not fingerprint
    # this artifact, so its verdicts must never pair against these outputs.
    artifact = _recorded_artifact()
    artifact_path = tmp_path / "eval.artifact.json"
    artifact_path.write_text(json.dumps(artifact))
    scores = _asymmetric_scores()
    scores["artifact_digest"] = "0" * 64
    scores_path = tmp_path / "eval.scores.json"
    scores_path.write_text(json.dumps(scores))
    output_path = tmp_path / "eval.final.json"
    args = ev._parse_args(
        ["--scores", str(scores_path), "--artifact", str(artifact_path), "--output", str(output_path)]
    )
    with pytest.raises(SystemExit):
        ev._finalize(args)
    assert not output_path.exists()


def _artifact_with_outputs() -> dict:
    artifact = _recorded_artifact()
    artifact["describe_outputs"] = {"A": {"c1": {"u1": "descA"}}, "B": {"c1": {"u1": "descB"}}}
    artifact["synthesize_outputs"] = {"SA": {"c1": "txtSA"}, "SB": {"c1": "txtSB"}}
    return artifact


def test_finalize_refuses_an_incomplete_scores_file(tmp_path):
    # Every recorded output must be scored. synthesize-2 leaves its verdict blank,
    # which would otherwise slip through the gates as if it were a pass.
    artifact = _artifact_with_outputs()
    scores = {
        "artifact_digest": ev._artifact_digest(artifact),
        "describe": {
            "describe-1": {"cases": {"c1": {"u1": {"score": 2}}}},
            "describe-2": {"cases": {"c1": {"u1": {"score": 2}}}},
        },
        "synthesize": {
            "synthesize-1": {"cases": {"c1": {"verdict": "same"}}},
            "synthesize-2": {"cases": {"c1": {"verdict": None}}},
        },
    }
    artifact_path = tmp_path / "eval.artifact.json"
    artifact_path.write_text(json.dumps(artifact))
    scores_path = tmp_path / "eval.scores.json"
    scores_path.write_text(json.dumps(scores))
    output_path = tmp_path / "eval.final.json"
    args = ev._parse_args(
        ["--scores", str(scores_path), "--artifact", str(artifact_path), "--output", str(output_path)]
    )
    with pytest.raises(SystemExit):
        ev._finalize(args)
    assert not output_path.exists()


def test_synthesis_no_worse_gate_fails_below_four_fifths():
    # Fifteen worse out of nineteen leaves four no worse, well under four fifths.
    verdicts = ["worse"] * 15 + ["better"] * 4
    report = ev.evaluate_report(
        describe_scores=[2, 2, 2],
        schema_valid=True,
        unsupported_claims=0,
        synthesis_cases=verdicts,
        projected_cost=Decimal("0.10"),
        median_latency_ms=5_000,
    )
    assert report.passed is False
    assert any("no worse" in failure for failure in report.failures)


def test_synthesis_no_worse_gate_passes_at_exactly_four_fifths():
    # Twenty cases, four worse, so sixteen no worse lands exactly on four fifths.
    verdicts = ["worse"] * 4 + ["better"] * 3 + ["same"] * 13
    report = ev.evaluate_report(
        describe_scores=[2, 2, 2],
        schema_valid=True,
        unsupported_claims=0,
        synthesis_cases=verdicts,
        projected_cost=Decimal("0.10"),
        median_latency_ms=5_000,
    )
    assert report.passed is True


def test_project_cost_rounds_an_exact_half_micro_up():
    # A ceiling projection that lands on half a micro must round the way a real
    # billed call does, not floor under it.
    cost = ev.project_cost(
        input_tokens=1,
        output_tokens=0,
        input_micros_per_million=1_500_000,
        output_micros_per_million=0,
    )
    assert cost == Decimal("0.000002")


def _llm_call(site_id: int, operation_id, *, latency: int) -> LlmCall:
    return LlmCall(
        site_id=site_id,
        job_id=1,
        operation_id=operation_id,
        attempt=1,
        tier="describe",
        purpose="page_descriptions",
        provider="eval",
        model="m",
        pipeline_version="v1",
        input_hash="0" * 64,
        response_mode="prompt_json",
        status="succeeded",
        reserved_tokens=10,
        input_tokens=100,
        output_tokens=20,
        estimated_cost_micros=5,
        actual_cost_micros=5,
        cost_source="configured_rates",
        latency_ms=latency,
    )


async def test_repeat_run_metrics_count_only_this_runs_operations(engine):
    # Two runs write llm_calls against one database under the same job id. Scoping
    # by the operation ids this run stamped keeps the earlier run's rows out.
    async with AsyncSession(engine, expire_on_commit=False) as session:
        async with session.begin():
            site = Site(host="model-eval.internal", root_url="https://model-eval.internal/")
            session.add(site)
            await session.flush()
            site_id = site.id
            first_run = uuid4()
            second_run = [uuid4(), uuid4()]
            session.add(_llm_call(site_id, first_run, latency=9_000))
            for operation_id in second_run:
                session.add(_llm_call(site_id, operation_id, latency=100))
    rows = await ev._rows_for_operations(engine, second_run)
    assert {row.operation_id for row in rows} == {str(op) for op in second_run}
    metrics = ev.aggregate_calls(rows)
    assert metrics.ops_total == 2
    # The first run shared job id 1, but its row never leaks into these metrics.
    assert 9_000 not in metrics.latencies


def _needy_case(url: str) -> ev.Case:
    page = ev.CasePage(
        url=url,
        title="Docs",
        meta_description="Too sparse.",
        headings=(),
        truncated_text="Real body text about the documentation for the test.",
        generation_input_hash="a" * 64,
        bucket="docs",
        disposition="keep",
        description_ok=False,
        score=None,
    )
    return ev.Case(
        name="c", category="documentation", hostile=False, root_url="https://cache.test/", pages=(page,)
    )


class _StubClient:
    def __init__(self, *args, **kwargs) -> None:
        pass

    async def aclose(self) -> None:
        pass


async def test_same_model_across_modes_both_dispatch(engine, monkeypatch):
    # Two candidates on one model differing only in response mode. The production
    # cache keys by model alone, so without a cold cache per candidate the second
    # would read the first's descriptions and never dispatch.
    url = "https://cache.test/docs"
    dispatched: list[int] = []

    class _StubRunner:
        def __init__(self, *args, **kwargs) -> None:
            pass

        async def run(self, *, site_id, job_id, operation, reserve_tokens=0, reserve_micros=0):
            dispatched.append(job_id)
            value = ParsedDescriptions(
                valid={url: "A model written description with plenty of detail here."},
                invalid_urls=frozenset(),
            )
            return ev.ModelSuccess(value, uuid4(), 1)

    monkeypatch.setattr(ev, "LLMClient", _StubClient)
    monkeypatch.setattr(ev, "LLMRunner", _StubRunner)

    jobs = ev._Jobs()
    for mode in ("structured", "prompt_json"):
        candidate = ev.Candidate(
            label=f"shared-model:{mode}",
            model="shared-model",
            mode=mode,
            base_url="http://x",
            api_key="k",
            input_micros_per_million=1,
            output_micros_per_million=1,
        )
        await ev.run_describe(
            engine=engine,
            site_id=1,
            jobs=jobs,
            database_url=TEST_DB_URL,
            max_spend_micros=1_000_000,
            candidate=candidate,
            cases=[_needy_case(url)],
        )
    assert len(dispatched) == 2
