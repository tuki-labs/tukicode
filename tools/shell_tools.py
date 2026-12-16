import os
import re
import sys
import signal
import threading
import time
from abc import ABC, abstractmethod
from typing import Union, Dict, Any
import subprocess
from .base import tool, ToolResult, RiskLevel
from .registry import registry

# ── tuki_native: Rust-accelerated utilities ─────────────────────────────────
try:
    import tuki_native as _native
    # The source directory alone is importable as a namespace package.
    # Only enable acceleration when the compiled extension is actually loaded.
    _NATIVE = all(callable(getattr(_native, name, None)) for name in
                  ("strip_control_sequences", "strip_ansi", "truncate_output"))
except ImportError:
    _native = None
    _NATIVE = False

# ---------------------------------------------------------------------------
# Global state
# ---------------------------------------------------------------------------
_bg_processes: Dict[int, Dict[str, Any]] = {}
_display = None

def set_display(display):
    global _display
    _display = display

# ---------------------------------------------------------------------------
# PTY Abstraction Layer
# ---------------------------------------------------------------------------

class BasePTYProcess(ABC):
    """Abstract interface for a PTY process, regardless of OS."""

    @property
    @abstractmethod
    def pid(self) -> int: ...

    @abstractmethod
    def write(self, data: str) -> None: ...

    @abstractmethod
    def read(self, n: int) -> bytes: ...

    @abstractmethod
    def isalive(self) -> bool: ...

    @property
    @abstractmethod
    def exit_code(self) -> int | None: ...

    @abstractmethod
    def terminate(self) -> None: ...

    @abstractmethod
    def close(self) -> None: ...


class _WindowsPTY(BasePTYProcess):
    """Windows implementation backed by pywinpty."""

    def __init__(self, cmd: str, cwd: str | None, env: dict, dims: tuple[int, int]):
        from winpty import PTY, PtyProcess
        shell = r"C:\Windows\System32\cmd.exe"
        cols, rows = dims
        # cmd.exe requires its own quoting rules; list2cmdline would escape
        # embedded quotes with backslashes, which cmd treats literally.
        pty = PTY(cols, rows)
        env_block = "\0".join(f"{key}={value}" for key, value in env.items()) + "\0"
        pty.spawn(shell, cwd=cwd or os.getcwd(), env=env_block,
                  cmdline=f' /d /s /c "{cmd}"')
        self._proc = PtyProcess(pty)

    @property
    def pid(self) -> int:
        return self._proc.pid

    def write(self, data: str) -> None:
        self._proc.write(data)

    def read(self, n: int) -> bytes:
        chunk = self._proc.read(n)
        if isinstance(chunk, str):
            return chunk.encode("utf-8", errors="replace")
        return chunk

    def isalive(self) -> bool:
        return self._proc.isalive()

    @property
    def exit_code(self) -> int | None:
        return self._proc.exitstatus

    def terminate(self) -> None:
        self._proc.terminate()

    def close(self) -> None:
        self._proc.close()


class _UnixPTY(BasePTYProcess):
    """macOS / Linux implementation backed by ptyprocess."""

    def __init__(self, cmd: str, cwd: str | None, env: dict, dims: tuple[int, int]):
        from ptyprocess import PtyProcessUnicode
        shell = os.environ.get("SHELL", "/bin/bash")
        cols, rows = dims
        self._proc = PtyProcessUnicode.spawn(
            [shell, "-c", cmd],
            cwd=cwd,
            env=env,
            dimensions=(rows, cols),
        )

    @property
    def pid(self) -> int:
        return self._proc.pid

    def write(self, data: str) -> None:
        self._proc.write(data)

    def read(self, n: int) -> bytes:
        try:
            chunk = self._proc.read(n)
            if isinstance(chunk, str):
                return chunk.encode("utf-8", errors="replace")
            return chunk
        except EOFError:
            return b""

    def isalive(self) -> bool:
        return self._proc.isalive()

    @property
    def exit_code(self) -> int | None:
        self._proc.isalive()  # Reap the child so exitstatus/signalstatus is populated.
        if self._proc.signalstatus is not None:
            return -self._proc.signalstatus
        return self._proc.exitstatus

    def terminate(self) -> None:
        self._proc.terminate()

    def close(self) -> None:
        self._proc.close()


