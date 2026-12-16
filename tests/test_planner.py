import pytest
import json
from unittest.mock import AsyncMock, MagicMock
from agent.planner import Planner

@pytest.mark.asyncio
async def test_generate_plan_success():
    # Mock LLM Client
    llm_client = AsyncMock()
    llm_client.chat.return_value = {
        "choices": [{
            "message": {
                "content": "<thinking>I need to create a simple plan.</thinking>\n```json\n[{\"description\": \"Step 1\"}, {\"description\": \"Step 2\"}]\n```"
            }
        }]
    }
    
    # Mock Display
    display = MagicMock()
    
    planner = Planner(llm_client, display)
    plan = await planner.generate_plan("Test request", "Test CWD")
    
    assert len(plan) == 2
    assert plan[0]["description"] == "Step 1"
    assert plan[1]["description"] == "Step 2"
    display.show_thinking.assert_called_once()

@pytest.mark.asyncio
async def test_generate_plan_retry_on_invalid_json():
    # Mock LLM Client to fail once then succeed
    llm_client = AsyncMock()
    llm_client.chat.side_effect = [
        {
            "choices": [{
                "message": {
                    "content": "Invalid JSON here"
                }
            }]
        },
        {
            "choices": [{
                "message": {
                    "content": "```json\n[{\"description\": \"Fixed Step\"}]\n```"
                }
            }]
        }
    ]
    
    display = MagicMock()
    planner = Planner(llm_client, display)
    
    plan = await planner.generate_plan("Test request", "Test CWD")
    
    assert len(plan) == 1
    assert plan[0]["description"] == "Fixed Step"
    assert llm_client.chat.call_count == 2


@pytest.mark.parametrize("reply,expected", [
    ('{"steps": [{"description": "A"}, {"description": "B"}]}', ["A", "B"]),
    ('{"description": "Crear rechazado.txt"}', ["Crear rechazado.txt"]),
    ('{"plan": ["A", "B"]}', ["A", "B"]),
    ('{"reasoning": "x", "actions": [{"description": "A"}]}', ["A"]),
    ('[{"description": "A [1]"}]', ["A [1]"]),
    ('Here is the plan [draft]:\n```json\n{"steps": [{"description": "A"}]}\n```\nDone', ["A"]),
])
@pytest.mark.asyncio
async def test_plan_formats_returned_by_models(reply, expected):
    client = AsyncMock()
    client.chat.return_value = {"choices": [{"message": {"content": reply}}]}
    plan = await Planner(client, MagicMock()).generate_plan("request", "cwd")
    assert [step["description"] for step in plan] == expected
    assert client.chat.await_count == 1


@pytest.mark.parametrize("reply", ['{"steps": []}', '{"steps": [{"description": "A"}, {"other": 1}]}', "{}", "", '{"steps": [',
                                   '{"steps": [{"description": "A"}, {"descri',
                                   '{"steps": [{"description": "A"} {"description": "B"}]}',
                                   '[{"description": "A"}, {"description": "B"'])
@pytest.mark.asyncio
async def test_unusable_plan_is_explained_to_the_model_and_rejected(reply):
    client = AsyncMock()
    client.chat.return_value = {"choices": [{"message": {"content": reply}}]}
    with pytest.raises(Exception, match="Failed to generate valid plan"):
        await Planner(client, MagicMock()).generate_plan("request", "cwd")
    assert client.chat.await_count == 3
    assert "not a usable plan" in client.chat.await_args.args[0][-1]["content"]


@pytest.mark.asyncio
async def test_prompt_requests_the_object_required_by_json_mode():
    client = AsyncMock()
    client.chat.return_value = {"choices": [{"message": {"content": '{"steps": ["A"]}'}}]}
    await Planner(client, MagicMock()).generate_plan("request", "cwd")
    prompt = client.chat.await_args.args[0][0]["content"]
    assert client.chat.await_args.kwargs["response_format"] == {"type": "json_object"}
    assert '{"steps": [' in prompt and "JSON array" not in prompt
