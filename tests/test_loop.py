import asyncio
import json
import re
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from agent.loop import AgentLoop
from agent.context import ConversationContext
from agent.result import TurnResult
from tools.base import RiskLevel, ToolResult, tool
from tools.registry import ToolRegistry, registry as default_registry


@pytest.fixture
def loop(tmp_path, monkeypatch):
    monkeypatch.setattr("config.get_app_dir", lambda: tmp_path)
    registry = ToolRegistry()
    @tool("write", "test tool", RiskLevel.HIGH)
    def write(path: str, enabled: bool = True, count: int = 1):
        return ToolResult(True, "written")
    registry.register(write)
    display = MagicMock()
    display.confirm_async = AsyncMock(return_value=True)
    config = SimpleNamespace(agent=SimpleNamespace(autonomy_level="high", risk_level="low"))
    client = SimpleNamespace(supports_tool_calling=True)
    return AgentLoop(config, client, registry, ConversationContext(10000), display)


def tool_call():
    return {"choices": [{"message": {"content": None, "tool_calls": [
        {"id": "call-1", "function": {"name": "write", "arguments": '{"path":"file"}'}}
    ]}}]}


@pytest.mark.asyncio
async def test_autonomy_cannot_override_risk(loop):
    loop._chat_and_stream = AsyncMock(side_effect=[tool_call(), "Blocked"])
    result = await loop.run_turn("write file")
    assert loop.turn_tools_started is False
    loop.display.confirm_async.assert_not_awaited()  # Never ask for something that will be denied.
    assert result.tool_results[0]["success"] is False
    assert "/risk high" in result.tool_results[0]["error"]
    # The native call must have a matching result or the next API request is rejected.
    answer = [m for m in loop.context.messages if m["role"] == "tool"]
    assert [m["tool_call_id"] for m in answer] == ["call-1"]


@pytest.mark.asyncio
async def test_default_configuration_can_write_after_confirmation(loop):
    from config import Config
    loop.config = Config()
    loop._chat_and_stream = AsyncMock(side_effect=[tool_call(), "Done"])
    result = await loop.run_turn("write file")
    loop.display.confirm_async.assert_awaited_once()
    assert result.tool_results[0]["success"] is True


@pytest.mark.asyncio
async def test_every_request_carries_one_current_system_prompt(loop):
    sent = []
    async def chat(messages, tools=None):
        sent.append([dict(m) for m in messages])
        return "Done"
    loop._chat_and_stream = chat
    loop.context.messages = [{"role": "user", "content": "old session without a prompt"}]
    await loop.run_turn("first")
    loop.config.agent.autonomy_level = "medium"
    loop.llm_client.supports_tool_calling = False  # As after switching model.
    await loop.run_turn("second")
    for messages in sent:
        assert [m["role"] for m in messages].count("system") == 1
        assert messages[0]["role"] == "system" and "You are TukiCode" in messages[0]["content"]
    assert "Autonomy level: high" in sent[0][0]["content"]
    assert "native tool-calling interface" in sent[0][0]["content"]
    assert "Autonomy level: medium" in sent[1][0]["content"]
    assert '{"tool": "tool_name"' in sent[1][0]["content"]
    assert sent[1][1]["content"] == "old session without a prompt"


@pytest.mark.parametrize("native", [False, True])
def test_system_prompt_fills_placeholders_and_lists_tools(loop, native):
    import re
    from agent.prompts import build_system_prompt
    prompt = build_system_prompt(loop.config, default_registry, native)
    assert not re.search(r"\{(os_name|shell_name|cwd|home|autonomy_level|project_tree|os_rules|tools|tool_rules)\}", prompt)
    assert all(name in prompt for name in default_registry._tools)
    assert ('"parameters"' in prompt) is not native


@pytest.mark.asyncio
async def test_text_tool_results_are_accepted_by_chat_apis():
    from agent.openrouter_client import OpenRouterClient
    from agent.ollama_client import OllamaClient
    messages = [{"role": "tool", "content": "text", "tool_call_id": ""},
                {"role": "tool", "content": "native", "tool_call_id": "call-1"}]
    client = OpenRouterClient("vendor/model", 0, 100, False, "fake-key")
    try:
        assert [m["role"] for m in client._build_payload(messages)["messages"]] == ["user", "tool"]
    finally:
        await client.close()
    assert [m["role"] for m in OllamaClient("deepseek-coder:1.3b", 0, 10, False)._prepare_messages(messages)] == ["user", "user"]
    native = OllamaClient("llama3.1:8b", 0, 10, False)
    assert [m["role"] for m in native._prepare_messages(messages)] == ["user", "tool"]


@pytest.mark.asyncio
async def test_finished_turn_includes_actual_evidence(loop):
    loop.config.agent.risk_level = "high"
    loop._chat_and_stream = AsyncMock(side_effect=[tool_call(), "Done"])
    result = await loop.run_turn("write file")
    assert isinstance(result, TurnResult) and result.status == "finished"
    assert result.tool_results[0]["output"] == "written"
    assert result.tool_results[0]["success"] is True


@pytest.mark.asyncio
async def test_denied_approval_is_cancelled(loop):
    loop.config.agent.risk_level = "high"
    loop.display.confirm_async.return_value = False
    loop._chat_and_stream = AsyncMock(return_value=tool_call())
    result = await loop.run_turn("write file")
    assert result.status == "cancelled"
    assert not result.tool_results


@pytest.mark.asyncio
async def test_iteration_limit_never_reports_success(loop):
    loop._chat_and_stream = AsyncMock(side_effect=asyncio.TimeoutError)
    result = await loop.run_turn("task")
    assert result.status == "timed_out"
    assert loop._chat_and_stream.await_count == 3


