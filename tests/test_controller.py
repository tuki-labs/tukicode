import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from core.controller import TukiController


@pytest.mark.asyncio
async def test_new_operation_resets_stop_after_previous_operation_finished():
    controller = TukiController.__new__(TukiController)
    controller._processing = False
    controller.mode = "chat"
    controller.agent_loop = SimpleNamespace(_stop_requested=True)
    controller.display = MagicMock()
    controller.display.should_stop = True
    controller._run_chat = AsyncMock()
    await controller.process_input("resume")
    assert controller.agent_loop._stop_requested is False
    assert controller.display.should_stop is False
    assert controller._processing is False
    controller._run_chat.assert_awaited_once_with("resume")


@pytest.mark.asyncio
async def test_concurrent_request_cannot_clear_stop_or_start_another_operation():
    controller = TukiController.__new__(TukiController)
    controller._processing = False
    controller.mode = "chat"
    controller.agent_loop = SimpleNamespace(_stop_requested=False)
    controller.display = MagicMock()
    entered, release = asyncio.Event(), asyncio.Event()
    async def work(_):
        entered.set()
        await release.wait()
    controller._run_chat = AsyncMock(side_effect=work)
    task = asyncio.create_task(controller.process_input("first"))
    await entered.wait()
    controller.stop_agent()
    await controller.process_input("second")
    assert controller.agent_loop._stop_requested is True
    assert controller._run_chat.await_count == 1
    release.set()
    await task
    assert controller._processing is False


def plan_controller(tmp_path, confirm=False):
    from agent.state import PlannerState
    controller = TukiController.__new__(TukiController)
    controller.display = MagicMock()
    controller.display.confirm_async = AsyncMock(return_value=confirm)
    controller.planner_state = PlannerState(str(tmp_path))
    controller.planner = SimpleNamespace(generate_plan=AsyncMock(return_value=[{"description": "new step"}]))
    controller.executor = SimpleNamespace(execute_plan=AsyncMock())
    return controller


@pytest.mark.asyncio
async def test_rejected_plan_is_discarded(tmp_path):
    controller = plan_controller(tmp_path)
    await controller._run_plan("request")
    controller.executor.execute_plan.assert_not_awaited()
    assert controller.planner_state.state["plan"] == []
    assert not (tmp_path / "planner_state.json").exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("status,resumed", [
    ("idle", False), ("pending_confirmation", False),
    ("building", True), ("paused", True), ("blocked", True),
])
async def test_build_resumes_only_started_plans(tmp_path, status, resumed):
    controller = plan_controller(tmp_path)
    controller.planner_state.set_plan([{"description": "old step"}])
    controller.planner_state.state["status"] = status
    controller.display.confirm_async = AsyncMock(return_value=True)
    await controller._run_build("new request")
    assert controller.planner_state.state["plan"][0]["description"] == ("old step" if resumed else "new step")
    assert controller.planner.generate_plan.await_count == (0 if resumed else 1)
    controller.executor.execute_plan.assert_awaited_once()


@pytest.mark.asyncio
async def test_risk_command_changes_and_saves_limit():
    from config import Config
    from ui.app import TukiApp
    settings = Config()
    settings.save = MagicMock()
    app = SimpleNamespace(controller=SimpleNamespace(config=settings), add_message=MagicMock())
    await TukiApp.handle_command(app, "/risk medium")
    assert settings.agent.risk_level == "medium"
    await TukiApp.handle_command(app, "/risk extreme")
    assert settings.agent.risk_level == "medium"
    settings.save.assert_called_once()


def model_controller():
    from config import Config
    controller = TukiController.__new__(TukiController)
    controller.config = Config()
    controller.config.save = MagicMock()
    controller.agent_loop = SimpleNamespace()
    controller.planner = SimpleNamespace()
    return controller


@pytest.mark.parametrize("provider", ["gemini", "anthropic"])
def test_chosen_cloud_model_is_used_and_saved(provider):
    controller = model_controller()
    getattr(controller.config, provider).api_key = "fake-key"
    client = controller.switch_model(provider, "chosen-model")
    assert client.model_name == "chosen-model"
    assert controller.agent_loop.llm_client is client
    assert getattr(controller.config, provider).model == controller.config.model.name == "chosen-model"


