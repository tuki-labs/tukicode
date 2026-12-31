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
        _bg_processes.pop(pid).terminate()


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
    ("a\nb", "a\nb"), ("10%\r20%", "20%"),
])
def test_terminal_line_breaks_are_not_multiplied(raw, clean):
    from tools.shell_tools import strip_control_sequences
    assert strip_control_sequences(raw) == clean


@pytest.mark.parametrize("raw,clean", [
    ("\x1b]0;title\x07text", "text"), ("\x1b]8;;http://x\x1b\\link\x1b]8;;\x1b\\", "link"),
    ("a\x1b[3Cb", "a   b"), ("\x1b[31mred\x1b[0m", "red"), ("\x1b(Bplain\x1b[?25l", "plain"), ("a\x1b[2;1Hb", "a\nb"),
])
def test_terminal_codes_are_removed(raw, clean):
    from tools.shell_tools import strip_control_sequences
    assert strip_control_sequences(raw) == clean


@pytest.mark.parametrize("command", [
    "rm -rf /", "sudo rm -fr /*", "rm -r -f ~", "cd x && rm -rf $HOME", "rmdir /s /q c:\\", "rd /q /s C:\\Windows",
    "del /s /q c:\\*", "Remove-Item c:\\ -Recurse -Force", "rm -rf ../../../../../../../../../../../../..", "rd /s /q d:\\", "rm -rf d:/x/..", "rm -rf ..", "rm -rf .",
    'bash -c "rm -rf /"', "sh -c 'cd x; rm -rf /'", 'cmd /c "rd /s /q c:\\"', "(rm -rf /)", "$(rm -rf /)", "{ rm -rf /; }",
    'powershell -NoProfile -Command "Remove-Item -Recurse -Force C:\\"', 'pwsh -c "& {Remove-Item C:\\ -Recurse}"',
    "powershell -Command \"Remove-Item -Recurse 'C:\\Program Files (x86)'\"", 'rm -rf "C:\\Program Files (x86)"', "rm -rf ${HOME}",
    "# don't keep it\nrm -rf /\n# can't fail", 'bash -c "bash -c \\"rm -rf /\\""', "sh -lc 'rm -rf /'", "`rm -rf /`",
    'powershell.exe -ExecutionPolicy Bypass -Command "rd -r C:\\Windows; ri -r C:\\"', 'cmd.exe /d /c "rd /s /q c:\\"',
    "rd/s/q C:\\Windows", 'ssh -p 22 host "rm -rf /"', 'powershell -Command "if(Test-Path C:\\){Remove-Item -Recurse C:\\}"', "echo $(date; rm -rf /)",
    "if exist src (rd /s /q src) else (rd /s /q c:\\)",
])
def test_deleting_the_system_is_blocked(command):
    from tools.shell_tools import is_blocked
    assert is_blocked(command)


@pytest.mark.parametrize("command", [
    "rmdir /s /q build", "rm -rf /tmp/build", "rm -rf node_modules dist", "rm -rf ./out/*", "rm -rf *", "rm notes.txt", "del /q a.txt",
    'git commit -m "rm -rf /"', 'bash -c "rm -rf build"', 'powershell -Command "Remove-Item -Recurse dist"',
    "find . -type d -name __pycache__ -exec rm -rf {} \\;", "rm -rf dist \\\n  build", 'wsl grep "rm -rf /" a.sh',
    'bash test.sh "rm -rf /"', 'git log --grep sh "rm -rf /"', "rm -rf ./(old)", r"rm -rf ../\(old\)",
    'Remove-Item -Recurse (Join-Path $HOME "cache")', "git rm -r --cached .",
    "git -C web rm -r --cached .", "rm -rf `find . -name __pycache__`", "rm -rf $(find . -name dist | grep -v keep)",
])
def test_deleting_project_folders_is_allowed(command):
    from tools.shell_tools import is_blocked
    assert not is_blocked(command)


@pytest.mark.parametrize("command,target", [
    ('powershell -NoProfile -Command "Remove-Item -Recurse -Force src"', "src"), ('bash -c "rm -rf src"', "src"),
    ("if exist src (rd /s /q src)", "src"),
    ('Remove-Item -Path (Join-Path $PWD "src") -Recurse -Force', "(Join-Path $PWD src)"),
    ("Remove-Item (Get-ChildItem build) -Recurse", "(Get-ChildItem build)"),
    ("# don't\nRemove-Item -Recurse src\n# that's all", "src"), ("echo it's & rd /s /q src & echo it's", "src"),
    ('git commit -m "fix 5\\" thing" && rm -rf src && echo "done"', "src"),
    ('powershell -Command "gci bin | %{Remove-Item $_ -Recurse}"', "$_"), ("rmdir/s/q src", "src"),
    ('powershell -Command "if(Test-Path src){Remove-Item src -Recurse -Force}"', "src"), ("rm -rf {src,out}", "{src,out}"),
    ("Get-ChildItem build | Remove-Item -Recurse", "(unknown)"), (r"rm -rf src/\(old\)", r"src/\(old\)"), ('powershell "& {ri -r src}"', "src"),
])
def test_deleting_a_folder_through_another_shell_is_noticed(command, target):
    from tools.shell_tools import recursive_delete_targets
    assert set(recursive_delete_targets(command)) == {target}


def test_large_output_keeps_its_end(tmp_path):
    result = run_shell(python_command("print(chr(10).join(map(str, range(20000)))); print('THE-END')"), cwd=str(tmp_path))
    assert result.output.endswith("19999\nTHE-END") and "Truncated" in result.output


def test_stop_ends_a_waiting_command(tmp_path):
    import threading
    from tools.shell_tools import request_stop
    threading.Timer(1, request_stop).start()
    started = time.monotonic()
    result = run_shell(python_command("import time; time.sleep(60)"), cwd=str(tmp_path), timeout_seconds=60)
    assert result.metadata["stopped"] and time.monotonic() - started < 15 and not _bg_processes


def test_input_presses_enter_exactly_once(tmp_path):
    from tools.shell_tools import send_process_input
    source = "a=input('first? '); b=input('second? '); print('got', [a, b])"
    pid = run_shell(python_command(source), cwd=str(tmp_path), background=True).metadata["pid"]
    for text, question in (("one\n", "first?"), ("two", "second?")):
        deadline = time.monotonic() + 15
        while question not in get_process_output(pid, 0).output and time.monotonic() < deadline:
            time.sleep(0.05)
        assert send_process_input(pid, text).success
    result = get_process_output(pid, 20)
    assert "got ['one', 'two']" in result.output and result.metadata["exit_code"] == 0
    assert not send_process_input(pid, "late").success


def test_missing_folder_and_unknown_process_are_explained(tmp_path):
    assert "does not exist" in run_shell("echo x", cwd=str(tmp_path / "none")).error
    assert "No process found" in get_process_output(999999999).error


@pytest.mark.skipif(sys.platform != "win32", reason="cmd.exe only")
def test_several_lines_are_refused_instead_of_partly_run():
    assert "first line" in run_shell("echo a\necho b").error
