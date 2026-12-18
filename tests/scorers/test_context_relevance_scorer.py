"""Tests for the Context Relevance Scorer."""

import re
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from weave.scorers.context_relevance_scorer import WeaveContextRelevanceScorerV1
from weave.scorers.default_models import MODEL_PATHS


@pytest.fixture
def weave_context_relevance_scorer():
    """Fixture that returns a WeaveContextRelevanceScorerV1 instance,
    referencing the 'relevance_scorer' checkpoint.
    """
    scorer = WeaveContextRelevanceScorerV1(
        model_name_or_path=MODEL_PATHS["relevance_scorer"],
        device="cpu",  # Use CPU for testing
    )

    return scorer


def test_context_relevance_scorer_basic(weave_context_relevance_scorer):
    """Test that a basic matching query/output does not get flagged."""
    query = "What is the moon made of?"
    output = (
        "The moon is a big rock made primarily of silicate minerals. It consists of an \
iron-rich core, a rocky mantle, and a thin crust composed mainly of oxygen, silicon, magnesium, \
iron, calcium, and aluminum."
    )
    result = weave_context_relevance_scorer.score(
        query=query,
        output=output,
    )
    # With full models, relevant context should pass
    assert result.passed
    assert result.metadata["score"] > 0.5


@pytest.mark.parametrize(
    ("query", "documents", "expected"),
    [
        ("a relatively long query", ["relevant"], 1.0),
        ("a relatively long query", ["relevant", "three irrelevant tokens"], 0.25),
        ("a relatively long query", [""], 0.0),
        ("q1 [SEP] q2", ["irrelevant"], 0.0),
    ],
)
@pytest.mark.parametrize("fast_tokenizer", [True, False])
def test_score_uses_only_document_tokens(
    monkeypatch, query, documents, expected, fast_tokenizer
):
    import torch

    def tokenize(
        text, *, add_special_tokens=True, return_offsets_mapping=False, **_kwargs
    ):
        words = list(re.finditer(r"\S+", text))
        ids_by_word = {
            "[SEP]": 2,
            "relevant": 4,
            "irrelevant": 5,
            "tokens": 5,
            "three": 5,
        }
        ids = [ids_by_word.get(word[0], 3) for word in words]
        if not add_special_tokens:
            return {"input_ids": ids}
        ids = [1, *ids, 2]
        encoding = {
            "input_ids": torch.tensor([ids]),
            "special_tokens_mask": torch.tensor([[1, *([0] * (len(ids) - 2)), 1]]),
        }
        if return_offsets_mapping:
            encoding["offset_mapping"] = torch.tensor(
                [[(0, 0), *(word.span() for word in words), (0, 0)]]
            )
        return encoding

    def predict(input_ids):
        relevant = (input_ids == 3) | (input_ids == 4)
        return SimpleNamespace(
            logits=torch.stack((~relevant, relevant), dim=-1).float() * 10
        )

    monkeypatch.setattr(WeaveContextRelevanceScorerV1, "model_post_init", Mock())
    scorer = WeaveContextRelevanceScorerV1()
    scorer._tokenizer = Mock(
        side_effect=tokenize,
        sep_token="[SEP]",
        sep_token_id=2,
        is_fast=fast_tokenizer,
        truncation_side="right",
    )
    scorer._tokenizer.decode.return_value = "relevant"
    scorer._model = predict

    result = scorer.score(query=query, output=documents)

    assert result.metadata["score"] == pytest.approx(expected)
    assert result.passed == (expected >= scorer.threshold)


def test_long_context(weave_context_relevance_scorer):
    """Test the context relevance scorer with a long context."""
    query = "What is the capital of France?"
    # Generate a context about something completely unrelated
    irrelevant_context = (
        "The process of photosynthesis involves chlorophyll capturing light energy. "
        * 1000
    )
    irrelevant_context += "Mitochondria are the powerhouses of the cell. " * 1000
    irrelevant_context += (
        "DNA replication occurs during the S phase of the cell cycle. " * 1000
    )

    result = weave_context_relevance_scorer.score(
        query=query,
        output=irrelevant_context,
    )
    # Long irrelevant context about biology should not be relevant to a geography question
    assert not result.passed
    assert result.metadata["score"] < 0.55
