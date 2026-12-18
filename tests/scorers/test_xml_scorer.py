import pytest

from weave.scorers.xml_scorer import ValidXMLScorer


@pytest.mark.parametrize(
    ("output", "expected"),
    [
        ("<answer>42</answer>", True),
        ({"output": "<answer>42</answer>"}, True),
        ({"output": "<answer>"}, False),
        ({"output": "<answer>\ud800</answer>"}, False),
        ({}, False),
        ({"output": None}, False),
        ({"output": 42}, False),
        ({"output": {"answer": 42}}, False),
    ],
)
def test_valid_xml_scorer_handles_structured_outputs(output, expected):
    assert ValidXMLScorer().score(output=output) == {"xml_valid": expected}
