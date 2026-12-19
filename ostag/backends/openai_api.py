from __future__ import annotations

from ostag.backends.base import BackendError
from ostag.config import Settings


class OpenAIAPIBackend:
    def __init__(self, config: Settings):
        self.config = config

    async def run(self, prompt: str) -> str:
        try:
            return await self.run_raw(prompt) or "OpenAI backend finished without output."
        except BackendError:
            return "OpenAI SDK is not installed. Run `uv sync --extra openai` or choose another backend."

    async def run_raw(self, prompt: str) -> str:
        try:
            from openai import AsyncOpenAI
        except ImportError as exc:
            raise BackendError("OpenAI SDK is not installed.") from exc

        client = AsyncOpenAI()
        response = await client.responses.create(
            model=self.config.openai_model,
            input=prompt,
        )
        return response.output_text.strip()
