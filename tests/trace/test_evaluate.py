import asyncio
import os
import sys
import time
from unittest.mock import patch

import pytest
from pydantic import BaseModel

import weave
from tests.conftest import LATENCY_TOL
from weave import Dataset, Evaluation, Model
from weave.trace.constants import MAX_OBJECT_NAME_LENGTH

dataset_rows = [{"input": "1 + 2", "target": 3}, {"input": "2**4", "target": 15}]
dataset = Dataset(rows=dataset_rows)


expected_eval_result = {
    "output": {"mean": 9.5},
    "score": {"true_count": 1, "true_fraction": 0.5},
    "model_latency": {"mean": pytest.approx(0, abs=LATENCY_TOL)},
}


class EvalModel(Model):
    @weave.op
    async def predict(self, input) -> str:
        return eval(input)


@weave.op
def score(target, output):
    return target == output


@weave.op
def example_to_model_input(example):
    return {"input": example["input"]}


@pytest.mark.asyncio
async def test_evaluate_callable_as_model(weave_active):
    @weave.op
    async def model_predict(input) -> str:
        return eval(input)

    evaluation = Evaluation(
        dataset=dataset_rows,
        scorers=[score],
    )
    result = await evaluation.evaluate(model_predict)
    assert result == expected_eval_result


@pytest.mark.asyncio
async def test_predict_can_receive_other_params(weave_active):
    @weave.op
    async def model_predict(input, target) -> str:
        return eval(input) + target

    evaluation = Evaluation(
        dataset=dataset_rows,
        scorers=[score],
    )
    result = await evaluation.evaluate(model_predict)
    assert result == {
        "output": {"mean": 18.5},
        "score": {"true_count": 0, "true_fraction": 0.0},
        "model_latency": {
            "mean": pytest.approx(0, abs=LATENCY_TOL),
        },
    }


@pytest.mark.asyncio
async def test_can_preprocess_model_input(weave_active):
    @weave.op
    async def model_predict(x) -> str:
        return eval(x)

    @weave.op
    def preprocess(example):
        return {"x": example["input"]}

    evaluation = Evaluation(
        dataset=dataset_rows,
        scorers=[score],
        preprocess_model_input=preprocess,
    )
    result = await evaluation.evaluate(model_predict)
    assert result == expected_eval_result


@pytest.mark.asyncio
async def test_evaluate_rows_only(weave_active):
    evaluation = Evaluation(
        dataset=dataset_rows,
        scorers=[score],
    )
    model = EvalModel()
    result = await evaluation.evaluate(model)
    assert result == expected_eval_result


@pytest.mark.asyncio
async def test_evaluate_other_model_method_names():
    class EvalModel(Model):
        @weave.op
        async def infer(self, input) -> str:
            return eval(input)

    evaluation = Evaluation(
        dataset=dataset_rows,
        scorers=[score],
    )
    model = EvalModel()
    result = await evaluation.evaluate(model)
    assert result == expected_eval_result


@pytest.mark.asyncio
async def test_score_as_class(weave_active):
    class MyScorer(weave.Scorer):
        @weave.op
        def score(self, target, output):
            return target == output

    evaluation = Evaluation(
        dataset=dataset_rows,
        scorers=[MyScorer()],
    )
    model = EvalModel()
    result = await evaluation.evaluate(model)
    assert result == {
        "output": {"mean": 9.5},
        "MyScorer": {"true_count": 1, "true_fraction": 0.5},
        "model_latency": {
            "mean": pytest.approx(0, abs=LATENCY_TOL),
        },
    }


