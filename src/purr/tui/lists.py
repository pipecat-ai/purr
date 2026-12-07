"""Purr's lists: things in groups under headings (the PRs, the repos), and how a PR
shows in one."""

from typing import TYPE_CHECKING, Literal, NamedTuple, cast

from rich.color import Color
from rich.segment import Segment
from rich.style import Style
from rich.text import Text
from textual import events
from textual._widget_navigation import find_next_enabled_no_wrap
from textual.binding import Binding
from textual.strip import Strip
from textual.widgets import OptionList
from textual.widgets.option_list import Option

from purr.models import PR, ActionKind, GHState, PRState, Verdict
from purr.tui.keyhelp import KEYS
from purr.tui.keys import pane_keys
from purr.tui.overview import short_age
from purr.tui.rows import Column, Line, Row, looks
from purr.tui.session import number_style
from purr.tui.theme import palette

if TYPE_CHECKING:
    from purr.tui.app import PurrApp
    from purr.tui.repo import RepoView

OTHERS = "others"
REQUESTED = "requested"
UP_NEXT = "upnext"
TO_MERGE = "tomerge"
WAITING = "waiting"
# What's yours first: what needs you, what you approved and is still open (merging's
# next, and in Done it'd be missed), what's under way, PRs asking for your review
# (someone's waiting on you: a teammate, mostly, whose PRs come first), what's up next
# (the pool's PRs worth looking at next, best first), what waits on someone else (its
# author: you requested changes; or, your own, its reviewers), and what you finished
# lately (the latest few; search finds the rest). Then what others are reviewing, and
# last the pool of unreviewed PRs (hundreds, in a big repo).
GROUPS = [
    (PRState.NEEDS_YOU, "⚠", "NEEDS YOU", "bold yellow"),
    (TO_MERGE, "⇡", "TO MERGE", "bold green"),
    (PRState.REVIEWING, "●", "REVIEWING", "bold cyan"),
    (REQUESTED, "◇", "REVIEW REQUESTED", "bold magenta"),
    (UP_NEXT, "➜", "UP NEXT", "bold green"),
    (WAITING, "↩", "WAITING", "bold blue"),
    (PRState.DONE, "✓", "DONE", "bold green"),
    (OTHERS, "◌", "OTHERS REVIEWING", "bold"),
    (PRState.NOT_REVIEWED, "○", "NOT REVIEWED", "bold"),
]
DONE_SHOWN = 5
ICONS = {key: icon for key, icon, *_ in GROUPS}
STYLES = {key: style for key, _, _, style in GROUPS}


class GroupedList(OptionList):
    """A list of things in groups under headings (PRs, repos), the headings disabled.

    It stops at either end rather than wrapping round. Scrolling to the first thing
    in a group brings its heading along, which can't be highlighted to come into view
    itself (and, above the first group, the column headings).
    """

    def action_cursor_up(self) -> None:
        self._step(-1)

    def action_cursor_down(self) -> None:
        self._step(1)

    def _step(self, direction: Literal[-1, 1]) -> None:
        found = find_next_enabled_no_wrap(self.options, self.highlighted, direction)
        if found is not None:
            self.highlighted = found

    def scroll_to_highlight(self, top: bool = False) -> None:
        super().scroll_to_highlight(top)
        lines = getattr(self, "_index_to_line", {})  # Textual's insides: none, no harm
        line = lines.get(self._headed(self.highlighted))
        if line is not None and line < self.scroll_offset.y:
            self.scroll_to(y=line, animate=False, immediate=True)

    def _headed(self, index: int | None) -> int | None:
        """The first of the headings right above ``index`` (itself, if there are none)."""
        while index and self._heading(self.get_option_at_index(index - 1)):
            index -= 1
        return index

    def _heading(self, option: Option) -> bool:
        """A heading (or the gap above one), which comes into view with what's under it."""
        return option.disabled

    def render_line(self, y: int) -> Strip:
        """A line, with any text in about the cursor's own color (a PR's number, in the
        theme's primary) in the cursor's text color instead, so it doesn't vanish."""
        strip = super().render_line(y)
        if not any(_hidden(segment.style) for segment in strip):
            return strip
        cursor = self.get_visual_style("option-list--option", "option-list--option-highlighted")
        legible = Style(color=cursor.rich_style.color)
        return Strip(
            [
                Segment(text, style + legible, control) if _hidden(style) else segment
                for segment in strip
                for text, style, control in [segment]
            ],
            strip.cell_length,
        )


def _hidden(style: Style | None) -> bool:
    """Text about the color of what's behind it."""
    if not style or not style.color or not style.bgcolor:
        return False
    return _close(style.color, style.bgcolor)


