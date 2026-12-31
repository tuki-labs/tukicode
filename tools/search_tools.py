import os
import pathlib
import re
import time
from datetime import datetime

from .base import RiskLevel, ToolResult, tool
from .registry import registry
from .workspace import IGNORED_DIRS, WorkspaceError, decode, is_link, resolve, walk_files

# ── tuki_native: parallel search that also honours .gitignore ───────────────
try:
    import tuki_native as _native
    # The source folder alone can be imported as an empty package.
    if not hasattr(_native, "search_code"):
        _native = None
except ImportError:
    _native = None

MAX_MATCHES = 50
MAX_LINES = 190        # Below the limit of the conversation, so notices are never cut.
MAX_LINE_LENGTH = 300
MAX_FILE_SIZE = 5_000_000
MAX_FOUND = 150
TIME_LIMIT = 20.0      # Seconds.
# Hidden files are searched, but credentials must not reach a model by accident.
SECRET_FILE = re.compile(r"\.env(?:\.(?!example$|sample$|template$).*)?|.*\.(?:pem|key|p12|pfx)|id_(?:rsa|dsa|ecdsa|ed25519)|"
                         r"\.netrc|\.npmrc|\.pypirc|\.git-credentials", re.IGNORECASE)


def _extensions(value) -> list:
    """Accept 'py', '.py', '*.py' and 'py, js' alike."""
    if isinstance(value, str):
        value = value.split(",")
    return [e for e in (str(item).strip().lstrip("*").lstrip(".").lower() for item in value or []) if e]


