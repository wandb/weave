import json
from typing import Any, NoReturn

import weave
from weave.flow.scorer import Scorer
from weave.trace.objectify import register_object


def _reject_non_json_constant(token: str) -> NoReturn:
    raise ValueError(token)


@register_object
class ValidJSONScorer(Scorer):
    """Validate whether a string is valid JSON."""

    @weave.op
    def score(self, *, output: Any, **kwargs: Any) -> dict:
        try:
            json.loads(output, parse_constant=_reject_non_json_constant)
        except ValueError:
            return {"json_valid": False}
        else:
            return {"json_valid": True}
