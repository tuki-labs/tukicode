from pathlib import Path
from rich.text import Text

class TukiController:
    """
    Central controller for TukiCode.
    Handles the business logic, AgentLoop, Planner, and Executor.
    Separates the UI (Textual App) from the AI logic.
    """
    def __init__(self, config, client, registry, context, display, session_id=None):
        self.config = config
        self.client = client
        self.registry = registry
        self.context = context
        self.display = display
        self.session_id = session_id
        self._processing = False

        # Initialize AI components
        from agent.loop import AgentLoop
        from agent.state import PlannerState
        from agent.planner import Planner
        from agent.executor import Executor

        self.agent_loop = AgentLoop(config, client, registry, context, display)
        self.planner_state = PlannerState.for_workspace(Path.cwd())
        self.planner_state.load()
        self.planner = Planner(client, display)
        self.planner.stopping = self.agent_loop._stopping
        self.executor = Executor(self.agent_loop, self.planner_state, display, config=config)

        # Background output reaches the live console through this display.
        from tools.shell_tools import set_display
        set_display(display)

        self.mode = "chat" # default mode

    def set_mode(self, mode: str):
        """Sets the active mode: chat, plan, or build."""
        self.mode = mode.lower()

    async def process_input(self, text: str):
        """Processes user input based on the current mode."""
        if self._processing:
            self.display.show_error("The previous operation is still running or stopping.")
            return
        self._processing = True
        from tools.shell_tools import clear_stop
        from tools.undo import history
        clear_stop()
        history.begin(text)
        self.agent_loop._stop_requested = False
        self.display.should_stop = False
        try:
            if self.mode == "chat":
                await self._run_chat(text)
            elif self.mode == "plan":
                await self._run_plan(text)
            elif self.mode == "build":
                await self._run_build(text)
            else:
                self.display.show_error(f"Unknown mode: {self.mode}")
        finally:
            self._processing = False

    async def _run_chat(self, text: str):
        try:
            await self.agent_loop.run_turn(text)
        except Exception as e:
            self._handle_error(e)

    async def _run_plan(self, text: str):
        try:
            plan = await self.planner.generate_plan(text, str(Path.cwd()))
            self.planner_state.set_plan(plan)
            
            self.display.print(Text(f"Proposed Plan:\n{self._plan_text()}"))
            if await self.display.confirm_async("Do you want to execute this plan?"):
                 self.display.print("Starting execution...")
                 await self.executor.execute_plan()
            else:
                 self.planner_state.clear()
                 self.display.print("Plan discarded.")
        except Exception as e:
            self._handle_error(e)

    def _plan_text(self) -> str:
        marks = {"completed": " (done)", "failed": " (failed)"}
        return "\n".join(f"{s['id']}. {s['description']}{marks.get(s['status'], '')}"
                         for s in self.planner_state.state["plan"])

    async def _run_build(self, text: str):
        try:
            # Resume only plans whose execution was started. A rejected or never
            # confirmed plan may remain on disk and must not run here.
            started = self.planner_state.state["status"] in ("building", "paused", "blocked")
            resume = False
            if started and self.planner_state.get_pending_steps():
                self.display.print(Text(f"There is an unfinished plan:\n{self._plan_text()}"))
                resume = await self.display.confirm_async(
                    "Resume this plan? Answer no to discard it and make a new plan for your message.")
            if not resume:
                plan = await self.planner.generate_plan(text, str(Path.cwd()))
                self.planner_state.set_plan(plan)

                # Show the plan before executing (no confirmation needed in Build Mode)
                self.display.print(Text(f"Auto-generated Plan:\n{self._plan_text()}\n"))

            self.display.print("Starting execution directly...")
            await self.executor.execute_plan()
        except Exception as e:
            self._handle_error(e)

    def _handle_error(self, e: Exception):
        from ui.display import StopRequestedException
        if isinstance(e, StopRequestedException):
            self.display.print("[bold red]Agent stopped.[/bold red]")
        else:
            self.display.show_error(str(e))

    def stop_agent(self):
        """Stops the current model request and command, and does not start the next one."""
        from tools.shell_tools import request_stop
        request_stop()
        self.agent_loop._stop_requested = True
        self.display.should_stop = True

    def switch_model(self, provider: str, model_name: str = None, persist: bool = True):
        """
        Switches the active LLM client based on the provider and model name.
        Each provider's library is imported only when it is used: they are slow to load.
        """
        section = getattr(self.config, provider, None)  # Cloud providers only.
        model_name = model_name or (section.model if section else self.config.model.name)
        temp = self.config.model.temperature
        max_t = self.config.model.max_tokens
        stream = self.config.agent.stream

        if provider == "gemini":
            if not self.config.gemini.api_key:
                raise ValueError("Gemini API Key is missing.")
            from agent.gemini_client import GeminiClient
            new_client = GeminiClient(
                model_name, temp, max_t, stream, self.config.gemini.api_key
            )
        elif provider == "anthropic":
            if not self.config.anthropic.api_key:
                raise ValueError("Anthropic API Key is missing.")
            from agent.anthropic_client import AnthropicClient
            new_client = AnthropicClient(
                model_name, temp, max_t, stream, self.config.anthropic.api_key
            )
        elif provider == "openrouter":
            if not self.config.openrouter.api_key:
                raise ValueError("OpenRouter API Key is missing.")
            from agent.openrouter_client import OpenRouterClient
            new_client = OpenRouterClient(
                model_name, temp, max_t, stream, self.config.openrouter.api_key
            )
        else: # ollama
            from agent.ollama_client import OllamaClient
            new_client = OllamaClient(model_name, temp, max_t, stream, self.config.model.context_window)

        # Only adopt the selection once its client could be created.
        self.update_client(new_client)
        if persist:
            self.config.model.provider = provider
            if section:
                section.model = model_name
            self.config.change("model", "name", model_name)
        return new_client

    def update_client(self, new_client):
        """Updates the active LLM client across all components."""
        self.client = new_client
        self.agent_loop.llm_client = new_client
        self.planner.llm_client = new_client

    def save_session(self):
        """Saves the current conversation to history. Returns False if there was nothing to save."""
        messages = self.context.get_messages()
        if not self.config.history.save_conversations or not any(m["role"] == "user" for m in messages):
            return False
        from config import get_app_dir
        db_path = get_app_dir() / "data" / "history.db"
        # Remember the row so saving again updates it instead of duplicating it.
        self.session_id = self.agent_loop.save_to_history(str(db_path), session_id=self.session_id)
        return True

    def new_session(self) -> bool:
        """Save the conversation and start another. Returns whether there was something to save."""
        from tools.undo import history
        from tools.workspace import ledger
        saved = self.save_session()
        self.context.clear()
        self.session_id = None
        ledger.clear()
        history.begin("")  # Earlier changes can still be undone.
        return saved

    def undo(self):
        """Undo the file changes of the latest request that has any, and tell the model."""
        from agent.context import NOTE
        from tools.undo import history
        report = history.undo()
        if report and (report.restored or report.removed):
            lines = [f"- {p} (previous content restored)" for p in report.restored]
            lines += [f"- {p} (removed, it was new)" for p in report.removed]
            self.context.add_message("user", NOTE + "The user undid these file changes. Read the files again "
                                     "before editing them:\n" + "\n".join(lines[:50]))
        return report

    def save_setup(self, provider: str, model_name: str, api_key: str):
        from agent.onboarding import configured_copy
        original_config, original_client = self.config, self.client
        self.config = configured_copy(original_config, provider, model_name, api_key)
        try:
            self.switch_model(provider, model_name)
        except Exception:
            self.config = original_config
            self.update_client(original_client)
            raise
        self.agent_loop.config = self.config
        self.executor.config = self.config

    def get_history(self, limit: int = 10):
        import sqlite3
        from config import get_app_dir
        db_path = get_app_dir() / "data" / "history.db"
        if not db_path.exists():
            return []
        conn = sqlite3.connect(str(db_path))
        try:
            return conn.execute("SELECT id, date, title, model FROM history ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        except sqlite3.Error:
            return []  # No conversation has been saved yet.
        finally:
            conn.close()

    def get_available_models(self):
        models = {
            "ollama": [],
            "gemini": self.config.gemini.models,
            "anthropic": self.config.anthropic.models,
            "openrouter": self.config.openrouter.models
        }
        try:
            import ollama
            # A short limit: an unreachable server must not hold up the cloud models.
            for m in ollama.Client(timeout=3).list().models:
                models["ollama"].append(m.model)
        except Exception:
            pass
        return models

    def guess_provider(self, model_name: str) -> str:
        m = model_name.lower()
        # OpenRouter IDs such as anthropic/claude-... also contain provider names.
        if "/" in m and not m.startswith("models/"): return "openrouter"
        if "gemini" in m: return "gemini"
        if "claude" in m or "anthropic" in m: return "anthropic"
        return "ollama"
