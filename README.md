# TukiCode

<div align="center">
  <img src="./media/tukilogo.png" alt="TukiCode Logo" width="100"/>
  <h3>Stable Release v1.4.0</h3>
  <p>
    <a href="https://github.com/tuki-labs/tukicode/stargazers">
      <img src="https://img.shields.io/github/stars/tuki-labs/tukicode?style=for-the-badge&logo=github&logoColor=white&color=2997ff&labelColor=0d0d0d" alt="Stars"/>
    </a>
    <a href="https://github.com/tuki-labs/tukicode/releases/latest">
      <img src="https://img.shields.io/github/v/release/tuki-labs/tukicode?style=for-the-badge&logo=rocket&logoColor=white&color=2997ff&labelColor=0d0d0d&label=release" alt="Release"/>
    </a>
    <a href="https://github.com/tuki-labs/tukicode/blob/main/LICENSE">
      <img src="https://img.shields.io/badge/license-MIT-2997ff?style=for-the-badge&logo=opensourceinitiative&logoColor=white&labelColor=0d0d0d" alt="License"/>
    </a>
    <br/>
    <img src="https://img.shields.io/badge/python-3.11+-3776AB?style=for-the-badge&logo=python&logoColor=white&labelColor=0d0d0d" alt="Python"/>
    <img src="https://img.shields.io/badge/rust-engine-CE422B?style=for-the-badge&logo=rust&logoColor=white&labelColor=0d0d0d" alt="Rust"/>
    <img src="https://img.shields.io/badge/platform-win%20%7C%20mac%20%7C%20linux-555?style=for-the-badge&logo=linux&logoColor=white&labelColor=0d0d0d" alt="Platform"/>
  </p>
</div>

**TukiCode** is an open-source CLI coding agent built in Python & Rust. It runs locally with Ollama or in the cloud with OpenRouter, Gemini, and Anthropic. It features a fully asynchronous architecture designed for high performance and responsiveness.

![TukiCode shows the exact change to a Python file and asks for permission before writing it](./media/tukicode-shows-changes-before-approval.png)

![TukiCode fixes a bug and runs the tests, with their output in the Live Console](./media/tukicode-fixes-bug-and-runs-tests.png)

---

## What's New

- **Fast Code Search in Rust (`tuki_native`)** - Code and file search read files in parallel in Rust, without blocking the interface. Installations without the module use the same search in Python.
- **Multiple Tool Calls** - The agent accepts several tool calls per turn and executes them in order.
- **Prompt Caching** - Native support for Anthropic context caching, slashing token costs and radically improving Time To First Token (TTFT).
- **Smart Background Shell** - Long-running commands no longer fail due to timeouts; they are transparently relegated to a background process (with smart Anti-Loop monitoring) while the UI continues showing live progress.
- **True Cross-Platform** - The prompt engine dynamically detects your OS (Windows, macOS, Linux) to adapt shell commands and paths automatically.
- **Optimized ReAct Loop** - Context memory compression is now non-blocking (async), avoiding UI freezes. Context bloat is prevented by truncating large tool outputs, and the anti-loop mechanism is stricter to save API calls.
- **Asynchronous Architecture** - All LLM clients use native async methods (httpx, asyncio) for non-blocking execution and faster streaming.
- **MVC Separation** - Business logic, AI model switching, and database interactions are isolated in a dedicated Controller, completely separated from the UI layer.
- **Structured Planner** - The agent's planner strictly enforces JSON structured outputs to generate precise, atomic step-by-step implementation plans.
- **Full TUI** - Fullscreen interface (Textual) with chat panel, file explorer, and Live Console.
- **Interactive Terminal (PTY)** - Real pseudo-terminal for long-running servers and interactive commands.
- **Multi-Provider Support** - Ollama (local), OpenRouter, Gemini, Anthropic.

---

## Installation

### Windows (PowerShell)

```powershell
iwr https://tukicode.site/api/install.ps1 | iex
```

Downloads `tuki.exe` to `%LOCALAPPDATA%\TukiCode\bin` and adds it to your PATH.

### macOS

```bash
curl -fsSL https://tukicode.site/api/install.sh | bash
```

**First run on macOS:** If you see a security warning, run:

```bash
xattr -d com.apple.quarantine ~/.local/bin/tuki
```

### Linux

```bash
curl -fsSL https://tukicode.site/api/install.sh | bash
```

