"""Behaviour of the agent with incomplete replies, repeated actions and long conversations."""
import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from agent.context import (NOTE, ContextOverflowError, ConversationContext, estimate_tokens, plain_turns,
                           repair_tool_calls)
from agent.loop import AgentLoop
from agent.parser import FinalResponse, extract_thinking, parse_response
from tools.base import RiskLevel, ToolResult, tool
from tools.registry import ToolRegistry


class Display:
    """Collects a stream like the real display."""

    def __init__(self):
        self.confirm_async = AsyncMock(return_value=True)
        self.errors, self.diffs = [], []

    async def stream_response(self, stream, text_calls=False):
        return "".join([chunk async for chunk in stream])

    def show_error(self, text):
        self.errors.append(text)

    def show_diff(self, diff):
        self.diffs.append(diff)

    def __getattr__(self, name):
        return MagicMock()


class Client:
    supports_tool_calling = True
    model_name = "fake"

    def __init__(self, *replies):
        self.replies, self.requests, self.last_finish_reason = list(replies), [], None

    async def chat_stream(self, messages, tools=None):
        self.requests.append(json.loads(json.dumps(messages)))
        reply = self.replies.pop(0)
        if isinstance(reply, tuple):
            reply, reason = reply
        else:
            reason = "stop"
        for chunk in reply if isinstance(reply, list) else [reply]:
            yield chunk
        self.last_finish_reason = reason


def native(name, args, call_id="c1", index=0):
    arguments = args if isinstance(args, str) else json.dumps(args)
    return {"choices": [{"delta": {"tool_calls": [
        {"index": index, "id": call_id, "function": {"name": name, "arguments": arguments}}]}}]}


def make_loop(*replies, risk="high", autonomy="high"):
    registry, runs = ToolRegistry(), []

    @tool("look", "reads", RiskLevel.LOW)
    def look(path: str = "x"):
        runs.append(path)
        return ToolResult(True, "same content")

    @tool("act", "acts", RiskLevel.HIGH)
    def act(path: str = "x"):
        runs.append(path)
        return ToolResult(True, "same result")
    registry.register(look)
    registry.register(act)
    config = SimpleNamespace(agent=SimpleNamespace(autonomy_level=autonomy, risk_level=risk))
    loop = AgentLoop(config, Client(*replies), registry, ConversationContext(20000), Display())
    return loop, runs


def assert_valid_for_apis(messages):
    open_calls = []
    for m in messages:
        if m["role"] == "tool" and m.get("tool_call_id"):
            assert m["tool_call_id"] in open_calls
            open_calls.remove(m["tool_call_id"])
        else:
            assert not open_calls
            open_calls = [c["id"] for c in m.get("tool_calls") or []]
    assert not open_calls


async def test_cut_reply_is_continued_and_joined():
    loop, _ = make_loop(("First half", "length"), " and second half.")
    result = await loop.run_turn("explain")
    assert result.status == "finished" and str(result) == "First half and second half."
    assert loop.context.messages[-1]["content"] == "First half and second half."
    assert not any((m["content"] or "").startswith(NOTE) for m in loop.context.messages)  # Reminders are not stored.


async def test_repeated_empty_replies_never_count_as_success():
    loop, _ = make_loop("", "", "")
    result = await loop.run_turn("task")
    assert result.status == "truncated" and len(loop.llm_client.requests) == 3


async def test_cut_tool_call_is_not_executed():
    loop, runs = make_loop(([native("act", '{"path": "impor')], "length"), "Done")
    result = await loop.run_turn("task")
    assert runs == [] and result.status == "finished"
    assert "Nothing was executed" in result.tool_results[0]["error"]
    assert_valid_for_apis(loop.context.messages)


async def test_complete_calls_in_separate_chunks_all_run():
    chunks = [{"message": {"content": "", "tool_calls": [{"function": {"name": "look", "arguments": {"path": p}}}]}}
              for p in ("a", "b")]
    loop, runs = make_loop(chunks, "Done")
    await loop.run_turn("task")
    assert runs == ["a", "b"]
    assert_valid_for_apis(loop.context.messages)


