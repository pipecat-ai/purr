"""Review sessions on the Claude Agent SDK (Claude Code as a library).

A review is one Agent SDK session per PR, working in the PR's worktree. The
agent reports through two in-process tools, ``submit_review`` and
``propose_action``; it can't touch GitHub (see :mod:`purr.review.policy`). The
session ID is chosen up front, so a review can be resumed after a restart,
from the TUI, or in Claude Code itself (``claude --resume``).
"""

import asyncio
import json
import re
import time
from collections.abc import Awaitable, Callable, Iterable, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Protocol, TypeVar

from claude_agent_sdk import (
    AssistantMessage,
    ClaudeAgentOptions,
    ClaudeSDKClient,
    HookMatcher,
    McpSdkServerConfig,
    PermissionResultAllow,
    PermissionResultDeny,
    ResultMessage,
    TextBlock,
    ThinkingBlock,
    ToolResultBlock,
    ToolUseBlock,
    UserMessage,
    create_sdk_mcp_server,
    get_session_info,
    get_session_messages,
    tool,
)
from claude_agent_sdk.types import (
    TERMINAL_TASK_STATUSES,
    StreamEvent,
    SystemMessage,
    TaskNotificationMessage,
    TaskProgressMessage,
    TaskStartedMessage,
    TaskUpdatedMessage,
)

from purr.claude import log_stderr
from purr.git import BaseCompared, Overlap
from purr.models import PR, ActionKind, Finding, Quote, Remark, Reply, ReviewPlan, Severity
from purr.review.instructions import ReviewInstructions
from purr.review.plan import plan_section, runs_skill
from purr.review.policy import GITHUB_DENY_RULES, github_write
from purr.review.questions import SKIPPED, UNANSWERED, questions_in
from purr.review.rules import RepoRules, rule_texts
from purr.review.skills import skill_bar_section, skill_prompt, skill_section, skill_text
from purr.review.tools import (
    GET_REVIEW_THREADS,
    PROPOSE_ACTION,
    PROPOSE_AGAIN,
    PURR_SERVER,
    PURR_TOOL_PREFIX,
    PURR_TOOLS,
    SUBMIT_REVIEW,
    TOOL_DEFINITIONS,
)

INSTRUCTIONS = """\
You are reviewing a GitHub pull request for the user, inside Purr, a PR review app.
The PR's head is checked out in the current directory (a detached git worktree).

How to review:
- Start with the PR's description and diff: `gh pr view {number} --repo {repo}` and
  `gh pr diff {number} --repo {repo}`. If the PR links issues ("Fixes #123", or
  linked issues in the description), read them with `gh issue view` to know what
  the change is meant to do.
- Call `get_review_threads` to see what's been said on the PR so far (comments on
  it, reviews, and review threads), so you don't repeat it. Whatever's said on
  GitHub after that, Purr tells you in a note.
- Read the code around the change until you understand it. Look for bugs,
  regressions, missing or weak tests, security problems and confusing code. Be
  concrete: say what's wrong, where, and why it matters. Skip praise, and skip
  style nits a linter would catch unless they really matter.
- Read-only commands run without asking. Anything else (running the PR's code,
  editing files, fetching URLs) waits for the user to allow it, which may take
  a while, so only ask when it really helps. Don't modify files. If something
  you needed was refused, say what you couldn't verify in your findings.
- The user may write to you while you review (a question about the PR, say). Answer
  it in your reply as soon as you read it, then carry on with the review.

You can't post to GitHub or merge, and must not try. When you're done:
1. Call `submit_review` once, with a short summary and your findings.
2. Call `propose_action` once with what you recommend: `request_changes` (with
   the inline comments to post), `approve`, or `comment`. When a point belongs
   in an existing thread, put it in `replies` (with the thread's id) instead of
   a new comment. The user approves or dismisses it, and Purr posts it for them.
   Propose `close` instead, with a comment saying why in `body`, only when the
   PR has no future: the default branch already has the change, another PR does
   the same, or it's abandoned. If you're not sure, propose a comment.
Then stop.

Afterwards the user keeps talking with you in this conversation: questions,
digging deeper, and deciding what to post. When they ask to change what gets
posted (drop a comment, reword one, change the verdict, close the PR instead), call
`propose_action` again with the whole updated proposal; it replaces the previous
one. Same if your recommendation changes.

When the user asks you to change the PR (a fix, a test): make the change here and
commit it, on top of the PR's head (the worktree is detached there), then call
`propose_action` with kind `push`. Nothing leaves this machine until they approve:
Purr shows them your commits in the PR's diff, marked as not pushed yet, and pushes
them if they approve, as long as nobody pushed to it since. If they dismiss it, Purr
drops your commits. If they ask you to rebase the PR (or to squash or reword its
commits), do that here too: the push then replaces the branch's commits. Never run
`git push` yourself.

When the user asks for a new PR instead (the change as a PR of their own, when the
PR's author is gone, say): make a worktree of your own off the latest base, outside
this one (`git worktree add --detach /tmp/<name> refs/purr/heads/<base>`), make the
change there and commit it, crediting the PR's author (a `Co-authored-by` trailer)
when it builds on their work. Then call `propose_action` with kind `new_pr`: the
`commit`, a new `branch` name, the PR's `title`, and its description in `body`. If
they approve, Purr pushes the branch and opens the PR as them. Never run
`gh pr create` yourself.
"""


def set_aside_note(proposals: list[str]) -> str:
    """For the agent, ahead of your message: you wrote instead of approving its proposal.
    It answers you first; a proposal it still stands by, it proposes again in a line, with
    propose_again, rather than writing it all out again (the transcript shows it as a line
    too, see purr.tui.entries)."""
    what = "; ".join(f"“{p}”" for p in proposals)
    return (
        f"<purr-note>The user wrote instead of approving your proposal ({what}), so it was "
        "set aside. First answer what they wrote, in your reply, as if nothing were "
        "proposed: the answer goes in your reply, not only in your thinking. Then, if you "
        "still recommend posting it as it was, call propose_again (it takes nothing: Purr "
        'has it) and add one line, "I still propose …", rather than the whole proposal '
        "again. If what you recommend changed, propose the new one with propose_action and "
        "say what changed.</purr-note>\n\n"
    )


def dropped_note(commit: str) -> str:
    """For the agent, ahead of your message: you dismissed the push it proposed, so Purr
    dropped its commits, up to ``commit``."""
    return (
        f"<purr-note>The user dismissed the push you proposed, so Purr dropped your commits "
        f"(up to {commit[:7]}): the worktree is back at the PR's head. Don't bring them back "
        "unless the user asks for them.</purr-note>\n\n"
    )


# How many of the latest things said on GitHub a note passes on, and how much of each.
NEWS_MAX, NEWS_CHARS = 20, 1500


