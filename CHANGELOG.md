# Changelog

## Unreleased

- Use Google's current library, `google-genai`, for Gemini. The previous one,
  `google-generativeai`, is discontinued. Your key, models and settings stay the same.
- Show the message of the service in Gemini errors, and close the connection when
  a reply is stopped.

## 1.4.0 — 2026-12-31

### Changes in behaviour

- `/clear` only clears the screen. Use `/new` to start another conversation.
- Unfinished plans are kept in TukiCode's data folder instead of the project.
- `occurrence` in `patch_file` counts from 1; -1 replaces every match.
- The npm package was removed. Use the installer, a release binary or the source.

### Agent

- Continue replies cut by the length limit, and never run an incomplete tool call.
- Keep the conversation usable after a refusal, a stop or an error.
- Detect repetition by its results. Repeating the tests after an edit is allowed;
  reading the same unchanged file again and again is not. On stopping, the agent
  says what is done and what is missing.
- Count tool calls, tool definitions and the reply against the context window.
  Shorten old results before summarising, and lose nothing if the summary fails.
- Use Claude with any `max_tokens`: plans and summaries failed above about 21,000.
- File names that are not valid UTF-8 no longer make every request fail.
- Stop during silent requests, planning and commands.
- Replace default models that providers retired. Add `max_steps`.

### Files and commands

- Add `/undo` for the file changes of the last request, with or without Git.
- Show the diff before asking for approval, and write exactly what was approved.
- Write files completely or not at all. Refuse to overwrite changes that the agent
  has not read. Keep encodings and line endings.
- Report new syntax errors in Python, JSON and TOML files to the model.
- Notice deletions inside `powershell -Command`, `bash -c`, `cmd /c` and parentheses.
- Delete links instead of what they point to. Block commands that delete a drive,
  the home folder, the project or the folders that contain it.
- Keep the end of long command output, and end every process a command started.

### Interface

- Adapt to small windows, from 80×24, and work without a mouse.
- Write messages with several lines, and keep the lines of pasted text.
- Accept answers in English and Spanish. Unclear answers are asked again.
- Keep the reading position when new output arrives.
- `Ctrl+C` copies, stops the agent or, pressed twice, exits.
- Make control characters visible, so a command cannot hide part of itself.
- `animations = false` keeps the mascot still.

### Search and installation

- Search in Rust without blocking the interface, in a stable order, including
  hidden files and other encodings. Files that usually hold credentials are left out
  unless they are named.
- Add binaries for Intel Macs and support Linux systems with glibc 2.35 or newer.
- Start every binary before publishing it, and publish `SHA256SUMS`.
- Add `tuki --version`.

## 1.3.6 — 2026-12-31

- Retry when the connection to OpenRouter cannot be established, including DNS
  failures, instead of ending the turn.
- Accept plans returned as a JSON object, a list or a single step. Plan and Build
  modes failed with models that follow JSON mode strictly.
- Remove extra blank lines from command output on Windows.
- Show file changes as a diff instead of an internal object name, and refresh the
  file explorer when the agent creates or removes files.
- Show command output in the Live Console while the command is running.
- Fix `tuki models` and the list of local Ollama models in `/model`.
- Save each session once when leaving with `/exit`.
- Show text containing brackets, such as `app/[id]/page.tsx`, exactly as written.
  Permission prompts, plans, replies and errors could hide part of a command or
  path, and some text closed the program.
- Ignore screen updates that arrive while the interface closes, which could raise
  an error on exit.
- Block the disk formatting tool without blocking commands such as
  `npm run format`.

## 1.3.5 — 2026-12-16

- Send the system prompt with every request. It was never installed, so models
  worked without instructions and text-based providers did not know the tools.
- Allow high-risk tools by default, still subject to confirmation, so writing
  files and running commands works. Saved configurations keep their limit; add
  the documented `/risk` command to change it. Blocked tools no longer ask for
  approval first and report the denial to the model.
- Discard plans rejected in Plan mode. Build mode only resumes plans whose
  execution had started.
- Let the agent read whole files: reads are limited by context size, not 50
  lines, and say where to continue.
- Move commands that exceed their time limit to the background instead of ending
  the turn. `get_process_output` reports the status and waits briefly.
- Preserve line endings when editing or replacing files, and stop corrupting
  accents and escapes inside code strings.
- Use the model chosen with `/model` for Gemini and Anthropic, and route
  `vendor/model` IDs to OpenRouter.

## 1.3.4 — 2026-10-30

- Guide first-time users through setup; incomplete setup is requested again.
- Link directly to OpenRouter API key creation and fetch coding recommendations
  with native tool support, prices, context sizes and free alternatives.
- Verify OpenRouter credentials, model access and an actual synthetic tool call
  before saving a selection and before opening an OpenRouter chat session.
  The probe never executes tools or sends project files; normal model charges
  and free-tier quotas apply.
- Keep the previous configuration when validation or saving fails, and guide
  users away from rejected models. Show actionable, redacted provider errors.
- Separate risk limits from approval frequency. Preserve Anthropic tool results
  and the correct types and optional arguments in tool schemas.
- Require tool evidence and a separate model review before completing Plan/Build
  steps. Stop dependent work on unverified steps and avoid retrying side effects.
  Step review is an additional model call, not a proof of correctness.
- Report real shell exit codes, including failed background commands, and keep
  stop/resume state consistent without starting concurrent operations.
- Save TOML atomically with correct escaping and retain all provider settings.
  Use writable user configuration paths for new installed copies.
- Reject ambiguous file patches consistently in Python and Rust.
- Fix the native Rust build, package controllers/integrations/prompts and runtime
  dependencies, and build the native extension before packaging release binaries.
- Restore the last submitted message with Ctrl+Up without sending it.
- Add regression workflows and tests. Tool calls remain sequential; Rust code
  search runs in parallel.
