"""Qwen provider using the OpenAI-compatible API."""

from .chat_completions import ChatCompletionsProvider


class QwenProvider(ChatCompletionsProvider):
    provider_name = "qwen"
    display_name = "Qwen"
