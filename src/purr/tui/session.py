"""The PR session pane: a Claude Code-style view of a PR's agent session."""

import asyncio
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, cast

from rich.console import Group
from rich.text import Text
from textual import on
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Vertical
from textual.widgets import OptionList, RichLog, Static, TextArea
from textual.widgets.option_list import Option

from purr.jobs import PurrError
from purr.messages import (
    ListRepoSkills,
    MergeReadiness,
    PermissionRequest,
    PlanReviews,
    SendMessage,
    SetModel,
    SuggestPrompt,
)
from purr.models import (
    PR,
    ActionKind,
    Depth,
    DraftComment,
    GHState,
    Outcome,
    PendingAction,
    PRDetails,
    PRRef,
    PRState,
    Quote,
    Reply,
    Review,
    ReviewPlan,
    ReviewStatus,
)
from purr.review.questions import answer_to, labels
from purr.review.skills import RepoSkill
from purr.tui.commands import (
    DECISION_NAMES,
    PURR_NAMES,
    Command,
    parse,
    render_cost,
    render_help,
    suggestions,
)
from purr.tui.editor import shown
from purr.tui.entries import proposal_in, render_entry, short
from purr.tui.keyhelp import KEYS
from purr.tui.keys import pane_keys
from purr.tui.merge_box import (
    SPIN_SECONDS,
    can_approve,
    can_rebase,
    can_run_ci,
    render_merge,
    settling,
)
from purr.tui.overview import details_line, render_overview
from purr.tui.prompt import HistorySearchScreen, PromptArea
from purr.tui.theme import palette, theme_names
from purr.tui.transcript import Transcript
from purr.tui.working import Working
from purr.workers.reviews import STOPPED

if TYPE_CHECKING:
    from purr.tui.app import PurrApp


def number_style() -> str:
    """PR numbers' style, wherever they show."""
    return f"bold {palette().number}"


# What a does to a proposal, by its kind, as ? and the Needs you note say it; and the
# command it runs, the one you'd type to post it (see PRKeys.decide).
A_DOES = {
    ActionKind.COMMENT: "Post comment",
    ActionKind.APPROVE: "Approve PR",
    ActionKind.REQUEST_CHANGES: "Request changes",
    ActionKind.PUSH: "Push",
    ActionKind.MERGE: "Merge",
    ActionKind.CLOSE: "Close PR",
    ActionKind.NEW_PR: "Open PR",
}
POSTED_BY = {
    ActionKind.COMMENT: "comment",
    ActionKind.APPROVE: "approve",
    ActionKind.REQUEST_CHANGES: "request-changes",
    ActionKind.PUSH: "push",
    ActionKind.MERGE: "merge",
    ActionKind.CLOSE: "close",
    ActionKind.NEW_PR: "open-pr",
}
_NOTHING = ("", "")  # a or x has nothing to do


def needs_you_for(
    pr: PR, ask: PermissionRequest | None, proposal: ActionKind | None, *, drafted: bool,
    failed: bool,
) -> str:  # fmt: skip
    """What a PR in Needs you waits on you for, in a few words, the most pressing first (as
    the decision box asks): the agent's question, its proposal (what a does), your
    comments, replies, a failed review; else, your verdict (or, on your own PR, the
    changes a reviewer requested)."""
    if ask:
        return f"Asks: {short(ask.description, 80)}"
    if proposal:
        return f"{A_DOES[proposal]}?"
    if drafted:
        return "Post your comments?"
    if pr.replies:
        return replied(pr.replies)
    if failed:
        return "Review failed"
    if pr.authored:
        return "Changes requested"
    moved_on = pr.verdict is not None and pr.verdict.head != pr.head_sha
    return "New commits since your verdict" if moved_on else "No verdict yet"


