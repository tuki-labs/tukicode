import os
import pathlib
import re
import signal
import subprocess
import sys
import threading
import time

from .base import RiskLevel, ToolResult, tool
from .registry import registry

COLUMNS, ROWS = 120, 40
MAX_FOREGROUND_SECONDS = 120
MAX_CAPTURED = 2_000_000    # Bytes of output kept per process.
MAX_FINISHED = 20           # Finished background commands that can still be read.
SCREEN_INTERVAL = 0.15      # Seconds between updates of the live console.

_display = None
_stop = threading.Event()


def set_display(display):
    global _display
    _display = display


def request_stop():
    """End the command that the agent is waiting for."""
    _stop.set()


def clear_stop():
    _stop.clear()


# ── Terminals ───────────────────────────────────────────────────────────────
# Both classes offer: pid, read() -> bytes (b"" if there is nothing yet, None at
# the end), write(text), poll() -> exit code or None, terminate() and close().

class _WindowsTerminal:
    def __init__(self, command: str, cwd: str, env: dict):
        from winpty import PTY
        self._pty = PTY(COLUMNS, ROWS)
        self._quiet_since = None
        # cmd.exe requires its own quoting rules; list2cmdline would escape
        # embedded quotes with backslashes, which cmd treats literally.
        environment = "\0".join(f"{key}={value}" for key, value in env.items()) + "\0"
        shell = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "cmd.exe")
        self._pty.spawn(shell, cwd=cwd, env=environment, cmdline=f' /d /s /c "{command}"')
        self.pid = self._pty.pid

    def read(self) -> bytes | None:
        try:
            data = self._pty.read(blocking=False)
        except Exception:
            data = ""  # Reading after the end is reported as an error.
        if data:
            self._quiet_since = None
            return data.encode("utf-8", errors="replace") if isinstance(data, str) else data
        # The terminal still delivers output for a moment after the command ends.
        if self.poll() is not None:
            self._quiet_since = self._quiet_since or time.monotonic()
            if time.monotonic() - self._quiet_since > 0.3:
                return None
        return b""

    def write(self, text: str):
        self._pty.write(text)

    def poll(self) -> int | None:
        return None if self._pty.isalive() else self._pty.get_exitstatus()

    def terminate(self):
        # Also ends the programs that the shell started.
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(self.pid)], capture_output=True, timeout=10,
                       creationflags=subprocess.CREATE_NO_WINDOW)

    def close(self):
        self._pty = _Closed(self.poll())


class _Closed:
    """Replaces a released terminal; dropping the real object frees its handles."""

    def __init__(self, exit_code):
        self._exit_code = exit_code

    def isalive(self):
        return False

    def get_exitstatus(self):
        return self._exit_code

    def read(self, blocking=False):
        return ""

    def write(self, text):
        raise OSError("The process has finished.")


class _UnixTerminal:
    def __init__(self, command: str, cwd: str, env: dict):
        from ptyprocess import PtyProcess
        shell = os.environ.get("SHELL") or "/bin/sh"
        self._process = PtyProcess.spawn([shell, "-c", command], cwd=cwd, env=env, dimensions=(ROWS, COLUMNS))
        self.pid = self._process.pid
        self._exit_code = None
        self._lock = threading.Lock()

    def read(self) -> bytes | None:
        import select
        try:
            if not select.select([self._process.fd], [], [], 0.1)[0]:
                return b""
            return os.read(self._process.fd, 65536) or None
        except (OSError, ValueError):
            return None

    def write(self, text: str):
        os.write(self._process.fd, text.encode("utf-8"))

    def poll(self) -> int | None:
        # ptyprocess may block here once the program closes its output.
        with self._lock:
            if self._exit_code is None:
                try:
                    pid, status = os.waitpid(self.pid, os.WNOHANG)
                except ChildProcessError:
                    pid, status = self.pid, 0
                if pid:
                    self._exit_code = os.waitstatus_to_exitcode(status)
            return self._exit_code

    def terminate(self):
        # The shell leads its own process group, which includes what it started.
        for number in (signal.SIGHUP, signal.SIGTERM, signal.SIGKILL):
            try:
                os.killpg(self.pid, number)
            except (ProcessLookupError, PermissionError):
                break
            deadline = time.monotonic() + 1
            while time.monotonic() < deadline:
                if self.poll() is not None:
                    return
                time.sleep(0.05)

    def close(self):
        if not self._process.closed:
            self._process.closed = True
            self._process.fileobj.close()
            self._process.fd = -1


