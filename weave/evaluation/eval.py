import asyncio
import json
import logging
import traceback
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime
from itertools import chain, repeat
from typing import Any, Literal

from pydantic import PrivateAttr
from typing_extensions import Self

from weave.dataset.dataset import Dataset
from weave.evaluation.eval_meta import EVAL_META_KEY, EvalMeta
from weave.flow import util
from weave.flow.casting import DatasetLike, ScorerLike
from weave.flow.model import (
    ApplyModelError,
    Model,
    PreprocessModelInput,
    apply_model_async,
)
from weave.flow.scorer import (
    Scorer,
    _has_oldstyle_scorers,
    auto_summarize,
    get_scorer_attributes,
)
from weave.flow.util import make_memorable_name, transpose
from weave.integrations.integration_utilities import _uniquely_truncate_str
from weave.object.obj import Object
from weave.trace import constants
from weave.trace.api import attributes
from weave.trace.call import Call, CallsIter
from weave.trace.context import call_context
from weave.trace.context.weave_client_context import require_weave_client
from weave.trace.env import get_weave_parallelism
from weave.trace.objectify import maybe_objectify, register_object
from weave.trace.op import OpCallError, as_op, is_op, op
from weave.trace.op_protocol import CallDisplayNameFunc, Op
from weave.trace.refs import ObjectRef
from weave.trace.table import Table
from weave.trace.vals import WeaveObject
from weave.trace.weave_client import get_ref, sanitize_object_name
from weave.utils.project_id import from_project_id

logger = logging.getLogger(__name__)

INVALID_MODEL_ERROR = (
    "`Evaluation.evaluate` requires a `Model` or `Op` instance as the `model` argument. "
    + "If you are using a function, wrap it with `weave.op` to create an `Op` instance."
)


# Tracks the active predict_and_score call for the imperative eval path
# (e.g. EvaluationLogger). In the declarative path (e.g. Evaluation.evaluate),
# predict_and_score is a real @op on the call stack, so a stack walk suffices.
# In the imperative path, ScoreLogger.__enter__ explicitly sets this ContextVar
# because predict_and_score is not on the call stack.
_current_eval_predict_and_score_call: ContextVar[Call | None] = ContextVar(
    "current_eval_predict_and_score_call", default=None
)


@dataclass(frozen=True, slots=True)
class EvalSpanContext:
    """Eval metadata available to OTel span processors during predictions."""

    predict_and_score_call: Call
    evaluate_call: Call | None = None
    eval_kind: str | None = None
    row_digest: str | None = None
    example_id: str | None = None
    trial_index: int | None = None
    evaluation_name: str | None = None


_current_eval_span_context: ContextVar[EvalSpanContext | None] = ContextVar(
    "current_eval_span_context", default=None
)


@contextmanager
def _active_eval_prediction_context(
    call: Call | None,
    span_context: EvalSpanContext | None = None,
) -> Iterator[None]:
    """Set active eval prediction metadata for the duration of a block.

    This needs to be explicitly set in the imperative path because the EvaluationLogger
    creates synthetic ops, so there is no call stack to walk to find the actual
    predict_and_score call. ``span_context`` carries the richer eval metadata
    needed by OTel span processors.
    """
    if call is None:
        yield
        return

    call_token = _current_eval_predict_and_score_call.set(call)
    span_context_token = _current_eval_span_context.set(
        span_context or EvalSpanContext(predict_and_score_call=call)
    )
    try:
        yield
    finally:
        _current_eval_span_context.reset(span_context_token)
        _current_eval_predict_and_score_call.reset(call_token)


def _find_call_on_stack(op_names: str | tuple[str, ...]) -> Call | None:
    """Walk the weave call stack (bottom-up) to find the first call matching op_names.

    Client-side calls use public refs (weave:///entity/project/op/Name:digest),
    so we compare against func_name which extracts the short name from the URI.
    """
    if isinstance(op_names, str):
        op_names = (op_names,)
    for call in reversed(call_context.get_call_stack()):
        if call.func_name in op_names:
            return call
    return None


