from typing import AsyncGenerator, List

import google.generativeai as genai

from .context import plain_turns


class GeminiError(Exception):
    pass


def _text(response) -> str:
    """Text of a reply or chunk. The SDK's .text raises when there is no text part."""
    parts = []
    for candidate in list(response.candidates or [])[:1]:
        parts = [getattr(part, "text", "") for part in (candidate.content.parts if candidate.content else [])]
    return "".join(parts)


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
        if api_key:
            genai.configure(api_key=api_key)

    def _start(self, messages: List[dict], response_format: dict = None):
        if not self.api_key:
            raise GeminiError("Gemini API Key is missing.")
        system, turns = plain_turns(messages)
        config = {"temperature": self.temperature, "max_output_tokens": self.max_tokens}
        if response_format and response_format.get("type") == "json_object":
            config["response_mime_type"] = "application/json"
        model = genai.GenerativeModel(model_name=self.model_name, system_instruction=system or None,
                                      generation_config=config)
        history = [{"role": "model" if t["role"] == "assistant" else "user", "parts": [t["content"]]} for t in turns]
        return model.start_chat(history=history[:-1]), history[-1]["parts"][0]

    def _finish(self, response):
        """Note why the reply ended, and explain replies that were blocked."""
        usage = getattr(response, "usage_metadata", None)
        if usage:
            self.prompt_tokens = usage.prompt_token_count or 0
            self.completion_tokens = usage.candidates_token_count or 0
            self.total_tokens = self.prompt_tokens + self.completion_tokens
        blocked = getattr(getattr(response, "prompt_feedback", None), "block_reason", None)
        if blocked:
            raise GeminiError(f"Gemini blocked the request ({getattr(blocked, 'name', blocked)}).")
        for candidate in list(response.candidates or [])[:1]:
            reason = getattr(candidate.finish_reason, "name", str(candidate.finish_reason))
            if reason == "MAX_TOKENS":
                self.last_finish_reason = "length"
            elif reason == "STOP":
                self.last_finish_reason = "stop"
            elif reason in ("SAFETY", "RECITATION", "PROHIBITED_CONTENT", "BLOCKLIST"):
                raise GeminiError(f"Gemini stopped the reply ({reason}).")

    async def chat(self, messages: List[dict], tools: List[dict] = None, response_format: dict = None) -> dict:
        try:
            chat, last = self._start(messages, response_format)
            response = await chat.send_message_async(last)
            self._finish(response)
            return {"choices": [{"message": {"role": "assistant", "content": _text(response)}}]}
        except GeminiError:
            raise
        except Exception as e:
            raise GeminiError(f"Error in Gemini chat: {e}") from e

    async def chat_stream(self, messages: List[dict], tools: List[dict] = None) -> AsyncGenerator[str, None]:
        self.last_finish_reason = None
        try:
            chat, last = self._start(messages)
            async for chunk in await chat.send_message_async(last, stream=True):
                yield _text(chunk)
                self._finish(chunk)
        except GeminiError:
            raise
        except Exception as e:
            raise GeminiError(f"Error in Gemini stream: {e}") from e

    def is_available(self) -> bool:
        return bool(self.api_key)

    def list_models(self) -> List[str]:
        return [self.model_name]
