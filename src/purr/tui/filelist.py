"""The diff's files, in a tree at its left when it has the room (full screen, say), as
GitHub's diff has: each folder once, what's in it under it, a level in (a folder with
only a folder in it is named with it: ``src/purr/tui/``), in the diff's order. Each file
says what's in it: the lines it adds and removes, the comments on it, and a bar if the
agent changed it and that's not pushed yet. The list is as wide as its widest row needs
(within limits). The file the cursor's in is highlighted; a click goes to a file, at
its start. It takes no focus: ``n``/``p`` go through the files.
"""

from collections import Counter
from collections.abc import Iterator, Sequence

from rich.console import Console, ConsoleOptions, RenderResult
from rich.text import Text
from textual.widgets import OptionList
from textual.widgets.option_list import Option

from purr.diff import File
from purr.tui.diffrows import Said
from purr.tui.theme import palette

LIST_WIDTH = (28, 60)  # the list's columns, its border's included: at least, at most
CODE_ROOM = 110  # the diff shows the list only if the code keeps this many columns
INDENT = "  "  # a level in the tree
_EDGES = 2  # the list's border and its padding


class FileList(OptionList, can_focus=False):
    """The diff's files but the conversation (the first), in a tree: a folder is a row
    of its own, not one to choose; a file's id is its index in the diff's files."""

    DEFAULT_CSS = """
    FileList {
        height: 1fr;
        border: none;
        border-right: solid $foreground 15%;
        padding: 0 1 0 0;
        background: transparent;
        & > .option-list--option-disabled { color: $foreground; }  /* folders: as drawn */
    }
    """

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self._files: Sequence[File] = ()
        self._said: tuple[int, ...] = ()  # the comments on each file
        self._rows: dict[int, int] = {}  # a file's option, by the file's index

    def sync(self, files: Sequence[File], comments: Sequence[Said], here: int) -> None:
        """The files (again, if they or their comments changed), and the one the cursor's
        in (``here``, its index) highlighted."""
        counts = Counter(c.path for c in comments)
        said = tuple(counts[f.path] for f in files)
        if files is not self._files or said != self._said:
            self._files, self._said = files, said
            self._list(files, said)
        self.highlighted = self._rows.get(here)

    def _list(self, files: Sequence[File], said: tuple[int, ...]) -> None:
        listed = [(i, f.path) for i, f in enumerate(files) if f.path]  # not the conversation
        options, self._rows, widest = [], {}, 0
        for depth, name, index in tree(listed):
            if index is None:
                options.append(Option(_folder(depth, name), disabled=True))
                widest = max(widest, len(INDENT * depth) + len(name) + 1)
                continue
            entry = _Entry(depth, name, files[index], said[index])
            self._rows[index] = len(options)
            options.append(Option(entry, id=str(index)))
            widest = max(widest, entry.width)
        self.set_options(options)
        self.styles.width = min(max(widest + _EDGES, LIST_WIDTH[0]), LIST_WIDTH[1])


def tree(paths: Sequence[tuple[int, str]]) -> list[tuple[int, str, int | None]]:
    """``(index, path)``s as a tree, a row each, in their order: ``(depth, name, index)``
    for a file, ``(depth, name, None)`` for a folder, above what's in it."""
    root: dict = {}
    for index, path in paths:
        *folders, name = path.split("/")
        node = root
        for folder in folders:
            node = node.setdefault(folder, {})
        node[name] = index
    return list(_walk(root, 0))


def _walk(node: dict, depth: int) -> Iterator[tuple[int, str, int | None]]:
    for name, child in node.items():
        if isinstance(child, int):
            yield depth, name, child
            continue
        while len(child) == 1 and isinstance(only := next(iter(child.values())), dict):
            name, child = f"{name}/{next(iter(child))}", only  # src/purr/tui: one row
        yield depth, name, None
        yield from _walk(child, depth + 1)


def _folder(depth: int, name: str) -> Text:
    return Text.assemble(INDENT * depth, (f"{name}/", "dim"), no_wrap=True, overflow="ellipsis")


class _Entry:
    """A file's option: its name, in a level, to the left, as much as fits; what's in it
    to the right."""

    def __init__(self, depth: int, name: str, file: File, comments: int):
        self.depth, self.name, self.file = depth, name, file
        self.marks = _marks(file, comments)
        self.width = len(INDENT * depth) + len(name) + 2 + self.marks.cell_len  # all shown

    def __rich_console__(self, console: Console, options: ConsoleOptions) -> RenderResult:
        indent = INDENT * self.depth
        room = options.max_width - len(indent) - self.marks.cell_len - 1
        name = fitted(self.name, room)
        gap = " " * max(options.max_width - len(indent) - name.cell_len - self.marks.cell_len, 1)
        yield Text.assemble(indent, name, gap, self.marks, no_wrap=True, overflow="crop")


def _marks(file: File, comments: int) -> Text:
    """``▌ ✎ 2  +22 −4``: not pushed yet, the comments on it, the lines added and removed."""
    text = Text()
    if file.unpushed:
        text.append("▌ ", palette().unpushed_bar)
    if comments:
        text.append(f"✎ {comments}  ", "yellow")
    return text.append(f"+{file.additions}", "green").append(f" −{file.deletions}", "red")


def fitted(name: str, room: int) -> Text:
    """A file's name in ``room`` columns, bright: cut from the left if it's too long
    (``…_long_name.py``), so its end (and its extension) shows."""
    room = max(room, 2)
    return Text(name if len(name) <= room else "…" + name[len(name) - room + 1 :], "bold")
