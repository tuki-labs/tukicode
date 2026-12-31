"""The interface must be usable with a keyboard, in small windows and with any text."""
import asyncio

import pytest
from textual.widgets import OptionList, RadioSet

from tests.test_app_ui import text_of, ui, wait_until  # noqa: F401
from ui.screens import SetupWizardScreen
from ui.text import render_reply, reveal
from ui.widgets import ChatLog, Prompt


def visible(app) -> str:
    """What the terminal really shows."""
    return "\n".join("".join(segment.text for segment in strip) for strip in app.screen._compositor.render_strips())


@pytest.mark.parametrize("size", [(80, 24), (100, 30), (160, 45), (220, 60)])
async def test_questions_are_fully_visible_in_any_window(ui, size):
    app, display = ui
    async with app.run_test(size=size) as pilot:
        await pilot.pause()
        text = "Security Check\nCommand: " + " ".join(f"word{i}" for i in range(40)) + "\nAllow this action?"
        task = asyncio.create_task(display.confirm_async(text))
        assert await wait_until(pilot, lambda: "Allow this action?" in visible(app)), visible(app)
        assert all(f"word{i}" in visible(app) for i in range(40))
        assert "Type y (yes)" in visible(app)
        await pilot.press("n", "enter")
        assert await task is False


async def test_text_is_wrapped_again_when_the_window_changes(ui):
    app, _ = ui
    async with app.run_test(size=(120, 40)) as pilot:
        app.add_message("assistant", "word " * 60 + "THE-END")
        await pilot.resize_terminal(60, 24)
        chat = app.query_one("#chat-log", ChatLog)
        assert await wait_until(pilot, lambda: chat.size.width < 60 and "THE-END" in visible(app) and
                                max(len(line.text.rstrip()) for line in chat.lines) <= chat.size.width)


async def test_console_choice_of_the_user_wins(ui):
    app, _ = ui
    async with app.run_test(size=(100, 30)) as pilot:
        console = app.query_one("#console-area")
        assert console.has_class("hidden")
        await pilot.press("ctrl+b")
        assert not console.has_class("hidden")
        await pilot.resize_terminal(90, 30)
        await pilot.pause(0.2)
        assert not console.has_class("hidden") and app.query_one("#chat-area").size.width > 30


@pytest.mark.parametrize("answer,expected", [("sí", True), ("Y", True), ("no", False), ("Yes.", True)])
async def test_answers_in_both_languages(ui, answer, expected):
    app, _ = ui
    async with app.run_test(size=(100, 30)) as pilot:
        task = asyncio.create_task(app.confirm_prompt("Question?"))
        await pilot.pause()
        app.query_one("#input-bar", Prompt).value = answer
        await pilot.press("enter")
        assert await task is expected


async def test_other_text_never_answers_and_drafts_survive(ui):
    app, _ = ui
    async with app.run_test(size=(100, 30)) as pilot:
        prompt = app.query_one("#input-bar", Prompt)
        prompt.value = "my draft"
        task = asyncio.create_task(app.confirm_prompt("Question?"))
        await pilot.pause()
        assert prompt.value == ""
        prompt.value = "yesterday I saw it"
        await pilot.press("enter")
        await pilot.pause()
        assert not task.done() and prompt.value == "yesterday I saw it"
        prompt.value = "n"
        await pilot.press("enter")
        assert await task is False and prompt.value == "my draft"


async def test_clearing_the_screen_keeps_a_pending_question(ui):
    app, _ = ui
    async with app.run_test(size=(100, 30)) as pilot:
        task = asyncio.create_task(app.confirm_prompt("Command: important"))
        await pilot.pause()
        await pilot.press("ctrl+l")
        assert await wait_until(pilot, lambda: "Command: important" in visible(app))
        app._confirm_future.set_result(False)
        await task


async def test_several_lines_are_sent_complete(ui):
    from unittest.mock import AsyncMock
    from textual.events import Paste
    app, _ = ui
    app.controller.process_input = AsyncMock()
    async with app.run_test(size=(100, 30)) as pilot:
        prompt = app.query_one("#input-bar", Prompt)
        app.post_message(Paste("Traceback:\n  line 1\n  line 2"))
        await pilot.pause()
        await pilot.press("ctrl+j", *"fix", "enter")
        await pilot.pause()
        app.controller.process_input.assert_awaited_once_with("Traceback:\n  line 1\n  line 2\nfix")
        await pilot.press("ctrl+up")
        assert prompt.value.endswith("fix")


