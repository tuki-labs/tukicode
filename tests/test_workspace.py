"""Editing, deleting and searching must never lose the user's work."""
import os
import subprocess
import sys

import pytest

from tools import file_tools, workspace
from tools.file_tools import delete_directory, delete_file, patch_file, read_file, write_file
from tools.registry import ArgumentError, registry
from tools.search_tools import find_files, search_code
from tools.workspace import ledger


def read(path, **options):
    result = read_file(str(path), **options)
    ledger.delivered(result.metadata)
    return result


def test_change_made_by_the_user_is_not_overwritten(tmp_path):
    f = tmp_path / "a.txt"
    f.write_text("one")
    read(f)
    f.write_text("edited by the user")
    for result in (write_file(str(f), "mine"), patch_file(str(f), "edited", "x")):
        assert not result.success and "changed since" in result.error
    assert f.read_text() == "edited by the user"


def test_partly_read_file_cannot_be_replaced(tmp_path):
    f = tmp_path / "a.txt"
    f.write_text("1\n2\n3\n4\n")
    read(f, max_lines=2)
    assert "only read part" in write_file(str(f), "x").error
    read(f, start_line=2)
    assert write_file(str(f), "x").success


def test_interrupted_write_keeps_the_old_file(tmp_path, monkeypatch):
    f = tmp_path / "a.txt"
    f.write_text("old")
    read(f)
    def fail(*args):
        raise OSError("disk full")
    monkeypatch.setattr(workspace.os, "replace", fail)
    assert not write_file(str(f), "new").success
    assert f.read_text() == "old" and os.listdir(tmp_path) == ["a.txt"]


@pytest.mark.parametrize("encoding", ["utf-8-sig", "utf-16", "cp1252"])
def test_encoding_is_kept(tmp_path, encoding):
    f = tmp_path / "a.txt"
    f.write_bytes("canción uno\r\ndos\r\n".encode(encoding))
    assert patch_file(str(f), "uno", "tres").success
    assert f.read_bytes() == "canción tres\r\ndos\r\n".encode(encoding)


def test_hard_links_stay_connected(tmp_path):
    f, other = tmp_path / "a.txt", tmp_path / "b.txt"
    f.write_text("one")
    os.link(f, other)
    assert patch_file(str(f), "one", "two").success
    assert other.read_text() == "two"


def test_new_syntax_error_is_reported_but_old_one_is_not(tmp_path):
    f = tmp_path / "a.py"
    assert "syntax error at line 1" in write_file(str(f), "def x(:\n").output
    assert "WARNING" not in patch_file(str(f), "x", "y").output


def test_similar_text_is_shown_when_indentation_differs(tmp_path):
    f = tmp_path / "a.py"
    f.write_text("if a:\n        b = 1\n")
    error = patch_file(str(f), "if a:\n    b = 1", "x").error
    assert "line 1" in error and "        b = 1" in error


def make_folder_link(link, target):
    if sys.platform == "win32":
        subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)], check=True, capture_output=True)
    else:
        link.symlink_to(target, target_is_directory=True)


@pytest.mark.parametrize("delete", [delete_file, delete_directory])
def test_deleting_a_link_keeps_its_target(tmp_path, delete):
    target, link = tmp_path / "real", tmp_path / "link"
    target.mkdir()
    (target / "keep.txt").write_text("keep")
    make_folder_link(link, target)
    assert delete(str(link)).success
    assert not os.path.lexists(link) and (target / "keep.txt").read_text() == "keep"


def test_project_and_home_cannot_be_deleted(tmp_path, monkeypatch):
    project = tmp_path / "home" / "project"
    project.mkdir(parents=True)
    monkeypatch.chdir(project)
    monkeypatch.setattr(file_tools.pathlib.Path, "home", lambda: tmp_path / "home")
    for path in (".", "..", str(tmp_path), "", "  "):
        assert not delete_directory(path).success, path
    assert project.exists()


def test_read_only_contents_can_be_deleted(tmp_path):
    folder = tmp_path / "repo"
    folder.mkdir()
    (folder / "object").write_text("x")
    os.chmod(folder / "object", 0o444)
    assert delete_directory(str(folder)).success and not folder.exists()


def test_arguments_are_converted_or_explained():
    assert registry.coerce("read_file", {"path": "a", "max_lines": "20"})["max_lines"] == 20
    for args in ({}, {"path": "a", "max_lines": "many"}, {"path": "a", "unknown": 1}):
        with pytest.raises(ArgumentError):
            registry.coerce("read_file", args)


def test_find_files_understands_paths(tmp_path):
    for name in ("src/a/x.py", "src/y.py", "z.py", "node_modules/n.py"):
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text("")
    def found(pattern):
        output = find_files(pattern, str(tmp_path)).output.replace("\\", "/")
        return [name for name in ("x.py", "y.py", "z.py", "n.py") if name in output]
    assert found("*.py") == ["x.py", "y.py", "z.py"]
    assert found("src/**/*.py") == ["x.py", "y.py"]
    assert found("src/*.py") == ["y.py"]


def test_search_marks_matches_and_reports_nothing_found(tmp_path):
    (tmp_path / "a.txt").write_bytes("uno\ncanción\ntres\n".encode("cp1252"))
    (tmp_path / "b.bin").write_bytes(b"canci\0n")
    result = search_code("canci", str(tmp_path))
    assert result.success and "a.txt" in result.output and "2" in result.output and "b.bin" not in result.output
    assert search_code("absent", str(tmp_path)).success