@pytest.mark.asyncio
async def test_score_with_custom_summarize(weave_active):
    class MyScorer(weave.Scorer):
        @weave.op
        def summarize(self, score_rows):
            assert list(score_rows) == [True, False]
            return {"awesome": 3}

        @weave.op
        def score(self, target, output):
            return target == output

    evaluation = Evaluation(
        dataset=dataset_rows,
        scorers=[MyScorer()],
    )
    model = EvalModel()
    result = await evaluation.evaluate(model)
    assert result == {
        "output": {"mean": 9.5},
        "MyScorer": {"awesome": 3},
        "model_latency": {
            "mean": pytest.approx(0, abs=LATENCY_TOL),
        },
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("scorers", "expected_output_key"),
    [
        # All scorer styles
        (
            ["fn_old", "fn_new", "class_old", "class_new"],
            "model_output",
        ),
        # Only old class style
        (
            ["fn_new", "class_old", "class_new"],
            "model_output",
        ),
        # Only old fn style
        (
            ["fn_old", "fn_new", "class_new"],
            "model_output",
        ),
        # Only new styles
        (
            ["fn_new", "class_new"],
            "output",
        ),
    ],
)
async def test_basic_evaluation_with_scorer_styles(
    weave_active, scorers, expected_output_key
):
    # Define all possible scorers
    @weave.op
    def fn_scorer_with_old_style(col_a, col_b, model_output, target):
        return col_a + col_b == model_output == target

    @weave.op
    def fn_scorer_with_new_style(col_a, col_b, output, target):
        return col_a + col_b == output == target

    class ClassScorerWithOldStyle(weave.Scorer):
        @weave.op
        def score(self, col_a, col_b, model_output, target):
            return col_a + col_b == model_output == target

    class ClassScorerWithNewStyle(weave.Scorer):
        @weave.op
        def score(self, a, b, output, c):
            return a + b == output == c

    # Map scorer keys to actual scorer instances
    scorer_map = {
        "fn_old": fn_scorer_with_old_style,
        "fn_new": fn_scorer_with_new_style,
        "class_old": ClassScorerWithOldStyle(),
        "class_new": ClassScorerWithNewStyle(
            column_map={
                "a": "col_a",
                "b": "col_b",
                "c": "target",
            }
        ),
    }

    dataset = [
        {"col_a": 1, "col_b": 2, "target": 3},
        {"col_a": 1, "col_b": 2, "target": 3},
        {"col_a": 1, "col_b": 2, "target": 3},
    ]

    # Get actual scorer instances based on parameter
    actual_scorers = [scorer_map[s] for s in scorers]

    evaluation = Evaluation(
        dataset=dataset,
        scorers=actual_scorers,
    )

    @weave.op
    def model(col_a, col_b):
        return col_a + col_b

    result = await evaluation.evaluate(model)
    assert result.pop("model_latency").get("mean") == pytest.approx(0, abs=LATENCY_TOL)

    # Build expected result dynamically
    expected_result = {
        expected_output_key: {"mean": 3.0},
    }
    scorer_results = {
        "fn_old": "fn_scorer_with_old_style",
        "fn_new": "fn_scorer_with_new_style",
        "class_old": "ClassScorerWithOldStyle",
        "class_new": "ClassScorerWithNewStyle",
    }
    for s in scorers:
        expected_result[scorer_results[s]] = {"true_count": 3, "true_fraction": 1.0}

    assert result == expected_result

    # Verify individual prediction outputs
    predict_and_score_calls = list(evaluation.predict_and_score.calls())
    assert len(predict_and_score_calls) == 3
    outputs = [c.output for c in predict_and_score_calls]
    # Pop model_latency before structural comparison; value already checked in summary
    for o in outputs:
        o.pop("model_latency")

    # Build expected output dynamically
    expected_output = {
        expected_output_key: 3.0,
        "scores": {scorer_results[s]: True for s in scorers},
    }
    assert all(o == expected_output for o in outputs)


@pytest.mark.parametrize(
    "dataset_name",
    [
        "my-dataset",
        "!!!",
        "d" * (MAX_OBJECT_NAME_LENGTH - len("-evaluation")),
        "d" * 120,
    ],
)
def test_evaluation_name_is_derived_unchanged_while_it_has_a_distinct_id(dataset_name):
    """Only a name that lands on the dataset's own id is rewritten, so anything short of
    that -- including names the id limit still truncates -- derives as it always did.
    """
    evaluation = Evaluation(dataset=Dataset(name=dataset_name, rows=dataset_rows))

    assert evaluation.name == f"{dataset_name}-evaluation"


def test_evaluation_name_is_rewritten_when_it_lands_on_the_dataset_id():
    """The suffix is what tells the two objects apart, so when truncation would cut it
    off the name carries a digest instead, one character under the limit.
    """
    evaluation = Evaluation(
        dataset=Dataset(name="d" * MAX_OBJECT_NAME_LENGTH, rows=dataset_rows)
    )

    assert evaluation.name == "d" * 60 + "_5b10_" + "d" * 61