async def test_reading_earlier_messages_is_not_interrupted(ui):
    app, _ = ui
    async with app.run_test(size=(100, 30)) as pilot:
        for i in range(80):
            app.add_message("system", f"message {i}")
        chat = app.query_one("#chat-log", ChatLog)
        assert await wait_until(pilot, lambda: "message 79" in visible(app))
        await pilot.press("pageup", "pageup")
        await pilot.pause()
        position = chat.scroll_y
        app.add_message("assistant", "new reply")
        app.update_active_response("text " * 300)
        await pilot.pause(0.2)
        assert chat.scroll_y == position
        app.finish_streaming("assistant", "")
        await pilot.press(*["pagedown"] * 8)
        app.add_message("system", "newest")
        assert await wait_until(pilot, lambda: "newest" in visible(app))


async def test_long_streamed_reply_shows_its_end(ui):
    app, _ = ui
    async with app.run_test(size=(100, 30)) as pilot:
        for count in (5, 60):
            app.update_active_response("\n".join(f"row {i}" for i in range(count)))
            await pilot.pause(0.1)
        assert await wait_until(pilot, lambda: "row 59" in visible(app))


async def test_interrupted_reply_leaves_nothing_running(ui):
    app, display = ui

    async def broken():
        yield "<thinking>idea</thinking>partial"
        raise ConnectionError("lost")
    async with app.run_test(size=(100, 30)) as pilot:
        with pytest.raises(ConnectionError):
            await display.stream_response(broken())
        await pilot.pause(0.2)
        assert not app.query_one("#thinking-area").has_class("visible")
        assert not app.query_one("#active-area").has_class("visible")


async def test_text_tool_calls_are_not_shown_as_a_reply(ui):
    app, display = ui
    reply = 'I will write it.\n```json\n{"tool": "write_file", "args": {"content": "SECRET-BODY"}}\n```'

    async def stream():
        yield reply
    async with app.run_test(size=(120, 30)) as pilot:
        assert await display.stream_response(stream(), text_calls=True) == reply
        assert await wait_until(pilot, lambda: "I will write it." in visible(app))
        assert "SECRET-BODY" not in visible(app)
        await display.stream_response(stream())  # Quoted by a model with real tool calls.
        assert await wait_until(pilot, lambda: "SECRET-BODY" in visible(app))


async def test_messages_while_working_are_kept(ui):
    app, _ = ui
    async with app.run_test(size=(100, 30)) as pilot:
        app._is_running = True
        prompt = app.query_one("#input-bar", Prompt)
        prompt.value = "next question"
        await pilot.press("enter")
        assert await wait_until(pilot, lambda: "still working" in visible(app))
        assert prompt.value == "next question"
        prompt.value = "/help"
        await pilot.press("enter")
        assert await wait_until(pilot, lambda: "Commands" in text_of(app.query_one("#chat-log")))


async def test_ctrl_c_stops_first_and_exits_on_the_second_press(ui):
    app, _ = ui
    stopped = []
    app.controller.stop_agent = lambda: stopped.append(True)
    async with app.run_test(size=(100, 30)) as pilot:
        app._is_running = True
        await pilot.press("ctrl+c")
        assert stopped and app._exit is False
        app.push_screen(SetupWizardScreen(app.controller.config))
        assert await wait_until(pilot, lambda: isinstance(app.screen, SetupWizardScreen))
        await pilot.press("ctrl+c")  # Closes the dialog only.
        assert await wait_until(pilot, lambda: not isinstance(app.screen, SetupWizardScreen)) and app._exit is False
        app._exit_requested_at = 0
        await pilot.press("ctrl+c", "ctrl+c")
        assert app._exit is True


async def test_slash_from_another_panel_starts_a_command(ui):
    app, _ = ui
    async with app.run_test(size=(160, 45)) as pilot:
        app.query_one("#chat-log").focus()
        await pilot.press("/", *"help")
        assert app.query_one("#input-bar", Prompt).value == "/help"


async def test_explorer_adds_the_path_to_the_draft(ui, tmp_path):
    from types import SimpleNamespace
    app, _ = ui
    async with app.run_test(size=(160, 45)):
        prompt = app.query_one("#input-bar", Prompt)
        prompt.value = "Explain"
        app.on_directory_tree_file_selected(SimpleNamespace(path=tmp_path / "my file.py"))
        assert prompt.value == 'Explain "my file.py" ' and not app._is_running


async def test_command_errors_do_not_close_the_application(ui):
    app, _ = ui
    def fail(*args, **kwargs):
        raise OSError("read-only file")
    app.controller.config.save = fail
    async with app.run_test(size=(100, 30)) as pilot:
        await app.handle_command("/risk low")
        assert await wait_until(pilot, lambda: "/risk failed: read-only file" in visible(app))
        assert app.controller.config.agent.risk_level == "high"


