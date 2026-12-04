"""What the repo page's keys do to the selected PR (or the marked ones), and your
decisions on it, typed in its prompt (``/approve``, ``/merge``…) or with their keys
(``a a``, ``x x``, ``m``, ``A``): review it, post or dismiss what's proposed, answer
the agent, merge, and open it outside Purr."""

import asyncio
import os
import shutil
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from functools import partial
from typing import NamedTuple

from textual import work
from textual.timer import Timer

from purr.claude import NO_CLAUDE_CODE, claude_cli
from purr.jobs import NotFound, PurrError, Request
from purr.merging import working_out
from purr.messages import (
    AnswerPermission,
    ApproveAction,
    ApprovePR,
    ApproveRuns,
    AssignMe,
    CheckMerge,
    ClosePR,
    DismissAction,
    DismissReplies,
    GetWorktree,
    MergePR,
    MergeReadiness,
    PlanReviews,
    PostComments,
    StopAgent,
)
from purr.models import PR, ActionKind, GHState, PendingAction, PRRef, Quote, ReviewStatus
from purr.review.agent import claude_code_command, opened_request, rebase_request
from purr.review.questions import answer_to, labels
from purr.tui.dialogs import AlwaysScreen, ConfirmScreen, NoticeScreen
from purr.tui.merge_box import can_approve, can_rebase, can_run_ci, settling
from purr.tui.session import POSTED_BY, PRSession, SessionState
from purr.tui.views import PurrView


def _review_anyway(taken: list[PR], *, asking: bool) -> ConfirmScreen:
    """Ask before reviewing PRs someone else is already on (``asking``: what you asked
    would start its review)."""
    who = ", ".join(f"#{pr.number} ({', '.join(pr.assignees)})" for pr in taken)
    why = "Asking starts your review of it. " if asking else ""
    return ConfirmScreen(
        f"Someone's already on {who}. Review anyway?", f"{why}You'd be added as an assignee too."
    )


def _which(prs: list[PR]) -> str:
    """'#7', '#7 and #9', or '5 PRs'."""
    return " and ".join(f"#{pr.number}" for pr in prs) if len(prs) < 4 else f"{len(prs)} PRs"


def _review_again(done: list[PR]) -> ConfirmScreen:
    """Ask before reviewing PRs again from the start."""
    which = _which(done)
    were = "was" if len(done) == 1 else "were"
    return ConfirmScreen(
        f"{which} {were} reviewed already. Review again, from the start?",
        "What was proposed is set aside. esc while it works stops it, and brings it back.",
    )


def _shell() -> str:
    """Your shell: $SHELL, or Windows' (%COMSPEC%), or sh."""
    if shell := os.environ.get("SHELL"):
        return shell
    if os.name == "nt":
        return os.environ.get("COMSPEC") or "cmd.exe"
    return "/bin/sh"


MERGE_RECHECK = 5.0  # seconds between asking GitHub again while checks run
MERGEABLE_RECHECK = 2.0  # ... while it works out whether it can be merged (seconds)
ARM_SECONDS = 3.0  # a or x pressed once: how long the second press has to do it


def _recheck_in(merge: MergeReadiness | None) -> float:
    """How long before asking GitHub again: sooner while it works out whether the PR can be
    merged, which takes seconds, than while checks run, which take minutes."""
    return MERGEABLE_RECHECK if merge and working_out(merge.check) else MERGE_RECHECK


# What the spinner says while what the agent proposed is posted ("Posting" for the
# rest), and once it's done ("Posted").
_DOING = {
    ActionKind.PUSH: "Pushing",
    ActionKind.APPROVE: "Approving",
    ActionKind.MERGE: "Merging",
    ActionKind.CLOSE: "Closing",
    ActionKind.NEW_PR: "Opening",
}
_DONE = {ActionKind.PUSH: "Pushed", ActionKind.CLOSE: "Closed", ActionKind.NEW_PR: "Opened"}
# After these, your part's done: the cursor moves on to what's next.
_MOVES_ON = (ActionKind.REQUEST_CHANGES, ActionKind.CLOSE)


class _Post(NamedTuple):
    """What's posted, what the spinner says meanwhile and once it's done, and whether your
    part's done after it (changes requested, or closed: the cursor moves on to what's
    next)."""

    job: ApproveAction | PostComments | ApprovePR | ClosePR
    doing: str
    done: str
    moves_on: bool = False