def _cut(line: str, position: int = 0) -> str:
    if len(line) <= MAX_LINE_LENGTH:
        return line
    start = max(min(position - MAX_LINE_LENGTH // 3, len(line) - MAX_LINE_LENGTH), 0)
    end = start + MAX_LINE_LENGTH
    return ("..." if start else "") + line[start:end] + ("..." if end < len(line) else "")


def _python_search(pattern: re.Pattern, root: pathlib.Path, extensions: list, context: int):
    """Return (path, [(line number, is match, text)]) for each file, and a list of notices."""
    explicit = root.is_file()
    results, matches, notices, large = [], 0, [], 0
    deadline = time.monotonic() + TIME_LIMIT
    for path in [root] if explicit else walk_files(root):
        if not explicit:
            if extensions and path.suffix.lstrip(".").lower() not in extensions or SECRET_FILE.fullmatch(path.name):
                continue
            if time.monotonic() > deadline:
                notices.append("The search was stopped after 20 seconds, so it is incomplete.")
                break
        try:
            if path.stat().st_size > MAX_FILE_SIZE:
                large += 1
                continue
            lines = decode(path.read_bytes())[0].replace("\r\n", "\n").split("\n")
        except (OSError, WorkspaceError):
            continue
        found = {}
        for number, line in enumerate(lines):
            if match := pattern.search(line):
                found[number] = match.start()
                if matches + len(found) > MAX_MATCHES:
                    break
        if not found:
            continue
        found = dict(list(found.items())[:MAX_MATCHES - matches + 1])
        overflow = matches + len(found) > MAX_MATCHES
        if overflow:
            found.popitem()
        matches += len(found)
        shown = sorted({n for m in found for n in range(max(m - context, 0), min(m + context + 1, len(lines)))})
        if shown:
            results.append((str(path), [(n + 1, n in found, _cut(lines[n], found.get(n, 0))) for n in shown]))
        if overflow:
            notices.append(f"Only the first {MAX_MATCHES} matches are shown; there are more.")
            break
    if large:
        notices.append(f"{large} files larger than 5 MB were not searched.")
    return results, notices


def _format(results, notices) -> str:
    lines, notices = [], list(notices)
    for path, found in results:
        previous = None
        for number, is_match, text in found:
            if lines and number - 1 != previous:
                lines.append("--")
            previous = number
            lines.append(f"{path}:{number}:{text}" if is_match else f"{path}-{number}-{text}")
    if len(lines) > MAX_LINES:
        lines = lines[:MAX_LINES]
        notices.append("Not every match is shown.")
    if not lines:
        lines = ["No matches found."]
    elif notices:
        notices.append("Use a more specific query, path or file_extensions.")
    return "\n".join([f"NOTE: {' '.join(notices)}"] * bool(notices) + lines)


@tool("search_code", "Searches file contents with a regular expression. Returns path:line:text for matches and "
                     "path-line-text for the lines around them.", RiskLevel.MEDIUM)
def search_code(query: str, path: str, file_extensions: list = None, case_sensitive: bool = False,
                context_lines: int = 2) -> ToolResult:
    if not query:
        return ToolResult(False, "", "The query is empty.")
    try:
        root = resolve(path)
        pattern = re.compile(query, 0 if case_sensitive else re.IGNORECASE)
    except WorkspaceError as e:
        return ToolResult(False, "", str(e))
    except re.error as e:
        return ToolResult(False, "", f"Invalid regex: {e}. To search for literal text, escape characters such as ( [ . *")
    if not root.exists():
        return ToolResult(False, "", f"Path '{path}' does not exist.")
    extensions, context = _extensions(file_extensions), min(max(context_lines, 0), 10)
    if _native:
        # In Rust, \\< and \\> are the limits of a word; in Python they are the characters themselves.
        rust_query = re.sub(r"\\(.)", lambda m: m[1] if m[1] in "<>" else m[0], query, flags=re.DOTALL)
        try:
            results, notices = _native.search_code(
                rust_query, str(root), extensions, case_sensitive, context, MAX_MATCHES, sorted(IGNORED_DIRS),
                MAX_LINE_LENGTH, MAX_FILE_SIZE, TIME_LIMIT)
            output = _format(results, notices)
            if not results and root.is_dir():
                output += " Files excluded by .gitignore were not searched; to search one, give its path."
            return ToolResult(True, output)
        except ValueError:
            pass  # A Python-only expression, such as a lookahead.
    return ToolResult(True, _format(*_python_search(pattern, root, extensions, context)))


def glob_to_regex(pattern: str) -> str:
    """Translate a glob with *, **, ?, [abc] and {a,b}. The result works in Python and Rust."""
    pattern = pattern.replace("\\", "/").removeprefix("./")
    result, index, depth = "", 0, 0
    while index < len(pattern):
        char = pattern[index]
        if pattern.startswith("**/", index):
            result += "(?:[^/]+/)*"
            index += 3
            continue
        if pattern.startswith("**", index):
            result += ".*"
            index += 2
            continue
        end = pattern.find("]", index + 2) if char == "[" else -1
        if char == "*":
            result += "[^/]*"
        elif char == "?":
            result += "[^/]"
        elif end != -1:
            content = pattern[index + 1:end].replace("[", "\\[").replace("&", "\\&").replace("~", "\\~")
            result += "[" + ("^" + content[1:] if content[0] in "!^" else content) + "]"
            index = end
        elif char == "{" and "}" in pattern[index:]:
            result += "(?:"
            depth += 1
        elif char == "}" and depth:
            result += ")"
            depth -= 1
        elif char == "," and depth:
            result += "|"
        else:
            result += re.escape(char)
        index += 1
    return f"(?i)^(?:{result})$"


@tool("find_files", "Finds files by glob, for example '*.py', 'test_*.{js,ts}' or 'src/**/*.ts'. "
                    "A pattern without '/' is compared with the file name.", RiskLevel.MEDIUM)
def find_files(pattern: str, root: str = ".", max_depth: int = 20, ignore: list = None) -> ToolResult:
    if not pattern:
        return ToolResult(False, "", "The pattern is empty.")
    try:
        p = resolve(root)
        regex = glob_to_regex(pattern)
        compiled = re.compile(regex)
    except WorkspaceError as e:
        return ToolResult(False, "", str(e))
    except re.error as e:
        return ToolResult(False, "", f"Invalid pattern: {e}")
    if not p.is_dir():
        return ToolResult(False, "", f"Directory '{root}' does not exist.")
    whole_path = "/" in pattern.replace("\\", "/").removeprefix("./")
    found = None
    if _native:
        try:
            found = list(map(str, _native.find_files(regex, str(p), whole_path, max(max_depth, 1),
                                                     sorted(IGNORED_DIRS | set(ignore or ())), MAX_FOUND + 1)))
        except ValueError:
            pass
    if found is None:
        found = []
        for file in walk_files(p, ignore, max_depth):
            if compiled.match(file.relative_to(p).as_posix() if whole_path else file.name):
                found.append(str(file))
                if len(found) > MAX_FOUND:
                    break
    if not found:
        return ToolResult(True, "No files found.")
    if len(found) > MAX_FOUND:
        found = [f"NOTE: Only {MAX_FOUND} files are shown; there are more. Use a more specific pattern."] + found[:MAX_FOUND]
    return ToolResult(True, "\n".join(found))


@tool("list_dir", "Lists directory contents: type, size, modification time and name.", RiskLevel.MEDIUM)
def list_dir(path: str, recursive: bool = False, show_hidden: bool = False) -> ToolResult:
    try:
        root = resolve(path)
    except WorkspaceError as e:
        return ToolResult(False, "", str(e))
    if not root.is_dir():
        return ToolResult(False, "", "Directory does not exist.")
    lines = []

    def add(folder):
        for entry in sorted(os.scandir(folder), key=lambda e: (not e.is_dir(), e.name.lower())):
            if entry.name.startswith(".") and not show_hidden:
                continue
            if len(lines) >= 180:
                return
            try:
                info, is_dir = entry.stat(follow_symlinks=False), entry.is_dir()
            except OSError:
                continue
            link = is_link(entry.path)
            closed = recursive and is_dir and entry.name in IGNORED_DIRS
            modified = datetime.fromtimestamp(info.st_mtime).strftime("%Y-%m-%d %H:%M")
            lines.append(f"{'DIR ' if is_dir else 'FILE'}\t{'-' if is_dir else info.st_size}\t{modified}\t"
                         f"{pathlib.Path(entry.path).relative_to(root)}{' (link)' if link else ''}"
                         f"{' (contents not listed)' if closed else ''}")
            if recursive and is_dir and not link and not closed:
                try:
                    add(entry.path)
                except OSError:
                    continue

    try:
        add(root)
    except OSError as e:
        return ToolResult(False, "", f"Error reading directory: {e}")
    if len(lines) >= 180:
        lines.append("... (More items exist. Use a more specific path.)")
    return ToolResult(True, "\n".join(lines) if lines else "Empty directory.")


for _tool in (search_code, find_files, list_dir):
    registry.register(_tool)
