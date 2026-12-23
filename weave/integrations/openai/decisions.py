"""Translate OpenAI Decisions into conversation messages without consuming iterators."""

from __future__ import annotations

import json
import os
from typing import Any

from weave.conversation import Message, TextPart, ToolCallPart, ToolCallResponsePart
from weave.conversation.conversation import get_current_conversation
from weave.conversation.conversation_otel import (
    _serialize_input_messages,
    _serialize_output_messages,
    _serialize_system_instructions,
)
from weave.trace.settings import should_redact_pii
from weave.utils import pii_redaction
from weave.utils.sanitize import REDACTED_VALUE, should_redact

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


def _decisions_json(value: Any) -> str:
    if should_redact_pii():
        # Normalize nested tuples to lists before the redactor walks the values.
        value = pii_redaction.redact_pii(json.loads(json.dumps(value, allow_nan=False)))
    return json.dumps(value, allow_nan=False)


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
        for kind, key, field in (
            ("choice", "choices", "value"),
            ("score", "levels", "label"),
        ):
            if (key in question) != (question["type"] == kind):
                return None
            options = question.get(key, ())
            if not isinstance(options, (list, tuple)):
                return None
            for item in options:
                if not isinstance(item, dict) or item.keys() - {field, "description"}:
                    return None
                if not (
                    isinstance(item.get(field), str)
                    or (field == "value" and isinstance(item.get(field), bool))
                ) or not isinstance(item.get("description", ""), str):
                    return None
        if not isinstance(question.get("name", ""), str):
            return None
    # The trace server measures the array after re-encoding with Python's JSON defaults.
    encoded = _decisions_json(value)
    return encoded if len(encoded) <= min(limit, 262_144) else None


def _redact_input_json(value: Any) -> Any:
    if isinstance(value, (list, tuple)):
        return [_redact_input_json(item) for item in value]
    if isinstance(value, dict):
        result = {}
        for key, item in value.items():
            name = key.lower().replace("-", "").replace("_", "")
            if (
                should_redact(key)
                or name
                in {
                    "authheaders",
                    "authorization",
                    "password",
                    "accesstoken",
                    "clientsecret",
                    "token",
                    "refreshtoken",
                    "secret",
                    "privatekey",
                    "cookie",
                    "setcookie",
                    "xauthtoken",
                }
                or name.endswith("apikey")
            ):
                result[key] = REDACTED_VALUE
            else:
                result[key] = _redact_input_json(item)
        return result
    return value


def _texts(content: Any, role: str) -> list[str]:
    if isinstance(content, str):
        return [content]
    texts = []
    for part in content:
        kind = part.get("type")
        if role == "assistant" and kind == "refusal":
            text = part["refusal"]
        elif role == "user" and kind == "input_json":
            text = json.dumps(
                _redact_input_json(part["data"]), ensure_ascii=False, allow_nan=False
            )
        elif kind == ("output_text" if role == "assistant" else "input_text"):
            text = part["text"]
        else:
            continue
        if isinstance(text, str):
            texts.append(text)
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
            texts = _texts(item["content"], role)
            if role in {"system", "developer"}:
                instructions.extend(texts)
            elif role in {"user", "assistant"} and texts:
                messages.append(
                    Message(role=role, parts=[TextPart(content=t) for t in texts])
                )
        elif kind in {"function_call", "custom_tool_call"}:
            arguments = item["arguments" if kind == "function_call" else "input"]
            if not isinstance(arguments, str):
                continue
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
            texts = _texts(item["output"], "tool")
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


def request_body(kwargs: dict[str, Any]) -> dict[str, Any]:
    """Match the OpenAI client's shallow merge without traversing a custom mapping."""
    extra = kwargs.get("extra_body")
    if extra is None:
        return kwargs
    if type(extra) is not dict:
        return {}
    return {**kwargs, **extra}


def input_attributes(body: dict[str, Any], limit: int | None) -> dict[str, str]:
    """Check the final, redacted JSON before OTel can truncate it."""
    attrs = {}
    try:
        value = body.get("input")
        if _plain(value):
            messages, instructions = _history(value)
            if should_redact_pii():
                messages = pii_redaction.redact_messages(messages)
                instructions = pii_redaction.redact_system_instructions(instructions)
            for key, encoded in (
                ("gen_ai.input.messages", _serialize_input_messages(messages)),
                (
                    "gen_ai.system_instructions",
                    _serialize_system_instructions(instructions),
                ),
            ):
                if encoded and (limit is None or len(encoded) <= limit):
                    attrs[key] = encoded
    except Exception:
        pass
    try:
        questions = _questions(
            body.get("questions"), limit if limit is not None else 262_144
        )
        if questions is not None:
            attrs[QUESTIONS] = questions
    except Exception:
        pass
    return attrs


def output(result: Any, limit: int | None) -> dict[str, str]:
    """Keep one entry per answer, including unnamed refusals."""
    try:
        answers = []
        for answer in result.answers:
            # The client retains undeclared fields, including fields of other variants.
            if answer.model_extra or any(
                p.model_extra for p in getattr(answer, "probabilities", ())
            ):
                return {}
            # Pydantic before 2.7 only accepts a boolean for warnings. Validate
            # the selected fields explicitly because the client can skip validation.
            fields = answer.model_dump(
                exclude_unset=True,
                warnings=False,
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
            type(answer).model_validate(fields, strict=True)
            answers.append(fields)
        encoded = _decisions_json(answers)
        content = _serialize_output_messages(
            [Message(role="assistant", content=encoded)]
        )
        if content and (limit is None or len(content) <= limit):
            return {"gen_ai.output.messages": content}
    except Exception:
        pass
    return {}