def news_note(said: Sequence[Remark]) -> str:
    """For the agent, ahead of your message (or while it works): what was said on GitHub
    since it last looked, the latest ``NEWS_MAX`` of it."""
    who = ", ".join(authors(said))
    lines = "\n".join(_remark(remark) for remark in said[-NEWS_MAX:])
    return (
        f"<purr-note>New on GitHub since you last looked (from {who}):\n{lines}\nTake it "
        "into account where it matters to the review; it needs no answer unless the user "
        "asks.</purr-note>\n\n"
    )


def authors(said: Iterable[Remark]) -> list[str]:
    """Who said these, each once, first to speak first."""
    return list(dict.fromkeys(remark.author for remark in said))


def _escaped(text: str) -> str:
    """Text for a note: it can't end the note early."""
    return text.replace("purr-note>", "purr-note]")


def _remark(remark: Remark) -> str:
    """``- alice, on bus.py:42 (2026-11-30T10:00:00Z): …``, one thing said on GitHub."""
    who = f"{remark.author} (the user)" if remark.yours else remark.author
    where = f"on {remark.where}" if remark.where else "on the PR"
    if remark.review:
        where = f"in a review ({remark.review.lower().replace('_', ' ')})"
    body = remark.body[:NEWS_CHARS] + ("…" if len(remark.body) > NEWS_CHARS else "")
    body = _escaped(body)
    return f"- {who}, {where} ({remark.at}): {body}"


def _said(replies: Sequence[Reply]) -> str:
    """What others said, a line each: who, where, when and what."""

    def said(reply: Reply) -> str:
        where = f"on {reply.where}" if reply.where else "on the PR"
        body = _escaped(reply.body)
        return f"- {reply.author}, {where} ({reply.at}): {body}"

    return "\n".join(said(reply) for reply in replies)


def replies_note(replies: Sequence[Reply]) -> str:
    """For the agent, ahead of your message: what others said to you on GitHub since your
    last word there, so it can help you answer (it's in no review thread it can read)."""
    return (
        "<purr-note>Since the user's last word on GitHub, others said this to them there, "
        f"still unanswered:\n{_said(replies)}\nTo answer one, propose it (propose_action): a "
        "reply in its thread (get_review_threads has the ids), or a comment for one on the "
        "PR.</purr-note>\n\n"
    )


def quote_note(quote: Quote) -> str:
    """For the agent, ahead of your message: the lines of the diff you're asking about."""
    text = _escaped(quote.text)
    return (
        f"<purr-note>The user is asking about {quote.path}, {quote.lines()}, which read in "
        f"the PR's diff:\n```diff\n{text}\n```</purr-note>\n\n"
    )


# How much of the base's news a review's note lists: commits, other PRs, files of each.
LANDED_MAX, OVERLAPS_MAX, FILES_MAX = 15, 10, 5


def base_summary(compared: BaseCompared) -> str:
    """The PR against its base now, in a line, for the note and the PR's pane:
    ``Compared with main, fetched just now: 12 commits since it branched, 2 in its files ·
    merges cleanly · #6901 changes the same files``."""
    name = compared.base or "the default branch"
    when = "fetched just now" if compared.fetched else "as fetched last (fetching it failed)"
    n, landed = compared.behind, len(compared.landed) or "none"
    since = f"{n} commit{'s' if n != 1 else ''} since it branched, {landed} in its files"
    parts = [since if n else "nothing new since it branched", _merges(compared.conflicts)]
    if overlaps := compared.overlaps:
        numbers = _some([f"#{o.number}" for o in overlaps], 3)
        parts.append(f"{numbers} change{'s' if len(overlaps) == 1 else ''} the same files")
    return f"Compared with {name}, {when}: {' · '.join(parts)}"


def _merges(conflicts: tuple[str, ...] | None) -> str:
    if conflicts is None:
        return "couldn't tell if it merges"
    return f"conflicts in {_some(conflicts, 3)}" if conflicts else "merges cleanly"


def _some(items: Sequence[str], most: int) -> str:
    """The first ``most`` of ``items``, and … if there are more."""
    return ", ".join(items[:most]) + (" …" if len(items) > most else "")


def base_note(compared: BaseCompared) -> str:
    """For the agent, ahead of a review: what landed on the PR's base since it branched,
    whether it still merges, and the open PRs that change its files, for it to check
    whether the PR's work is done already, or being done elsewhere."""
    at, branched = compared.ref, compared.branched[:12]
    lines = [base_summary(compared), f"It branched off at {branched}; the base is at {at} here."]
    if compared.landed:
        lines.append("Commits on the base since, that change the PR's files (newest first):")
        lines += [f"- {sha} {title}" for sha, title in compared.landed[:LANDED_MAX]]
    if compared.conflicts:
        lines.append(f"Files that conflict with the base: {', '.join(compared.conflicts)}")
    if compared.overlaps:
        lines.append("Other open PRs that change the same files (each at refs/purr/pull/<number>):")
        lines += [_overlap(o) for o in compared.overlaps[:OVERLAPS_MAX]]
    lines.append(
        "Before the PR's own code, check whether the base already does what it does, or "
        "changed what it builds on, and whether one of those PRs does the same. Look with "
        f"git: `git diff {branched} {at} -- <path>`, `git show {at}:<path>`, "
        f"`git diff {at}...refs/purr/pull/<number>`. Work that's already done, or being "
        "done in another PR, is the first thing to say in the review; a conflict is worth "
        "saying too. If there's nothing like that, don't mention it."
    )
    text = _escaped("\n".join(lines))
    return f"<purr-note>{text}</purr-note>\n\n"


def _overlap(overlap: Overlap) -> str:
    files = _some(overlap.files, FILES_MAX)
    return f'- #{overlap.number} "{overlap.title}" by {overlap.author}: {files}'


# Purr's notes ahead of a message of yours (the transcript leaves them out).
_NOTE = re.compile(r"\A(?:\s*<purr-note>.*?</purr-note>)+\s*", re.DOTALL)
_SET_ASIDE = re.compile(r"<purr-note>The user wrote instead of approving.*?</purr-note>", re.DOTALL)
_NEWS = re.compile(r"<purr-note>New on GitHub since you last looked \(from (.*?)\):")
_BASE = re.compile(r"<purr-note>(Compared with .*)")


def tools_note() -> str:
    """For the agent, ahead of the message, in a conversation that began with an older
    version of Purr's tools (see TOOLS_VERSION): Claude Code keeps showing it the
    definitions they had then, so here they are as they are now. A call that follows them
    works, whatever its old definitions say."""
    tools = "\n".join(
        f"- {PURR_TOOL_PREFIX}{name}: {description}\n  Input schema: {json.dumps(schema)}"
        for name, (description, schema) in TOOL_DEFINITIONS.items()
    )
    return (
        "<purr-note>Purr's tools changed since this conversation began, but the definitions "
        "you have of them are still the ones from then. Go by these, as they are now: calls "
        f"that follow them work, whatever your old definitions say.\n{tools}</purr-note>\n\n"
    )


def opened_request(number: int) -> str:
    """What a on a new PR's proposal writes to the agent for you, once the PR is open: the
    PR it came from may not be needed any more. It shows in the thread as yours."""
    return (
        f"I opened #{number} with your change. If this PR isn't needed now, propose closing "
        f"it, with a comment that thanks its author and points to #{number}. If it still is, "
        "say why."
    )


