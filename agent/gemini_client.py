import asyncio
from contextlib import aclosing
from typing import AsyncGenerator, List

from google import genai
from google.genai import errors, types

from .context import plain_turns

FINISH_REASONS = {"MAX_TOKENS": "length", "CONTINUATION": "length", "STOP": "stop"}
FILTERED = {"SAFETY", "RECITATION", "LANGUAGE", "BLOCKLIST", "PROHIBITED_CONTENT", "SPII", "ESCALATION",
            "PUP_LIMITED_DISABLED", "MODEL_ARMOR"}


class GeminiError(Exception):
    pass


def _text(response) -> str:
    """Text of a reply or chunk. The SDK's .text warns about other parts and may be None."""
    for candidate in (response.candidates or [])[:1]:
        parts = (candidate.content.parts if candidate.content else None) or []
        return "".join(part.text for part in parts if part.text and not part.thought)
    return ""


def _reason(error: Exception) -> str:
    """The service's own message. The SDK's text is the whole JSON reply."""
    if isinstance(error, errors.APIError):
        return " ".join(str(part) for part in (error.code, error.status) if part) + f": {error.message or 'no details'}"
    return str(error) or type(error).__name__


class GeminiClient:
    supports_tool_calling = False  # Uses the text protocol of the system prompt.

    def __init__(self, model_name: str, temperature: float, max_tokens: int, stream: bool, api_key: str):
        self.model_name = model_name
        self.temperature = temperature
        self.max_tokens = max_tokens
        self.stream = stream
        self.api_key = api_key
        self.prompt_tokens = 0
        self.completion_tokens = 0
        self.total_tokens = 0
        self.last_finish_reason = None
        self._client = None
        if api_key:
            # enterprise=False: variables meant for other programs must not send the key to Google Cloud.
            self._client = genai.Client(api_key=api_key, enterprise=False, http_options=types.HttpOptions(
                api_version="v1beta",  # The "latest" and preview models are not in v1.
                timeout=600_000,  # Milliseconds.
                retry_options=types.HttpRetryOptions(attempts=5, http_status_codes=[503])))

    def _request(self, messages: List[dict], response_format: dict = None) -> dict:
        if not self._client:
            raise GeminiError("Gemini API Key is missing.")
        system, turns = plain_turns(messages)
        config = types.GenerateContentConfig(
            system_instruction=system or None, temperature=self.temperature, max_output_tokens=self.max_tokens)
        if response_format and response_format.get("type") == "json_object":
            config.response_mime_type = "application/json"
        contents = [types.Content(role="model" if t["role"] == "assistant" else "user",
                                  parts=[types.Part(text=t["content"])]) for t in turns]
        return {"model": self.model_name, "contents": contents, "config": config}

    def _finish(self, response) -> str | None:
        """Note why the reply ended, and explain replies that were blocked. Returns Gemini's own reason."""
        usage = response.usage_metadata
        if usage:
            self.prompt_tokens = usage.prompt_token_count or 0
            self.completion_tokens = usage.candidates_token_count or 0
            self.total_tokens = self.prompt_tokens + self.completion_tokens
        blocked = response.prompt_feedback and response.prompt_feedback.block_reason
        if blocked:
            raise GeminiError(f"Gemini blocked the request ({blocked.name}).")
        for candidate in (response.candidates or [])[:1]:
            if not candidate.finish_reason:
                return None
            reason = candidate.finish_reason.name
            if reason in FILTERED:
                raise GeminiError(f"Gemini stopped the reply ({reason}).")
            self.last_finish_reason = FINISH_REASONS.get(reason, self.last_finish_reason)
            return reason
        return None

    async def chat(self, messages: List[dict], tools: List[dict] = None, response_format: dict = None) -> dict:
        self.last_finish_reason = None
        try:
            request = self._request(messages, response_format)
            response = await self._client.aio.models.generate_content(**request)
            reason = self._finish(response)
            if reason and reason not in FINISH_REASONS and reason != "FINISH_REASON_UNSPECIFIED":
                raise GeminiError(f"Gemini stopped the reply ({reason}).")
            return {"choices": [{"message": {"role": "assistant", "content": _text(response)}}]}
        except GeminiError:
            raise
        except Exception as e:
            raise GeminiError(f"Error in Gemini chat: {_reason(e)}") from e

    async def _chunks(self, request: dict):
        """The parts of a reply. Leaving early ends the request at once.

        The SDK only closes its connection when it is interrupted while it waits
        for data. A task that reads all the time is always waiting there.
        """
        queue = asyncio.Queue()

        async def read():
            async for chunk in await self._client.aio.models.generate_content_stream(**request):
                queue.put_nowait(chunk)

        reader = asyncio.create_task(read())
        reader.add_done_callback(lambda _: queue.put_nowait(None))
        try:
            while (chunk := await queue.get()) is not None:
                yield chunk
            await reader  # Raises its error, if any.
        finally:
            reader.cancel()
            await asyncio.gather(reader, return_exceptions=True)

    async def chat_stream(self, messages: List[dict], tools: List[dict] = None) -> AsyncGenerator[str, None]:
        self.last_finish_reason = None
        try:
            request = self._request(messages)
            async with aclosing(self._chunks(request)) as stream:
                async for chunk in stream:
                    yield _text(chunk)
                    self._finish(chunk)
        except GeminiError:
            raise
        except Exception as e:
            raise GeminiError(f"Error in Gemini stream: {_reason(e)}") from e

    def is_available(self) -> bool:
        return bool(self.api_key)

    def list_models(self) -> List[str]:
        return [self.model_name]

    async def close(self):
        if self._client:
            await self._client.aio.aclose()
            self._client.close()
