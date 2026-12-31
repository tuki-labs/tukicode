import os
import sys

import pytest

from agent.context import ConversationContext
from tests.test_app_ui import text_of, ui, wait_until  # noqa: F401
from tools.file_tools import delete_directory, delete_file, patch_file, read_file, write_file
from tools.undo import history
from tools.workspace import ledger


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


@pytest.mark.parametrize("finish", ["edit", "delete"])
def test_edits_of_the_user_between_two_changes_are_kept(tmp_path, finish):
    file = tmp_path / "a"
    file.write_bytes(b"one two")
    history.begin("edit")
    patch_file(str(file), "one", "1")
    file.write_bytes(b"1 two mine")
    ledger.delivered(read_file(str(file)).metadata)
    assert (patch_file(str(file), "two", "2") if finish == "edit" else delete_file(str(file))).success
    report = history.undo()
    assert file.read_bytes() == b"1 two mine" and report.earlier and not report.skipped
    assert not history.undo().earlier and file.read_bytes() == b"one two"


def test_a_file_deleted_by_a_command_returns_to_its_first_version(tmp_path):
    file = tmp_path / "a"
    file.write_text("original")
    history.begin("edit")
    patch_file(str(file), "original", "v1")
    file.unlink()
    assert write_file(str(file), "v2").success
    assert not history.undo().skipped and file.read_text() == "original"


@pytest.mark.parametrize("deleted_is_folder", [True, False])
def test_a_locked_replacement_does_not_lose_what_it_replaced(tmp_path, monkeypatch, deleted_is_folder):
    item = tmp_path / "x"
    if deleted_is_folder:
        item.mkdir()
    original = item / "a" if deleted_is_folder else item
    original.write_text("precious")
    history.begin("replace")
    assert (delete_directory if deleted_is_folder else delete_file)(str(item)).success
    assert write_file(str(item if deleted_is_folder else item / "a"), "new").success

    def locked(self, *_, **__):
        raise PermissionError("in use")
    with monkeypatch.context() as patch:
        patch.setattr("pathlib.Path.unlink", locked)
        assert history.undo().retry
    report = history.undo()
    assert not report.skipped and not report.retry and original.read_text() == "precious"


def test_a_read_only_file_can_be_undone_later(tmp_path):
    file = tmp_path / "a"
    file.write_text("old")
    history.begin("edit")
    patch_file(str(file), "old", "new")
    file.chmod(0o444)
    if os.access(file, os.W_OK):
        pytest.skip("This user can write read-only files")
    assert history.undo().retry
    file.chmod(0o644)
    assert history.undo().restored and file.read_text() == "old"


def test_a_retry_keeps_folders_that_were_already_restored(tmp_path, monkeypatch):
    from tools import undo
    folder, file = tmp_path / "e", tmp_path / "k"
    folder.mkdir()
    file.write_text("old")
    history.begin("edit")
    patch_file(str(file), "old", "new")
    delete_directory(str(folder))
    write_file(str(folder / "x"), "x")
    with monkeypatch.context() as patch:
        patch.setattr(undo, "replace_file", lambda *_: (_ for _ in ()).throw(undo.NotNow("in use")))
        assert history.undo().retry
    assert not history.undo().skipped and folder.is_dir() and file.read_text() == "old"


def test_a_folder_deleted_in_two_attempts_is_reported_correctly(tmp_path, monkeypatch):
    import shutil
    folder = tmp_path / "x"
    folder.mkdir()
    (folder / "a").write_text("a")
    (folder / "b").write_text("b")

    def partly(path, **_):
        (folder / "a").unlink()
        raise PermissionError("b is in use")
    history.begin("delete")
    with monkeypatch.context() as patch:
        patch.setattr(shutil, "rmtree", partly)
        assert not delete_directory(str(folder)).success
    assert delete_directory(str(folder)).success
    report = history.undo()
    assert not report.skipped and not report.earlier
    assert (folder / "a").read_text() == "a" and (folder / "b").read_text() == "b"


def test_undo_can_be_repeated_when_a_file_was_in_use(tmp_path, monkeypatch):
    from tools import undo
    older, file = tmp_path / "older", tmp_path / "a"
    history.begin("older")
    write_file(str(older), "x")
    file.write_text("old")
    history.begin("edit")
    patch_file(str(file), "old", "new")

    def busy(*_):
        raise undo.NotNow("in use")
    with monkeypatch.context() as patch:
        patch.setattr(undo, "replace_file", busy)
        report = history.undo()
        assert report.retry and not report.restored
    assert history.undo().restored == [str(file)] and file.read_text() == "old" and older.exists()
    assert history.undo().request == "older"


def test_a_file_that_never_becomes_free_does_not_block_older_requests(tmp_path, monkeypatch):
    from tools import undo
    file = tmp_path / "a"
    file.write_text("old")
    history.begin("edit")
    patch_file(str(file), "old", "new")
    monkeypatch.setattr(undo, "replace_file", lambda *_: (_ for _ in ()).throw(undo.NotNow("in use")))
    assert [history.undo().retry for _ in range(undo.MAX_ATTEMPTS)][-1] is False and history.undo() is None


def test_a_folder_replaced_by_a_file_and_the_reverse(tmp_path):
    folder, file = tmp_path / "folder", tmp_path / "file"
    folder.mkdir()
    (folder / "x").write_text("precious")
    file.write_text("original")
    history.begin("swap")
    assert delete_directory(str(folder)).success and write_file(str(folder), "now a file").success
    assert delete_file(str(file)).success and write_file(str(file / "sub" / "x"), "now a folder").success
    assert not history.undo().skipped
    assert (folder / "x").read_text() == "precious" and file.read_text() == "original"


def test_a_file_in_a_linked_folder_returns_to_its_first_version(tmp_path):
    real, link = tmp_path / "real", tmp_path / "link"
    real.mkdir()
    (real / "a").write_text("original")
    if sys.platform == "win32":
        import _winapi
        _winapi.CreateJunction(str(real), str(link))
    else:
        link.symlink_to(real)
    history.begin("edit")
    assert patch_file(str(link / "a"), "original", "new").success and delete_file(str(link / "a")).success
    assert not history.undo().skipped and (real / "a").read_text() == "original"


def test_permissions_return_when_a_file_was_deleted_and_written_again(tmp_path):
    file = tmp_path / "run.sh"
    file.write_text("a")
    file.chmod(0o555)
    before = os.stat(file).st_mode
    history.begin("replace")
    if sys.platform == "win32":
        file.chmod(0o666)  # Windows does not delete read-only files.
        before = os.stat(file).st_mode
    assert delete_file(str(file)).success and write_file(str(file), "b").success
    assert not history.undo().skipped and file.read_text() == "a" and os.stat(file).st_mode == before


@pytest.mark.skipif(sys.platform != "win32", reason="Names differ by their case elsewhere")
def test_a_restored_name_keeps_its_case(tmp_path):
    (tmp_path / "README.md").write_text("x")
    history.begin("delete")
    assert delete_file(str(tmp_path / "readme.md")).success and history.undo().restored
    assert os.listdir(tmp_path) == ["README.md"]