def rebase_request(base: str) -> str:
    """What a on the merge box writes to the agent for you, when the PR has conflicts with
    its base: it shows in the thread as yours."""
    return (
        f"Rebase the PR on {base}: it has conflicts with it. Fix them, run the tests, and "
        "propose the push. If it isn't clear how to fix one, ask me."
    )


RESUME_PROMPT = (
    "Purr was restarted while you were reviewing. Continue where you left off, "
    "and finish by calling submit_review and propose_action."
)


# For the user's own PR: what changes for the agent.
YOURS_SECTION = (
    "\n\n## It's the user's own PR\n\nThe user opened this PR. GitHub doesn't let them "
    "approve it or request changes on it, so never propose `approve` or `request_changes`: "
    "propose a `comment` with what's worth saying on it, or fix what you found when they ask "
    "and propose the `push`."
)


def guidelines_section(repo: str, guidelines: str) -> str:
    """The repo's own guidelines (from its default branch) as a system prompt section."""
    if not guidelines:
        return ""
    return (
        f"\n\n## {repo}'s own guidelines\n\nFrom the repo's CLAUDE.md / AGENTS.md on its "
        "default branch. Hold the PR to them where they apply, and say which rule a "
        f"finding comes from.\n\n{guidelines}"
    )


def rereview_prompt(old_sha: str | None, new_sha: str, skill: str | None = None) -> str:
    """The follow-up that re-reviews a PR after new commits, in the same session."""
    since = f"`git diff {old_sha} {new_sha}`" if old_sha else "the PR's latest commits"
    process = f", following the {skill} skill's process again," if skill else ""
    return (
        f"The author pushed new commits; the PR's head is now {new_sha}, checked out here. "
        f"Review what changed since your last review{process} ({since}; the earlier commits "
        "are still available locally). Say which of your earlier findings are resolved and "
        "which still stand, and look for new problems in what changed. Check the review "
        "threads first (get_review_threads): reply in existing threads rather than "
        "repeating yourself, and on threads about your earlier findings, say whether "
        "they're resolved. Then call submit_review with the updated findings and "
        "propose_action with what to post now."
    )


def pushed_prompt(commit: str) -> str:
    """The follow-up once Purr pushed the agent's commits, in the same session: its findings
    were of the PR before them, and one they resolved would still keep you from approving."""
    return (
        f"Purr pushed your commits: the PR's head is now {commit}. Your findings were of the "
        "PR before them. Say in a line or two which of them the commits resolve and which "
        "still stand. Then call submit_review with the findings that still stand (none, if "
        "the commits resolve them all) and propose_action with what to post now."
    )


def _skill_part(repo: str, skill: str | None, plan: ReviewPlan | None, plugin: Path | None) -> str:
    """The repo's review skill, if the review uses one: its process (a deep review, which
    starts with it), or its bar (a full one, one agent doing the review)."""
    if not skill:
        return ""
    if runs_skill(plan):
        return skill_section(repo, skill)
    return skill_bar_section(repo, skill, skill_text(plugin, skill))


def review_prompt(pr: PR, skill: str | None = None) -> str:
    """What starts a review: the repo's own review skill, if it runs it (a deep one)."""
    if skill:
        return skill_prompt(skill, pr.url)
    return f'Review {pr.repo}#{pr.number}: "{pr.title}" by {pr.author} ({pr.url}).'


class Refused(Exception):
    """What the agent proposed can't be done; the message says why, for it to read."""


@dataclass
class ReviewCallbacks:
    """How a running review reports back to the review worker.

    Parameters:
        on_message: Each transcript entry, as a plain dict (see :func:`transcript_entries`).
        on_submit: The agent's summary and findings.
        on_propose: A proposed GitHub action ``(kind, description, payload)``;
            returns the pending action's ID, or raises Refused.
        on_ask: Claude Code wants to ask about a tool call ``(tool, input,
            reason, rules)``, ``rules`` being what "always" would keep;
            returns your answer.
        on_threads: What's said on the PR (comments, reviews' text and review threads),
            for ``get_review_threads``.
        on_propose_again: What you set aside by writing instead of approving it, proposed
            again as it was (``propose_again``); returns what it is, or raises Refused.
    """

    on_message: Callable[[dict], Awaitable[None]]
    on_submit: Callable[[str, list[Finding]], Awaitable[None]]
    on_propose: Callable[[ActionKind, str, dict], Awaitable[str]]
    on_ask: Callable[[str, dict, str, list[str]], Awaitable["PermissionAnswer"]]
    on_threads: Callable[[], Awaitable[dict]]
    on_propose_again: Callable[[], Awaitable[str]] | None = None


@dataclass
class PermissionAnswer:
    """Your answer when Claude Code asks about a tool call.

    Parameters:
        allowed: Yes or no; None if nobody answered in time.
        remember: Keep Claude Code's suggested rule: ``repo`` (this repo's
            reviews) or ``all`` (your Claude Code settings: everywhere).
        instead: What you wrote instead of answering: a no, and what to do
            (Claude Code's "No, and tell Claude what to do differently").
        answers: Your answers to the agent's questions (question → answer), when it
            asked you some (see purr.review.questions).
    """

    allowed: bool | None
    remember: str | None = None
    instead: str | None = None
    answers: dict[str, str] | None = None


# How a no with what to do instead starts, for the agent; the transcript shows
# what follows as your message.
INSTEAD = "The user didn't allow this, and wrote instead:"


def permission_result(
    answer: PermissionAnswer,
    suggestions: list,
    repo: str,
    rules: RepoRules | None,
    *,
    tool: str = "",
    tool_input: dict | None = None,
) -> PermissionResultAllow | PermissionResultDeny:
    """What Claude Code gets back for an answer, with the rule to keep, if any; for the
    agent's questions, your answers."""
    if questions_in(tool, tool_input or {}):
        return _answers_result(answer, tool_input or {})
    if answer.allowed is None:
        return PermissionResultDeny(
            message="The user didn't answer; they may be away. Carry on without it, and at "
            "the end say what you wanted to run and why, so they can allow it later."
        )
    if not answer.allowed and answer.instead:
        return PermissionResultDeny(message=f"{INSTEAD}\n\n{answer.instead}")
    if not answer.allowed:
        return PermissionResultDeny(
            message="The user said no. Carry on without it, and say in your findings what "
            "you couldn't check."
        )
    updates = []
    if answer.remember == "all":  # your Claude Code settings: everywhere
        updates = [replace(update, destination="userSettings") for update in suggestions]
    elif answer.remember == "repo":
        if rules:
            rules.add(rule_texts(suggestions), repo)  # this repo's next reviews
        updates = [replace(update, destination="session") for update in suggestions]
    return PermissionResultAllow(updated_permissions=updates or None)


