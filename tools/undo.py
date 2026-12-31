"""Undo the file changes of a request, with or without Git.

Only the file tools are recorded. What a shell command changes is unknown.
The record is kept in memory and ends with the program.
"""
import os
import pathlib
import threading
from dataclasses import dataclass, field

from .workspace import NotNow, WorkspaceError, is_link, ledger, replace_file, write_new

MAX_REQUESTS = 20
MAX_BYTES = 50_000_000
MAX_ATTEMPTS = 5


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
    new_folders: list[pathlib.Path] = field(default_factory=list)  # Created for a file.
    attempts: int = 0
    earlier: bool = False  # The same request made other changes before, in the entry below.
    lost: list[str] = field(default_factory=list)  # Changes that could not be recorded.

    @property
    def size(self) -> int:
        return sum(len(c.before or b"") + len(c.after or b"") for c in self.files.values())

    def add(self, path: pathlib.Path, before: bytes | None, after: bytes | None, mode: int | None):
        change = self.files.get(path)
        if change is None:
            self.files[path] = _Change(before, after, mode)
            return
        change.after = after
        change.mode = change.mode or mode


@dataclass
class UndoReport:
    request: str
    restored: list[str]
    removed: list[str]
    skipped: list[str]  # Each with its reason.
    retry: bool = False  # Some files could not be written now; undoing again tries the rest.
    earlier: bool = False  # Files were changed outside in between; undoing again goes back further.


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

    def _group_for(self, contents: dict[pathlib.Path, bytes | None]) -> _Request:
        """The entry for these contents, about to be changed.

        If the user or a command changed one of them since the last recorded change, a new entry
        starts here. Undoing it returns to that version, and undoing again goes back to the original.
        A file deleted in between needs no entry of its own: there is nothing of the user to keep.
        """
        request = self._open()
        outside = {path: data for path, data in contents.items()
                   if data is not None and path in request.files and request.files[path].after != data}
        if not outside:
            return request
        for path, data in outside.items():
            request.files[path].after = data
        self._current = _Request(request.text, earlier=True)
        return self._open()

    def record(self, path: pathlib.Path, before: bytes | None, after: bytes | None, mode: int | None = None):
        with self._lock:
            self._group_for({path: before}).add(path, before, after, mode)
            self._trim()

    def record_new_folders(self, folders: list[pathlib.Path]):
        with self._lock:
            self._open().new_folders += folders

    def record_loss(self, what: str):
        with self._lock:
            self._open().lost.append(what)

    def record_folder(self, contents: "FolderCopy"):
        with self._lock:
            request = self._group_for({path: data for path, (data, _) in contents.files.items()})
            request.folders += [f for f in contents.folders if f not in request.new_folders]
            for path, (data, mode) in contents.files.items():
                request.add(path, data, None, mode)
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
        unfinished, temporary = {}, False

        def restore(changes):
            nonlocal temporary
            for path, change in changes:
                try:
                    self._restore(path, change)
                    (report.removed if change.before is None else report.restored).append(str(path))
                    ledger.forget(path)
                except (OSError, WorkspaceError) as error:
                    blocked = isinstance(error, (FileExistsError, NotADirectoryError))
                    report.skipped.append(f"{path}: {'something else is there now.' if blocked else error}")
                    unfinished[path] = change
                    temporary |= isinstance(error, (OSError, NotNow)) and not blocked

        # What is new goes first, because it can be in the place of something that was deleted.
        changes = [(path, change) for path, change in request.files.items() if change.before != change.after]
        restore([c for c in changes if c[1].before is None])
        for folder in sorted(set(request.new_folders), key=lambda f: len(f.parts), reverse=True):
            try:
                folder.rmdir()
            except OSError:
                pass  # It has other contents, or it is already gone.
        for folder in request.folders:
            try:
                folder.mkdir(parents=True, exist_ok=True)
            except OSError as error:
                blocked = isinstance(error, (FileExistsError, NotADirectoryError))
                report.skipped.append(f"{folder}: {'something else is there now.' if blocked else error}")
                temporary |= not blocked
        restore([c for c in changes if c[1].before is not None])
        if temporary and request.attempts + 1 < MAX_ATTEMPTS:
            # Keep all that is missing: its contents may exist nowhere else, and one file can block another.
            request.files, request.lost, request.attempts = unfinished, [], request.attempts + 1
            report.retry = True
            with self._lock:
                self._requests.append(request)
        report.earlier = request.earlier and not report.retry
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
            if change.mode is not None:  # It was deleted and written again.
                os.chmod(path, change.mode)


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

    def keep_deleted(self):
        """Forget what still exists, after a deletion that was not complete."""
        self.folders = [folder for folder in self.folders if not os.path.lexists(folder)]
        self.files = {path: data for path, data in self.files.items() if not os.path.lexists(path)}


history = ChangeHistory()
