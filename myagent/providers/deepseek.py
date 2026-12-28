"""DeepSeek provider using the official Chat Completions API."""

from .chat_completions import ChatCompletionsProvider


class DeepSeekProvider(ChatCompletionsProvider):
    provider_name = "deepseek"
    display_name = "DeepSeek"