def _answers_result(
    answer: PermissionAnswer, tool_input: dict
) -> PermissionResultAllow | PermissionResultDeny:
    """The agent's questions, answered: Claude Code reads the answers from the call's
    input. What you wrote instead of answering one by one goes as your response."""
    if answer.answers:
        return PermissionResultAllow(updated_input={**tool_input, "answers": answer.answers})
    if answer.instead:
        return PermissionResultAllow(
            updated_input={**tool_input, "answers": {}, "response": answer.instead}
        )
    went = UNANSWERED if answer.allowed is None else SKIPPED
    return PermissionResultDeny(
        message=f"{went} Go on as you think best, and say what you chose and why."
    )


@dataclass
class AgentResult:
    text: str | None = None
    is_error: bool = False
    error: str | None = None
    cost_usd: float | None = None
    turns: int = 0
    duration_ms: int | None = None
    api_duration_ms: int | None = None
    model: str | None = None
    usage: dict = field(default_factory=dict)  # tokens, as the API reports them

    def metrics(self) -> dict:
        """The run's numbers, as Store.finish_run takes them."""
        return {
            "model": self.model,
            "cost_usd": self.cost_usd,
            "turns": self.turns,
            "duration_ms": self.duration_ms,
            "api_duration_ms": self.api_duration_ms,
            "usage": self.usage,
        }


class ReviewAgent(Protocol):
    def session_exists(self, session_id: str, worktree: Path) -> bool:
        """Whether the session has a transcript to resume (blocking: reads files)."""
        ...

    def history(self, session_id: str, worktree: Path) -> list[dict]:
        """The session's transcript so far, as entries (blocking: reads a file)."""
        ...

    async def run(
        self,
        *,
        pr: PR,
        worktree: Path,
        session_id: str,
        resume: bool,
        prompt: str,
        callbacks: ReviewCallbacks,
        guidelines: str = "",
        plugin: Path | None = None,
        skill: str | None = None,
        plan: ReviewPlan | None = None,
        model: str | None = None,
        inbox: "asyncio.Queue[str] | None" = None,
    ) -> AgentResult: ...


def _text(content: Any, limit: int = 2000) -> str:
    if isinstance(content, str):
        text = content
    elif isinstance(content, list):
        text = "\n".join(
            item.get("text", "") if isinstance(item, dict) else str(item) for item in content
        )
    else:
        text = "" if content is None else str(content)
    return text if len(text) <= limit else text[:limit] + "…"


def transcript_entries(message: Any) -> list[dict]:
    """An SDK message as plain, JSON-friendly transcript entries for the bus and UI.

    Entries from a subagent (the Agent tool) carry ``agent``: the ID of the tool
    call that started it.
    """
    entries = _entries(message)
    if agent := getattr(message, "parent_tool_use_id", None):
        for entry in entries:
            entry["agent"] = agent
    return entries


def track_tasks(message: Any, running: dict[str, str]) -> None:
    """Keep ``running`` (task ID -> what it is) up to date with the session's background tasks."""
    if isinstance(message, TaskStartedMessage):
        running[message.task_id] = message.description
    elif isinstance(message, TaskNotificationMessage):
        running.pop(message.task_id, None)
    elif isinstance(message, TaskUpdatedMessage):
        status = (getattr(message, "patch", None) or {}).get("status")
        if status in TERMINAL_TASK_STATUSES:
            running.pop(message.task_id, None)


# Claude Code's environment for a review:
REVIEW_ENV = {
    # When the session's done for now ("idle"), and when it takes up work again.
    "CLAUDE_CODE_EMIT_SESSION_STATE_EVENTS": "1",
    # Not your claude.ai connectors (mail, calendar, docs, ...): no use in a review, and
    # their tools went into every request (about 5k tokens of one's 39k, measured).
    "ENABLE_CLAUDEAI_MCP_SERVERS": "false",
}

# What the agent's still writing is shown at most this often (seconds): it comes a few
# words at a time, many times a second.
PARTIAL_EVERY = 0.1

# The pieces of a reply that are shown as they come: the delta's type, and the transcript
# entry's kind and the delta's field that has the text.
STREAMED = {"text_delta": ("text", "text"), "thinking_delta": ("thinking", "thinking")}


def session_state(message: Any) -> str | None:
    """The CLI's session state, if ``message`` reports it: ``running``,
    ``requires_action`` (it's asking something) or ``idle`` (no further turn owed:
    no background task left, nothing of yours unread)."""
    if isinstance(message, SystemMessage) and message.subtype == "session_state_changed":
        return (message.data or {}).get("state")
    return None


def _task_started_entries(message: TaskStartedMessage) -> list[dict]:
    return [
        {"kind": "task", "event": "started", "text": message.description, "id": message.task_id}
    ]


def _task_progress_entries(message: TaskProgressMessage) -> list[dict]:
    """What a background task is up to."""
    usage = message.usage or {}
    return [
        {
            "kind": "task_progress",
            "id": message.task_id,
            "text": message.description,
            "tool": message.last_tool_name,
            "tools": usage.get("tool_uses", 0),
        }
    ]


def _task_notification_entries(message: TaskNotificationMessage) -> list[dict]:
    return [
        {
            "kind": "task",
            "event": message.status,
            "text": message.summary,
            "id": message.task_id,
        }
    ]


def _assistant_entries(message: AssistantMessage) -> list[dict]:
    return [entry for block in message.content if (entry := _assistant_block_entry(block))]


def _assistant_block_entry(block: Any) -> dict | None:
    """A block of what the agent said, as an entry; None if it's empty or not for the transcript."""
    if isinstance(block, TextBlock) and block.text.strip():
        return {"kind": "text", "text": block.text}
    if isinstance(block, ThinkingBlock) and block.thinking.strip():
        return {"kind": "thinking", "text": block.thinking}
    if isinstance(block, ToolUseBlock):
        return {"kind": "tool_use", "id": block.id, "name": block.name, "input": block.input}
    return None


def _user_entries(message: UserMessage) -> list[dict]:
    """What you wrote, or what tool calls came back with (your answers, to the agent's
    questions)."""
    if isinstance(message.content, str):
        return [{"kind": "user", "text": message.content}]
    answers = given_answers(getattr(message, "tool_use_result", None))
    return [
        {
            "kind": "tool_result",
            "tool_use_id": block.tool_use_id,
            "is_error": bool(block.is_error),
            "text": _text(block.content),
            **({"answers": answers} if answers is not None else {}),
        }
        for block in message.content
        if isinstance(block, ToolResultBlock)
    ]


def _result_entries(message: ResultMessage) -> list[dict]:
    return [
        {
            "kind": "result",
            "is_error": message.is_error,
            "text": message.result,
            "turns": message.num_turns,
            "cost_usd": message.total_cost_usd,
            "duration_ms": message.duration_ms,
            "api_duration_ms": message.duration_api_ms,
            "model": _models(message),
            "usage": message.usage or {},
        }
    ]


