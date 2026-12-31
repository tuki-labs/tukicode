"""Safe access to the user's files: decoding, change detection and writing."""
import ast
import codecs
import hashlib
import json
import os
import pathlib
import platform
import shutil
import stat
import sys
import tempfile
import threading
import time
import tomllib
import warnings
from dataclasses import dataclass, field

IGNORED_DIRS = frozenset({
    "node_modules", ".git", "__pycache__", "venv", ".venv", "dist", "build", "target", ".expo", ".next",
    "out", "android", "ios", "Pods", ".pytest_cache", "tukicode.egg-info", ".tox", ".mypy_cache",
})


class WorkspaceError(Exception):
    """A problem to report to the model. Nothing was written."""


class FileInUse(WorkspaceError):
    """Another program has the file open. The same action may work later."""


def resolve(path: str) -> pathlib.Path:
    if not isinstance(path, str) or not path.strip():
        raise WorkspaceError("The path is empty.")
    return pathlib.Path(path).expanduser().resolve()


def is_link(path) -> bool:
    """True for symbolic links and Windows junctions."""
    try:
        info = os.lstat(path)
    except OSError:
        return False
    return stat.S_ISLNK(info.st_mode) or getattr(info, "st_reparse_tag", 0) == 0xA0000003  # Mount point


# ── Text ────────────────────────────────────────────────────────────────────

def decode(data: bytes) -> tuple[str, str]:
    """Return (text, encoding). The encoding can write the text back unchanged."""
    if data.startswith(codecs.BOM_UTF8):
        try:
            return data.decode("utf-8-sig"), "utf-8-sig"
        except UnicodeDecodeError:
            raise WorkspaceError("The file is not valid UTF-8 text.") from None
    for bom, name in ((codecs.BOM_UTF16_LE, "utf-16-le"), (codecs.BOM_UTF16_BE, "utf-16-be")):
        if data.startswith(bom):
            try:
                return data[2:].decode(name), name
            except UnicodeDecodeError:
                raise WorkspaceError("The file is not valid UTF-16 text.") from None
    if b"\0" in data[:8192]:
        raise WorkspaceError("The file is binary, not text.")
    for name in ("utf-8", "cp1252", "latin-1"):
        try:
            return data.decode(name), name
        except UnicodeDecodeError:
            continue


def encode(text: str, encoding: str) -> bytes:
    text = text.removeprefix("\ufeff")
    try:
        if encoding.startswith("utf-16"):
            return (codecs.BOM_UTF16_LE if encoding.endswith("le") else codecs.BOM_UTF16_BE) + text.encode(encoding)
        return text.encode(encoding)
    except UnicodeEncodeError as error:
        raise WorkspaceError(f"The file uses {encoding}, which cannot store {error.object[error.start]!r}. "
                             "Nothing was written.") from None


def with_newlines(text: str, newline: str) -> str:
    return text.replace("\r\n", "\n").replace("\n", newline)


def main_newline(text: str) -> str:
    """The line ending that most lines of a file use."""
    windows = text.count("\r\n")
    return "\r\n" if windows > text.count("\n") - windows else "\n"


# ── What the model has seen ─────────────────────────────────────────────────

def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


@dataclass
class _Seen:
    digest: str
    total: int = 0
    lines: set = field(default_factory=set)
    complete: bool = False


class FileLedger:
    """Remembers which version of each file the model has read.

    It prevents replacing changes that the user made in the meantime, and
    replacing a whole file of which the model only knows a part.
    """

    def __init__(self):
        self._files: dict[str, _Seen] = {}
        self._lock = threading.Lock()

    def clear(self):
        with self._lock:
            self._files.clear()

    def delivered(self, metadata: dict):
        """Record the lines of a read_file result that really reached the model."""
        path, current = metadata.get("path"), metadata.get("digest")
        if not path or not current:
            return
        with self._lock:
            seen = self._files.get(path)
            if seen is None or seen.digest != current:
                seen = self._files[path] = _Seen(current, metadata["total_lines"])
            end = min(metadata.get("delivered_to", metadata["showing_to"]), metadata["showing_to"])
            seen.lines.update(range(metadata["showing_from"], end))
            seen.complete = seen.complete or len(seen.lines) >= seen.total

    def written(self, path: pathlib.Path, data: bytes, complete: bool):
        with self._lock:
            old = self._files.get(str(path))
            self._files[str(path)] = _Seen(digest(data), complete=complete or bool(old and old.complete))

    def forget(self, path: pathlib.Path):
        with self._lock:
            self._files.pop(str(path), None)

    def check(self, path: pathlib.Path, data: bytes, whole_file: bool):
        """Raise WorkspaceError if this version must not be replaced."""
        with self._lock:
            seen = self._files.get(str(path))
        if seen and seen.digest != digest(data):
            raise WorkspaceError(f"'{path}' changed since you last read it. Nothing was written. "
                                 "Call read_file again and repeat your change on the current content.")
        if whole_file and data.strip() and not (seen and seen.complete):
            known = "only read part of" if seen else "not read"
            raise WorkspaceError(f"'{path}' already exists and you have {known} it. Nothing was written. "
                                 "Use patch_file for a small change, or read the whole file with read_file first.")


ledger = FileLedger()