@dataclass
class SessionState:
    """What the UI keeps about a PR's session between redraws."""

    entries: list[dict] | None = None  # None until the transcript is loaded
    partial: dict | None = None  # what the agent's still writing, till the whole of it comes
    progress: str | None = None  # what the review's doing; None once nothing is
    waiting: bool = False  # it waits on you, or for its turn: nothing works on it yet
    since: float | None = None  # when the agent started working (monotonic)
    background: int = 0  # its tasks (agents, commands) still running in the background
    ask: PermissionRequest | None = None
    answers: dict[str, str] = field(default_factory=dict)  # yours so far, to what ask asks
    ticked: set[int] = field(default_factory=set)  # options ticked (1–9), where it takes several
    details_error: str | None = None  # why the description couldn't be loaded
    approved: str | None = None  # the commit you approved it at (your latest verdict)
    merge: MergeReadiness | None = None  # where it stands for merging, since you pressed m
    following: bool = False  # GitHub's asked again till the merge box settles (PRKeys)
    head: str = ""  # the PR's head when last shown: a new one, and the merge box goes
    mine: list[DraftComment] = field(default_factory=list)  # your comments, not posted yet
    actions: list[PendingAction] = field(default_factory=list)  # what it proposes, as last read
    verdict_due: bool = False  # it waits for your verdict alone (see approves)
    issues: bool = False  # its latest review found issues
    quote: Quote | None = None  # the lines of the diff you're asking about, if any
    suggestion: str = ""  # what you might ask next (purr.suggest)
    suggested_at: int | None = None  # how far the transcript was when it was asked for
    doing: str = ""  # what you asked for that's under way (``Pushing``), till it's done
    doing_since: float = 0.0  # since when (monotonic)
    armed: str = ""  # "a again: push", once a or x is pressed, till it's pressed again
    pressed: str = ""  # which key that was (a, x, or an option's number: it's highlighted)

    def suggested(self) -> str:
        """The suggestion, if it's still for where the conversation is."""
        return self.suggestion if self.suggested_at == len(self.entries or []) else ""

    def a_does(self) -> str:
        """What a does now, as its key says it ("" for nothing)."""
        return self.a_offers()[1]

    def question(self) -> dict | None:
        """The agent's question you're on, if it asks you something (one at a time)."""
        asked = self.ask.questions if self.ask else []
        return asked[len(self.answers)] if len(self.answers) < len(asked) else None

    def picked(self) -> str:
        """The options ticked, as you'd write them: ``1 3``."""
        return " ".join(str(number) for number in sorted(self.ticked))

    def a_offers(self) -> tuple[str, str]:
        """What a does now: the command it runs (PRKeys.decide), and how its key says it
        (none for nothing): allow what the agent asks, run the CI the merge box says GitHub
        holds, ask the agent to rebase the PR as it offers, do what the agent proposes, or
        post your comments. To the agent's questions, it answers with the options ticked,
        where it takes several (1–9 answer the rest)."""
        if self.ask and self.ask.questions:
            question = self.question()
            if not question or not self.ticked:
                return _NOTHING
            return "answer", f"Answer “{answer_to(question, self.picked())}”"
        if self.ask:
            return "allow", "Allow once"
        if self.doing or self.progress:  # being done, or the agent's still at it: wait
            return _NOTHING
        if can_run_ci(self.merge):
            return "run-ci", "Run CI"
        if can_rebase(self.merge):
            return "rebase", "Rebase"
        if can_approve(self.merge):
            return "approve", "Approve PR"
        if self.actions:  # what the agent proposes (the oldest)
            kind = self.actions[0].kind
            return POSTED_BY[kind], A_DOES[kind]
        if self.mine:
            return "comment", "Post comments"
        return ("approve", "Approve PR") if self.approves else _NOTHING

    def x_offers(self, *, replies: bool) -> tuple[str, str]:
        """What x does now, as a_offers says a's: deny what the agent asks (skip its
        questions), leave where the PR stands for merging, dismiss what the agent proposes
        (its commits, for a push), or say the replies to you need no answer."""
        if self.ask:
            return "deny", "Skip" if self.ask.questions else "Deny"
        if self.doing:
            return _NOTHING
        if self.merge:
            return "dismiss", "Leave it"
        if self.progress:
            return _NOTHING
        if self.actions:
            push = self.actions[0].kind == ActionKind.PUSH
            return "dismiss", "Drop the agent's commits" if push else "Dismiss"
        return ("dismiss", "No reply needed") if replies else _NOTHING

    @property
    def approves(self) -> bool:
        """a approves the PR: it waits for your verdict alone, and its review found no
        issues. One that did (redundant, say) would be approved against what the agent
        said: what to do instead is the agent's to propose, as you ask."""
        return self.verdict_due and not self.issues

    @property
    def working(self) -> bool:
        """The agent's at it (not waiting on you, or for its turn): the spinners spin."""
        return bool(self.progress) and self.since is not None and not self.waiting and not self.ask


def replied(replies: Sequence[Reply]) -> str:
    """'alice replied', 'alice and bob replied (3)'."""
    authors = list(dict.fromkeys(reply.author for reply in replies))
    who = authors[0] if len(authors) == 1 else f"{', '.join(authors[:-1])} and {authors[-1]}"
    return f"{who} replied" + (f" ({len(replies)})" if len(replies) > 1 else "")


def render_replies(replies: Sequence[Reply], shown: int = 3) -> Text:
    """What others said to you since your last word, the latest few, and what x does."""
    text = Text(f"{replied(replies)}:", style="bold")
    for reply in replies[-shown:]:
        where = f" · {reply.where}" if reply.where else ""
        body = " ".join(reply.body.split())
        text.append(f"\n  {reply.author}{where}: ", style="cyan")
        text.append(short(body, 110))
    if len(replies) > shown:
        text.append(f"\n  and {len(replies) - shown} before", style="dim")
    text.append("\n[x] no reply needed", style="bold")
    text.append("   or answer: here (ask the agent) or on GitHub", style="dim")
    return text


def outcome_mark(outcome: Outcome) -> Text:
    """What a review found, at a glance: ✓ nothing (nits don't count), ● issues."""
    return Text("●", style="bold red") if outcome.found else Text("✓", style="bold green")


def _review_status(pr: PR, review: Review | None, outcome: Outcome, state: SessionState) -> Text:
    """The header's line on the review: waiting on you, at work, how it went, or not done."""
    if state.ask and state.ask.questions:
        return Text("⚠ The agent asks you something", style="bold yellow")
    if state.ask:
        return Text("⚠ Waiting for you to allow something", style="bold yellow")
    if pr.state == PRState.REVIEWING:
        progress = f" · {short(state.progress, 80)}" if state.progress else ""
        return Text.assemble(("⟳ Reviewing", "bold cyan"), (progress, "dim"))
    if state.progress:  # the lead is planning its review
        return Text(f"⟳ {short(state.progress, 80)}", style="bold cyan")
    if review is None:
        return _not_reviewed(pr)
    if review.status == ReviewStatus.FAILED and review.error == STOPPED:
        return Text.assemble(("■ Review stopped", "bold yellow"), (" · r to review it", "dim"))
    if review.status == ReviewStatus.FAILED:
        return Text(f"✗ Review failed: {review.error}", style="bold red")
    if review.status == ReviewStatus.FINISHED:
        mark = outcome_mark(outcome)
        kind = _review_kind(review.plan)
        pending = f" · {len(state.actions)} pending action" if state.actions else ""
        said = f" {kind}: {outcome.text()}"
        return Text.assemble(mark, (said, mark.style), (pending, "yellow"))
    return Text()


