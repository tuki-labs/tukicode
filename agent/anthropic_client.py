from typing import AsyncGenerator, List

import anthropic

from .context import plain_turns

FINISH_REASONS = {"max_tokens": "length", "model_context_window_exceeded": "length"}


class AnthropicError(Exception):
    pass


class AnthropicClient:
    supports_tool_calling = False  # Uses the text protocol of the system prompt.

    def __init__(self, model_name: str, temperature: float, max_tokens: int, stream: bool, api_key: str):
        self.model_name = model_name
        self.temperature = temperature  # Current models choose it themselves; it is not sent.
        self.max_tokens = max_tokens
        self.stream = stream
        self.api_key = api_key
        self.prompt_tokens = 0
        self.completion_tokens = 0
        self.total_tokens = 0
        self.last_finish_reason = None
        self._client = anthropic.AsyncAnthropic(api_key=api_key) if api_key else None

    def _request(self, messages: List[dict]) -> dict:
        if not self._client:
            raise AnthropicError("Anthropic API Key is missing.")
        system, turns = plain_turns(messages)
        request = {"model": self.model_name, "messages": turns, "max_tokens": self.max_tokens}
        if system:  # Empty text blocks are rejected.
            request["system"] = [{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}]
        return request

    def _finish(self, message):
        self.last_finish_reason = FINISH_REASONS.get(message.stop_reason, "stop")
        self.prompt_tokens = message.usage.input_tokens or 0
        self.completion_tokens = message.usage.output_tokens or 0
        self.total_tokens = self.prompt_tokens + self.completion_tokens
        if message.stop_reason == "refusal":
            raise AnthropicError("The model declined to answer this request.")

    async def chat(self, messages: List[dict], tools: List[dict] = None, response_format: dict = None) -> dict:
        # There is no JSON mode here; the prompts already ask for JSON.
        request = self._request(messages)
        try:
            # The SDK refuses requests without streaming when max_tokens is large.
            async with self._client.messages.stream(**request) as stream:
                message = await stream.get_final_message()
            self._finish(message)
        except AnthropicError:
            raise
        except Exception as e:
            raise AnthropicError(f"Error in Anthropic chat: {e}") from e
        text = "".join(block.text for block in message.content if block.type == "text")
        return {"choices": [{"message": {"role": "assistant", "content": text}}]}

    async def chat_stream(self, messages: List[dict], tools: List[dict] = None) -> AsyncGenerator[str, None]:
        request = self._request(messages)
        self.last_finish_reason = None
        try:
            async with self._client.messages.stream(**request) as stream:
                async for event in stream:
                    # Other events, such as thinking, show that the reply is still coming.
                    yield event.text if event.type == "text" else ""
                self._finish(await stream.get_final_message())
        except AnthropicError:
            raise
        except Exception as e:
            raise AnthropicError(f"Error in Anthropic stream: {e}") from e

    def is_available(self) -> bool:
        return bool(self.api_key)

    def list_models(self) -> List[str]:
        return [self.model_name]

    async def close(self):
        if self._client:
            await self._client.close()