Both macOS and Linux install `tuki` to `~/.local/bin` and update your shell profile automatically.

### From source (any OS)

```bash
git clone https://github.com/tuki-labs/tukicode.git
cd tukicode
pip install -r requirements.txt
python tuki.py chat
```

---

## Quick Start

```bash
# 1. Configure your AI provider
tuki config --setup

# 2. Start the agent
tuki chat
```

---

## Configuration

```bash
tuki config --setup     # Interactive wizard
tuki config             # Show current configuration
```

### Recommended free models (via OpenRouter)

| Model | Notes |
|---|---|
| `tencent/hy3-preview:free` | Recommended: best tool-calling on free tier |
| `moonshotai/kimi-k2.5` | Fast reasoning |
| `deepseek/deepseek-chat-v3.2` | Strong coding tasks |

> TukiCode requires models with **native tool-calling support** for full agent functionality.

---

## Working Modes

TukiCode has three distinct operating modes, selectable via tabs in the TUI. Each routes your input through a different pipeline in `core/controller.py`.

| Mode | Tab | Pipeline | Best For |
|---|---|---|---|
| **Chat** | Chat Mode | `AgentLoop.run_turn()` directly | Quick questions, isolated fixes, explanations |
| **Plan** | Plan Mode | `Planner` → shows steps → **asks confirmation** → `Executor` | Controlled multi-step tasks where you want to review before execution |
| **Build** | Build Mode | `Planner` → **shows steps** → `Executor` immediately | Autonomous end-to-end project generation without interruptions |

### Chat Mode

The agent receives your message and enters the ReAct loop directly. It thinks, calls tools, observes results, and loops until it produces a `FinalResponse`. No structured plan is generated — the model decides each action on the fly.

### Plan Mode

1. Your message is sent to `Planner.generate_plan()`, which calls the LLM and returns a JSON array of atomic steps.
2. The plan is displayed and the agent **pauses**, asking `"Do you want to execute this plan? (y/n)"`.
3. If confirmed, `Executor.execute_plan()` runs each step sequentially via `AgentLoop.run_turn()`, with tool evidence and a separate structured review before completing each step. Unverified steps block dependent work; interrupted steps remain pending. Transport retries only occur before any tool is invoked.

### Build Mode

1. If this project has an unfinished plan, TukiCode shows it and asks whether to resume it. Plans are stored in TukiCode's own data folder, never inside the project.
2. If there is no existing plan, `Planner.generate_plan()` is called automatically. The generated plan is **displayed** in the chat before execution starts.
3. `Executor.execute_plan()` runs immediately — **no confirmation is asked**.

> **When to use Build vs Plan:** Use **Plan** when you want to review and approve the strategy first. Use **Build** when you trust the agent to scaffold autonomously and want speed.

---

## Chat Commands

| Command | Description |
|---|---|
| `/help` | List all available commands |
| `/setup` | Open configuration wizard inside the chat |
| `/model` | Switch AI model |
| `/autonomy [low\|medium\|high]` | Control how often the agent asks for confirmation |
| `/risk [low\|medium\|high]` | Set the highest tool risk allowed (default `high`; writing files and running commands need `high`) |
| `/copy [n\|all]` | Copy the last code block, block `n`, or the whole reply |
| `/history` | Show recent sessions |
| `/new` | Save this conversation and start another |
| `/undo` | Undo the file changes of the last request, with or without Git. Repeat it to go further back. Files you changed afterwards are left alone, and changes made by shell commands are not covered |
| `/clear` | Clear the screen; the conversation continues |
| `/exit` | Exit and save the session |

### Keyboard shortcuts

| Shortcut | Action |
|---|---|
| `Enter` / `Ctrl+J` | Send the message / start a new line. Pasted text keeps all its lines |
| `PageUp` / `PageDown` | Scroll the chat while you write |
| `Tab` / `Shift+Tab` | Move between panels; the active one has a blue border |
| `/` | Return to the message box from another panel |
| `Ctrl+S` | Stop the model request or command in progress |
| `Ctrl+C` | Copy the selected text, close a dialog or stop the agent. Press it twice to exit |
| `Ctrl+B` | Show or hide the Live Console |
| `Ctrl+L` | Clear the screen |
| `Ctrl+↑` | Restore the last message for editing, without sending it |

### Accessibility