# ── Writing ─────────────────────────────────────────────────────────────────

def write_new(path: pathlib.Path, data: bytes):
    """Create a file, failing if another program created it meanwhile."""
    try:
        with open(path, "xb") as output:
            output.write(data)
    except FileExistsError:
        raise WorkspaceError(f"'{path}' was created by another program. Nothing was written. Read it first.") from None
    except OSError:
        path.unlink(missing_ok=True)
        raise


def replace_file(path: pathlib.Path, expected: bytes, data: bytes):
    """Replace a file so that an interruption leaves either the old or the new version."""
    if not os.access(path, os.W_OK):
        raise WorkspaceError(f"'{path}' is read-only. Nothing was written.")
    info = path.stat()
    if info.st_nlink > 1:
        _check_unchanged(path, expected)
        path.write_bytes(data)  # Replacing it would separate it from its other names.
        return
    handle, temporary = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name[:40]}.", suffix=".tmp")
    try:
        with os.fdopen(handle, "wb") as output:
            output.write(data)
            output.flush()
            os.fsync(output.fileno())
        shutil.copymode(path, temporary)
        _check_unchanged(path, expected)
        for attempt in range(4):
            try:
                os.replace(temporary, path)
                return
            except PermissionError:
                # On Windows, antivirus programs and editors hold files open for a moment.
                if sys.platform != "win32" or attempt == 3:
                    raise FileInUse(f"'{path}' is in use by another program. Nothing was written. "
                                    "Close it and try again.") from None
                time.sleep(0.1 * 2 ** attempt)
    finally:
        pathlib.Path(temporary).unlink(missing_ok=True)


def _check_unchanged(path: pathlib.Path, expected: bytes):
    if path.read_bytes() != expected:
        raise WorkspaceError(f"'{path}' changed while this edit was prepared. Nothing was written. Read it again.")


# ── Syntax ──────────────────────────────────────────────────────────────────

def syntax_problem(path: pathlib.Path, text: str) -> str:
    """Describe a syntax error in a Python, JSON or TOML file, without running it."""
    name, kind = path.name.lower(), path.suffix.lower()
    if len(text) > 1_000_000 or kind not in (".py", ".json", ".toml"):
        return ""
    if kind == ".json" and (name.startswith(("tsconfig", "jsconfig")) or ".vscode" in path.parts):
        return ""  # These files may contain comments.
    text = text.removeprefix("\ufeff")
    try:
        if kind == ".py":
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                ast.parse(text)
        elif kind == ".json":
            json.loads(text)
        else:
            tomllib.loads(text)
    except SyntaxError as error:
        return f"line {error.lineno}: {error.msg} (checked with Python {platform.python_version()})"
    except json.JSONDecodeError as error:
        return f"line {error.lineno}: {error.msg}"
    except ValueError as error:
        return str(error)
    except (RecursionError, MemoryError):
        pass
    return ""


def syntax_warning(path: pathlib.Path, before: str | None, after: str) -> str:
    """Warn about an error that this edit introduced; older errors are not its fault."""
    problem = syntax_problem(path, after)
    if not problem or (before is not None and syntax_problem(path, before)):
        return ""
    return f"\nWARNING: The file was written, but it now has a syntax error at {problem}. Fix it."


# ── Folders ─────────────────────────────────────────────────────────────────

def walk_files(root: pathlib.Path, ignore=(), max_depth: int | None = None):
    """Yield files below root in a stable order, without entering ignored folders or links."""
    skipped = IGNORED_DIRS | set(ignore or ())
    try:
        entries = sorted(os.scandir(root), key=lambda entry: entry.name)
    except OSError:
        return
    folders = []
    for entry in entries:
        if entry.name in skipped or is_link(entry.path):
            continue
        if entry.is_dir(follow_symlinks=False):
            folders.append(entry.path)
        else:
            yield pathlib.Path(entry.path)
    if max_depth is None or max_depth > 1:
        for folder in folders:
            yield from walk_files(folder, ignore, None if max_depth is None else max_depth - 1)


def project_tree(root: pathlib.Path, max_depth: int = 4, ignore=(), max_lines: int = 400) -> str:
    skipped = IGNORED_DIRS | set(ignore or ())
    lines = [root.name + "/"]

    def add(folder, prefix, depth):
        try:
            entries = [e for e in os.scandir(folder) if e.name not in skipped]
            entries.sort(key=lambda e: (not e.is_dir(), e.name.lower()))
        except OSError as error:
            lines.append(f"{prefix}└── [Cannot read: {error.strerror}]")
            return
        shown = entries[:100]
        for index, entry in enumerate(shown):
            if len(lines) >= max_lines:
                return
            last = index == len(entries) - 1
            link = is_link(entry.path)
            lines.append(f"{prefix}{'└── ' if last else '├── '}{entry.name}{' (link)' if link else ''}")
            if depth < max_depth and not link and entry.is_dir():
                add(entry.path, prefix + ("    " if last else "│   "), depth + 1)
        if len(entries) > len(shown):
            lines.append(f"{prefix}└── ... {len(entries) - len(shown)} more items")

    add(root, "", 0)
    if len(lines) >= max_lines:
        lines.append("... (More items exist. Use a more specific path or a smaller max_depth.)")
    return "\n".join(lines)
