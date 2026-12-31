"""The Gemini client and Google's library against a local server. Nothing leaves this computer."""
import asyncio
import json

import pytest

from agent.gemini_client import GeminiClient, GeminiError
from agent.result import StopRequestedException, run_until
from tests.test_reliability import make_loop

HELLO = [{"role": "system", "content": "Be brief."}, {"role": "user", "content": "hi"}]


def part(text=None, reason=None, usage=None, **values):
    candidate = {"content": {"role": "model", "parts": [] if text is None else [{"text": text}]}}
    if reason:
        candidate["finishReason"] = reason
    if usage:
        values["usageMetadata"] = dict(zip(("promptTokenCount", "candidatesTokenCount"), usage))
    return {"candidates": [candidate], **values}


def failure(code, status, message):
    return code, {"error": {"code": code, "status": status, "message": message}}


class Service:
    """Each reply is a list of streamed parts, one whole answer, or (status, answer)."""

    def __init__(self):
        self.replies, self.requests, self.hold, self.disconnected = [], [], False, asyncio.Event()

    async def handle(self, reader, writer):
        try:
            while True:
                head = (await reader.readuntil(b"\r\n\r\n")).decode().split("\r\n")
                headers = {k.lower(): v for k, v in (line.split(": ", 1) for line in head[1:] if line)}
                body = await reader.readexactly(int(headers.get("content-length", 0)))
                self.requests.append((head[0].split()[1], headers, json.loads(body)))
                reply = self.replies.pop(0)
                status, reply = reply if isinstance(reply, tuple) else (200, reply)
                if not isinstance(reply, list):
                    data = json.dumps(reply).encode()
                    writer.write(b"HTTP/1.1 %d X\r\nContent-Type: application/json\r\nContent-Length: %d\r\n\r\n"
                                 % (status, len(data)) + data)
                    continue
                writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nConnection: close\r\n\r\n")
                for item in reply:
                    writer.write(b"data: " + json.dumps(item).encode() + b"\r\n\r\n")
                await writer.drain()
                if self.hold:
                    try:
                        await reader.read()  # Ends when the client closes the connection.
                    finally:
                        self.disconnected.set()
                return
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            writer.close()


@pytest.fixture
async def service(monkeypatch):
    fake = Service()
    server = await asyncio.start_server(fake.handle, "127.0.0.1", 0)
    monkeypatch.setenv("GOOGLE_GEMINI_BASE_URL", "http://127.0.0.1:%d" % server.sockets[0].getsockname()[1])
    yield fake
    server.close()


@pytest.fixture
async def client(service):
    made = GeminiClient("gemini-test", 0.2, 100, True, "fake-key")
    yield made
    await made.close()


async def read(client, messages=HELLO):
    return [chunk async for chunk in client.chat_stream(messages)]


async def test_a_turn_with_a_tool_and_a_cut_reply(service, client):
    service.replies = [[part('```json\n{"tool": "look", '), part('"args": {"path": "a"}}\n```', "STOP")],
                       [part("Half", "MAX_TOKENS")], [part(" more", "STOP")]]
    loop, runs = make_loop()
    loop.llm_client = client
    result = await loop.run_turn("task")
    assert runs == ["a"] and str(result) == "Half more"
    path, headers, body = service.requests[1]
    assert path == "/v1beta/models/gemini-test:streamGenerateContent?alt=sse"
    assert headers["x-goog-api-key"] == "fake-key"
    assert [turn["role"] for turn in body["contents"]] == ["user", "model", "user"]
    assert body["systemInstruction"]["parts"][0]["text"] and "tools" not in body
    assert body["generationConfig"] == {"temperature": 0.2, "maxOutputTokens": 100}


async def test_stream_gives_parts_usage_and_reason(service, client):
    thought = part("secret")
    thought["candidates"][0]["content"]["parts"][0]["thought"] = True
    service.replies = [[thought, part("Hel", usage=(7, 1)), part("lo", "STOP", (7, 2)), {"usageMetadata": {
        "promptTokenCount": 7, "candidatesTokenCount": 3}}]]
    assert await read(client) == ["", "Hel", "lo", ""]
    assert (client.prompt_tokens, client.completion_tokens, client.total_tokens) == (7, 3, 10)
    assert client.last_finish_reason == "stop"


async def test_stopping_while_waiting_ends_the_request(service, client):
    service.replies, service.hold = [[part("first")]], True
    stream = client.chat_stream(HELLO)
    assert await asyncio.wait_for(anext(stream), 10) == "first"
    # The user stops while the next part is awaited.
    checks = iter([False, False])
    with pytest.raises(StopRequestedException):
        await run_until(anext(stream), lambda: next(checks, True))
    await stream.aclose()
    await asyncio.wait_for(service.disconnected.wait(), 10)


