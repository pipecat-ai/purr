"""The diff view's lines: files, numbered lines, and comments under the lines they're on."""

from purr.diff import parse
from purr.models import DraftComment
from purr.tui.diffrows import INDENT, WHOLE, first_opened, moved, rows, said
from purr.tui.theme import palette

DIFF = """diff --git a/src/bus.py b/src/bus.py
index 1111111..2222222 100644
--- a/src/bus.py
+++ b/src/bus.py
@@ -1,3 +1,3 @@ class Bus:
 def subscribe(self):
-    pass
+    self._subscribers.append(x)
diff --git a/uv.lock b/uv.lock
index 3333333..4444444 100644
--- a/uv.lock
+++ b/uv.lock
@@ -1 +1 @@
-old = 1
+new = 2
diff --git a/docs/new.md b/docs/new.md
new file mode 100644
--- /dev/null
+++ b/docs/new.md
@@ -0,0 +1 @@
+Hello
"""


def plain(view_rows) -> list[str]:
    return [row.text.plain for row in view_rows]


def test_files_start_as_a_line_each():
    files = parse(DIFF)
    assert plain(rows(files, set(), [])) == [
        "▸ src/bus.py  +1 −1",
        "▸ uv.lock  +1 −1",
        "▸ docs/new.md  +1 −0  new file",
    ]
    opened = plain(rows(files, {0, 1}, []))
    assert opened[:5] == [
        "▾ src/bus.py  +1 −1",
        "            @@ -1,3 +1,3 @@ class Bus:",
        "    1    1   def subscribe(self):",
        "    2       -    pass",
        "         2  +    self._subscribers.append(x)",
    ]
    assert "  generated, not shown" in opened  # a lock file stays shut


def test_a_box_for_each_comment_under_its_line():
    files = parse(DIFF)
    mine = [DraftComment(1, "src/bus.py", 2, "LEFT", "Why drop this?", "abc")]
    agent = [{"path": "src/bus.py", "line": 2, "body": "Race here"}, {"path": "x.py"}]
    threads = [
        {"id": "T1", "path": "src/bus.py", "line": 1, "side": "RIGHT", "resolved": False,
         "comments": [{"author": "alice", "body": "Should subscribe take a lock?"},
                      {"author": "me", "by_user": True, "id": "C2", "body": "Done."}]},
        {"id": "T2", "path": "src/bus.py", "line": 2, "side": "RIGHT", "resolved": True,
         "comments": [{"author": "carol", "body": "Typo"}]},
        {"id": "T3", "path": "src/bus.py", "line": None, "resolved": False,
         "comments": [{"author": "dave", "body": "Old code"}]},
    ]  # fmt: skip
    comments = said(mine, agent, threads)
    assert len(comments) == 6  # the agent's without a line can't be shown
    reply = next(c for c in comments if c.id == "C2")
    assert (reply.thread, reply.reply, reply.yours) == ("T1", True, True)
    text = plain(rows(files, {0}, comments, shut={"github:T2:0"}, width=36))
    assert text[0] == "▾ src/bus.py  +1 −1  ✎ 6"
    assert text[2:] == [  # boxes all the same width, under the code
        "    1    1   def subscribe(self):",
        "            ╭─ ▾ alice ────────────────────────╮",  # a thread: a box a comment
        "            │ Should subscribe take a lock?    │",
        "            ╰──────────────────────────────────╯",
        "            ╭─ ▾ me (you) · reply ─────────────╮",  # a reply: its title says so
        "            │ Done.                            │",
        "            ╰──────────────────────────────────╯",
        "    2       -    pass",
        "            ╭─ ▾ you ──────────────────────────╮",  # on the deleted line: the base's
        "            │ Why drop this?                   │",
        "            ╰──────────────────────────────────╯",
        "         2  +    self._subscribers.append(x)",
        "            ╭─ ▾ agent, proposed ──────────────╮",
        "            │ Race here                        │",
        "            ╰──────────────────────────────────╯",
        "            ╶─ ▸ carol · resolved ─ Typo ─╴",  # shut: its top line, and how it starts
        "    ▼       more of the file (space)",  # after the last hunk
        "            ╭─ ▾ dave · outdated ──────────────╮",  # on no line of this diff: last
        "            │ Old code                         │",
        "            ╰──────────────────────────────────╯",
        "▸ uv.lock  +1 −1",
        "▸ docs/new.md  +1 −0  new file",
    ]