async def test_refusing_one_of_two_calls_keeps_the_conversation_valid():
    loop, runs = make_loop([native("act", {"path": "a"}, "c1", 0), native("act", {"path": "b"}, "c2", 1)], "Hello again")
    loop.display.confirm_async.return_value = False
    assert (await loop.run_turn("task")).status == "cancelled" and runs == []
    assert_valid_for_apis(loop.context.messages)
    assert (await loop.run_turn("hello")).status == "finished"


async def test_repeating_without_progress_stops_with_a_summary():
    loop, runs = make_loop(*[[native("look", {})] for _ in range(7)], "Nothing new was found.")
    result = await loop.run_turn("task")
    assert result.status == "stalled" and str(result) == "Nothing new was found."
    assert len(runs) == 7
    assert any("WARNING" in (m["content"] or "") for m in loop.context.messages if m["role"] == "tool")


async def test_same_action_is_not_executed_a_third_time():
    loop, runs = make_loop(*[[native("act", {})] for _ in range(4)], "Done")
    await loop.run_turn("task")
    assert len(runs) == 3  # The first one plus two repetitions.


async def test_stop_works_while_the_model_is_silent():
    loop, _ = make_loop()

    async def silent(messages, tools=None):
        await asyncio.sleep(30)
        yield "late"
    loop.llm_client.chat_stream = silent
    turn = asyncio.create_task(loop.run_turn("task"))
    await asyncio.sleep(0.2)
    loop._stop_requested = True
    result = await asyncio.wait_for(turn, 3)
    assert result.status == "stopped"


async def test_edit_is_shown_before_approval_and_only_once(tmp_path):
    from tools.registry import registry
    target = tmp_path / "a.txt"
    target.write_bytes(b"one\ntwo\n")
    args = {"path": str(target), "old_str": "two", "new_str": "three"}
    loop, _ = make_loop([native("patch_file", args)], "Done", autonomy="low")
    loop.tool_registry = registry

    async def confirm(message):
        assert "+three" in loop.display.diffs[0] and target.read_bytes() == b"one\ntwo\n"
        return True
    loop.display.confirm_async = confirm
    await loop.run_turn("task")
    assert target.read_bytes() == b"one\nthree\n" and len(loop.display.diffs) == 1


async def test_impossible_edit_is_reported_without_asking(tmp_path):
    from tools.registry import registry
    target = tmp_path / "a.txt"
    target.write_text("one")
    loop, _ = make_loop([native("patch_file", {"path": str(target), "old_str": "zzz", "new_str": "y"})], "Done")
    loop.tool_registry = registry
    await loop.run_turn("task")
    loop.display.confirm_async.assert_not_awaited()


async def test_deleting_a_folder_always_asks(tmp_path):
    from tools.registry import registry
    for name in ("a", "b"):
        (tmp_path / name).mkdir()
    loop, _ = make_loop([native("delete_directory", {"path": str(tmp_path / "a")}, "c1", 0),
                         native("delete_directory", {"path": str(tmp_path / "b")}, "c2", 1)], "Done")
    loop.tool_registry = registry
    await loop.run_turn("task")
    assert loop.display.confirm_async.await_count == 2 and not list(tmp_path.iterdir())


# ── Replies ─────────────────────────────────────────────────────────────────

def test_file_content_survives_text_calls_exactly():
    content = "# Title\n```json\n{\"tool\": \"x\", \"list\": [1, ]}\n```\n<thinking>not a thought</thinking>\n"
    reply = "```json\n" + json.dumps({"tool": "write_file", "args": {"path": "README.md", "content": content}}) + "\n```"
    calls = parse_response(extract_thinking(reply)[1], use_native=False)
    assert len(calls) == 1 and calls[0].args["content"] == content


