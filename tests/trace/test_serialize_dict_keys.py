from enum import Enum
from unittest.mock import MagicMock

from weave.trace.serialization.serialize import _encode_dict_key, to_json


class _Color(Enum):
    RED = "red"


class _CustomKey:
    def __init__(self, label: str) -> None:
        self.label = label

    def __str__(self) -> str:
        return f"custom:{self.label}"


def test_encode_dict_key_variants():
    assert _encode_dict_key("plain") == "plain"
    assert _encode_dict_key(42) == 42
    assert _encode_dict_key(None) is None
    assert _encode_dict_key(_Color.RED) is _Color.RED

    custom = _CustomKey("abc")
    assert _encode_dict_key(custom) == repr(custom)
    assert _encode_dict_key((custom, "x")) == (repr(custom), "x")


def test_to_json_encodes_non_primitive_dict_keys():
    client = MagicMock()
    custom = _CustomKey("k1")
    obj = {custom: 123, "k2": "v2"}
    encoded = to_json(obj, "proj", client, use_dictify=False)
    assert encoded == {repr(custom): 123, "k2": "v2"}