def test_the_conversation_comes_first_its_boxes_not_under_code():
    from purr.models import PRComment
    from purr.tui.diffrows import CONVERSATION

    files = (CONVERSATION, *parse(DIFF))
    alice = PRComment("IC1", "comment", "alice", "Can you **rebase**?", "2020-01-01T00:00:00Z")
    bob = PRComment("R1", "review", "bob", "- one\n- two", "2020-01-02T00:00:00Z",
                    state="APPROVED")  # fmt: skip
    text = plain(rows(files, {0}, said([], [], [], conversation=(alice, bob)), width=36))
    assert text[:8] == [  # boxes as on lines, the same width, but not indented
        "▾ Conversation  on the PR  · c writes on it  ✎ 2",
        "╭─ ▾ alice · 6y ago ───────────────╮",
        "│ Can you rebase?                  │",  # its words as Markdown
        "╰──────────────────────────────────╯",
        "╭─ ▾ bob · 6y ago · approved ──────╮",  # a review's text, with its verdict
        "│  • one                           │",
        "│  • two                           │",
        "╰──────────────────────────────────╯",
    ]
    assert text[8] == "▸ src/bus.py  +1 −1"


def test_a_reply_starts_with_what_it_answers_quoted():
    from purr.tui.diffview import quoted

    assert quoted("Should it?\n\nI think so.") == "> Should it?\n>\n> I think so.\n\n"


def test_which_files_start_opened():
    from purr.tui.diffrows import CONVERSATION

    files = (CONVERSATION, *parse(DIFF))
    assert first_opened(files, DIFF, []) == {1, 2, 3}  # short: all its files
    assert first_opened(files, DIFF * 10, []) == set()
    commented = said([], [{"path": "docs/new.md", "line": 1, "body": "Hi"}])
    assert first_opened(files, DIFF * 10, commented) == {3}  # long: those with comments


def styles_at(text, start: str) -> set[str]:
    """The styles over where ``start`` is in ``text``."""
    at = text.plain.index(start)
    return {str(span.style) for span in text.spans if span.start <= at < span.end}


def test_boxes_in_color_authors_and_mentions_picked_out():
    files = parse(DIFF)
    threads = [
        {"id": "T1", "path": "src/bus.py", "line": 1, "side": "RIGHT", "resolved": True,
         "comments": [{"author": "alice", "body": "Ask @bob about it"},
                      {"author": "bob", "body": "Done."}]},
    ]  # fmt: skip
    box = rows(files, {0}, said([], [], threads))[3:6]
    top, first = box[0].text, box[1].text
    assert top.plain.startswith("            ╭─ ▾ alice · resolved")
    dated = said(
        [],
        [],
        [{**threads[0], "comments": [{**threads[0]["comments"][0], "at": "2020-01-01T00:00:00Z"}]}],
    )
    assert "alice · 6y ago · resolved" in plain(rows(files, {0}, dated))[3]  # who, and when
    assert "bold cyan" in styles_at(top, "alice · resolved")  # resolved, still in its color
    assert "cyan" in styles_at(top, "╭")
    assert "bold blue" in styles_at(first, "@bob")  # a mention


def test_code_in_its_languages_colors_and_changed_lines_on_green_or_red():
    from rich.style import Style

    from purr.tui.code import highlighted
    from purr.tui.diffview import _changed
    from purr.tui.theme import palette

    [file] = parse(
        "diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n@@ -1,3 +1,3 @@\n"
        ' def f():\n-    """Old\n-    doc."""\n+    """New\n+    doc."""\n'
    )
    colored = highlighted(file, "solarized-dark")
    assert colored[0] is None  # the hunk's header isn't code
    assert [text.plain for text in colored[1:]] == [
        "def f():",
        '    """Old',
        '    doc."""',
        '    """New',
        '    doc."""',
    ]
    # A docstring over two lines is a string all along, on each side, in one color, and
    # no background of its own (the diff's goes behind it).
    docstring = {str(span.style) for text in colored[2:] for span in text.spans}
    assert len(docstring) == 1 and "on #" not in docstring.pop()

    view = rows([file], {0}, [])
    lines = {row.line.kind: row for row in view if row.kind == "line"}
    assert view[2].text.plain == "    1    1   def f():"
    assert _changed(lines["+"]) == Style(bgcolor=palette().added)
    assert _changed(lines["-"]) == Style(bgcolor=palette().removed)
    assert _changed(lines[" "]) == Style() == _changed(view[0])


