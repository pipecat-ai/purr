"""What the repo page's keys do to the selected PR (or the marked ones): review it,
post or dismiss what's proposed, answer the agent, merge, and open it outside Purr."""

import asyncio
import os
import shutil
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from functools import partial
from typing import NamedTuple

from textual import work

from purr.claude import NO_CLAUDE_CODE, claude_cli
from purr.jobs import NotFound, PurrError
from purr.merging import working_out
from purr.messages import (
    REVIEW_WORKER,
    AnswerPermission,
    ApproveAction,
    ApprovePR,
    ApproveRuns,
    AssignMe,
    CheckMerge,
    DismissAction,
    DismissReplies,
    GetWorktree,
    MergePR,
    MergeReadiness,
    PlanReviews,
    PostComments,
    StopAgent,
)
from purr.models import PR, ActionKind, GHState, PRRef, ReviewStatus
from purr.review.agent import claude_code_command, opened_request, rebase_request
from purr.tui.dialogs import AlwaysScreen, ConfirmScreen, NoticeScreen
from purr.tui.merge_box import can_approve, can_rebase, can_run_ci, settling
from purr.tui.session import PRSession, SessionState
from purr.tui.views import PurrView


def _review_anyway(taken: list[PR]) -> ConfirmScreen:
    """Ask before reviewing PRs someone else is already on."""
    who = ", ".join(f"#{pr.number} ({', '.join(pr.assignees)})" for pr in taken)
    return ConfirmScreen(
        f"Someone's already on {who}. Review anyway?", "You'd be added as an assignee too."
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


def _recheck_in(merge: MergeReadiness | None) -> float:
    """How long before asking GitHub again: sooner while it works out whether the PR can be
    merged, which takes seconds, than while checks run, which take minutes."""
    return MERGEABLE_RECHECK if merge and working_out(merge.check) else MERGE_RECHECK


# What the spinner says while a does what's proposed ("Posting" for the rest), and once
# it's done ("Posted").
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
    """What a posts, what the spinner says meanwhile and once it's done, and whether your
    part's done after it (changes requested, or closed: the cursor moves on to what's
    next)."""

    job: ApproveAction | PostComments | ApprovePR
    doing: str
    done: str
    moves_on: bool = False


class PRKeys(PurrView):
    """The keys' side of the repo page (RepoView), which says what's selected and marked."""

    _prs: dict[str, PR]  # the listed PRs, by "owner/repo#123"
    _marked: set[str]  # the ones marked (space) to review together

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
        if gone := [pr for pr in targets if pr.gh_state != GHState.OPEN]:
            self.notify(f"{_which(gone)}: merged or closed, nothing to review")
            targets = [pr for pr in targets if pr.gh_state == GHState.OPEN]
        taken = [pr for pr in targets if pr.others_on_it]
        if taken and not await self.app.push_screen_wait(_review_anyway(taken)):
            return
        done = [pr for pr in targets if await self._reviewed(pr)]
        if done and not await self.app.push_screen_wait(_review_again(done)):
            return
        self._marked.clear()
        self.refresh_bindings()
        if not targets:
            return
        plural = "s" if len(targets) != 1 else ""
        self.notify(f"Planning {len(targets)} review{plural}")
        # The lead plans them together (a few seconds), then they start. Meanwhile they
        # show as reviewing; you're assigned the ones that started.
        try:
            planned = await self.purr_app.bus.request(PlanReviews(prs=[pr.ref for pr in targets]))
        except PurrError as e:
            self.notify(str(e), severity="warning")
            return
        for error in planned.errors.values():
            self.notify(error, severity="warning")
        await self._take([pr for pr in targets if pr.ref in planned.started])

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
        try:
            await self.purr_app.bus.request(StopAgent(pr=pr.ref))
        except PurrError as e:
            self.notify(str(e), severity="warning")

    async def _take(self, prs: list[PR]) -> None:
        """Taking PRs from the pool: assign yourself, so teammates see they're taken."""
        for pr in prs:
            if pr.assigned_to_me:
                continue
            try:
                await self.purr_app.bus.request(AssignMe(pr=pr.ref))
            except PurrError as e:
                self.notify(str(e), severity="warning")

    # -- What's proposed, and what the agent asks ----------------------------------

    def _asking(self) -> SessionState | None:
        """The shown PR's session, if its agent is waiting on a permission answer."""
        pr = self.selected_pr()
        state = self.purr_app.sessions.get(str(pr.ref)) if pr else None
        return state if state and state.ask else None

    @work(group="keys")
    async def action_approve(self) -> None:
        if state := self._asking():
            await self._answer(state, True)
            return
        pr = self.selected_pr()
        if not pr or (state := self.session.state(pr)).doing:
            return
        if can_run_ci(state.merge):
            await self._run_ci(pr, state)
            return
        if can_rebase(state.merge):
            await self._rebase(pr, state)
            return
        if can_approve(state.merge):
            await self._approve_to_merge(pr, state)
            return
        if not (post := await self._to_post(pr, state)):
            return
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

    async def _to_post(self, pr: PR, state: SessionState) -> "_Post | None":
        """What a does: the agent's proposal (a review, with your comments, a close or a
        push), your comments on their own, or, waiting for your verdict alone (and its
        review found no issues), approving the PR."""
        store = self.purr_app.purr.store
        if actions := await store.pending_actions(pr.ref):
            kind = actions[0].kind
            job = ApproveAction(action_id=actions[0].id)
            doing, done = _DOING.get(kind, "Posting"), _DONE.get(kind, "Posted")
            return _Post(job, doing, done, kind in _MOVES_ON)
        if await store.draft_comments(pr.ref):
            return _Post(PostComments(pr=pr.ref), "Posting", "Posted")
        return _Post(ApprovePR(pr=pr.ref), "Approving", "Approved") if state.approves else None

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

    @work(group="keys")
    async def action_dismiss(self) -> None:
        if state := self._asking():
            await self._answer(state, False)
            return
        pr = self.selected_pr()
        if pr is None or (state := self.session.state(pr)).doing:  # it's being done: too late
            return
        if state.merge:
            state.merge = None  # the merge box goes: m asks again
            self.working_changed()  # its mark stops spinning, if it waited on GitHub
            await self.session.refresh_status()
            return
        if state.progress:  # the agent's at it: the box waits, and so does x
            return
        store = self.purr_app.purr.store
        actions = await store.pending_actions(pr.ref)
        try:
            if actions:
                await self.purr_app.bus.request(DismissAction(action_id=actions[0].id))
                if actions[0].kind == ActionKind.PUSH:
                    self.notify("Dropped the agent's commits: the PR is as it is on GitHub")
            elif (current := await store.get_pr(pr.ref)) and current.replies:
                await self.purr_app.bus.request(DismissReplies(pr=pr.ref))  # no reply needed
        except PurrError as e:
            self.notify(str(e), severity="warning")

    @work(group="keys")
    async def action_always(self) -> None:
        """Allow what the agent asks, and from now on: in this repo or everywhere."""
        state = self._asking()
        if not state or not state.ask or not state.ask.rule:
            return
        ask = state.ask
        repo = PRRef.parse(ask.pr).repo
        scope = await self.app.push_screen_wait(AlwaysScreen(ask.rule, repo))
        if not scope:
            return
        try:
            answer = AnswerPermission(request_id=ask.request_id, allow=True, remember=scope)
            rule = (await self.purr_app.bus.request(answer)).rule
        except PurrError as e:
            self.notify(str(e), severity="warning")
            return
        where = f"in {repo}" if scope == "repo" else "everywhere"
        self.notify(f"Allowed from now on, {where}: {rule}")

    async def _answer(self, state: SessionState, allow: bool) -> None:
        assert state.ask
        try:
            answer = AnswerPermission(request_id=state.ask.request_id, allow=allow)
            await self.purr_app.bus.request(answer)
        except PurrError as e:
            self.notify(str(e), severity="warning")

    # -- Merging -------------------------------------------------------------------

    @work(group="keys")
    async def action_merge(self) -> None:
        """m: where the PR stands for merging; m again, with nothing blocking it: merge."""
        pr = self.selected_pr()
        if pr is None or (state := self.session.state(pr)).doing:
            return
        merging = state.merge is not None and not state.merge.blockers
        async with self._doing(pr, "Merging" if merging else "Looking at its checks and reviews"):
            try:
                await (self._merge(pr, state) if merging else self._check_merge(pr, state))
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
        mark in the list spins meanwhile. One per PR: if one's going (x, then m again), it
        follows the new box."""
        if state.following or not settling(state.merge):
            return
        state.following = True
        self.purr_app.run_worker(partial(self._keep_up, pr, state), group="merge-follow")

    async def _keep_up(self, pr: PR, state: SessionState) -> None:
        """GitHub's asked again until it knows, or the box goes (x, merged, new commits)."""
        try:
            while settling(asked := state.merge):
                await asyncio.sleep(_recheck_in(asked))
                if state.merge is asked:  # else it changed meanwhile (x, m): followed as is
                    await self._ask_again(pr, state, asked)
        finally:
            state.following = False  # whatever ended it: m can follow it again
            if self.still_here():  # not as Purr quits
                self.working_changed()  # its mark in the list stops spinning

    async def _ask_again(self, pr: PR, state: SessionState, asked: MergeReadiness) -> None:
        """Where the PR stands now, in its merge box. If it's gone (closed, merged elsewhere),
        so is the box: m asks again. If GitHub can't say just now, it's asked next time."""
        try:
            fresh = await self.purr_app.bus.request(CheckMerge(pr=pr.ref))
        except NotFound:
            fresh = None
        except PurrError:
            return
        if state.merge is not asked:
            return  # what GitHub said comes too late: m or x changed it meanwhile
        state.merge = fresh
        shown = self.session.pr
        if shown and shown.ref == pr.ref:  # on another PR, only its mark in the list moves
            await self.session.refresh_status()

    async def _run_ci(self, pr: PR, state: SessionState) -> None:
        """a on the merge box, with workflows GitHub holds: approve them, and follow them
        as they run."""
        assert state.merge is not None
        runs = [run.id for run in state.merge.check.waiting]
        async with self._doing(pr, "Starting CI"):
            try:
                await self.purr_app.bus.request(ApproveRuns(pr=pr.ref, runs=runs))
                state.merge = await self.purr_app.bus.request(CheckMerge(pr=pr.ref))
            except PurrError as e:
                self.notify(str(e), severity="error")
        self._follow_merge(pr, state)

    async def _rebase(self, pr: PR, state: SessionState) -> None:
        """a on the merge box, with conflicts: ask the agent to rebase the PR, in its
        conversation, as if you'd written it. Its push comes back for you to approve; then
        your approval, which was of the head before, and m."""
        assert state.merge is not None
        base = state.merge.check.base or pr.base or "its base"
        if await self.session.write(pr, rebase_request(base)):
            self.session.show_doing()

    async def _approve_to_merge(self, pr: PR, state: SessionState) -> None:
        """a on the merge box, which waits on your approval: approve the PR as it is
        (reviewed or not), and see where it stands for merging now: m merges."""
        async with self._doing(pr, "Approving"):
            try:
                await self.purr_app.bus.request(ApprovePR(pr=pr.ref))
                state.merge = await self.purr_app.bus.request(CheckMerge(pr=pr.ref))
            except PurrError as e:
                self.notify(str(e), severity="error")
        self._follow_merge(pr, state)

    async def _merge(self, pr: PR, state: SessionState) -> None:
        """Merge past what you saw, unless something new came up: then you see it again."""
        assert state.merge is not None
        request = MergePR(pr=pr.ref, seen=state.merge.concerns)
        merged = await self.purr_app.bus.request(request)
        state.merge = merged.readiness
        if merged.merged:
            self._move_on(pr, f"Merged #{pr.number} into {pr.base or 'its base'}")
        else:
            self.notify("Something changed since you looked: see it again", severity="warning")

    # -- Outside Purr --------------------------------------------------------------

    async def action_open_claude(self) -> None:
        pr = self.selected_pr()
        if not pr:
            return
        review = await self.purr_app.purr.store.latest_review(pr.ref)
        if not review or not review.session_id or not review.worktree_path:
            self.notify("No session yet. Press r to review it first.")
            return
        reviews = self.purr_app.purr.runner.get_worker(REVIEW_WORKER)
        if reviews and pr.ref in getattr(reviews, "running", set()):
            self.notify("The agent is still working on it. Open it once it's done.")
            return
        # Its worktree may have been removed (approved, say): it comes back as it was.
        try:
            worktree = (await self.purr_app.bus.request(GetWorktree(pr=pr.ref))).path
        except PurrError as e:
            self.notify(str(e), severity="warning")
            return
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
        try:
            worktree = (await self.purr_app.bus.request(GetWorktree(pr=pr.ref))).path
        except PurrError as e:
            self.notify(str(e), severity="warning")
            return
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
