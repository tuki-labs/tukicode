import json
import re
from dataclasses import dataclass
from typing import List, Union


@dataclass
class ToolCall:
    tool_name: str
    args: dict
    raw: str
    call_id: str = ""
    error: str = ""  # Why the call cannot run. A call with an error is never executed.
    native: bool = False


@dataclass
class FinalResponse:
    text: str


INVALID_ARGUMENTS = (
    "The call was not valid JSON, possibly because the reply was cut off. Nothing was executed. "
    "Send the complete call again. For long content, write the file in several smaller steps."
)

_THINKING = re.compile(r"<thinking>([\s\S]*?)</thinking>")
_CALL_START = re.compile(r'\{\s*"tool"\s*:')
_OPEN_FENCE = re.compile(r"```[ \t]*\w*\s*\[?\s*$")
_STRING_OR_TRAILING_COMMA = re.compile(r'"(?:\\.|[^"\\])*"|,(?=\s*[}\]])', re.DOTALL)
_DECODER = json.JSONDecoder(strict=False)  # Models often send real line breaks inside strings.


def response_message(response) -> dict:
    """The assistant message of a provider response; an empty dict if there is none."""
    if not isinstance(response, dict):
        return {}
    if response.get("choices"):
        return response["choices"][0].get("message") or {}
    return response.get("message") or {}


def response_text(response) -> str:
    """The text of a provider response in any supported format."""
    if isinstance(response, str):
        return response
    return response_message(response).get("content") or ""


def extract_thinking(text: str, truncated: bool = False) -> tuple[str, str]:
    """Split a reply into (thinking, answer).

    Tags inside a tool call are left alone: they are part of a file's content.
    A block that was never closed counts as thinking only in a truncated reply.
    """
    thoughts = []
    while match := _THINKING.search(text):
        call = _CALL_START.search(text)
        if call and call.start() < match.start():
            break
        thoughts.append(match.group(1).strip())
        text = (text[:match.start()] + text[match.end():]).strip()
    if truncated and (start := text.find("<thinking>")) != -1 and not _CALL_START.search(text[:start]):
        thoughts.append(text[start + len("<thinking>"):].strip())
        text = text[:start].strip()
    return "\n".join(thoughts), text


def _decode_object(text: str, start: int):
    """Decode the JSON value at start; return (value, end) or raise ValueError.

    Trailing commas are only removed when needed and never inside strings,
    which may hold the exact content of a file.
    """
    try:
        return _DECODER.raw_decode(text, start)
    except ValueError:
        pass
    pieces, removed, position = [], [], start
    for match in _STRING_OR_TRAILING_COMMA.finditer(text, start):
        if match.group() == ",":
            pieces.append(text[position:match.start()])
            removed.append(match.start())
            position = match.end()
    if not removed:
        raise ValueError("invalid JSON")
    value, end = _DECODER.raw_decode("".join(pieces) + text[position:])
    end += start
    for index in removed:  # Translate back to a position in the original text.
        if index < end:
            end += 1
    return value, end


def _parse_native_call(call: dict) -> ToolCall | None:
    function = call.get("function") or {}
    name, args, error = function.get("name"), function.get("arguments"), ""
    if not name or not isinstance(name, str):
        return None
    if args is None or (isinstance(args, str) and not args.strip()):
        args = {}
    elif isinstance(args, str):
        try:
            args = _decode_object(args.strip(), 0)[0]
        except ValueError:
            args, error = {}, INVALID_ARGUMENTS
    if not isinstance(args, dict):
        args, error = {}, "The arguments must be a JSON object. Nothing was executed."
    return ToolCall(name, args, json.dumps(call, default=str), call.get("id") or "", error, True)


def _parse_text_calls(text: str) -> List[ToolCall]:
    """Find calls written as {"tool": ..., "args": ...} objects.

    When the reply uses code blocks, only an object that opens a block counts,
    so an example quoted in an explanation is not executed.
    """
    calls, outside, position = [], "", 0
    while match := _CALL_START.search(text, position):
        start = match.start()
        between = text[position:start]
        before = outside + between
        follows_call = bool(calls) and not between.strip(" \t\r\n,")
        opens_block = before.count("```") % 2 == 1 and _OPEN_FENCE.search(before)
        try:
            value, end = _decode_object(text, start)
        except ValueError:
            value, end = None, len(text)
        plain = not before.strip() or "```" not in before + text[end:]
        if not (follows_call or opens_block or plain):
            outside, position = before + text[start:match.end()], match.end()
            continue
        if value is None:
            # Never look inside a broken call: its content may quote other calls.
            name = re.match(r'\{\s*"tool"\s*:\s*"([^"]+)"', text[start:])
            calls.append(ToolCall(name.group(1) if name else "", {}, text, "", INVALID_ARGUMENTS))
            break
        name, args, error = value.get("tool"), value.get("args"), ""
        if args is None:
            args = {}
        if not isinstance(args, dict):
            args, error = {}, 'The "args" value must be a JSON object. Nothing was executed.'
        if isinstance(name, str) and name:
            calls.append(ToolCall(name, args, text, "", error))
        outside, position = before, end
    return calls


def _only_calls(text: str) -> bool:
    """True if a reply contains nothing but text calls, optionally in a code block."""
    start = _CALL_START.search(text)
    return bool(start) and not re.sub(r"```[ \t]*\w*|\[", "", text[:start.start()]).strip()


def parse_response(response: Union[dict, str], use_native: bool = True) -> Union[List[ToolCall], FinalResponse]:
    if use_native:
        native = response_message(response).get("tool_calls") or []
        calls = [call for call in map(_parse_native_call, native) if call]
        if calls:
            return calls
    text = response_text(response)
    if use_native and not _only_calls(text):
        # This model has a real interface for calls. JSON inside an answer is a quotation.
        return FinalResponse(text=text)
    return _parse_text_calls(text) or FinalResponse(text=text)