def test_a_band_where_a_hunk_starts_and_behind_the_lines_left_out():
    """You see where each hunk starts, and what tab shows, without the cursor there."""
    from rich.style import Style

    from purr.tui.diffview import _changed
    from purr.tui.theme import palette

    [file] = parse(
        "diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n"
        "@@ -1,2 +1,2 @@\n-a = 1\n+a = 2\n b = 2\n"  # at the top: no lines above it
        "@@ -10,2 +10,2 @@ def f():\n-c = 1\n+c = 2\n d = 2\n"
    )
    view = rows([file], {0}, [])
    band = Style(bgcolor=palette().band)
    banded = [row.text.plain.strip() for row in view if _changed(row) == band]
    assert banded == [
        "@@ -1,2 +1,2 @@",
        "▲▼      7 lines (space)  @@ -10,2 +10,2 @@ def f():",
        "▼       more of the file (space)",
    ]
    assert _changed(view[0]) == Style()  # the file's own line
    assert palette().band not in {palette().added, palette().removed, palette().unpushed}


def test_the_agents_lines_on_blue_with_a_bar_and_their_files_opened():
    """Not pushed yet: blue behind the lines the agent changed, a bar beside them, and how
    many on their file's line, opened at first."""
    from rich.style import Style

    from purr.tui.diffview import _changed
    from purr.tui.theme import palette
    from purr.unpushed import mark_unpushed

    agents = "diff --git a/docs/new.md b/docs/new.md\n@@ -0,0 +1 @@\n+Hello\n"
    files = mark_unpushed(parse(DIFF), agents, "")
    assert first_opened(files, DIFF * 10, []) == {2}  # a long diff: only the agent's file
    view = rows(files, {0, 2}, [])
    assert plain(view)[-3:] == [
        "▾ docs/new.md  +1 −0  new file  ▌ 1 line not pushed",
        "            @@ -0,0 +1 @@",
        "         1▌ +Hello",
    ]
    ours, theirs = view[-1], next(row for row in view if row.line and row.line.kind == "+")
    assert _changed(ours) == Style(bgcolor=palette().unpushed)
    assert _changed(theirs) == Style(bgcolor=palette().added)
    assert "▌" not in theirs.text.plain


def test_after_a_rebase_the_agents_lines_are_told_from_the_pr_replayed():
    """After a rebase, the lines marked are those the agent changed in the PR replayed
    where the diff starts, not every line that moved since the PR's head (main's)."""
    from purr.messages import PRDiff
    from purr.tui.diffview import _files

    header = "diff --git a/a.txt b/a.txt\n"
    diff = f"{header}--- a/a.txt\n+++ b/a.txt\n@@ -1,2 +1,3 @@\n main\n+agent\n two\n"
    moved = f"{header}@@ -0,0 +1,2 @@\n+main\n+agent\n"
    agents = f"{header}@@ -1,0 +2 @@\n+agent\n"

    def marked(**rebased) -> list[str]:
        files = _files(PRDiff(diff=diff, unpushed="f00d", moved=moved, **rebased))
        return [line.text for file in files for line in file.lines if line.unpushed]

    assert marked() == [" main", "+agent"]  # not rebased: from the PR's head
    assert marked(agents=agents) == ["+agent"]
    assert marked(agents="") == []  # rebased, nothing else changed


def test_only_what_the_language_marks_is_colored():
    from purr.tui.code import highlighted

    [file] = parse(
        "diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n@@ -1 +1 @@\n"
        "-x = y.z(1)  # old\n+x = y.z(2)  # new\n"
    )

    def looks(index: int) -> dict[str, str]:
        text = highlighted(file, "solarized-dark")[index]
        return {text.plain[span.start : span.end]: str(span.style) for span in text.spans}

    # Names, operators and punctuation in the regular color (Solarized's own makes the
    # operators its comment color); numbers colored; the comment dim.
    marked = looks(2)
    assert set(marked) == {"2", "# new"} and marked["# new"] == "dim"


