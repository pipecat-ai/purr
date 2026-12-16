"""A repo's page: its PRs on the left (or a PR's diff), the selected PR's session on
the right."""

import asyncio
import time
from functools import partial

from rich.text import Text
from textual import on, work
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.timer import Timer
from textual.widget import Widget
from textual.widgets import Input, OptionList
from textual.widgets.option_list import Option

from purr.groups import GROUPS, TO_MERGE, UP_NEXT, WAITING, listed_group, waiting_on
from purr.messages import FetchDetails, GetDiff, SkipUpNext
from purr.models import PR, GHState, PRState, UpNext
from purr.tui.chat import RepoChat
from purr.tui.diffview import DiffPane
from purr.tui.editing import EmacsInput
from purr.tui.keys import REPO_KEYS
from purr.tui.lists import (
    DONE_SHOWN,
    GROUP_GAP,
    HEADING,
    ICONS,
    STYLES,
    PRGroup,
    PRList,
    blank,
    heading,
    matches,
    pr_columns,
    pr_row,
    separated,
)
from purr.tui.merge_box import settling
from purr.tui.pr_keys import PRKeys
from purr.tui.prompt import PromptArea
from purr.tui.rows import Row
from purr.tui.session import PRSession, needs_you_for, outcome_mark
from purr.tui.theme import palette
from purr.tui.working import FRAME_SECONDS, FRAMES

NEARBY = 10  # PRs below the cursor whose details are fetched ahead
# Seconds on a PR before its news isn't news: passing by with the cursor doesn't count.
SEEN_AFTER = 2.0
PANE_EVERY = 0.1  # seconds: how often the PR's pane catches up with a cursor moving fast


class SearchBox(EmacsInput):
    """The PR list's search: enter or esc goes back to the list, the search kept."""

    BINDINGS = [
        Binding("enter", "submit", "Done"),
        Binding("escape", "leave", "Back"),
    ]

    async def action_leave(self) -> None:
        await self.action_submit()  # as enter (its own action, for the footer to show)