def _get_pty_process(cmd: str, cwd: str | None, env: dict, dims: tuple[int, int]) -> BasePTYProcess:
    """Factory: returns the correct PTY implementation for the current OS."""
    if sys.platform == "win32":
        return _WindowsPTY(cmd, cwd, env, dims)
    return _UnixPTY(cmd, cwd, env, dims)


def _shell_cmd(command: str) -> list[str]:
    """Returns the correct shell invocation for quick (non-PTY) commands."""
    if sys.platform == "win32":
        return ["cmd", "/c", command]
    return [os.environ.get("SHELL", "/bin/sh"), "-c", command]

# ---------------------------------------------------------------------------
# PTY reader thread (shared by both implementations)
# ---------------------------------------------------------------------------

def _read_pty(proc: BasePTYProcess, pid: int, key: str):
    """Reads PTY output through a pyte VT100 emulator. Works on all platforms."""
    try:
        import pyte
    except ImportError:
        _read_pty_raw(proc, pid, key)
        return

    COLS, ROWS = 120, 40
    screen = pyte.Screen(COLS, ROWS)
    stream_parser = pyte.ByteStream(screen)
    last_snapshot = ""

    try:
        while True:
            chunk = proc.read(4096)

            if not chunk:
                if not proc.isalive():
                    break
                time.sleep(0.05)
                continue

            if pid in _bg_processes:
                _bg_processes[pid][key] += chunk
            else:
                break

            stream_parser.feed(chunk)

            snapshot_lines = []
            for line_idx in range(ROWS):
                line = screen.buffer[line_idx]
                row_text = ""
                for col_idx in range(COLS):
                    char = line[col_idx]
                    row_text += char.data if char.data else " "
                snapshot_lines.append(row_text.rstrip())

            while snapshot_lines and not snapshot_lines[-1].strip():
                snapshot_lines.pop()

            snapshot = "\n".join(snapshot_lines)

            if snapshot != last_snapshot and snapshot.strip():
                last_snapshot = snapshot
                if _display:
                    _display.set_console_screen(snapshot)

    except Exception:
        pass


def _read_pty_raw(proc: BasePTYProcess, pid: int, key: str):
    """Fallback reader without pyte."""
    try:
        while True:
            chunk = proc.read(1024)
            if not chunk:
                if not proc.isalive():
                    break
                time.sleep(0.1)
                continue
            if pid in _bg_processes:
                _bg_processes[pid][key] += chunk
                if _display:
                    _display.update_console(chunk.decode("utf-8", errors="replace"))
            else:
                break
    except Exception:
        pass

# ---------------------------------------------------------------------------
# Security helpers
# ---------------------------------------------------------------------------

BLOCKLIST = [
    "format-volume", "diskpart", "del /s /q c:\\", "rd /s /q c:\\",
    "remove-item -recurse c:\\", "rmdir /s", "rm -rf /", ":(){ :|:& };:"
]

# The disk tool as a command of its own, or any "format" aimed at a drive.
# Words such as "npm run format" or "--format" are harmless.
_FORMAT_DISK = re.compile(
    r"""(?:^|[&|;(\n]|\b(?:cmd(?:\.exe)?(?:\s+/\w+)*\s+/[ck]|call|start(?:\s+/\w+)*))\s*["'@]*
        (?:[\w:%\\.]*\\)?format(?:\.com|\.exe)?(?=["'\s]|$)
      | \bformat(?:\.com|\.exe)?["']?\s+(?:/\S+\s+)*["']?(?:[a-z]:(?![\\/]\w)|\\\\[?.]\\)""",
    re.IGNORECASE | re.VERBOSE)


def is_blocked(command: str) -> bool:
    cmd_lower = command.lower()
    return any(b in cmd_lower for b in BLOCKLIST) or bool(_FORMAT_DISK.search(command))

def strip_control_sequences(text: str) -> str:
    """
    Elimina secuencias de control de cursor pero PRESERVA colores.
    Rust-accelerated when tuki_native is available.
    """
    if isinstance(text, bytes):
        text = text.decode("utf-8", errors="replace")
    if _NATIVE:
        return _native.strip_control_sequences(text)
    # ── Pure Python fallback ──
    import re
    text = re.sub(r'\x1b\[\d*;\d*[Hf]', '', text)
    text = re.sub(r'\x1b\[\d*[ABCD]', '', text)
    text = re.sub(r'\x1b\[\d*[JK]', '', text)
    text = re.sub(r'\x1b\[\?\d+[hl]', '', text)
    text = re.sub(r'\x1b\[[\d;]*[Mm]', '', text)
    text = re.sub(r'\x1b[=>]', '', text)
    text = re.sub(r'\x1b\]0;[^\x07]*\x07', '', text)
    text = re.sub(r'\x1b\]0;.*?\\', '', text)
    text = re.sub(r'[\x00-\x08\x0b\x0c\x0e-\x1a\x1c-\x1f]', '', text)
    # Windows terminals may surround one line break with extra carriage returns.
    text = re.sub(r'\r*\n\r*', '\n', text)
    text = re.sub(r'\r', '\n', text)
    return text


