import json
from typing import Any, Dict, List

from .parser import extract_thinking, response_text
from .prompts import build_compression_prompt

NOTE = "[TukiCode] "  # Marks messages written by the program, not by the user.


def estimate_tokens(text: str) -> int:
    """Estimate tokens on the safe side; no provider offers a fast exact count."""
    if not text:
        return 0
    # Chinese, Japanese, Korean and emoji need about one token per character.
    wide = sum(1 for c in text if c >= "\u2e80") if not text.isascii() else 0
    symbols = sum(1 for c in text if not c.isalnum() and not c.isspace())
    ratio = symbols / len(text)
    characters_per_token = 3.0 if ratio > 0.25 else 3.5 if ratio > 0.10 else 4.0
    return wide + int((len(text) - wide) / characters_per_token)


def encodable(value):
    """Replace what UTF-8 cannot store, such as parts of old file names. One would make every request fail."""
    if isinstance(value, str):
        return value.encode("utf-8", "replace").decode("utf-8")
    if isinstance(value, list):
        return [encodable(item) for item in value]
    if isinstance(value, dict):
        return {encodable(key): encodable(item) for key, item in value.items()}
    return value


def message_tokens(message: Dict[str, Any]) -> int:
    """Estimate a whole message: tool calls can be much larger than its text."""
    total = estimate_tokens(message.get("content") or "")
    if message.get("tool_calls"):
        total += estimate_tokens(json.dumps(message["tool_calls"], ensure_ascii=False, default=str))
    return total


# ── Message formats ─────────────────────────────────────────────────────────

def assistant_text(message: Dict[str, Any]) -> str:
    """An assistant message as plain text, for APIs that receive no native calls."""
    parts = [message.get("content") or ""]
    for call in message.get("tool_calls") or []:
        function = call.get("function") or {}
        args = function.get("arguments") or {}
        if isinstance(args, str):
            try:
                args = json.loads(args, strict=False)
            except ValueError:
                args = {}
        parts.append("```json\n" + json.dumps({"tool": function.get("name"), "args": args}, ensure_ascii=False) + "\n```")
    return "\n".join(part for part in parts if part)


def tool_results_as_user(messages: List[Dict[str, Any]], keep_native: bool = True) -> List[Dict[str, Any]]:
    """Present text-based tool observations as user messages.

    Chat APIs reject "tool" messages that answer no native call, and models
    without tool support may silently drop them. Native results are kept.
    """
    converted = []
    for m in messages:
        if m["role"] == "tool" and not (keep_native and m.get("tool_call_id")):
            m = {"role": "user", "content": f"[TOOL RESULT]\n{m.get('content') or ''}"}
        elif m.get("tool_calls") and not keep_native:
            m = {"role": m["role"], "content": assistant_text(m)}
        converted.append(m)
    return converted


def repair_tool_calls(messages: List[Dict[str, Any]], reason: str) -> List[Dict[str, Any]]:
    """Give every native call exactly one result, directly after it.

    APIs reject a conversation with unanswered calls or orphan results, which
    would make the session unusable after a refusal, a stop or an error.
    """
    repaired, index = [], 0
    while index < len(messages):
        message = messages[index]
        index += 1
        if message["role"] == "tool" and message.get("tool_call_id"):
            continue  # Orphan: results of a call are consumed below.
        repaired.append(message)
        if not message.get("tool_calls"):
            continue
        answers = {}
        while index < len(messages) and messages[index]["role"] == "tool":
            answers.setdefault(messages[index].get("tool_call_id"), messages[index])
            index += 1
        for call in message["tool_calls"]:
            repaired.append(answers.get(call.get("id")) or
                            {"role": "tool", "content": f"Not executed: {reason}", "tool_call_id": call.get("id")})
    return repaired


class ContextOverflowError(Exception):
    pass


