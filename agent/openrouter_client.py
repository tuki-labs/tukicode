import httpx
import json
import time
import asyncio
import re
from typing import List

from .context import tool_results_as_user
from .result import StreamInterrupted

class OpenRouterError(Exception):
    pass

class RetryableError(OpenRouterError):
    """A temporary failure: the same request may work a moment later."""

class RateLimitError(RetryableError):
    """Raised when OpenRouter returns 429 (rate limited) or 529 (overloaded)."""
    def __init__(self, message: str, retry_after: float = 0):
        super().__init__(message)
        self.retry_after = retry_after

class ModelOverloadedError(RetryableError):
    """Raised when the upstream model provider is overloaded (529)."""
    pass

class OpenRouterClient:
    MAX_RETRIES = 5
    first_chunk_timeout = 240.0  # Includes the waits between attempts.

    def __init__(self, model_name: str, temperature: float, max_tokens: int, stream: bool, api_key: str):
        self.model_name = model_name
        self.temperature = temperature
        self.max_tokens = max_tokens
        self.stream = stream
        self.api_key = api_key
        self.base_url = "https://openrouter.ai/api/v1"
        self.headers = {
            "Authorization": f"Bearer {self.api_key}",
            "HTTP-Referer": "https://github.com/tuki-labs/tukicode",
            "X-Title": "TukiCode",
            "Content-Type": "application/json"
        }
        self.prompt_tokens = 0
        self.completion_tokens = 0
        self.total_tokens = 0
        self.last_finish_reason = None

        # ── Resilience settings ──────────────────────────────────────
        self._client = httpx.AsyncClient(headers=self.headers, timeout=90.0)
        self._semaphore = asyncio.Semaphore(2)   # max 2 concurrent requests
        self._last_request_time = 0.0
        self._min_request_interval = 0.5         # 500ms minimum between requests
        self._send_temperature = True

    @property
    def supports_tool_calling(self) -> bool:
        # Setup filters against the live catalog. Provider routing enforces
        # capability at request time rather than relying on a stale blacklist.
        return True

    def _build_payload(self, messages: List[dict], tools: List[dict] = None, stream: bool = False) -> dict:
        payload = {
            "model": self.model_name,
            "messages": tool_results_as_user(messages),
            "max_tokens": self.max_tokens,
        }
        if self._send_temperature:
            payload["temperature"] = self.temperature
        if stream:
            payload["stream"] = True
        if tools and self.supports_tool_calling:
            payload["tools"] = tools
            payload["provider"] = {"require_parameters": True}
        return payload

    async def _throttle(self):
        """Ensures minimum interval between requests to avoid rate limiting."""
        now = time.monotonic()
        elapsed = now - self._last_request_time
        if elapsed < self._min_request_interval:
            await asyncio.sleep(self._min_request_interval - elapsed)
        self._last_request_time = time.monotonic()

    def _get_retry_delay(self, attempt: int, retry_after: float = 0) -> float:
        """Exponential backoff with jitter. Respects Retry-After header."""
        if retry_after > 0:
            return min(retry_after, 60.0)
        # Exponential: 2s, 4s, 8s, 16s, 32s (capped)
        import random
        base = min(2 ** (attempt + 1), 32)
        jitter = random.uniform(0, base * 0.3)
        return base + jitter

    def _handle_error_response(self, response: httpx.Response):
        """Classifies HTTP errors and raises appropriate exceptions."""
        status = response.status_code
        try:
            error = response.json().get("error", {})
            detail = error.get("message", "No error details provided.") if isinstance(error, dict) else str(error)
        except (ValueError, AttributeError):
            detail = "The service returned no JSON error details."
        detail = str(detail)
        if self.api_key:
            detail = detail.replace(self.api_key, "[REDACTED]")
        detail = re.sub(r"sk-or-[A-Za-z0-9_-]+", "[REDACTED]", detail)
        detail = "".join(c for c in detail if c.isprintable() or c in "\n\t")[:1000]

        # Rate limited
        if status == 429:
            try:
                retry_after = max(float(response.headers.get("Retry-After", "5")), 0)
            except ValueError:  # It may also be a date.
                retry_after = 5.0
            raise RateLimitError(
                f"Rate limited by OpenRouter (429): {detail}. Retry after {retry_after}s.",
                retry_after=retry_after
            )

        # Model overloaded (OpenRouter specific)
        if status == 529:
            raise ModelOverloadedError(
                "Model provider is temporarily overloaded (529)."
            )

        # Temporary server errors
        if status in (408, 500, 502, 503, 504):
            raise RetryableError(f"OpenRouter server error ({status}): {detail}")

        # Auth errors (don't retry)
        if status == 401:
            raise OpenRouterError(f"Authentication failed (401): {detail}. Check your OpenRouter API key.")
        if status == 402:
            raise OpenRouterError(f"Credits/budget error (402): {detail}. Check your OpenRouter balance and key limits.")
        if status == 403:
            raise OpenRouterError(
                f"Access denied (403): {detail}. Choose another model or review your OpenRouter access settings."
            )

        # Other client errors
        if not response.is_success:
            raise OpenRouterError(f"OpenRouter request rejected ({status}): {detail}")

    async def _pause(self, error: Exception, attempt: int):
        """Wait before another attempt, or raise a clear error after the last one."""
        if attempt >= self.MAX_RETRIES - 1:
            raise OpenRouterError(f"OpenRouter failed after {self.MAX_RETRIES} attempts: {error}") from error
        if isinstance(error, (RateLimitError, ModelOverloadedError)):
            self._min_request_interval = min(self._min_request_interval * 1.5, 5.0)
        await asyncio.sleep(self._get_retry_delay(attempt, getattr(error, "retry_after", 0)))

    @staticmethod
    def _connection_error(error: httpx.TransportError) -> OpenRouterError:
        kind = "Could not connect to OpenRouter" if isinstance(error, httpx.ConnectError) else "The connection to OpenRouter failed"
        return OpenRouterError(f"{kind}. Check your internet connection. ({str(error) or type(error).__name__})")

    async def chat(self, messages: List[dict], tools: List[dict] = None, response_format: dict = None) -> dict:
        payload = self._build_payload(messages, tools)
        if response_format:
            payload["response_format"] = response_format
        for attempt in range(self.MAX_RETRIES):
            try:
                async with self._semaphore:
                    await self._throttle()
                    response = await self._client.post(f"{self.base_url}/chat/completions", json=payload)
                    if response.status_code == 400 and payload.pop("response_format", None):
                        # The model has no JSON mode; the prompt already asks for JSON.
                        response = await self._client.post(f"{self.base_url}/chat/completions", json=payload)
                self._handle_error_response(response)
                try:
                    data = response.json()
                except ValueError:
                    raise RetryableError("OpenRouter returned an unreadable reply.") from None
                if not isinstance(data, dict) or not data.get("choices"):
                    self._raise_reported((data.get("error") if isinstance(data, dict) else None) or "no reply")
                self._finish(data)
                return data
            except httpx.TransportError as e:
                await self._pause(self._connection_error(e), attempt)
            except RetryableError as e:
                await self._pause(e, attempt)
            except OpenRouterError as e:
                if not self._drop_temperature(payload, e):
                    raise

    async def chat_stream(self, messages: List[dict], tools: List[dict] = None):
        payload = self._build_payload(messages, tools, stream=True)
        for attempt in range(self.MAX_RETRIES):
            received = False  # After output, a retry here would repeat text and corrupt tool calls.
            try:
                async with self._semaphore:
                    await self._throttle()
                    self.last_finish_reason = None
                    async with self._client.stream("POST", f"{self.base_url}/chat/completions", json=payload) as response:
                        if response.status_code != 200:
                            # Read the body first: it holds the provider's actual reason.
                            await response.aread()
                            self._handle_error_response(response)
                        async for line in response.aiter_lines():
                            if not line.startswith("data:"):
                                if line:
                                    yield ""  # A keep-alive comment: the provider is still working.
                                continue
                            line = line[5:].strip()
                            if line == "[DONE]":
                                return
                            try:
                                chunk = json.loads(line)
                            except ValueError:
                                continue
                            if not isinstance(chunk, dict):
                                continue
                            if chunk.get("error"):
                                self._raise_reported(chunk["error"])
                            self._finish(chunk)
                            delta = ((chunk.get("choices") or [{}])[0]).get("delta") or {}
                            content = delta.get("content") or ""
                            received = received or bool(content or delta.get("tool_calls"))
                            yield content if isinstance(content, str) else ""
                            if delta.get("tool_calls"):
                                yield chunk
                return
            except httpx.TransportError as e:
                if received:
                    raise StreamInterrupted(str(self._connection_error(e))) from e
                await self._pause(self._connection_error(e), attempt)
            except RetryableError as e:
                if received:
                    raise StreamInterrupted(str(e)) from e
                await self._pause(e, attempt)
            except OpenRouterError as e:
                if received or not self._drop_temperature(payload, e):
                    raise

    def _drop_temperature(self, payload: dict, error: OpenRouterError) -> bool:
        """Some models accept no temperature, and then no endpoint matches the request."""
        if "requested parameters" not in str(error) or "temperature" not in payload:
            return False
        del payload["temperature"]
        self._send_temperature = False
        return True

    @staticmethod
    def _raise_reported(error):
        """Raise the error sent inside a successful HTTP response."""
        code = error.get("code") if isinstance(error, dict) else None
        message = str((error.get("message") if isinstance(error, dict) else None) or error)[:1000]
        if code == 429 or (code is None and re.search(r"rate.?limit", message, re.I)):
            raise RateLimitError(f"Rate limited: {message}")
        if code in (408, 500, 502, 503, 504, 529):
            raise RetryableError(message)
        raise OpenRouterError(f"OpenRouter error: {message}")

    def _finish(self, data: dict):
        """Record usage and why the reply ended, when this part reports them."""
        reason = (data.get("choices") or [{}])[0].get("finish_reason")
        if reason:
            self.last_finish_reason = reason
        usage = data.get("usage") or {}
        prompt, completion = usage.get("prompt_tokens") or 0, usage.get("completion_tokens") or 0
        if prompt or completion:
            self.prompt_tokens, self.completion_tokens = prompt, completion
            self.total_tokens = prompt + completion

    def list_models(self) -> List[str]:
        return [self.model_name]

    def is_available(self) -> bool:
        return bool(self.api_key)

    async def close(self):
        await self._client.aclose()