def test_code_in_no_known_language_is_plain():
    from purr.tui.code import highlighted

    [file] = parse("diff --git a/x.zzz b/x.zzz\n--- a/x.zzz\n+++ b/x.zzz\n@@ -1 +1 @@\n-a\n+b\n")
    assert highlighted(file, "solarized-dark") == (None, None, None)
    assert [row.text.plain for row in rows([file], {0}, [])][1:] == [
        "            @@ -1 +1 @@",
        "    1       -a",
        "         1  +b",
        "    ▼       more of the file (space)",
    ]


def test_lines_left_out_around_the_hunks_shown_from_the_file():
    [file] = parse("diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n@@ -4,2 +4,2 @@ def f():\n"
                   " x\n-y\n+Y\n@@ -30 +30 @@ def g():\n-a\n+A\n")  # fmt: skip
    first = ["    4    4   x", "    5       -y", "         5  +Y"]
    header = "  @@ -30 +30 @@ def g():"
    second = ["   30       -a", "        30  +A"]

    def lines(*numbers: int) -> list[str]:
        return [f"{n:>5}{n:>5}   l{n}" for n in numbers]

    # Before the file's read: a row for the 3 lines above the first hunk; between the
    # hunks, 24 lines, ▾ and ▴ for 20 more of them at a time, as on GitHub; after the
    # last hunk, more of the file.
    assert plain(rows([file], {0}, [])) == [
        "▾ a.py  +2 −2",
        "    ▲▼      3 lines (space)  @@ -4,2 +4,2 @@ def f():",
        *first,
        "    ▼       20 of 24 lines (space)",
        "    ▲       20 of 24 lines (space)" + header,
        *second,
        "    ▼       more of the file (space)",
    ]
    # The arrows over the line numbers, bold on a shade of their own; the rest plain.
    down = rows([file], {0}, [])[5]
    assert down.step == 1 and [str(span.style) for span in down.text.spans][0] == (
        f"bold cyan on {palette().expander}"
    )
    assert down.text.style == "" and down.text.spans[0].end == len(INDENT) - 2
    source = "".join(f"l{n}\n" for n in range(1, 41))

    def shown(down: int, up: int) -> list[str]:
        revealed = {(0, 4): (down, up)}
        return plain(rows([file], {0}, [], revealed=revealed, sources={"a.py": source}))[3:-1]

    # 20 down from the first hunk: 4 left, in one row.
    assert shown(20, 0) == [
        *first[1:],
        *lines(*range(6, 26)),
        "    ▲▼      4 lines (space)" + header,
        *second,
    ]
    # 20 up from the second: its header goes up with what's left.
    assert shown(0, 20) == [
        *first[1:],
        "    ▲▼      4 lines (space)" + header,
        *lines(*range(10, 30)),
        *second,
    ]
    assert shown(2, 1) == [
        *first[1:], *lines(6, 7), "    ▼       20 of 21 lines (space)",
        "    ▲       20 of 21 lines (space)" + header, *lines(29), *second,
    ]  # fmt: skip
    # All of them: the header's a line again.
    assert shown(20, 20) == [
        *first[1:],
        *lines(*range(6, 30)),
        "            " + header.strip(),
        *second,
    ]
    # Read: after the last hunk, how many lines are left; e shows them all.
    after = rows([file], {0}, [], revealed={(0, 7): (WHOLE, 0)}, sources={"a.py": source})
    assert plain(after)[-10:] == lines(*range(31, 41))
    assert (
        plain(rows([file], {0}, [], sources={"a.py": source}))[-1] == "    ▲▼      10 lines (space)"
    )
    assert all(row.line.outside for row in after if row.line and (row.line.new or 0) > 30)
    # A file that ends with the last hunk: nothing after it.
    ends = rows([file], {0}, [], sources={"a.py": "".join(f"l{n}\n" for n in range(1, 31))})
    assert plain(ends)[-1] == "        30  +A"
    # Far down from the top of the file: only ▴.
    [low] = parse("diff --git a/b.py b/b.py\n--- a/b.py\n+++ b/b.py\n@@ -30 +30 @@\n-a\n+A\n")
    assert plain(rows([low], {0}, []))[1] == "    ▲       20 of 29 lines (space)  @@ -30 +30 @@"