class Session:
    """A command running in its own terminal, with its recent output."""

    def __init__(self, command: str, cwd: str, env: dict):
        self.command, self.cwd = command, cwd
        self.start_time = time.time()
        self.terminal = (_WindowsTerminal if sys.platform == "win32" else _UnixTerminal)(command, cwd, env)
        self.pid = self.terminal.pid
        self.dropped = 0
        self._output = bytearray()
        self._lock = threading.Lock()
        self._reader = threading.Thread(target=self._read, daemon=True)
        self._reader.start()

    @property
    def exit_code(self) -> int | None:
        return self.terminal.poll()

    def wait(self, seconds: float) -> bool:
        """Wait until the command ends, the time passes or the user stops. True if it ended."""
        deadline = time.monotonic() + seconds
        while self.exit_code is None:
            if _stop.is_set() or time.monotonic() >= deadline:
                return False
            time.sleep(0.05)
        self._reader.join(timeout=5)  # The end of the output can arrive after the exit.
        return True

    def output(self, max_lines: int = 500) -> str:
        with self._lock:
            data, dropped = bytes(self._output), self.dropped
        text = truncate_output(data, max_lines).strip()
        if dropped and not text.startswith("... [Truncated"):
            text = "... [Truncated older output] ...\n" + text
        if self.exit_code is not None and self._reader.is_alive():
            text += "\n(The output may be incomplete: another program still uses this terminal.)"
        return text

    def terminate(self):
        if self.exit_code is None:
            self.terminal.terminate()
        self._reader.join(timeout=2)
        self.terminal.close()

    def _read(self):
        # Drawing is slower than reading, and Windows discards output that is read too late.
        screen = _Screen()
        threading.Thread(target=screen.run, daemon=True).start()
        while True:
            chunk = self.terminal.read()
            if chunk is None:
                break
            if chunk:
                with self._lock:
                    self._output += chunk
                    if len(self._output) > 2 * MAX_CAPTURED:
                        cut = self._output.find(b"\n", len(self._output) - MAX_CAPTURED) + 1
                        cut = cut or len(self._output) - MAX_CAPTURED
                        del self._output[:cut]
                        self.dropped += cut
                screen.feed(chunk)
            else:
                time.sleep(0.01)
        screen.finish()
        if self.exit_code is not None:
            self.terminal.close()


class _Screen:
    """Shows the output in the live console the way a real terminal would."""

    LIMIT = 16384  # More pending output than this is skipped: only the last screen is visible anyway.

    def __init__(self):
        self._pending = bytearray()
        self._lock = threading.Lock()
        self._finished = threading.Event()
        self._last = ""
        self._stream = None

    def feed(self, chunk: bytes):
        with self._lock:
            self._pending += chunk
            del self._pending[:-2 * self.LIMIT]

    def finish(self):
        self._finished.set()

    def run(self):
        while not self._finished.wait(SCREEN_INTERVAL):
            self._draw()
        self._draw()

    def _draw(self):
        with self._lock:
            data = bytes(self._pending)
            self._pending.clear()
        if not data or _display is None:
            return
        try:
            import pyte
            if self._stream is None or len(data) > self.LIMIT:
                self._screen = pyte.Screen(COLUMNS, ROWS)
                self._stream = pyte.ByteStream(self._screen)
            self._stream.feed(data[-self.LIMIT:])
            text = "\n".join(line.rstrip() for line in self._screen.display).rstrip()
            if text and text != self._last:
                self._last = text
                _display.set_console_screen(text)
        except Exception:
            self._stream = None  # The preview must never affect the command.


