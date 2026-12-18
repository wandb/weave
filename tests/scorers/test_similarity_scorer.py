import json
import random
from types import SimpleNamespace

import pytest

import weave
from weave.scorers.default_models import OPENAI_DEFAULT_EMBEDDING_MODEL
from weave.scorers.similarity_scorer import (
    EmbeddingSimilarityScorer,
)


# mock the aembedding function
@pytest.fixture
def mock_aembedding(monkeypatch):
    async def _mock_aembedding(*args, **kwargs):
        class Response(weave.Model):
            data: list[dict]

        return Response(
            data=[
                {"embedding": [random.random() for _ in range(1024)]} for _ in range(2)
            ]
        )

    monkeypatch.setattr(
        "weave.scorers.similarity_scorer.EmbeddingSimilarityScorer._aembedding",
        _mock_aembedding,
    )


@pytest.fixture
def similarity_scorer(mock_aembedding):
    return EmbeddingSimilarityScorer(
        model_id=OPENAI_DEFAULT_EMBEDDING_MODEL,
        threshold=0.5,
    )


@pytest.mark.asyncio
async def test_similarity_scorer_score(similarity_scorer):
    output = "John's favorite cheese is cheddar."
    target = "John likes various types of cheese."
    similarity_scorer.threshold = 0.0
    result = await similarity_scorer.score(output=output, target=target)
    # TypedDict ensures type safety
    assert isinstance(result, dict)
    assert isinstance(result["similarity_score"], float)
    assert isinstance(result["is_similar"], bool)
    assert result["similarity_score"] > 0.0
    assert result["is_similar"] is True


@pytest.mark.asyncio
async def test_similarity_scorer_not_similar(similarity_scorer):
    output = "John's favorite cheese is cheddar."
    target = "John likes various types of cheese."
    similarity_scorer.threshold = 0.99
    result = await similarity_scorer.score(output=output, target=target)
    # TypedDict ensures type safety
    assert isinstance(result, dict)
    assert isinstance(result["similarity_score"], float)
    assert isinstance(result["is_similar"], bool)
    assert result["similarity_score"] < 0.99
    assert result["is_similar"] is False


@pytest.mark.asyncio
async def test_similarity_scorer_eval(similarity_scorer):
    dataset = [
        {"target": "John likes various types of cheese."},
        {"target": "Pepe likes various types of cheese."},
    ]

    @weave.op
    def model():
        return "John's favorite cheese is cheddar."

    evaluation = weave.Evaluation(
        dataset=dataset,
        scorers=[similarity_scorer],
    )
    result = await evaluation.evaluate(model)
    assert result["EmbeddingSimilarityScorer"]["similarity_score"]["mean"] > 0.0
    assert result["EmbeddingSimilarityScorer"]["is_similar"]["true_count"] == 2
    assert result["EmbeddingSimilarityScorer"]["is_similar"]["true_fraction"] == 1.0


@pytest.mark.asyncio
async def test_similarity_scorer_eval2(similarity_scorer):
    dataset = [
        {
            "input": "John likes various types of cheese.",
            "other_col": "John's favorite cheese is cheddar.",
        },
        {
            "input": "Pepe likes various types of cheese.",
            "other_col": "Pepe's favorite cheese is gouda.",
        },
    ]

    @weave.op
    def model(input):
        return "The person's favorite cheese is cheddar."

    similarity_scorer.column_map = {"target": "other_col"}

    evaluation = weave.Evaluation(
        dataset=dataset,
        scorers=[similarity_scorer],
    )
    result = await evaluation.evaluate(model)
    assert result["EmbeddingSimilarityScorer"]["similarity_score"]["mean"] > 0.0
    assert result["EmbeddingSimilarityScorer"]["is_similar"]["true_count"] == 2
    assert result["EmbeddingSimilarityScorer"]["is_similar"]["true_fraction"] == 1.0


@pytest.mark.parametrize(
    ("invalid_embedding", "invalid_component", "error"),
    [
        (None, None, None),
        (0, 0.0, "nonzero embeddings"),
        (1, 0.0, "nonzero embeddings"),
        (0, float("nan"), "finite embeddings"),
        (1, float("inf"), "finite embeddings"),
    ],
)
@pytest.mark.asyncio
async def test_similarity_scorer_requires_valid_embeddings(
    monkeypatch, invalid_embedding, invalid_component, error
):
    vectors = [[1.0, 0.0], [1.0, 0.0]]
    if invalid_embedding is not None:
        vectors[invalid_embedding] = [invalid_component, 0.0]

    async def aembedding(self, model_id, inputs):
        return SimpleNamespace(data=[{"embedding": vector} for vector in vectors])

    monkeypatch.setattr(EmbeddingSimilarityScorer, "_aembedding", aembedding)
    scorer = EmbeddingSimilarityScorer()

    if error is None:
        result = await scorer.score(output="output", target="target")
        assert json.loads(json.dumps(result, allow_nan=False)) == {
            "similarity_score": 1.0,
            "is_similar": True,
        }
    else:
        with pytest.raises(ValueError, match=error):
            await scorer.score(output="output", target="target")
