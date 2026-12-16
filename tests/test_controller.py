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