_bg_processes: dict[int, Session] = {}


def _forget_old_sessions():
    finished = [pid for pid, session in list(_bg_processes.items()) if session.exit_code is not None]
    for pid in finished[:-MAX_FINISHED]:
        _bg_processes.pop(pid, None)


def stop_all():
    """End every command started here, when TukiCode closes."""
    for pid in list(_bg_processes):
        session = _bg_processes.pop(pid, None)
        try:
            session.terminate()
        except Exception:
            pass


# ── Safety net ──────────────────────────────────────────────────────────────
# Approval by the user is the real protection. This only refuses commands that
# are practically never intended, in their usual spellings.

_NEVER = re.compile(r"\bformat-volume\b|\bdiskpart\b|:\(\)\s*\{\s*:\|:&\s*\};:|(?:^|[\s;&|])mkfs(?:\.\w+)?\s|"
                    r"\bdd\b[^;&|\n]*\bof=/dev/(?:sd|hd|nvme|disk)", re.IGNORECASE)

# The disk tool as a command of its own, or any "format" aimed at a drive.
# Words such as "npm run format" or "--format" are harmless.
_FORMAT_DISK = re.compile(
    r"""(?:^|[&|;(\n]|\b(?:cmd(?:\.exe)?(?:\s+/\w+)*\s+/[ck]|call|start(?:\s+/\w+)*))\s*["'@]*
        (?:[\w:%\\.]*\\)?format(?:\.com|\.exe)?(?=["'\s]|$)
      | (?<![-\w])format(?:\.com|\.exe)?["']?\s+(?:/\S+\s+)*["']?(?:[a-z]:(?![\\/]\w)|\\\\[?.]\\)""",
    re.IGNORECASE | re.VERBOSE)

_TOKEN = re.compile(r"""(?:"[^"]*"|'[^']*'|[^\s"'])+""")
# A shell that receives a script as quoted text. The script starts after the match.
_SCRIPT = re.compile(r"""(?<![\w.-])(?:
        (?:cmd|powershell|pwsh|(?:ba|z|da|a)?sh|su)(?:\.exe)?["']?(?:\s+[^\s"';&|]+){0,20}?
            \s+(?:/\S*[ck]|-[a-z]*c|-command|-argumentlist)
      | ssh(?:\.exe)?(?:\s+[^\s"';&|]+){1,20}? | (?:powershell|pwsh)(?:\.exe)?["']? | eval | iex | invoke-expression
    )\s+\\?["']""", re.IGNORECASE | re.VERBOSE)
_DELETE_COMMANDS = {"rm", "rmdir", "rd", "del", "erase", "remove-item", "ri"}
_SUBSTITUTION = re.compile(r"\$\(([^()]*)\)|`([\w./~][^`\n]*)`")
_SYSTEM_FOLDERS = {"/bin", "/boot", "/dev", "/etc", "/home", "/lib", "/opt", "/sbin", "/system", "/usr", "/users",
                   "/var", "/applications", "/library", "c:/windows", "c:/users", "c:/program files",
                   "c:/program files (x86)", "c:/programdata"}


