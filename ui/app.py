import asyncio
import os
import re
import time

from rich.text import Text
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.css.query import NoMatches
from textual.screen import ModalScreen
from textual.widgets import DirectoryTree, Footer, Header, RichLog, Static, Tab, Tabs
from textual.widgets.option_list import Option

from agent.context import NOTE
from agent_icon import TukiAnimation
from ui.screens import ApiKeyScreen, ModelSelectScreen
from ui.text import render_reply, safe_text
from ui.widgets import ChatLog, Prompt

ASK = "Ask anything...  (Enter sends, Ctrl+J adds a line)"
YES, NO = ("y", "yes", "s", "si", "sí"), ("n", "no")
NOTICE = "#b4b4b4"  # Quieter than replies, but still easy to read on the dark background.


class TukiApp(App):
    TITLE = "TukiCode"
    CSS = """
    Screen {
        background: #0a0a0a;
        color: #e0e0e0;
    }
    #main-container {
        height: 1fr;
    }
    #left-panel {
        width: 38;
        border: none;
        margin: 1 0 0 1;
        padding: 0;
        background: transparent;
    }
    #mascot-container {
        height: 12;
        background: transparent;
    }
    #file-explorer {
        height: 1fr;
        border: solid #333;
        background: #0d0d0d;
        margin-top: 1;
        scrollbar-size: 1 1;
    }
    #left-panel.hidden, #mascot-container.hidden {
        display: none;
    }
    #chat-area {
        height: 1fr;
        width: 1fr;
        border: solid #333;
        background: #0d0d0d;
        margin: 1 1 0 0;
    }
    #console-area {
        width: 60;
        height: 1fr;
        border: solid #333;
        background: #080808;
        margin: 1 1 0 0;
        display: block;
    }
    #file-explorer:focus, #chat-area:focus-within, #console-area:focus-within {
        border: solid #4fc3f7;
    }
    #console-area.hidden {
        display: none;
    }
    #console-log {
        border: none;
        height: 1fr;
        scrollbar-size: 1 1;
        background: transparent;
    }
    #active-area {
        display: none;
        padding: 0 2 1 2;
        background: transparent;
        color: #ffffff;
        height: auto;
        max-height: 50%;
        scrollbar-size: 1 1;
    }
    #active-response, #thinking-panel {
        height: auto;
        background: transparent;
    }
    #active-area.visible, #thinking-area.visible {
        display: block;
    }
    #chat-log {
        border: none;
        height: 1fr;
        scrollbar-size: 1 1;
        background: transparent;
        padding: 1 2;
    }
    #thinking-area {
        height: auto;
        max-height: 10;
        border: solid #55552a;
        background: #111100;
        color: #c8c878;
        display: none;
        margin: 0 1;
        padding: 0 1;
        scrollbar-size: 1 1;
    }
    #input-bar {
        height: auto;
        min-height: 3;
        max-height: 10;
        border: solid #666;
        background: #111;
        margin: 0 1 1 1;
        padding: 0 1;
        color: #ffffff;
    }
    #input-bar .text-area--placeholder {
        color: #a0a0a0;
    }
    #input-bar:focus {
        border: solid #4fc3f7;
    }
    #input-bar.locked {
        border: solid #888;
    }
    #input-bar.confirm {
        border: heavy yellow;
    }
    .console-header {
        background: #1a1a2a;
        color: #ff87ff;
        padding: 0 1;
        text-align: center;
        height: 1;
    }
    #status-bar {
        height: 1;
        background: #1a1a1a;
        color: #b4b4b4;
        padding: 0 1;
    }
    """

    BINDINGS = [
        Binding("ctrl+c", "interrupt", "Stop / Exit", priority=True),
        Binding("/", "focus_input", "Focus Input"),
        Binding("ctrl+l", "clear_chat", "Clear Screen"),
        Binding("ctrl+s", "stop_agent", "Stop Agent"),
        Binding("ctrl+b", "toggle_console", "Toggle Console"),
        Binding("ctrl+up", "recall_message", "Previous Message", show=False, priority=True),
    ]

    def __init__(self, controller):
        super().__init__()
        self.controller = controller
        # Sync Display with Controller
        self.controller.display.set_app(self)
        
        # mascot and state
        self.anim = TukiAnimation(start_thread=False)
        self._confirm_future = None
        self._is_running = False
        self.session_title = None
        self._last_user_message = None
        self._last_assistant_response = ""
        self._pending_question = None
        self._draft = ""
        self._exit_requested_at = 0.0
        self._last_frame = None
        self._console_choice = None  # What the user chose with Ctrl+B; None follows the window size.

    def compose(self) -> ComposeResult:
        yield Header(show_clock=True)
        yield Tabs(
            Tab("Chat Mode", id="tab-chat"),
            Tab("Plan Mode", id="tab-plan"),
            Tab("Build Mode", id="tab-build")
        )
        with Horizontal(id="main-container"):
            with Vertical(id="left-panel"):
                yield Static(id="mascot-container")
                yield DirectoryTree(os.getcwd(), id="file-explorer")
            with Vertical(id="chat-area"):
                yield ChatLog(id="chat-log")
                with VerticalScroll(id="active-area"):
                    yield Static("", id="active-response")
            with Vertical(id="console-area"):
                yield Static("[bold cyan]LIVE CONSOLE[/bold cyan]", classes="console-header")
                yield RichLog(id="console-log", wrap=False, highlight=False, markup=False)
        with VerticalScroll(id="thinking-area"):
            yield Static("", id="thinking-panel")
        yield Prompt(placeholder=ASK, id="input-bar")
        yield Static("Initializing...", id="status-bar")
        yield Footer()

    def on_mount(self) -> None:
        self.update_mascot()
        if self.animation_level != "none" and self.controller.config.agent.animations:
            self.set_interval(0.12, self.update_mascot)
        self.update_status()
        self.query_one("#input-bar").focus()

        messages = self.controller.context.get_messages()
        if len(messages) > 1:
            self.add_message("system", f"--- Restored Session {self.controller.session_id} ---")
            for msg in messages:
                content = msg.get("content")
                if msg.get("role") in ("user", "assistant") and content and not content.startswith(NOTE):
                    self.add_message(msg["role"], content)
            self.add_message("system", "--- End of the restored messages ---")
        else:
            self.add_message("system", "Welcome to TukiCode! Type your message below, or /help for the commands.")

    def on_resize(self, event) -> None:
        self._arrange(event.size.width, event.size.height)

    def _arrange(self, width: int, height: int) -> None:
        """Give the chat the space it needs before showing the side panels."""
        try:
            console, left = self.query_one("#console-area"), self.query_one("#left-panel")
            mascot = self.query_one("#mascot-container")
        except NoMatches:
            return
        show_console = width >= 150 if self._console_choice is None else self._console_choice
        console_width = min(60, width // 2) if show_console else 0
        console.set_class(not show_console, "hidden")
        console.styles.width = console_width or 60
        left.set_class(width - console_width - 39 < 50, "hidden")
        mascot.set_class(height < 34, "hidden")

    def update_mascot(self) -> None:
        frame = "\n".join(self.anim.get_current_frame())
        if frame == self._last_frame:
            return
        self._last_frame = frame
        try:
            self.query_one("#mascot-container").update(Text.from_ansi(frame))
        except NoMatches:
            pass  # The timer can fire once more while the interface closes.

    def update_status(self) -> None:
        model = self.controller.config.model.name
        tokens = int(self.controller.context.token_count)
        autonomy = self.controller.config.agent.autonomy_level.upper()
        mode = self.controller.mode.upper()
        
        step_info = ""
        p_state = self.controller.planner_state.state
        if p_state["status"] in ["building", "pending_confirmation"]:
            step = p_state["current_step"]
            total = len(p_state["plan"])
            if total > 0:
                step_info = f" | Plan: {step}/{total}"

        status = f"Mode: {mode} | Model: {model} | Tokens: {tokens} | Autonomy: {autonomy}{step_info}"
        self._show_status(safe_text(status))

    def _show_status(self, content: Text) -> None:
        try:
            self.query_one("#status-bar").update(content)
        except NoMatches:
            pass  # Events can still arrive while the interface closes.

    # ── Messages ────────────────────────────────────────────────────────────

    async def on_prompt_submitted(self, event: Prompt.Submitted) -> None:
        text = event.value.strip()
        if not text:
            return
        prompt = self.query_one("#input-bar", Prompt)

        if self._confirm_future:
            answer = text.lower().rstrip(".!")
            if answer in YES + NO:
                prompt.value = ""
                if not self._confirm_future.done():
                    self._confirm_future.set_result(answer in YES)
            else:  # Never guess: a typo must not approve or refuse an action.
                self.add_message("system", "Please answer y (yes) or n (no). Your text was not sent.")
            return

        command = text.split()[0] if text.startswith("/") else ""
        if self._is_running and command not in ("/help", "/copy", "/history", "/exit"):
            self.add_message("system", "TukiCode is still working. Your text stays here; send it when it finishes, "
                                       "or press Ctrl+S to stop.")
            return
        prompt.value = ""
        if command and "\n" not in text and "/" not in command[1:]:
            await self.handle_command(text)
            return
        self._last_user_message = text
        self.add_message("user", text)
        self._is_running = True
        self._set_input_locked(True)

        async def run_task():
            try:
                await self.controller.process_input(text)
            finally:
                self._is_running = False
                self.call_later(self._finish_turn)
        self._task = asyncio.create_task(run_task())

    def _finish_turn(self):
        """Leave nothing on screen that looks as if the agent were still working."""
        if self._is_running:
            return  # The next message was sent before this ran.
        try:
            self.set_thinking("", False)
            self.finish_streaming("assistant", "")
        except NoMatches:
            return
        self._set_input_locked(False)
        self.update_status()

    async def confirm_prompt(self, message: str | Text, color: str = "yellow") -> bool:
        prompt = self.query_one("#input-bar", Prompt)
        self._pending_question = Text.assemble("⚠️ ", safe_text(message), style=f"bold {color}")
        self._confirm_future = asyncio.get_running_loop().create_future()
        # A half-written message must not be taken for the answer.
        self._draft, prompt.value = prompt.value, ""
        prompt.placeholder = "Type y (yes) or n (no) and press Enter"
        prompt.add_class("confirm")
        self.query_one("#chat-log", ChatLog).add(self._pending_question, important=True)
        prompt.focus()
        self.bell()
        try:
            return await self._confirm_future
        finally:
            self._confirm_future = self._pending_question = None
            prompt.remove_class("confirm")
            prompt.value, self._draft = self._draft, ""
            self._set_input_locked(self._is_running)
            self.query_one("#chat-log", ChatLog).follow()

    def on_directory_tree_file_selected(self, event: DirectoryTree.FileSelected) -> None:
        """Add the path to the message being written; nothing is sent yet."""
        if self._confirm_future:
            return
        path = os.path.relpath(event.path)
        path = f'"{path}"' if " " in path else path
        prompt = self.query_one("#input-bar", Prompt)
        space = "" if not prompt.value or prompt.value[-1].isspace() else " "
        prompt.value += f"{space}{path} "
        prompt.focus()

    # ── Commands ────────────────────────────────────────────────────────────

    async def handle_command(self, text):
        try:
            await self._run_command(text)
        except Exception as error:
            self.add_message("error", f"{text.split()[0]} failed: {error}")

    async def _run_command(self, text):
        parts = text.split()
        cmd = parts[0]
        args = parts[1:]

        if cmd == "/exit":
            self.action_quit_app()
        elif cmd == "/clear":
            self.action_clear_chat()
        elif cmd == "/new":
            saved = self.controller.new_session()
            self.query_one("#chat-log", ChatLog).erase()
            self._last_assistant_response = ""
            self.add_message("system", "New conversation started."
                             + (" The previous one was saved; see /history." if saved else ""))
        elif cmd == "/undo":
            self._undo()
        elif cmd == "/help":
            self.add_message("assistant", Text.from_markup(
"""[bold cyan]─── TukiCode Commands ───[/bold cyan]

[bold magenta]/setup[/bold magenta]                  → Open the interactive configuration wizard
[bold magenta]/model[/bold magenta]                  → Open model selection menu
[bold magenta]/model[/bold magenta] [dim]<name>[/dim]          → Switch directly to a model
[bold magenta]/autonomy[/bold magenta] [dim]\\[low|medium|high][/dim]→ Set confirmation level
[bold magenta]/risk[/bold magenta] [dim]\\[low|medium|high][/dim]    → Set the highest tool risk allowed
[bold magenta]/history[/bold magenta]                → Show past sessions
[bold magenta]/new[/bold magenta]                    → Start a new conversation
[bold magenta]/undo[/bold magenta]                   → Undo the file changes of the last request
[bold magenta]/clear[/bold magenta]                  → Clear the screen; the conversation continues
[bold magenta]/copy[/bold magenta] [dim]\\[n|all][/dim]           → Copy the last code block, block n, or the whole reply
[bold magenta]/site[/bold magenta]                   → Open TukiCode website
[bold magenta]/exit[/bold magenta]                   → Exit TukiCode

[bold cyan]─── Keys ───[/bold cyan]

[bold magenta]Enter[/bold magenta] send   [bold magenta]Ctrl+J[/bold magenta] new line   [bold magenta]Ctrl+↑[/bold magenta] previous message
[bold magenta]PageUp / PageDown[/bold magenta] scroll the chat while you write
[bold magenta]Tab / Shift+Tab[/bold magenta] move between panels   [bold magenta]/[/bold magenta] return to the message box
[bold magenta]Ctrl+S[/bold magenta] stop the agent   [bold magenta]Ctrl+C[/bold magenta] copy, stop, or press twice to exit
[bold magenta]Ctrl+B[/bold magenta] show or hide the console   [bold magenta]Ctrl+L[/bold magenta] clear the screen
"""))
        elif cmd == "/setup":
            self._open_setup_wizard()
        elif cmd == "/site":
            import webbrowser
            webbrowser.open("https://tukicode.site")
            self.add_message("system", "Opening TukiCode website...")
        elif cmd == "/copy":
            self._copy(args[0] if args else "")
        elif cmd == "/model":
            if not args:
                self.add_message("system", "Loading the available models...")
                self.run_worker(self._choose_model(), group="models", exclusive=True)
            else:
                new_model = args[0]
                provider = self.controller.guess_provider(new_model)
                self.handle_provider_switch(provider, new_model)
        elif cmd == "/autonomy":
            if not args:
                current = self.controller.config.agent.autonomy_level
                self.add_message("system", f"Current autonomy: [bold]{current}[/bold]  (options: low / medium / high)")
            else:
                level = args[0].lower()
                if level in ["low", "medium", "high"]:
                    self.controller.config.change("agent", "autonomy_level", level)
                    self.add_message("system", f"Autonomy → [bold]{level}[/bold]")
                    self.update_status()
                else:
                    self.add_message("error", "Invalid autonomy level. Use: low / medium / high")
        elif cmd == "/risk":
            if not args:
                current = self.controller.config.agent.risk_level
                self.add_message("system", f"Current risk limit: [bold]{current}[/bold]  (options: low / medium / high)")
            elif args[0].lower() in ["low", "medium", "high"]:
                level = args[0].lower()
                self.controller.config.change("agent", "risk_level", level)
                self.add_message("system", f"Risk limit → [bold]{level}[/bold]")
            else:
                self.add_message("error", "Invalid risk level. Use: low / medium / high")
        elif cmd == "/history":
            self.show_history()
        else:
            self.add_message("error", f"Unknown command: {cmd}. Type /help for a list.")

    def _undo(self):
        report = self.controller.undo()
        if report is None:
            self.add_message("system", "There are no file changes to undo. Changes made by shell commands are not recorded.")
            return
        request = " ".join(report.request.split())
        text = Text("Undone: " if report.restored or report.removed else "Nothing could be undone: ", style="bold")
        text.append((request[:80] + ("..." if len(request) > 80 else "") or "earlier changes") + "\n", style="not bold")
        for title, paths in (("Restored", report.restored), ("Removed, because it was new", report.removed),
                             ("Left as it is", report.skipped)):
            for path in paths[:20]:
                text.append(f"  {title}: ", style="not bold cyan").append(path.removeprefix(os.getcwd() + os.sep) + "\n", style="not bold")
            if len(paths) > 20:
                text.append(f"  {title}: {len(paths) - 20} more\n", style="not bold cyan")
        text.append("Changes made by shell commands are not undone.", style="not bold dim")
        self.add_message("system", text)
        self.refresh_files()

    COMMAND_HINTS = {
        "/setup":    "→ Open configuration wizard",
        "/model":    "→ Switch AI model",
        "/autonomy": "→ Set autonomy    [low|medium|high]",
        "/risk":     "→ Set risk limit  [low|medium|high]",
        "/history":  "→ Show past sessions",
        "/new":      "→ Start a new conversation",
        "/undo":     "→ Undo the last file changes",
        "/clear":    "→ Clear the screen",
        "/copy":     "→ Copy code       [n|all]",
        "/site":     "→ Open website",
        "/help":     "→ Show all commands",
        "/exit":     "→ Exit TukiCode",
    }

    def on_text_area_changed(self, event) -> None:
        self.show_hints(event.text_area.text)

    def show_hints(self, value: str) -> None:
        if value.startswith("/") and not self._is_running:
            matches = {k: v for k, v in self.COMMAND_HINTS.items() if k.startswith(value.split()[0])}
            if matches:
                self._show_status(Text("   ").join(
                    Text.assemble((k, "cyan"), f" {v}") for k, v in list(matches.items())[:4]))
                return
        self.update_status()

    async def _choose_model(self):
        # The list may contact a local server; that must not freeze the interface.
        models = await asyncio.to_thread(self.controller.get_available_models)
        if isinstance(self.screen, ModalScreen):
            return

        def select_callback(choice_id):
            if choice_id and ":" in str(choice_id):
                provider, model_name = str(choice_id).split(":", 1)
                self.handle_provider_switch(provider.lower(), model_name)
        self.push_screen(ModelSelectScreen(self.get_model_options(models)), select_callback)

    def _open_setup_wizard(self):
        from ui.screens import SetupWizardScreen
        def wizard_callback(result):
            if not result:
                self.add_message("system", "Setup cancelled.")
                return
            provider = result["provider"]
            model = result["model"]
            key = result.get("key", "")
            
            try:
                self.controller.save_setup(provider, model, key)
                self.add_message("system", Text.assemble(
                    ("✓ Configuration saved!", "bold green"), " Provider: ", (provider.upper(), "cyan"), " | Model: ", (model, "cyan")))
            except Exception as e:
                self.add_message("error", str(e))
                
        self.push_screen(SetupWizardScreen(self.controller.config), wizard_callback)

    def handle_provider_switch(self, provider: str, model_name: str = None) -> None:
        section = getattr(self.controller.config, provider, None)  # Ollama needs no key.

        def switch(key: str = None):
            previous = section.api_key if section else ""
            try:
                if key:
                    section.api_key = key
                self.controller.switch_model(provider, model_name)
            except Exception as error:
                if section:
                    section.api_key = previous
                self.add_message("error", str(error))
                return
            self.add_message("system", Text(f"Now using {self.controller.config.model.name} ({provider.upper()})."
                                            + (" The API key was saved." if key else "")))

        if section is None or section.api_key:
            switch()
            return

        def api_callback(key):
            if key and key.strip():
                switch(key.strip())
            else:
                self.add_message("error", f"API Key required for {provider.upper()}")
        self.push_screen(ApiKeyScreen(provider.upper()), api_callback)

    def get_model_options(self, models: dict) -> list:
        config = self.controller.config.model
        options = []
        for provider, title in (("ollama", "Ollama (Local)"), ("gemini", "Google (Gemini)"),
                                ("anthropic", "Anthropic (Claude)"), ("openrouter", "OpenRouter (Cloud)")):
            options.append(Option(Text(title, style="bold cyan"), id=f"header:{provider}", disabled=True))
            for model in dict.fromkeys(models[provider]):  # A repeated name would be an error.
                active = " (active)" if (provider, model) == (config.provider.lower(), config.name) else ""
                options.append(Option(safe_text(f"  {model}{active}"), id=f"{provider}:{model}"))
            if not models[provider]:
                options.append(Option("  (Ollama is not running or has no models)" if provider == "ollama"
                                      else "  (None yet. Use /setup)", disabled=True))
        return options

    def show_history(self) -> None:
        rows = self.controller.get_history(limit=10)
        
        if not rows:
            self.add_message("system", "No conversations in history.")
            return
            
        from rich.table import Table
        table = Table(title="Recent Conversations")
        table.add_column("ID", style="cyan")
        table.add_column("Date", style="magenta")
        table.add_column("Title", style="green")
        table.add_column("Model", style="blue")
        
        for r in rows:
            table.add_row(*(safe_text(str(value)) for value in r[:4]))
            
        self.add_message("system", table)
        self.add_message("system", "To continue one, exit and run: tuki chat <ID>")

    def _copy(self, which: str) -> None:
        reply = self._last_assistant_response
        blocks = re.findall(r"^[ \t]*```[^\n]*\n([\s\S]*?)^[ \t]*```", reply, re.MULTILINE)
        if not reply:
            self.add_message("system", "There is no reply to copy yet.")
        elif which == "all" or (not blocks and not which):
            self._to_clipboard(reply, "The whole reply")
        elif not which:
            self._to_clipboard(blocks[-1], f"Code block {len(blocks)} of {len(blocks)}")
        elif which.isdigit() and 1 <= int(which) <= len(blocks):
            self._to_clipboard(blocks[int(which) - 1], f"Code block {which} of {len(blocks)}")
        else:
            self.add_message("error", f"The last reply has {len(blocks)} code blocks. Use /copy <number> or /copy all.")

    def _to_clipboard(self, text: str, name: str) -> None:
        try:
            import pyperclip
            pyperclip.copy(text)
            self.add_message("system", f"{name} was copied to the clipboard.")
        except Exception:
            # Over SSH or without a clipboard program, the terminal itself may accept it.
            self.copy_to_clipboard(text)
            self.add_message("system", f"{name} was sent to the terminal's clipboard. Not every terminal supports this.")

    def add_message(self, role: str, text):
        """Add a message to the chat.

        Strings are shown literally, except "system" strings: those are written by
        TukiCode and may use markup. Pass a Text to show anything else as system.
        """
        try:
            log = self.query_one("#chat-log", ChatLog)
        except NoMatches:
            return  # Events can still arrive while the interface closes.

        titles = {"user": ("You:", "bold #7aa2f7"), "assistant": ("TukiCode:", "bold cyan"),
                  "tool_result": ("Tool Result:", "bold green")}
        if role in titles:
            log.add(Text.assemble("\n", titles[role]), important=role == "user")
            if role == "assistant" and isinstance(text, str):
                self._last_assistant_response = text
                text = render_reply(text)
            elif isinstance(text, (str, Text)):
                text = safe_text(text, ansi=role == "tool_result")
            log.add(text)
        elif role == "error":
            log.add(Text.assemble("\n", ("Error:", "bold red"), " ", safe_text(text, ansi=True)))
        elif role == "system" and isinstance(text, Text):
            log.add(Text.assemble("\n ", safe_text(text), style=NOTICE))
        elif role == "system" and isinstance(text, str):
            log.add(Text.assemble("\n ", Text.from_markup(text), style=NOTICE))
        elif role == "system":
            log.add(text)  # Diffs and other Rich objects.
        self.update_status()

    def refresh_files(self) -> None:
        """Show files created or removed by the agent, keeping open folders open."""
        self.query_one("#file-explorer", DirectoryTree).reload()

    @staticmethod
    def _show_live(area: VerticalScroll, panel: Static, content: Text) -> None:
        """Update a live panel, following its end unless the user scrolled up."""
        follow = not area.has_class("visible") or area.is_vertical_scroll_end
        panel.update(content)
        area.add_class("visible")
        if follow:
            area.scroll_end(animate=False)

    def set_thinking(self, text: str, visible: bool):
        area = self.query_one("#thinking-area", VerticalScroll)
        if visible:
            self._show_live(area, self.query_one("#thinking-panel", Static),
                            Text.assemble(("Thinking:", "bold yellow"), "\n", safe_text(text)))
        else:
            area.remove_class("visible")

    def update_active_response(self, text: str):
        area = self.query_one("#active-area", VerticalScroll)
        if text:
            self._show_live(area, self.query_one("#active-response", Static),
                            Text.assemble(("TukiCode:", "bold cyan"), "\n", safe_text(text)))
        else:
            area.remove_class("visible")

    def finish_streaming(self, role: str, final_text: str):
        self.query_one("#active-area").remove_class("visible")
        self.query_one("#active-response", Static).update("")
        if final_text:
            self.add_message(role, final_text)

    def on_tabs_tab_activated(self, event: Tabs.TabActivated) -> None:
        tab_id = event.tab.id
        mode_map = {"tab-chat": "chat", "tab-plan": "plan", "tab-build": "build"}
        mode = mode_map.get(tab_id, "chat")
        if mode == self.controller.mode:
            return
        self.controller.set_mode(mode)
        self.add_message("system", f"Switched to [bold]{mode.upper()}[/bold] mode.")
        self.update_status()

    def _set_input_locked(self, locked: bool):
        try:
            prompt = self.query_one("#input-bar", Prompt)
        except NoMatches:
            return
        prompt.set_class(locked, "locked")
        if not self._confirm_future:
            prompt.placeholder = "⏳ Tuki is working... (Ctrl+S to stop)" if locked else ASK

    # ── Keys ────────────────────────────────────────────────────────────────

    def action_focus_input(self) -> None:
        prompt = self.query_one("#input-bar", Prompt)
        prompt.focus()
        if not prompt.value and not self._confirm_future:
            prompt.value = "/"  # The key that was pressed.

    def action_interrupt(self) -> None:
        """Ctrl+C: copy a selection, close a dialog, stop the agent, or exit on the second press."""
        selected = getattr(self.focused, "selected_text", "") or self.screen.get_selected_text()
        if selected:
            self._to_clipboard(selected, "The selection")
            return
        if isinstance(self.screen, ModalScreen):
            self.screen.dismiss(None)
            return
        now = time.monotonic()
        if now - self._exit_requested_at < 3:
            self.action_quit_app()
            return
        self._exit_requested_at = now
        if self._is_running:
            self.action_stop_agent()
        self.add_message("system", "Press Ctrl+C again to exit.")

    def action_quit_app(self) -> None:
        if self._is_running:
            self.controller.stop_agent()
        self.exit()  # tuki.py saves the conversation.

    def action_recall_message(self) -> None:
        input_bar = self.query_one("#input-bar", Prompt)
        if self.focused is not input_bar or self._confirm_future or self._last_user_message is None:
            return
        input_bar.value = self._last_user_message

    def action_clear_chat(self) -> None:
        log = self.query_one("#chat-log", ChatLog)
        log.erase()
        self.add_message("system", "The screen was cleared. The model still remembers the conversation; "
                                   "use /new to start another.")
        if self._pending_question:  # Never approve something that is no longer visible.
            log.add(self._pending_question, important=True)

    def action_stop_agent(self) -> None:
        if self._is_running:
            self.controller.stop_agent()
            if self._confirm_future and not self._confirm_future.done():
                self._confirm_future.set_result(False)
            self.add_message("system", "[bold #ff6b6b]Stopping...[/bold #ff6b6b]")
        else:
            self.add_message("system", "Agent is not running.")

    def action_toggle_console(self) -> None:
        self._console_choice = self.query_one("#console-area").has_class("hidden")
        self._arrange(self.size.width, self.size.height)