def test_evaluation_name_is_rewritten_off_a_dataset_named_after_an_evaluation():
    """A dataset whose own name already ends in the suffix is the case that reserving
    room for the suffix would have left colliding.
    """
    evaluation = Evaluation(
        dataset=Dataset(name="x" * 117 + "-evaluation", rows=dataset_rows)
    )

    assert evaluation.name == "x" * 60 + "_4978_" + "x" * 50 + "-evaluation"


def test_evaluation_name_is_rewritten_off_a_dataset_id_the_digest_reproduces():
    """A digest is not a guarantee: this dataset name is one the truncation maps to
    itself. Staying a character under the limit is what separates the ids.
    """
    dataset_name = (
        "1" + "a" * 60 + "_f1c7_uation-evaluation-evaluation-evaluation"
        "-evaluation-evaluation"
    )

    evaluation = Evaluation(dataset=Dataset(name=dataset_name, rows=dataset_rows))

    assert evaluation.name == (
        "1" + "a" * 59 + "_43a2_uation-evaluation-evaluation-evaluation"
        "-evaluation-evaluation"
    )


def test_evaluation_name_is_derived_from_a_name_utf8_cannot_encode():
    """A name can carry a lone surrogate, which sanitizing drops, so rewriting one must
    not raise where publishing it did not.
    """
    evaluation = Evaluation(
        dataset=Dataset(name="\ud800" + "d" * MAX_OBJECT_NAME_LENGTH, rows=dataset_rows)
    )

    assert evaluation.name == "d" * 60 + "_5b10_" + "d" * 61


def test_evaluation_derived_name_does_not_collide_with_its_dataset(client):
    """Object names are truncated to the id limit, so a dataset name that already
    reaches it used to swallow the derived suffix and both objects landed on one id,
    which the server rejects (WB-30574).
    """
    dataset_name = "d" * MAX_OBJECT_NAME_LENGTH
    dataset = Dataset(name=dataset_name, rows=dataset_rows)
    evaluation = Evaluation(dataset=dataset)

    dataset_ref = weave.publish(dataset)
    evaluation_ref = weave.publish(evaluation)

    assert dataset_ref.name == dataset_name
    assert evaluation_ref.name == "d" * 60 + "_5b10_" + "d" * 61


@pytest.mark.parametrize(
    "scorer_name",
    ["my scorer", "my-scorer()*&^%$@#/", "my-scorer", "       my scorer     "],
)
@pytest.mark.asyncio
async def test_scorer_name_sanitization(scorer_name):
    class MyScorer(weave.Scorer):
        name: str

        @weave.op
        def score(self, target, model_output):
            return target == model_output

    evaluation = Evaluation(
        dataset=dataset_rows,
        scorers=[MyScorer(name=scorer_name)],
    )
    model = EvalModel()

    result = await evaluation.evaluate(model)
    assert result["my-scorer"] == {"true_count": 1, "true_fraction": 0.5}


@pytest.mark.asyncio
async def test_sync_eval_parallelism(weave_active):
    @weave.op
    def sync_op(a):
        time.sleep(1)
        return a

    @weave.op
    def score(output):
        return 1

    dataset = [
        {"a": 1},
        {"a": 2},
        {"a": 3},
        {"a": 4},
        {"a": 5},
        {"a": 6},
        {"a": 7},
        {"a": 8},
        {"a": 9},
        {"a": 10},
    ]

    # 10 rows, should complete in <8 seconds. if sync, 10+

    now = time.time()

    evaluation = Evaluation(dataset=dataset, scorers=[score])
    result = await evaluation.evaluate(sync_op)
    assert result == {
        "output": {"mean": 5.5},
        "score": {"mean": 1.0},
        "model_latency": {"mean": pytest.approx(1, abs=LATENCY_TOL)},
    }
    assert time.time() - now < (15 if sys.platform == "win32" else 8)