def recursive_delete_targets(command: str) -> list[str]:
    """Targets of the commands that delete folders with their contents.

    Quotes, comments and escapes differ between shells, so this prefers to find too much:
    every line and every part between separators is read as a command.
    """
    command = re.sub(r"(?<=\s)\\\r?\n", " ", command).replace("\\;", " ;")
    command = re.sub(r"(?i)(?<![\w.\\/-])(rmdir|rd|del|erase)(?=/[a-z])", r"\1 ", command)  # rd/s/q
    command = re.sub(r"(?i)([{(])(?=(?:rm|rmdir|rd|del|erase|remove-item|ri)\s)", r"\1 ", command)  # %{ri x}
    scripts = [command[match.end():].replace('\\"', '"') for match in _SCRIPT.finditer(command)]
    texts = []
    for text in [command] + scripts:
        # What is inside $(...) or `...` is a command of its own, and one argument of the outer one.
        for _ in range(10):
            inner = [match[1] or match[2] or "" for match in _SUBSTITUTION.finditer(text)]
            if not inner:
                break
            texts += inner
            text = _SUBSTITUTION.sub("(output)", text)
        texts.append(text)
    targets = []
    for part in (part for text in texts for part in re.split(r"[;&|\n]+", text)):
        tokens = [token.replace('"', "").replace("'", "") for token in _TOKEN.findall(part)]
        names = [re.split(r"[\\/]", token.lower().lstrip("({@$`"))[-1].removesuffix(".exe") for token in tokens]
        for index in [i for i, name in enumerate(names) if name in _DELETE_COMMANDS][:50]:
            name = names[index]
            rest = [t for t in map(_without_closing_brackets, _join_groups(tokens[index + 1:])) if t]
            dos = [t for t in rest if re.fullmatch(r"(?:/[a-z](?::\w+)?)+", t, re.IGNORECASE)] \
                if name in ("rmdir", "rd", "del", "erase") else []
            flags = dos + [t for t in rest if t.startswith("-")]
            if "git" in names[:index] and "--cached" in flags:
                break  # The files stay where they are.
            recursive = any("/s" in f.lower() for f in dos) or any(
                f.lower() in ("--recursive", "-recurse") or (name in ("remove-item", "ri") and f.lower().startswith("-r"))
                or (name == "rm" and re.fullmatch(r"-\w*r\w*", f, re.IGNORECASE)) for f in flags)
            if recursive:
                # Without a visible target, for example after a pipe, it still deletes something.
                targets += [t for t in rest if t not in flags] or ["(unknown)"]
            if not any(t.startswith(("(", "{")) for t in rest):
                break
    return targets


def _join_groups(tokens: list[str]) -> list[str]:
    """Make one argument of a PowerShell expression such as (Join-Path $HOME cache)."""
    joined, position, closed = [], 0, True
    while position < len(tokens):
        end, depth = position, 0
        if closed and re.match(r"[$@]?\(", tokens[position]):
            for end in range(position, len(tokens)):
                depth += tokens[end].count("(") - tokens[end].count(")")
                if depth <= 0:
                    break
            else:
                end, closed = position, False
        joined.append(" ".join(tokens[position:end + 1]))
        position = end + 1
    return joined


def _without_closing_brackets(token: str) -> str:
    """Remove the brackets that close a group opened before this word."""
    while token and token[-1] in ")}`" and token.count(token[-1]) > token.count({")": "(", "}": "{"}.get(token[-1], "\0")):
        token = token[:-1]
    return token


def _is_protected(target: str, cwd: str) -> bool:
    home = pathlib.Path.home().as_posix().lower()
    path = re.sub(r"(?i)^(?:~|\$home|\$\{home\}|\$env:userprofile|%userprofile%)(?=$|[\\/])", lambda m: home, target)
    path = re.sub(r"(?i)^(?:%systemdrive%|\$env:systemdrive)", "c:", path).replace("\\", "/").lower()
    path = re.sub(r"/+", "/", path)
    project = pathlib.PurePath(os.path.abspath(cwd))
    if not re.match(r"/|[a-z]:", path):
        path = f"{project.as_posix().lower()}/{path}"
    contents = re.search(r"/\*(?:\.\*)?$", path)  # Everything inside a folder is as bad as the folder.
    path = os.path.normpath(path[:contents.start()] + "/" if contents else path).replace("\\", "/")
    if re.fullmatch(r"/+|[a-z]:/?\.?", path):
        return True
    # A project's own contents may be cleaned; the project itself and what contains it may not be deleted.
    parents = [home, *pathlib.PurePath(home).parents, *project.parents] + ([] if contents else [project])
    return path in _SYSTEM_FOLDERS or path in {pathlib.PurePath(p).as_posix().lower() for p in parents}


