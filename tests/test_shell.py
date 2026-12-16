import shlex
import subprocess
import sys
import time

import pytest
from tools.shell_tools import run_shell, get_process_output, _bg_processes


def python_command(source):
    args = [sys.executable, "-c", source]
    return subprocess.list2cmdline(args) if sys.platform == "win32" else shlex.join(args)


@pytest.mark.parametrize("exit_code", [0, 7])
def test_shell_reports_actual_exit_code(tmp_path, exit_code):
    result = run_shell(python_command(f"import sys; print('shell-regression'); sys.exit({exit_code})"),
                       cwd=str(tmp_path), timeout_seconds=5)
    assert result.metadata.get("background") is not True
    assert result.metadata["exit_code"] == exit_code
    assert result.success is (exit_code == 0)
    assert "shell-regression" in result.output


def test_background_failure_is_not_reported_as_success(tmp_path):
    result = run_shell(python_command("import time,sys; time.sleep(0.2); sys.exit(9)"),
                       cwd=str(tmp_path), background=True)
    assert result.success and result.metadata["background"]
    pid = result.metadata["pid"]
    try:
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            observation = get_process_output(pid)
            if observation.metadata["status"] == "Finished":
                break
            time.sleep(0.05)
        assert observation.metadata["status"] == "Finished"
        assert observation.metadata["exit_code"] == 9
        assert observation.success is False
    finally:
        info = _bg_processes.pop(pid)
        if info["process"].isalive():
            info["process"].terminate()
        info["process"].close()


@pytest.mark.parametrize("command", [
    "format c:", "FORMAT D: /q", "echo y|format e:", "cmd /c format c:", 'cmd.exe /q /c "format c:"',
    r"C:\Windows\System32\format.com c:", "format %SystemDrive%", "call format d:", "runas format c:",
    "powershell Format-Volume -DriveLetter D", "diskpart",
])
def test_disk_formatting_is_blocked(command):
    from tools.shell_tools import is_blocked
    assert is_blocked(command)


@pytest.mark.parametrize("command", [
    "npm run format", "npx prettier --format json", "git log --format=%h", "python format.py",
    "dotnet format", "ruff check . && npm run format -- src", "echo information",
])
def test_ordinary_format_commands_are_allowed(command):
    from tools.shell_tools import is_blocked
    assert not is_blocked(command)


@pytest.mark.parametrize("raw,clean", [
    ("a\r\r\n\rb", "a\nb"), ("a\r\n\r\nb", "a\n\nb"), ("a\r\r\n\r\r\r\n\rb", "a\n\nb"),
    ("a\nb", "a\nb"), ("10%\r20%", "10%\n20%"),
])
def test_terminal_line_breaks_are_not_multiplied(raw, clean):
    from tools.shell_tools import strip_control_sequences
    assert strip_control_sequences(raw) == clean
