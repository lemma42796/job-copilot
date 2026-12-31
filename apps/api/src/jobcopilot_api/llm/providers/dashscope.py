from jobcopilot_api.llm.providers.chat_completions import ChatCompletionsProvider
from jobcopilot_api.settings import settings


class DashscopeProvider(ChatCompletionsProvider):
    def __init__(self, *, api_key: str, base_url: str | None = None) -> None:
        super().__init__(api_key=api_key, base_url=base_url or settings.dashscope_openai_base_url)