def _close(one: Color, other: Color) -> bool:
    if one.triplet is None or other.triplet is None:  # the terminal's colors: as it has them
        return one == other
    return sum((a - b) ** 2 for a, b in zip(one.triplet, other.triplet, strict=True)) < 40**2


class PRList(GroupedList):
    """The PR list, which can redraw one row without rebuilding the rest.

    ``replace_option_prompt`` lays out every row again: fine once, but a spinning
    mark redraws several times a second (300 PRs: most of a CPU).
    """

    # On a group's heading, tab folds or opens it; on a PR, tab goes to the PR's pane.
    BINDINGS = [
        KEYS,
        *pane_keys(
            ["search", "review", "skip", "mark", "approve", "dismiss", "merge", "diff", "zoom"]
            + ["shell", "open_claude"]
        ),
        Binding("tab", "repo('toggle_group')", "Fold/open"),  # first, where it applies
        *pane_keys(["switch_pane"], switch_pane="PR"),
    ]

    @property
    def _repo(self) -> "RepoView":
        return cast("PurrApp", self.app).main.repo

    async def action_repo(self, action: str) -> None:
        await self._repo.run_action(action)

    def _heading(self, option: Option) -> bool:
        return option.disabled or bool(option.id and option.id.startswith(HEADING))

    async def _on_click(self, event: events.Click) -> None:
        """A click on a PR puts the cursor on it and leaves you in the list (enter is what
        goes to its prompt). A click on a heading folds or opens it, as enter does."""
        event.prevent_default()  # not OptionList's: it selects what's clicked, as enter
        clicked = event.style.meta.get("option")
        if clicked is None or self.get_option_at_index(clicked).disabled:
            return
        self.highlighted = clicked
        if self._heading(self.get_option_at_index(clicked)):
            self.action_select()

    def check_action(self, action: str, parameters: tuple) -> bool:
        """On a heading, tab folds or opens it (shift+tab's the other pane still, through
        the repo view's keys); elsewhere tab's the other pane, as everywhere."""
        if parameters == ("toggle_group",):
            return self._repo.on_heading()
        if parameters == ("switch_pane",):
            return not self._repo.on_heading()
        if parameters == ("skip",):
            return self._repo.on_up_next()
        if parameters == ("approve",):
            return bool(self._repo.a_does())
        return True

    def show_options(self, options: list[Option]) -> bool:
        """Show ``options``. The same rows as now, in the same order (a poll that changed
        little): only those that look different are drawn again, and the cursor and the
        scroll stay put. Else the list is built again. Returns whether it was."""
        if not self._same_rows(options):
            self.set_options(options)
            return True
        for new, old in zip(options, self.options, strict=True):
            if new.id and looks(new.prompt) != looks(old.prompt):
                self.redraw_option(new.id, new.prompt)
        return False

    def _same_rows(self, options: list[Option]) -> bool:
        """The same rows as shown: the same ids in the same order, and those with none (a
        gap, a line, the column headings) the same to look at, since only rows with an id
        can be drawn again on their own."""
        if len(options) != self.option_count:
            return False
        return all(
            new.id == old.id
            and new.disabled == old.disabled
            and (new.id is not None or looks(new.prompt) == looks(old.prompt))
            for new, old in zip(options, self.options, strict=True)
        )

    def redraw_option(self, option_id: str, prompt: Row) -> None:
        """A new look for a row of the same height."""
        try:
            option = self.get_option(option_id)
            option._set_prompt(prompt)
            cache = self._option_render_cache
            for key in [key for key in cache.keys() if key[0] is option]:  # noqa: SIM118 (no __iter__)
                cache.discard(key)
            line = self._line_cache.index_to_line.get(self.get_option_index(option_id))
        except AttributeError:  # Textual's insides moved: the slow way, still right
            self.replace_option_prompt(option_id, prompt)
            return
        self.refresh_line(line) if line is not None else self.refresh()


def group(pr: PR) -> str:
    """Where a PR goes in the list: done, once merged or closed (whatever waited on you);
    else its review state, or:

    - Done, "to merge" if you approved it as it is (a reviewer did, if it's yours):
      merging's next (m), by you or not.
    - Done, "waiting" if it's someone else's turn: you requested changes on it as it is
      (its author's; new commits or a reply bring it back to you), or it's yours and not
      approved as it is (its reviewers').
    - Not reviewed, "requested" if it asks for your review, "others" if someone else took
      it.
    """
    if pr.gh_state != GHState.OPEN:
        return PRState.DONE
    if pr.state == PRState.DONE and _as_it_is(pr, ActionKind.APPROVE):
        return TO_MERGE
    if pr.state == PRState.DONE and (pr.authored or _as_it_is(pr, ActionKind.REQUEST_CHANGES)):
        return WAITING
    if pr.state == PRState.NOT_REVIEWED and pr.requested_from_me and not pr.assigned_to_me:
        return REQUESTED
    if pr.state == PRState.NOT_REVIEWED and pr.others_on_it:
        return OTHERS
    return pr.state


