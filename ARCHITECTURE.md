# TukiCode Architecture

How a message becomes changes in your project, which file does each part, and the rules that keep it safe.

## Files

| File | What it does |
|---|---|
| `tuki.py` | Commands of the terminal program (`chat`, `config`, `history`, `models`) |
| `config.py` | Reads, checks and saves `tukicode.toml` |
| `version.py` | The only place with the version number |
| `core/controller.py` | Connects configuration, model, conversation and plans with the interface |
| `agent/loop.py` | One turn: ask the model, run its tools, repeat |
| `agent/context.py` | The conversation, and how it is made to fit the model |
| `agent/progress.py` | Detects a turn that repeats itself |
| `agent/parser.py` | Finds tool calls in replies of models without native tool calling |
| `agent/planner.py`, `agent/executor.py`, `agent/state.py` | Create a plan, run and check its steps, and save it |
| `agent/prompts.py`, `prompts/system_prompt.json` | Instructions for the model |
| `agent/*_client.py` | Ollama, OpenRouter, Gemini and Anthropic |
| `tools/registry.py` | Lists the tools, checks their arguments and applies the risk limit |
| `tools/workspace.py` | Paths, encodings, safe writing and the record of files read |
| `tools/file_tools.py`, `tools/search_tools.py`, `tools/shell_tools.py` | The tools themselves |
| `tools/undo.py` | Earlier contents of changed files, for `/undo` |
| `tuki_native/` | File search in Rust; optional |
| `ui/app.py`, `ui/screens.py`, `ui/widgets.py` | The interface, its dialogs and its own widgets (Textual) |
| `ui/display.py` | Passes messages from the agent to the interface |
| `ui/text.py` | Makes text from outside safe to show |

## A turn

1. `AgentLoop.run_turn` adds your message and makes sure that the conversation fits (see below).
2. The model replies in pieces, which are shown as they arrive. If the connection stalls, the request is repeated; no tool has run yet, so nothing happens twice.
3. If the reply is text, the turn ends. If it was cut by a length limit, the model is asked to continue. An incomplete tool call is never run.
4. If the reply has tool calls, each one is checked, confirmed with you when needed, and run in order. Its result goes back to the model, and the loop repeats.
5. Every turn ends with a status: `finished`, `cancelled`, `stopped`, `timed_out`, `truncated`, `stalled` or `limit_reached`. When it stalls or reaches `max_steps`, the model gets one last request, without tools, to say what is done and what is missing.

However a turn ends, `ConversationContext.repair` answers the calls left open. APIs reject a conversation with a call that has no result.

### Progress, not counts

`ProgressGuard` compares results instead of counting equal calls. Any change to a file starts the count again, so repeating the tests after each edit is fine. Three actions without new information produce a warning for the model; six end the turn. Waiting for a background process never counts.

### Memory

Messages, tool calls, tool definitions and room for the reply count against the context window. Space is made in this order:

1. Old tool results are shortened. This needs no request.
2. Old messages are summarised by the model.
3. If the summary fails, the oldest exchanges are removed, with a note that says so.

Your current request is always kept. The summary enters as a record in a user message, never as a system message, so text read from a file cannot become an instruction with authority.

Messages written by the program start with `[TukiCode]`. Reminders are sent with one request and not stored.

## Plans

`Planner` asks for a list of steps. `Executor` runs each one as a turn, and a separate request compares the result with the evidence from the tools. A step that is not verified blocks the ones that follow. Plans are saved in TukiCode's data folder, by project, never inside the project.

## Safety rules

- **Risk and autonomy are different.** `risk_level` blocks tools; `autonomy_level` decides how often you are asked.
- **Edits are shown before they are approved**, and what you approved is exactly what is written.
- **Files are written completely or not at all**: to a temporary file first, then replaced. Encoding and line endings are kept.
- **A file is not overwritten if it changed** after the agent read it. Replacing a whole file also requires having read it completely.
- **Text from outside is never interpreted as formatting.** Models, files and commands go through `safe_text` or `reveal`, which make control characters visible. Only strings written in TukiCode may use Rich markup.
- **Commands** that would delete a drive, your home folder, the project or its parent folders are blocked. This is a safety net and not a sandbox: commands run with your permissions.

## Rust

`tuki_native` has two functions, `search_code` and `find_files`. They release Python's lock, so the interface keeps responding. `tools/search_tools.py` has the same functions in Python, and `tests/test_native_search.py` checks that the answers are equal. A regular expression that Rust does not support uses the Python version.

We measured the other candidates (project tree, reading files, cleaning terminal output, counting tokens). All are small next to one request to a model, so they stay in Python.

## Common changes

- **A new tool**: a function with `@tool(name, description, risk)` that returns a `ToolResult`, registered in `registry`. Argument types come from its signature. Set `metadata["changed"]` if it modifies something.
- **A new command**: `TukiApp.handle_command` in `ui/app.py`, plus `/help` and both READMEs.
- **A new provider**: a client with the same methods as `agent/anthropic_client.py`, and a branch in `TukiController.switch_model`.
- **Showing something from the agent**: a method of `TukiDisplay`. The agent never touches widgets.