def strip_ansi(text: str) -> str:
    """Elimina TODOS los códigos ANSI incluyendo colores. Rust-accelerated when available."""
    if isinstance(text, bytes):
        text = text.decode("utf-8", errors="replace")
    if _NATIVE:
        return _native.strip_ansi(text)
    import re
    ansi_escape = re.compile(r'\x1B(?:[@-Z\\-_]|\[[0-?]*[ -/]*[@-~])')
    return ansi_escape.sub('', text)

def truncate_output(text: str, max_lines: int = 500) -> str:
    if not text:
        return ""
    if isinstance(text, bytes):
        text = text.decode("utf-8", errors="replace")
    if _NATIVE:
        return _native.truncate_output(text, max_lines)
    # ── Pure Python fallback ──
    text = strip_control_sequences(text)
    lines = text.splitlines()
    if len(lines) <= max_lines:
        return text
    return f"... [Truncated first {len(lines) - max_lines} lines] ...\n" + "\n".join(lines[-max_lines:])

# ---------------------------------------------------------------------------
# Tools
# ---------------------------------------------------------------------------

MAX_FOREGROUND_SECONDS = 120


def foreground_seconds(value) -> int:
    """Seconds run_shell may wait before moving a command to the background."""
    try:
        return max(1, min(int(value), MAX_FOREGROUND_SECONDS))
    except (TypeError, ValueError, OverflowError):
        return 30


@tool("run_shell", "Executes a command. Use background=True for long-running servers (expo, npm start). Commands exceeding timeout_seconds (max 120) continue in the background.", RiskLevel.HIGH)
def run_shell(command: str, cwd: str = None, timeout_seconds: Union[int, str] = 30, background: bool = False) -> ToolResult:
    timeout_seconds = foreground_seconds(timeout_seconds)

    if isinstance(background, str):
        background = background.lower() == "true"

    if is_blocked(command):
        return ToolResult(success=False, output="", error="The command contains security-blocked patterns.")

    env = os.environ.copy()
    env["FORCE_COLOR"] = "1"
    env["TERM"] = "xterm-256color"
    env["COLORTERM"] = "truecolor"
    env["CI"] = "false"
    env["PYTHONUNBUFFERED"] = "1"

    # ── Universal Execution Mode (PTY) ───────────────────────────────────────
    try:
        proc = _get_pty_process(command, cwd, env, dims=(120, 40))
        pid = proc.pid
        start_time = time.time()

        _bg_processes[pid] = {
            "process": proc,
            "command": command,
            "start_time": start_time,
            "cwd": cwd or os.getcwd(),
            "stdout": b"",
            "stderr": b"",
            "is_pty": True,
        }

        reader = threading.Thread(target=_read_pty, args=(proc, pid, "stdout"), daemon=True)
        _bg_processes[pid]["reader"] = reader
        reader.start()

        if background:
            return ToolResult(
                success=True,
                output=f"Command started directly in background (PID {pid}). Capturing live output. Use get_process_output to monitor.",
                metadata={"pid": pid, "background": True, "pty": True},
            )
        else:
            # Wait up to timeout_seconds
            while proc.isalive():
                if time.time() - start_time > timeout_seconds:
                    return ToolResult(
                        success=True,
                        output=f"Command exceeded {timeout_seconds}s timeout.\nIt has been automatically moved to the background (PID {pid}).\nOutput so far:\n{truncate_output(_bg_processes[pid]['stdout'])}\n\nUse 'get_process_output' to continue monitoring its progress.",
                        metadata={"pid": pid, "background": True, "pty": True, "timed_out_moved_to_bg": True},
                    )
                time.sleep(0.1)
            
            # Command finished within timeout
            reader.join(timeout=2)
            exit_code = proc.exit_code
            exec_time = int((time.time() - start_time) * 1000)
            output = truncate_output(_bg_processes[pid]["stdout"]).strip()
            del _bg_processes[pid]
            proc.close()

            return ToolResult(
                success=exit_code == 0,
                output=output,
                error=None if exit_code == 0 else f"Command exited with code {exit_code}.",
                metadata={"command": command, "cwd": cwd, "execution_time_ms": exec_time, "exit_code": exit_code},
            )

    except Exception as e:
        return ToolResult(success=False, output="", error=f"Error starting process: {str(e)}")