# The transcript entries for each kind of SDK message; other kinds have none.
_ENTRIES: dict[type, Callable[[Any], list[dict]]] = {
    TaskStartedMessage: _task_started_entries,
    TaskProgressMessage: _task_progress_entries,
    TaskNotificationMessage: _task_notification_entries,
    AssistantMessage: _assistant_entries,
    UserMessage: _user_entries,
    ResultMessage: _result_entries,
}


def _entries(message: Any) -> list[dict]:
    for message_type, entries in _ENTRIES.items():
        if isinstance(message, message_type):
            return entries(message)
    return []


def _models(message: ResultMessage) -> str | None:
    return ", ".join(message.model_usage) if message.model_usage else None


@dataclass
class SessionExtras:
    """What the session file keeps that the SDK's session reader leaves out.

    Parameters:
        queued: What you wrote that the agent took mid-turn, by the message it came
            after. Claude Code stores those as attachments (``queued_command``).
        answers: Your answers to the agent's questions, by the call's ID. Claude Code
            keeps them in the call's result (``toolUseResult``).
    """

    queued: dict[str, list[str]] = field(default_factory=dict)
    answers: dict[str, dict[str, str]] = field(default_factory=dict)


def _session_file(session_id: str, cwd: Path) -> list[dict]:
    """The session file's entries (blocking: reads it); none if the SDK's reader moved."""
    try:
        from claude_agent_sdk._internal.sessions import _read_session_file

        content = _read_session_file(session_id, str(cwd)) or ""
    except Exception:
        return []
    entries = []
    for line in content.splitlines():
        try:
            entries.append(json.loads(line))
        except ValueError:
            continue
    return entries


@dataclass(frozen=True)
class SessionTotals:
    """What a session had cost, and its time on the API, before a run.

    Claude Code picks them up again when it resumes a session, so a run's result says
    the session's totals, not the run's own: take these away to get the run's.
    """

    cost_usd: float = 0.0
    api_duration_ms: int = 0


def session_totals(session_id: str, cwd: Path) -> SessionTotals:
    """The session's totals so far (blocking: reads its file), from the last
    ``cost-state`` Claude Code saved in it."""
    entries = _session_file(session_id, cwd)
    states = [entry for entry in entries if entry.get("type") == "cost-state"]
    if not states:
        return SessionTotals()
    last = states[-1]
    return SessionTotals(
        cost_usd=float(last.get("totalCostUSD") or 0.0),
        api_duration_ms=int(last.get("totalAPIDuration") or 0),
    )


async def totals_before(session_id: str, cwd: Path, resume: bool) -> SessionTotals:
    """What the session had cost before this run: nothing for a new one."""
    if not resume:
        return SessionTotals()
    return await asyncio.to_thread(session_totals, session_id, cwd)


def session_extras(session_id: str, worktree: Path) -> SessionExtras:
    """What the session file keeps that the SDK's session reader leaves out (see
    :class:`SessionExtras`), read from the file in one go."""
    extras = SessionExtras()
    last = ""  # the latest message the reader keeps
    for entry in _session_file(session_id, worktree):
        if _visible(entry):
            last = entry["uuid"]
        if prompt := _queued_prompt(entry):
            extras.queued.setdefault(last, []).append(prompt)
        extras.answers.update(_answers_in(entry))
    return extras


def _visible(entry: dict) -> bool:
    """A message the SDK's reader keeps (see its _is_visible_message)."""
    hidden = entry.get("isMeta") or entry.get("isSidechain") or entry.get("teamName")
    return entry.get("type") in ("user", "assistant") and not hidden and bool(entry.get("uuid"))


def _queued_prompt(entry: dict) -> str:
    """What you wrote, if the entry is something you wrote that the agent took mid-turn."""
    attachment = entry.get("attachment") or {}
    if entry.get("type") != "attachment" or attachment.get("type") != "queued_command":
        return ""
    prompt = attachment.get("prompt")
    return prompt if isinstance(prompt, str) and prompt.strip() else ""


def _answers_in(entry: dict) -> dict[str, dict[str, str]]:
    """Your answers, by the call's ID, if the entry is what the agent's questions came
    back with."""
    content = (entry.get("message") or {}).get("content")
    answers = given_answers(entry.get("toolUseResult"))
    if entry.get("type") != "user" or answers is None or not isinstance(content, list):
        return {}
    results = (block for block in content if isinstance(block, dict))
    return {
        block["tool_use_id"]: answers
        for block in results
        if block.get("type") == "tool_result" and block.get("tool_use_id")
    }


def given_answers(result: Any) -> dict[str, str] | None:
    """Your answers (question → answer), if a tool call's result is the agent's
    questions'; None if it isn't."""
    if not isinstance(result, dict) or "questions" not in result:
        return None
    answers = result.get("answers")
    if not isinstance(answers, dict):
        return None
    return {str(question): str(answer) for question, answer in answers.items()}


def history_entries(session_messages: list[Any], extras: SessionExtras | None = None) -> list[dict]:
    """The SDK's stored transcript (raw API messages) as transcript entries, with what
    it leaves out (``extras``, see :func:`session_extras`): what you wrote mid-turn,
    where it went, and your answers to the agent's questions."""
    extras = extras or SessionExtras()
    entries: list[dict] = []
    for item in session_messages:
        entries += _history_entries(item, extras.answers)
        for prompt in extras.queued.get(getattr(item, "uuid", None) or "", []):
            entries += _as_entries(prompt)
    return entries


def _as_entries(message: str) -> list[dict]:
    """A message to the agent as entries: what Purr's notes say (the proposals your
    message set aside, the review's comparison with its base, who said something new on
    GitHub), then what you typed (if anything: what's new on GitHub goes alone, while it
    works)."""
    notes = _NOTE.match(message)
    head = notes.group(0) if notes else ""
    entries = []
    if aside := _SET_ASIDE.search(head):
        texts = re.findall(r"“(.+?)”", aside.group(0))
        entries += [{"kind": "set_aside", "text": text} for text in texts]
    if compared := _BASE.search(head):
        entries.append({"kind": "base", "text": compared.group(1)})
    if news := _NEWS.search(head):
        entries.append({"kind": "news", "text": news.group(1)})
    if typed := _as_typed(message[len(head) :]):
        entries.append({"kind": "user", "text": typed})
    return entries


def _history_entries(item: Any, answers: dict[str, dict[str, str]]) -> list[dict]:
    """A stored message (a raw API message) as transcript entries (``answers``: yours to
    the agent's questions, by the call's ID)."""
    body = item.message if isinstance(item.message, dict) else {}
    content = body.get("content")
    if item.type == "assistant" and isinstance(content, list):
        return [entry for block in content if (entry := _stored_assistant_entry(block))]
    if item.type == "user" and isinstance(content, str):
        return _as_entries(content)
    if item.type == "user" and isinstance(content, list):
        return [entry for block in content if (entry := _stored_user_entry(block, answers))]
    return []