def _posting(proposal: PendingAction) -> _Post:
    """Posting what the agent proposed, as you."""
    kind = proposal.kind
    doing, done = _DOING.get(kind, "Posting"), _DONE.get(kind, "Posted")
    return _Post(ApproveAction(action_id=proposal.id), doing, done, kind in _MOVES_ON)


class _Armed(NamedTuple):
    """a, x or an option's number pressed once: which, the command the second press runs
    (and what it's given), on which PR, and how many keys had been pressed by then
    (PurrApp.keys_pressed)."""

    key: str
    command: str
    ref: str
    at: int
    args: str = ""


class _Typed(NamedTuple):
    """What you typed (``/close`` and ``main has it``), on which PR, and the agent's
    proposal on it (the oldest), if any."""

    name: str
    args: str
    pr: PR
    state: SessionState
    proposal: PendingAction | None


def _not_now(typed: _Typed) -> str:
    """Why what you typed can't be done now ("" if it can). The agent's question comes
    first; what you asked for before must be done; so must the agent's work (what it says
    next may change what's proposed), bar where the PR stands for merging."""
    state, pr = typed.state, typed.pr
    if typed.name in ("allow", "deny", "answer"):
        return "" if state.ask else "The agent isn't asking anything"
    if state.ask and state.ask.questions:
        return "The agent asks you something first: answer it, or /deny to skip it"
    if state.ask:
        return "The agent asks you something first: /allow or /deny"
    if state.doing:
        return f"{state.doing} still: wait till it's done"
    if pr.gh_state != GHState.OPEN:
        return f"#{pr.number} is {pr.gh_state.value} already"
    merging = typed.name == "merge" or (typed.name == "dismiss" and state.merge is not None)
    if state.progress and not merging:
        return "The agent's at work on it: wait, or stop it first (esc)"
    return ""


def _not_proposed(typed: _Typed) -> str:
    """The agent doesn't propose what you typed: what it proposes, if anything."""
    if not (proposal := typed.proposal):
        return f"Nothing for /{typed.name} to post on #{typed.pr.number}"
    offered = POSTED_BY[proposal.kind]
    return f"The agent proposes: {proposal.description}. /{offered} posts it, /dismiss drops it"


def _merge_first(typed: _Typed) -> str:
    """/rebase or /run-ci, with no merge box that offers it."""
    return f"Nothing for /{typed.name} to do: /merge says where #{typed.pr.number} stands"