def _review_kind(plan: ReviewPlan | None) -> str:
    """What the review was: how deep it went (a quick look deserves less trust than a full
    review)."""
    return f"{plan.depth.value.capitalize()} review" if plan else "Review"


def _not_reviewed(pr: PR) -> Text:
    """Nobody's review yet, or only others': and how to start yours."""
    text = Text()
    text.append("◌ Not reviewed by you" if pr.others_on_it else "○ Not reviewed", style="bold")
    if pr.requested_from_me:
        text.append(" · asks for your review", style="magenta")
    if pr.others_on_it:
        hint = " · r to review it too"
    else:
        hint = " · r to review it" + ("" if pr.assigned_to_me else " and take it")
    text.append(f"{hint} · d diff", style="dim")
    return text


def _worktree_note(worktree_path: str) -> str | None:
    """Where the review's worktree is (~/... for your home); None once it's removed."""
    path = Path(worktree_path)
    return "Worktree " + shown(path) if path.exists() else None


def _about(quote: Quote) -> str:
    """How a question about lines of the diff starts: ``About llm_service.py:404–412:``."""
    return f"About {quote.ref()}:"


def _plan_note(plan: ReviewPlan) -> str:
    """What the lead planned, and why: while the review waits or runs (its place in line,
    how deep it goes)."""
    line = f"Planned: a {plan.depth.value} review, {plan.priority.value} priority"
    return line + (f". {plan.why}" if plan.why else "")


def _decision(pr: PR, state: SessionState, *, writing: bool = False) -> Text | None:
    """What waits on you, above the prompt, only when it's needed: the first of the
    questions that has something. Once a or x is pressed, it says what pressing it again
    does (PRKeys._press).

    The agent's question always shows: it can't go on till you answer, and what you write
    may be the answer. The rest wait while you write to the agent (a and x type there,
    and sending sets a proposal aside), though not while you type a command (/approve:
    it's what answers them), while what you asked for is under way (the spinner says so),
    and while the agent's at it (what it says next may change them), bar where the PR
    stands for merging, which you asked for (m). They're back once that's over. Merged or
    closed, nothing does: what was proposed is moot.
    """
    text = _question(pr, state, writing=writing)
    if text is not None and state.armed:
        text.append(f"\n{state.armed} · any other key cancels", style="bold reverse")
    return text


def _question(pr: PR, state: SessionState, *, writing: bool) -> Text | None:
    if state.ask:
        return _permission_question(pr, state)
    if writing or state.doing or pr.gh_state != GHState.OPEN:
        return None
    if state.progress:
        return _merge_question(pr, state)
    asked = (question(pr, state) for question in _QUESTIONS)
    return next((text for text in asked if text is not None), None)


def _permission_question(pr: PR, state: SessionState) -> Text | None:
    """The agent wants to do something Claude Code asks about first."""
    if not (ask := state.ask):
        return None
    if ask.questions:
        return _agent_question(ask.questions, state)
    always = "   [A] always…" if ask.rule else ""
    return Text.assemble(
        ("The agent wants to: ", "bold"),
        (short(ask.description, 120), "yellow"),
        ("\n", ""),
        (ask.reason or "Claude Code asks before this.", "dim"),
        (f"\n[a] allow once{always}   [x] deny", "bold"),
        ("   or write what to do instead", "dim"),
    )


def _agent_question(questions: list[dict], state: SessionState) -> Text:
    """The agent asks you something (AskUserQuestion): the question you're on, one at a
    time, and its options, numbered. Its number chooses one (highlighted), and again
    answers with it, as enter does in Claude Code; where it takes several, each number
    ticks one, and a answers. Or you write your own answer. What each option means is in
    the transcript, just above, in full."""
    at = min(len(state.answers), len(questions) - 1)
    question = questions[at]
    of = f" ({at + 1} of {len(questions)})" if len(questions) > 1 else ""
    header = str(question.get("header") or "")
    text = Text.assemble(
        (f"The agent asks{of}", "bold"),
        (f" · {header}" if header else "", "dim"),
        ("\n", ""),
        (str(question.get("question", "")), "yellow"),
    )
    options = labels(question)
    several = bool(question.get("multiSelect"))
    for number, label in enumerate(options, start=1):
        if str(number) == state.pressed:  # chosen: once more answers with it
            text.append(f"\n❯ {number}. {label}", style="bold reverse")
        else:
            tick = (" ✓ " if number in state.ticked else "   ") if several else "  "
            text.append(f"\n{tick}{number}. {label}", style="bold")
    text.append(f"\n{_how_to_answer(len(options), several=several)}   [x] skip", style="bold")
    text.append("   or write your own answer" if options else "", style="dim")
    return text


def _how_to_answer(options: int, *, several: bool) -> str:
    """``[1–3] answer``, or ``[1–3] tick  [a] answer`` for a question that takes several."""
    if not options:
        return "write your answer"
    keys = f"[1–{min(options, 9)}]"  # Claude Code takes 4 at most
    return f"{keys} tick   [a] answer" if several else f"{keys} answer"


def _proposal_question(pr: PR, state: SessionState) -> Text | None:
    """The agent proposes posting something (the oldest proposal first)."""
    if not state.actions:
        return None
    action = state.actions[0]
    if action.kind == ActionKind.PUSH:
        return _push_question(action)
    if action.kind == ActionKind.NEW_PR:
        return _new_pr_question(action)
    comments = len(action.payload.get("comments") or [])
    plural = "s" if comments != 1 else ""
    detail = f" · {comments} inline comment{plural}" if comments else ""
    if action.payload.get("commented"):  # its comment's up, but the close didn't go through
        detail = " · its comment's up already, so a only closes it"
    return Text.assemble(
        (f"{action.description}?", "bold"),
        (detail, "dim"),
        (f" · and {_yours(state.mine)}" if state.mine else "", "yellow"),
        (f"\n[a] {_lower_first(A_DOES[action.kind])}   [x] dismiss", "bold"),
        ("   or write to change it", "dim"),
    )