def _stored_assistant_entry(block: dict) -> dict | None:
    """A stored block of what the agent said, as an entry; None if it's empty or not for the
    transcript."""
    kind = block.get("type")
    if kind == "text" and str(block.get("text", "")).strip():
        return {"kind": "text", "text": block["text"]}
    if kind == "thinking" and str(block.get("thinking") or "").strip():
        return {"kind": "thinking", "text": block["thinking"]}
    if kind == "tool_use":
        return {
            "kind": "tool_use",
            "id": block.get("id"),
            "name": block.get("name"),
            "input": block.get("input") or {},
        }
    return None


def _stored_user_entry(block: dict, answers: dict[str, dict[str, str]]) -> dict | None:
    """A stored block of a user message (yours, or a tool's result), as an entry."""
    kind = block.get("type")
    if kind == "tool_result":
        given = answers.get(block.get("tool_use_id") or "")
        return {
            "kind": "tool_result",
            "tool_use_id": block.get("tool_use_id"),
            "is_error": bool(block.get("is_error")),
            "text": _text(block.get("content")),
            **({"answers": given} if given is not None else {}),
        }
    if kind == "text":
        return {"kind": "user", "text": block.get("text", "")}
    return None


_COMMAND = re.compile(
    r"\A\s*<command-message>.*?</command-message>\s*<command-name>(.*?)</command-name>"
    r"\s*(?:<command-args>(.*?)</command-args>)?\s*\Z",
    re.DOTALL,
)


def _as_typed(text: str) -> str:
    """A message (after Purr's notes) as it was typed, rather than as the session stores
    it: a slash command as typed."""
    if match := _COMMAND.match(text):
        return " ".join(part.strip() for part in match.groups() if part and part.strip())
    return text


_SENTENCE = re.compile(r"(.+?[.?!])(?:\s|$)")


def thought_headline(text: str) -> str:
    """A thought in a line, as Claude Code shows it: its heading or first sentence.

    ``Checking the lock file. The bump is deliberate, since ...`` becomes
    ``Checking the lock file…``.
    """
    text = text.strip()
    first = next((line.strip() for line in text.splitlines() if line.strip()), "")
    first = first.strip("*#_ ")  # a **heading**
    if match := _SENTENCE.match(first):
        first = match.group(1)
    if first != text:
        first = first.rstrip(".:;, ") + "…"
    return first


def describe_background(entry: dict) -> str:
    """A background task, starting or at work (``task_progress``), in a line:
    ``In the background: Bug scan · Grep · 14 tool uses``."""
    parts = [f"In the background: {entry.get('text') or 'a task'}"]
    if entry.get("tool"):
        parts.append(str(entry["tool"]))
    if uses := entry.get("tools"):
        parts.append(f"{uses} tool use{'s' if uses != 1 else ''}")
    return " · ".join(parts)


def describe_tool_use(name: str, tool_input: dict) -> str:
    """A one-line description of a tool call, for progress lines."""
    if name == PURR_TOOL_PREFIX + SUBMIT_REVIEW:
        return "Writing up the review"
    if name == PURR_TOOL_PREFIX + PROPOSE_ACTION:
        return f"Proposing: {tool_input.get('description', '')}"
    if name == PURR_TOOL_PREFIX + PROPOSE_AGAIN:
        return "Proposing again what you set aside"
    if name == "Bash":
        return f"$ {tool_input.get('command', '')}"
    if questions := questions_in(name, tool_input):
        return questions[0]["question"]
    target = (
        tool_input.get("file_path")
        or tool_input.get("pattern")
        or tool_input.get("path")
        or tool_input.get("description")  # a subagent's task
    )
    return f"{name} {target}" if target else name


def _findings(raw: list[dict]) -> list[Finding]:
    findings = []
    for item in raw:
        try:
            severity = Severity(item.get("severity", "suggestion"))
        except ValueError:
            severity = Severity.SUGGESTION
        findings.append(
            Finding(
                severity=severity,
                text=str(item.get("text", "")),
                file=item.get("file"),
                line=item.get("line") if isinstance(item.get("line"), int) else None,
            )
        )
    return findings


# What a new PR's proposal says besides its body (the PR's description).
_NEW_PR_FIELDS = ("commit", "branch", "base", "title")


def proposed(args: dict) -> dict:
    """What a proposal (``propose_action``'s arguments) would post: its body, inline
    comments and thread replies; for a new PR, its commit, branch, base and title too."""
    return {
        "body": args.get("body", ""),
        "comments": args.get("comments", []),
        "replies": args.get("replies", []),
        **{key: args[key] for key in _NEW_PR_FIELDS if args.get(key)},
    }


def _ok(text: str) -> dict:
    return {"content": [{"type": "text", "text": text}]}


def _purr_server(callbacks: ReviewCallbacks) -> McpSdkServerConfig:
    """Purr's tools for the agent: submitting its review, proposing what to post, and
    reading the PR's review threads."""

    @tool(SUBMIT_REVIEW, *TOOL_DEFINITIONS[SUBMIT_REVIEW])
    async def submit_review(args: dict) -> dict:
        await callbacks.on_submit(str(args.get("summary", "")), _findings(args.get("findings", [])))
        return _ok("Review recorded. Now call propose_action.")

    @tool(PROPOSE_ACTION, *TOOL_DEFINITIONS[PROPOSE_ACTION])
    async def propose_action(args: dict) -> dict:
        try:
            kind = ActionKind(args.get("kind"))
        except ValueError:
            return {**_ok(f"Unknown kind {args.get('kind')!r}."), "is_error": True}
        try:
            description = str(args.get("description", ""))
            action_id = await callbacks.on_propose(kind, description, proposed(args))
        except Refused as e:
            return {**_ok(f"Not proposed: {e}"), "is_error": True}
        return _ok(f"Proposed (action {action_id}). The user will approve or dismiss it.")

    @tool(PROPOSE_AGAIN, *TOOL_DEFINITIONS[PROPOSE_AGAIN])
    async def propose_again(args: dict) -> dict:
        try:
            if callbacks.on_propose_again is None:
                raise Refused("Nothing was set aside: propose it with propose_action.")
            what = await callbacks.on_propose_again()
        except Refused as e:
            return {**_ok(f"Not proposed: {e}"), "is_error": True}
        return _ok(f"Proposed again: {what}. The user will approve or dismiss it.")

    @tool(GET_REVIEW_THREADS, *TOOL_DEFINITIONS[GET_REVIEW_THREADS])
    async def get_review_threads(args: dict) -> dict:
        return _ok(json.dumps(await callbacks.on_threads(), indent=1))

    tools = [submit_review, propose_action, propose_again, get_review_threads]
    return create_sdk_mcp_server(PURR_SERVER, tools=tools)


async def _deny_github_writes(hook_input: Any, tool_use_id: str | None, context: Any) -> dict:
    """The ``PreToolUse`` hook that keeps the agent from changing GitHub."""
    # Purr's one rule. Everything else is up to Claude Code's permissions.
    reason = github_write(hook_input["tool_name"], hook_input.get("tool_input") or {})
    if not reason:
        return {}
    decision = {
        "hookEventName": "PreToolUse",
        "permissionDecision": "deny",
        "permissionDecisionReason": reason,
    }
    return {"hookSpecificOutput": decision}


