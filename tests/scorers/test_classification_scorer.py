import pytest

from weave.scorers.classification_scorer import MultiTaskBinaryClassificationF1


@pytest.mark.parametrize("model_output", [None, {}, {"other": True}, {"label": None}])
def test_missing_prediction_counts_as_negative(model_output):
    scorer = MultiTaskBinaryClassificationF1(class_names=["label"])
    missing_negative = scorer.score(target={"label": False}, model_output=model_output)
    true_positive = scorer.score(target={"label": True}, model_output={"label": True})

    assert missing_negative == {"label": {"correct": True, "negative": True}}
    assert scorer.summarize([true_positive, missing_negative]) == {
        "label": {"f1": 1.0, "precision": 1.0, "recall": 1.0}
    }

    missing_positive = scorer.score(target={"label": True}, model_output=model_output)
    assert missing_positive == {"label": {"correct": False, "negative": True}}