def _lower_first(label: str) -> str:
    """``approve PR``, from ``Approve PR``."""
    return label[:1].lower() + label[1:]


def _push_question(action: PendingAction) -> Text:
    """The agent proposes pushing the commits it made: which, the latest few. x drops
    them."""
    text = _commits_question(action)
    text.append("\n[a] push   [x] drop", style="bold")
    text.append("   d shows them first · pushed only if nobody pushed to it since", style="dim")
    return text


def _new_pr_question(action: PendingAction) -> Text:
    """The agent proposes opening a PR of yours with a commit it made: which commits."""
    text = _commits_question(action)
    text.append("\n[a] open PR   [x] dismiss", style="bold")
    text.append("   pushes the branch, then opens the PR as you, assigned to you", style="dim")
    return text


def _commits_question(action: PendingAction, shown: int = 3) -> Text:
    """What's proposed, and its commits: the latest few."""
    commits = action.payload.get("commits") or []
    text = Text(f"{action.description}?", style="bold")
    for commit in commits[:shown]:
        text.append(f"\n  {str(commit.get('sha', ''))[:7]} ", style="cyan")
        text.append(short(str(commit.get("subject", "")), 110))
    if len(commits) > shown:
        text.append(f"\n  and {len(commits) - shown} before", style="dim")
    return text


def _yours(mine: list[DraftComment]) -> str:
    return f"your {len(mine)} comment{'s' if len(mine) != 1 else ''}"


def _comments_question(pr: PR, state: SessionState) -> Text | None:
    """You wrote comments on the diff, and there's no proposal for them to go with."""
    if not state.mine or state.actions:
        return None
    return Text.assemble(
        (f"Post {_yours(state.mine)}?", "bold"),
        ("\n[a] post them", "bold"),
        ("   as a review comment · d shows them in the diff", "dim"),
    )


def _replies_question(pr: PR, state: SessionState) -> Text | None:
    """Others replied to you on GitHub: answer, or say no reply's needed."""
    return render_replies(pr.replies) if pr.replies else None


def _verdict_question(pr: PR, state: SessionState) -> Text | None:
    """It waits for your verdict alone (see _verdict_due), reviewed or not."""
    if not state.verdict_due or state.mine:
        return None
    if pr.state == PRState.NOT_REVIEWED:
        return Text.assemble(
            ("Not reviewed, and no verdict yet.", "bold"),
            ("\n[a] approve PR   /close [why]", "bold"),
            ("   with no review · r, or asking about it, has the agent review it", "dim"),
        )
    if state.issues:  # /approve still does, but against what the review found
        return Text.assemble(
            ("No verdict yet, and the review found issues.", "bold"),
            ("\n/close [why]", "bold"),
            ("   or ask the agent to request changes, or to close it", "dim"),
        )
    return Text.assemble(
        ("No verdict yet.", "bold"),
        ("\n[a] approve PR", "bold"),
        ("   or ask the agent to request changes", "dim"),
    )


def _verdict_due(pr: PR, review: Review | None, actions: list[PendingAction]) -> bool:
    """It waits for your verdict alone, with nothing proposed or said to you: in Needs you,
    reviewed; or not reviewed, since approving a PR needs no review (a simple one, you
    can read yourself). Never your own, which GitHub doesn't let you approve."""
    if pr.authored:
        return False
    alone = not actions and not pr.replies
    if pr.state == PRState.NOT_REVIEWED:
        as_it_is = pr.verdict is not None and pr.verdict.head == pr.head_sha
        return alone and not as_it_is
    reviewed = review is not None and review.status == ReviewStatus.FINISHED
    return pr.state == PRState.NEEDS_YOU and reviewed and alone


def _merge_question(pr: PR, state: SessionState) -> Text | None:
    """You pressed m: where it stands for merging, for your final decision."""
    return render_merge(pr, state.merge) if state.merge else None


def _merge_hint(pr: PR, state: SessionState) -> Text | None:
    """You approved it as it is (a reviewer did, if it's yours), and nothing else waits on
    you: it can be merged."""
    if not state.approved or state.approved != pr.head_sha:
        return None
    return Text.assemble(
        ("It's approved." if pr.authored else "You approved it.", "bold"),
        ("\n[m] merge…", "bold"),
        ("   shows its checks and reviews first", "dim"),
    )


# What the decision box can ask, most pressing first; each says None when it has
# nothing to ask. A new question: its function, and a line here.
_QUESTIONS: list[Callable[[PR, SessionState], Text | None]] = [
    _merge_question,
    _proposal_question,
    _comments_question,
    _replies_question,
    _verdict_question,
    _merge_hint,
]


def _suggestion(command: Command) -> Text:
    """A / suggestion: ``/review [quick|full]  Start over…``."""
    return Text.assemble(
        (f"/{command.name}", "bold"), (f"  {command.args}", ""), (f"  {command.help}", "dim")
    )