async def test_closing_between_parts_ends_the_request(service, client):
    service.replies, service.hold = [[part("first"), part("second")]], True
    stream = client.chat_stream(HELLO)
    assert await asyncio.wait_for(anext(stream), 10) == "first"
    await stream.aclose()
    await asyncio.wait_for(service.disconnected.wait(), 10)


async def test_chat_can_ask_for_json(service, client):
    service.replies = [part('{"steps": []}', "STOP", (4, 5))]
    reply = await client.chat(HELLO, response_format={"type": "json_object"})
    assert reply == {"choices": [{"message": {"role": "assistant", "content": '{"steps": []}'}}]}
    path, _, body = service.requests[0]
    assert path == "/v1beta/models/gemini-test:generateContent"
    assert body["generationConfig"]["responseMimeType"] == "application/json"
    assert (client.total_tokens, client.last_finish_reason) == (9, "stop")


@pytest.mark.parametrize("answer,expected", [
    (part(reason="SAFETY"), "Gemini stopped the reply (SAFETY)."),
    (part(reason="SPII"), "Gemini stopped the reply (SPII)."),
    ({"promptFeedback": {"blockReason": "PROHIBITED_CONTENT"}}, "Gemini blocked the request (PROHIBITED_CONTENT)."),
])
@pytest.mark.parametrize("streamed", [True, False])
async def test_filtered_replies_are_explained(service, client, answer, expected, streamed):
    service.replies = [[answer] if streamed else answer]
    with pytest.raises(GeminiError) as error:
        await (read(client) if streamed else client.chat(HELLO))
    assert str(error.value) == expected


@pytest.mark.filterwarnings("ignore:SOMETHING_NEW")
async def test_a_reason_added_later_does_not_break_the_stream(service, client):
    service.replies = [[part("text", "SOMETHING_NEW")], part("text", "SOMETHING_NEW")]
    assert await read(client) == ["text"] and client.last_finish_reason is None
    with pytest.raises(GeminiError, match="SOMETHING_NEW"):
        await client.chat(HELLO)


@pytest.mark.parametrize("streamed", [True, False])
async def test_errors_show_the_message_of_the_service(service, client, streamed):
    service.replies = [failure(400, "INVALID_ARGUMENT", "API key not valid.")]
    with pytest.raises(GeminiError) as error:
        await (read(client) if streamed else client.chat(HELLO))
    kind = "stream" if streamed else "chat"
    assert str(error.value) == f"Error in Gemini {kind}: 400 INVALID_ARGUMENT: API key not valid."
    assert len(service.requests) == 1


async def test_an_error_inside_the_stream(service, client):
    service.replies = [[part("text"), failure(500, "INTERNAL", "It broke.")[1]]]
    with pytest.raises(GeminiError, match="500 INTERNAL: It broke."):
        await read(client)


async def test_an_overloaded_service_is_asked_again(service, client):
    service.replies = [failure(503, "UNAVAILABLE", "Overloaded."), [part("ok", "STOP")]]
    assert await read(client) == ["ok"] and len(service.requests) == 2


async def test_variables_of_other_programs_change_nothing(service, monkeypatch):
    for name, value in (("GOOGLE_API_KEY", "other"), ("GEMINI_API_KEY", "other"), ("GOOGLE_GENAI_USE_VERTEXAI", "true"),
                        ("GOOGLE_GENAI_USE_ENTERPRISE", "true"), ("GOOGLE_CLOUD_PROJECT", "other"),
                        ("GOOGLE_GENAI_API_VERSION", "v1")):
        monkeypatch.setenv(name, value)
    client = GeminiClient("gemini-test", 0.2, 100, True, "fake-key")
    service.replies = [[part("ok", "STOP")]]
    assert await read(client) == ["ok"]
    await client.close()
    path, headers, _ = service.requests[0]
    assert path.startswith("/v1beta/models/") and headers["x-goog-api-key"] == "fake-key"


async def test_close_and_a_missing_key(service, client):
    service.replies = [[part("ok", "STOP")]]
    await read(client)
    await client.close()
    with pytest.raises(GeminiError):
        await read(client)
    empty = GeminiClient("gemini-test", 0.2, 100, True, "")
    with pytest.raises(GeminiError, match="API Key is missing"):
        await read(empty)
    await empty.close()
