"""Undo the file changes of a request, with or without Git.

Only the file tools are recorded. What a shell command changes is unknown.
The record is kept in memory and ends with the program.
"""
import os
import pathlib
import threading
from dataclasses import dataclass, field

from .workspace import FileInUse, WorkspaceError, is_link, ledger, replace_file, write_new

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
    lost: list[str] = field(default_factory=list)  # Changes that could not be recorded.

    @property
    def size(self) -> int:
        return sum(len(c.before or b"") + len(c.after or b"") for c in self.files.values())

    def add(self, path: pathlib.Path, before: bytes | None, after: bytes | None, mode: int | None):
        change = self.files.get(path)
        if change is None:
            self.files[path] = _Change(before, after, mode)
            return
        if before != change.after:
            # The user or a command changed it in between. Undoing must return to that version.
            self.lost.append(f"{path}: it was also changed outside the file tools, so only what TukiCode "
                             "did after that can be undone.")
            change.before, change.mode = before, None
        change.after = after
        change.mode = change.mode or mode


@dataclass
class UndoReport:
    request: str
    restored: list[str]
    removed: list[str]
    skipped: list[str]  # Each with its reason.
    retry: bool = False  # Some files could not be written now; undoing again tries only those.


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
            self._open().add(path, before, after, mode)
            self._trim()

    def record_new_folders(self, folders: list[pathlib.Path]):
        with self._lock:
            self._open().new_folders += folders

    def record_loss(self, what: str):
        with self._lock:
            self._open().lost.append(what)

    def record_folder(self, contents: "FolderCopy"):
        with self._lock:
            request = self._open()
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
        failed = _Request(request.text, new_folders=request.new_folders, attempts=request.attempts + 1)

        def restore(changes):
            for path, change in changes:
                try:
                    self._restore(path, change)
                    (report.removed if change.before is None else report.restored).append(str(path))
                    ledger.forget(path)
                except (FileExistsError, NotADirectoryError):
                    report.skipped.append(f"{path}: something else is there now.")
                except (OSError, FileInUse) as error:
                    report.skipped.append(f"{path}: {error}")
                    failed.files[path] = change
                except WorkspaceError as error:
                    report.skipped.append(f"{path}: {error}")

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
            except (FileExistsError, NotADirectoryError):
                report.skipped.append(f"{folder}: something else is there now.")
            except OSError as error:
                report.skipped.append(f"{folder}: {error}")
                failed.folders.append(folder)
        restore([c for c in changes if c[1].before is not None])
        if (failed.files or failed.folders) and failed.attempts < MAX_ATTEMPTS:
            report.retry = True  # Its contents may exist nowhere else.
            with self._lock:
                self._requests.append(failed)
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
