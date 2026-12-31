"""Widgets of the main screen."""
from collections import deque

from textual.containers import VerticalScroll
from textual.message import Message
from textual.widgets import RichLog, TextArea


class ChatLog(RichLog):
    """A log that wraps to its width and never pulls back a user who scrolled up."""
    MAX_ENTRIES = 500  # Entries drawn again when the width changes.

    def __init__(self, **options):
        super().__init__(wrap=True, highlight=False, markup=True, min_width=1, auto_scroll=False, **options)
        self.entries = deque(maxlen=self.MAX_ENTRIES)
        self.following = True
        self._drawn_width = 0
        self._redraw_timer = None

    def add(self, renderable, important: bool = False):
        """Append an entry. An important one is always brought into view, from its start."""
        self.entries.append(renderable)
        start = len(self.lines)
        self.following = self.following or important
        self.write(renderable, scroll_end=self.following)
        if important and len(self.lines) - start > self.size.height > 0:
            self.call_after_refresh(self.scroll_to, y=start, animate=False)

    def erase(self):
        self.entries.clear()
        self.clear()
        self.following = True

    def follow(self):
        self.following = True
        self.scroll_end(animate=False)

    def watch_scroll_y(self, old: float, new: float) -> None:
        super().watch_scroll_y(old, new)
        self.following = self.is_vertical_scroll_end

    def on_resize(self, event) -> None:
        width = self.scrollable_content_region.width
        if width and self._drawn_width and width != self._drawn_width:
            if self._redraw_timer:
                self._redraw_timer.stop()
            self._redraw_timer = self.set_timer(0.1, self._redraw)
        elif self.following:
            self.call_after_refresh(self.scroll_end, animate=False)
        self._drawn_width = width or self._drawn_width

    def _redraw(self):
        following = self.following
        self.clear()
        for entry in self.entries:
            self.write(entry, scroll_end=False)
        if following:
            self.follow()


class LiveArea(VerticalScroll):
    """Text that grows while it arrives. It follows the end until the user scrolls up.

    The panel gets its new size some time after the text changes, so it scrolls when
    the size changes. Whether to follow is remembered: the position cannot tell,
    because the end is out of view for a moment after each piece.
    """

    def __init__(self, **options):
        super().__init__(**options)
        self.following = True

    def show(self, panel, content) -> None:
        if not self.has_class("visible"):
            self.following = True
            self.add_class("visible")
        panel.update(content)

    def watch_virtual_size(self) -> None:
        self._follow()

    def on_resize(self) -> None:
        self._follow()

    def _follow(self) -> None:
        if self.following:
            self.scroll_end(animate=False)

    def watch_scroll_y(self, old: float, new: float) -> None:
        super().watch_scroll_y(old, new)
        self.following = self.is_vertical_scroll_end


class Prompt(TextArea):
    """The message box: Enter sends, Ctrl+J starts a new line."""

    class Submitted(Message):
        def __init__(self, value: str):
            super().__init__()
            self.value = value

    def __init__(self, **options):
        super().__init__(soft_wrap=True, highlight_cursor_line=False, compact=True, tab_behavior="focus", **options)

    @property
    def value(self) -> str:
        return self.text

    @value.setter
    def value(self, text: str):
        self.text = text
        self.move_cursor(self.document.end)

    async def _on_key(self, event) -> None:
        if event.key == "enter":
            self.post_message(self.Submitted(self.text))
        elif event.key in ("ctrl+j", "shift+enter", "alt+enter"):
            self.insert("\n")
        elif event.key in ("pageup", "pagedown"):
            chat = self.app.query_one("#chat-log", ChatLog)
            (chat.scroll_page_up if event.key == "pageup" else chat.scroll_page_down)(animate=False)
        else:
            return
        event.stop()
        event.prevent_default()
