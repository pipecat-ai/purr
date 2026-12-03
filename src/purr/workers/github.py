"""The GitHub worker: polls GitHub and manages the watched repos."""

import asyncio
import contextlib
import dataclasses
import time
from collections.abc import Awaitable
from datetime import UTC, datetime, timedelta

from loguru import logger
from pipecat.workers.base_worker import BaseWorker

from purr.actions import (
    ActionError,
    Commented,
    GhWriter,
    GitHubWriter,
    execute,
    post_comments,
)
from purr.git import GitError, GitRepos
from purr.github import GitHub, GitHubError, RemotePR, Snapshot, Standing
from purr.jobs import Busy, Done, Failed, Invalid, NotFound, handles
from purr.merging import blockers, concerns, conflicts, new_concerns
from purr.messages import (
    GITHUB_WORKER,
    ActionResolved,
    ApproveAction,
    ApprovePR,
    ApproveRuns,
    AssignMe,
    CheckMerge,
    ClosePR,
    CommentsChanged,
    DeleteGitHubComment,
    DismissAction,
    DismissReplies,
    DropProposedComment,
    EditGitHubComment,
    EditPRComment,
    EditProposedComment,
    FetchDetails,
    FetchedDetails,
    GetReviewThreads,
    MarkSeen,
    Merged,
    MergePR,
    MergeReadiness,
    PostComments,
    Posted,
    PostLineComment,
    PostPRComment,
    PRChanged,
    PRListUpdated,
    RemoveComment,
    ReplyToThread,
    ReviewThreads,
    SaidOnGitHub,
    SaveComment,
    Synced,
    UnwatchRepo,
    Watching,
    WatchRepo,
)
from purr.models import (
    PR,
    ActionKind,
    ActionStatus,
    DraftComment,
    GHState,
    MergeCheck,
    PendingAction,
    PRChange,
    PRRef,
    PRState,
    Remark,
    Repo,
    parse_repo_name,
)
from purr.store import Store
from purr.sync import Change, SyncPlan, missing_reviewed, moved_reviewed, not_open, plan_sync

# Between full syncs, polls only fetch PRs updated since the last sync. A full
# sync still runs on startup and this often, to catch anything search missed.
FULL_SYNC_EVERY = 15 * 60
# Search indexing lags a little behind GitHub, so incremental windows overlap.
INCREMENTAL_OVERLAP = timedelta(minutes=5)
# A PR Purr opened isn't gone while the searches don't list it yet, for this long.
OPENED_GRACE = 10 * 60


def _since(synced_at: str) -> str:
    """The ``updated:>=`` bound for an incremental search, in GitHub's format."""
    start = datetime.fromisoformat(synced_at) - INCREMENTAL_OVERLAP
    return start.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _changed(before: list[PR], plan: SyncPlan) -> set[PRRef]:
    """The PRs a poll found that are new, or were updated on GitHub since the last one."""
    updated_at = {pr.ref: pr.updated_at for pr in before}
    return {
        pr.ref
        for pr in plan.upserts
        if pr.ref not in updated_at or pr.updated_at != updated_at[pr.ref]
    }


def _needs_words(body: str, what: str = "A comment") -> None:
    if not body.strip():
        raise Invalid(f"{what} needs some words")


def _replied(old: PR, pr: PR) -> Change | None:
    """News of the replies ``pr`` has that ``old`` didn't, saying who replied."""
    new = [reply for reply in pr.replies if reply not in old.replies]
    if not new:
        return None
    by = ", ".join(dict.fromkeys(reply.author for reply in new))
    return Change(pr.ref, PRChange.REPLIED, pr.title, by=by)