def is_blocked(command: str, cwd: str = None) -> bool:
    return bool(_NEVER.search(command) or _FORMAT_DISK.search(command)) or any(
        _is_protected(target, cwd or os.getcwd()) for target in recursive_delete_targets(command))


# ── Cleaning ────────────────────────────────────────────────────────────────

_TITLE = re.compile(r"\x1b[\]PX^_][^\x07\x1b]*(?:\x07|\x1b\\)")  # Titles, links and other hidden strings.
_FORWARD = re.compile(r"\x1b\[(\d*)C")
_MOVE = re.compile(r"\x1b\[[\d;]*[Hf]")
_ESCAPE = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|[ -/]+[0-~]|[0-Z\\^_`a-z=>])")
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def strip_control_sequences(text: str | bytes) -> str:
    """Turn raw terminal output into plain text, keeping the visible spacing."""
    if isinstance(text, bytes):
        text = text.decode("utf-8", errors="replace")
    text = _TITLE.sub("", text)
    text = _FORWARD.sub(lambda m: " " * min(int(m[1] or 1), 200), text)
    text = _MOVE.sub("\n", text)
    text = _CONTROL.sub("", _ESCAPE.sub("", text))
    # Windows terminals may surround one line break with extra carriage returns.
    text = re.sub(r"\r*\n\r*", "\n", text)
    # A progress bar rewrites its line; keep the last version.
    return re.sub(r"[^\r\n]*\r+(?=[^\r\n])", "", text).replace("\r", "")


def truncate_output(text: str | bytes, max_lines: int = 500) -> str:
    lines = strip_control_sequences(text or "").split("\n")
    if len(lines) <= max_lines:
        return "\n".join(lines)
    return f"... [Truncated first {len(lines) - max_lines} lines] ...\n" + "\n".join(lines[-max_lines:])


# ── Tools ───────────────────────────────────────────────────────────────────

def foreground_seconds(value) -> int:
    """Seconds run_shell may wait before moving a command to the background."""
    try:
        return max(1, min(int(value), MAX_FOREGROUND_SECONDS))
    except (TypeError, ValueError, OverflowError):
        return 30


def _environment() -> dict:
    env = dict(os.environ, FORCE_COLOR="1", TERM="xterm-256color", COLORTERM="truecolor", CI="false",
               GIT_PAGER="cat", GH_PAGER="cat")
    # PYTHONUNBUFFERED is not set: a terminal needs none, and it makes Python cut large writes on Windows.
    if sys.platform != "win32":
        # A pager would wait for a key that nobody can press.
        env.update(PAGER="cat", MANPAGER="cat")
    return env


@tool("run_shell", "Runs a command and waits up to timeout_seconds (max 120); a slower command continues in the "
                   "background. Use background=True for servers and other programs that do not end.", RiskLevel.HIGH)
def run_shell(command: str, cwd: str = None, timeout_seconds: int = 30, background: bool = False) -> ToolResult:
    command = command.strip()
    if not command:
        return ToolResult(False, "", "The command is empty.")
    if sys.platform == "win32" and "\n" in command:
        return ToolResult(False, "", "cmd.exe would run only the first line of this command. Nothing was executed. "
                                     "Join the commands with && or write them to a script file and run it.")
    folder = os.path.abspath(os.path.expanduser(cwd)) if cwd else os.getcwd()
    if not os.path.isdir(folder):
        return ToolResult(False, "", f"The working directory '{cwd}' does not exist. Nothing was executed.")
    if is_blocked(command, folder):
        return ToolResult(False, "", "The command was refused because it would format a disk or delete a system or "
                                     "home folder. Nothing was executed.")
    seconds = foreground_seconds(timeout_seconds)
    try:
        session = Session(command, folder, _environment())
    except Exception as e:
        return ToolResult(False, "", f"Error starting process: {e}")
    pid = session.pid
    if background:
        _bg_processes[pid] = session
        _forget_old_sessions()
        return ToolResult(True, f"Command started in background (PID {pid}). Use get_process_output to monitor it.",
                          metadata={"pid": pid, "background": True})
    if session.wait(seconds):
        code = session.exit_code
        output = session.output()
        session.terminate()
        return ToolResult(code == 0, output, None if code == 0 else f"Command exited with code {code}.",
                          {"command": command, "cwd": folder, "exit_code": code,
                           "execution_time_ms": int((time.time() - session.start_time) * 1000)})
    if _stop.is_set():
        session.terminate()
        return ToolResult(False, session.output(), "Stopped by the user. The command was ended before it finished.",
                          {"command": command, "cwd": folder, "stopped": True})
    _bg_processes[pid] = session
    _forget_old_sessions()
    return ToolResult(True, f"The command is still running after {seconds}s, so it was moved to the background (PID {pid}).\n"
                            f"Output so far:\n{session.output()}\n\nUse get_process_output to continue monitoring it.",
                      metadata={"pid": pid, "background": True, "timed_out_moved_to_bg": True})


def _session(pid: int) -> Session:
    if pid not in _bg_processes:
        known = ", ".join(map(str, _bg_processes)) or "none"
        raise ValueError(f"No process found with PID {pid}. Known processes: {known}.")
    return _bg_processes[pid]


@tool("get_process_output", "Reads status and output of a background process. Waits up to wait_seconds (max 25) for it to finish.", RiskLevel.MEDIUM)
def get_process_output(pid: int, wait_seconds: int = 10) -> ToolResult:
    try:
        session = _session(pid)
    except ValueError as e:
        return ToolResult(False, "", str(e))
    # Waiting here keeps the agent from spending all its turns on instant polls.
    finished = session.wait(max(0, min(wait_seconds, 25)))
    status, code = ("Finished", session.exit_code) if finished else ("Running", None)
    return ToolResult(not finished or code == 0, f"[Status: {status}]\n{session.output()}",
                      f"Command exited with code {code}." if finished and code != 0 else None,
                      {"pid": pid, "status": status, "command": session.command, "exit_code": code})


@tool("list_processes", "Lists the background processes and whether they are still running.", RiskLevel.MEDIUM)
def list_processes() -> ToolResult:
    lines = []
    for pid, session in list(_bg_processes.items()):
        code = session.exit_code
        state = f"running for {int(time.time() - session.start_time)}s" if code is None else f"finished with code {code}"
        lines.append(f"  PID {pid}: {session.command} ({state})")
    return ToolResult(True, "\n".join(["Background processes:"] + lines) if lines else "No background processes.")


@tool("stop_process", "Stops a background process and the programs it started.", RiskLevel.HIGH)
def stop_process(pid: int) -> ToolResult:
    try:
        session = _session(pid)
        session.terminate()
    except Exception as e:
        return ToolResult(False, "", f"Error: {e}")
    _bg_processes.pop(pid, None)
    return ToolResult(True, f"Process {pid} stopped.")


@tool("send_process_input", "Types text into a running background process and presses Enter, for example to answer a question.", RiskLevel.HIGH)
def send_process_input(pid: int, text: str) -> ToolResult:
    try:
        session = _session(pid)
        if session.exit_code is not None:
            raise ValueError(f"Process {pid} has already finished.")
        # Enter is a carriage return on every system. Exactly one is sent.
        text = re.sub(r"\r?\n$", "", text)
        session.terminal.write(text.replace("\r\n", "\r").replace("\n", "\r") + "\r")
    except Exception as e:
        return ToolResult(False, "", f"Error sending input: {e}")
    return ToolResult(True, f"Input sent to PID {pid}.")


for _tool in (run_shell, get_process_output, list_processes, stop_process, send_process_input):
    registry.register(_tool)