@pytest.mark.asyncio
async def test_evaluation_from_weaveobject_missing_evaluation_name(weave_active):
    dataset_rows = [{"input": "1 + 2", "target": 3}, {"input": "2**4", "target": 15}]
    dataset = Dataset(rows=dataset_rows)

    class EvalModel(Model):
        @weave.op
        async def predict(self, input) -> str:
            return eval(input)

    @weave.op
    def score(target, output):
        return target == output

    # Create and save an Evaluation object
    evaluation = Evaluation(
        dataset=dataset,
        scorers=[score],
        name="test-eval",
    )
    ref = weave.publish(evaluation)

    # To simulate it being an older object, we delete the evaluation_name attribute from
    # the gotten weave object.
    eval_obj = ref.get(objectify=False)
    del eval_obj._val.evaluation_name

    # We should still be able to load the Evaluation object even if this attr doesn't exist
    # and it should continue to work and produce expected results
    evaluation = Evaluation.from_obj(eval_obj)
    model = EvalModel()

    result = await evaluation.evaluate(model)
    assert result == expected_eval_result


@pytest.mark.asyncio
async def test_evaluate_table_lazy_iter(client, monkeypatch):
    """The intention of this test is to show that an evaluation harness
    lazily fetches rows from a table rather than eagerly fetching all
    rows up front.
    """
    monkeypatch.setattr(weave.trace.vals, "REMOTE_ITER_PAGE_SIZE", 4)

    dataset = Dataset(rows=[{"input": i} for i in range(10)])
    ref = weave.publish(dataset)
    dataset = ref.get()

    @weave.op
    async def model_predict(input) -> int:
        return input * 1

    @weave.op
    def score_simple(input, output):
        return input == output

    log = client.server.attribute_access_log
    assert [l for l in log if not l.startswith("_")] == [
        "get_feedback_processor",
        "get_feedback_processor",
        "table_create",
        "obj_create",
        "obj_read",
    ]
    client.server.attribute_access_log = []

    evaluation = Evaluation(
        dataset=dataset,
        scorers=[score_simple],
    )
    log = client.server.attribute_access_log
    assert [l for l in log if not l.startswith("_")] == []

    # Make sure we have deterministic results
    with patch.dict(os.environ, {"WEAVE_PARALLELISM": "1"}):
        result = await evaluation.evaluate(model_predict)
        assert result["output"] == {"mean": 4.5}
        assert result["score_simple"] == {"true_count": 10, "true_fraction": 1.0}

    log = client.server.attribute_access_log
    log = [l for l in log if not l.startswith("_")]

    # Make sure that the length was figured out deterministically
    assert "table_query_stats" in log

    counts_split_by_table_query = [0]
    for log_entry in log:
        if log_entry == "table_query":
            counts_split_by_table_query.append(0)
        else:
            counts_split_by_table_query[-1] += 1

    # Note: these exact numbers might change if we change the way eval traces work.
    # However, the key part is that we have basically X + 2 splits, with the middle X
    # being equal. We want to ensure that the table_query is not called in sequence,
    # but rather lazily after each batch.
    assert counts_split_by_table_query[0] <= 13
    # Note: if this test suite is ran in a different order, then the low level eval ops will already be saved
    # so the first count can be different.
    count = counts_split_by_table_query[0]
    assert counts_split_by_table_query == [count, 28, 28, 14 + 5], log


@pytest.mark.asyncio
async def test_evaluate_table_order(weave_active):
    """Test that evaluation results maintain the original order of the dataset
    when using a published dataset with images.
    """
    import random

    from PIL import Image

    def make_image(i):
        return Image.new(
            "RGB",
            (64, 64),
            (random.randint(0, 255), random.randint(0, 255), random.randint(0, 255)),
        )

    # Create a dataset with ordered values
    dataset_rows = [{"input": i, "target": i, "image": make_image(i)} for i in range(5)]
    dataset = Dataset(rows=dataset_rows)
    ref = weave.publish(dataset)
    dataset = ref.get()

    @weave.op
    async def model_predict(input) -> int:
        return input

    @weave.op
    def score_simple(input, output, target):
        return input == output == target

    evaluation = Evaluation(
        dataset=dataset,
        scorers=[score_simple],
    )

    # Get all prediction and score calls to verify order
    result = await evaluation.evaluate(model_predict)

    # Verify the overall results
    assert result["output"] == {"mean": 2}  # Average of 0-99
    assert result["score_simple"] == {"true_count": 5, "true_fraction": 1.0}

    # Get all prediction calls and verify order
    predict_and_score_calls = list(evaluation.predict_and_score.calls())
    assert len(predict_and_score_calls) == 5

    # Extract inputs and outputs to verify order
    inputs = [c.inputs["example"]["input"] for c in predict_and_score_calls]
    outputs = [c.output["output"] for c in predict_and_score_calls]

    # Verify inputs and outputs are in order 0-99
    assert inputs == list(range(5))
    assert outputs == list(range(5))

    # Verify scores are all True and in order
    scores = [c.output["scores"]["score_simple"] for c in predict_and_score_calls]
    assert all(scores)
    assert len(scores) == 5


