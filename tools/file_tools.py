import difflib
import os
import pathlib
import re
import shutil
import stat
import sys

from .base import RiskLevel, ToolResult, tool
from .registry import registry
from .undo import MAX_BYTES, FolderCopy, history
from .workspace import (WorkspaceError, decode, digest, encode, is_link, ledger, main_newline, project_tree,
                        replace_file, resolve, syntax_warning, with_newlines, write_new)


def _failed(action: str, error: Exception) -> ToolResult:
    if isinstance(error, WorkspaceError):
        return ToolResult(False, "", str(error))
    return ToolResult(False, "", f"Error {action}: {error}")


def _existing_file(path: str) -> pathlib.Path:
    p = resolve(path)
    if p.is_dir():
        raise WorkspaceError(f"'{path}' is a directory. Use list_dir to see its contents.")
    if not p.is_file():
        raise WorkspaceError(f"The file '{path}' does not exist or is not a regular file.")
    return p


@tool("read_file", "Reads a text file with line numbers ('  12 | text'; the numbers are not part of the file). "
                   "start_line is the number of lines to skip. Reads up to max_lines lines per call.", RiskLevel.MEDIUM)
def read_file(path: str, max_lines: int = 1000, start_line: int = 0) -> ToolResult:
    try:
        p = _existing_file(path)
        data = p.read_bytes()
        text, encoding = decode(data)
    except (WorkspaceError, OSError) as e:
        return _failed("reading file", e)
    lines = text.replace("\r\n", "\n").split("\n")
    if lines[-1] == "":
        lines.pop()  # The file ends with a line break.
    total = len(lines)
    start = max(start_line, 0)
    end = min(start + max_lines, total) if max_lines > 0 else total
    if start and start >= total:
        return ToolResult(False, "", f"start_line={start} is past the end: the file has {total} lines.")
    output = "\n".join(f"{number:>4} | {line}" for number, line in enumerate(lines[start:end], start + 1))
    if end < total:
        output += f"\n\n... ({total - end} more lines. Use start_line={end} to continue.)"
    if encoding not in ("utf-8", "utf-8-sig"):
        output += f"\n\n(The file uses the {encoding} encoding. It is kept when you edit it.)"
    return ToolResult(True, output or "(The file is empty.)", metadata={
        "path": str(p), "digest": digest(data), "size_bytes": len(data), "total_lines": total,
        "showing_from": start, "showing_to": end, "extension": p.suffix})


# ── Edits ───────────────────────────────────────────────────────────────────

class Edit:
    """A change that was fully worked out but not written yet."""

    def __init__(self, path: pathlib.Path, before: bytes | None, text_before: str | None, text: str, encoding: str):
        self.path, self.before = path, before
        self.text_before, self.text = text_before, text
        self.data = encode(text, encoding)
        self.diff = make_diff(text_before or "", text, path.name)

    @property
    def changed(self) -> bool:
        return self.before != self.data

    def apply(self, complete: bool) -> ToolResult:
        if self.before is None:
            write_new(self.path, self.data)
        elif self.changed:
            replace_file(self.path, self.before, self.data)
        ledger.written(self.path, self.data, complete)
        if self.changed:
            history.record(self.path, self.before, self.data)
        return ToolResult(True, "", metadata={"diff": self.diff, "changed": self.changed, "path": str(self.path)})


def make_diff(before: str, after: str, name: str) -> str:
    """A unified diff that stays fast and readable for very large changes."""
    old, new = before.splitlines(), after.splitlines()
    start = 0
    while start < min(len(old), len(new)) and old[start] == new[start]:
        start += 1
    end = 0
    while end < min(len(old), len(new)) - start and old[-1 - end] == new[-1 - end]:
        end += 1
    changed_old, changed_new = len(old) - start - end, len(new) - start - end
    if max(changed_old, changed_new) > 3000:
        return f"@@ {name}: {changed_old} lines replaced by {changed_new} lines, starting at line {start + 1} @@"
    # Comparing only the part that differs keeps the usual small edit instant.
    first = max(start - 3, 0)
    lines = difflib.unified_diff(old[first:len(old) - max(end - 3, 0)], new[first:len(new) - max(end - 3, 0)],
                                 f"a/{name}", f"b/{name}", lineterm="")
    def shift(match):
        return f"@@ -{int(match[1]) + first}{match[2]} +{int(match[3]) + first}{match[4]} @@"
    return "\n".join(re.sub(r"^@@ -(\d+)(\S*) \+(\d+)(\S*) @@$", shift, line) for line in lines)


