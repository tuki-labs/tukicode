import json
from typing import AsyncGenerator, List, Union

from ollama import AsyncClient

from .context import tool_results_as_user


class OllamaNotAvailableError(Exception):
    pass


def _as_dict(response) -> dict:
    """The library returns its own objects; the rest of TukiCode expects dictionaries."""
    return response.model_dump(exclude_none=True) if hasattr(response, "model_dump") else response


class OllamaClient:
    # Used only when the server does not report the model's capabilities.
    KNOWN_TOOL_MODELS = {"llama3.1", "llama3.2", "llama3.3", "qwen2.5", "qwen3", "mistral", "mixtral",
                         "mistral-nemo", "llama3-groq", "gpt-oss"}
    first_chunk_timeout = 300.0  # Loading a model and reading a long prompt can take minutes.

    def __init__(self, model_name: str, temperature: float, max_tokens: int, stream: bool,
                 context_window: int = None):
        self.model_name = model_name
        self.temperature = temperature
        self.max_tokens = max_tokens
        self.stream = stream
        self.context_window = context_window
        self.context_limit = None  # The largest context of this model, once known.
        self.prompt_tokens = 0
        self.completion_tokens = 0
        self.total_tokens = 0
        self.last_finish_reason = None
        self._client = AsyncClient()
        self._prepared_model = None
        self._tools_reported = None

    async def prepare(self):
        """Ask the server what the model supports, once per model."""
        if self._prepared_model == self.model_name:
            return
        self._tools_reported = self.context_limit = None
        try:
            info = await self._client.show(self.model_name)
            capabilities = getattr(info, "capabilities", None)
            if capabilities:
                self._tools_reported = "tools" in capabilities
            for key, value in (getattr(info, "modelinfo", None) or {}).items():
                if key.endswith(".context_length") and isinstance(value, int) and value > 0:
                    self.context_limit = value
            self._prepared_model = self.model_name
        except Exception:
            pass  # An old or stopped server; the request itself will explain the problem.

    @property
    def supports_tool_calling(self) -> bool:
        if self._tools_reported is not None:
            return self._tools_reported
        # Names may carry a namespace and a tag, such as user/llama3.1:8b.
        return self.model_name.split("/")[-1].split(":")[0] in self.KNOWN_TOOL_MODELS

    def _prepare_messages(self, messages: List[dict]) -> List[dict]:
        if not self.supports_tool_calling:
            return tool_results_as_user(messages, keep_native=False)
        prepared, names = [], {}
        for m in tool_results_as_user(messages):
            if m.get("tool_calls"):
                calls = []
                for call in m["tool_calls"]:
                    function = call["function"]
                    arguments = function.get("arguments") or {}
                    if isinstance(arguments, str):  # This API requires an object.
                        try:
                            arguments = json.loads(arguments)
                        except ValueError:
                            arguments = {}
                    names[call.get("id")] = function["name"]
                    calls.append({"function": {"name": function["name"],
                                               "arguments": arguments if isinstance(arguments, dict) else {}}})
                m = {"role": m["role"], "content": m.get("content") or "", "tool_calls": calls}
            elif m["role"] == "tool":
                m = {"role": "tool", "content": m["content"], "tool_name": names.get(m["tool_call_id"], "")}
            prepared.append(m)
        return prepared

    def _request(self, messages: List[dict], tools: List[dict] = None) -> dict:
        options = {"temperature": self.temperature, "num_predict": self.max_tokens}
        if self.context_window:
            # Without it the server silently drops the start of the prompt, often at 4096 tokens.
            options["num_ctx"] = min(self.context_window, self.context_limit or self.context_window)
        request = {"model": self.model_name, "messages": self._prepare_messages(messages), "options": options}
        if tools and self.supports_tool_calling:
            request["tools"] = tools
        return request

    def _error(self, error: Exception) -> OllamaNotAvailableError:
        text = str(error)
        if "memory" in text.lower():
            text += " Lower context_window in tukicode.toml or choose a smaller model."
        return OllamaNotAvailableError(f"Ollama error: {text}")

    async def chat(self, messages: List[dict], tools: List[dict] = None, response_format: dict = None) -> dict:
        request = self._request(messages, tools)
        if response_format and response_format.get("type") == "json_object":
            request["format"] = "json"
        try:
            response = _as_dict(await self._client.chat(**request))
        except Exception as e:
            raise self._error(e) from e
        self._finish(response)
        return response

    async def chat_stream(self, messages: List[dict], tools: List[dict] = None) -> AsyncGenerator[Union[str, dict], None]:
        self.last_finish_reason = None
        try:
            async for chunk in await self._client.chat(**self._request(messages, tools), stream=True):
                chunk = _as_dict(chunk)
                message = chunk.get("message") or {}
                # An empty string, for example while thinking, shows that the reply is still coming.
                yield message.get("content") or ""
                if message.get("tool_calls"):
                    yield chunk
                if chunk.get("done"):
                    self._finish(chunk)
        except Exception as e:
            raise self._error(e) from e

    def _finish(self, response: dict):
        self.last_finish_reason = response.get("done_reason")
        prompt, completion = response.get("prompt_eval_count") or 0, response.get("eval_count") or 0
        if prompt or completion:
            self.prompt_tokens, self.completion_tokens = prompt, completion
            self.total_tokens = prompt + completion

    async def list_models(self) -> List[str]:
        try:
            return [m["model"] for m in _as_dict(await self._client.list()).get("models", [])]
        except Exception:
            return []

    async def is_available(self) -> bool:
        try:
            await self._client.list()
            return True
        except Exception:
            return False
