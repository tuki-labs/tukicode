import asyncio
import datetime
import json
import os
import sqlite3
import uuid
from pathlib import Path

from rich.text import Text

from tools.base import RiskLevel, ToolResult
from tools.file_tools import preview_edit
from tools.registry import ArgumentError
from tools.workspace import WorkspaceError, ledger
from .context import NOTE, estimate_tokens, repair_tool_calls, tool_results_as_user
from .parser import FinalResponse, extract_thinking, parse_response, response_message, response_text
from .progress import ProgressGuard
from .result import StopRequestedException, StreamInterrupted, TurnResult, run_until

_END = object()
# Listings are read from the start; in commands the end usually matters most.
LISTING_TOOLS = ("search_code", "find_files", "list_dir", "get_project_tree")


def limit_tool_output(tool_name: str, result, context_window: int) -> str:
    """Fit a tool result in the conversation without hiding what was omitted.

    File reads stay contiguous, up to about a quarter of the context window,
    and say where to continue. Other outputs keep a short summary.
    """
    output = result.output
    if not output:
        return output
    budget = max(context_window * 3 // 4, 2000)  # ~3 characters per token
    if tool_name != "read_file":
        return _shorten(output, min(budget, 24000), tool_name in LISTING_TOOLS)
    start = result.metadata.get("showing_from", 0)
    if len(output) <= budget:
        result.metadata["delivered_to"] = result.metadata.get("showing_to", 0)
        return output
    kept = output[:budget].split("\n")
    if len(kept) > 1:
        kept.pop()  # Drop the partial last line; it is read again on continuation.
        note = ""
        result.metadata["delivered_to"] = start + len(kept)
    else:
        note = " This line is too long and was cut."
        result.metadata["delivered_to"] = start
    total = result.metadata.get("total_lines", "?")
    next_line = start + len(kept)
    return "\n".join(kept) + (f"\n\n... (Showing lines {start + 1}-{next_line} of {total}.{note} "
                              f"Use read_file with start_line={next_line} to continue.)")


def _shorten(output: str, budget: int, listing: bool) -> str:
    lines = [line if len(line) <= 2000 else f"{line[:1500]} ... [{len(line) - 2000} characters omitted] ... {line[-500:]}"
             for line in output.splitlines()]
    head, tail = (200, 0) if listing else (15, 35)
    if len(lines) > head + tail:
        note = f"... [{len(lines) - head - tail} lines omitted] ..."
        if listing:
            note += " Use a more specific path or pattern to see the rest."
        lines = lines[:head] + [note] + lines[len(lines) - tail:]
    text = "\n".join(lines)
    if len(text) <= budget:
        return text
    start = budget if listing else budget // 3
    end = budget - start
    return (text[:start] + f"\n... [{len(text) - budget} characters omitted] ...\n" + (text[-end:] if end else ""))


class AgentLoop:
    MAX_STEPS = 20
    MAX_RECOVERIES = 2      # Consecutive empty, cut or unreadable replies.
    MAX_REQUEST_RETRIES = 2  # Consecutive replies that stop arriving.
    CHUNK_TIMEOUT = 90.0    # Seconds without any data, not for the whole reply.

    def __init__(self, config, llm_client, tool_registry, context, display):
        self.config = config
        self.llm_client = llm_client
        self.tool_registry = tool_registry
        self.context = context
        self.display = display
        self.turn_tools_started = False
        self._stop_requested = False
        self._turn_confirmed = False
        self._cached_native_tools = None

    # ── Preparation ─────────────────────────────────────────────────────────

    @property
    def _native(self) -> bool:
        return getattr(self.llm_client, "supports_tool_calling", False)

    async def _prepare_turn(self):
        """Install current instructions, also after /model, /autonomy or a resumed session."""
        from .prompts import build_system_prompt
        if hasattr(self.llm_client, "prepare"):
            await run_until(self.llm_client.prepare(), self._stopping)
        model = getattr(self.config, "model", None)
        window = getattr(model, "context_window", self.context.context_window)
        self.context.context_window = min(window, getattr(self.llm_client, "context_limit", None) or window)
        # The project tree touches the disk; keep it off the UI event loop.
        self.context.set_system_prompt(await asyncio.to_thread(
            build_system_prompt, self.config, self.tool_registry, self._native))
        self.context.reserved = min(getattr(model, "max_tokens", 0), self.context.context_window // 4)
        if self._native:
            self.context.reserved += estimate_tokens(json.dumps(self._get_native_tools()))

    def _get_native_tools(self):
        if self._cached_native_tools is None:
            self._cached_native_tools = [
                {"type": "function", "function": {key: t[key] for key in ("name", "description", "parameters")}}
                for t in self.tool_registry.get_schema()]
        return self._cached_native_tools

    def _stopping(self) -> bool:
        return self._stop_requested

    def _check_stop(self):
        if self._stop_requested:
            raise StopRequestedException("User requested stop")

    # ── The turn ────────────────────────────────────────────────────────────

    async def run_turn(self, user_message: str) -> TurnResult:
        self.turn_tools_started = False
        self._turn_confirmed = False
        tool_results = []
        try:
            await self._prepare_turn()
            self.context.add_message("user", user_message)
            result = await self._run_steps(tool_results)
        except StopRequestedException:
            result = TurnResult("Execution stopped by user.", "stopped", tool_results)
        finally:
            # Whatever ended the turn, the next request must be valid.
            self.context.repair("the turn ended before this call ran.")
            self.display.show_thinking("", visible=False)
        if result.status not in ("finished", "limit_reached", "stalled"):
            self.display.print(Text(str(result), style="yellow"))
        return result

    async def _run_steps(self, tool_results: list) -> TurnResult:
        steps = getattr(self.config.agent, "max_steps", self.MAX_STEPS)
        steps = steps if isinstance(steps, int) and steps > 0 else self.MAX_STEPS
        guard = ProgressGuard()
        partial, extra = "", []  # A cut reply, and messages sent only with the next request.
        recoveries = timeouts = step = 0

        while step < steps:
            self._check_stop()
            await run_until(self.context.compress_if_needed(self.llm_client, self.display), self._stopping)
            messages = self.context.get_messages() + extra
            if step == steps - 4 and step > 0:
                messages = messages + [self._note(
                    "Only 4 steps remain. Finish the essential work, then give your final response.")]
            try:
                self.llm_client.last_finish_reason = None
                response = await self._chat_and_stream(messages, self._get_native_tools())
            except (asyncio.TimeoutError, StreamInterrupted):
                timeouts += 1
                if timeouts > self.MAX_REQUEST_RETRIES:
                    return TurnResult("The model stopped responding. Try again, or choose another model with /model.",
                                      "timed_out", tool_results)
                self.display.show_error("The model stopped responding. Retrying...")
                continue
            timeouts = 0
            step += 1
            self._check_stop()

            cut = getattr(self.llm_client, "last_finish_reason", None) == "length"
            thinking, text = extract_thinking(response_text(response), truncated=cut)
            self.display.show_thinking(thinking, visible=bool(thinking))
            tool_calls = response_message(response).get("tool_calls") or []
            parsed = parse_response({"message": {"content": text, "tool_calls": tool_calls}}, use_native=self._native)
            if partial and not self._native and isinstance(parsed, FinalResponse):
                # The cut may have been inside the opening of a call.
                parsed = parse_response({"message": {"content": partial + text}}, use_native=False)

            if isinstance(parsed, FinalResponse):
                self.display.show_thinking("", visible=False)
                if text and not cut:
                    self.context.add_message("assistant", partial + text)
                    return TurnResult(partial + text, "finished", tool_results)
                recoveries += 1
                partial += text
                if recoveries > self.MAX_RECOVERIES:
                    if partial:
                        self.context.add_message("assistant", partial)
                    return TurnResult("The model's reply was cut off by its length limit." if partial else
                                      "The model returned an empty reply. Try again, or choose another model with /model.",
                                      "truncated", tool_results)
                extra = [self._note("Your last reply was empty. Continue the task or give your final response.")]
                if partial:
                    extra = [{"role": "assistant", "content": partial}, self._note(
                        "Your reply was cut by the length limit. Continue exactly where it stopped, without repeating.")]
                continue

            self._store_calls(parsed, partial + text)
            partial, extra = "", []
            for call in parsed:
                self._check_stop()
                result = await self._run_call(call, guard, cut)
                if result is None:
                    return TurnResult("Action cancelled by user. What would you like to do next?",
                                      "cancelled", tool_results)
                self._record(call, result, guard, tool_results)
                if result.metadata.get("outcome_unknown"):
                    # A timed-out tool may still be running. Do not repeat its side effects.
                    return TurnResult(result.error, "timed_out", tool_results)
                if guard.stalled:
                    self.context.repair("the turn stopped because it was repeating itself.")
                    self.display.show_error("The agent is repeating itself without progress. Asking for a final summary.")
                    return await self._conclude("You are repeating actions without new results.", "stalled", tool_results)
            recoveries = recoveries + 1 if all(call.error for call in parsed) else 0
            if recoveries > self.MAX_RECOVERIES:
                return TurnResult("The model could not send a complete tool call. Ask for smaller changes, "
                                  "or raise max_tokens in tukicode.toml.", "truncated", tool_results)

        self.display.show_error(f"Limit of {steps} steps reached. Asking for a final summary.")
        return await self._conclude("The limit of steps for this turn was reached.", "limit_reached", tool_results)

    @staticmethod
    def _note(text: str) -> dict:
        # A user message: several providers reject system messages here, or apply them forever.
        return {"role": "user", "content": NOTE + text}

    async def _conclude(self, reason: str, status: str, tool_results: list) -> TurnResult:
        """Ask once, without tools, what was done and what is missing."""
        fallback = f"{reason} Task completion was not verified."
        text = ""
        try:
            await run_until(self.context.compress_if_needed(self.llm_client, self.display), self._stopping)
            # Calls become text because some APIs reject them when no tools are offered.
            messages = tool_results_as_user(self.context.get_messages(), keep_native=False)
            response = await self._chat_and_stream(messages + [self._note(
                f"{reason} You cannot use more tools. Summarise what was done, what is still missing and "
                "how to continue, in the user's language.")], None)
            text = extract_thinking(response_text(response), truncated=True)[1]
            if not isinstance(parse_response(text, use_native=False), FinalResponse):
                text = ""
        except StopRequestedException:
            raise
        except Exception as error:
            self.display.show_error(f"No summary is available: {error}")
        if text:
            self.context.add_message("assistant", text)
        else:
            self.display.print(Text(fallback, style="yellow"))
        return TurnResult(text or fallback, status, tool_results)

    # ── Tool calls ──────────────────────────────────────────────────────────

    def _store_calls(self, calls: list, text: str):
        """Save the reply in one format for every provider, with an id for each native call."""
        if not calls[0].native:
            self.context.add_message("assistant", text)
            return
        used, stored = set(), []
        for call in calls:
            if not call.call_id or call.call_id in used:
                call.call_id = f"call_{uuid.uuid4().hex[:16]}"
            used.add(call.call_id)
            stored.append({"id": call.call_id, "type": "function", "function": {
                "name": call.tool_name, "arguments": json.dumps(call.args, ensure_ascii=False)}})
        self.context.add_message("assistant", text or None, tool_calls=stored)

    def _record(self, call, result: ToolResult, guard: ProgressGuard, tool_results: list):
        warning = guard.observe(call, result)
        output = limit_tool_output(call.tool_name, result, self.context.context_window)
        if result.success and call.tool_name == "read_file":
            ledger.delivered(result.metadata)
        content = f"Success: {result.success}\nOutput:\n{output}"
        if result.error:
            content += f"\nError:\n{result.error}"
        if warning:
            content += f"\n{warning}"
        self.context.add_message("tool", content, tool_call_id=call.call_id)
        tool_results.append({"tool": call.tool_name, "args": call.args, "success": result.success,
                             # Evidence for the step reviewer; full reads would overflow it.
                             "output": limit_tool_output("", result, 0),
                             "error": result.error, "metadata": result.metadata})

    async def _run_call(self, call, guard: ProgressGuard, cut: bool) -> ToolResult | None:
        """Check permissions and run one call. None means that the user refused it."""
        def refused(error):
            self.display.show_error(error)
            return ToolResult(False, "", error)

        if not call.error and cut and not call.args:
            call.error = "The reply was cut off before the arguments. Nothing was executed. Send the call again."
        if call.error:
            return refused(f"{call.tool_name or 'Tool call'}: {call.error}")
        if call.tool_name not in self.tool_registry._tools:
            return refused(f"Unknown tool '{call.tool_name}'. Available tools: {', '.join(self.tool_registry._tools)}.")
        risk = self.tool_registry.risk(call.tool_name)
        limit = RiskLevel.from_string(self.config.agent.risk_level)
        if risk.value > limit.value:
            # Asking for approval would be pointless, because the call will be denied.
            return refused(f"Permission denied: '{call.tool_name}' requires risk {risk.name}, current limit is "
                           f"{limit.name}. It was not executed. Only the user can raise the limit, "
                           f"with /risk {risk.name.lower()}.")
        if risk.value >= RiskLevel.HIGH.value and guard.blocks(call):
            guard.note_blocked()
            return refused(f"'{call.tool_name}' already ran twice with the same result and no file has changed since. "
                           "It was not run again. Try another approach or give your final response.")
        try:
            args = self.tool_registry.coerce(call.tool_name, call.args)
            edit = await asyncio.to_thread(preview_edit, call.tool_name, args)
        except (ArgumentError, WorkspaceError, OSError) as error:
            return refused(str(error))  # There is no point in approving a call that cannot work.
        if self._needs_confirmation(call, risk):
            if edit:
                self.display.show_diff(edit.diff or "(no changes)")
            if not await self.display.confirm_async(self._confirmation(call, risk, bool(edit))):
                return None
            self._check_stop()
            self._turn_confirmed = True
            return await self._execute(call, show_diff=False)
        return await self._execute(call)

    def _needs_confirmation(self, call, risk: RiskLevel) -> bool:
        if risk.value < RiskLevel.MEDIUM.value:
            return False
        from tools.shell_tools import recursive_delete_targets
        if call.tool_name == "delete_directory" or (
                call.tool_name == "run_shell" and recursive_delete_targets(str(call.args.get("command", "")))):
            return True  # One approval per turn must not cover deleting whole folders.
        autonomy = self.config.agent.autonomy_level.lower()
        if autonomy == "high":
            return not self._turn_confirmed
        return autonomy != "medium" or risk.value >= RiskLevel.HIGH.value

    @staticmethod
    def _confirmation(call, risk: RiskLevel, diff_shown: bool = False) -> Text:
        """Describe a call completely: anything left out must be announced."""
        message = Text.assemble(("Security Check", "bold yellow"), "\nAction: ", (call.tool_name, "cyan"),
                                "\nRisk: ", (risk.name, "yellow"))
        for name, value in call.args.items():
            if diff_shown and name in ("content", "old_str", "new_str"):
                continue
            value = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
            # What will be executed is never shortened.
            if name not in ("command", "text", "path") and len(value) > 600:
                value = f"{value[:600]}\n... [{len(value) - 600} more characters not shown]"
            message.append(f"\n{name.replace('_', ' ').capitalize()}: ").append(value, style="yellow")
            if name in ("path", "cwd", "root") and value:
                full = os.path.realpath(os.path.expanduser(value))
                if full != value:
                    message.append("\nFull path: ").append(full, style="yellow")
        return message.append("\nAllow this action?")

    async def _execute(self, call, show_diff: bool = True) -> ToolResult:
        details = str(call.args.get("command") or call.args.get("path") or "")
        if len(details) > 60:
            details = details[:57] + "..."
        timeout = 30.0
        if call.tool_name == "run_shell":
            # run_shell moves slow commands to the background by itself;
            # this limit must never win that race.
            from tools.shell_tools import foreground_seconds
            timeout = foreground_seconds(call.args.get("timeout_seconds", 30)) + 15.0
        elif call.tool_name in ("delete_directory", "get_process_output"):
            timeout = 120.0
        self.turn_tools_started = True
        try:
            with self.display.show_spinner(f"Executing {call.tool_name}", details=details):
                result = await asyncio.wait_for(asyncio.to_thread(
                    self.tool_registry.execute, call.tool_name, call.args, self.config.agent.risk_level), timeout)
        except asyncio.TimeoutError:
            error = (f"'{call.tool_name}' did not finish in {timeout:.0f} seconds. It may still be running, "
                     "so its result is unknown.")
            self.display.show_error(error)
            return ToolResult(False, "", error, {"outcome_unknown": True})
        except Exception as error:
            return ToolResult(False, "", f"Error running {call.tool_name}: {error}")
        self.display.show_tool_result(call.tool_name, result)
        if show_diff and result.success and result.metadata.get("diff"):
            self.display.show_diff(result.metadata["diff"])
        return result

    # ── Model requests ──────────────────────────────────────────────────────

    @staticmethod
    def _merge_delta(message: dict, chunk: dict):
        """Add a streamed chunk to the message being received."""
        calls = message.setdefault("tool_calls", [])
        if chunk.get("message"):  # Ollama sends complete calls, possibly in several chunks.
            calls.extend(chunk["message"].get("tool_calls") or [])
            return
        delta = (chunk.get("choices") or [{}])[0].get("delta") or {}
        for part in delta.get("tool_calls") or []:
            index, call_id = part.get("index"), part.get("id") or ""
            if index is not None:
                call = next((c for c in calls if c.get("index") == index), None)
            elif call_id:
                call = next((c for c in calls if c["id"] == call_id), None)
            else:
                call = calls[-1] if calls else None
            if call is None:
                call = {"index": index, "id": "", "type": "function", "function": {"name": "", "arguments": ""}}
                calls.append(call)
            function = part.get("function") or {}
            if call_id and call["id"] != call_id:  # Some providers repeat the id in every part.
                call["id"] += call_id
            call["function"]["name"] += function.get("name") or ""
            arguments = function.get("arguments") or ""
            call["function"]["arguments"] += arguments if isinstance(arguments, str) else json.dumps(arguments)

    async def _chat_and_stream(self, messages, tools=None):
        """Send a request and show the reply while it arrives.

        Returns the text, or a message with its tool calls. Raises
        asyncio.TimeoutError when no data arrives for too long.
        """
        stream = self.llm_client.chat_stream(messages, tools=tools)
        message = {}

        async def next_chunk():
            try:
                return await stream.__anext__()
            except StopAsyncIteration:
                return _END

        async def chunks():
            # Local models can need minutes to load and read the first request.
            timeout = getattr(self.llm_client, "first_chunk_timeout", self.CHUNK_TIMEOUT)
            while (chunk := await run_until(next_chunk(), self._stopping, timeout)) is not _END:
                timeout = self.CHUNK_TIMEOUT
                if isinstance(chunk, str):
                    yield chunk
                elif isinstance(chunk, dict):
                    self._merge_delta(message, chunk)

        try:
            text = await self.display.stream_response(chunks(), text_calls=bool(tools) and not self._native)
        finally:
            await stream.aclose()
        if message.get("tool_calls"):
            return {"message": dict(message, content=text)}
        return text

    # ── History ─────────────────────────────────────────────────────────────

    def save_to_history(self, db_path: str, custom_title: str = None, session_id: int = None):
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        messages = self.context.get_messages()
        title = custom_title or next((m["content"][:50] for m in messages
                                      if m["role"] == "user" and m.get("content")), "Conversation")
        date = datetime.datetime.now().isoformat()
        content = json.dumps(messages, ensure_ascii=False)
        tokens = int(self.context.token_count)
        conn = sqlite3.connect(db_path)
        try:
            with conn:
                conn.execute('''CREATE TABLE IF NOT EXISTS history
                                (id INTEGER PRIMARY KEY AUTOINCREMENT, date TEXT, title TEXT,
                                 model TEXT, tokens INTEGER, content TEXT)''')
                if session_id:
                    updated = conn.execute(
                        "UPDATE history SET date=?, title=COALESCE(?, title), tokens=?, content=? WHERE id=?",
                        (date, custom_title, tokens, content, session_id)).rowcount
                    if updated:
                        return session_id
                return conn.execute("INSERT INTO history (date, title, model, tokens, content) VALUES (?, ?, ?, ?, ?)",
                                    (date, title, self.llm_client.model_name, tokens, content)).lastrowid
        finally:
            conn.close()

    def load_history(self, db_path: str, session_id: int):
        if not Path(db_path).exists():
            return False
        conn = sqlite3.connect(db_path)
        try:
            row = conn.execute("SELECT content FROM history WHERE id=?", (session_id,)).fetchone()
            messages = json.loads(row[0]) if row else None
        except (sqlite3.Error, ValueError):
            return False
        finally:
            conn.close()
        if not isinstance(messages, list):
            return False
        messages = [m for m in messages if isinstance(m, dict) and m.get("role")]
        for message in messages:
            for call in message.get("tool_calls") or []:
                call["id"] = call.get("id") or f"call_{uuid.uuid4().hex[:16]}"
                arguments = call.setdefault("function", {}).get("arguments")
                if not isinstance(arguments, str):
                    call["function"]["arguments"] = json.dumps(arguments or {}, ensure_ascii=False)
        self.context.replace_messages(repair_tool_calls(messages, "the session ended before this call ran."))
        ledger.clear()
        return True
