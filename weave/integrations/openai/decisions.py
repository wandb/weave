"""Translate OpenAI Decisions into conversation messages without consuming iterators."""

from __future__ import annotations

import json
import os
from typing import Any

from opentelemetry.sdk.trace import SpanLimits

from weave.conversation import Message, TextPart, ToolCallPart, ToolCallResponsePart
from weave.conversation.conversation import get_current_conversation
from weave.conversation.conversation_otel import (
    _serialize_input_messages,
    _serialize_output_messages,
    _serialize_system_instructions,
)
from weave.trace.settings import should_redact_pii
from weave.utils.pii_redaction import redact_pii_string

OPERATION = "openai.decisions.create"
QUESTIONS = "openai.decisions.questions"


def capture_content() -> bool:
    """Honor both the conversation and the GenAI capture setting."""
    if os.getenv(
        "OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT", ""
    ).strip().lower() in {"false", "0", "no", "off"}:
        return False
    conversation = get_current_conversation()
    return conversation is None or conversation.include_content


def _plain(value: Any) -> bool:
    # Only traverse built-in containers. Even inspecting an arbitrary iterable can consume it.
    if type(value) in {list, tuple}:
        return all(_plain(item) for item in value)
    if type(value) is dict:
        return all(type(k) is str and _plain(v) for k, v in value.items())
    return value is None or type(value) in {str, bool, int, float}


def _questions(value: Any, limit: int) -> str | None:
    if type(value) not in {list, tuple} or not _plain(value):
        return None
    for question in value:
        if type(question) is not dict or question.get("type") not in {
            "predicate",
            "choice",
            "score",
        }:
            return None
        if question.keys() - {"type", "name", "instructions", "choices", "levels"}:
            return None
        instructions = question.get("instructions")
        if not isinstance(instructions, str) and not (
            isinstance(instructions, (list, tuple))
            and all(
                isinstance(part, dict)
                and part.keys() == {"type", "text"}
                and part["type"] == "input_text"
                and isinstance(part["text"], str)
                for part in instructions
            )
        ):
            return None
        for key, field in (("choices", "value"), ("levels", "label")):
            for item in question.get(key, []):
                if not isinstance(item, dict) or item.keys() - {field, "description"}:
                    return None
                if type(item.get(field)) not in {str, bool} or not isinstance(
                    item.get("description", ""), str
                ):
                    return None
        if not isinstance(question.get("name", ""), str):
            return None
    # The trace server measures the array after re-encoding with Python's JSON defaults.
    encoded = json.dumps(value, allow_nan=False)
    if should_redact_pii():
        encoded = json.dumps(json.loads(redact_pii_string(encoded)))
    return encoded if len(encoded) <= min(limit, 262_144) else None


def _texts(content: Any) -> list[str]:
    if isinstance(content, str):
        return [content]
    texts = []
    for part in content:
        kind = part.get("type")
        if kind in {"input_text", "output_text"}:
            texts.append(part["text"])
        elif kind == "refusal":
            texts.append(part["refusal"])
        elif kind == "input_json":
            texts.append(json.dumps(part["data"], allow_nan=False))
    return texts


def _history(value: Any) -> tuple[list[Message], list[str]]:
    if isinstance(value, str):
        return [Message(role="user", content=value)], []
    messages: list[Message] = []
    instructions: list[str] = []
    for item in value:
        kind = item.get("type", "message")
        role = item.get("role")
        if kind == "message":
            texts = _texts(item["content"])
            if role in {"system", "developer"}:
                instructions.extend(texts)
            elif role in {"user", "assistant"} and texts:
                messages.append(
                    Message(role=role, parts=[TextPart(content=t) for t in texts])
                )
        elif kind in {"function_call", "custom_tool_call"}:
            arguments = item["arguments" if kind == "function_call" else "input"]
            messages.append(
                Message(
                    role="assistant",
                    parts=[
                        ToolCallPart(
                            id=item["call_id"], name=item["name"], arguments=arguments
                        )
                    ],
                )
            )
        elif kind in {"function_call_output", "custom_tool_call_output"}:
            texts = _texts(item["output"])
            if texts:
                messages.append(
                    Message(
                        role="tool",
                        parts=[
                            ToolCallResponsePart(
                                id=item["call_id"], response="".join(texts)
                            )
                        ],
                    )
                )
    return messages, instructions


def request(
    kwargs: dict[str, Any], capture: bool
) -> tuple[str, list[Message], list[str], dict[str, str]]:
    """Read only fields sent by the Decisions endpoint."""
    extra = kwargs.get("extra_body")
    if extra is not None and type(extra) is not dict:
        return "", [], [], {}
    body = extra or {}
    model = body.get("model", kwargs.get("model"))
    model = model if type(model) is str else ""
    messages: list[Message] = []
    instructions: list[str] = []
    attrs = {}
    if capture:
        limit = SpanLimits().max_span_attribute_length
        try:
            value = body.get("input", kwargs.get("input"))
            if _plain(value):
                messages, instructions = _history(value)
                if limit is not None:
                    if len(_serialize_input_messages(messages) or "") > limit:
                        messages = []
                    if len(_serialize_system_instructions(instructions) or "") > limit:
                        instructions = []
        except Exception:
            messages, instructions = [], []
        try:
            questions = _questions(
                body.get("questions", kwargs.get("questions")),
                limit if limit is not None else 262_144,
            )
            if questions is not None:
                attrs[QUESTIONS] = questions
        except Exception:
            pass
    return model, messages, instructions, attrs


def output(result: Any) -> list[Message]:
    """Keep one entry per answer, including unnamed refusals."""
    try:
        answers = [
            answer.model_dump(
                exclude_unset=True,
                include={
                    "type": True,
                    "name": True,
                    "choice": True,
                    "score": True,
                    "confidence": True,
                    "probability": True,
                    "probabilities": {"__all__": {"value", "label", "probability"}},
                },
            )
            for answer in result.answers
        ]
        messages = [
            Message(role="assistant", content=json.dumps(answers, allow_nan=False))
        ]
        limit = SpanLimits().max_span_attribute_length
        if limit is None or len(_serialize_output_messages(messages) or "") <= limit:
            return messages
    except Exception:
        pass
    return []