def plan_write(path: str, content: str, create_dirs: bool = True) -> Edit:
    p = resolve(path)
    if p.is_dir():
        raise WorkspaceError(f"'{path}' is a directory.")
    if not p.exists():
        if not create_dirs and not p.parent.is_dir():
            raise WorkspaceError(f"The folder '{p.parent}' does not exist. Use create_dirs=true to create it.")
        if p.suffix.lower() in (".bat", ".cmd"):
            content = with_newlines(content, "\r\n")  # cmd.exe needs CRLF.
        return Edit(p, None, None, content, "utf-8")
    before = p.read_bytes()
    ledger.check(p, before, whole_file=True)
    text_before, encoding = decode(before)
    if "\n" in text_before:
        content = with_newlines(content, main_newline(text_before))
    return Edit(p, before, text_before, content, encoding)


def plan_patch(path: str, old_str: str, new_str: str, occurrence: int = 0) -> Edit:
    p = _existing_file(path)
    if not old_str or occurrence < -1:
        raise WorkspaceError("Invalid patch target or occurrence.")
    before = p.read_bytes()
    ledger.check(p, before, whole_file=False)
    text, encoding = decode(before)
    # The model sees and sends LF; match it against either line ending.
    pattern = r"\r?\n".join(re.escape(part) for part in with_newlines(old_str, "\n").split("\n"))
    matches = list(re.finditer(pattern, text))
    if not matches:
        raise WorkspaceError("The string 'old_str' was not found in the file. Nothing was written."
                             + _similar_text(text, old_str))
    if occurrence == 0 and len(matches) > 1:
        lines = ", ".join(str(text.count("\n", 0, m.start()) + 1) for m in matches[:10])
        raise WorkspaceError(f"Ambiguity: old_str matches {len(matches)} locations (lines {lines}). Include more "
                             "surrounding text, or set occurrence to 1 for the first match, 2 for the second, "
                             "or -1 for all.")
    if occurrence > len(matches):
        raise WorkspaceError(f"Requested occurrence {occurrence} but only {len(matches)} found.")
    selected = matches if occurrence == -1 else [matches[max(occurrence - 1, 0)]]
    pieces, position = [], 0
    for match in selected:
        # Follow the line endings of the replaced text; some files mix both.
        newline = main_newline(match.group() if "\n" in match.group() else text)
        pieces += [text[position:match.start()], with_newlines(new_str, newline)]
        position = match.end()
    return Edit(p, before, text, "".join(pieces) + text[position:], encoding)


def _similar_text(text: str, wanted: str) -> str:
    """Show the lines that match except for spaces, so the next attempt can copy them."""
    lines = text.splitlines()
    target = [line.strip() for line in wanted.strip("\r\n").splitlines()]
    if not any(target):
        return ""
    stripped = [line.strip() for line in lines]
    for index in range(len(lines) - len(target) + 1):
        if stripped[index:index + len(target)] == target:
            exact = "\n".join(lines[index:index + min(len(target), 30)])
            return f" The same text exists at line {index + 1} with different spaces or indentation. Copy it exactly:\n{exact}"
    return " Read the file again and copy the text exactly, without line numbers."


def preview_edit(tool_name: str, args: dict) -> Edit | None:
    """Work out an edit without writing, so the user can see it before approving."""
    planner = {"write_file": plan_write, "patch_file": plan_patch}.get(tool_name)
    return planner(**registry.coerce(tool_name, args)) if planner else None


@tool("write_file", "Creates a file, or replaces the whole content of a file you have read completely. "
                    "Creates missing folders if create_dirs=True.", RiskLevel.HIGH)
def write_file(path: str, content: str, create_dirs: bool = True) -> ToolResult:
    try:
        edit = plan_write(path, content, create_dirs)
        new_folders = [folder for folder in edit.path.parents if not folder.exists()] if create_dirs else []
        if new_folders:
            edit.path.parent.mkdir(parents=True, exist_ok=True)
        result = edit.apply(complete=True)
        if new_folders:
            history.record_new_folders(new_folders)
    except (WorkspaceError, OSError) as e:
        return _failed("writing file", e)
    result.output = f"File '{edit.path}' successfully written."
    if "\n" not in content and content.count("\\n") > 2:
        result.output += "\nWARNING: The content has literal \\n sequences and no real line breaks. Check that this is intended."
    result.output += syntax_warning(edit.path, edit.text_before, edit.text)
    return result


@tool("patch_file", "Replaces old_str with new_str in a file. old_str must match exactly one place, without line numbers. "
                    "For repeated text set occurrence: 1 = first match, 2 = second, -1 = all.", RiskLevel.HIGH)