def _find_current_predict_and_score_call() -> Call | None:
    """Walk the weave call stack to find an active predict_and_score call."""
    return _find_call_on_stack(constants.EVALUATION_RUN_PREDICTION_AND_SCORE_OP_NAMES)


def _find_current_evaluate_call() -> Call | None:
    """Walk the weave call stack to find an active Evaluation.evaluate call."""
    return _find_call_on_stack(constants.EVALUATION_RUN_OP_NAME)


def default_evaluation_display_name(call: Call) -> str:
    date = datetime.now().strftime("%Y-%m-%d")
    unique_name = make_memorable_name()
    return f"eval-{date}-{unique_name}"


class EvaluationResults(Object):
    rows: Table


@register_object
class Evaluation(Object):
    """Sets up an evaluation which includes a set of scorers and a dataset.

    Calling evaluation.evaluate(model) will pass in rows from a dataset into a model matching
        the names of the columns of the dataset to the argument names in model.predict.

    Then it will call all of the scorers and save the results in weave.

    If you want to preprocess the rows from the dataset you can pass in a function
    to preprocess_model_input.

    Examples:
    ```python
    # Collect your examples
    examples = [
        {"question": "What is the capital of France?", "expected": "Paris"},
        {"question": "Who wrote 'To Kill a Mockingbird'?", "expected": "Harper Lee"},
        {"question": "What is the square root of 64?", "expected": "8"},
    ]

    # Define any custom scoring function
    @weave.op
    def match_score1(expected: str, model_output: dict) -> dict:
        # Here is where you'd define the logic to score the model output
        return {'match': expected == model_output['generated_text']}

    @weave.op
    def function_to_evaluate(question: str):
        # here's where you would add your LLM call and return the output
        return  {'generated_text': 'Paris'}

    # Score your examples using scoring functions
    evaluation = Evaluation(
        dataset=examples, scorers=[match_score1]
    )

    # Start tracking the evaluation
    weave.init('intro-example')
    # Run the evaluation
    asyncio.run(evaluation.evaluate(function_to_evaluate))
    ```
    """

    dataset: DatasetLike
    scorers: list[ScorerLike] | None = None
    preprocess_model_input: PreprocessModelInput | None = None
    trials: int = 1

    metadata: dict[str, Any] | None = None

    # Custom evaluation name for display in the UI.  This is the same API as passing a
    # custom `call_display_name` to `weave.op` (see that for more details).
    evaluation_name: str | CallDisplayNameFunc | None = None

    # internal attr to track whether to use the new `output` or old `model_output` key for outputs
    _output_key: Literal["output", "model_output"] = PrivateAttr("output")

    @classmethod
    def from_obj(cls, obj: WeaveObject) -> Self:
        field_values = {}
        for field_name in cls.model_fields:
            if hasattr(obj, field_name):
                field_values[field_name] = getattr(obj, field_name)

        # Start mega-hack
        # This is a very bad hack. Our deserialization/portability logic
        # is totally broken. It will require a complete re-write of our
        # deserialization layer to fix. The specific issue is that our
        # deserialization code does not recursively deserialize custom objects
        # (in this case scorers) and therefore needs to be done manually.
        # In the meantime, this is such a common pattern, that I am going to
        # fix it here. If you are a future dev and you actually fix the
        # serialization stuff, that may or may not break this. That is OK!
        # please feel free to remove this as we have tests that validate the
        # end-user experience.
        if orig_scorers := field_values.get("scorers"):
            from weave import scorers as weave_scorers

            assert weave_scorers
            scorers = []
            for scorer in orig_scorers:
                maybe_objectified_scorer = (
                    maybe_objectify(scorer)
                    if isinstance(scorer, WeaveObject)
                    else scorer
                )
                scorers.append(maybe_objectified_scorer)
            field_values["scorers"] = scorers
        # End mega-hack

        if not field_values.get("ref"):
            entity, project = from_project_id(obj.project_id)
            field_values["ref"] = ObjectRef(
                entity=entity,
                project=project,
                name=obj.object_id,
                _digest=obj.digest,
            )

        return cls(**field_values)

    def model_post_init(self, context: Any, /) -> None:
        # Determine output key based on scorer types
        scorers = self.scorers or []
        if _has_oldstyle_scorers(scorers):
            self._output_key = "model_output"
            util.warn_once(
                logger,
                "Using 'model_output' key for compatibility with older scorers. Please update scorers to use 'output' parameter.",
            )

        if self.evaluation_name:
            eval_op = as_op(self.evaluate)
            eval_op.call_display_name = self.evaluation_name

        if self.name is None and self.dataset.name is not None:
            derived_name = f"{self.dataset.name}-evaluation"
            derived_id = sanitize_object_name(derived_name)
            # An id at the limit may be the dataset's own, which the server rejects
            # (WB-30574); one character under the limit cannot be.
            if len(derived_id) == constants.MAX_OBJECT_NAME_LENGTH and derived_id == (
                sanitize_object_name(self.dataset.name)
            ):
                derived_name = _uniquely_truncate_str(
                    derived_id, constants.MAX_OBJECT_NAME_LENGTH - 1
                )
            self.name = derived_name

    @op
    async def predict_and_score(self, model: Op | Model, example: dict) -> dict:
        apply_model_result = await apply_model_async(
            model, example, self.preprocess_model_input
        )

        if isinstance(apply_model_result, ApplyModelError):
            return {
                self._output_key: None,
                "scores": {},
                "model_latency": apply_model_result.model_latency,
            }

        model_output = apply_model_result.model_output
        model_call = apply_model_result.model_call
        model_latency = apply_model_result.model_latency

        scores = {}
        if scorers := self.scorers:
            # Run all scorer calls in parallel. An ordinary exception from one
            # scorer is returned as that scorer's result, so the row keeps its
            # model output and the other scorers' results. OpCallError and
            # cancellation still propagate right away.
            async def apply_one(scorer: ScorerLike) -> Any:
                try:
                    return await model_call.apply_scorer(scorer, example)
                except OpCallError:
                    raise
                except Exception as exc:
                    return exc

            apply_scorer_results = await asyncio.gather(
                *(apply_one(scorer) for scorer in scorers)
            )

            # Process results and build scores dict
            for scorer, apply_scorer_result in zip(
                scorers, apply_scorer_results, strict=False
            ):
                scorer_attributes = get_scorer_attributes(scorer)
                scorer_name = scorer_attributes.scorer_name
                if isinstance(apply_scorer_result, Exception):
                    logger.info("Scorer %s failed", scorer_name)
                    traceback.print_exception(apply_scorer_result)
                    # Same empty dict a failed row gets, but only for this scorer.
                    scores[scorer_name] = {}
                    continue
                scores[scorer_name] = apply_scorer_result.result

        return {
            self._output_key: model_output,
            "scores": scores,
            "model_latency": model_latency,
        }

    @op
    async def summarize(self, eval_table: EvaluationResults) -> dict:
        eval_table_rows = list(eval_table.rows)
        cols = transpose(eval_table_rows)
        summary = {}

        for name, vals in cols.items():
            if name == "scores":
                if scorers := self.scorers:
                    for scorer in scorers:
                        scorer_attributes = get_scorer_attributes(scorer)
                        scorer_name = scorer_attributes.scorer_name
                        summarize_fn = scorer_attributes.summarize_fn
                        scorer_stats = transpose(vals)
                        score_table = scorer_stats[scorer_name]
                        scored = summarize_fn(score_table)
                        summary[scorer_name] = scored
            else:
                model_output_summary = auto_summarize(vals)
                if model_output_summary:
                    summary[name] = model_output_summary
        return summary

    async def get_eval_results(self, model: Op | Model) -> EvaluationResults:
        if not is_valid_model(model):
            raise ValueError(INVALID_MODEL_ERROR)
        eval_rows: list[tuple[int, dict]] = []

        async def eval_example(example: dict) -> dict:
            try:
                eval_row = await self.predict_and_score(model, example)
            except OpCallError:
                raise
            except Exception:
                logger.info("Predict and score failed")
                traceback.print_exc()
                return {self._output_key: None, "scores": {}}
            return eval_row

        n_complete = 0
        dataset = self.dataset
        rows = dataset.rows
        num_rows = len(rows) * self.trials

        trial_rows = chain.from_iterable(repeat(rows, self.trials))
        async for index, _example, eval_row in util.async_foreach(
            trial_rows, eval_example, get_weave_parallelism()
        ):
            n_complete += 1
            logger.info("Evaluated %s of %s examples", n_complete, num_rows)
            normalized_eval_row: dict[str, Any]
            if eval_row is None:
                normalized_eval_row = {self._output_key: None, "scores": {}}
            else:
                normalized_eval_row = dict(eval_row)

            raw_scores = normalized_eval_row.get("scores")
            scores: dict[str, Any]
            if isinstance(raw_scores, dict):
                scores = raw_scores
            else:
                scores = {}
            normalized_eval_row["scores"] = scores

            if self.scorers:
                for scorer in self.scorers:
                    scorer_attributes = get_scorer_attributes(scorer)
                    scorer_name = scorer_attributes.scorer_name
                    if scorer_name not in scores:
                        scores[scorer_name] = {}
            eval_rows.append((index, normalized_eval_row))
        eval_rows.sort(key=lambda x: x[0])
        table_rows = [eval_row for _, eval_row in eval_rows]
        return EvaluationResults(rows=Table(table_rows))

    @op(call_display_name=default_evaluation_display_name, eager_call_start=True)
    async def evaluate(self, model: Op | Model) -> dict:
        # Tag every eval child call (mirrors the imperative path); merge into any
        # existing _weave_eval_meta (e.g. evaluate_model_worker), don't overwrite.
        prev_eval_meta = call_context.call_attributes.get().get(EVAL_META_KEY, {})
        declarative_meta: EvalMeta = {"declarative": True}
        with attributes({EVAL_META_KEY: {**prev_eval_meta, **declarative_meta}}):
            eval_results = await self.get_eval_results(model)
            summary = await self.summarize(eval_results)

        summary_str = _safe_summarize_to_str(summary)
        if summary_str:
            logger.info("Evaluation summary %s", summary_str)

        return summary

    def get_evaluate_calls(self) -> CallsIter:
        """Retrieve all evaluation calls that used this Evaluation object.

        Note that this returns a CallsIter instead of a single call because it's
        possible to have multiple evaluation calls for a single evaluation (e.g.
        if you run the same evaluation multiple times).

        Returns:
            CallsIter: An iterator over Call objects representing evaluation runs.

        Raises:
            ValueError: If the evaluation has no ref (hasn't been saved/run yet).

        Examples:
            ```python
            evaluation = Evaluation(dataset=examples, scorers=[scorer])
            await evaluation.evaluate(model)  # Run evaluation first
            calls = evaluation.get_evaluate_calls()
            for call in calls:
                print(f"Evaluation run: {call.id} at {call.started_at}")
            ```
        """
        client = require_weave_client()

        if not self.ref:
            raise ValueError("Evaluation has no ref, please run the evaluation first!")

        evaluate_op_name = "Evaluation.evaluate"
        eval_op_ref = f"weave:///{client.project_id}/op/{evaluate_op_name}:*"
        return client.get_calls(
            filter={
                "input_refs": [self.ref.uri],
                "op_names": [eval_op_ref],
            },
        )

    def get_score_calls(self) -> dict[str, list[Call]]:
        """Retrieve scorer calls for each evaluation run, grouped by trace ID.

        Returns:
            dict[str, list[Call]]: A dictionary mapping trace IDs to lists of scorer Call objects.
                Each trace ID represents one evaluation run, and the list contains all scorer
                calls executed during that run.

        Examples:
            ```python
            evaluation = Evaluation(dataset=examples, scorers=[accuracy_scorer, f1_scorer])
            await evaluation.evaluate(model)
            score_calls = evaluation.get_score_calls()
            for trace_id, calls in score_calls.items():
                print(f"Trace {trace_id}: {len(calls)} scorer calls")
                for call in calls:
                    scorer_name = call.summary.get("weave", {}).get("trace_name")
                    print(f"  Scorer: {scorer_name}, Output: {call.output}")
            ```
        """
        d = {}
        client = require_weave_client()
        for evaluate_call in self.get_evaluate_calls():
            descendents = list(
                client.get_calls(filter={"trace_ids": [evaluate_call.trace_id]})
            )
            summary_call = list(descendents)[-1]
            scorer_names = {
                k for k in summary_call.output if k not in {"output", "model_latency"}
            }
            score_calls = [
                call
                for call in descendents
                if call.summary.get("weave", {}).get("trace_name") in scorer_names
            ]
            d[evaluate_call.trace_id] = score_calls

        return d

    def get_scores(self) -> dict[str, dict[str, list[Any]]]:
        """Extract and organize scorer outputs from evaluation runs.

        Returns:
            dict[str, dict[str, list[Any]]]: A nested dictionary structure where:
                - First level keys are trace IDs (evaluation runs)
                - Second level keys are scorer names
                - Values are lists of scorer outputs for that run and scorer

        Examples:
            ```python
            evaluation = Evaluation(dataset=examples, scorers=[accuracy_scorer, f1_scorer])
            await evaluation.evaluate(model)
            scores = evaluation.get_scores()
            # Access scores by trace and scorer
            for trace_id, trace_scores in scores.items():
                    print(f"Evaluation run {trace_id}:")
                    for scorer_name, outputs in trace_scores.items():
                        print(f"  {scorer_name}: {outputs}")
            ```

            Expected output:

            ```
            {
                "trace_123": {
                "accuracy_scorer": [{"accuracy": 0.85}],
                "f1_scorer": [{"f1": 0.78}]
                }
            }
            ```
        """
        score_calls = self.get_score_calls()
        d: dict[str, dict[str, list[Any]]] = {}
        for trace_id, calls in score_calls.items():
            d[trace_id] = {}
            for call in calls:
                if call.summary is None:
                    continue
                scorer_name = call.summary.get("weave", {}).get("trace_name")
                if scorer_name not in d[trace_id]:
                    d[trace_id][scorer_name] = []
                d[trace_id][scorer_name].append(call.output)
        return d


def _safe_summarize_to_str(summary: dict) -> str:
    summary_str = ""
    try:
        summary_str = json.dumps(summary, indent=2)
    except Exception:
        try:
            summary_str = str(summary)
        except Exception:
            pass
    return summary_str


def evaluate(
    dataset: Dataset | list,
    model: Op | Model,
    scorers: list[Callable | Scorer] | None = None,
    preprocess_model_input: PreprocessModelInput | None = None,
) -> dict:
    eval = Evaluation(
        dataset=dataset, scorers=scorers, preprocess_model_input=preprocess_model_input
    )
    return asyncio.run(eval.evaluate(model))


def is_valid_model(model: Any) -> bool:
    return (
        # Model instances are supported
        isinstance(model, Model)
        # Ops are supported
        or is_op(model)
        # Saved Models (Objects with predict) are supported
        or (
            get_ref(model) is not None
            and isinstance(model, WeaveObject)
            and hasattr(model, "predict")
            and is_op(model.predict)
        )
    )