class PRSession(Vertical):
    """Header, transcript, the decision box, and the prompt for one PR.

    The transcript opens with the PR's overview (description and files), so a
    PR nobody has reviewed yet shows what it's about, and a reviewed one keeps
    it above the session.
    """

    BINDINGS = [
        KEYS,
        Binding("enter", "ask", "Ask"),
        # The transcript, wherever the focus is in the pane, typing included.
        Binding("pageup", "page(-1)", "Page up", show=False, priority=True),
        Binding("pagedown", "page(1)", "Page down", show=False, priority=True),
        # As in Emacs, reading; typing, ctrl+v pastes (what you copied from the pane).
        Binding("ctrl+v", "page(1)", "Page down", show=False),
        Binding("alt+v", "page(-1)", "Page up", show=False),
        Binding("ctrl+r", "search_history", "Search history"),
        # In the prompt, esc closes the / suggestions, or goes back to the pane. It never
        # stops the agent there: leaving the prompt mustn't cut short what it's doing (a
        # rebase, say). In the pane, while the agent's at work on the PR, esc stops it
        # (zoomed, it zooms out first: the repo's). Elsewhere it's the repo's (zoom out, home).
        Binding("escape", "repo('stop')", "Stop"),
        Binding("escape", "leave_prompt", "Back"),
        # The repo's keys, for reading and deciding (they work from the list too).
        *pane_keys(
            ["review", "approve", "dismiss", "merge", "move(1)", "move(-1)", "diff", "thinking"]
            + ["open_claude", "shell", "zoom", "switch_pane"],
            switch_pane="Switch",  # to the list, or the diff in its place
        ),
    ]

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.pr: PR | None = None

    @property
    def purr_app(self) -> "PurrApp":
        return cast("PurrApp", self.app)

    def compose(self) -> ComposeResult:
        yield Static(id="pr-header")
        # min_width: RichLog draws at least 78 columns wide, cutting off a narrower pane's.
        yield Transcript(id="transcript", wrap=True, markup=False, auto_scroll=True, min_width=20)
        yield Working(id="working")
        yield Static(id="pr-decision")
        suggestions = OptionList(id="suggestions")
        suggestions.can_focus = False
        yield suggestions
        yield PromptArea(id="prompt")

    def on_mount(self) -> None:
        self.border_title = "PR"
        self.query_one("#pr-decision").display = False
        self.query_one("#suggestions").display = False
        self.query_one(PromptArea).completer = self
        # While the merge box waits on GitHub (see settling), its spinners turn.
        self._spinning = self.set_interval(SPIN_SECONDS, self.show_decision, pause=True)
        self._suggested: list[Command] = []
        self._drawn: PRRef | None = None  # the PR whose transcript is on screen
        self._wrote = False  # anything in the transcript yet (for the blank lines)
        self._proposed: dict | None = None  # the last proposal in it, as written

    # -- Slash commands (see purr.tui.commands) ----------------------------------------

    def _skills(self) -> list[RepoSkill]:
        """The repo's skills, for suggestions; fetched in the background the first time."""
        if not self.pr:
            return []
        repo = self.pr.repo
        cache = self.purr_app.repo_skills
        if repo not in cache:
            cache[repo] = []
            self.run_worker(self._load_skills(repo), group="skills")
        return cache[repo]

    async def _load_skills(self, repo: str) -> list[RepoSkill]:
        try:
            reply = await self.purr_app.bus.request(ListRepoSkills(repo=repo))
            self.purr_app.repo_skills[repo] = reply.skills
        except PurrError:
            self.purr_app.repo_skills.pop(repo, None)  # try again next time
            return []
        self._suggest()
        return self.purr_app.repo_skills[repo]

    @on(TextArea.Changed, "#prompt")
    def _typed(self) -> None:
        self._suggest()
        self.show_decision()

    def _suggest(self) -> None:
        box = self.query_one("#suggestions", OptionList)
        self._suggested = suggestions(self.query_one(PromptArea).text, self._skills())
        box.display = bool(self._suggested)
        if self._suggested:
            box.set_options([Option(_suggestion(command)) for command in self._suggested])
            box.highlighted = 0

    def active(self) -> bool:
        return bool(self._suggested) and self.query_one("#suggestions").display

    def close_suggestions(self) -> bool:
        """Close the / suggestions, if they're open (esc)."""
        if not self.active():
            return False
        self.query_one("#suggestions").display = False
        self._suggested = []
        return True

    def move(self, step: int) -> None:
        box = self.query_one("#suggestions", OptionList)
        box.action_cursor_down() if step > 0 else box.action_cursor_up()

    def accept(self) -> str | None:
        index = self.query_one("#suggestions", OptionList).highlighted
        if index is None or index >= len(self._suggested):
            return None
        return f"/{self._suggested[index].name}"

    async def _command(self, name: str, args: str) -> None:
        """Run one of Purr's commands; its output goes in the transcript, just for you."""
        assert self.pr
        self.query_one(RichLog).write(Text(f"\n> /{name} {args}".rstrip(), style="bold"))
        if name in DECISION_NAMES:  # in a worker of its own: posting takes seconds
            self.purr_app.main.repo.decide(self.pr, name, args)
        elif run := self._COMMAND_HANDLERS.get(name):
            await run(self, self.pr.ref, args)

    async def _help(self, ref: PRRef, args: str) -> None:
        """/help: what you can type here, the repo's skills included."""
        self.query_one(RichLog).write(render_help(await self._load_skills(ref.repo)))

    async def _review_again(self, ref: PRRef, args: str) -> None:
        """/review and /clear: start over with a fresh review, quick, full or deep if you
        say."""
        log = self.query_one(RichLog)
        if args and args not in Depth._value2member_map_:
            log.write(Text("Say /review, or /review quick, full or deep.", style="yellow"))
            return
        depth = Depth(args) if args else None
        errors = (await self.purr_app.bus.request(PlanReviews(prs=[ref], depth=depth))).errors
        for error in errors.values():
            log.write(Text(error, style="yellow"))
        if not errors:
            log.write(Text("Starting over with a fresh review.", style="dim"))

    async def _model(self, ref: PRRef, args: str) -> None:
        """/model: choose the model for this PR's conversation, then say which it uses."""
        assert self.pr
        if args:
            model = None if args in ("default", "auto") else args
            await self.purr_app.bus.request(SetModel(pr=ref, model=model))
            self.pr = await self.purr_app.purr.store.get_pr(ref) or self.pr
        chosen = self.pr.model
        config = self.purr_app.purr.config
        text = (
            f"This PR's conversation uses {chosen}."
            if chosen
            else f"Purr's choice: {config.review_model or 'Claude Code’s default'}, and "
            f"{config.quick_model or 'the same'} for quick reviews. /model <name> to choose."
        )
        self.query_one(RichLog).write(Text(text, style="dim"))

    async def _cost(self, ref: PRRef, args: str) -> None:
        """/cost: what the PR's runs cost, and how long they took."""
        self.query_one(RichLog).write(render_cost(await self.purr_app.purr.store.runs(ref)))

    async def _shell(self, ref: PRRef, args: str) -> None:
        await self.purr_app.main.repo.action_shell()

    async def _claude(self, ref: PRRef, args: str) -> None:
        await self.purr_app.main.repo.action_open_claude()

    async def _theme(self, ref: PRRef, args: str) -> None:
        """/theme: the picker; /theme nord: that one, now and from now on."""
        if not args:
            self.purr_app.choose_theme()
            return
        if args not in (names := theme_names()):
            said = f"No theme {args!r}. Themes: {', '.join(names)}"
            self.query_one(RichLog).write(Text(said, style="yellow"))
            return
        await self.purr_app.keep_theme(args)

    # What runs each of Purr's commands (listed, with their help, in purr.tui.commands),
    # bar your decisions (PRKeys.decide). A new command: its method here, and a line in
    # this table.
    _COMMAND_HANDLERS = {
        "help": _help,
        "review": _review_again,
        "clear": _review_again,
        "model": _model,
        "cost": _cost,
        "shell": _shell,
        "claude": _claude,
        "theme": _theme,
    }

    def state(self, pr: PR | None = None) -> SessionState:
        pr = pr or self.pr
        assert pr is not None
        return self.purr_app.sessions.setdefault(str(pr.ref), SessionState())

    async def show(self, pr: PR) -> None:
        """Show a PR (or refresh the one shown).

        Redraws when the transcript shows anything else: going by what was last
        drawn rather than what was last asked for, a show cut short (moving on
        quickly, switching repos) can't leave another PR's transcript behind.
        """
        self.pr = pr
        await self.refresh_status()
        state = self.state(pr)
        loaded = state.entries is None
        if loaded:
            state.entries = await self._load_history(pr)
        if not self._showing(pr):
            return  # moved on meanwhile (another PR, another repo)
        if loaded or self._drawn != pr.ref:
            self.redraw()
            asked = await self.purr_app.purr.store.prompts(pr.ref)
            if self._showing(pr):
                self.query_one(PromptArea).set_history([text for _, text in reversed(asked)])

    def _showing(self, pr: PR) -> bool:
        """Whether it's this PR in the pane still: the store's answers take a moment, and
        moving on meanwhile (another PR, another repo) shows another, or none. Quitting
        meanwhile takes the pane's widgets away."""
        return self.app.is_running and self.shows(pr.ref)

    def shows(self, ref: PRRef | str) -> bool:
        """Whether the pane shows this PR (``ref``, or as a string)."""
        return self.pr is not None and str(self.pr.ref) == str(ref)

    def clear(self) -> None:
        """Show nothing, until the next PR is shown (another repo's is on its way)."""
        self.pr, self._drawn = None, None
        self.query_one("#pr-header", Static).update("")
        self.query_one(RichLog).clear()
        self.query_one("#pr-decision").display = False
        self._spinning.pause()
        self.query_one(Working).stop()
        self.query_one(PromptArea).suggest("")

    @on(Transcript.Rewrap)
    def _rewrap(self) -> None:
        """Wider or narrower (z, or the terminal resized): written again, to fill it."""
        if self.pr is not None:
            self.redraw(keep_place=True)

    def redraw(self, *, keep_place: bool = False) -> None:
        """Rewrite the transcript: the overview, then the session.

        ``keep_place``: stay about as far down it as you were, rather than at its end.
        """
        assert self.pr is not None
        state = self.state()
        log = self.query_one(RichLog)
        place = log.scroll_y / log.max_scroll_y if log.max_scroll_y else 1.0
        log.clear()
        self._proposed = None
        overview = render_overview(self.purr_app.details.get(self.pr), state.details_error)
        log.write(overview, scroll_end=False)
        self._wrote = True
        for entry in state.entries or []:
            self._write(entry)
        if state.partial:
            self._write_live(state.partial)
        if not state.entries:
            log.scroll_home(animate=False)
        elif keep_place and place < 1:
            # After the writes' own scrolling to the end.
            log.call_after_refresh(
                lambda: log.scroll_to(y=round(place * log.max_scroll_y), animate=False)
            )
        self._drawn = self.pr.ref

    async def details_changed(self) -> None:
        """The shown PR's details arrived (or failed to)."""
        await self.refresh_status()
        self.redraw()

    async def _load_history(self, pr: PR) -> list[dict]:
        review = await self.purr_app.purr.store.latest_review(pr.ref)
        if not review or not review.session_id or not review.worktree_path:
            return []
        agent = self.purr_app.purr.agent
        try:
            return await asyncio.to_thread(
                agent.history, review.session_id, Path(review.worktree_path)
            )
        except Exception:
            return []

    def append(self, pr_key: str, entry: dict) -> None:
        """A live transcript entry for some PR; drawn if it's the one shown. A ``partial``
        one (what the agent's still writing) stands in for the next, till it comes."""
        state = self.purr_app.sessions.setdefault(pr_key, SessionState())
        if state.entries is None:
            return  # not loaded yet; it'll come with the history
        drawn = bool(self._drawn) and str(self._drawn) == pr_key
        if entry.get("kind") == "partial":
            state.partial = entry
            if drawn:
                self._write_live(entry)
            return
        state.partial = None
        state.entries.append(entry)
        if drawn:
            self._write(entry)

    def _write_live(self, partial: dict) -> None:
        """What the agent's still writing, drawn as the entry it'll be."""
        entry = {"kind": partial["of"], "text": partial["text"]}
        renderable = render_entry(entry, full_thinking=self.purr_app.full_thinking)
        if renderable is None:
            return
        gap = [Text("")] if self._wrote else []
        self.query_one(Transcript).write_live(*gap, renderable)

    def _write(self, entry: dict) -> None:
        """One transcript entry, a blank line apart from the one before it.

        Like Claude Code, a tool call and its result are one step: no line between. A
        proposal that posts just what the last one would is a line (see render_entry).
        """
        app = self.purr_app
        before = self._proposed
        if (proposed := proposal_in(entry)) is not None:
            self._proposed = proposed
        renderable = render_entry(entry, full_thinking=app.full_thinking, proposed=before)
        if renderable is None:
            return
        log = self.query_one(Transcript)
        log.drop_live()
        if self._wrote and entry.get("kind") != "tool_result":
            log.write(Text(""))
        log.write(renderable)
        self._wrote = True

    async def refresh_status(self) -> None:
        if not (shown := self.pr):
            return
        store = self.purr_app.purr.store
        pr = await store.get_pr(shown.ref) or shown
        review = await store.latest_review(pr.ref)
        # Read only when the header says it (this runs at each step the agent takes): what
        # a finished review found, and why a PR nobody's reviewed is up next.
        finished = review if review and review.status == ReviewStatus.FINISHED else None
        outcome = Outcome.of(await store.findings(finished.id)) if finished else Outcome()
        actions = await store.pending_actions(pr.ref)
        approved = await store.approved_head(pr.ref)
        mine = await store.draft_comments(pr.ref)
        picks = await store.up_next(pr.repo) if review is None else []
        up_next = next((u.why for u in picks if u.pr == pr.ref), "")
        if not self._showing(pr):
            return
        self.pr = pr
        state = self.state()
        state.approved, state.mine, state.actions = approved, mine, actions
        # New commits: where it stood for merging is moot. Not the first time it's shown:
        # m may have just asked GitHub, while this was reading the store.
        if state.head and state.head != pr.head_sha:
            state.merge = None
        state.head = pr.head_sha
        state.verdict_due = _verdict_due(pr, review, actions)
        state.issues = outcome.found
        details = self.purr_app.details.get(pr)
        self.query_one("#pr-header", Static).update(
            self._header(pr, review, outcome, state, details, up_next)
        )
        self._show_working(state)
        self._suggest_next()
        self.show_decision()

    def show_decision(self) -> None:
        """The decision box, if something waits on you that's needed now (see _decision):
        again as you type, and as you go in and out of the prompt."""
        if not self.pr:
            return
        prompt = self.query_one(PromptArea)
        typed = prompt.text.strip()
        writing = prompt.has_focus and bool(typed) and not typed.startswith("/")
        box = self.query_one("#pr-decision", Static)
        state = self.state()
        if (decision := _decision(self.pr, state, writing=writing)) is not None:
            box.update(decision)
        box.display = decision is not None
        merge = state.merge if decision is not None and not state.ask else None
        self._spinning.resume() if settling(merge) else self._spinning.pause()

    def show_doing(self) -> None:
        """What you asked for on the PR shown got going, or is done: the spinner says so at
        once, in place of the decision box (bar the agent's question). Done, refresh_status
        says what's next."""
        if not self.pr:
            return
        self._show_working(self.state())
        self.show_decision()

    def _show_working(self, state: SessionState) -> None:
        working = self.query_one(Working)
        if state.doing:
            working.start(state.doing_since, doing=state.doing)
        elif state.working:
            assert state.since is not None
            working.start(state.since, state.background)
        else:
            working.stop()

    @staticmethod
    def _header(
        pr: PR,
        review: Review | None,
        outcome: Outcome,
        state: SessionState,
        details: PRDetails | None,
        up_next: str = "",
    ) -> Group:
        """The PR's number and title; who and what (``details_line``); then where its review
        stands, and what's under way."""
        title = Text.assemble((f"#{pr.number}", number_style()), (f"  {pr.title}", "bold"))
        text = _review_status(pr, review, outcome, state)
        if up_next and review is None:  # why the lead thinks it's worth looking at next
            text.append(f"\n➜ Up next: {up_next}", style="green")
        if pr.replies and review is not None:
            text.append(f" · {replied(pr.replies)}", style="yellow")
        if review and review.worktree_path and (where := _worktree_note(review.worktree_path)):
            text.append(f"\n{where}", style="dim")
        if review and review.plan and pr.state == PRState.REVIEWING:
            text.append(f"\n{_plan_note(review.plan)}", style="dim")
        return Group(title, details_line(pr, details), text)

    def focus_prompt(self) -> None:
        self.query_one(PromptArea).focus()

    def focus_transcript(self) -> None:
        self.query_one("#transcript").focus()

    # -- What you might ask next (see purr.suggest) -------------------------------------

    def on_descendant_focus(self) -> None:
        self.purr_app.main.repo.seen_now()  # tab, enter, a click: you're on it
        self._suggest_next()
        self.show_decision()

    def on_descendant_blur(self) -> None:
        self.show_decision()

    def _suggest_next(self) -> None:
        """Show the suggestion for where the PR's conversation is, asking for one if
        there's none yet: only once the agent's done, and for the PR you're in."""
        if not self.pr:
            return
        state = self.state()
        self.query_one(PromptArea).suggest(state.suggested())
        if not self._wants_suggestion(state):
            return
        state.suggestion, state.suggested_at = "", len(state.entries or [])
        self.run_worker(self._fetch_suggestion(self.pr.ref, state), group="suggestion")

    def _wants_suggestion(self, state: SessionState) -> bool:
        asked = state.suggested_at == len(state.entries or [])
        idle = not state.progress and not state.ask
        return bool(state.entries) and idle and not asked and self.has_focus_within

    async def _fetch_suggestion(self, ref: PRRef, state: SessionState) -> None:
        at = state.suggested_at
        try:
            suggestion = await self.purr_app.bus.request(SuggestPrompt(pr=ref))
        except PurrError:
            return
        if state.suggested_at != at:
            return  # the conversation moved on meanwhile
        state.suggestion = suggestion.text
        if self.shows(ref):
            self.query_one(PromptArea).suggest(state.suggested())

    def ask_about(self, quote: Quote) -> None:
        """Ask the agent about lines of the diff: the prompt starts with which, and they go to
        it with what you write (as long as that starts so)."""
        self.state().quote = quote
        prompt = self.query_one(PromptArea)
        prompt.set_text(f"{_about(quote)} ")
        prompt.focus()

    def action_leave_prompt(self) -> None:
        """esc in the prompt: the / suggestions close first, then back to the pane."""
        if not self.close_suggestions():
            self.focus_transcript()

    def check_action(self, action: str, parameters: tuple) -> bool | None:
        """Typing, enter sends and esc leaves; reading, enter goes to the prompt and esc
        stops the agent at work (unless it zooms out)."""
        typing = self.query_one("#prompt").has_focus
        if parameters == ("stop",):
            repo = self.purr_app.main.repo
            return bool(repo.at_work()) and not typing and not repo.zoomed
        if parameters == ("approve",):  # only when there's something for it to do
            return bool(self.purr_app.main.repo.a_does())
        if action in ("search_history", "leave_prompt"):
            return typing
        return not (action == "ask" and typing)

    async def action_repo(self, action: str) -> None:
        await self.purr_app.main.repo.run_action(action)

    def action_ask(self) -> None:
        self.focus_prompt()

    def action_page(self, step: int) -> None:
        self.query_one(Transcript).page(step)

    async def action_search_history(self) -> None:
        prompt = self.query_one(PromptArea)
        asked = await self.purr_app.purr.store.prompts()

        def picked(text: str | None) -> None:
            if text is not None:
                prompt.set_text(text)
            prompt.focus()

        self.app.push_screen(HistorySearchScreen(asked, prompt.text), picked)

    def _on_its_way(self, pr: PR) -> None:
        """What you wrote is on its way to the agent: the spinner spins at once, and the
        decision box doesn't come back meanwhile, till the agent says what it's doing."""
        state = self.state(pr)
        if state.progress:  # it's at it already: it reads it as it works
            return
        state.progress, state.since = "Thinking", time.monotonic()
        if self._showing(pr):
            self._show_working(state)
        self.purr_app.main.repo.working_changed()

    def _quoted(self, text: str) -> Quote | None:
        """The lines you asked about, if what you wrote still starts with them."""
        quote = self.state().quote
        return quote if quote and text.startswith(_about(quote)) else None

    @on(PromptArea.Submitted)
    async def send(self, event: PromptArea.Submitted) -> None:
        text = event.text.strip()
        if not text or not (pr := self.pr):
            return
        if (ask := self.state(pr).ask) and ask.questions and not text.startswith("/"):
            event.prompt.clear()  # your answer to the agent's question (not to remember)
            await self.purr_app.main.repo.answer_question(pr, text)
            return
        command = parse(text)
        if command and command[0] in PURR_NAMES:
            event.prompt.clear()
            if command[0] not in DECISION_NAMES:  # ↑ then enter mustn't do it again
                event.prompt.remember(text)
            try:
                await self._command(*command)
            except PurrError as e:
                self.notify(str(e), severity="warning")
            return
        quote = self._quoted(text)
        if not await self._talked(pr):  # asking starts its review (PRKeys.review_asking)
            self.purr_app.main.repo.review_asking(pr, text, quote)
        elif await self.write(pr, text, quote=quote):
            self.sent(pr, text)

    async def _talked(self, pr: PR) -> bool:
        """It's been reviewed here: there's a conversation with its agent to write in."""
        review = await self.purr_app.purr.store.latest_review(pr.ref)
        return bool(review and review.session_id)

    def sent(self, pr: PR, text: str) -> None:
        """What you typed went to ``pr``'s agent: it leaves the prompt, unless you've written
        something else there meanwhile (a review takes seconds to plan), and it's in the
        prompt's history."""
        self.state(pr).quote = None
        prompt = self.query_one(PromptArea)
        if prompt.text.strip() == text:
            prompt.clear()
        prompt.remember(text)

    async def write(self, pr: PR, text: str, *, quote: Quote | None = None) -> bool:
        """Send the PR's agent what you wrote (or what a wrote for you: a rebase), and show
        it in the thread. Returns whether it went."""
        sent = await self.purr_app.try_request(SendMessage(pr=pr.ref, text=text, quote=quote))
        if sent is None:
            return False
        # The PR you wrote to, even if you've gone on to another meanwhile (ctrl+n).
        self._on_its_way(pr)
        self.state(pr).merge = None  # you moved on from where it stood for merging: m asks again
        ref = str(pr.ref)
        for proposal in sent.set_aside:
            self.append(ref, {"kind": "set_aside", "text": proposal})
        if sent.news:
            self.append(ref, {"kind": "news", "text": ", ".join(sent.news)})
        if not sent.answered:  # if it did, it shows under the call it said no to
            self.append(ref, {"kind": "user", "text": text})
        return True