def patch_file(path: str, old_str: str, new_str: str, occurrence: int = 0) -> ToolResult:
    try:
        edit = plan_patch(path, old_str, new_str, occurrence)
        result = edit.apply(complete=False)
    except (WorkspaceError, OSError) as e:
        return _failed("patching file", e)
    result.output = (f"File '{edit.path}' successfully modified." if edit.changed else
                     f"File '{edit.path}' was not changed: the new text is the same.")
    result.output += syntax_warning(edit.path, edit.text_before, edit.text)
    return result


# ── Deletion ────────────────────────────────────────────────────────────────

def _entry(path: str) -> pathlib.Path:
    """Absolute path without following a final link: deleting must act on the link itself."""
    if not isinstance(path, str) or not path.strip():
        raise WorkspaceError("The path is empty. Nothing was deleted.")
    p = pathlib.Path(os.path.abspath(os.path.expanduser(path)))
    # The same path that the other tools record, with the real upper and lower case.
    p = p.parent.resolve() / p.name if is_link(p) else p.resolve()
    if not os.path.lexists(p):
        raise WorkspaceError(f"'{path}' does not exist.")
    return p


def _remove_link(p: pathlib.Path):
    if sys.platform == "win32" and os.path.isdir(p):
        os.rmdir(p)  # Removes the junction or link, never its target.
    else:
        p.unlink()


@tool("delete_file", "Deletes a single file. For a link, only the link is deleted.", RiskLevel.HIGH)
def delete_file(path: str) -> ToolResult:
    try:
        p = _entry(path)
        if is_link(p):
            _remove_link(p)
            history.record_loss(f"{p}: it was a link, and links are not restored.")
        elif p.is_dir():
            raise WorkspaceError(f"'{path}' is a directory. Use delete_directory to delete folders.")
        elif (info := p.stat()).st_size > MAX_BYTES // 2:
            p.unlink()
            history.record_loss(f"{p}: it was too large to keep a copy.")
        else:
            data = p.read_bytes()
            p.unlink()
            history.record(p, data, None, info.st_mode)
    except (WorkspaceError, OSError) as e:
        return _failed("deleting file", e)
    ledger.forget(p)
    return ToolResult(True, f"File '{p}' deleted.", metadata={"changed": True})


@tool("delete_directory", "Deletes a folder and all its contents recursively. For a link, only the link is deleted.",
      RiskLevel.HIGH)
def delete_directory(path: str) -> ToolResult:
    try:
        p = _entry(path)
        if is_link(p):
            _remove_link(p)
            history.record_loss(f"{p}: it was a link, and links are not restored.")
            return ToolResult(True, f"Link '{p}' deleted. Its target was not touched.", metadata={"changed": True})
        if not p.is_dir():
            raise WorkspaceError(f"'{path}' is not a directory.")
        target = p.resolve()
        for protected, name in ((pathlib.Path.cwd(), "the current project"), (pathlib.Path.home(), "the home folder")):
            if protected.resolve().is_relative_to(target):
                raise WorkspaceError(f"'{p}' is or contains {name}. Nothing was deleted.")
    except (WorkspaceError, OSError) as e:
        return _failed("deleting directory", e)

    def allow_and_retry(function, item, _):
        # Git marks its files read-only, and Windows refuses to delete those.
        os.chmod(item, stat.S_IWRITE | stat.S_IREAD)
        function(item)

    copy = FolderCopy(p)
    handler = {"onexc" if sys.version_info >= (3, 12) else "onerror": allow_and_retry}
    try:
        shutil.rmtree(p, **handler)
    except OSError as e:
        return ToolResult(False, "", f"Error deleting directory: {e}. Part of its contents may already be deleted.",
                          {"changed": True})
    finally:
        if copy.problem:
            history.record_loss(f"{p}: {copy.problem}.")
        else:
            copy.keep_deleted()
            history.record_folder(copy)
    return ToolResult(True, f"Directory '{p}' and all its contents have been deleted.", metadata={"changed": True})


@tool("get_project_tree", "Returns the folder tree. Automatically ignores heavy folders like node_modules.", RiskLevel.MEDIUM)
def get_project_tree(path: str, max_depth: int = 4, ignore: list = None) -> ToolResult:
    try:
        p = resolve(path)
    except WorkspaceError as e:
        return _failed("reading directory", e)
    if not p.is_dir():
        return ToolResult(False, "", f"Directory '{path}' not found.")
    return ToolResult(True, project_tree(p, max_depth, ignore))


for _tool in (read_file, write_file, patch_file, delete_file, delete_directory, get_project_tree):
    registry.register(_tool)
