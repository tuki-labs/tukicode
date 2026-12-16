import asyncio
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
    assert OllamaClient("llama3.1:8b", 0, 10, False)._prepare_messages(messages) == messages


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
    assert result.status == "limit_reached"
    assert loop._chat_and_stream.await_count == 20


def test_tool_schema_preserves_types_and_optional_arguments(loop):
    parameters = loop._get_native_tools()[0]["function"]["parameters"]
    assert parameters["properties"]["enabled"]["type"] == "boolean"
    assert parameters["properties"]["count"]["type"] == "integer"
    assert parameters["required"] == ["path"]