@pytest.mark.asyncio
async def test_evaluate_with_pydantic_summary(weave_active):
    class MyScorerSummary(BaseModel):
        awesome: int

    class MyScorer(weave.Scorer):
        @weave.op
        def score(self, target, output):
            return target == output

        @weave.op
        def summarize(self, score_rows):
            return MyScorerSummary(awesome=3)

    evaluation = Evaluation(
        dataset=dataset_rows,
        scorers=[MyScorer()],
    )
    model = EvalModel()
    result = await evaluation.evaluate(model)
    assert result["MyScorer"].awesome == 3


@pytest.mark.asyncio
async def test_summary_counts_rows_the_model_failed_on(weave_active):
    """A row whose model raised reaches the aggregation as an empty dict, and counts."""

    @weave.op
    def sometimes_raises(input):
        if input == "boom":
            raise ValueError("boom")
        return 1

    @weave.op
    def dict_score(output):
        return {"correct": output == 1}

    evaluation = Evaluation(
        dataset=[{"input": "ok"}, {"input": "boom"}], scorers=[dict_score]
    )
    result = await evaluation.evaluate(sometimes_raises)
    assert result == {
        "output": {"mean": 1.0},
        "dict_score": {"correct": {"true_count": 1, "true_fraction": 0.5}},
        "model_latency": {"mean": pytest.approx(0, abs=LATENCY_TOL)},
    }


@pytest.mark.asyncio
async def test_scorer_exception_keeps_model_output_and_other_scores():
    @weave.op
    def model(q: str) -> dict:
        return {"answer": q.upper()}

    @weave.op
    def good_scorer(output: dict) -> dict:
        return {"valid": True}

    @weave.op
    def flaky_scorer(output: dict, q: str) -> dict:
        if q == "b":
            raise RuntimeError("judge rate limited")
        return {"score": 1.0}

    evaluation = Evaluation(
        dataset=[{"q": "a"}, {"q": "b"}], scorers=[good_scorer, flaky_scorer]
    )

    rows = list((await evaluation.get_eval_results(model)).rows)
    assert rows[1]["output"] == {"answer": "B"}
    assert "model_latency" in rows[1]
    assert rows[1]["scores"] == {"good_scorer": {"valid": True}, "flaky_scorer": {}}

    summary = await evaluation.evaluate(model)
    assert summary["good_scorer"]["valid"] == {"true_count": 2, "true_fraction": 1.0}
    assert summary["flaky_scorer"]["score"] == {"mean": 1.0}


@pytest.mark.asyncio
async def test_scorer_missing_output_param_still_raises():
    @weave.op
    def model(q: str) -> dict:
        return {"answer": q.upper()}

    @weave.op
    def scorer_without_output(q: str) -> dict:
        return {"valid": True}

    evaluation = Evaluation(dataset=[{"q": "a"}], scorers=[scorer_without_output])
    with pytest.raises(weave.trace.op.OpCallError):
        await evaluation.evaluate(model)


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [weave.trace.op.OpCallError, asyncio.CancelledError])
async def test_scorer_failure_does_not_wait_for_siblings(error):
    release = asyncio.Event()
    tasks = []

    @weave.op
    async def slow(output):
        tasks.append(asyncio.current_task())
        await release.wait()
        return True

    @weave.op
    async def fail(output):
        raise error("scorer failed")

    evaluation = Evaluation(dataset=dataset_rows[:1], scorers=[slow, fail])
    try:
        with pytest.raises(error):
            await asyncio.wait_for(evaluation.evaluate(EvalModel()), timeout=5)
    finally:
        release.set()
        await asyncio.gather(*tasks, return_exceptions=True)
