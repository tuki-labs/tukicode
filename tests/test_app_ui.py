import asyncio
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
        await pilot.pause(0.3)
