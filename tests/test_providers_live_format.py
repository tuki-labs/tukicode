"""Complete turns against local servers that answer like the real services."""
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from tests.test_reliability import assert_valid_for_apis, make_loop


@pytest.fixture
def server():
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))))
            if self.path.endswith("/show"):
                data = json.dumps({"capabilities": ["completion", "tools"],
                                   "model_info": {"llama.context_length": 4096}}).encode()
            else:
                service.requests.append(body)
                data = service.replies.pop(0)
            self.send_response(200)
            self.send_header("Content-Type", service.kind)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
    service = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    service.requests, service.replies, service.kind = [], [], "application/x-ndjson"
    service.url = f"http://127.0.0.1:{service.server_port}"
    threading.Thread(target=service.serve_forever, daemon=True).start()
    yield service
    service.shutdown()
    service.server_close()


def lines(*items, prefix="", end="\n"):
    return "".join(prefix + (i if isinstance(i, str) else json.dumps(i)) + end for i in items).encode()


async def test_ollama_turn(server, monkeypatch):
    from agent.ollama_client import OllamaClient
    monkeypatch.setenv("OLLAMA_HOST", server.url)
    def part(content="", calls=None, done=False):
        return {"model": "m", "message": {"role": "assistant", "content": content, "tool_calls": calls},
                "done": done, "done_reason": "stop" if done else None}
    server.replies = [lines(part(calls=[{"function": {"name": "look", "arguments": {"path": "a"}}}]),
                            part(calls=[{"function": {"name": "look", "arguments": {"path": "b"}}}]), part(done=True)),
                      lines(part("All "), part("good"), part(done=True))]
    loop, runs = make_loop()
    loop.llm_client = OllamaClient("custom-model", 0, 100, True, 32768)
    result = await loop.run_turn("task")
    assert runs == ["a", "b"] and str(result) == "All good"
    assert loop.context.context_window == 4096  # The model's own limit wins.
    sent = server.requests[1]
    assert sent["options"]["num_ctx"] <= 4096 and sent["tools"]
    assert [m["role"] for m in sent["messages"]] == ["system", "user", "assistant", "tool", "tool"]
    assert sent["messages"][2]["tool_calls"][0]["function"]["arguments"] == {"path": "a"}
    assert_valid_for_apis(loop.context.messages)


async def test_openrouter_turn(server):
    from agent import openrouter_client
    server.kind = "text/event-stream"
    def delta(**values):
        return {"choices": [{"index": 0, "delta": values}]}
    def call(index, call_id, name, arguments):
        return {"index": index, "id": call_id, "function": {"name": name, "arguments": arguments}}
    server.replies = [
        lines(delta(role="assistant", content=None), delta(tool_calls=[call(0, "x", "look", "")]),
              delta(tool_calls=[call(0, None, None, '{"path":')]), delta(tool_calls=[call(0, None, None, ' "a"}')]),
              delta(tool_calls=[call(1, "y", "look", '{"path": "b"}')]),
              {"choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]}, "[DONE]", prefix="data: ", end="\n\n"),
        lines(delta(content="Ready"), {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
              "[DONE]", prefix="data: ", end="\n\n")]
    client = openrouter_client.OpenRouterClient("vendor/model", 0, 100, True, "fake-key")
    client.base_url = server.url  # Nothing leaves this computer.
    loop, runs = make_loop()
    loop.llm_client = client
    try:
        result = await loop.run_turn("task")
    finally:
        await client.close()
    assert runs == ["a", "b"] and str(result) == "Ready"
    sent = server.requests[1]["messages"]
    assert [m["role"] for m in sent] == ["system", "user", "assistant", "tool", "tool"]
    assert json.loads(sent[2]["tool_calls"][0]["function"]["arguments"]) == {"path": "a"}
    assert_valid_for_apis(sent)


async def test_anthropic_turn(server, monkeypatch):
    from agent.anthropic_client import AnthropicClient
    server.kind = "text/event-stream"
    monkeypatch.setenv("ANTHROPIC_BASE_URL", server.url)
    def reply(text, reason="end_turn"):
        events = [
            {"type": "message_start", "message": {"id": "m", "type": "message", "role": "assistant", "model": "x",
             "content": [], "stop_reason": None, "stop_sequence": None, "usage": {"input_tokens": 1, "output_tokens": 1}}},
            {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
            {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": text}},
            {"type": "content_block_stop", "index": 0},
            {"type": "message_delta", "delta": {"stop_reason": reason, "stop_sequence": None}, "usage": {"output_tokens": 5}},
            {"type": "message_stop"}]
        return "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events).encode()
    server.replies = [reply('```json\n{"tool": "look", "args": {"path": "a"}}\n```'), reply("Half", "max_tokens"), reply(" more")]
    loop, runs = make_loop()
    loop.llm_client = AnthropicClient("claude-sonnet-5-6", 0.2, 100, True, "fake-key")
    result = await loop.run_turn("task")
    assert runs == ["a"] and str(result) == "Half more"
    sent = server.requests[1]
    assert "temperature" not in sent and [m["role"] for m in sent["messages"]] == ["user", "assistant", "user"]
