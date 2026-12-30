"""Shared adapter for OpenAI-compatible Chat Completions providers."""

from __future__ import annotations

import json
from copy import deepcopy
from typing import Iterable

from openai import APIError, APITimeoutError, OpenAI

from myagent.protocol import AssistantTurn, Message, ToolCall, ToolResultsMessage, TurnEnd, UserMessage
from myagent.provider import LLMProvider, ProviderError


_TURN_ENDS = {
    "stop": TurnEnd.COMPLETE,
    "tool_calls": TurnEnd.TOOL_CALLS,
    "length": TurnEnd.TRUNCATED,
}


class ChatCompletionsProvider(LLMProvider):
    provider_name: str
    display_name: str

    def __init__(self, api_key: str, base_url: str, model: str, max_tokens: int = 4096) -> None:
        if not api_key:
            raise ValueError(f"{self.provider_name.upper()}_API_KEY is required")
        self.model = model
        self.max_tokens = max_tokens
        self.client = OpenAI(api_key=api_key, base_url=base_url)

    def respond(
        self,
        system_prompt: str,
        messages: Iterable[Message],
        tool_definitions: list[dict[str, object]],
    ) -> AssistantTurn:
        try:
            response = self.client.chat.completions.create(
                model=self.model,
                max_tokens=self.max_tokens,
                messages=[{"role": "system", "content": system_prompt}, *self._serialize(messages)],
                tools=[
                    {
                        "type": "function",
                        "function": {
                            "name": item["name"],
                            "description": item["description"],
                            "parameters": item["input_schema"],
                        },
                    }
                    for item in tool_definitions
                ] if tool_definitions else None,
            )
        except (APITimeoutError, APIError) as exc:
            raise ProviderError(f"{self.display_name} request failed: {exc}") from exc

        if not getattr(response, "choices", None):
            raise ProviderError(f"{self.display_name} returned no response choices")
        choice = response.choices[0]
        message = getattr(choice, "message", None)
        if message is None:
            raise ProviderError(f"{self.display_name} returned no assistant message")

        text = getattr(message, "content", None)
        calls: list[ToolCall] = []
        for call in getattr(message, "tool_calls", None) or ():
            function = getattr(call, "function", None)
            error = None
            try:
                arguments = json.loads(getattr(function, "arguments", None))
                if not isinstance(arguments, dict):
                    error = "Tool arguments must be a JSON object"
                    arguments = {}
            except (json.JSONDecodeError, TypeError, UnicodeDecodeError) as exc:
                arguments = {}
                error = f"Invalid tool JSON: {exc}"
            calls.append(ToolCall(
                getattr(call, "id", None) or "", getattr(function, "name", None) or "",
                arguments, parse_error=error,
            ))
        payload = message.model_dump(mode="json", exclude_none=True)    # 将原始信息转为json格式存入provider message
        reason = getattr(choice, "finish_reason", None)
        end = _TURN_ENDS.get(reason, TurnEnd.UNSUPPORTED) if isinstance(reason, str) else TurnEnd.UNSUPPORTED
        return AssistantTurn(text if isinstance(text, str) else "", tuple(calls), payload, self.provider_name, end=end)

    def _serialize(self, messages: Iterable[Message]) -> list[dict[str, object]]:
        history: list[dict[str, object]] = []
        for message in messages:
            if isinstance(message, UserMessage):
                history.append({"role": "user", "content": message.content})
            elif isinstance(message, AssistantTurn):
                if message.provider == self.provider_name and message.provider_message is not None:
                    # Preserve native fields such as reasoning_content during tool replay.
                    history.append(deepcopy(message.provider_message))      # 优先使用llm返回的信息，原样传回
                else:
                    payload = {"role": "assistant", "content": message.text or None}
                    if message.tool_calls:
                        payload["tool_calls"] = [
                            {"id": call.call_id, "type": "function", "function": {"name": call.name, "arguments": json.dumps(call.arguments)}}
                            for call in message.tool_calls
                        ]
                    history.append(payload)
            elif isinstance(message, ToolResultsMessage):
                history.extend({"role": "tool", "tool_call_id": result.call_id, "content": result.content} for result in message.results)
            else:
                raise ProviderError(f"Unsupported session message: {type(message).__name__}")
        return history