@pytest.mark.asyncio
async def test_step_limit_asks_for_a_summary_without_tools(loop):
    loop.config.agent.max_steps = 2
    loop.config.agent.risk_level = "high"
    loop._chat_and_stream = AsyncMock(side_effect=[tool_call(), tool_call(), "Half is done"])
    result = await loop.run_turn("task")
    assert result.status == "limit_reached" and str(result) == "Half is done"
    messages, tools = loop._chat_and_stream.await_args.args
    assert tools is None and not any(m["role"] == "tool" or m.get("tool_calls") for m in messages)


def test_tool_schema_preserves_types_and_optional_arguments(loop):
    parameters = loop._get_native_tools()[0]["function"]["parameters"]
    assert parameters["properties"]["enabled"]["type"] == "boolean"
    assert parameters["properties"]["count"]["type"] == "integer"
    assert parameters["required"] == ["path"]


def test_long_file_can_be_read_completely_in_parts(tmp_path):
    from agent.loop import limit_tool_output
    from tools.file_tools import read_file
    f = tmp_path / "long.txt"
    f.write_text("\n".join(f"marker-{i}-" + "x" * 40 for i in range(2500)), encoding="utf-8")
    start, seen, calls = 0, [], 0
    while start < 2500:
        shown = limit_tool_output("read_file", read_file(str(f), start_line=start), 32768)
        assert len(shown) < 32768
        found = [int(n) for n in re.findall(r"marker-(\d+)-", shown)]
        seen += found
        follow_up = re.search(r"start_line=(\d+) to continue", shown)
        calls += 1
        start = int(follow_up.group(1)) if follow_up else 2500
    assert seen == list(range(2500)) and calls < 10


def test_oversized_line_still_advances():
    from agent.loop import limit_tool_output
    result = ToolResult(True, "x" * 50000, metadata={"showing_from": 4, "total_lines": 9})
    shown = limit_tool_output("read_file", result, 1000)
    assert "line is too long" in shown and "start_line=5" in shown


@pytest.mark.asyncio
async def test_compression_keeps_tool_results_with_their_call():
    context = ConversationContext(700)
    context.messages = [{"role": "system", "content": "s"}] + [
        {"role": "user", "content": "long text " * 300}, {"role": "assistant", "content": "a"},
        {"role": "user", "content": "task"},
        {"role": "assistant", "content": None, "tool_calls": [{"id": str(i)} for i in range(5)]},
        *[{"role": "tool", "content": "r", "tool_call_id": str(i)} for i in range(5)]]
    context.recount()
    client = SimpleNamespace(chat=AsyncMock(return_value="summary"))
    await context.compress_if_needed(client)
    # The summary is not a system message, and the results still follow their call.
    assert [m["role"] for m in context.messages] == ["system", "user", "user", "assistant"] + ["tool"] * 5
    assert context.messages[2]["content"] == "task"
    assert "summary" in context.messages[1]["content"]


@pytest.mark.asyncio
async def test_slow_command_moves_to_background_without_ending_turn(loop, tmp_path):
    import sys, subprocess, shlex
    from tools.shell_tools import _bg_processes, get_process_output
    args = [sys.executable, "-c", "import time; time.sleep(3); print('finished-ok')"]
    command = subprocess.list2cmdline(args) if sys.platform == "win32" else shlex.join(args)
    call = {"choices": [{"message": {"content": None, "tool_calls": [{"id": "c", "function": {
        "name": "run_shell", "arguments": json.dumps({"command": command, "timeout_seconds": 1})}}]}}]}
    loop.tool_registry = default_registry
    loop.config.agent.risk_level = "high"
    loop._chat_and_stream = AsyncMock(side_effect=[call, "Done"])
    result = await loop.run_turn("install")
    assert result.status == "finished"
    pid = result.tool_results[0]["metadata"]["pid"]
    try:
        observation = get_process_output(pid, wait_seconds=20)  # One call waits for the end.
        assert "[Status: Finished]" in observation.output and "finished-ok" in observation.output
    finally:
        _bg_processes.pop(pid).terminate()


@pytest.mark.asyncio
async def test_loop_waits_longer_than_the_command_limit(loop, monkeypatch):
    waits, original = [], asyncio.wait_for
    async def wait_for(awaitable, timeout):
        waits.append(timeout)
        return await original(awaitable, timeout)
    monkeypatch.setattr("agent.loop.asyncio.wait_for", wait_for)
    @tool("run_shell", "fake", RiskLevel.HIGH)
    def run_shell(command: str, timeout_seconds: int = 30):
        return ToolResult(True, "ok")
    loop.tool_registry.register(run_shell)
    loop.config.agent.risk_level = "high"
    def call(args):
        return {"choices": [{"message": {"content": None, "tool_calls": [
            {"id": "c", "function": {"name": "run_shell", "arguments": json.dumps(args)}}]}}]}
    loop._chat_and_stream = AsyncMock(side_effect=[
        call({"command": "a"}), call({"command": "b", "timeout_seconds": 9999}), "Done"])
    await loop.run_turn("go")
    assert [w for w in waits if w != 90.0] == [45.0, 135.0]


@pytest.mark.asyncio
async def test_a_text_call_cut_in_its_opening_is_run(loop):
    client = SimpleNamespace(supports_tool_calling=False, last_finish_reason=None)
    loop.llm_client = client
    loop.config.agent.risk_level = "high"
    replies = iter([('```json\n{"', "length"), ('tool": "write", "args": {"path": "b"}}\n```', "stop"), ("Done", "stop")])

    async def reply(*_, **__):
        text, client.last_finish_reason = next(replies)
        return text
    loop._chat_and_stream = reply
    result = await loop.run_turn("write b")
    assert result == "Done" and [t["tool"] for t in result.tool_results] == ["write"]