@tool("get_process_output", "Reads status and output of a background process. Waits up to wait_seconds (max 25) for it to finish.", RiskLevel.MEDIUM)
def get_process_output(pid: Union[int, str], wait_seconds: int = 10) -> ToolResult:
    try:
        pid = int(pid)
    except Exception:
        return ToolResult(success=False, output="", error="Invalid PID format.")

    if pid not in _bg_processes:
        return ToolResult(success=False, output="", error=f"No process found with PID {pid}.")

    info = _bg_processes[pid]
    # Waiting here keeps the agent from spending all its turns on instant polls.
    try:
        wait_seconds = max(0, min(int(wait_seconds), 25))
    except (TypeError, ValueError, OverflowError):
        wait_seconds = 10
    deadline = time.monotonic() + wait_seconds
    while info.get("is_pty") and info["process"].isalive() and time.monotonic() < deadline:
        time.sleep(0.1)
    output = truncate_output(info["stdout"], max_lines=500)

    status = "Running"
    exit_code = None
    if info.get("is_pty"):
        if not info["process"].isalive():
            status = "Finished"
            reader = info.get("reader")
            if reader:
                reader.join(timeout=2)
            exit_code = info["process"].exit_code
            output = truncate_output(info["stdout"], max_lines=500)
    else:
        exit_code = info["process"].poll()
        if exit_code is not None:
            status = "Finished"

    return ToolResult(
        success=status == "Running" or exit_code == 0,
        output=f"[Status: {status}]\n{output}",
        error=f"Command exited with code {exit_code}." if status == "Finished" and exit_code != 0 else None,
        metadata={"pid": pid, "status": status, "command": info["command"], "exit_code": exit_code},
    )


@tool("list_processes", "Lists all active background processes.", RiskLevel.MEDIUM)
def list_processes() -> ToolResult:
    if not _bg_processes:
        return ToolResult(success=True, output="No active processes.")
    lines = ["Active Processes:"]
    for pid, info in _bg_processes.items():
        elapsed = int(time.time() - info["start_time"])
        lines.append(f"  PID {pid}: {info['command']} ({elapsed}s)")
    return ToolResult(success=True, output="\n".join(lines))


@tool("stop_process", "Stops a background process.", RiskLevel.HIGH)
def stop_process(pid: Union[int, str]) -> ToolResult:
    try:
        pid = int(pid)
    except Exception:
        return ToolResult(success=False, output="", error="Invalid PID.")

    if pid not in _bg_processes:
        return ToolResult(success=False, output="", error=f"PID {pid} not found.")

    try:
        info = _bg_processes[pid]
        proc = info["process"]
        if info.get("is_pty"):
            proc.terminate()
            proc.close()
        else:
            proc.terminate()
        del _bg_processes[pid]
        return ToolResult(success=True, output=f"Process {pid} stopped.")
    except Exception as e:
        return ToolResult(success=False, output="", error=f"Error: {str(e)}")


@tool("send_process_input", "Sends text input to a running background process (e.g. to answer interactive prompts).", RiskLevel.MEDIUM)
def send_process_input(pid: Union[int, str], text: str) -> ToolResult:
    try:
        pid = int(pid)
    except Exception:
        return ToolResult(success=False, output="", error="Invalid PID.")

    if pid not in _bg_processes:
        return ToolResult(success=False, output="", error=f"PID {pid} not found.")

    try:
        info = _bg_processes[pid]
        proc = info["process"]
        if not info.get("is_pty"):
            return ToolResult(success=False, output="", error="Process is not a PTY — cannot send input.")
        if not text.endswith("\n"):
            text += "\r\n"
        proc.write(text)
        return ToolResult(success=True, output=f"Input sent to PID {pid}.")
    except Exception as e:
        return ToolResult(success=False, output="", error=f"Error sending input: {str(e)}")


registry.register(run_shell)
registry.register(get_process_output)
registry.register(list_processes)
registry.register(stop_process)
registry.register(send_process_input)
