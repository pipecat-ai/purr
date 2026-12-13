"""The diff's files, in a tree at its left when it has the room (full screen, say), as
GitHub's diff has: each folder once, what's in it under it, a level in (a folder with
only a folder in it is named with it: ``src/purr/tui/``), in the diff's order. A click
on a folder shuts it, and again opens it. Each file
says what's in it: the lines it adds and removes, the comments on it, and a bar if the
agent changed it and that's not pushed yet. The list is as wide as its widest row needs
(within limits). The file the cursor's in is highlighted; a click goes to a file, at
its start. It takes no focus: ``n``/``p`` go through the files.
"""

from collections import Counter
from collections.abc import Iterator, Sequence
from typing import NamedTuple

from rich.console import Console, ConsoleOptions, RenderResult
from rich.text import Text
from textual import on
from textual.widgets import OptionList
from textual.widgets.option_list import Option

from purr.diff import File
from purr.tui.diffrows import Said
from purr.tui.theme import palette

LIST_WIDTH = (28, 60)  # the list's columns, its border's included: at least, at most
CODE_ROOM = 110  # the diff shows the list only if the code keeps this many columns
INDENT = "  "  # a level in the tree
_EDGES = 2  # the list's border and its padding


class Node(NamedTuple):
    """A row of the tree: a file (``file``, its index) or a folder (``file`` None)."""

    depth: int
    name: str  # a folder's, with those it alone holds (purr/tui)
    file: int | None
    path: str  # all of it, from the top


class FileList(OptionList, can_focus=False):
    """The diff's files but the conversation (the first), in a tree. A click on a folder
    shuts it (its row only) or opens it again; a file's id is its index in the diff's
    files, for the diff to go to."""

    DEFAULT_CSS = """
    FileList {
        height: 1fr;
        border: none;
        border-right: solid $foreground 15%;
        padding: 0 1 0 0;
        background: transparent;
    }
    """

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self._files: Sequence[File] = ()
        self._said: tuple[int, ...] = ()  # the comments on each file
        self._tree: list[Node] = []
        self._shut: set[str] = set()  # the folders shut, by path
        self._here = 0  # the file the cursor's in
        self._rows: dict[int, int] = {}  # a file's option, by the file's index
        self._folders: dict[int, str] = {}  # a folder's path, by its option

    def reset(self) -> None:
        """Another PR's diff: its folders open."""
        self._shut = set()

    def sync(self, files: Sequence[File], comments: Sequence[Said], here: int) -> None:
        """The files (again, if they or their comments changed), and the one the cursor's
        in (``here``, its index) highlighted."""
        counts = Counter(c.path for c in comments)
        said = tuple(counts[f.path] for f in files)
        if files is not self._files or said != self._said:
            self._files, self._said = files, said
            self._tree = tree([(i, f.path) for i, f in enumerate(files) if f.path])
            self._lay_out()
            widest = max((self._width(node) for node in self._tree), default=0)
            self.styles.width = min(max(widest + _EDGES, LIST_WIDTH[0]), LIST_WIDTH[1])
        self._here = here
        self.highlighted = self._row_of(here)

    @on(OptionList.OptionSelected)
    def _chosen(self, event: OptionList.OptionSelected) -> None:
        """A folder: shut, or open again, the list staying where it was. (A file's for
        the diff.)"""
        folder = self._folders.get(event.option_index)
        if folder is None:
            return
        event.stop()
        self._shut ^= {folder}
        y = self.scroll_y
        self._lay_out()
        self.highlighted = self._row_of(self._here)
        self.call_after_refresh(self.scroll_to, y=y, animate=False)

    def _lay_out(self) -> None:
        """The tree's rows, but those in a shut folder."""
        options: list[Option] = []
        self._rows, self._folders = {}, {}
        for node in self._tree:
            if any(node.path.startswith(f"{shut}/") for shut in self._shut):
                continue
            if node.file is None:
                self._folders[len(options)] = node.path
                options.append(Option(_folder(node, node.path in self._shut)))
            else:
                self._rows[node.file] = len(options)
                entry = _Entry(node, self._files[node.file], self._said[node.file])
                options.append(Option(entry, id=str(node.file)))
        self.set_options(options)

    def _row_of(self, file: int) -> int | None:
        """A file's row; in a shut folder, the folder's."""
        if file in self._rows:
            return self._rows[file]
        path = self._files[file].path if 0 < file < len(self._files) else ""
        shut = (row for row, folder in self._folders.items() if folder in self._shut)
        return next((row for row in shut if path.startswith(f"{self._folders[row]}/")), None)

    def _width(self, node: Node) -> int:
        """The columns a row takes, all of it shown, opened or not."""
        if node.file is None:
            return len(INDENT * node.depth) + len(_ARROWS[0]) + len(node.name) + 1
        marks = _marks(self._files[node.file], self._said[node.file])
        return len(INDENT * node.depth) + len(node.name) + 2 + marks.cell_len


def tree(paths: Sequence[tuple[int, str]]) -> list[Node]:
    """``(index, path)``s as a tree, a row each, in their order: each folder above what's
    in it, a level in."""
    root: dict = {}
    for index, path in paths:
        *folders, name = path.split("/")
        node = root
        for folder in folders:
            node = node.setdefault(folder, {})
        node[name] = index
    return list(_walk(root, 0, ""))


def _walk(node: dict, depth: int, above: str) -> Iterator[Node]:
    for name, child in node.items():
        if isinstance(child, int):
            yield Node(depth, name, child, above + name)
            continue
        while len(child) == 1 and isinstance(only := next(iter(child.values())), dict):
            name, child = f"{name}/{next(iter(child))}", only  # src/purr/tui: one row
        yield Node(depth, name, None, above + name)
        yield from _walk(child, depth + 1, f"{above}{name}/")


_ARROWS = ("▾ ", "▸ ")  # a folder open, shut


def _folder(node: Node, shut: bool) -> Text:
    """``▾ tui/``: its files' names under its own, a level in."""
    return Text.assemble(
        INDENT * node.depth, (_ARROWS[shut], "dim"), (f"{node.name}/", "dim"),
        no_wrap=True, overflow="ellipsis",
    )  # fmt: skip


class _Entry:
    """A file's option: its name, in a level, to the left, as much as fits; what's in it
    to the right."""

    def __init__(self, node: Node, file: File, comments: int):
        self.depth, self.name, self.file = node.depth, node.name, file
        self.marks = _marks(file, comments)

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
