import os
import sys

import pytest

from agent.context import ConversationContext
from tests.test_app_ui import text_of, ui, wait_until  # noqa: F401
from tools.file_tools import delete_directory, delete_file, patch_file, read_file, write_file
from tools.undo import history


def test_one_request_is_undone_together(tmp_path):
    a, b, new = tmp_path / "a.txt", tmp_path / "b.txt", tmp_path / "x" / "new.txt"
    a.write_bytes(b"one\r\ntwo\r\n")
    b.write_bytes(b"\xff\x00binary")
    history.begin("first")
    assert patch_file(str(a), "one", "1").success and patch_file(str(a), "two", "2").success
    assert write_file(str(new), "new").success and delete_file(str(b)).success
    history.begin("a question that changes nothing")
    report = history.undo()
    assert report.request == "first" and not report.skipped
    assert a.read_bytes() == b"one\r\ntwo\r\n" and b.read_bytes() == b"\xff\x00binary" and not new.exists()
    assert history.undo() is None


def test_requests_are_undone_from_the_latest(tmp_path):
    file = tmp_path / "a.txt"
    for text in ("one", "two", "three"):
        history.begin(text)
        read_file(str(file))
        assert write_file(str(file), text).success
    assert history.undo().request == "three" and file.read_text() == "two"
    assert history.undo().request == "two" and file.read_text() == "one"
    assert history.undo().removed == [str(file)] and not file.exists()


def test_later_changes_of_the_user_are_kept(tmp_path):
    changed, deleted, other = (tmp_path / name for name in "abc")
    for file in (changed, deleted, other):
        write_file(str(file), "agent")
    changed.write_text("mine")
    deleted.unlink()
    report = history.undo()
    assert changed.read_text() == "mine" and not other.exists()
    assert len(report.skipped) == 1 and "changed after" in report.skipped[0]


def test_deleted_folder_returns_with_its_contents(tmp_path):
    root = tmp_path / "root"
    (root / "empty").mkdir(parents=True)
    (root / "sub").mkdir()
    script = root / "sub" / "run.sh"
    script.write_bytes(b"echo\n")
    script.chmod(0o755)
    patch_file(str(script), "echo", "ls")
    assert delete_directory(str(root)).success and not root.exists()
    assert not history.undo().skipped
    assert script.read_bytes() == b"echo\n" and (root / "empty").is_dir()
    if sys.platform != "win32":
        assert os.stat(script).st_mode & 0o111


def test_what_cannot_be_restored_is_reported(tmp_path, monkeypatch):
    monkeypatch.setattr("tools.undo.MAX_BYTES", 10)
    root = tmp_path / "root"
    root.mkdir()
    (root / "large").write_bytes(b"x" * 20)
    assert delete_directory(str(root)).success
    report = history.undo()
    assert not report.restored and "too large" in report.skipped[0]


def test_file_created_and_deleted_in_one_request_leaves_nothing(tmp_path):
    file = tmp_path / "a"
    write_file(str(file), "x")
    delete_file(str(file))
    report = history.undo()
    assert not file.exists() and not report.restored and not report.skipped


def test_a_restored_file_must_be_read_again(tmp_path):
    file = tmp_path / "a"
    file.write_text("old")
    read_file(str(file))
    history.begin("edit")
    patch_file(str(file), "old", "new")
    history.undo()
    assert not write_file(str(file), "blind").success and file.read_text() == "old"


@pytest.mark.asyncio
async def test_undo_command_informs_the_user_and_the_model(ui, tmp_path):
    app, _ = ui
    app.controller.context = ConversationContext(1000)
    file = tmp_path / "[id].txt"
    history.begin("create the [red] page")
    write_file(str(file), "x")
    async with app.run_test(size=(160, 45)) as pilot:
        log = app.query_one("#chat-log")
        await app.handle_command("/undo")
        assert await wait_until(pilot, lambda: "create the [red] page" in text_of(log) and "[id].txt" in text_of(log))
        assert not file.exists() and "undid these file changes" in app.controller.context.messages[-1]["content"]
        await app.handle_command("/undo")
        assert await wait_until(pilot, lambda: "no file changes to undo" in text_of(log))
