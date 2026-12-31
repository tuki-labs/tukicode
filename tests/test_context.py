import json

import pytest
from agent.context import ConversationContext

def test_context_add_message():
    ctx = ConversationContext(1000)
    ctx.add_message("user", "Hola")
    assert len(ctx.messages) == 1
    assert ctx.token_count > 0

def test_context_usage():
    ctx = ConversationContext(100)
    # Estimate len//4. "A" * 200 = 50 tokens
    ctx.add_message("user", "A" * 200)
    assert ctx.usage_percent == 0.5

def test_context_clear():
    ctx = ConversationContext(1000)
    ctx.add_message("system", "Sys")
    ctx.add_message("user", "Hola")
    ctx.clear()
    assert len(ctx.messages) == 1
    assert ctx.messages[0]["role"] == "system"


def test_names_that_are_not_utf8_do_not_break_requests():
    context = ConversationContext(1000)
    context.set_system_prompt("tree: a\udcf1o.txt")
    context.add_message("assistant", None, tool_calls=[{"function": {"arguments": "a\udcf1o"}}])
    context.add_message("tool", "año \udcf1", tool_call_id="1")
    json.dumps(context.get_messages(), ensure_ascii=False).encode()
    assert "año" in context.messages[-1]["content"]
