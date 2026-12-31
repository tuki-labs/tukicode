"""Safe display of text that TukiCode did not write itself."""
import re

from markdown_it import MarkdownIt
from rich.markdown import Markdown
from rich.text import Text

# Terminal control codes and characters that reorder text could hide what a command does.
_HIDDEN = re.compile("[\x00-\x08\x0b-\x1f\x7f-\x9f\u200b\u200e\u200f\u202a-\u202e\u2066-\u2069]")
_MARKDOWN = re.compile(r"^ {0,3}(?:#{1,6} |[-*+] |\d+[.)] |> |\||```)|\*\*|`[^`\n]+`", re.MULTILINE)


def _visible(match: re.Match) -> str:
    code = ord(match.group())
    return chr(0x2400 + code) if code < 0x20 else "\ufffd"


def reveal(text: str) -> str:
    """Replace each hidden character with a visible one of the same length."""
    return _HIDDEN.sub(_visible, text)


def safe_text(text: "str | Text", ansi: bool = False) -> Text:
    """Text without terminal control codes. With ansi=True, colours of a program are kept."""
    if isinstance(text, Text):
        text = text.copy()
    else:
        text = Text.from_ansi(text.replace("\r\n", "\n")) if ansi else Text(text.replace("\r\n", "\n"))
    if _HIDDEN.search(text.plain):
        text.plain = reveal(text.plain)
    return text


class ChatMarkdown(Markdown):
    """Markdown that keeps tags, line breaks and link addresses as they were written."""

    def __init__(self, source: str):
        super().__init__("", hyperlinks=False)
        self.markup = reveal(source.replace("\r\n", "\n"))
        parser = MarkdownIt("commonmark", {"html": False}).enable(["strikethrough", "table"])
        self.parsed = parser.parse(self.markup)
        for token in self.parsed:
            for child in token.children or []:
                if child.type == "softbreak":
                    child.type = "hardbreak"


def render_reply(text: str):
    return ChatMarkdown(text) if _MARKDOWN.search(text) else safe_text(text, ansi=True)
