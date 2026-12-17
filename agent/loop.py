import sqlite3
import datetime
import asyncio
from pathlib import Path
from .parser import parse_response, ToolCall, FinalResponse, extract_thinking
from tools.base import RiskLevel
from .result import TurnResult
import json
from rich.text import Text

# ── tuki_native: Rust-accelerated token estimation ──────────────────────────
try:
    import tuki_native as _native
    _NATIVE = True
except ImportError:
    _native = None
    _NATIVE = False


def limit_tool_output(tool_name: str, result, context_window: int) -> str:
    """Fit a tool result in the conversation without hiding what was omitted.

    File reads stay contiguous, up to about a quarter of the context window,
    and say where to continue. Other outputs keep a short summary.
    """
    output = result.output
    if not output:
        return output
    if tool_name != "read_file":
        if _NATIVE and hasattr(_native, "smart_truncate"):
            return _native.smart_truncate(output, 50)
        lines = output.splitlines()
        if len(lines) <= 50:
            return output
        # Command failures and progress are usually at the end.
        return "\n".join(lines[:15] + [f"... [{len(lines) - 50} lines omitted] ..."] + lines[-35:])

    budget = max(context_window * 3 // 4, 2000)  # ~3 characters per token
    if len(output) <= budget:
        return output
    kept = output[:budget].split("\n")
    if len(kept) > 1:
        kept.pop()  # Drop the partial last line; it is read again on continuation.
        note = ""
    else:
        note = " This line is too long and was cut."
    start = result.metadata.get("showing_from", 0)
    total = result.metadata.get("total_lines", "?")
    next_line = start + len(kept)
    return "\n".join(kept) + (f"\n\n... (Showing lines {start + 1}-{next_line} of {total}.{note} "
                              f"Use read_file with start_line={next_line} to continue.)")


class AgentLoop:
    def __init__(self, config, llm_client, tool_registry, context, display):
        self.config = config
        self.llm_client = llm_client
        self.tool_registry = tool_registry
        self.context = context
        self.display = display
        self._stop_requested = False
        self._cached_native_tools = None

    async def _refresh_system_prompt(self):
        """Install current instructions, also after /model, /autonomy or a resumed session."""
        from .prompts import build_system_prompt
        # The project tree touches the disk; keep it off the UI event loop.
        sys_prompt = await asyncio.to_thread(
            build_system_prompt, self.config, self.tool_registry,
            getattr(self.llm_client, "supports_tool_calling", False))
        self.context.set_system_prompt(sys_prompt)

    def _get_native_tools(self):
        if self._cached_native_tools is not None:
            return self._cached_native_tools
        native_tools = []
        for t in self.tool_registry.get_schema():
            native_tools.append({
                "type": "function",
                "function": {
                    "name": t["name"],
                    "description": t["description"],
                    "parameters": t["parameters"]
                }
            })
        self._cached_native_tools = native_tools
        return native_tools

    async def run_turn(self, user_message: str) -> str:
        await self._refresh_system_prompt()
        self.context.add_message("user", user_message)
        self._turn_confirmed = False
        tool_results = []
        self.turn_tools_started = False

        # ── Anti-loop: tracking de repeticiones (improved) ──
        from collections import Counter
        tool_call_history = []   # lista completa de firmas
        cycle_counter = Counter()
        MAX_ITERATIONS = 20
        NUDGE_AT = 8
        MAX_REPEATED = 2         # max veces que una firma exacta puede repetir
        MAX_CYCLE_LENGTH = 4     # detectar ciclos de hasta 4 pasos

        try:
            for iteration in range(MAX_ITERATIONS):
                if self._stop_requested:
                    self._stop_requested = False
                    return TurnResult("Agent execution stopped by user.", "stopped", tool_results)

                await self.context.compress_if_needed(self.llm_client, self.display)
                messages = self.context.get_messages()
                native_tools = self._get_native_tools()

                # ── Nudge: recordarle al modelo que debe terminar ──
                if iteration == NUDGE_AT:
                    self.context.add_message("system",
                        "You have been working for several steps. "
                        "If you have enough information, provide your FINAL RESPONSE now. "
                        "Do not call more tools unless strictly necessary."
                    )

                # ── Timeout por llamada al LLM (90s — increased for rate-limited APIs) ──
                try:
                    full_response = await asyncio.wait_for(
                        self._chat_and_stream(messages, native_tools),
                        timeout=90.0
                    )
                except asyncio.TimeoutError:
                    self.display.show_error("LLM response timed out. Retrying...")
                    continue

                # Debug — write to app dir, not user CWD
                try:
                    from config import get_app_dir
                    debug_path = get_app_dir() / "data" / "last_response.json"
                    debug_path.parent.mkdir(parents=True, exist_ok=True)
                    if isinstance(full_response, str):
                        debug_path.write_text(full_response, encoding="utf-8")
                    else:
                        debug_path.write_text(json.dumps(full_response, ensure_ascii=False), encoding="utf-8")
                except:
                    pass

                # Extraer thinking
                text_for_thinking = ""
                if isinstance(full_response, str):
                    text_for_thinking = full_response
                elif isinstance(full_response, dict):
                    if "message" in full_response:
                        text_for_thinking = full_response["message"].get("content", "") or ""
                    elif "choices" in full_response and full_response["choices"]:
                        text_for_thinking = full_response["choices"][0].get("message", {}).get("content", "") or ""

                if text_for_thinking:
                    thinking, clean_text = extract_thinking(text_for_thinking)
                    if thinking:
                        self.display.show_thinking(thinking)
                    else:
                        self.display.show_thinking("", visible=False)

                    if isinstance(full_response, str):
                        full_response = clean_text
                    elif isinstance(full_response, dict):
                        if "message" in full_response:
                            full_response["message"]["content"] = clean_text
                        elif "choices" in full_response and full_response["choices"]:
                            full_response["choices"][0]["message"]["content"] = clean_text

                use_native = getattr(self.llm_client, "supports_tool_calling", False)
                parsed = parse_response(full_response, use_native=use_native)

                if isinstance(parsed, list) and len(parsed) > 0 and all(isinstance(p, ToolCall) for p in parsed):
                    # Guardar en contexto la respuesta del assistant UNA VEZ
                    if isinstance(full_response, dict):
                        msg_obj = {}
                        if "choices" in full_response:
                            msg_obj = full_response["choices"][0].get("message", {})
                        elif "message" in full_response:
                            msg_obj = full_response["message"]
                        self.context.add_message("assistant", msg_obj.get("content"), tool_calls=msg_obj.get("tool_calls"))
                    else:
                        self.context.add_message("assistant", str(full_response))

                    has_loop_error = False

                    for parsed_tool in parsed:
                        if has_loop_error:
                            break # skip remaining tools if we detected a loop

                        # ── Anti-loop: improved cycle detection ──
                        if parsed_tool.tool_name not in ["get_process_output", "list_processes"]:
                            tool_signature = f"{parsed_tool.tool_name}:{json.dumps(parsed_tool.args, sort_keys=True)}"

                            # Track exact repetitions
                            cycle_counter[tool_signature] += 1
                            tool_call_history.append(tool_signature)

                            # Detection 1: Exact same call repeated too many times
                            if cycle_counter[tool_signature] > MAX_REPEATED:
                                self.context.add_message("tool",
                                    f"ERROR: Tool '{parsed_tool.tool_name}' has been called with the same arguments "
                                    f"{MAX_REPEATED + 1} times. Stop repeating and provide your FINAL RESPONSE.",
                                    tool_call_id=parsed_tool.call_id
                                )
                                self.display.show_error(
                                    f"Loop detected: '{parsed_tool.tool_name}' repeated. Forcing final response."
                                )
                                cycle_counter.clear()
                                tool_call_history.clear()
                                has_loop_error = True
                                continue

                            # Detection 2: Alternating cycle (A→B→A→B)
                            if len(tool_call_history) >= MAX_CYCLE_LENGTH * 2:
                                for cycle_len in range(2, MAX_CYCLE_LENGTH + 1):
                                    recent = tool_call_history[-cycle_len * 2:]
                                    first_half = recent[:cycle_len]
                                    second_half = recent[cycle_len:]
                                    if first_half == second_half:
                                        self.context.add_message("tool",
                                            f"ERROR: Cyclic pattern detected (repeating {cycle_len}-step cycle). "
                                            f"Stop the loop and provide your FINAL RESPONSE now.",
                                            tool_call_id=parsed_tool.call_id
                                        )
                                        self.display.show_error(
                                            f"Cycle detected: {cycle_len}-step pattern. Forcing final response."
                                        )
                                        cycle_counter.clear()
                                        tool_call_history.clear()
                                        has_loop_error = True
                                        break

                                if has_loop_error:
                                    continue

                            # Keep history bounded
                            if len(tool_call_history) > 20:
                                tool_call_history = tool_call_history[-10:]

                        # Confirmación por riesgo
                        tool_item = self.tool_registry._tools.get(parsed_tool.tool_name)
                        if tool_item:
                            from tools.base import BaseTool
                            tool_risk = tool_item.risk_level if isinstance(tool_item, BaseTool) else getattr(tool_item, "__tool_risk__")
                            risk_limit = RiskLevel.from_string(self.config.agent.risk_level)
                            if tool_risk.value > risk_limit.value:
                                # Report the denial as this call's result: asking for approval
                                # would be pointless, and raising would leave the call unanswered.
                                error = (f"Permission denied: '{parsed_tool.tool_name}' requires risk "
                                         f"{tool_risk.name}, current limit is {risk_limit.name}. It was not executed. "
                                         f"Only the user can raise the limit, with /risk {tool_risk.name.lower()}.")
                                self.display.show_error(error)
                                self.context.add_message("tool", f"Success: False\nError:\n{error}",
                                                         tool_call_id=parsed_tool.call_id)
                                tool_results.append({"tool": parsed_tool.tool_name, "args": parsed_tool.args,
                                                     "success": False, "output": "", "error": error, "metadata": {}})
                                continue

                            autonomy = self.config.agent.autonomy_level.lower()
                            should_prompt = True

                            if autonomy == "high":
                                if self._turn_confirmed:
                                    should_prompt = False
                            elif autonomy == "medium":
                                if tool_risk.value < RiskLevel.HIGH.value:
                                    should_prompt = False

                            if should_prompt and tool_risk.value >= RiskLevel.MEDIUM.value:
                                # Text, not markup: the user must see exactly what will run.
                                details = ()
                                if "command" in parsed_tool.args: details = ("Command: ", (str(parsed_tool.args['command']), "yellow"))
                                elif "path" in parsed_tool.args: details = ("Path: ", (str(parsed_tool.args['path']), "yellow"))
                                elif "content" in parsed_tool.args:
                                    content = str(parsed_tool.args['content'])
                                    snippet = content[:50] + "..." if len(content) > 50 else content
                                    details = ("Content: ", (snippet, "yellow"))

                                msg = Text.assemble(
                                    ("Security Check", "bold yellow"),
                                    "\nAction: ", (parsed_tool.tool_name, "cyan"),
                                    "\nRisk: ", (tool_risk.name, "yellow"),
                                    "\n", *details, "\n¿Permitir ejecución?")

                                if hasattr(self.display, "confirm_async"):
                                    confirmed = await self.display.confirm_async(msg)
                                else:
                                    confirmed = self.display.confirm(msg)

                                if not confirmed:
                                    self.context.add_message("tool", "Action cancelled by user.", tool_call_id=parsed_tool.call_id)
                                    return TurnResult("Action cancelled by user. What would you like to do next?", "cancelled", tool_results)

                                self._turn_confirmed = True

                        # Ejecutar tool con timeout
                        details = ""
                        if "command" in parsed_tool.args: details = parsed_tool.args["command"]
                        elif "path" in parsed_tool.args: details = parsed_tool.args["path"]
                        if len(details) > 60: details = details[:57] + "..."

                        tool_timeout = 30.0
                        if parsed_tool.tool_name == "run_shell":
                            # run_shell moves slow commands to the background by itself;
                            # this limit must never win that race.
                            from tools.shell_tools import foreground_seconds
                            tool_timeout = foreground_seconds(parsed_tool.args.get("timeout_seconds", 30)) + 15.0

                        try:
                            with self.display.show_spinner(f"Executing {parsed_tool.tool_name}", details=details):
                                loop = asyncio.get_event_loop()
                                self.turn_tools_started = True
                                result = await asyncio.wait_for(
                                    loop.run_in_executor(None, self.tool_registry.execute, parsed_tool.tool_name, parsed_tool.args, self.config.agent.risk_level),
                                    timeout=tool_timeout
                                )
                        except asyncio.TimeoutError:
                            result_str = f"ERROR: Tool '{parsed_tool.tool_name}' timed out after {tool_timeout:.0f} seconds. Use background=True for long-running processes."
                            self.display.show_error(f"Tool '{parsed_tool.tool_name}' timed out.")
                            self.context.add_message("tool", result_str, tool_call_id=parsed_tool.call_id)
                            # A timed-out thread may still be running. Do not retry its side effects.
                            return TurnResult(result_str, "timed_out", tool_results)

                        self.display.show_tool_result(parsed_tool.tool_name, result)

                        if result.success and "diff" in result.metadata:
                            self.display.show_diff(result.metadata["diff"])

                        output_for_context = limit_tool_output(
                            parsed_tool.tool_name, result, self.context.context_window)

                        result_str = f"Success: {result.success}\nOutput:\n{output_for_context}"
                        if result.error:
                            result_str += f"\nError:\n{result.error}"

                        self.context.add_message("tool", result_str, tool_call_id=parsed_tool.call_id)
                        tool_results.append({"tool": parsed_tool.tool_name, "args": parsed_tool.args,
                                             "success": result.success,
                                             # Evidence for the step reviewer; full reads would overflow it.
                                             "output": limit_tool_output("", result, 0),
                                             "error": result.error, "metadata": result.metadata})

                    if has_loop_error:
                        continue

                elif isinstance(parsed, FinalResponse):
                    self.display.show_thinking("", visible=False)
                    self.context.add_message("assistant", parsed.text)
                    return TurnResult(parsed.text, "finished", tool_results)

            # Límite alcanzado — forzar respuesta con lo que tiene
            self.display.show_error("Max iterations reached. Forcing final response.")
            self.context.add_message("system", 
                "MAX ITERATIONS REACHED. You MUST provide your final response NOW. "
                "Summarize what you have done and what the result is."
            )
            return TurnResult("Iteration limit reached. Task completion was not verified.",
                              "limit_reached", tool_results)

        except Exception as e:
            from ui.display import StopRequestedException
            if isinstance(e, StopRequestedException):
                self._stop_requested = False
                return TurnResult("Execution stopped by user.", "stopped", tool_results)
            raise e

    def _merge_delta(self, target: dict, source: dict):
        """Fusiona un chunk de delta en un diccionario acumulado."""
        # Formato OpenRouter / OpenAI
        if "choices" in source and len(source["choices"]) > 0:
            delta = source["choices"][0].get("delta", {})
            if "tool_calls" in delta:
                if "choices" not in target:
                    target["choices"] = [{"message": {"tool_calls": []}}]
                
                target_tc = target["choices"][0]["message"]["tool_calls"]
                for stc in delta["tool_calls"]:
                    idx = stc.get("index", 0)
                    while len(target_tc) <= idx:
                        target_tc.append({"id": "", "type": "function", "function": {"name": "", "arguments": ""}})
                    
                    ttc = target_tc[idx]
                    if "id" in stc: ttc["id"] += stc["id"]
                    func = stc.get("function", {})
                    if "name" in func: ttc["function"]["name"] += func["name"]
                    if "arguments" in func: ttc["function"]["arguments"] += func["arguments"]
            
            # Mantener otros metadatos
            for key in ["id", "model", "object"]:
                if key in source: target[key] = source[key]
        
        # Formato Ollama
        if "message" in source:
            if "choices" not in target:
                target["choices"] = [{"message": {"content": "", "tool_calls": []}}]
            
            tmsg = target["choices"][0]["message"]
            smsg = source["message"]
            if "content" in smsg and smsg["content"]:
                tmsg["content"] += smsg["content"]
            if "tool_calls" in smsg:
                tmsg["tool_calls"] = smsg["tool_calls"] # Ollama suele mandar el tool_call completo

    async def _chat_and_stream(self, messages, tools=None):
        stream = self.llm_client.chat_stream(messages, tools=tools)
        
        full_dict = {}
        
        async def display_gen():
            nonlocal full_dict
            async for chunk in stream:
                if isinstance(chunk, str):
                    yield chunk
                elif isinstance(chunk, dict):
                    self._merge_delta(full_dict, chunk)
                    
        full_text = await self.display.stream_response(display_gen())
        
        if full_dict and "choices" in full_dict:
            return full_dict
        return full_text

    def save_to_history(self, db_path: str, custom_title: str = None, session_id: int = None):
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(db_path)
        c = conn.cursor()
        c.execute('''CREATE TABLE IF NOT EXISTS history
                     (id INTEGER PRIMARY KEY AUTOINCREMENT, 
                      date TEXT, 
                      title TEXT, 
                      model TEXT, 
                      tokens INTEGER,
                      content TEXT)''')
        
        date_str = datetime.datetime.now().isoformat()
        content_json = json.dumps(self.context.get_messages(), ensure_ascii=False)
        
        title = custom_title
        if not title:
            title = "Conversation"
            if len(self.context.messages) > 1:
                content = self.context.messages[1].get("content")
                if content:
                    title = content[:50] + "..."
        if session_id:
            c.execute("UPDATE history SET date=?, title=COALESCE(?, title), tokens=?, content=? WHERE id=?",
                      (date_str, custom_title, self.context.token_count, content_json, session_id))
        else:
            c.execute("INSERT INTO history (date, title, model, tokens, content) VALUES (?, ?, ?, ?, ?)",
                      (date_str, title, self.llm_client.model_name, self.context.token_count, content_json))
            session_id = c.lastrowid
        
        conn.commit()
        conn.close()
        return session_id

    def load_history(self, db_path: str, session_id: int):
        if not Path(db_path).exists():
            return False
        conn = sqlite3.connect(db_path)
        c = conn.cursor()
        try:
            c.execute("SELECT content FROM history WHERE id=?", (session_id,))
            row = c.fetchone()
            if row:
                messages = json.loads(row[0])
                self.context.messages = messages
                # Asegurar que content sea string para el conteo de tokens
                self.context.token_count = sum(len((m.get('content') or '').split()) * 1.3 for m in messages)
                return True
            return False
        except Exception:
            return False
        finally:
            conn.close()