def test_failed_switch_keeps_previous_model():
    controller = model_controller()
    before = controller.config.model.name
    with pytest.raises(ValueError):
        controller.switch_model("anthropic", "chosen-model")
    assert (controller.config.model.provider, controller.config.model.name) == ("ollama", before)


@pytest.mark.parametrize("model,provider", [
    ("anthropic/claude-sonnet", "openrouter"), ("google/gemini-pro", "openrouter"),
    ("claude-sonnet", "anthropic"), ("gemini-pro", "gemini"), ("llama3:8b", "ollama"),
])
def test_model_name_selects_provider(model, provider):
    assert model_controller().guess_provider(model) == provider


def test_saving_a_session_twice_keeps_one_row(tmp_path, monkeypatch):
    from agent.context import ConversationContext
    from config import Config
    from tools.registry import registry
    monkeypatch.setattr("config.get_app_dir", lambda: tmp_path)
    monkeypatch.chdir(tmp_path)
    controller = TukiController(Config(), SimpleNamespace(model_name="m"), registry,
                                ConversationContext(1000), MagicMock())
    controller.context.add_message("user", "hello")
    controller.save_session()
    controller.context.add_message("assistant", "bye")
    controller.save_session()
    rows = controller.get_history()
    assert len(rows) == 1 and rows[0][0] == controller.session_id


@pytest.mark.parametrize("models", [None, [], ["llama3:8b"]])
def test_models_command_lists_local_and_cloud_models(monkeypatch, models):
    import config
    import tuki
    from typer.testing import CliRunner
    settings = config.Config()
    settings.model.provider, settings.model.name = "gemini", "gemini-active"
    settings.gemini.api_key = settings.openrouter.api_key = "fake-key"
    settings.openrouter.model = "vendor/inactive"
    monkeypatch.setattr(config, "_config_instance", settings)
    monkeypatch.setattr("agent.ollama_client.OllamaClient.is_available", AsyncMock(return_value=models is not None))
    monkeypatch.setattr("agent.ollama_client.OllamaClient.list_models", AsyncMock(return_value=models or []))
    result = CliRunner().invoke(tuki.app, ["models"])
    assert result.exit_code == 0, result.output
    assert "gemini-active (Active)" in result.output and "vendor/inactive (Inactive)" in result.output
    expected = "not available" if models is None else "llama3:8b" if models else "No local models"
    assert expected in result.output


@pytest.mark.asyncio
async def test_declining_an_old_plan_makes_a_new_one(tmp_path):
    controller = plan_controller(tmp_path)
    controller.planner_state.set_plan([{"description": "old step"}])
    controller.planner_state.state["status"] = "paused"
    await controller._run_build("something else")
    assert controller.planner_state.state["plan"][0]["description"] == "new step"


def test_plans_live_outside_the_project_and_must_be_well_formed(tmp_path, monkeypatch):
    from agent.state import PlannerState
    monkeypatch.setattr("config.get_app_dir", lambda: tmp_path / "app")
    state = PlannerState.for_workspace(tmp_path / "project")
    assert (tmp_path / "app") in state.state_file.parents
    state.set_plan([{"description": "step"}])
    assert PlannerState.for_workspace(tmp_path / "project").load()
    state.state_file.write_text('{"status": "paused", "plan": ["x"]}')
    assert not PlannerState.for_workspace(tmp_path / "project").load()


def test_empty_or_private_sessions_are_not_saved():
    from config import Config
    controller = TukiController.__new__(TukiController)
    controller.config = Config()
    controller.context = SimpleNamespace(get_messages=lambda: [{"role": "system", "content": "s"}])
    assert controller.save_session() is False
    controller.config.history.save_conversations = False
    controller.context = SimpleNamespace(get_messages=lambda: [{"role": "user", "content": "secret"}])
    assert controller.save_session() is False