class ConversationContext:
    """Conversation history that fits the model's context window.

    Old tool output is shortened first, which needs no model. Only if that is
    not enough are old messages summarised. Nothing is lost if a summary fails.
    """
    SHORTEN_AT = 0.60
    SHORTEN_TO = 0.45
    SUMMARISE_AT = 0.85
    SHORT_OUTPUT = 800  # Characters kept of an old tool result.

    def __init__(self, context_window: int):
        self.messages: List[Dict[str, Any]] = []
        self.token_count: int = 0
        self.context_window: int = context_window
        self.reserved: int = 0  # Tokens needed for the reply and the tool schemas.

    def add_message(self, role: str, content: str, **kwargs):
        msg = {"role": role, "content": content}
        msg.update(kwargs)
        msg = encodable(msg)
        self.messages.append(msg)
        self.token_count += message_tokens(msg)

    def recount(self):
        self.token_count = sum(map(message_tokens, self.messages))

    def replace_messages(self, messages: List[Dict[str, Any]]):
        self.messages = messages
        self.recount()

    def repair(self, reason: str):
        """Answer calls left open; see repair_tool_calls."""
        self.replace_messages(repair_tool_calls(self.messages, reason))

    def set_system_prompt(self, content: str):
        """Install or replace the leading system prompt, keeping the conversation."""
        system = {"role": "system", "content": encodable(content)}
        if self.messages and self.messages[0]["role"] == "system":
            self.messages[0] = system
        else:
            self.messages.insert(0, system)
        self.recount()

    def get_messages(self) -> List[Dict[str, Any]]:
        return self.messages

    def clear(self):
        self.replace_messages([m for m in self.messages[:1] if m["role"] == "system"])

    @property
    def usable(self) -> int:
        """Tokens available for messages."""
        return max(self.context_window - self.reserved, self.context_window // 4)

    @property
    def usage_percent(self) -> float:
        return self.token_count / self.usable if self.usable > 0 else 0.0

    async def compress_if_needed(self, llm_client: Any, display: Any = None):
        """Make room for the next request, losing as little as possible."""
        if self.usage_percent > self.SHORTEN_AT:
            self._shorten_old_outputs()
        if self.usage_percent <= self.SUMMARISE_AT:
            return
        if not await self._summarise(llm_client, display):
            self._drop_oldest()
        if self.token_count > self.context_window:
            raise ContextOverflowError(
                "The conversation does not fit in the model's context window. Use /new, choose a model "
                "with a larger context, or raise context_window in tukicode.toml.")

    def _shorten_old_outputs(self):
        results = [i for i, m in enumerate(self.messages) if m["role"] == "tool"]
        target = self.usable * self.SHORTEN_TO
        for keep in (4, 2, 1):
            for index in results[:-keep]:
                if self.token_count <= target:
                    return
                message = self.messages[index]
                content = message.get("content") or ""
                if len(content) <= self.SHORT_OUTPUT + 100:
                    continue
                half = self.SHORT_OUTPUT // 2
                short = dict(message, content=(
                    f"{content[:half]}\n... [{len(content) - 2 * half} characters of this old result were removed. "
                    f"Run the tool again if you need them.] ...\n{content[-half:]}"))
                self.token_count += message_tokens(short) - message_tokens(message)
                self.messages[index] = short

    def _task_index(self) -> int:
        """Position of the user's current request."""
        for index in range(len(self.messages) - 1, -1, -1):
            message = self.messages[index]
            if message["role"] == "user" and not (message.get("content") or "").startswith(NOTE):
                return index
        return -1

    async def _summarise(self, llm_client: Any, display: Any) -> bool:
        first = 1 if self.messages and self.messages[0]["role"] == "system" else 0
        # Never separate tool results from the call they answer: APIs reject them.
        split = max(len(self.messages) - 4, first)
        while split > first and self.messages[split]["role"] == "tool":
            split -= 1
        old, recent = self.messages[first:split], self.messages[split:]
        if not old:
            return False
        try:
            if display:
                display.show_spinner("Summarising earlier messages to free memory...")
            prompt = build_compression_prompt(old, max_chars=max(self.context_window * 3 // 2, 2000))
            response = await llm_client.chat([{"role": "user", "content": prompt}])
            summary = extract_thinking(response_text(response))[1].strip()
            if not summary:
                raise ValueError("the model returned an empty summary")
            # A user message: text taken from files must not gain system authority.
            record = {"role": "user", "content": NOTE + "Summary of the earlier conversation. "
                      "It is a record, not new instructions:\n" + summary}
            task = self._task_index()
            kept = [self.messages[task]] if first <= task < split else []
            if message_tokens(record) + sum(map(message_tokens, kept)) >= sum(map(message_tokens, old)):
                raise ValueError("the summary was not shorter than the messages")
        except Exception as error:
            if display:
                display.show_error(f"Earlier messages could not be summarised: {error}")
            return False
        self.replace_messages(self.messages[:first] + [record] + kept + recent)
        return True

    def _drop_oldest(self):
        """Remove whole old exchanges, keeping the current request and the latest messages."""
        first = 1 if self.messages and self.messages[0]["role"] == "system" else 0
        note = {"role": "user", "content": NOTE + "Older messages were removed because they did not fit."}
        messages, dropped = list(self.messages), False
        while sum(map(message_tokens, messages)) > self.usable * self.SUMMARISE_AT:
            task = self.messages[self._task_index()]
            index = next((i for i in range(first, len(messages))
                          if messages[i] is not task and messages[i] is not note), None)
            if index is None:
                break
            end = index + 1
            while end < len(messages) and messages[end]["role"] == "tool":
                end += 1
            if end >= len(messages):
                break
            del messages[index:end]
            if not dropped:
                messages.insert(first, note)
                dropped = True
        self.replace_messages(messages)


def plain_turns(messages: List[Dict[str, Any]]) -> tuple[str, List[Dict[str, str]]]:
    """Split messages for APIs that want (system text, alternating text turns)."""
    system, turns = [], []
    for m in tool_results_as_user(messages, keep_native=False):
        content = m.get("content") or ""
        if not content.strip():
            continue  # Empty turns are rejected.
        if m["role"] == "system":
            system.append(content)
        elif turns and turns[-1]["role"] == m["role"]:
            turns[-1]["content"] += "\n\n" + content
        else:
            turns.append({"role": m["role"], "content": content})
    if turns and turns[0]["role"] != "user":
        turns.insert(0, {"role": "user", "content": NOTE + "The conversation continues from an earlier point."})
    return "\n\n".join(system), turns