class RepoView(PRKeys):
    """A repo: its PRs grouped by state on the left, the selected PR's session on the right.

    One instance serves every repo; it remembers the selected PR per repo. What its keys
    do to a PR (review, approve, merge…) is in PRKeys.
    """

    # Its keys work from either pane; each pane binds the ones it shows first (pane_keys).
    BINDINGS = [
        # esc, a step back at a time: zoomed, both panes again (in the PR's pane, it stops
        # the agent at work first, unless zoomed: see PRSession); then the marks go, what
        # the chat found (every PR again), the search, and it's home.
        Binding("escape", "unzoom", "Zoom out"),
        Binding("escape,ctrl+g", "unmark", "Unmark"),  # while PRs are marked
        Binding("escape", "show_all", "Show all"),  # while it lists what the chat found
        Binding("escape", "clear_search", "Clear search"),  # while there's a search
        Binding("escape", "back", "Home"),
        *REPO_KEYS.values(),
    ]

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.repo: str | None = None
        self._all: list[PR] = []  # the repo's open PRs, as stored
        self._prs: dict[str, PR] = {}  # the ones listed (matching the search), in list order
        self._number_width = 5  # the widest "#6934" in the list
        self._search = ""
        self._searches: dict[str, str] = {}  # repo -> its search, kept until you clear it
        self._found: dict[str, set[str]] = {}  # repo -> the PRs its chat found, listed alone
        self._selected: dict[str, str] = {}  # repo -> highlighted PR
        self._marked: set[str] = set()
        self._outcomes: dict = {}  # PRRef -> what its latest review found
        # What the repo's PRs wait on you for, besides their sessions' questions.
        self._proposed: dict = {}  # PRRef -> what the agent proposes (ActionKind)
        self._drafted: set = set()  # PRRefs with comments of yours not posted
        self._failed: set = set()  # PRRefs whose latest review failed
        self._up_next: dict[str, UpNext] = {}  # what's up next in the repo, by PR
        self._listed: str | None = None  # the repo whose PRs the list has
        self.looking = False  # its first sync's under way: no PRs yet doesn't mean none
        self._folded: dict[str, set[str]] = {}  # repo -> its groups folded (tab)
        self._looking_at: Timer | None = None  # the cursor on a PR: seen, unless it moves

    def compose(self) -> ComposeResult:
        with Horizontal(id="main"):
            with Vertical(id="left"):  # the list, and the repo chat under it
                with Vertical(id="prs-pane"):
                    yield SearchBox(id="search", placeholder="Search: number, title, author…")
                    yield PRList(id="prs")
                yield RepoChat(id="repo-chat")
            yield DiffPane(id="diff-pane")  # in the list's place, while it's shown (d)
            yield PRSession(id="session")

    def on_mount(self) -> None:
        self.query_one("#prs-pane").border_title = "PRs"
        self.query_one("#search").display = False
        self.query_one(DiffPane).display = False
        self._left = "list"  # what's on the left: the PR list, or a PR's diff
        self._zoomed_from_left = False  # z on the PR's pane was pressed from the left one
        self._before_diff: Widget | None = None  # what had the focus when the diff opened
        self._pane_shown_at = 0.0  # when the PR's pane last caught up with the cursor
        # PRs something works on (see _working): their mark spins, like the PR pane's line.
        self._spinning: set[str] = set()
        self._frame = 0
        self._spinner = self.set_interval(FRAME_SECONDS, self._spin, pause=True)

    def focus_main(self) -> None:
        self.query_one(PRList).focus()

    def _key(self) -> tuple:
        return (self.repo, self.purr_app.data_version)

    @property
    def chat(self) -> RepoChat:
        return self.query_one(RepoChat)

    async def show(self, repo: str) -> None:
        if repo != self.repo:
            self.repo = repo
            self._set_search(self._searches.get(repo, ""))
            self.session.clear()  # not the last repo's PR while this one's loads
            self.run_worker(self.chat.show(repo), group="chat", exclusive=True)
        await self.refresh_if_stale()

    async def reload(self) -> None:
        if not self.repo:
            return
        await super().reload()
        store = self.purr_app.purr.store
        self._all = await store.list_prs(repo=self.repo)  # merged and closed ones: done
        self._outcomes = await store.outcomes(self.repo)
        self._proposed = await store.proposed(self.repo)
        self._drafted = await store.drafted(self.repo)
        self._failed = await store.failed(self.repo)
        watched = await store.get_repo(self.repo)
        self.looking = watched is not None and watched.synced_at is None
        self._up_next = {str(pick.pr): pick for pick in await store.up_next(self.repo)}
        if not self.still_here():
            return  # Purr quit while the store answered
        self._number_width = max((len(f"#{pr.number}") for pr in self._all), default=5)
        self._list()

    def _list(self, at: str | None = None) -> None:
        """Draw the list: the PRs matching the search, grouped; the cursor ``at`` an option
        (by id), or else on the selected PR (or its folded group), or else the first PR."""
        prs = [pr for pr in self._all if self._listed_now(pr)]
        groups = self._groups(prs)
        folded = self._folded_now()
        self._prs = {str(pr.ref): pr for g in groups if g.key not in folded for pr in g.prs}
        self._spinning = {str(pr.ref) for pr in prs if self._working(str(pr.ref))}
        self._marked &= {str(pr.ref) for pr in self._all}
        self._spinner.resume() if self._spinning else self._spinner.pause()
        self._title()
        if prs:
            options = self._options(groups)
        elif self._all:
            options = [Option(Text(f"No PRs match “{self._search}”.", style="dim"), disabled=True)]
        else:
            options = [Option(Text(self._none_yet(), style="dim"), disabled=True)]

        option_list = self.query_one(PRList)
        # Where you'd scrolled to (the wheel, say), for this repo's list drawn again.
        scrolled = option_list.scroll_offset.y if self._listed == self.repo else None
        self._listed = self.repo
        rebuilt = option_list.show_options(options)
        selected = self._selected.get(self.repo)
        if not at:  # the selected PR, or the heading of the group it's folded away in
            at = selected if selected in self._prs else self._fold_of(selected)
        if at:
            option_list.highlighted = option_list.get_option_index(at)
            if rebuilt and scrolled is not None:
                option_list.scroll_to(y=scrolled, animate=False, immediate=True)  # stays put
        else:
            pr = next((i for i, o in enumerate(options) if o.id in self._prs), None)
            first = next((i for i, o in enumerate(options) if not o.disabled), None)
            option_list.highlighted = first if pr is None else pr
        self._show_highlighted()

    def _listed_now(self, pr: PR) -> bool:
        """It matches the search, and it's one the chat found, if it found some."""
        found = self._found.get(self.repo or "")
        return matches(pr, self._search) and (not found or str(pr.ref) in found)

    def _narrowed(self) -> bool:
        """Some PRs are left out (a search, or what the chat found): every group open."""
        return bool(self._search or self._found.get(self.repo or ""))

    def _title(self) -> None:
        """The list's title: what the chat found, when it lists that alone."""
        found = self._found.get(self.repo or "")
        note = f" · {len(found)} found by the chat · esc shows all" if found else ""
        self.query_one("#prs-pane").border_title = f"PRs{note}"

    def show_found(self, repo: str, numbers: list[int], *, mark: bool) -> None:
        """The repo chat found these PRs: the list has them alone (none: every PR again),
        marked if ``mark``, for r to review them all."""
        found = {f"{repo}#{number}" for number in numbers}
        self._found[repo] = found
        if repo != self.repo:
            return  # another repo's: listed so when you're back there
        if mark:
            self._marked |= found
        self._list()
        self.refresh_bindings()  # esc: every PR again

    def action_show_all(self) -> None:
        """esc with what the chat found listed: every PR again."""
        self._found.pop(self.repo or "", None)
        self._list()
        self.refresh_bindings()

    def _none_yet(self) -> str:
        """Why the list's empty: no PRs open in the repo, or none found so far."""
        if self.looking:
            return f"Looking for PRs in {self.repo}…"
        return f"No open PRs in {self.repo}."

    def _groups(self, prs: list[PR]) -> list[PRGroup]:
        """The PRs in their groups; empty groups left out."""
        by_group: dict[str, list[PR]] = {}
        for pr in prs:
            by_group.setdefault(self._group(pr), []).append(pr)
        groups = []
        for key, icon, label, style in GROUPS:
            if not (members := by_group.get(key)):
                continue
            if key == UP_NEXT:  # best first
                members.sort(key=lambda pr: self._up_next[str(pr.ref)].rank)
            title = Text(f"{icon} {label} ({len(members)})", style=style)
            if key == PRState.DONE:
                members, note = self._latest_done(members)
                title.append(note, style="dim")
            groups.append(PRGroup(key, title, style, members))
        return groups

    def _group(self, pr: PR) -> str:
        """Its group in the list: up next, if it's in the pool and the lead picked it."""
        return listed_group(pr, set(self._up_next))

    def _latest_done(self, done: list[PR]) -> tuple[list[PR], str]:
        """Done PRs, latest first: only the latest few, unless searching, and a note saying so."""
        done = sorted(done, key=lambda pr: pr.state_at or "", reverse=True)
        if len(done) <= DONE_SHOWN or self._narrowed():
            return done, ""
        # An older one you went to (an alert, ctrl+p) shows too.
        chosen = self._selected.get(self.repo)
        latest = [pr for i, pr in enumerate(done) if i < DONE_SHOWN or str(pr.ref) == chosen]
        return latest, f"  the latest {DONE_SHOWN}; / finds the others"

    def _options(self, groups: list[PRGroup]) -> list[Option]:
        """The column headings, then each group's heading and its PRs (unless it's folded),
        a thin line between PRs."""
        options = [Option(pr_columns(self._number_width), disabled=True)]
        folded = self._folded_now()
        for pr_group in groups:
            if len(options) > 1:
                options += blank(GROUP_GAP)
            shut = pr_group.key in folded
            options.append(heading(pr_group, folded=shut))
            if not shut:
                options += separated(
                    [Option(self._prompt(pr), id=str(pr.ref)) for pr in pr_group.prs]
                )
        return options

    def _working(self, key: str) -> bool:
        """Its agent's at work, Purr's doing what you asked for on it (a push, a merge), or
        its merge box waits on GitHub (see settling), shown or not."""
        state = self.purr_app.sessions.get(key)
        return bool(state and (state.working or state.doing or settling(state.merge)))

    def working_changed(self) -> None:
        """Some review started or stopped working, or what you asked for on a PR got going
        or is done: start or stop its spinning mark."""
        if not self.repo:
            return
        self.refresh_bindings()  # in the PR's pane, esc stops the agent, or doesn't
        spinning = {key for key in self._prs if self._working(key)}
        changed, self._spinning = spinning ^ self._spinning, spinning
        self._redraw(changed)
        self._spinner.resume() if spinning else self._spinner.pause()

    def _spin(self) -> None:
        self._frame += 1
        self._redraw(self._spinning)

    def _redraw(self, keys: set[str]) -> None:
        """These PRs' rows again, those in the list."""
        prs = self.query_one(PRList)
        for key in keys & self._prs.keys():
            prs.redraw_option(key, self._prompt(self._prs[key]))

    def _prompt(self, pr: PR) -> Row:
        unread = str(pr.ref) in self.purr_app.alerts
        return pr_row(
            pr,
            self._mark(pr),
            unread=unread,
            number_width=self._number_width,
            note=self._note(pr),
        )

    def _note(self, pr: PR) -> str:
        """Dim, after its title: why it's up next, or what it needs you for."""
        key = str(pr.ref)
        listed = self._group(pr)
        if listed == UP_NEXT:
            return self._up_next[key].why
        if pr.gh_state == GHState.CLOSED:
            return "closed"  # not merged
        if listed == WAITING:
            return waiting_on(pr)
        if listed != PRState.NEEDS_YOU:
            return ""
        state = self.purr_app.sessions.get(key)
        return needs_you_for(
            pr,
            state.ask if state else None,
            self._proposed.get(pr.ref),
            drafted=pr.ref in self._drafted,
            failed=pr.ref in self._failed,
        )

    def _mark(self, pr: PR) -> Text:
        """Marked; something at work on it (spinning: see _working); needing you (⚠, or ✗ if
        its review failed: the note says what for); what its review found; or its group's."""
        if str(pr.ref) in self._marked:
            return Text("▪", style="bold magenta")
        if str(pr.ref) in self._spinning:
            return Text(FRAMES[self._frame % len(FRAMES)], style=f"bold {palette().working}")
        key = self._group(pr)
        if key == PRState.NEEDS_YOU and pr.ref in self._failed and not pr.replies:
            return Text("✗", style="bold red")
        if key == PRState.NEEDS_YOU:
            return Text(ICONS[PRState.NEEDS_YOU], style="bold yellow")
        if key in (TO_MERGE, WAITING, PRState.DONE):  # the group says it all: what the
            return Text(ICONS[key], style=STYLES[key])  # review found is behind it now
        outcome = self._outcomes.get(pr.ref) if pr.state != PRState.REVIEWING else None
        return outcome_mark(outcome) if outcome else Text(ICONS[key])

    def selected_pr(self) -> PR | None:
        option = self.query_one(PRList).highlighted_option
        return self._prs.get(option.id) if option and option.id else None

    def next_for_you(self, done: PR) -> tuple[PR, str] | None:
        """What's next once you're done with ``done`` (merged it, requested changes): the
        first PR to merge, else the first that needs you, as listed; and which it is."""
        shown = [pr for pr in self._all if pr.ref != done.ref and matches(pr, self._search)]
        groups = {group.key: group.prs for group in self._groups(shown)}
        for key, why in ((TO_MERGE, "to merge"), (PRState.NEEDS_YOU, "needs you")):
            if groups.get(key):
                return groups[key][0], why
        return None

    def select(self, pr: str, *, repo: str) -> None:
        """Select a PR, now if its repo is showing, or when it next is."""
        self._selected[repo] = pr
        if repo != self.repo:
            return
        if pr in self._prs:
            option_list = self.query_one(PRList)
            option_list.highlighted = option_list.get_option_index(pr)
        elif listed := next((p for p in self._all if str(p.ref) == pr), None):
            self._folded.get(repo, set()).discard(self._group(listed))  # its group opens
            self._list()  # or an older done one: listed now that it's selected

    @on(OptionList.OptionHighlighted, "#prs")
    def _show_highlighted(self) -> None:
        self.refresh_bindings()  # tab: fold or open on a heading, the PR's pane on a PR
        pr = self.selected_pr()
        if pr and self.diff_shown and self.diff.pr and pr.ref != self.diff.pr.ref:
            self.close_diff()  # another PR (an alert, ctrl+p): the list, to see where
        if pr and self.repo:
            self._selected[self.repo] = str(pr.ref)
            self._look_at(pr)
            # A callable, not a coroutine: when moving fast, a run cancelled before
            # it starts must not leave a coroutine behind.
            self.run_worker(partial(self._show_in_pane, pr), exclusive=True, group="session")
            self._load_details(pr)

    async def _show_in_pane(self, pr: PR) -> None:
        """The PR in its pane: at once, but no more often than every PANE_EVERY while the
        cursor moves fast (a key held down), each time where it's got to. Showing a PR lays
        out the whole screen (its transcript and header are new), as long as moving the
        cursor itself takes. A move meanwhile cancels this one (the workers' group)."""
        wait = self._pane_shown_at + PANE_EVERY - time.monotonic()
        if wait > 0:
            await asyncio.sleep(wait)
            if not self.still_here():
                return  # Purr quit meanwhile: the pane may be gone already
        self._pane_shown_at = time.monotonic()
        await self.session.show(pr)

    @work(exclusive=True, group="details")
    async def _load_details(self, pr: PR) -> None:
        """Fetch the PR's details if needed, then those of the PRs below it."""
        await asyncio.sleep(0.15)  # let the cursor settle when moving fast
        order = list(self._prs)
        index = order.index(str(pr.ref)) if str(pr.ref) in order else 0
        nearby = [self._prs[ref] for ref in order[index + 1 : index + 1 + NEARBY]]
        # The PR on its own (it's the one being waited for) and the rest at once;
        # its diff too, so d opens at once.
        cache = self.purr_app.details
        batches = [cache.claim(batch) for batch in ([pr], nearby)]
        fetches = [self._fetch_details(batch) for batch in batches if batch]
        fetches += [self._fetch_diff(p) for p in cache.claim_diffs([pr])]
        if fetches:
            # Shielded: once asked, the answers are worth keeping even if the
            # cursor has moved on.
            await asyncio.shield(asyncio.gather(*fetches))

    async def refresh_details(self, pr: PR) -> None:
        """A PR's details read again (what's said on it changed: you wrote there)."""
        await self._fetch_details([pr])

    async def _fetch_details(self, prs: list[PR]) -> None:
        try:
            request = FetchDetails(prs=[pr.ref for pr in prs])
            fetched, error = (await self.purr_app.bus.request(request)).details, None
        except Exception as e:  # never let a background fetch take the UI down
            fetched, error = {}, str(e) or type(e).__name__
        if not self.app.is_running:
            return  # Purr quit meanwhile: the PR's pane is gone
        for pr in prs:
            state = self.session.state(pr)
            changed = self.purr_app.details.put(pr, fetched.get(str(pr.ref)))
            changed = changed or state.details_error != error
            state.details_error = error
            if changed and self.session.shows(pr.ref):
                await self.session.details_changed()

    async def _fetch_diff(self, pr: PR) -> str | None:
        """Fetch the PR's diff into the cache; why not, if it couldn't be."""
        try:
            diff = await self.purr_app.bus.request(GetDiff(pr=pr.ref))
        except Exception as e:  # never let a background fetch take the UI down
            self.purr_app.details.put_diff(pr, None)
            return str(e) or type(e).__name__
        self.purr_app.details.put_diff(pr, diff)
        return None

    def check_action(self, action: str, parameters: tuple) -> bool | None:
        if action == "open":
            return bool(self.selected_pr() or self.session.pr)
        if action in ("search", "move", "mark") and self.diff_shown:  # the list's away
            return False
        if action == "unzoom":
            return self.zoomed
        if action == "zoom" and self.diff_shown and not self.session.has_focus_within:
            return False  # the diff: as wide as it needs, the PR's pane beside it
        if action == "unmark":  # esc: the marks go first, then the search, then home
            return bool(self._marked) and not self.diff_shown
        if action == "clear_search":
            return bool(self._search) and not self.diff_shown
        if action == "show_all":
            return bool(self._found.get(self.repo or "")) and not self.diff_shown
        if action == "chat":  # from the list or the PR's pane, not the diff
            return not self.diff_shown and not isinstance(self.app.focused, PromptArea)
        if action == "search":  # while typing (the PR's prompt, the chat's), / is a slash
            return not isinstance(self.app.focused, PromptArea)
        if action == "skip":
            return self.on_up_next()
        if action == "approve":
            return bool(self.a_does())
        return True

    def a_does(self) -> str:
        """What a does to the selected PR now, as its key says it ("" for nothing)."""
        pr = self.selected_pr()
        if pr is None or pr.gh_state != GHState.OPEN:
            return ""  # merged or closed: nothing to post
        state = self.purr_app.sessions.get(str(pr.ref))
        return state.a_does() if state else ""

    def on_up_next(self) -> bool:
        """Whether the selected PR is up next (s skips it)."""
        pr = self.selected_pr()
        return bool(pr) and self._group(pr) == UP_NEXT

    @work(group="keys")
    async def action_skip(self) -> None:
        """Not for you (s): out of Up next for good, the cursor on the next PR; the lead's
        told, and picks another."""
        if not (pr := self.selected_pr()) or not self.on_up_next():
            return
        listed = list(self._prs)
        after = listed[listed.index(str(pr.ref)) + 1 :]
        self._up_next.pop(str(pr.ref), None)
        self._list(at=after[0] if after else None)
        await self.purr_app.try_request(SkipUpNext(pr=pr.ref))

    def action_open(self) -> None:
        """The PR on GitHub, in your browser (o): the selected one, or the one shown."""
        if pr := self.selected_pr() or self.session.pr:
            self.purr_app.browse(pr.url, f"#{pr.number}")

    @on(OptionList.OptionSelected)
    def _ask(self, event: OptionList.OptionSelected) -> None:
        """enter on a PR: straight to its prompt, to ask the agent about it. On a group's
        heading (or a click on it): it folds or opens."""
        if self.selected_pr():
            self.session.focus_prompt()
        elif event.option_list.id == "prs":
            self.action_toggle_group()

    def _look_at(self, pr: PR) -> None:
        """Its news stays news while the cursor only passes by: seen after SEEN_AFTER on
        it, or once you do something with it (see seen_now)."""
        if self._looking_at:
            self._looking_at.stop()
        key = str(pr.ref)
        self._looking_at = self.set_timer(SEEN_AFTER, lambda: self.purr_app.seen(key))

    def seen_now(self) -> None:
        """You did something with the PR (one of its keys, its pane focused): not news."""
        if self._looking_at:
            self._looking_at.stop()
        if pr := self.selected_pr():
            self.purr_app.seen(str(pr.ref))

    def action_switch_pane(self) -> None:
        """From the list (or its search, the repo chat, or the diff) to the PR's pane, and
        back to the list (or the diff)."""
        if not self.session.has_focus_within:
            if self.session.pr:  # the selected PR, or the last one (on a heading)
                self.session.focus_transcript()
        elif self._left_pane.display:  # not while the PR's pane is zoomed
            self._focus_left()

    def action_chat(self) -> None:
        """g: to the repo chat's prompt (zoomed, both panes again first)."""
        if not self.diff_shown and not self._left_pane.display:
            self.action_zoom()
        if not self.diff_shown:
            self.chat.focus_prompt()

    # -- Search ---------------------------------------------------------------------

    def _set_search(self, text: str) -> None:
        search = self.query_one("#search", Input)
        self._search = text
        if self.repo:
            self._searches[self.repo] = text
        if search.value != text:
            search.value = text
        search.display = bool(text) or search.has_focus
        self.refresh_bindings()  # esc: clear the search, or home

    @on(Input.Submitted, "#search")
    def _leave_search(self) -> None:
        """Back to the list. The search stays, shown above it, until you clear it."""
        self._set_search(self._search.strip())
        self.query_one("#search").display = bool(self._search)
        self.query_one(PRList).focus()

    def action_search(self) -> None:
        search = self.query_one("#search", Input)
        search.display = True
        search.focus()

    @on(Input.Changed, "#search")
    def _searching(self, event: Input.Changed) -> None:
        self._set_search(event.value)
        self._list()

    def action_clear_search(self) -> None:
        """esc with a search on, from the list or the PR's pane: it goes, and the list
        has every PR again, the cursor on the one it was on. esc again goes home."""
        self._set_search("")
        self._list()

    async def action_back(self) -> None:
        """Home, from the list or the PR's pane (tab goes between them).

        From the search box, back to the list (the search stays, shown above it; esc
        clears it); from the prompt, back to the PR's pane (see PRSession): esc again goes
        home. Anything half-typed in the prompt is there when you're back.
        """
        if self.diff_shown:
            self.close_diff()  # back to the list; esc again goes home
            return
        if self.query_one("#search").has_focus:
            self._leave_search()  # back to the list, the search kept; esc again goes home
            return
        if not self.query_one("#left").display:
            self.action_zoom()  # both panes again, for next time
        self.query_one(PRList).focus()
        await self.purr_app.action_home()

    # -- Folding --------------------------------------------------------------------

    def _folded_now(self) -> set[str]:
        """The groups folded in this repo; none while searching, so every match shows."""
        return set() if self._narrowed() or not self.repo else self._folded.get(self.repo, set())

    def _fold_of(self, ref: str | None) -> str | None:
        """The heading of the folded group a PR is in, if it is in one."""
        pr = next((pr for pr in self._all if str(pr.ref) == ref), None)
        key = self._group(pr) if pr else None
        return f"{HEADING}{key}" if key and key in self._folded_now() else None

    def on_heading(self) -> bool:
        """Whether the cursor's on a group's heading, to fold or open (not while searching:
        every match shows)."""
        return self._heading_here() is not None and not self._narrowed()

    def _heading_here(self) -> str | None:
        option = self.query_one(PRList).highlighted_option
        return option.id if option and option.id and option.id.startswith(HEADING) else None

    def action_toggle_group(self) -> None:
        """tab (or enter, or a click) on a group's heading folds or opens it."""
        heading_id = self._heading_here()
        if not (heading_id and self.repo and self.on_heading()):
            return
        self._folded.setdefault(self.repo, set()).symmetric_difference_update(
            {heading_id.removeprefix(HEADING)}
        )
        self._list(at=heading_id)  # the cursor stays on it

    # -- Moving and marking --------------------------------------------------------

    def action_move(self, delta: int) -> None:
        """The next or previous PR, from either pane, over the groups' headings."""
        option_list = self.query_one(PRList)
        if (here := option_list.highlighted) is None:
            return
        ids = [option.id for option in option_list.options]
        ahead = range(here + delta, len(ids) if delta > 0 else -1, delta)
        found = next((i for i in ahead if ids[i] in self._prs), None)
        if found is not None:
            option_list.highlighted = found

    def action_unmark(self) -> None:
        """esc (or ctrl+g) with PRs marked: none are."""
        self._marked.clear()
        self._list()  # and the keys again

    def action_mark(self) -> None:
        pr = self.selected_pr()
        if not pr:
            return
        self._marked ^= {str(pr.ref)}
        self.refresh_bindings()  # esc: unmark, while some are
        self._redraw({str(pr.ref)})
        self.query_one(PRList).action_cursor_down()  # it stops at the last PR

    # -- The diff, in the list's place --------------------------------------------------

    @property
    def diff(self) -> DiffPane:
        return self.query_one(DiffPane)

    @property
    def diff_shown(self) -> bool:
        """The diff's in the list's place (zoomed away, maybe)."""
        return self._left == "diff"

    def _focus_left(self) -> None:
        self.diff.view.focus() if self.diff_shown else self.query_one(PRList).focus()

    async def action_diff(self) -> None:
        """The PR's diff in the list's place, to read line by line, ask about and comment
        on, the PR's conversation beside it (see DiffPane.fit): d or esc closes it, back to
        where you were. D: the whole diff in your pager."""
        if self.diff_shown:
            self.close_diff()
            return
        pr = self.selected_pr()
        if not pr:
            return
        self.diff.getting(pr)  # at once, a line moving till the diff's in
        self._before_diff = self.app.focused  # the list, or the PR's pane
        self._left = "diff"
        self.query_one("#left").display = False
        self.diff.display = self.session.display = True
        self.diff.fit()
        self.diff.view.focus()
        self.refresh_bindings()
        self.run_worker(self._show_diff(pr), group="diff-open", exclusive=True)

    async def _show_diff(self, pr: PR) -> None:
        """The PR's diff, fetched if it isn't yet, in the pane opened for it: unless it's
        closed by then, or shows another PR's. If it can't be had, the pane closes."""
        error = await self._fetch_diff(pr) if self.purr_app.details.diff(pr) is None else None
        if not (pane := self._showing(pr)):
            return
        if (diff := self.purr_app.details.diff(pr)) is None:
            self.close_diff()
            why = f" ({error})" if error else ""
            message = f"Couldn't get the diff{why}. D opens it in your pager."
            self.notify(message, severity="warning")
            return
        await pane.show(pr, diff)

    def _showing(self, pr: PR) -> DiffPane | None:
        """The diff's pane, if it's still there for ``pr``'s diff: not closed, nor showing
        another PR's, nor gone with Purr quitting (a fetch can outlast it)."""
        pane = next(iter(self.query(DiffPane)), None)
        if pane and self.diff_shown and pane.pr and pane.pr.ref == pr.ref:
            return pane
        return None

    @on(DiffPane.Closed)
    def close_diff(self) -> None:
        """The list and the PR's pane again, in place of the diff, the focus back where it
        was when the diff opened (the list, or the PR's pane)."""
        self._left = "list"
        self.diff.loaded()
        self.diff.display = False
        self.session.display = True
        self.query_one("#left").display = True
        back, self._before_diff = self._before_diff, None
        if back is not None and back.is_attached and self.session in back.ancestors:
            back.focus()
        else:
            self.query_one(PRList).focus()
        self.refresh_bindings()

    def diff_changed(self, pr: str) -> None:
        """What's been said on a PR changed: its diff shows it, if it's the one shown."""
        if self._diff_of(pr):
            self.run_worker(self.diff.reload(), group="diff-comments")

    def commits_may_have_changed(self, pr: str) -> None:
        """The agent's done on a PR, and may have committed there: its diff is fetched again,
        next time; now, if it's the one shown."""
        self.purr_app.details.forget_diff(pr)
        if shown := self._diff_of(pr):
            self.run_worker(self._refetch_diff(shown), group="diff-refetch")

    def _diff_of(self, pr: str) -> PR | None:
        """The PR whose diff is shown, if it's ``pr``."""
        shown = self.diff.pr if self.diff_shown else None
        return shown if shown and str(shown.ref) == pr else None

    async def _refetch_diff(self, shown: PR) -> None:
        pr = await self.purr_app.purr.store.get_pr(shown.ref) or shown  # pushed: a new head
        error = await self._fetch_diff(pr)
        diff, pane = self.purr_app.details.diff(pr), self._showing(pr)
        if error is None and diff and pane:
            await pane.update(pr, diff)

    @on(DiffPane.Asked)
    def _asked(self, event: DiffPane.Asked) -> None:
        """You asked about lines of the diff: to the PR's prompt, with the lines."""
        self.session.ask_about(event.quote)

    async def restyle(self) -> None:
        """Drawn again, in another theme's colors: the list, the PR's pane, the diff."""
        if self.repo:
            self._list()
        if self.session.pr is not None:
            self.session.redraw(keep_place=True)
            await self.session.refresh_status()
        if self.diff_shown:
            self.diff.view.show(self.diff.view.comments)

    # -- The panes -----------------------------------------------------------------

    def action_thinking(self) -> None:
        """The agents' reasoning in full, or a line per thought."""
        app = self.purr_app
        app.full_thinking = not app.full_thinking
        if self.session.pr is not None:
            self.session.redraw(keep_place=True)
        what = "in full" if app.full_thinking else "a line per thought"
        self.notify(f"The agent's reasoning: {what}", timeout=2)

    def on_resize(self) -> None:
        if self.diff_shown:
            self.diff.fit()  # the diff as wide as it needs, the PR's pane the rest

    @property
    def _left_pane(self) -> Widget:
        """What's on the left: the list and the repo chat, or the diff in their place."""
        return self.diff if self.diff_shown else self.query_one("#left")

    @property
    def zoomed(self) -> bool:
        """One pane has all the screen: the PR's, or the diff."""
        return not self._left_pane.display or not self.session.display

    def action_zoom(self) -> None:
        """The PR's pane full screen; and back, the focus where it was before. (Not from the
        diff: it's as wide as it needs, the PR's pane beside it.)"""
        if self._left_pane.display:  # zooming the PR's pane: from it, or from the list
            self._zoom_in_on_pr()
        else:  # and back, the focus where it was
            self._left_pane.display = True
            if self._zoomed_from_left:
                self._focus_left()
        self.refresh_bindings()  # esc zooms out, or doesn't

    def action_unzoom(self) -> None:
        """esc: both panes again, the focus where it was before."""
        if self.zoomed:
            self.action_zoom()

    def _zoom_in_on_pr(self) -> None:
        """The PR's pane, full screen: z or esc comes back, the focus where it was."""
        self._zoomed_from_left = not self.session.has_focus_within
        self._left_pane.display = False
        if self._zoomed_from_left:
            self.session.focus_transcript()
