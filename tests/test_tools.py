import pytest
from pathlib import Path
from tools.file_tools import read_file, write_file, patch_file
from tools.search_tools import search_code, find_files

def test_read_file(tmp_path):
    f = tmp_path / "test.txt"
    f.write_text("Hola mundo", encoding="utf-8")
    
    res = read_file(path=str(f))
    assert res.success == True
    assert res.output.strip().endswith("Hola mundo")
    assert res.metadata["total_lines"] == 1
    
    res = read_file(path=str(tmp_path / "no_existe.txt"))
    assert res.success == False

def test_write_file(tmp_path):
    f = tmp_path / "sub" / "test.txt"
    res = write_file(path=str(f), content="Adios", create_dirs=True)
    assert res.success == True
    assert f.read_text(encoding="utf-8") == "Adios"

def test_patch_file(tmp_path):
    f = tmp_path / "test.txt"
    f.write_text("A B C\n1 2 3", encoding="utf-8")
    
    res = patch_file(path=str(f), old_str="B", new_str="X")
    assert res.success == True
    assert "X" in f.read_text(encoding="utf-8")
    
    # Múltiples ocurrencias
    f.write_text("A B B", encoding="utf-8")
    res = patch_file(path=str(f), old_str="B", new_str="X")
    assert res.success == False
    assert "Ambiguity" in res.error

def test_search_code(tmp_path):
    f = tmp_path / "test.py"
    f.write_text("def hola():\n    pass", encoding="utf-8")
    
    res = search_code(query="def hola", path=str(tmp_path), case_sensitive=True, context_lines=0)
    assert res.success == True
    assert "def hola" in res.output

def test_find_files(tmp_path):
    f1 = tmp_path / "a.py"
    f2 = tmp_path / "sub" / "b.py"
    f1.write_text("")
    f2.parent.mkdir()
    f2.write_text("")
    
    res = find_files(pattern="*.py", root=str(tmp_path), max_depth=5, ignore=[])
    assert res.success == True
    assert "a.py" in res.output
    assert "b.py" in res.output


def test_patch_ambiguity_never_reaches_native_writer(tmp_path, monkeypatch):
    import tools.file_tools as file_tools
    from unittest.mock import MagicMock
    native = MagicMock()
    monkeypatch.setattr(file_tools, "_NATIVE", True)
    monkeypatch.setattr(file_tools, "_native", native)
    f = tmp_path / "ambiguous.txt"
    f.write_text("A B B", encoding="utf-8")
    assert not patch_file(str(f), "B", "X").success
    native.apply_patch.assert_not_called()
    assert f.read_text(encoding="utf-8") == "A B B"


def test_patch_explicit_all_matches(tmp_path):
    f = tmp_path / "all.txt"
    f.write_text("A B B", encoding="utf-8")
    assert patch_file(str(f), "B", "X", occurrence=-1).success
    assert f.read_text(encoding="utf-8") == "A X X"


@pytest.mark.parametrize("eol", [b"\n", b"\r\n"])
def test_edits_preserve_line_endings(tmp_path, eol):
    f = tmp_path / "f.txt"
    f.write_bytes(eol.join([b"uno", b"dos", b"tres", b""]))
    assert patch_file(str(f), "uno\ndos", "canción\nnueva").success
    assert f.read_bytes() == eol.join(["canción".encode(), b"nueva", b"tres", b""])
    assert write_file(str(f), "a\nb\n").success
    assert f.read_bytes() == eol.join([b"a", b"b", b""])


def test_patch_selects_occurrence_and_rejects_missing_one(tmp_path):
    f = tmp_path / "f.txt"
    f.write_bytes(b"A B B B")
    assert patch_file(str(f), "B", "X", occurrence=1).success
    assert f.read_bytes() == b"A B X B"
    assert not patch_file(str(f), "B", "X", occurrence=5).success
    assert not patch_file(str(f), "missing", "X").success
    assert f.read_bytes() == b"A B X B"


@pytest.mark.parametrize("content,expected", [
    ("canción\\nfin", "canción\nfin"),
    ('print("a\\nb")', 'print("a\\nb")'),
    ('{"texto":"línea\\notra"}', '{"texto":"línea\\notra"}'),
    ("a\nb", "a\nb"),
])
def test_write_keeps_accents_and_code_escapes(tmp_path, content, expected):
    f = tmp_path / "new.txt"
    assert write_file(str(f), content).success
    assert f.read_bytes() == expected.encode("utf-8")


def test_patch_keeps_escape_inside_code(tmp_path):
    f = tmp_path / "f.py"
    f.write_bytes(b"x = 1\n")
    assert patch_file(str(f), "x = 1", 'print("a\\nb")').success
    assert f.read_bytes() == b'print("a\\nb")\n'