async def test_copy_selects_the_requested_block(ui, monkeypatch):
    import pyperclip
    app, _ = ui
    copied = []
    monkeypatch.setattr(pyperclip, "copy", copied.append)
    async with app.run_test(size=(100, 30)):
        app.add_message("assistant", "A\n```py\none\n```\nB\n```\ntwo\n```")
        for command in ("/copy", "/copy 1", "/copy 3", "/copy all"):
            await app.handle_command(command)
    assert copied[:2] == ["two\n", "one\n"] and copied[2].startswith("A\n") and len(copied) == 3


async def test_new_conversation_forgets_the_old_one(ui, monkeypatch, tmp_path):
    app, _ = ui
    monkeypatch.setattr("config.get_app_dir", lambda: tmp_path)
    app.controller.context.add_message("user", "old")
    async with app.run_test(size=(100, 30)):
        await app.handle_command("/new")
    assert not app.controller.context.messages and app.controller.session_id is None
    assert app.controller.get_history()[0][2] == "old"


async def test_failed_tools_are_mentioned_in_the_chat(ui):
    from tools.base import ToolResult
    app, display = ui
    async with app.run_test(size=(100, 30)) as pilot:
        display.show_tool_result("write_file", ToolResult(False, "", "disk full\ndetails"))
        assert await wait_until(pilot, lambda: "write_file: disk full" in visible(app))


async def test_wizard_works_with_the_keyboard_in_a_small_window(ui):
    app, _ = ui
    results = []
    async with app.run_test(size=(80, 24)) as pilot:
        wizard = SetupWizardScreen(app.controller.config)
        app.push_screen(wizard, results.append)
        assert await wait_until(pilot, lambda: isinstance(app.focused, RadioSet) and "Next" in visible(app))
        await pilot.press("down", "down", "down", "enter")
        assert await wait_until(pilot, lambda: getattr(app.focused, "id", "") == "key-input")
        assert "Step 2 of 4" in visible(app) and wizard.chosen_provider == "anthropic"
        await pilot.press(*"fake-key-123", "enter")
        assert await wait_until(pilot, lambda: getattr(app.focused, "id", "") == "model-input")
        assert wizard.query_one("#suggested-models", OptionList).option_count == 3
        await pilot.press("enter")
        assert await wait_until(pilot, lambda: "Ready to save" in visible(app))
        assert "Step 4 of 4" in visible(app) and "fake-key" not in visible(app)
        await pilot.press("enter")
        await pilot.pause()
    assert results[0]["key"] == "fake-key-123" and results[0]["model"].startswith("claude-")


@pytest.mark.parametrize("setting", ["none", "full"])
async def test_mascot_can_stay_still(ui, setting):
    app, _ = ui
    app.controller.config.agent.animations = setting == "full"
    updates = []
    app.anim.get_current_frame = lambda: updates.append(1) or ["x"]
    async with app.run_test(size=(160, 45)) as pilot:
        if setting == "full":
            assert await wait_until(pilot, lambda: len(updates) > 1)
        else:
            await pilot.pause(0.6)
            assert len(updates) == 1


def test_hidden_characters_are_revealed():
    assert reveal("rm x\x1b[1A\x1b[2Kls\u202e") == "rm x␛[1A␛[2Kls\ufffd"
    assert reveal("tab\tline\n") == "tab\tline\n"


def test_markdown_keeps_tags_lines_and_addresses():
    import io
    from rich.console import Console
    out = Console(file=io.StringIO(), width=80)
    out.print(render_reply("# Title\nUse <Button> and List<String>\nsecond line [site](https://a.b)\n\x1b]52;c;eA==\x07"))
    text = out.file.getvalue()
    assert "<Button> and List<String>" in text and "https://a.b" in text and "\x1b" not in text
    assert any(line.strip().startswith("second line") for line in text.splitlines())


async def test_fast_streamed_text_is_followed_until_the_user_scrolls_up(ui):
    app, _ = ui
    async with app.run_test(size=(100, 30)) as pilot:
        area = app.query_one("#active-area")
        for count in (5, 40, 80, 120):
            app.update_active_response("\n".join(f"row {i}" for i in range(count)))
            await pilot.pause(0)  # The next piece arrives while the panel is still adapting.
        assert await wait_until(pilot, lambda: "row 119" in visible(app)), area.scroll_y
        area.focus()
        await pilot.press("pageup")
        assert await wait_until(pilot, lambda: "row 119" not in visible(app) and area.scroll_y == area.scroll_target_y)
        position = area.scroll_y
        app.update_active_response("\n".join(f"row {i}" for i in range(200)))
        await pilot.pause(0.2)
        assert area.scroll_y == position
        app.finish_streaming("assistant", "")
        app.update_active_response("\n".join(f"next {i}" for i in range(90)))
        assert await wait_until(pilot, lambda: "next 89" in visible(app))  # A new reply is followed again.
