"""Undo the file changes of a request, with or without Git.

Only the file tools are recorded. What a shell command changes is unknown.
The record is kept in memory and ends with the program.
"""
import os
import pathlib
import threading
from dataclasses import dataclass, field

from .workspace import WorkspaceError, is_link, ledger, replace_file, write_new

MAX_REQUESTS = 20
MAX_BYTES = 50_000_000


@dataclass
class _Change:
    before: bytes | None  # None: the file did not exist.
    after: bytes | None
    mode: int | None = None


@dataclass
class _Request:
    text: str
    files: dict[pathlib.Path, _Change] = field(default_factory=dict)
    folders: list[pathlib.Path] = field(default_factory=list)  # Deleted, parents first.
    lost: list[str] = field(default_factory=list)  # Changes that could not be recorded.

    @property
    def size(self) -> int:
        return sum(len(c.before or b"") + len(c.after or b"") for c in self.files.values())


@dataclass
class UndoReport:
    request: str
    restored: list[str]
    removed: list[str]
    skipped: list[str]  # Each with its reason.


class ChangeHistory:
    def __init__(self):
        self._requests: list[_Request] = []
        self._current = _Request("")
        self._lock = threading.Lock()

    def clear(self):
        with self._lock:
            self._requests, self._current = [], _Request("")

    def begin(self, text: str):
        """Start a new group: everything until the next one is undone together."""
        with self._lock:
            self._current = _Request(text)

    def _open(self) -> _Request:
        if not self._requests or self._requests[-1] is not self._current:
            self._requests.append(self._current)
        return self._current

    def _trim(self):
        while len(self._requests) > MAX_REQUESTS or (
                len(self._requests) > 1 and sum(r.size for r in self._requests) > MAX_BYTES):
            self._requests.pop(0)

    def record(self, path: pathlib.Path, before: bytes | None, after: bytes | None, mode: int | None = None):
        with self._lock:
            files = self._open().files
            if path in files:
                files[path].after = after
                files[path].mode = files[path].mode or mode
            else:
                files[path] = _Change(before, after, mode)
            self._trim()

    def record_loss(self, what: str):
        with self._lock:
            self._open().lost.append(what)

    def record_folder(self, contents: "FolderCopy"):
        with self._lock:
            request = self._open()
            request.folders += contents.folders
            for path, (data, mode) in contents.files.items():
                if path in request.files:
                    request.files[path].after = None
                    request.files[path].mode = request.files[path].mode or mode
                else:
                    request.files[path] = _Change(data, None, mode)
            self._trim()

    def undo(self) -> UndoReport | None:
        """Undo the latest request with changes. Files changed since then are left alone."""
        with self._lock:
            if not self._requests:
                return None
            request = self._requests.pop()
            if request is self._current:
                self._current = _Request("")
        report = UndoReport(request.text, [], [], list(request.lost))
        for folder in request.folders:
            try:
                folder.mkdir(parents=True, exist_ok=True)
            except OSError as error:
                report.skipped.append(f"{folder}: {error}")
        for path, change in request.files.items():
            if change.before == change.after:
                continue
            try:
                self._restore(path, change)
                (report.removed if change.before is None else report.restored).append(str(path))
                ledger.forget(path)
            except (OSError, WorkspaceError) as error:
                report.skipped.append(f"{path}: {error}")
        return report

    @staticmethod
    def _restore(path: pathlib.Path, change: _Change):
        if is_link(path) or (os.path.lexists(path) and not path.is_file()):
            raise WorkspaceError("something else is there now.")
        current = path.read_bytes() if path.exists() else None
        if current == change.before:
            return  # For example, a folder that could not be deleted completely.
        if current != change.after:
            raise WorkspaceError("it changed after TukiCode wrote it.")
        if change.before is None:
            path.unlink()
        elif current is None:
            path.parent.mkdir(parents=True, exist_ok=True)
            write_new(path, change.before)
            if change.mode is not None:
                os.chmod(path, change.mode)
        else:
            replace_file(path, current, change.before)


class FolderCopy:
    """The contents of a folder that is about to be deleted, unless they are too large to keep."""

    def __init__(self, root: pathlib.Path):
        self.folders: list[pathlib.Path] = []
        self.files: dict[pathlib.Path, tuple[bytes, int]] = {}
        self.problem = ""
        size = 0

        def fail(error):
            raise error
        try:
            for folder, names, files in os.walk(root, onerror=fail):
                here = pathlib.Path(folder)
                self.folders.append(here)
                if any(is_link(here / name) for name in names + files):
                    self.problem = "it contained links"
                    return
                for name in files:
                    info = (here / name).stat()
                    size += info.st_size
                    if size > MAX_BYTES // 2 or len(self.files) >= 5000:
                        self.problem = "it was too large to keep a copy"
                        return
                    self.files[here / name] = ((here / name).read_bytes(), info.st_mode)
        except OSError as error:
            self.problem = f"it could not be read completely ({error})"


history = ChangeHistory()