def _ask_the_user(
    callbacks: ReviewCallbacks, repo: str, rules: RepoRules | None
) -> Callable[[str, dict, Any], Awaitable[Any]]:
    """Claude Code's ``can_use_tool``: when it wants to ask, the question goes to Purr's UI."""

    async def can_use_tool(name: str, tool_input: dict, context: Any) -> Any:
        suggestions = list(getattr(context, "suggestions", None) or [])
        reason = getattr(context, "decision_reason", None) or getattr(context, "title", None)
        answer = await callbacks.on_ask(name, tool_input, reason or "", rule_texts(suggestions))
        return permission_result(answer, suggestions, repo, rules, tool=name, tool_input=tool_input)

    return can_use_tool


def _agent_result(message: ResultMessage, before: SessionTotals) -> AgentResult:
    """A turn's result as the run's. Its figures are running totals, so the last turn's
    are the whole run's, less what the session had cost before it (``before``)."""
    return AgentResult(
        text=message.result,
        is_error=message.is_error,
        error=message.result if message.is_error else None,
        cost_usd=_less(message.total_cost_usd, before.cost_usd),
        turns=message.num_turns,
        duration_ms=message.duration_ms,
        api_duration_ms=_less(message.duration_api_ms, before.api_duration_ms),
        model=_models(message),
        usage=message.usage or {},
    )


Number = TypeVar("Number", int, float)


def _less(total: Number | None, before: Number) -> Number | None:
    """A running total less what it was before the run (never below nothing)."""
    return None if total is None else max(total - before, 0)


def _run_figures(entry: dict, before: SessionTotals) -> dict:
    """A turn's result entry with the run's own cost and API time, not the session's."""
    return entry | {
        "cost_usd": _less(entry.get("cost_usd"), before.cost_usd),
        "api_duration_ms": _less(entry.get("api_duration_ms"), before.api_duration_ms),
    }


class AgentRun:
    """One run of an agent session (a review's, or the repo chat's): follows its messages
    until it's done, passing their transcript entries on (``on_message``), and sends in
    what you write meanwhile (``inbox``)."""

    def __init__(
        self,
        on_message: Callable[[dict], Awaitable[None]],
        inbox: "asyncio.Queue[str] | None",
        before: SessionTotals = SessionTotals(),
    ):
        self.on_message = on_message
        self.inbox = inbox
        self.before = before  # the session's totals before the run (see SessionTotals)
        self.result = AgentResult()
        self.running: dict[str, str] = {}  # background tasks (agents, shells) still at work
        self.state: str | None = None  # the CLI's session state, once it reports one
        self.turn_over = False  # a turn ended, and no other has started since
        self.unseen = 0  # your messages sent while it was idle, until it takes up work
        self.sending = 0  # your messages on their way into the session
        self.reports = asyncio.Event()  # the CLI reports its state: messages can go in live
        self.writing = ""  # the reply (or its reasoning) it's writing, so far
        self.shown_at = float("-inf")  # when that was last passed on (monotonic): never
        self.done: dict | None = None  # the last turn's result: "done", once, at the end

    async def follow(self, client: ClaudeSDKClient) -> None:
        """Take the session's messages until the run is over, sending in what you write."""
        delivering = asyncio.create_task(self._deliver(client)) if self.inbox is not None else None
        try:
            await self._take_messages(client)
        finally:
            if delivering:
                delivering.cancel()

    async def finish(self) -> AgentResult:
        """Say the run is done (with its last turn's result entry), and return its result."""
        if self.done:
            await self.on_message(self.done)
        return self.result

    def _over(self) -> bool:
        """Whether the run is done: its turn is over, and the CLI says it's idle with
        nothing of yours on its way in or unread."""
        if self.state is None:  # a CLI that doesn't say: the result is all there is
            return self.turn_over and not self.running
        pending = self.sending or self.unseen or (self.inbox is not None and not self.inbox.empty())
        return self.turn_over and self.state == "idle" and not pending

    async def _deliver(self, client: ClaudeSDKClient) -> None:
        """Send what you write into the session as it comes, once the CLI reports its state."""
        await self.reports.wait()
        while True:
            text = await self.inbox.get()
            self.sending += 1
            if self.state == "idle":
                self.unseen += 1  # it's done for now: wait until it takes this up
            try:
                await client.query(text)
            finally:
                self.sending -= 1

    async def _take_messages(self, client: ClaudeSDKClient) -> None:
        async for message in client.receive_messages():
            if await self._take(message):
                return

    async def _take(self, message: Any) -> bool:
        """Take in the session's next message; whether the run is over with it."""
        if (state := session_state(message)) is not None:
            self._state_changed(state)
            return self._over()
        if isinstance(message, StreamEvent):
            if (partial := self._streamed(message)) is not None:
                await self.on_message(partial)
            return False
        if isinstance(message, AssistantMessage) and not message.parent_tool_use_id:
            self.turn_over, self.unseen = False, 0  # a turn under way
        await self._pass_on(self._tracked_entries(message))
        if not isinstance(message, ResultMessage):
            return False
        self.result = _agent_result(message, self.before)
        # A turn can end with agents still working in the background
        # ("I'll get back to you"): Claude Code carries on when they
        # report, so the run isn't over until none are left.
        self.turn_over = True
        return self._over()

    def _streamed(self, message: StreamEvent) -> dict | None:
        """What the agent's writing so far, from a piece of its reply as it comes: a
        ``partial`` entry, at most every PARTIAL_EVERY seconds. The whole of it comes
        next, as its own entry, once it's written. Not its agents': they aren't shown."""
        event = message.event
        if message.parent_tool_use_id:
            return None
        if event.get("type") == "content_block_start":
            self.writing = ""
            return None
        delta = event.get("delta") or {}
        if event.get("type") != "content_block_delta" or delta.get("type") not in STREAMED:
            return None
        kind, text = STREAMED[delta["type"]]
        self.writing += delta.get(text) or ""
        now = time.monotonic()
        if now - self.shown_at < PARTIAL_EVERY:
            return None
        self.shown_at = now
        return {"kind": "partial", "of": kind, "text": self.writing}

    def _state_changed(self, state: str) -> None:
        self.state = state
        self.reports.set()
        if state == "running":
            self.unseen = 0

    def _tracked_entries(self, message: Any) -> list[dict]:
        """The message's transcript entries, keeping track of the background tasks: which
        one reported, and how many are out when that changes."""
        entries = transcript_entries(message)
        for entry in entries:
            if entry["kind"] == "task" and entry.get("id") in self.running:
                # Say which task it was: its report is often a note to the
                # agent ("delivered to you as a message from ...").
                entry["text"] = self.running[entry["id"]]
        out = len(self.running)
        track_tasks(message, self.running)
        if len(self.running) != out:  # for the working line, not the transcript
            entries.append({"kind": "background", "running": len(self.running)})
        return entries

    async def _pass_on(self, entries: list[dict]) -> None:
        for entry in entries:
            if entry["kind"] == "result":
                # A turn's end, maybe not the run's.
                self.done = _run_figures(entry, self.before)
                continue
            await self.on_message(entry)