def waiting_on(pr: PR) -> str:
    """Whose turn it is, for a PR in Waiting."""
    return "on review" if pr.authored else "on author"


def _as_it_is(pr: PR, kind: ActionKind) -> bool:
    """Its verdict (yours; on your own PR, its reviewers') is ``kind``, on its head."""
    return pr.verdict == Verdict(kind, pr.head_sha)


def _assignees(pr: PR) -> Text:
    """'you', 'alice', 'you +1' (your login is among ``assignees`` when it's yours)."""
    if pr.assigned_to_me:
        first, rest = Text("you", style="magenta"), max(len(pr.assignees) - 1, 0)
    elif pr.assignees:
        first, rest = Text(pr.assignees[0], style="cyan"), len(pr.assignees) - 1
    else:
        return Text("")
    return first.append(f" +{rest}", style="dim") if rest else first


GAP = 3  # spaces between the number, title, assignees and author


def _row(*cells: Text, number_width: int) -> Row:
    """A PR list row: mark, number, title, assignees, author, opened (on the right edge).

    ``number_width`` is the widest PR number's in the list (``#6934`` is 5). The title
    takes what the others leave.
    """
    columns = [
        Column(1, 1),
        Column(number_width, GAP),
        Column(None, GAP),
        Column(len("ASSIGNED"), GAP),
        Column(14, 1),
        Column(6, 1, "right"),  # the last gap keeps the date off the scrollbar
    ]
    return Row(cells, columns)


def matches(pr: PR, search: str) -> bool:
    """Whether every word searched for is in the PR's number, title, author or assignees."""
    text = f"#{pr.number} {pr.title} {pr.author} {' '.join(pr.assignees)}".lower()
    return all(word in text for word in search.lower().split())


def pr_columns(number_width: int) -> Row:
    """The PR list's column headings."""
    headings = ("", "#", "TITLE", "ASSIGNED", "AUTHOR", "OPENED")
    return _row(*(Text(h, style="dim") for h in headings), number_width=number_width)


def blank(lines: int) -> list[Option]:
    """Empty lines in a list, which the cursor skips."""
    return [Option(" ", disabled=True) for _ in range(lines)]


def separated(rows: list[Option]) -> list[Option]:
    """Rows with a thin line between one and the next, so the list isn't crowded."""
    out: list[Option] = []
    for row in rows:
        out += [_line(), row] if out else [row]
    return out


def _line() -> Option:
    return Option(Line("─", "dim"), disabled=True)


GROUP_GAP = 2  # empty lines between groups: after a group's last row, more than between rows
HEADING = "group:"  # a group heading's id: "group:done"


class PRGroup(NamedTuple):
    """A group in the PR list: its key (see ``group``), title, colour and listed PRs."""

    key: str
    title: Text
    style: str
    prs: list[PR]


def heading(pr_group: PRGroup, *, folded: bool) -> Option:
    """A group's heading: ▾ (▸ when folded), its title, and a line in its colour to the edge.

    It takes the cursor, like a file in the diff, for tab to fold or open it.
    """
    title = Text("▸ " if folded else "▾ ", style=pr_group.style) + pr_group.title
    return Option(titled_line(title, pr_group.style), id=f"{HEADING}{pr_group.key}")


def titled_line(title: Text, style: str) -> Line:
    """A heading in a list: its title, then a double line in its colour to the edge (the
    rows between have a thin one)."""
    return Line("═", style, title)


def pr_row(pr: PR, mark: Text, *, unread: bool, number_width: int, note: str = "") -> Row:
    """A PR in the list: its mark, number, title (and ``note``, dim, after it: why it's up
    next), assignees, author and age."""
    # Something happened since you last looked: like unread mail.
    title = Text(pr.title, style=f"bold {palette().name}" if unread else palette().name)
    if note:
        title.append(f"  {note}", style="dim")
    return _row(
        mark,
        Text(f"#{pr.number}", style=number_style()),
        title,
        _assignees(pr),
        Text(pr.author),
        Text(short_age(pr.created_at)),
        number_width=number_width,
    )
