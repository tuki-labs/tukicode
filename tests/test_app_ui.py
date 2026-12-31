import asyncio
import json
import shlex
import subprocess
import sys
from types import SimpleNamespace

import pytest
from textual.widgets import DirectoryTree, RichLog, Static

from agent.context import ConversationContext
from config import Config
from core.controller import TukiController
from tools.base import ToolResult
from tools.registry import registry
from tools.shell_tools import run_shell, set_display
from ui.app import TukiApp
from ui.display import TukiDisplay


@pytest.fixture
def ui(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    display = TukiDisplay()
    controller = TukiController(Config(), SimpleNamespace(model_name="m"), registry,
                                ConversationContext(1000), display)
    yield TukiApp(controller), display
    set_display(None)


def text_of(log):
    return "\n".join(line.text for line in log.lines)


async def wait_until(pilot, condition, timeout=10):
    for _ in range(int(timeout / 0.05)):
        await pilot.pause(0.05)
        if condition():
            return True
    return False


@pytest.mark.asyncio
async def test_edit_shows_diff_and_new_file_appears_in_explorer(ui, tmp_path):
    app, display = ui
    async with app.run_test(size=(160, 50)) as pilot:
        tree, chat = app.query_one(DirectoryTree), app.query_one("#chat-log", RichLog)
        display.show_diff("--- a/hola.txt\n+++ b/hola.txt\n-niño\n+niña")
        (tmp_path / "hola.txt").write_text("x")
        display.show_tool_result("write_file", ToolResult(True, "written"))
        names = lambda: [str(node.label) for node in tree.root.children]
        assert await wait_until(pilot, lambda: "hola.txt" in names())
        assert "+niña" in text_of(chat)
        assert "Syntax object" not in text_of(chat)
        assert app.query_one(".console-header", Static).content_size.height == 1


@pytest.mark.asyncio
async def test_console_shows_output_while_command_is_running(ui, tmp_path):
    app, display = ui
    source = "import time; print('first-part', flush=True); time.sleep(3); print('second-part')"
    args = [sys.executable, "-c", source]
    command = subprocess.list2cmdline(args) if sys.platform == "win32" else shlex.join(args)
    async with app.run_test(size=(160, 50)) as pilot:
        console = app.query_one("#console-log", RichLog)
        task = asyncio.create_task(asyncio.to_thread(run_shell, command, str(tmp_path), 20))
        assert await wait_until(pilot, lambda: "first-part" in text_of(console))
        assert not task.done()
        result = await task
        display.show_tool_result("run_shell", result)
        assert await wait_until(pilot, lambda: "second-part" in text_of(console))
        assert text_of(console).count("first-part") == 1


@pytest.mark.asyncio
async def test_updates_arriving_while_the_interface_closes_are_ignored(ui):
    app, display = ui
    async with app.run_test(size=(160, 50)) as pilot:
        # Widgets are removed before timers and queued updates stop.
        await app.screen.remove_children()
        app.update_mascot()
        display.show_tool_result("write_file", ToolResult(True, "written"))
        display.print("late message")
        app.update_status()
        app.add_message("system", "late message")
        app.on_input_changed(SimpleNamespace(value="/risk"))
        app.on_input_changed(SimpleNamespace(value="text"))
        await pilot.pause(0.3)


LITERALS = ["Edit app/[id]/page.tsx", "Edit [/users] route", "echo [red]x :bomb: [link", "C:\\dir\\"]


@pytest.mark.asyncio
@pytest.mark.parametrize("literal", LITERALS)
async def test_external_text_is_shown_literally(ui, literal):
    from unittest.mock import AsyncMock
    app, display = ui
    controller = app.controller
    async with app.run_test(size=(160, 80)) as pilot:
        chat = app.query_one("#chat-log", RichLog)
        shown = lambda selector: app.query_one(selector, Static).render().plain

        async def expect(count=1):
            assert await wait_until(pilot, lambda: text_of(chat).count(literal) == count, 3), text_of(chat)
            chat.clear()

        for role in ("assistant", "user", "tool_result", "error"):
            app.add_message(role, literal)
            await expect()
        display.show_error(literal)
        await expect()
        with display.show_spinner("Executing run_shell", details=literal):
            await expect()
        display.show_history_table([(1, "date", literal, "model", 5)])
        await expect()
        controller.get_history = lambda limit: [(1, "date", literal, "model")]
        app.show_history()
        await expect()

        app.set_thinking(literal, True)
        app.update_active_response(literal)
        assert literal in shown("#thinking-panel") and literal in shown("#active-response")

        # A rejected plan, then the same plan executed in Build mode.
        controller.planner.generate_plan = AsyncMock(return_value=[{"description": literal}])
        task = asyncio.create_task(controller._run_plan("request"))
        assert await wait_until(pilot, lambda: app._confirm_future is not None)
        await expect()
        app._confirm_future.set_result(False)
        await task
        controller.executor.agent_loop.run_turn = AsyncMock(side_effect=RuntimeError("stop"))
        await controller._run_build("request")
        await expect(2)  # The plan and its task.


@pytest.mark.asyncio
@pytest.mark.parametrize("literal", LITERALS)
@pytest.mark.parametrize("tool,argument", [("run_shell", "command"), ("read_file", "path")])
async def test_security_check_shows_exactly_what_will_run(ui, literal, tool, argument):
    from unittest.mock import AsyncMock
    app, display = ui
    loop = app.controller.agent_loop
    loop.llm_client = SimpleNamespace(supports_tool_calling=True)
    loop._chat_and_stream = AsyncMock(return_value={"choices": [{"message": {"content": None, "tool_calls": [
        {"id": "1", "function": {"name": tool, "arguments": json.dumps({argument: literal})}}]}}]})
    async with app.run_test(size=(160, 80)) as pilot:
        chat = app.query_one("#chat-log", RichLog)
        task = asyncio.create_task(loop.run_turn("request"))
        assert await wait_until(pilot, lambda: app._confirm_future is not None or task.done())
        assert not task.done(), task.result()
        assert await wait_until(pilot, lambda: f"{argument.title()}: {literal}" in text_of(chat), 3), text_of(chat)
        app._confirm_future.set_result(False)
        assert (await task).status == "cancelled"


@pytest.mark.asyncio
async def test_help_shows_the_available_levels(ui):
    app, _ = ui
    async with app.run_test(size=(160, 80)) as pilot:
        await app.handle_command("/help")
        chat, status = app.query_one("#chat-log", RichLog), app.query_one("#status-bar", Static)
        assert await wait_until(pilot, lambda: text_of(chat).count("[low|medium|high]") == 2)
        app.query_one("#input-bar").value = "/risk"
        assert await wait_until(pilot, lambda: "[low|medium|high]" in status.render().plain)
