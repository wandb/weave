import pytest

from weave.scorers import ValidJSONScorer


@pytest.mark.parametrize(
    ("output", "expected_result"),
    [
        ('{"city": "San Francisco", "country": "USA"}', True),
        ('{"city": "San Francisco", "country": "USA"', False),
        ("Just a plain string.", False),
        ("[1, 2, 3, 4, 5]", True),
        ('{"person": {"name": "John", "age": 30}, "city": "New York"}', True),
        ("{}", True),
        ("[]", True),
        ("NaN", False),
        ('{"score": Infinity}', False),
        ("[0, -Infinity]", False),
        ('{"score": "NaN", "number": 1e400, "fallback": null}', True),
    ],
)
def test_json_scorer(output, expected_result):
    scorer = ValidJSONScorer()
    result = scorer.score(output=output)
    assert result["json_valid"] is expected_result