class ClaudeReviewAgent:
    """Runs reviews as Claude Agent SDK sessions.

    Permissions are Claude Code's own (see :mod:`purr.review.policy`): its
    ``permission_mode``, your Claude Code settings, the rules you allowed for
    the repo, and its sandbox if ``sandbox``. Purr only adds: nothing that
    changes GitHub.

    Args:
        model: Model to use; None uses Claude Code's configured default.
        max_budget_usd: Optional spending cap per run.
        instructions: Your review and code style.
        rules: The rules you allowed per repo ("always" at a permission prompt).
        permission_mode: Claude Code's permission mode for reviews.
        sandbox: Run the agents' commands in Claude Code's sandbox.
    """

    def __init__(
        self,
        *,
        model: str | None = None,
        max_budget_usd: float | None = None,
        instructions: ReviewInstructions | None = None,
        rules: RepoRules | None = None,
        permission_mode: str = "auto",
        sandbox: bool = False,
    ):
        self._model = model
        self._max_budget_usd = max_budget_usd
        self._instructions = instructions
        self._rules = rules
        self._permission_mode = permission_mode
        self._sandbox = sandbox

    def session_exists(self, session_id: str, worktree: Path) -> bool:
        return get_session_info(session_id, directory=str(worktree)) is not None

    def history(self, session_id: str, worktree: Path) -> list[dict]:
        messages = get_session_messages(session_id, directory=str(worktree))
        return history_entries(messages, session_extras(session_id, worktree))

    async def run(
        self,
        *,
        pr: PR,
        worktree: Path,
        session_id: str,
        resume: bool,
        prompt: str,
        callbacks: ReviewCallbacks,
        guidelines: str = "",
        plugin: Path | None = None,
        skill: str | None = None,
        plan: ReviewPlan | None = None,
        model: str | None = None,
        inbox: "asyncio.Queue[str] | None" = None,
    ) -> AgentResult:
        """Run the agent until it's done: its turn ended, its background tasks
        reported, and nothing you wrote meanwhile (``inbox``) is left unread.

        What you write while it works goes into its session straight away, and
        Claude Code takes it at the agent's next step, as when you type while it
        works. That takes the CLI saying when it's done (``session_state``); from
        one that doesn't, it stays in ``inbox`` for after the run.
        """
        options = self._options(
            pr=pr,
            worktree=worktree,
            session_id=session_id,
            resume=resume,
            callbacks=callbacks,
            guidelines=guidelines,
            plugin=plugin,
            skill=skill,
            plan=plan,
            model=model,
        )
        before = await totals_before(session_id, worktree, resume)
        async with ClaudeSDKClient(options) as client:
            run = AgentRun(callbacks.on_message, inbox, before)
            await client.query(prompt)
            await run.follow(client)
        return await run.finish()

    def _options(
        self,
        *,
        pr: PR,
        worktree: Path,
        session_id: str,
        resume: bool,
        callbacks: ReviewCallbacks,
        guidelines: str,
        plugin: Path | None,
        skill: str | None,
        plan: ReviewPlan | None,
        model: str | None,
    ) -> ClaudeAgentOptions:
        """The review session's options: Purr's instructions and tools, and Claude Code's
        own permissions plus Purr's one rule."""
        return ClaudeAgentOptions(
            cwd=str(worktree),
            system_prompt={
                "type": "preset",
                "preset": "claude_code",
                "append": self._system_prompt(pr, guidelines, skill, plan, plugin),
            },
            mcp_servers={PURR_SERVER: _purr_server(callbacks)},
            # The repo's own skills and agents, from its default branch.
            plugins=[{"type": "local", "path": str(plugin)}] if plugin else [],
            hooks={"PreToolUse": [HookMatcher(matcher=None, hooks=[_deny_github_writes])]},
            can_use_tool=_ask_the_user(callbacks, pr.repo, self._rules),
            permission_mode=self._permission_mode,  # type: ignore[arg-type]
            # The rules you allowed for the repo, Purr's GitHub rule, the sandbox.
            settings=(
                self._rules.settings(pr.repo, sandbox=self._sandbox)
                if self._rules
                else json.dumps({"permissions": {"deny": GITHUB_DENY_RULES}})
            ),
            disallowed_tools=list(GITHUB_DENY_RULES),
            allowed_tools=list(PURR_TOOLS),  # Purr's own: they only tell Purr things
            # Only the user's own settings: a PR's .claude/settings.json could define
            # hooks, and those run commands. The repo's skills come in as a plugin.
            setting_sources=["user"],
            # Summaries of the agent's reasoning, shown in the PR session like
            # Claude Code does (the default, "omitted", returns them empty).
            thinking={"type": "adaptive", "display": "summarized"},
            # The reply as it's written, a few words at a time, as Claude Code shows it.
            include_partial_messages=True,
            model=model or self._model,
            stderr=log_stderr,
            max_budget_usd=self._max_budget_usd,
            resume=session_id if resume else None,
            session_id=None if resume else session_id,
            env=REVIEW_ENV,
        )

    def _system_prompt(
        self,
        pr: PR,
        guidelines: str,
        skill: str | None,
        plan: ReviewPlan | None,
        plugin: Path | None,
    ) -> str:
        """What Purr adds to Claude Code's system prompt: how to review, and what to hold
        the PR to."""
        return (
            INSTRUCTIONS.format(repo=pr.repo, number=pr.number)
            + guidelines_section(pr.repo, guidelines)
            + _skill_part(pr.repo, skill, plan, plugin)
            + (plan_section(plan) if plan else "")
            + (YOURS_SECTION if pr.authored else "")
            + (self._instructions.for_repo(pr.repo) if self._instructions else "")
        )


# Opening a session in Claude Code itself (the `c` key). Same protections as in
# Purr: only the user's settings load (a PR's could define hooks), and GitHub
# writes are disallowed. Everything else gets Claude Code's usual prompts.
CLAUDE_CODE_NOTE = (
    "You're in Purr's worktree for {pr}, continuing a review session. Don't post to "
    "GitHub or push; Purr's submit_review and propose_action tools aren't available "
    "here, so describe any recommendation and the user will act on it in Purr."
)
# In Claude Code itself Purr's check doesn't run, so `gh api` goes entirely.
CLAUDE_CODE_DISALLOWED = [*GITHUB_DENY_RULES, "Bash(gh api:*)"]


def claude_code_command(session_id: str, pr: str, claude: str = "claude") -> list[str]:
    """The command that resumes a review session in Claude Code.

    ``--resume`` keeps the session ID (``--fork-session`` would make a new one),
    so Purr picks the same session up again afterwards.
    """
    return [
        claude,
        "--resume",
        session_id,
        "--setting-sources",
        "user",
        "--append-system-prompt",
        CLAUDE_CODE_NOTE.format(pr=pr),
        "--disallowedTools",
        *CLAUDE_CODE_DISALLOWED,
    ]
