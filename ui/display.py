"""Connects the agent with the interface, or with a plain terminal when there is none."""
import asyncio
import re
import time
from contextlib import nullcontext

from rich.console import Console
from rich.markdown import Markdown
from rich.panel import Panel
from rich.syntax import Syntax
from rich.table import Table
from rich.text import Text
from textual.css.query import NoMatches

from agent.parser import FinalResponse, extract_thinking, parse_response
from agent.result import StopRequestedException
from tools.base import ToolResult
from ui.text import reveal, safe_text

# From here on, a streamed reply is a tool call and not something to read.
_CALL = re.compile(r'(?:```[ \t]*\w*\s*)?\[?\s*\{\s*"tool"\s*:')
MAX_DIFF_LINES = 400


class TukiDisplay:
    def __init__(self, on_output=None, on_confirm=None):
        self.app = None
        self.console = Console()
        self.should_stop = False

    # =============================
    # 🔗 CONEXIÓN CON TEXTUAL APP
    # =============================
    def set_app(self, app):
        self.app = app

    def _call_ui(self, func, *args):
        if self.app:
            def _run():
                try:
                    return func(*args)
                except NoMatches:
                    return None  # The interface closed before this update ran.

            self.app.call_later(_run)

    # =============================
    # 🖥️ CONSOLA EN VIVO (CRÍTICO)
    # =============================
    def update_console(self, text: str):
        """Append raw text to the console."""
        def write():
            self.app.query_one("#console-log").write(safe_text(text, ansi=True))
        self._call_ui(write)

    def set_console_screen(self, text: str):
        """Replace the console with a snapshot of the terminal, so that menus and QR codes look right."""
        def replace():
            log = self.app.query_one("#console-log")
            log.clear()
            log.write(safe_text(text))
        self._call_ui(replace)

    # =============================
    # 🧠 PRINT GENERAL
    # =============================
    def print(self, text):
        """Show a message. Strings may contain markup; pass a Text for anything
        written by the model, the user or a file, so brackets stay literal."""
        if self.app:
            self._call_ui(self.app.add_message, "system", text if isinstance(text, Text) else str(text))
        else:
            self.console.print(text)

    # =============================
    # 💬 STREAM IA
    # =============================
    async def stream_response(self, chunk_generator, text_calls: bool = False) -> str:
        """Show a reply while it arrives and return it unchanged.

        text_calls: the model writes tool calls as text; they are not shown as part of the reply.
        """
        full, shown_at = "", 0.0
        self.show_thinking("Tuki is thinking...")
        try:
            async for chunk in chunk_generator:
                if self.should_stop:
                    raise StopRequestedException("User requested stop")
                full += chunk
                if not self.app or not chunk or time.monotonic() - shown_at < 0.05:
                    continue  # Drawing every small piece would slow down long replies.
                shown_at = time.monotonic()
                thinking, reply = extract_thinking(full, truncated=True)
                if text_calls and (call := _CALL.search(reply)):
                    reply = reply[:call.start()].strip()
                self.show_thinking(thinking or "Tuki is thinking...", bool(thinking) or not reply)
                self._call_ui(self.app.update_active_response, reply)
        except BaseException as error:  # Also a cancelled request: nothing may look as if it were still running.
            partial = extract_thinking(full, truncated=True)[1] if isinstance(error, StopRequestedException) else ""
            self._finish_stream(partial, text_calls)
            raise
        self._finish_stream(extract_thinking(full)[1], text_calls)
        return full

    def _finish_stream(self, reply: str, text_calls: bool):
        if text_calls and not isinstance(parse_response(reply, use_native=False), FinalResponse):
            reply = reply[:_CALL.search(reply).start()].strip()
        self.show_thinking("", False)
        if self.app:
            self._call_ui(self.app.finish_streaming, "assistant", reply)
        elif reply:
            self.console.print(Markdown(reveal(reply)))

    # =============================
    # 🧩 TOOL RESULT
    # =============================
    def show_tool_result(self, tool_name: str, result: ToolResult):
        content = result.output if result.success else result.error

        if self.app and tool_name in ("write_file", "delete_file", "delete_directory",
                                      "run_shell", "get_process_output"):
            self._call_ui(self.app.refresh_files)

        if not result.success:
            # The console may be hidden, and its next output would erase the error.
            self.show_error(f"{tool_name}: {(content or 'failed').strip().splitlines()[0][:300]}")
        if tool_name in ("run_shell", "get_process_output"):
            # Replace the live view; appending would repeat its output.
            output = "\n".join(part for part in (result.output, result.error) if part)
            if output:
                self.set_console_screen(output)
            return
        if not result.success:
            return
        if tool_name in ("write_file", "patch_file", "read_file", "list_dir", "get_project_tree"):
            if content:
                self.update_console(content)
            return

        # 👉 Chat
        if content and len(content) > 1500:
            content = content[:1500] + "\n... [TRUNCATED]"

        msg = f"{tool_name}: Success\n{content}"

        if self.app:
            self._call_ui(self.app.add_message, "tool_result", msg)
        else:
            self.console.print(safe_text(msg))

    # =============================
    # 🧠 THINKING
    # =============================
    def show_thinking(self, text: str, visible: bool = True):
        if self.app:
            self._call_ui(self.app.set_thinking, text, visible)
        else:
            if visible and text:
                self.console.print(Panel(Text(text), title="Thinking", border_style="dim"))

    # =============================
    # 🔍 DIFF
    # =============================
    def show_diff(self, diff_text: str):
        lines = diff_text.splitlines()
        if len(lines) > MAX_DIFF_LINES:
            lines = lines[:MAX_DIFF_LINES] + [f"... {len(lines) - MAX_DIFF_LINES} more lines of this change are not shown"]
        syntax = Syntax(reveal("\n".join(lines)), "diff", theme="monokai", word_wrap=True)
        if self.app:
            self._call_ui(self.app.add_message, "system", syntax)
        else:
            self.console.print(syntax)

    # =============================
    # 📜 HISTORY
    # =============================
    def show_history_table(self, rows):
        table = Table(title="Conversation History")
        table.add_column("ID", style="cyan")
        table.add_column("Date", style="magenta")
        table.add_column("Title", style="green")
        table.add_column("Model", style="blue")
        table.add_column("Tokens", style="yellow")

        for r in rows:
            table.add_row(*(safe_text(str(value)) for value in r[:5]))

        if self.app:
            self._call_ui(self.app.add_message, "system", table)
        else:
            self.console.print(table)

    # =============================
    # ❓ CONFIRM
    # =============================
    async def confirm_async(self, message: str | Text) -> bool:
        if self.app:
            # Messages are queued: write them all before the question about them.
            written = asyncio.get_running_loop().create_future()
            self.app.call_later(lambda: written.done() or written.set_result(None))
            await written
            return await self.app.confirm_prompt(message)
        return False  # Nobody can answer, so nothing may be approved.

    # =============================
    # ❌ ERROR
    # =============================
    def show_error(self, message: str):
        if self.app:
            self._call_ui(self.app.add_message, "error", message)
        else:
            self.console.print(Text.assemble(("Error: ", "red"), safe_text(message)))

    # =============================
    # ⏳ SPINNER
    # =============================
    def show_spinner(self, message: str, details: str = ""):
        """Announce an action. The result can be used with "with"."""
        self.print(Text(f"{message} ({details})" if details else message))
        return nullcontext()
