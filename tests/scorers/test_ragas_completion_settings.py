from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from weave.scorers import ContextEntityRecallScorer, ContextRelevancyScorer


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("scorer_cls", "response", "expected_calls"),
    [
        (ContextEntityRecallScorer, '{"entities": ["Paris"]}', 2),
        (ContextRelevancyScorer, '{"reasoning": "Relevant", "relevancy_score": 1}', 1),
    ],
)
async def test_ragas_scorer_forwards_completion_settings(
    monkeypatch, scorer_cls, response, expected_calls
):
    complete = AsyncMock(
        return_value=SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content=response))]
        )
    )
    monkeypatch.setattr(scorer_cls, "_acompletion", complete)
    scorer = scorer_cls(temperature=0.2, max_tokens=127)

    await scorer.score(output="Paris", context="Paris is the capital of France.")

    assert complete.await_count == expected_calls
    for call in complete.await_args_list:
        assert (
            call.kwargs.get("temperature"),
            call.kwargs.get("max_tokens"),
        ) == (0.2, 127)