class GitHubWorker(BaseWorker):
    """Keeps the store's PR list in sync with GitHub.

    Polls every ``interval`` seconds (and right away when a repo is added),
    broadcasting a :class:`PRChanged` per change it finds and a
    :class:`PRListUpdated` when anything changed. Handles the jobs that change
    GitHub or the watched repos (``WatchRepo``, ``ApproveAction``, ``MergePR``, ...).

    After a poll it reads the conversation of the PRs Purr reviewed or you took part
    in that changed (all of them on the first poll), for replies to you since your
    last word there: a PR with replies you haven't answered needs you.

    Each repo gets a full sync every ``FULL_SYNC_EVERY`` seconds; polls in between only
    fetch PRs updated since the last sync, which is usually a single cheap request. At
    startup, repos synced before first catch up that way (what changed while Purr was
    closed, a PR merged say, shows at once), and their full sync follows right after. A
    newly added repo's PRs are stored page by page as they arrive, so it shows up quickly.

    Args:
        name: Bus name.
        store: Where PRs and repos live.
        github: GitHub client.
        writer: Posts approved actions to GitHub.
        repos: Pushes the commits an approved push proposal names (none: no pushing).
        interval: Seconds between polls.
    """

    def __init__(
        self,
        name: str = GITHUB_WORKER,
        *,
        store: Store,
        github: GitHub,
        writer: GitHubWriter | None = None,
        repos: GitRepos | None = None,
        interval: float = 60.0,
    ):
        super().__init__(name)
        self._store = store
        self._github = github
        self._writer = writer or GhWriter()
        self._repos = repos
        self._interval = interval
        self._poll_now = asyncio.Event()
        # Serializes polls with repo changes, so a poll never re-adds PRs from a
        # repo that was just removed.
        self._lock = asyncio.Lock()
        self._poll_task: asyncio.Task | None = None
        self._last_full_sync: dict[str, float] = {}  # repo -> time.monotonic()
        self._caught_up = False  # whether a poll since startup brought the repos up to date
        # Followed PRs whose replies to read on the next poll; None: all of them.
        self._replies_due: set[PRRef] | None = None
        self._said: dict[PRRef, list[Remark]] = {}  # what's said on each, as last read
        self._opened: dict[PRRef, float] = {}  # PRs Purr opened -> when (time.monotonic())
        # PRs Purr reviewed for you that no longer ask for you, till what's said there is read.
        self._letting_go: set[PRRef] = set()

    async def on_activated(self, args: dict | None) -> None:
        await super().on_activated(args)
        if self._poll_task is None:
            self._poll_task = self.create_task(self._poll_loop(), f"{self}::poll")

    async def stop(self) -> None:
        if self._poll_task:
            await self.cancel_task(self._poll_task)
            self._poll_task = None
        await super().stop()

    def request_poll(self) -> None:
        """Poll as soon as possible instead of waiting for the next interval."""
        self._poll_now.set()

    async def poll(self) -> SyncPlan:
        """Fetch from GitHub, update the store and broadcast what changed: the list as soon
        as it's in, then the replies to you (reading them takes a request per 20 PRs), and
        the PRs that aren't yours now."""
        async with self._lock:
            before, plan = await self._sync()
        await self._back_to_you(plan)
        await self._broadcast(plan.changes, updated=not plan.empty)
        self._letting_go.update(plan.let_go)
        due = _changed(before, plan) | self._letting_go
        replied, replies_changed = await self._read_replies(due)
        let_go = await self._let_go()
        await self._broadcast(replied, updated=replies_changed or let_go)
        await self.send_bus_message(Synced(source=self.name))
        return plan

    async def _broadcast(self, changes: list[Change], *, updated: bool) -> None:
        """A PRChanged per change, then PRListUpdated if the list changed."""
        for change in changes:
            await self.send_bus_message(
                PRChanged(
                    source=self.name,
                    pr=str(change.pr),
                    change=change.change.value,
                    title=change.title,
                    by=change.by,
                )
            )
        if updated:
            await self.send_bus_message(PRListUpdated(source=self.name))

    async def _sync(self) -> tuple[list[PR], SyncPlan]:
        """Bring the store's PR list in line with GitHub. Call with the lock held.

        Returns the open PRs the store had before the plan was applied, and the plan.
        """
        started = datetime.now(UTC).isoformat(timespec="seconds")
        repos = await self._store.list_repos()
        watched = [repo.name for repo in repos]
        first_sync = {repo.name for repo in repos if repo.synced_at is None}
        snapshot = await self._snapshot(repos, first_sync)
        current = self._listed_yet(await self._store.open_prs(), snapshot)
        # Merged or closed, yet in the searches (they lag): open again only if it says so.
        closed = await self._store.closed_among(not_open(current, snapshot))
        # Gone from the searches, or a new head in them: what the PRs themselves say.
        lookup = [*missing_reviewed(current, snapshot, watched), *moved_reviewed(current, snapshot)]
        lookup += sorted(closed, key=str)
        statuses = await self._github.pr_statuses(lookup) if lookup else {}
        plan = plan_sync(
            current,
            snapshot,
            watched=watched,
            first_sync=first_sync,
            statuses=statuses,
            closed=closed,
        )
        await self._store.apply_sync(
            upserts=plan.upserts, deletes=plan.deletes, gh_states=plan.gh_states
        )
        now = time.monotonic()
        for name in snapshot.open:
            self._last_full_sync[name] = now
        await self._store.mark_synced([*snapshot.open, *snapshot.updates], at=started)
        self._full_sync_next(snapshot)
        return current, plan

    def _full_sync_next(self, snapshot: Snapshot) -> None:
        """After the first poll since startup, which only caught up on what changed: the
        full sync, right away."""
        if self._caught_up:
            return
        self._caught_up = True
        if snapshot.updates:
            self.request_poll()

    def _listed_yet(self, current: list[PR], snapshot: Snapshot) -> list[PR]:
        """The store's open PRs, but those Purr just opened that the searches don't list
        yet: they lag, and those aren't gone."""
        listed = {pr.ref for pr in snapshot.assigned or []}
        now = time.monotonic()
        self._opened = {
            ref: at
            for ref, at in self._opened.items()
            if ref not in listed and now - at < OPENED_GRACE
        }
        return [pr for pr in current if pr.ref not in self._opened]

    async def _snapshot(self, repos: list[Repo], first_sync: set[str]) -> Snapshot:
        """Search GitHub: everything in repos due a full sync, what changed in the rest."""
        full = [repo.name for repo in repos if self._needs_full_sync(repo)]
        incremental = {
            repo.name: _since(repo.synced_at)
            for repo in repos
            if repo.name not in full and repo.synced_at
        }

        async def on_page(repo: str, prs: list[RemotePR]) -> None:
            # Show a brand new repo's PRs as they arrive. Upserting them is
            # safe before the poll completes; removals wait for the end.
            if repo not in first_sync:
                return
            me = await self._github.viewer_login()
            await self._store.apply_sync(upserts=[pr.to_pr(me) for pr in prs])
            await self.send_bus_message(PRListUpdated(source=self.name))

        return await self._github.snapshot(full, incremental, on_page=on_page)

    async def _read_replies(self, changed: set[PRRef]) -> tuple[list[Change], bool]:
        """Read what others said to you, and your verdict, on PRs Purr reviewed or you took
        part in that changed (all of them, the first time).

        Returns the PRs with new replies, and whether any PR's replies, verdict or state
        changed.
        """
        followed = {
            pr.ref: pr
            for pr in await self._store.open_prs()
            if pr.state != PRState.NOT_REVIEWED or pr.involved
        }
        due = set(followed) if self._replies_due is None else self._replies_due | changed
        asked = datetime.now(UTC).isoformat(timespec="seconds")
        found = await self._fetch_standing(due & followed.keys())
        news, any_changed = [], False
        for ref, standing in found.items():
            await self._said_changed(ref, standing.said)
            old = followed[ref]
            await self._store.set_replies(ref, standing.replies)
            await self._store.set_verdict(ref, standing.verdict, read_at=asked)
            pr = await self._store.get_pr(ref)
            if pr is None or (pr.replies, pr.verdict) == (old.replies, old.verdict):
                continue
            any_changed = True
            if change := _replied(old, pr):
                news.append(change)
            if pr.verdict != old.verdict:
                await self._verdict_given(pr)
            await self._needs_you_if_replied(pr)
        return news, any_changed

    async def _said_changed(self, ref: PRRef, said: list[Remark]) -> None:
        """Everything said on the PR, for its agent, if it changed since the last poll."""
        if self._said.get(ref, []) == said:
            return
        self._said[ref] = said
        await self.send_bus_message(SaidOnGitHub(source=self.name, pr=str(ref), said=said))

    async def _fetch_standing(self, due: set[PRRef]) -> dict[PRRef, Standing]:
        """Replies to you, and your verdict, on the PRs that are due; any GitHub didn't
        answer for stay due."""
        if not due:
            self._replies_due = set()
            return {}
        try:
            found = await self._github.standing(sorted(due))
        except GitHubError as e:
            logger.warning(f"Couldn't read replies on {len(due)} PRs: {e}")
            self._replies_due = due  # next time
            return {}
        self._replies_due = due - found.keys()
        return found

    async def _verdict_given(self, pr: PR) -> None:
        """You gave your verdict on the PR as it is, on GitHub: what the agent proposed to
        approve it or request changes is moot (its other proposals still wait on you). On
        your own PR, a reviewer gave theirs: where it rests may change (changes requested:
        your turn)."""
        if pr.authored:
            await self._rest_again(pr)
            return
        if not pr.verdict or pr.verdict.head != pr.head_sha:
            return
        for action in await self._store.pending_actions(pr.ref):
            if action.kind.verdict:
                await self._dismiss(action.id)

    async def _rest_again(self, pr: PR) -> None:
        """Your own PR, done (waiting for a review, or to merge): where it rests now."""
        if pr.state == PRState.DONE and not await self._store.running(pr.ref):
            await self._store.set_pr_state(pr.ref, await self._store.resting_state(pr.ref))

    async def _dismiss(self, action_id: str) -> None:
        """Dismiss a proposal, if it's still pending."""
        action = await self._store.transition_action(
            action_id, expected=ActionStatus.PENDING, new=ActionStatus.DISMISSED
        )
        if action:
            await self.send_bus_message(
                ActionResolved(
                    source=self.name, pr=str(action.pr), action_id=action_id, approved=False
                )
            )

    async def _back_to_you(self, plan: SyncPlan) -> None:
        """New commits on a PR you'd finished (approved, or requested changes): your verdict
        was of what it was, so it needs you again. With auto-review, the lead re-reviews it
        too. Not your own, which you gave no verdict: they rest where they did."""
        for change in plan.changes:
            if change.change != PRChange.NEW_COMMITS:
                continue
            pr = await self._store.get_pr(change.pr)
            if pr and pr.state == PRState.DONE and not pr.authored:
                await self._store.set_pr_state(pr.ref, PRState.NEEDS_YOU)

    async def _let_go(self) -> bool:
        """The PRs Purr reviewed for you that no longer ask for you (see purr.sync), once
        what's said on them is read (if it couldn't be, next poll). Those you had no part in
        aren't yours now: each goes back to not reviewed (to Others reviewing, if someone
        else is on it), what its agent proposed dismissed. Its review stays. Returns whether
        any went back."""
        read = self._letting_go - (self._replies_due or set())
        self._letting_go -= read
        let_go = [ref for ref in read if await self._not_yours(ref)]
        for ref in let_go:
            for action in await self._store.pending_actions(ref):
                await self._dismiss(action.id)
            await self._store.set_pr_state(ref, PRState.NOT_REVIEWED)
        return bool(let_go)

    async def _not_yours(self, ref: PRRef) -> bool:
        """Purr's review of it still waits on you, it still doesn't ask for you, and you had
        no part in it on GitHub (nothing said, no verdict), nor has an agent now."""
        pr = await self._store.get_pr(ref)
        if pr is None or pr.state != PRState.NEEDS_YOU or pr.requested_from_me:
            return False
        said = any(remark.yours for remark in self._said.get(ref, []))
        if pr.assigned_to_me or pr.verdict or said:
            return False
        return not await self._store.running(ref)

    async def _needs_you_if_replied(self, pr: PR) -> None:
        """A PR with replies to you needs you; once none are left, it settles back."""
        if pr.replies and pr.state in (PRState.DONE, PRState.NOT_REVIEWED):
            await self._store.set_pr_state(pr.ref, PRState.NEEDS_YOU)
        elif not pr.replies:
            await self._settle(pr)

    async def _settle(self, pr: PR) -> None:
        """Where it rests, if it needed you and no agent is at it: done once you've given
        your verdict, not reviewed if only replies on GitHub brought a PR Purr never
        reviewed here, else it still needs you (see Store.resting_state). Not reviewed,
        it's done once you've given your verdict: you approved it without a review."""
        if pr.state not in (PRState.NEEDS_YOU, PRState.NOT_REVIEWED):
            return
        if pr.gh_state != GHState.OPEN or await self._store.running(pr.ref):
            return
        if pr.state == PRState.NEEDS_YOU:
            await self._store.set_pr_state(pr.ref, await self._store.resting_state(pr.ref))
        elif await self._store.decided(pr.ref):
            await self._store.set_pr_state(pr.ref, PRState.DONE)

    def _needs_full_sync(self, repo: Repo) -> bool:
        """A repo never synced, or not fully for a while. At startup, one synced before
        first catches up on what changed since (one quick search, where a full sync can
        take a request per 100 open PRs, one after another)."""
        if repo.synced_at is None:
            return True
        last = self._last_full_sync.get(repo.name)
        if last is None:
            return self._caught_up
        return time.monotonic() - last > FULL_SYNC_EVERY

    async def _poll_loop(self) -> None:
        while True:
            self._poll_now.clear()
            try:
                await self.poll()
            except GitHubError as e:
                logger.warning(f"GitHub poll failed: {e}")
            except Exception:
                logger.exception("GitHub poll failed")
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._poll_now.wait(), self._interval)

    @handles(WatchRepo)
    async def watch_repo(self, request: WatchRepo) -> Watching:
        try:
            name = parse_repo_name(request.repo)
        except ValueError as e:
            raise Invalid(str(e)) from e
        try:
            canonical = await self._github.repo_name(name)
        except GitHubError as e:
            raise Failed(str(e)) from e
        if canonical is None:
            raise NotFound(f"Can't find {name} on GitHub (or you don't have access)")
        async with self._lock:
            await self._store.add_repo(canonical)
        await self.send_bus_message(PRListUpdated(source=self.name))
        self.request_poll()
        return Watching(repo=canonical)

    @handles(UnwatchRepo)
    async def unwatch_repo(self, request: UnwatchRepo) -> Done:
        async with self._lock:
            removed = await self._store.remove_repo(request.repo)
        if not removed:
            raise NotFound(f"{request.repo} isn't being watched")
        await self.send_bus_message(PRListUpdated(source=self.name))
        return Done()

    # -- Writes the user asked for -------------------------------------------------

    @handles(MarkSeen)
    async def mark_seen(self, request: MarkSeen) -> Done:
        await self._store.mark_seen(request.pr)
        return Done()

    @handles(DismissReplies)
    async def dismiss_replies(self, request: DismissReplies) -> Done:
        await self._store.dismiss_replies(request.pr)
        if pr := await self._store.get_pr(request.pr):
            await self._settle(pr)
        await self.send_bus_message(PRListUpdated(source=self.name))
        return Done()

    @handles(AssignMe)
    async def assign_me(self, request: AssignMe) -> Done:
        ref = request.pr
        try:
            await self._writer.assign_self(ref)
        except ActionError as e:
            raise Failed(f"Couldn't assign you: {e}") from e
        # Show it right away; the next poll confirms it.
        pr = await self._store.get_pr(ref)
        if pr and not pr.assigned_to_me:
            me = await self._github.viewer_login()
            mine = dataclasses.replace(pr, assigned_to_me=True, assignees=(*pr.assignees, me))
            await self._store.apply_sync(upserts=[mine])
            await self.send_bus_message(PRListUpdated(source=self.name))
        self.request_poll()
        return Done()

    # -- Reads for the UIs ------------------------------------------------------------

    @handles(FetchDetails)
    async def fetch_details(self, request: FetchDetails) -> FetchedDetails:
        try:
            details = await self._github.pr_details(request.prs)
        except GitHubError as e:
            raise Failed(f"Couldn't read the PR from GitHub: {e}") from e
        return FetchedDetails(details={str(ref): d for ref, d in details.items()})

    # -- Approved actions --------------------------------------------------------

    @handles(ApproveAction)
    async def approve_action(self, request: ApproveAction) -> Posted:
        return await self._approve(request.action_id)

    async def _approve(self, action_id: str) -> Posted:
        """Carry out a pending action you approved: post it, push it, or close the PR."""
        # Claiming it first means approving twice (keys and voice at once) posts once.
        action = await self._store.transition_action(
            action_id, expected=ActionStatus.PENDING, new=ActionStatus.APPROVED
        )
        if action is None:
            raise NotFound("That action was already decided, or doesn't exist")
        carry_out = {
            ActionKind.PUSH: self._push,
            ActionKind.CLOSE: self._close,
            ActionKind.NEW_PR: self._open_pr,
        }
        posted = await carry_out.get(action.kind, self._post)(action)
        await self._resolved(action.pr, action_id, approved=True)
        return posted

    @handles(ApprovePR)
    async def approve_pr(self, request: ApprovePR) -> Posted:
        """Your verdict, reviewed or not: an approval, posted as an approved proposal is
        (what you say on it, or LGTM, at the PR's head), so the PR is done and can be
        merged. What the agent proposed is dismissed: approving it is your decision."""
        pr = await self._verdict_on(request.pr)
        if pr.authored:
            raise Invalid("GitHub doesn't let you approve your own PR")
        action = await self._store.add_pending_action(
            pr.ref, kind=ActionKind.APPROVE, description="Approve", payload={"body": request.body}
        )
        return await self._approve(action.id)

    @handles(ClosePR)
    async def close_pr(self, request: ClosePR) -> Posted:
        """Close the PR, reviewed or not: as an approved close proposal is (what you say on
        it, as a comment, then the close). What the agent proposed is dismissed: closing it
        is your decision."""
        pr = await self._verdict_on(request.pr)
        action = await self._store.add_pending_action(
            pr.ref, kind=ActionKind.CLOSE, description="Close", payload={"body": request.body}
        )
        return await self._approve(action.id)

    async def _verdict_on(self, ref: PRRef) -> PR:
        """The PR, open, with the agent not at work on it, for your own verdict: what the
        agent proposed on it is dismissed."""
        pr = await self._store.get_pr(ref)
        if pr is None:
            raise NotFound(f"Purr doesn't know {ref}")
        if pr.gh_state != GHState.OPEN:
            raise Invalid(f"#{pr.number} is {pr.gh_state.value} already")
        if await self._store.running(pr.ref):
            raise Busy("The agent's at work on it: stop it first (esc)")
        for action in await self._store.pending_actions(pr.ref):
            await self._dismiss(action.id)
        return pr

    async def _post(self, action: PendingAction) -> Posted:
        """Post an approved review, with your inline comments, as you."""
        pr = await self._store.get_pr(action.pr)
        head_sha = pr.head_sha if pr else ""
        mine = await self._store.draft_comments(action.pr)
        here = [comment for comment in mine if comment.head_sha == head_sha]
        try:
            posted = await execute(self._writer, action, head_sha=head_sha, mine=here)
        except Commented as e:
            await self._commented(action, here)
            raise Failed(f"Commented, but GitHub didn't close it: {e}") from e
        except ActionError as e:
            await self._retry_later(action)
            raise Failed(f"GitHub didn't take it: {e}") from e
        await self._store.transition_action(
            action.id,
            expected=ActionStatus.APPROVED,
            new=ActionStatus.EXECUTED,
            posted_head=head_sha or None,  # an approval is of this commit
        )
        await self._store.remove_comments(comment.id for comment in here)
        # Yours on earlier commits: a review of their own each, on the commit they're on.
        warnings = [*posted.warnings, *await self._post_older(action.pr, mine, head_sha)]
        await self._store.dismiss_replies(action.pr)  # you've had your say
        return Posted(url=posted.url, warnings=warnings)

    async def _close(self, action: PendingAction) -> Posted:
        """Close the PR, after what the approved proposal says, as you."""
        posted = await self._post(action)
        await self._ended(action.pr, GHState.CLOSED)
        return posted

    async def _open_pr(self, action: PendingAction) -> Posted:
        """Push the agent's commit to a new branch in the repo, and open a PR from it, as
        you, assigned to you, so Purr lists it as yours. If either fails, the proposal
        waits again: trying again pushes only if the branch isn't there yet."""
        new, repo = action.payload, action.pr.repo
        try:
            await self._clones().push_branch(repo, new["commit"], new["branch"])
            number, url = await self._writer.open_pr(
                repo, head=new["branch"], base=new["base"], title=new["title"], body=new["body"]
            )
        except (GitError, ActionError) as e:
            await self._retry_later(action)
            raise Failed(f"Couldn't open the PR: {e}") from e
        await self._store.transition_action(
            action.id, expected=ActionStatus.APPROVED, new=ActionStatus.EXECUTED
        )
        opened = PRRef(repo, number)
        try:
            await self._writer.assign_self(opened)
        except ActionError as e:
            return Posted(url=url, warnings=[f"Couldn't assign you: {e}"], opened=str(opened))
        await self._list_opened(opened, new, url)
        return Posted(url=url, opened=str(opened))

    async def _list_opened(self, ref: PRRef, new: dict, url: str) -> None:
        """A PR you just opened, assigned to you, in the list right away: the searches lag."""
        me = await self._github.viewer_login()
        now = datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")
        pr = PR(
            repo=ref.repo, number=ref.number, title=new["title"], author=me, url=url,
            head_sha=new["commit"], updated_at=now, created_at=now, base=new["base"],
            assignees=(me,), assigned_to_me=True, authored=True,
        )  # fmt: skip
        await self._store.apply_sync(upserts=[pr])
        self._opened[ref] = time.monotonic()
        await self._pr_at(ref, new["commit"])
        self.request_poll()

    async def _pr_at(self, ref: PRRef, commit: str) -> None:
        """The PR's head in the clone, which has it, so its diff needn't wait for GitHub."""
        try:
            if self._repos:
                await self._repos.pr_at(ref, commit)
        except GitError as e:  # the next sync brings it all the same
            logger.warning(f"Couldn't point {ref} at {commit[:7]} in the clone: {e}")

    async def _commented(self, action: PendingAction, posted: list[DraftComment]) -> None:
        """A close whose comment went up (with your comments, ``posted``), but not the close:
        trying again only closes it."""
        await self._retry_later(action)
        await self._store.set_action_payload(action.id, {"commented": True})
        await self._store.remove_comments(comment.id for comment in posted)

    def _clones(self) -> GitRepos:
        """Where Purr pushes from (a GitError if it can't push here)."""
        if self._repos is None:
            raise GitError("Purr can't push from here")
        return self._repos

    async def _push(self, action: PendingAction) -> Posted:
        """Push the commits an approved proposal names to the PR's branch, as you: only if
        it's still at the head they were made on, so nobody's work is overwritten."""
        push = action.payload
        try:
            await self._clones().push(
                action.pr,
                push["commit"],
                repo=push["repo"],
                branch=push["branch"],
                onto=push["onto"],
            )
        except GitError as e:
            await self._retry_later(action)
            raise Failed(f"Couldn't push: {e}") from e
        await self._store.transition_action(
            action.id, expected=ActionStatus.APPROVED, new=ActionStatus.EXECUTED,
            posted_head=push["onto"],
        )  # fmt: skip
        # Its head now, right away: an approval next is of what you pushed.
        await self._store.pushed(action.pr, push["commit"])
        self.request_poll()
        ref = action.pr
        return Posted(
            url=f"https://github.com/{ref.repo}/pull/{ref.number}/commits/{push['commit']}"
        )

    async def _retry_later(self, action: PendingAction) -> None:
        """An approved action that didn't go through: back to pending, to try again."""
        await self._store.transition_action(
            action.id, expected=ActionStatus.APPROVED, new=ActionStatus.PENDING
        )

    async def _post_older(self, ref: PRRef, mine: list[DraftComment], head_sha: str) -> list[str]:
        """Post your comments on commits other than ``head_sha``; what didn't go through."""
        try:
            await self._post_mine(ref, [c for c in mine if c.head_sha != head_sha])
        except ActionError as e:
            return [f"Your comments on an earlier commit didn't go through: {e}"]
        return []

    async def _post_mine(self, ref: PRRef, mine: list[DraftComment]) -> str:
        """Your comments, a review per commit they're on, each forgotten once posted."""
        url = ""
        for head in dict.fromkeys(comment.head_sha for comment in mine):
            on_it = [comment for comment in mine if comment.head_sha == head]
            url = await post_comments(self._writer, ref, on_it) or url
            await self._store.remove_comments(comment.id for comment in on_it)
        if mine:
            await self.send_bus_message(CommentsChanged(source=self.name, pr=str(ref)))
        return url

    # -- Inline comments ------------------------------------------------------------

    @handles(GetReviewThreads)
    async def get_review_threads(self, request: GetReviewThreads) -> ReviewThreads:
        try:
            return ReviewThreads(threads=await self._github.review_threads(request.pr))
        except GitHubError as e:
            raise Failed(f"Couldn't read its review threads: {e}") from e

    @handles(SaveComment)
    async def save_comment(self, request: SaveComment) -> Done:
        _needs_words(request.body)
        if request.comment_id is not None:
            await self._store.edit_comment(request.comment_id, request.body)
        else:
            await self._store.save_comment(
                request.pr,
                path=request.path,
                line=request.line,
                side=request.side,
                body=request.body,
                head_sha=request.head_sha,
                start_line=request.start_line,
                start_side=request.start_side,
            )
        await self.send_bus_message(CommentsChanged(source=self.name, pr=str(request.pr)))
        return Done()

    @handles(RemoveComment)
    async def remove_comment(self, request: RemoveComment) -> Done:
        await self._store.remove_comments([request.comment_id])
        await self.send_bus_message(CommentsChanged(source=self.name, pr=str(request.pr)))
        return Done()

    @handles(EditProposedComment)
    async def edit_proposed_comment(self, request: EditProposedComment) -> Done:
        _needs_words(request.body)
        action, comments = await self._proposed(request.pr, request.index)
        comments[request.index] = {**comments[request.index], "body": request.body}
        await self._propose(action, comments)
        return Done()

    @handles(ReplyToThread)
    async def reply_to_thread(self, request: ReplyToThread) -> Posted:
        _needs_words(request.body, "A reply")
        return await self._posting(self._writer.reply_to_thread(request.thread_id, request.body))

    @handles(EditGitHubComment)
    async def edit_github_comment(self, request: EditGitHubComment) -> Posted:
        _needs_words(request.body)
        return await self._posting(
            self._writer.edit_review_comment(request.comment_id, request.body)
        )

    @handles(PostLineComment)
    async def post_line_comment(self, request: PostLineComment) -> Posted:
        _needs_words(request.body)
        comment = {"path": request.path, "line": request.line, "side": request.side,
                   "body": request.body}  # fmt: skip
        if request.start_line is not None and request.start_line != request.line:
            comment |= {"start_line": request.start_line, "start_side": request.start_side}
        return await self._posting(
            self._writer.post_line_comment(request.pr, comment, commit_id=request.head_sha)
        )

    @handles(PostPRComment)
    async def post_pr_comment(self, request: PostPRComment) -> Posted:
        _needs_words(request.body)
        return await self._posting(self._writer.post_pr_comment(request.pr, request.body))

    @handles(EditPRComment)
    async def edit_pr_comment(self, request: EditPRComment) -> Posted:
        _needs_words(request.body)
        return await self._posting(self._writer.edit_pr_comment(request.comment_id, request.body))

    @handles(DeleteGitHubComment)
    async def delete_github_comment(self, request: DeleteGitHubComment) -> Done:
        await self._posting(
            self._writer.delete_comment(request.comment_id, on_line=request.on_line)
        )
        return Done()

    async def _posting(self, writing: Awaitable[str | None]) -> Posted:
        """What writing to GitHub came to (its URL), or why it didn't."""
        try:
            return Posted(url=await writing or "")
        except ActionError as e:
            raise Failed(f"GitHub didn't take it: {e}") from e

    @handles(DropProposedComment)
    async def drop_proposed_comment(self, request: DropProposedComment) -> Done:
        action, comments = await self._proposed(request.pr, request.index)
        del comments[request.index]
        await self._propose(action, comments)
        return Done()

    async def _proposed(self, ref: PRRef, index: int) -> tuple[PendingAction, list[dict]]:
        """The pending proposal on a PR and its inline comments, which has one at ``index``."""
        actions = await self._store.pending_actions(ref)
        comments = list(actions[0].payload.get("comments") or []) if actions else []
        if not 0 <= index < len(comments):
            raise NotFound("That proposed comment isn't there any more")
        return actions[0], comments

    async def _propose(self, action: PendingAction, comments: list[dict]) -> None:
        """The proposal with these inline comments now."""
        await self._store.set_action_payload(action.id, {**action.payload, "comments": comments})
        await self.send_bus_message(CommentsChanged(source=self.name, pr=str(action.pr)))

    @handles(PostComments)
    async def post_your_comments(self, request: PostComments) -> Posted:
        """Your comments on their own, as a review comment: not a verdict, so the PR still
        needs you, unless you'd given one at its head."""
        mine = await self._store.draft_comments(request.pr)
        if not mine:
            raise NotFound("You have no comments on it to post")
        try:
            url = await self._post_mine(request.pr, mine)
        except ActionError as e:
            raise Failed(f"GitHub didn't take them: {e}") from e
        await self._store.dismiss_replies(request.pr)  # you've had your say
        if pr := await self._store.get_pr(request.pr):
            await self._settle(pr)
        await self.send_bus_message(PRListUpdated(source=self.name))
        return Posted(url=url)

    @handles(DismissAction)
    async def dismiss_action(self, request: DismissAction) -> Done:
        """You dismissed what the agent proposed. A push: its commits are dropped too, the
        PR's worktree back on the head they were made on (kept, see GitRepos.drop)."""
        action = await self._store.transition_action(
            request.action_id, expected=ActionStatus.PENDING, new=ActionStatus.DISMISSED
        )
        if action is None:
            raise NotFound("That action was already decided, or doesn't exist")
        try:
            if action.kind == ActionKind.PUSH and self._repos:
                await self._repos.drop(action.pr, action.payload["onto"])
        except GitError as e:
            raise Failed(f"Couldn't drop the agent's commits: {e}") from e
        finally:
            await self._resolved(action.pr, request.action_id, approved=False)
        return Done()

    # -- Merging ----------------------------------------------------------------

    @handles(CheckMerge)
    async def check_merge(self, request: CheckMerge) -> MergeReadiness:
        return await self._readiness(request.pr)

    @handles(ApproveRuns)
    async def approve_runs(self, request: ApproveRuns) -> Done:
        """Let GitHub run the workflows it holds on the PR: each run's approved on its own,
        as GitHub's button does, all at once."""
        approvals = (self._writer.approve_run(request.pr.repo, run) for run in request.runs)
        try:
            await asyncio.gather(*approvals)
        except ActionError as e:
            raise Failed(f"GitHub didn't run CI: {e}") from e
        return Done()

    @handles(MergePR)
    async def merge_pr(self, request: MergePR) -> Merged:
        """Merge what you approved, at the commit you approved, if nothing new came up since
        you looked: checked again here, since CI and the PR move on their own."""
        readiness = await self._readiness(request.pr)
        if readiness.blockers:
            raise Busy(readiness.blockers[0])
        if new_concerns(readiness.concerns, request.seen):
            return Merged(merged=False, readiness=readiness)
        check = readiness.check
        try:
            # Only at that commit: GitHub refuses if the PR moved on meanwhile.
            await self._writer.merge(
                request.pr,
                node_id=check.node_id,
                method=check.method,
                sha=check.head_sha,
                email=readiness.email,
            )
        except ActionError as e:
            raise Failed(f"GitHub didn't merge it: {e}") from e
        await self._ended(request.pr, GHState.MERGED)
        return Merged(merged=True, method=check.method)

    async def _readiness(self, ref: PRRef) -> MergeReadiness:
        """Where the open PR stands for merging, fresh from GitHub."""
        pr = await self._store.get_pr(ref)
        if pr is None or pr.gh_state != GHState.OPEN:
            raise NotFound(f"{ref} isn't open")
        try:
            check = await self._github.merge_check(ref)
        except GitHubError as e:
            raise Failed(f"Couldn't read the PR from GitHub: {e}") from e
        if check is None:
            raise NotFound(f"GitHub doesn't show {ref}")
        if check.head_sha != pr.head_sha:
            self.request_poll()  # commits Purr hasn't seen: they bring it back for review
        approved = await self._store.approved_head(ref)
        me = await self._github.viewer_login()
        return MergeReadiness(
            check=check,
            blockers=blockers(check, approved, yours=pr.authored),
            concerns=concerns(check, me),
            email=await self._repos.email(ref.repo) if self._repos else "",
            rebase=conflicts(check) and check.pushable and await self._talked(ref),
            approve=await self._approvable(pr, check, approved),
            yours=pr.authored,
        )

    async def _approvable(self, pr: PR, check: MergeCheck, approved: str | None) -> bool:
        """You can approve it as it is from the merge box: it isn't yours, you haven't, Purr
        knows its head (that's what an approval is of), and nothing's proposed on it to
        decide first."""
        if pr.authored or approved == check.head_sha or check.head_sha != pr.head_sha:
            return False
        return not await self._store.pending_actions(pr.ref)

    async def _talked(self, ref: PRRef) -> bool:
        """It's been reviewed here: there's a conversation with its agent to ask in."""
        review = await self._store.latest_review(ref)
        return bool(review and review.session_id)

    async def _ended(self, ref: PRRef, state: GHState) -> None:
        """Show it merged or closed right away; the next poll would only find it out."""
        await self._store.apply_sync(gh_states={ref: state})
        pr = await self._store.get_pr(ref)
        title = pr.title if pr else ""
        what = PRChange.MERGED if state == GHState.MERGED else PRChange.CLOSED
        change = PRChanged(source=self.name, pr=str(ref), change=what.value, title=title)
        await self.send_bus_message(change)
        await self.send_bus_message(PRListUpdated(source=self.name))

    async def _resolved(self, ref: PRRef, action_id: str, *, approved: bool) -> None:
        # Nothing left to decide: done after a verdict, else it still needs you.
        if pr := await self._store.get_pr(ref):
            await self._settle(pr)
        await self.send_bus_message(
            ActionResolved(source=self.name, pr=str(ref), action_id=action_id, approved=approved)
        )
        await self.send_bus_message(PRListUpdated(source=self.name))
