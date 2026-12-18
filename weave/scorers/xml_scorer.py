import xml.etree.ElementTree as ET
from typing import Any

import weave
from weave.flow.scorer import Scorer
from weave.trace.objectify import register_object


@register_object
class ValidXMLScorer(Scorer):
    """Score an XML string."""

    @weave.op
    def score(self, *, output: str | dict, **kwargs: Any) -> dict:
        if isinstance(output, dict):
            xml_string = output.get("output", "")
        else:
            xml_string = output

        try:
            ET.fromstring(xml_string)
        except (ET.ParseError, TypeError, UnicodeEncodeError):
            return {"xml_valid": False}
        else:
            return {"xml_valid": True}