- Everything works without a mouse. Side panels give way to the chat in small windows, from 80×24 up.
- Questions accept `y`, `yes`, `s`, `si`, `sí`, `n` and `no`. Any other text asks again instead of deciding for you.
- Set `animations = false` under `[agent]` in `tukicode.toml`, or the environment variable `TEXTUAL_ANIMATIONS=none`, to keep the mascot still.
- Control characters in replies, files and commands are made visible, so a command cannot hide part of itself.

---

## Requirements

- Python 3.11+
- One of the following:
  - **Ollama** running locally (`ollama serve`)
  - API key for **OpenRouter**, **Gemini**, or **Anthropic**

---

## Native Search (`tuki_native`)

`tuki_native` is a small Rust extension, connected to Python with PyO3. It has two functions: `search_code` and `find_files`. Reading thousands of files is the one task where Python takes seconds; the rest of a turn is spent waiting for the model, so it stays in Python, where it is easier to read and change.

- Files are read in parallel, and results always come in the same order.
- Python keeps running meanwhile, so the interface and `Ctrl+S` respond.
- In a Git repository, files excluded by `.gitignore` are skipped when searching contents, and the agent is told so if nothing is found.
- Files that usually hold credentials, such as `.env` and private keys, are not searched unless you name them.

The release binaries include it. To check your installation, run `tuki --version`. To build it from source you need Rust: `pip install maturin`, then `pip install ./tuki_native`.

---

## How a turn works

- **Memory that fits.** Messages, tool calls, tool definitions and room for the reply are counted against the model's context window. Old tool output is shortened first, which needs no model request. Only then are old messages summarised, and your request is always kept.
- **Replies that arrive cut are continued**, and an incomplete tool call is never executed.
- **Repetition is judged by results.** Running the tests again after an edit is progress; reading the same unchanged file again is not. After several actions without anything new, the agent stops and says what is missing.
- **Edits are shown before you approve them.** Files are written completely or not at all. A file that you changed after the agent read it is never overwritten.
- **New syntax errors** in Python, JSON and TOML files are reported to the model immediately, so that it can fix them.

---

## Architecture Summary

```
tuki.py              <- CLI entry point (Typer)
tuki_native/         <- Code search in Rust (PyO3)
core/
  controller.py      <- TukiController (Business Logic and LLM Management)
agent/
  loop.py            <- ReAct reasoning loop (Async)
  planner.py         <- Structured JSON output planner
  executor.py        <- Step-by-step async plan executor
  clients...         <- Async API Clients
tools/
  registry.py        <- Tool registration and dispatch
ui/
  app.py             <- Textual TUI application
config.py            <- TOML configuration manager
```

For deeper technical documentation, see [ARCHITECTURE.md](./ARCHITECTURE.md).

## Step verification

Plan/Build verification requires observed tool results and an additional model review (one API call per step). It fails closed when evidence or the reviewer is unavailable. This review reduces false completion but is not a proof of correctness; run project-specific tests as part of each step. Risk limits and approval frequency are independent settings.

## OpenRouter setup

`tuki config --setup` and `/setup` link directly to [API key creation](https://openrouter.ai/settings/keys). They query the public catalog using `coding-high-to-low` (Artificial Analysis coding index) and filter for tool-capable chat models. Unscored models appear last according to OpenRouter; this ordering does not guarantee performance on a particular task.

Recommendations show base input/output prices per million tokens, context length and up to three free alternatives. Choose by number in the CLI or select a model in the TUI. The catalog lookup sends no API key and consumes no model tokens. During outages, the last cached catalog is explicitly labelled with its timestamp. Without a usable cache, manual model entry remains available with a compatibility warning.

### First launch and access checks

`tuki` or `tuki chat` starts setup until configuration has been completed. Cancelling setup does not mark it complete. New installations store settings in a writable user directory; existing configuration paths and editable checkouts are preserved.

Before saving an OpenRouter selection, setup validates the API key and requests a synthetic native tool call. The returned call is inspected and never executed; no project files are sent. The check allows up to 256 output tokens at the selected model's normal pricing and quota. Access is checked again when starting an OpenRouter chat session.

Access rejection returns to model selection; rejected credentials request a replacement key. Network errors can be retried or abandoned without overwriting the previous configuration. There is no automatic switch to a paid model. Provider availability can still change after validation; later errors retain the service's actual explanation.