def test_quoted_example_is_not_a_call():
    text = 'Use this format:\n```\nexample {"tool": "run_shell", "args": {"command": "x"}}\n```\nThat is all.'
    assert isinstance(parse_response(text, use_native=False), FinalResponse)


def test_unclosed_thinking_is_only_hidden_in_cut_replies():
    assert extract_thinking("<thinking>half", truncated=True) == ("half", "")
    assert extract_thinking("The <thinking> tag")[1] == "The <thinking> tag"


# ── Memory ──────────────────────────────────────────────────────────────────

def test_unanswered_and_orphan_results_are_repaired():
    call = {"role": "assistant", "content": None, "tool_calls": [{"id": "a"}, {"id": "b"}]}
    messages = repair_tool_calls([{"role": "tool", "content": "orphan", "tool_call_id": "z"}, call,
                                  {"role": "tool", "content": "ok", "tool_call_id": "b"},
                                  {"role": "user", "content": "next"}], "stopped.")
    assert_valid_for_apis(messages)
    assert [m["role"] for m in messages] == ["assistant", "tool", "tool", "user"]


def test_native_history_can_be_sent_to_text_only_providers():
    _, turns = plain_turns([
        {"role": "system", "content": "s"}, {"role": "user", "content": "task"},
        {"role": "assistant", "content": None, "tool_calls": [
            {"id": "a", "type": "function", "function": {"name": "look", "arguments": '{"path": "x"}'}}]},
        {"role": "tool", "content": "result", "tool_call_id": "a"}])
    assert [t["role"] for t in turns] == ["user", "assistant", "user"]
    assert '"tool": "look"' in turns[1]["content"] and "result" in turns[2]["content"]


async def test_old_outputs_are_shortened_without_asking_the_model():
    context = ConversationContext(4000)
    context.add_message("user", "task")
    for i in range(8):
        context.add_message("tool", f"start{i} " + "word " * 500 + f"end{i}")
    client = SimpleNamespace(chat=AsyncMock())
    await context.compress_if_needed(client)
    client.chat.assert_not_awaited()
    assert context.usage_percent < 0.6
    assert "start0" in context.messages[1]["content"] and "end0" in context.messages[1]["content"]
    assert len(context.messages[-1]["content"]) > 2000  # The newest result is complete.


async def test_failed_summary_keeps_the_request_and_the_newest_messages():
    context = ConversationContext(2000)
    context.set_system_prompt("system")
    for i in range(12):
        context.add_message("assistant", f"old {i} " + "word " * 200)
    context.add_message("user", "the real task")
    context.add_message("assistant", "newest")
    await context.compress_if_needed(SimpleNamespace(chat=AsyncMock(side_effect=OSError("offline"))), MagicMock())
    contents = [m["content"] for m in context.messages]
    assert context.usage_percent <= 0.85
    assert contents[0] == "system" and "the real task" in contents and contents[-1] == "newest"


async def test_too_large_request_is_explained():
    context = ConversationContext(500)
    context.add_message("user", "word " * 2000)
    with pytest.raises(ContextOverflowError, match="context_window"):
        await context.compress_if_needed(SimpleNamespace(chat=AsyncMock(return_value="s")))


def test_token_estimate_handles_any_text():
    assert estimate_tokens("") == 0
    assert estimate_tokens("漢字" * 50) >= 100
    assert estimate_tokens("broken \ud800 text") > 0


async def test_saved_session_can_be_resumed_after_an_interruption(tmp_path):
    loop, _ = make_loop()
    loop.context.messages = [{"role": "user", "content": "task"}, {"role": "assistant", "content": None, "tool_calls": [
        {"id": None, "function": {"name": "look", "arguments": {"path": "x"}}}]}]
    session = loop.save_to_history(str(tmp_path / "h.db"))
    loop.context.clear()
    assert loop.load_history(str(tmp_path / "h.db"), session)
    assert_valid_for_apis(loop.context.messages)
    assert not loop.load_history(str(tmp_path / "h.db"), 999)
