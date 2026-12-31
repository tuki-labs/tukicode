"""The Rust and Python searches must give the same answers."""
import os
import subprocess

import pytest

from tools import search_tools
from tools.search_tools import find_files, search_code

native = search_tools._native


def test_native_module_is_present_where_it_is_required():
    assert native or not os.environ.get("TUKI_REQUIRE_NATIVE")


@pytest.fixture
def project(tmp_path):
    files = {
        "a.py": "x = 1\n" * 3 + "target = 2\n" + "y = 3\r\n" * 5 + "Target again\nlast",
        "sub/b c+d.txt": "one\ntarget",
        "sub/latin.txt": "canción target 5 € it’s\n".encode("cp1252"),
        "sub/wide.txt": "target ñ\n".encode("utf-16"),
        "sub/mark.txt": "target\n".encode("utf-8-sig"),
        "sub/old.txt": b"target \x81\x80\n", "sub/broken.txt": b"\xef\xbb\xbftarget \xe9\n",
        "page.html": "<div>target</div>\n",
        "long.js": "á" * 900 + "target" + "b" * 900,
        "binary.bin": b"target\0", ".env": "target=secret", ".env.example": "target=",
        ".github/ci.yml": "run: target", "node_modules/m/i.js": "target", "server.KEY": "target",
        "many.txt": "nothing\n" * 10,
    }
    for name, content in files.items():
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content if isinstance(content, bytes) else content.encode())
    return tmp_path


def both(monkeypatch, function, *args, **options):
    fast = function(*args, **options)
    monkeypatch.setattr(search_tools, "_native", None)
    slow = function(*args, **options)
    monkeypatch.setattr(search_tools, "_native", native)
    return fast, slow


def blocks(result):
    """The order of folders may differ; the content of each file may not."""
    return sorted(line for line in result.output.splitlines() if line != "--")


@pytest.mark.skipif(not native, reason="The Rust module is not installed")
@pytest.mark.parametrize("query,options", [
    ("target", {}), ("target", {"case_sensitive": True}), ("target", {"context_lines": 0}),
    ("target", {"file_extensions": ["*.TXT", "py"]}), (r"^\w+ = \d$", {}), ("canción", {}), ("absent", {}),
    ("5 €", {}), ("it’s", {}), (r"\</div\>", {}), (r"\<div", {}),
    (r"target(?= again)", {}), ("last$", {"context_lines": 10}),
])
def test_both_searches_agree(project, monkeypatch, query, options):
    fast, slow = both(monkeypatch, search_code, query, str(project), **options)
    if query == "absent":
        assert fast.output.startswith(slow.output) and ".gitignore" in fast.output
    else:
        assert fast.success and blocks(fast) == blocks(slow) and "No matches" not in fast.output
        assert "secret" not in fast.output and "node_modules" not in fast.output


@pytest.mark.skipif(not native, reason="The Rust module is not installed")
@pytest.mark.parametrize("pattern", ["*.txt", "b c+d.*", "**/*.py", "sub/*", "{a,b}*", "[!a-l]*", ".env*", "none"])
def test_both_finders_agree(project, monkeypatch, pattern):
    fast, slow = both(monkeypatch, find_files, pattern, str(project))
    assert fast.success and blocks(fast) == blocks(slow)


def test_matches_over_the_limit_are_announced(tmp_path):
    for name in "abc":
        (tmp_path / f"{name}.txt").write_text("hit\n" * 20)
    output = search_code("hit", str(tmp_path), context_lines=0).output
    assert output.count(":hit") == 50 and "Only the first 50 matches" in output
    assert output == search_code("hit", str(tmp_path), context_lines=0).output


def test_a_named_file_is_searched_even_if_it_is_usually_skipped(project):
    assert "target=secret" in search_code("target", str(project / ".env")).output


@pytest.mark.skipif(not native, reason="The Rust module is not installed")
def test_ignored_files_are_skipped_in_a_repository(tmp_path):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / ".gitignore").write_text("generated.txt\n")
    (tmp_path / "generated.txt").write_text("target")
    assert ".gitignore were not searched" in search_code("target", str(tmp_path)).output
    assert "generated.txt" in find_files("*.txt", str(tmp_path)).output


def test_version_is_reported():
    from typer.testing import CliRunner
    from tuki import app
    from version import __version__
    output = CliRunner().invoke(app, ["--version"]).output
    assert __version__ in output and "native search:" in output