def test_whats_said_moves_with_commits_not_pushed_yet():
    changes = "diff --git a/bus.py b/bus.py\n@@ -2,0 +3,2 @@\n+a\n+b\n@@ -8 +10 @@\n-x\n+y\n"
    threads = [
        {"id": "T1", "path": "bus.py", "line": 5, "side": "RIGHT", "comments": [{"body": "Hm"}]},
        {"id": "T2", "path": "bus.py", "line": 8, "side": "RIGHT", "comments": [{"body": "X"}]},
        {"id": "T3", "path": "bus.py", "line": 5, "side": "LEFT", "comments": [{"body": "Old"}]},
    ]
    found = {s.thread: s for s in moved(said([], [], threads), changes)}
    assert found["T1"].line == 7  # two lines added above it
    assert found["T2"].line == 0  # its line changed: outdated
    assert found["T3"].line == 5  # on the base's lines: those didn't move


async def test_keys_glide_the_diff_a_page_and_move_it_a_line_at_once():
    import asyncio

    from textual.app import App, ComposeResult

    from purr.tui.diffview import DiffView

    added = "".join(f"+line {n}\n" for n in range(200))
    long = (
        "diff --git a/big.py b/big.py\nnew file mode 100644\n--- /dev/null\n+++ b/big.py\n"
        f"@@ -0,0 +1,200 @@\n{added}"
    )

    class Pane(App):
        def compose(self) -> ComposeResult:
            yield DiffView()

    async def until(pilot, condition):
        async def wait():
            while not condition():
                await pilot.pause(0.02)

        await asyncio.wait_for(wait(), 5)

    app = Pane()
    async with app.run_test(size=(60, 20)) as pilot:
        view = app.query_one(DiffView)
        view.load(parse(long))
        view.show([], {0})
        view.focus()
        await pilot.pause()
        seen: list[float] = []
        view.watch(view, "scroll_y", lambda y: seen.append(y), init=False)
        # The cursor to the bottom, then a line past it: the view follows at once.
        await pilot.press("pagedown")
        assert view.scroll_y == 0
        await pilot.press("down")
        await until(pilot, lambda: view.scroll_y == 1)
        assert seen == [1]
        # A page: the view glides there, through the lines between, the cursor at its
        # bottom.
        seen.clear()
        await pilot.press("pagedown")
        height = view.size.height
        await until(pilot, lambda: view.scroll_y == view.cursor - height + 1)
        # A step on the way at least, not straight there: how many depends on the frame
        # rate (3 on a slow CI runner).
        assert view.cursor > height and len(set(seen)) > 1
        # The top: it glides back.
        seen.clear()
        await pilot.press("home")
        await until(pilot, lambda: view.scroll_y == 0 and view.cursor == 0)
        assert len(set(seen)) > 1


async def test_what_you_select_is_highlighted_both_ways():
    from rich.style import Style
    from textual.app import App, ComposeResult

    from purr.tui.diffview import DiffView

    class Pane(App):
        def compose(self) -> ComposeResult:
            yield DiffView()

    app = Pane()
    async with app.run_test(size=(80, 20)) as pilot:
        view = app.query_one(DiffView)
        view.load(parse(DIFF))
        view.show([], {0})
        view.focus()
        line = next(i for i, row in enumerate(view._rows) if row.line and row.line.kind == "-")
        for key in ("shift+down", "shift+up"):
            view._go(line)
            await pilot.press(key)
            # Both lines selected() takes are highlighted: where you started, too.
            assert len(view.selected()) == 2
            assert view._highlight(line) != Style() and view._highlight(view.cursor) != Style()


