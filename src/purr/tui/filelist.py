"""The diff's files, in a list at its left when it has the room (full screen, say), as
GitHub's diff has: each file's path (shortened from the left to fit, its name bright),
and what's in it: the lines it adds and removes, the comments on it, and a bar if the
agent changed it and that's not pushed yet. The file the cursor's in is highlighted;
a click goes to a file, at its start. It takes no focus: ``n``/``p`` go through the
files from the keyboard.
"""

from collections import Counter
from collections.abc import Sequence

from rich.console import Console, ConsoleOptions, RenderResult
from rich.text import Text
from textual.widgets import OptionList
from textual.widgets.option_list import Option

from purr.diff import File
from purr.tui.diffrows import Said
from purr.tui.theme import palette

LIST_WIDTH = 40  # the list's columns, its border's included
LIST_FROM = 150  # the diff shows it when it's at least this wide


class FileList(OptionList, can_focus=False):
    """The diff's files but the conversation (the first), each an option: its index in
    the diff's files is its id."""

    DEFAULT_CSS = f"""
    FileList {{
        width: {LIST_WIDTH};
        height: 1fr;
        border: none;
        border-right: solid $foreground 15%;
        padding: 0 1 0 0;
        background: transparent;
    }}
    """

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self._files: Sequence[File] = ()
        self._said: tuple[int, ...] = ()  # the comments on each file

    def sync(self, files: Sequence[File], comments: Sequence[Said], here: int) -> None:
        """The files (again, if they or their comments changed), and the one the cursor's
        in (``here``, its index) highlighted."""
        counts = Counter(c.path for c in comments)
        said = tuple(counts[f.path] for f in files)
        if files is not self._files or said != self._said:
            self._files, self._said = files, said
            entries = zip(files, said, strict=True)
            self.set_options(
                Option(_Entry(f, n), id=str(i)) for i, (f, n) in enumerate(entries) if f.path
            )
        self.highlighted = here - 1 if here > 0 else None


class _Entry:
    """A file's option: its path to the left, as much as fits, what's in it to the right."""

    def __init__(self, file: File, comments: int):
        self.file, self.comments = file, comments

    def __rich_console__(self, console: Console, options: ConsoleOptions) -> RenderResult:
        marks = _marks(self.file, self.comments)
        path = fitted(self.file.path, options.max_width - marks.cell_len - 1)
        gap = " " * max(options.max_width - path.cell_len - marks.cell_len, 1)
        yield Text.assemble(path, gap, marks, no_wrap=True, overflow="crop")


def _marks(file: File, comments: int) -> Text:
    """``▌ ✎ 2  +22 −4``: not pushed yet, the comments on it, the lines added and removed."""
    text = Text()
    if file.unpushed:
        text.append("▌ ", palette().unpushed_bar)
    if comments:
        text.append(f"✎ {comments}  ", "yellow")
    return text.append(f"+{file.additions}", "green").append(f" −{file.deletions}", "red")


def fitted(path: str, room: int) -> Text:
    """A path in ``room`` columns, its folders dim and its name bright: cut from the left
    if it's too long (``…tui/diffview.py``), so its name shows."""
    room = max(room, 2)
    shown = path if len(path) <= room else "…" + path[len(path) - room + 1 :]
    name = len(path) - path.rfind("/") - 1
    split = max(len(shown) - name, 0)
    return Text.assemble((shown[:split], "dim"), (shown[split:], "bold"))
