import pytest

from agent.context import plain_turns


def test_tool_observations_preserve_order_and_errors():
    system, messages = plain_turns([
        {"role": "system", "content": "system"},
        {"role": "user", "content": "task"},
        {"role": "assistant", "content": "tool request"},
        {"role": "tool", "tool_call_id": "a", "content": "file contents"},
        {"role": "tool", "tool_call_id": "b", "content": "ERROR: missing file"},
        {"role": "assistant", "content": "final"},
    ])
    assert [m["role"] for m in messages] == ["user", "assistant", "user", "assistant"]
    assert messages[2]["content"] == "[TOOL RESULT]\nfile contents\n\n[TOOL RESULT]\nERROR: missing file"
    assert system == "system"


@pytest.mark.asyncio
async def test_a_large_max_tokens_reaches_the_server():
    """The SDK refuses such a request before sending it when it does not stream."""
    from agent.anthropic_client import AnthropicClient, AnthropicError
    client = AnthropicClient("claude-test", 0.2, 32000, True, "key")
    client._client = client._client.with_options(base_url="http://127.0.0.1:9", max_retries=0)
    with pytest.raises(AnthropicError) as error:
        await client.chat([{"role": "user", "content": "hi"}])
    assert "Streaming is required" not in str(error.value)
