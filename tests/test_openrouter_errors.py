import httpx
import pytest

from agent.openrouter_client import OpenRouterClient, OpenRouterError


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_access_error_preserves_reason_redacts_key_and_does_not_retry(stream):
    key = "sk-or-v1-fake-test-secret"
    calls = []
    def handler(request):
        calls.append(request)
        return httpx.Response(403, json={"error": {
            "message": f"This model is only available on agentic harnesses. Credential: {key}",
        }})
    client = OpenRouterClient("vendor/restricted:free", 0, 20, stream, key)
    await client._client.aclose()
    client._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        with pytest.raises(OpenRouterError) as failure:
            if stream:
                async for _ in client.chat_stream([{"role": "user", "content": "Hello"}]):
                    pass
            else:
                await client.chat([{"role": "user", "content": "Hello"}])
        assert "403" in str(failure.value)
        assert "only available on agentic harnesses" in str(failure.value)
        assert "Choose another model" in str(failure.value)
        assert key not in str(failure.value)
        assert len(calls) == 1
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_non_json_error_does_not_dump_html():
    client = OpenRouterClient("vendor/model", 0, 20, True, "fake-key")
    try:
        response = httpx.Response(403, text="<html>proxy error</html>")
        with pytest.raises(OpenRouterError, match="no JSON error details") as failure:
            client._handle_error_response(response)
        assert "<html>" not in str(failure.value)
    finally:
        await client.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("failures,calls_expected", [(2, 3), (99, 5)])
async def test_stream_retries_when_connection_cannot_be_established(monkeypatch, failures, calls_expected):
    from unittest.mock import AsyncMock
    monkeypatch.setattr("agent.openrouter_client.asyncio.sleep", AsyncMock())
    calls = []
    def handler(request):
        calls.append(request)
        if len(calls) <= failures:
            raise httpx.ConnectError("[Errno 11001] getaddrinfo failed", request=request)
        return httpx.Response(200, text='data: {"choices":[{"delta":{"content":"Hello"}}]}\n\ndata: [DONE]\n\n')
    client = OpenRouterClient("vendor/model", 0, 20, True, "fake-key")
    await client._client.aclose()
    client._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    received = []
    try:
        if failures > 5:
            with pytest.raises(OpenRouterError, match="Check your internet connection"):
                async for chunk in client.chat_stream([]):
                    received.append(chunk)
        else:
            async for chunk in client.chat_stream([]):
                received.append(chunk)
            assert received == ["Hello"]
        assert len(calls) == calls_expected
    finally:
        await client.close()