async def test_the_hunk_the_cursor_is_in_is_lighter():
    from textual.app import App, ComposeResult

    from purr.tui.diffview import DiffView, _changed

    class Pane(App):
        def compose(self) -> ComposeResult:
            yield DiffView()

    app = Pane()
    async with app.run_test(size=(80, 20)) as pilot:
        view = app.query_one(DiffView)
        view.load(parse(DIFF))
        view.show([], {0, 2})
        view.focus()
        assert [row.kind for row in view._rows[:6]] == [
            "file",
            "line",
            "line",
            "line",
            "line",
            "gap",
        ]

        def lifted() -> list[int]:
            rows = enumerate(view._rows)
            return [i for i, row in rows if view._behind(i) != _changed(row)]

        assert lifted() == []  # on a file's line: in no hunk
        view.next_change(1)  # n: bus.py's hunk, its @@ and its lines; the gap after it not
        assert view.cursor == 1 and lifted() == [1, 2, 3, 4]
        added = view._behind(4).bgcolor
        assert added is not None and added != _changed(view._rows[4]).bgcolor  # still green
        await pilot.press("down", "down")  # a line at a time (ctrl+n): the same hunk
        assert view.cursor == 3 and lifted() == [1, 2, 3, 4]
        for _ in range(3):  # past uv.lock's line and docs/new.md's, to its hunk
            view.next_change(1)
        assert view.cursor == 8 and lifted() == [8, 9]
        view.next_change(-1)
        assert view.cursor == 7 and lifted() == []


def test_comments_go_where_github_has_the_lines():
    """With commits not pushed yet, the PR's lines are numbered as they'll be: a comment
    goes where GitHub has them now. The base's, as they are, unless the PR was rebased."""
    from purr.messages import PRDiff
    from purr.models import Quote
    from purr.tui.diffview import DiffPane

    pane = DiffPane()
    two_above = "diff --git a/bus.py b/bus.py\n@@ -2,0 +3,2 @@\n+a\n+b\n@@ -8 +10 @@\n-x\n+y\n"
    pane._diff = PRDiff(diff="", unpushed="f00d", commits=1, moved=two_above)
    quote = Quote("bus.py", 5, "LEFT", 9, "RIGHT", "")
    assert pane._on_github(quote) == Quote("bus.py", 5, "LEFT", 7, "RIGHT", "")
    assert pane._on_github(Quote("bus.py", 10, "RIGHT", 10, "RIGHT", "")) is None  # changed
    pane._diff = PRDiff(diff="", unpushed="f00d", moved=two_above, same_base=False)
    assert pane._on_github(quote) is None
    pane._diff = PRDiff(diff="")  # all on GitHub: as it is
    assert pane._on_github(quote) is quote


def test_the_files_as_a_tree():
    from purr.tui.filelist import tree

    paths = ["README.md", "src/purr/tui/diffview.py", "src/purr/tui/filelist.py"]
    paths += ["src/purr/app.py", "tests/test_tui.py", "docs/a/b/c.md"]
    rows = [
        ("  " * node.depth + node.name + ("/" if node.file is None else ""), node.file, node.path)
        for node in tree(list(enumerate(paths)))
    ]
    assert rows == [
        ("README.md", 0, "README.md"),
        ("src/purr/", None, "src/purr"),  # one folder in another: one row
        ("  tui/", None, "src/purr/tui"),
        ("    diffview.py", 1, "src/purr/tui/diffview.py"),
        ("    filelist.py", 2, "src/purr/tui/filelist.py"),
        ("  app.py", 3, "src/purr/app.py"),
        ("tests/", None, "tests"),
        ("  test_tui.py", 4, "tests/test_tui.py"),
        ("docs/a/b/", None, "docs/a/b"),
        ("  c.md", 5, "docs/a/b/c.md"),
    ]


async def test_the_code_wants_its_widest_line_within_limits():
    from textual.app import App, ComposeResult

    from purr.tui.diffview import CODE_LEAST, CODE_WIDTH, COLUMN_ROOM, DiffView

    class Pane(App):
        def compose(self) -> ComposeResult:
            yield DiffView()

    def diff(line: str) -> str:
        return f"diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n@@ -1 +1 @@\n-x\n+{line}\n"

    async with Pane().run_test(size=(200, 20)) as pilot:
        view = pilot.app.query_one(DiffView)
        view.load(parse(diff("y")))  # short: room for comments' boxes all the same
        assert view.wanted() == CODE_LEAST + COLUMN_ROOM
        view.load(parse(diff("y" * 90)))  # its numbers, its +, its code, a little room
        assert view.wanted() == 12 + 1 + 90 + COLUMN_ROOM
        view.load(parse(diff("y" * 300)))  # too long: it scrolls sideways
        assert view.wanted() == CODE_WIDTH