class PRKeys(PurrView):
    """The keys' side of the repo page (RepoView), which says what's selected and marked."""

    _prs: dict[str, PR]  # the listed PRs, by "owner/repo#123"
    _marked: set[str]  # the ones marked (space) to review together
    _armed: _Armed | None = None  # a, x or an option's number pressed once (_press)
    _arm_timer: Timer | None = None

    def selected_pr(self) -> PR | None:
        raise NotImplementedError

    def select(self, pr: str, *, repo: str) -> None:
        raise NotImplementedError

    def next_for_you(self, done: PR) -> tuple[PR, str] | None:
        raise NotImplementedError

    def working_changed(self) -> None:
        raise NotImplementedError

    @property
    def session(self) -> PRSession:
        return self.query_one(PRSession)

    @asynccontextmanager
    async def _doing(self, pr: PR, what: str) -> AsyncIterator[None]:
        """What you asked for (``Pushing``) moves at once, in the decision box's place and
        as the PR's mark in the list, till it's done: git and GitHub take a few seconds."""
        state = self.session.state(pr)
        state.doing, state.doing_since = what, time.monotonic()
        self.session.show_doing()
        self.working_changed()
        try:
            yield
        finally:
            state.doing = ""
            self.working_changed()
            await self.session.refresh_status()

    # -- Reviewing -----------------------------------------------------------------

    @work(group="keys")
    async def action_review(self) -> None:
        """Review the marked PRs, or else the selected one."""
        targets = [pr for ref, pr in self._prs.items() if ref in self._marked]  # as listed
        if not targets and (pr := self.selected_pr()):
            targets = [pr]
        if (targets := await self._to_review(targets)) is None:
            return
        self._marked.clear()
        self.refresh_bindings()
        await self._take(await self._review(targets))

    @work(group="keys")
    async def review_asking(self, pr: PR, text: str, quote: Quote | None) -> None:
        """You asked about a PR never reviewed here: asking starts its review, as r does
        (asking first if someone else is on it), and what you asked goes to its agent, which
        answers it as it reviews."""
        if not (targets := await self._to_review([pr], asking=True)):
            return
        if started := await self._review(targets):
            if await self.session.write(pr, text, quote=quote):
                self.session.sent(pr, text)
            await self._take(started)

    async def _to_review(self, targets: list[PR], *, asking: bool = False) -> list[PR] | None:
        """The PRs to review: the open ones, and those someone else is on, or reviewed
        already, only if you say so. None if you said no."""
        if gone := [pr for pr in targets if pr.gh_state != GHState.OPEN]:
            self.notify(f"{_which(gone)}: merged or closed, nothing to review")
            targets = [pr for pr in targets if pr.gh_state == GHState.OPEN]
        taken = [pr for pr in targets if pr.others_on_it]
        if taken and not await self.app.push_screen_wait(_review_anyway(taken, asking=asking)):
            return None
        done = [pr for pr in targets if await self._reviewed(pr)]
        if done and not await self.app.push_screen_wait(_review_again(done)):
            return None
        return targets

    async def _review(self, targets: list[PR]) -> list[PR]:
        """Have the lead plan the PRs' reviews together (a few seconds), and start them;
        meanwhile they show as reviewing. Returns those that started."""
        if not targets:
            return []
        plural = "s" if len(targets) != 1 else ""
        self.notify(f"Planning {len(targets)} review{plural}")
        planned = await self.purr_app.try_request(PlanReviews(prs=[pr.ref for pr in targets]))
        if planned is None:
            return []
        for error in planned.errors.values():
            self.notify(error, severity="warning")
        return [pr for pr in targets if pr.ref in planned.started]

    async def _reviewed(self, pr: PR) -> bool:
        """Whether the PR's latest review finished: r starts it over."""
        review = await self.purr_app.purr.store.latest_review(pr.ref)
        return bool(review and review.status == ReviewStatus.FINISHED)

    def at_work(self) -> PR | None:
        """The PR in view, if its agent's doing something: reviewing (or waiting its turn,
        or for you), answering you, or the lead planning its review."""
        pr = self.session.pr
        state = self.purr_app.sessions.get(str(pr.ref)) if pr else None
        return pr if state and state.progress else None

    @work(group="stop", exclusive=True)
    async def action_stop(self) -> None:
        """Stop what the agent's doing on the PR in view (esc), as in Claude Code."""
        if not (pr := self.at_work()):
            return
        await self.purr_app.try_request(StopAgent(pr=pr.ref))

    async def _take(self, prs: list[PR]) -> None:
        """Taking PRs from the pool, once their review started: assign yourself, so
        teammates see they're taken."""
        for pr in prs:
            if pr.assigned_to_me:
                continue
            await self.purr_app.try_request(AssignMe(pr=pr.ref))

    # -- Your decisions' keys: a and x take two presses ------------------------------

    def action_approve(self) -> None:
        """a, twice: what the decision box offers (SessionState.a_offers)."""
        if pr := self.selected_pr():
            self._press(pr, "a", self.session.state(pr).a_offers())

    def action_dismiss(self) -> None:
        """x, twice: dismiss what the box shows, or deny what the agent asks (x_offers)."""
        if pr := self.selected_pr():
            self._press(pr, "x", self.session.state(pr).x_offers(replies=bool(pr.replies)))

    def action_merge(self) -> None:
        """m: where the PR stands for merging; m again merges. Two steps already."""
        if pr := self.selected_pr():
            self.decide(pr, "merge", "")

    def action_always(self) -> None:
        """A: allow what the agent asks, from now on. It asks where first."""
        if (pr := self.selected_pr()) and self.session.state(pr).ask:
            self.decide(pr, "allow", "always")

    def action_pick(self, number: int) -> None:
        """1–9: that option, to the agent's question. Once chooses it (highlighted), and
        again answers with it, as enter does in Claude Code; where it takes several, it
        ticks it (or unticks it), and a answers with those ticked."""
        if not (pr := self.selected_pr()):
            return
        state = self.session.state(pr)
        if not (question := state.question()) or number > len(options := labels(question)):
            return
        if question.get("multiSelect"):
            state.ticked ^= {number}
            self.session.show_decision()
            return
        offer = ("answer", f"Answer “{options[number - 1]}”")
        self._press(pr, str(number), offer, args=str(number))

    def _press(self, pr: PR, key: str, offer: tuple[str, str], args: str = "") -> None:
        """a, x and an option's number take two presses, so a stray one (meant for the
        prompt, say) does nothing. The first says in the box what the second does; any
        other key, or a few seconds, takes it back. The second does it, if the box offers
        the same still."""
        command, label = offer
        if not command or pr.gh_state != GHState.OPEN:  # nothing to do now (the agent's at it)
            self._disarm()
            return
        pressed = self.purr_app.keys_pressed
        if self._armed == _Armed(key, command, str(pr.ref), pressed - 1, args):
            self._disarm()
            self.decide(pr, command, args)
            return
        self._disarm()
        self._armed = _Armed(key, command, str(pr.ref), pressed, args)
        state = self.session.state(pr)
        state.armed, state.pressed = f"{key} again: {label[:1].lower()}{label[1:]}", key
        self._arm_timer = self.set_timer(ARM_SECONDS, self._disarm)
        self.purr_app.on_key_pressed = self._key_pressed
        self.session.show_decision()

    def _key_pressed(self, key: str) -> None:
        """Any key but a second press of the one pressed takes it back (PurrApp.on_event)."""
        armed = self._armed
        if armed and (key != armed.key or self.purr_app.keys_pressed > armed.at + 1):
            self._disarm()

    def _disarm(self) -> None:
        if (armed := self._armed) is None:
            return
        self._armed = None
        if self._arm_timer:
            self._arm_timer.stop()
        self.purr_app.on_key_pressed = None
        if state := self.purr_app.sessions.get(armed.ref):
            state.armed, state.pressed = "", ""
        if self.still_here():
            self.session.show_decision()

    # -- Your decisions: typed in the PR's prompt (/approve, /merge…), or their keys ---

    @work(group="keys")
    async def decide(self, pr: PR, name: str, args: str) -> None:
        """Do what you typed on ``pr`` (see purr.tui.commands.DECISIONS): what its decision
        box offers, or your verdict whatever it offers (/approve, /close, /merge)."""
        state = self.session.state(pr)
        proposed = await self.purr_app.purr.store.pending_actions(pr.ref)
        typed = _Typed(name, args, pr, state, proposed[0] if proposed else None)
        if why := _not_now(typed):
            self.notify(why, severity="warning")
            return
        await self._DECISIONS[name](self, typed)

    async def _approve(self, typed: "_Typed") -> None:
        """Your approval, whatever's proposed: as the merge box asks (then it's checked
        again), or as the agent proposes it, with its comment, unless you wrote your own;
        else yours, and what it proposed is set aside (see ApprovePR)."""
        pr, proposal = typed.pr, typed.proposal
        approve = ApprovePR(pr=pr.ref, body=typed.args)
        if can_approve(typed.state.merge):
            await self._then_check(pr, typed.state, "Approving", approve)
        elif proposal and proposal.kind == ActionKind.APPROVE and not typed.args:
            await self._carry_out(pr, _posting(proposal))
        else:
            await self._carry_out(pr, _Post(approve, "Approving", "Approved"))

    async def _close(self, typed: "_Typed") -> None:
        """Close it without merging it, reviewed or not (one whose diff says it isn't worth a
        review, say): as the agent proposes it, with its comment, unless you wrote your own;
        else with yours, and what it proposed is set aside (see ClosePR)."""
        pr, proposal = typed.pr, typed.proposal
        if proposal and proposal.kind == ActionKind.CLOSE and not typed.args:
            await self._carry_out(pr, _posting(proposal))
            return
        close = ClosePR(pr=pr.ref, body=typed.args)
        await self._carry_out(pr, _Post(close, "Closing", "Closed", moves_on=True))

    async def _post_proposed(self, typed: "_Typed") -> None:
        """/request-changes, /comment, /push, /open-pr: what the agent proposes, if that's
        it. /comment, with nothing proposed, posts your comments on the diff."""
        pr, proposal = typed.pr, typed.proposal
        if proposal and POSTED_BY[proposal.kind] == typed.name:
            await self._carry_out(pr, _posting(proposal))
        elif typed.name == "comment" and not proposal and typed.state.mine:
            await self._carry_out(pr, _Post(PostComments(pr=pr.ref), "Posting", "Posted"))
        else:
            self.notify(_not_proposed(typed), severity="warning")

    async def _carry_out(self, pr: PR, post: "_Post") -> None:
        """Post it (saying so meanwhile), then say it's done, and where."""
        async with self._doing(pr, post.doing):
            try:
                posted = await self.purr_app.bus.request(post.job)
            except PurrError as e:
                self.notify(str(e), severity="error")
                return
        done = f"{post.done}: {posted.url}" if posted.url else post.done
        self._move_on(pr, done) if post.moves_on else self.notify(done)
        for warning in posted.warnings:
            self.notify(warning, severity="warning")
        if posted.opened:  # the PR it came from may not be needed now: the agent says
            await self.session.write(pr, opened_request(PRRef.parse(posted.opened).number))

    def _move_on(self, pr: PR, done: str) -> None:
        """You're done with ``pr`` for now (merged it, or requested changes): if you're still
        on it, the cursor goes on to what's next for you (RepoView.next_for_you), and
        ``done`` says where. Moved on yourself meanwhile (merging takes seconds), it stays."""
        here = self.selected_pr() if self.display else None
        if here and here.ref == pr.ref and (after := self.next_for_you(pr)):
            next_pr, why = after
            self.select(str(next_pr.ref), repo=next_pr.repo)
            done += f" · next: #{next_pr.number}, {why}"
        self.notify(done)

    async def _dismiss(self, typed: "_Typed") -> None:
        """What the box shows goes: where the PR stands for merging (/merge asks again), the
        agent's proposal (its commits, if it's a push), or replies (no reply's needed)."""
        if typed.state.merge:
            typed.state.merge = None
            self.working_changed()  # its mark stops spinning, if it waited on GitHub
            await self.session.refresh_status()
            return
        try:
            await self._set_aside(typed)
        except PurrError as e:
            self.notify(str(e), severity="warning")

    async def _set_aside(self, typed: "_Typed") -> None:
        """The agent's proposal goes, or else the replies to you."""
        pr, proposal = typed.pr, typed.proposal
        current = await self.purr_app.purr.store.get_pr(pr.ref)
        if proposal:
            await self.purr_app.bus.request(DismissAction(action_id=proposal.id))
            if proposal.kind == ActionKind.PUSH:
                self.notify("Dropped the agent's commits: the PR is as it is on GitHub")
        elif current and current.replies:
            await self.purr_app.bus.request(DismissReplies(pr=pr.ref))  # no reply needed
        else:
            self.notify(f"Nothing to dismiss on #{pr.number}", severity="warning")

    async def _allow(self, typed: "_Typed") -> None:
        """What the agent asks: once; or, /allow always, from now on (in this repo or
        everywhere: you choose). Its questions take your answers instead."""
        if typed.state.ask and typed.state.ask.questions:
            why = "Answer it: its number, or write your own. /deny skips it"
            self.notify(why, severity="warning")
        elif typed.args == "always":
            await self._always(typed.state)
        elif typed.args:
            self.notify("Say /allow, or /allow always", severity="warning")
        else:
            await self._answer(typed.state, True)

    async def _deny(self, typed: "_Typed") -> None:
        await self._answer(typed.state, False)

    async def _always(self, state: SessionState) -> None:
        """Allow what the agent asks, and from now on: in this repo or everywhere."""
        if not (ask := state.ask) or not ask.rule:
            self.notify("There's no rule to keep for this: /allow allows it once")
            return
        repo = PRRef.parse(ask.pr).repo
        scope = await self.app.push_screen_wait(AlwaysScreen(ask.rule, repo))
        if not scope:
            return
        answer = AnswerPermission(request_id=ask.request_id, allow=True, remember=scope)
        if (answered := await self.purr_app.try_request(answer)) is None:
            return
        where = f"in {repo}" if scope == "repo" else "everywhere"
        self.notify(f"Allowed from now on, {where}: {answered.rule}")

    async def _pick_answer(self, typed: "_Typed") -> None:
        """The option whose number you pressed twice, or those ticked (a a)."""
        await self.answer_question(typed.pr, typed.args or typed.state.picked())

    async def answer_question(self, pr: PR, text: str) -> None:
        """What you wrote, as your answer to the agent's question you're on (a number
        picks that option); once you've answered them all, they go to it."""
        state = self.session.state(pr)
        if not (ask := state.ask) or not (question := state.question()):
            return
        state.answers[question["question"]] = answer_to(question, text)
        state.ticked = set()
        if len(state.answers) < len(ask.questions):
            self.session.show_decision()  # the next one
            return
        answered = dict(state.answers)
        request = AnswerPermission(request_id=ask.request_id, allow=True, answers=answered)
        if await self.purr_app.try_request(request) is None:
            state.answers = {}  # to answer again, if it still asks
            self.session.show_decision()

    async def _answer(self, state: SessionState, allow: bool) -> None:
        assert state.ask
        answer = AnswerPermission(request_id=state.ask.request_id, allow=allow)
        await self.purr_app.try_request(answer)

    # -- Merging -------------------------------------------------------------------

    async def _merge(self, typed: "_Typed") -> None:
        """/merge: where the PR stands for merging; /merge again, with nothing blocking it:
        merge."""
        pr, state = typed.pr, typed.state
        merging = state.merge is not None and not state.merge.blockers
        async with self._doing(pr, "Merging" if merging else "Looking at its checks and reviews"):
            try:
                await (self._merge_now(pr, state) if merging else self._check_merge(pr, state))
            except PurrError as e:
                state.merge = None
                self.notify(str(e), severity="warning")
        self._follow_merge(pr, state)

    async def _check_merge(self, pr: PR, state: SessionState) -> None:
        """Where it stands for merging, fresh from GitHub: if nothing changed, it says so."""
        before = state.merge
        state.merge = await self.purr_app.bus.request(CheckMerge(pr=pr.ref))
        if before and state.merge.blockers == before.blockers:
            self.notify(f"Still can't merge: {before.blockers[0]}", severity="warning")

    def _follow_merge(self, pr: PR, state: SessionState) -> None:
        """While the merge box waits on GitHub (a check still running, or whether it can be
        merged still being worked out), it stays current, shown or not: the app follows
        it, so moving on (another PR, another repo, home) leaves it going, and the PR's
        mark in the list spins meanwhile. One per PR: if one's going (/dismiss, then /merge
        again), it follows the new box."""
        if state.following or not settling(state.merge):
            return
        state.following = True
        self.purr_app.run_worker(partial(self._keep_up, pr, state), group="merge-follow")

    async def _keep_up(self, pr: PR, state: SessionState) -> None:
        """GitHub's asked again until it knows, or the box goes (/dismiss, merged, new
        commits)."""
        try:
            while settling(asked := state.merge):
                await asyncio.sleep(_recheck_in(asked))
                if state.merge is asked:  # else it changed meanwhile: followed as is
                    await self._ask_again(pr, state, asked)
        finally:
            state.following = False  # whatever ended it: /merge can follow it again
            if self.still_here():  # not as Purr quits
                self.working_changed()  # its mark in the list stops spinning

    async def _ask_again(self, pr: PR, state: SessionState, asked: MergeReadiness) -> None:
        """Where the PR stands now, in its merge box. If it's gone (closed, merged elsewhere),
        so is the box: /merge asks again. If GitHub can't say just now, it's asked next
        time."""
        try:
            fresh = await self.purr_app.bus.request(CheckMerge(pr=pr.ref))
        except NotFound:
            fresh = None
        except PurrError:
            return
        if state.merge is not asked:
            return  # what GitHub said comes too late: it changed meanwhile (/merge, /dismiss)
        state.merge = fresh
        if self.session.shows(pr.ref):  # on another PR, only its mark in the list moves
            await self.session.refresh_status()

    async def _run_ci(self, typed: "_Typed") -> None:
        """On the merge box, with workflows GitHub holds: approve them, and follow them as
        they run."""
        pr, state = typed.pr, typed.state
        if not can_run_ci(state.merge) or state.merge is None:
            self.notify(_merge_first(typed), severity="warning")
            return
        runs = [run.id for run in state.merge.check.waiting]
        await self._then_check(pr, state, "Starting CI", ApproveRuns(pr=pr.ref, runs=runs))

    async def _rebase(self, typed: "_Typed") -> None:
        """On the merge box, with conflicts: ask the agent to rebase the PR, in its
        conversation, as if you'd written it. Its push comes back for you to approve; then
        your approval, which was of the head before, and /merge."""
        pr, state = typed.pr, typed.state
        if not can_rebase(state.merge) or state.merge is None:
            self.notify(_merge_first(typed), severity="warning")
            return
        base = state.merge.check.base or pr.base or "its base"
        if await self.session.write(pr, rebase_request(base)):
            self.session.show_doing()

    async def _then_check(self, pr: PR, state: SessionState, doing: str, job: Request) -> None:
        """Do ``job`` (saying ``doing`` meanwhile), then see where the PR stands for merging,
        and follow it."""
        async with self._doing(pr, doing):
            try:
                await self.purr_app.bus.request(job)
                state.merge = await self.purr_app.bus.request(CheckMerge(pr=pr.ref))
            except PurrError as e:
                self.notify(str(e), severity="error")
        self._follow_merge(pr, state)

    async def _merge_now(self, pr: PR, state: SessionState) -> None:
        """Merge past what you saw, unless something new came up: then you see it again."""
        assert state.merge is not None
        request = MergePR(pr=pr.ref, seen=state.merge.concerns)
        merged = await self.purr_app.bus.request(request)
        state.merge = merged.readiness
        if merged.merged:
            self._move_on(pr, f"Merged #{pr.number} into {pr.base or 'its base'}")
        else:
            self.notify("Something changed since you looked: see it again", severity="warning")

    # What each decision does (they're listed, with their help, in
    # purr.tui.commands.DECISIONS). A new one: its method here, and a line in each.
    _DECISIONS = {
        "answer": _pick_answer,  # the agent's question: its options' numbers, a (no command)
        "approve": _approve,
        "request-changes": _post_proposed,
        "comment": _post_proposed,
        "close": _close,
        "merge": _merge,
        "push": _post_proposed,
        "open-pr": _post_proposed,
        "rebase": _rebase,
        "run-ci": _run_ci,
        "dismiss": _dismiss,
        "allow": _allow,
        "deny": _deny,
    }

    # -- Outside Purr --------------------------------------------------------------

    async def action_open_claude(self) -> None:
        pr = self.selected_pr()
        if not pr:
            return
        review = await self.purr_app.purr.store.latest_review(pr.ref)
        if not review or not review.session_id or not review.worktree_path:
            self.notify("No session yet. Press r to review it first.")
            return
        if pr.ref in self.purr_app.running_reviews():
            self.notify("The agent is still working on it. Open it once it's done.")
            return
        # Its worktree may have been removed (approved, say): it comes back as it was.
        if (got := await self.purr_app.try_request(GetWorktree(pr=pr.ref))) is None:
            return
        worktree = got.path
        if not (cli := claude_cli()):
            self.app.push_screen(NoticeScreen("There's no Claude Code to open.", NO_CLAUDE_CODE))
            return
        claude = claude_code_command(review.session_id, str(pr.ref), cli)
        banner = f"Claude Code, in {pr.ref}'s review session. /exit goes back to Purr."
        if await self.purr_app.run_outside(claude, worktree, banner=banner) is None:
            self.app.push_screen(NoticeScreen(f"Claude Code didn't start ({cli}).", NO_CLAUDE_CODE))
            return
        # The session may have grown in Claude Code: reload its transcript. The rest stays
        # (the merge box, and its follow-up: one per PR).
        self.session.state(pr).entries = None
        self.session.pr = None
        await self.session.show(pr)

    async def action_shell(self) -> None:
        """A shell in the PR's worktree, to run or change things yourself; exit to come back.

        The worktree is made if the PR doesn't have one (never reviewed, or
        removed once approved).
        """
        pr = self.selected_pr()
        if not pr:
            return
        if (got := await self.purr_app.try_request(GetWorktree(pr=pr.ref))) is None:
            return
        worktree = got.path
        banner = f"{pr.ref} at {pr.head_sha[:7]}, in {worktree}. Exit the shell to go back to Purr."
        env = {"PURR_PR": str(pr.ref)}
        await self.purr_app.run_outside([_shell()], worktree, env, banner=banner)
        self.purr_app.data_version += 1  # its header says whether it has a worktree now
        await self.session.refresh_status()

    async def action_pager(self) -> None:
        """The PR's full diff in your pager (gh's pager settings, or less)."""
        pr = self.selected_pr()
        if not pr:
            return
        # gh's default LESS=FRX quits at once on a diff that fits the screen,
        # which would hand the terminal straight back to Purr.
        env = {"LESS": os.environ.get("LESS", "R")}
        if shutil.which("less"):  # gh's own choice otherwise (Windows has none)
            env["PAGER"] = os.environ.get("PAGER", "less")
        command = ["gh", "pr", "diff", str(pr.number), "--repo", pr.repo]
        if await self.purr_app.run_outside(command, env=env) is None:
            self.notify("Couldn't run gh, to get the diff", severity="warning")
