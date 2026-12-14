"""The repo chat: a conversation about one repo's PRs, under the PR list (``g``).

It's one Claude Agent SDK session per repo, which only reads. It has none of Claude
Code's own tools, only Purr's: they tell it about the repo's PRs, from Purr's store and
clone (GitHub only for descriptions), and show the PRs it found in the PR list. It
can't start or post anything. To review PRs it found, it marks them in the list, and
you press ``r``.
"""

import asyncio
import re
from collections import Counter
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from datetime import date
from itertools import groupby
from pathlib import Path
from typing import Any, Protocol

from claude_agent_sdk import (
    ClaudeAgentOptions,
    ClaudeSDKClient,
    McpSdkServerConfig,
    create_sdk_mcp_server,
    get_session_info,
    get_session_messages,
    tool,
)

from purr.claude import log_stderr
from purr.groups import GROUPS, label, listed_group
from purr.models import PR, GHState, PRDetails, PRRef
from purr.review.agent import (
    AgentResult,
    AgentRun,
    history_entries,
    session_extras,
    totals_before,
)
from purr.review.tools import PURR_SERVER, PURR_TOOL_PREFIX

# The chat's runs, messages and prompts are kept as a PR's are (see Store.start_run),
# under this number: no PR has it.
CHAT_NUMBER = 0

LIST_PRS = "list_prs"
FIND_PRS_BY_FILE = "find_prs_by_file"
PR_DETAILS = "pr_details"
SHOW_PRS = "show_prs"
CHAT_TOOLS = [
    PURR_TOOL_PREFIX + name for name in (LIST_PRS, FIND_PRS_BY_FILE, PR_DETAILS, SHOW_PRS)
]
LIST_SHOWN = 100  # PRs list_prs names at most: a big repo's every PR is too long to read
MOST_DETAILS = 20  # PRs pr_details reads at once (GitHub's batch)
FILES_SHOWN = 5  # matching files find_prs_by_file names per PR
DESCRIPTION_SHOWN = 2000  # characters of a PR's description pr_details gives

INSTRUCTIONS = """\
You're the repo chat in Purr, an app the user reviews GitHub pull requests with. This
chat is about the open PRs of {repo}: you answer questions about them, and find the ones
the user asks for. You only read: you can't review, post or change anything, and you
have no tools but Purr's:

- list_prs: the open PRs, with their group in Purr's list; those by an author, in a
  group or with a title matching, if you say.
- find_prs_by_file: the PRs that change files whose paths match a pattern.
- pr_details: a few PRs' descriptions, labels, CI state and files.
- show_prs: shows PRs in Purr's list in place of the rest.

Purr's list puts each PR in a group:
- NEEDS YOU: reviewed here, and waiting on the user: a proposal to post, a question,
  replies to answer.
- TO MERGE: approved as it is: merging is next.
- REVIEWING: its review is under way.
- REVIEW REQUESTED: someone asked for the user's review.
- UP NEXT: PRs from the pool that Purr suggests the user looks at next.
- WAITING: someone else's turn: its author's, or, on the user's own PR, its reviewers'.
- OTHERS REVIEWING: someone else is assigned.
- NOT REVIEWED: the pool: nobody's assigned, and it hasn't been reviewed here.

How to answer:
- The chat is a small box under the PR list, so be brief: a line or two when you can.
- When the answer is a set of PRs, call show_prs with them: the list then shows just
  those, and the user goes through them there. Don't list them again in your reply: say
  how many there are, and what stands out, if anything.
- When the user wants to do something to several PRs (review them, review them again),
  call show_prs with mark set: Purr marks them, and r in the list reviews them all,
  asking first about any reviewed already. Say so in a line. You can't start reviews
  yourself.
- A repo can have hundreds of open PRs, and list_prs gives 100 at most (the groups that
  need the user first): use its author, group and title filters rather than reading
  through every PR.
- Titles say a lot, but not everything: use find_prs_by_file when the question is about
  a part of the code, and pr_details when you need what a PR is about. Say when you're
  not sure a PR belongs.
- Refer to PRs by number (#123).
"""

_FILTERS = {
    "type": "object",
    "properties": {
        "author": {
            "type": "string",
            "description": "Only PRs whose author's GitHub login has this in it, any case.",
        },
        "group": {
            "type": "string",
            "enum": [name for _, _, name, _ in GROUPS],
            "description": "Only PRs in this group of Purr's list.",
        },
        "title": {
            "type": "string",
            "description": "Only PRs whose title matches this regular expression (case "
            "doesn't matter), e.g. 'daily|dial-?out'.",
        },
    },
}
_NUMBERS = {
    "type": "array",
    "items": {"type": "integer"},
    "description": "PR numbers.",
}
TOOL_DEFINITIONS: dict[str, tuple[str, dict]] = {
    LIST_PRS: (
        "The repo's open PRs: how many in each group of Purr's list, then under each "
        "group's name, in the list's order, a line per PR, newest first: its number and "
        "title, author, what it has to do with the user or who's assigned, and how many "
        "days ago it was opened and last updated (12d/3d). The filters, all optional, "
        f"narrow it down; at most {LIST_SHOWN} PRs are listed.",
        _FILTERS,
    ),
    FIND_PRS_BY_FILE: (
        "The open PRs that change files whose paths match a regular expression (case "
        "doesn't matter), with the files that match. From Purr's clone: quick.",
        {
            "type": "object",
            "properties": {
                "pattern": {
                    "type": "string",
                    "description": "A regular expression, e.g. 'transports/daily' or "
                    r"'(stt|tts)/.*\.py$'.",
                }
            },
            "required": ["pattern"],
        },
    ),
    PR_DETAILS: (
        f"Up to {MOST_DETAILS} PRs' descriptions, labels, CI state, size and files, from "
        "GitHub: a second or two.",
        {"type": "object", "properties": {"numbers": _NUMBERS}, "required": ["numbers"]},
    ),
    SHOW_PRS: (
        "Show just these PRs in Purr's list, in place of the rest, for the user to go "
        "through (esc there shows every PR again). An empty list shows them all again. "
        "With mark, they're marked too, and r in the list reviews them all.",
        {
            "type": "object",
            "properties": {
                "numbers": _NUMBERS,
                "mark": {
                    "type": "boolean",
                    "description": "Mark them, for the user to review them all (r).",
                },
            },
            "required": ["numbers"],
        },
    ),
}


def chat_ref(repo: str) -> PRRef:
    """What the repo's chat is kept under, where a PR's conversation is under its ref."""
    return PRRef(repo, CHAT_NUMBER)


# -- What the tools say -----------------------------------------------------------------


@dataclass(frozen=True)
class PRFilter:
    """Which PRs list_prs is asked for (see its filters); every one, if none."""

    author: str = ""
    group: str = ""
    title: str = ""

    @classmethod
    def of(cls, args: dict) -> "PRFilter":
        return cls(**{name: str(args.get(name) or "") for name in ("author", "group", "title")})

    def keeps(self, pr: PR, group: str) -> bool:
        return (
            self.author.lower() in pr.author.lower()
            and self.group.upper() in ("", group)
            and re.search(self.title, pr.title, re.IGNORECASE) is not None
        )

    def __str__(self) -> str:
        said = [f"by an author matching {self.author!r}"] if self.author else []
        said += [f"in {self.group.upper()}"] if self.group else []
        said += [f"with a title matching {self.title!r}"] if self.title else []
        return ", ".join(said)


def pr_lines(
    prs: Iterable[PR], up_next: set[str], today: date, wanted: PRFilter = PRFilter()
) -> str:
    """The repo's open PRs that are ``wanted``, as list_prs says them: how many, in which
    groups, then the first LIST_SHOWN under their groups' names, in the list's order
    (each group's PRs newest first). Short: a big repo has hundreds."""
    try:
        re.compile(wanted.title)
    except re.error as e:
        return f"Not a regular expression: {e}."
    open_prs = [pr for pr in prs if pr.gh_state == GHState.OPEN]
    groups = {pr.number: label(listed_group(pr, up_next)) for pr in open_prs}
    order = {name: i for i, (_, _, name, _) in enumerate(GROUPS)}
    listed = sorted(
        (pr for pr in open_prs if wanted.keeps(pr, groups[pr.number])),
        key=lambda pr: (order.get(groups[pr.number], len(order)), -pr.number),
    )
    head = f"Today is {today.isoformat()}. {_how_many(len(listed), len(open_prs), wanted)}"
    more = len(listed) - LIST_SHOWN
    tail = [f"…and {more} more: narrow it down to see them."] if more > 0 else []
    shown = _grouped(listed[:LIST_SHOWN], groups, today)
    return "\n".join([head, _by_group(listed, groups), *shown, *tail])


def _how_many(matched: int, open_prs: int, wanted: PRFilter) -> str:
    if not str(wanted):
        return f"{open_prs} open PRs."
    return f"{matched} of {open_prs} open PRs are {wanted}."


def _by_group(listed: list[PR], groups: dict[int, str]) -> str:
    counts = Counter(groups[pr.number] for pr in listed)
    named = [f"{name} {counts[name]}" for _, _, name, _ in GROUPS if counts[name]]
    return f"By group: {', '.join(named) or 'none'}."


def _grouped(prs: list[PR], groups: dict[int, str], today: date) -> list[str]:
    """Each group's name once (``NEEDS YOU:``), then its PRs' lines."""
    lines: list[str] = []
    for group, its in groupby(prs, key=lambda pr: groups[pr.number]):
        lines += [f"{group}:", *(_pr_line(pr, today) for pr in its)]
    return lines


def _pr_line(pr: PR, today: date) -> str:
    """``#12 Fix the bus · alice · assigned to bob · 12d/3d``: the days since it was
    opened and since it was last updated."""
    ages = f"{_days_ago(pr.created_at, today)}/{_days_ago(pr.updated_at, today)}"
    return " · ".join([f"#{pr.number} {pr.title}", pr.author, *_yours(pr), ages])


def _days_ago(at: str | None, today: date) -> str:
    return f"{(today - date.fromisoformat(at[:10])).days}d" if at else "?"


def _yours(pr: PR) -> list[str]:
    """What the PR has to do with the user: theirs, assigned to them, asking them."""
    said = ["the user's own"] if pr.authored else []
    if pr.assigned_to_me:
        said.append("assigned to the user")
    elif pr.assignees:
        said.append(f"assigned to {', '.join(pr.assignees)}")
    if pr.requested_from_me:
        said.append("asks for the user's review")
    return said


def file_matches(files: list[tuple[PR, frozenset[str]]], pattern: str) -> str:
    """The PRs that change files matching ``pattern``, as find_prs_by_file says them.
    ``files`` has what each open PR changes (empty: not known yet)."""
    try:
        wanted = re.compile(pattern, re.IGNORECASE)
    except re.error as e:
        return f"Not a regular expression: {e}."
    found = [(pr, sorted(f for f in changed if wanted.search(f))) for pr, changed in files]
    lines = [_matched(pr, paths) for pr, paths in found if paths]
    unknown = sum(1 for _, changed in files if not changed)
    head = f"{len(lines)} of {len(files)} open PRs change files matching {pattern!r}"
    note = f" ({unknown} PRs' files aren't known yet)" if unknown else ""
    return "\n".join([head + note + (":" if lines else "."), *lines])


def _matched(pr: PR, paths: list[str]) -> str:
    more = f" (+{len(paths) - FILES_SHOWN} more)" if len(paths) > FILES_SHOWN else ""
    return f"#{pr.number} {pr.title}: {', '.join(paths[:FILES_SHOWN])}{more}"


def details_text(pr: PR, details: PRDetails | None) -> str:
    """A PR's details, as pr_details says them."""
    head = f"#{pr.number} {pr.title} (by {pr.author})"
    if details is None:
        return f"{head}\nCouldn't read it from GitHub."
    lines = [
        head,
        f"Base: {details.base or '?'}; +{details.additions} -{details.deletions} in "
        f"{details.changed_files} files; CI: {details.checks or 'none'}",
    ]
    if details.labels:
        lines.append(f"Labels: {', '.join(details.labels)}")
    lines.append(f"Files: {', '.join(f.path for f in details.files) or 'none'}")
    body = details.body.strip() or "(no description)"
    cut = "…" if len(body) > DESCRIPTION_SHOWN else ""
    return "\n".join([*lines, body[:DESCRIPTION_SHOWN] + cut])


# -- The agent ----------------------------------------------------------------------------


@dataclass(frozen=True)
class ChatCallbacks:
    """How a chat's agent reports back, and what its tools ask Purr (the chat worker).

    Parameters:
        on_message: Each transcript entry (see purr.review.agent.transcript_entries).
        list_prs: list_prs's answer, for the PRs asked for.
        find_prs: find_prs_by_file's answer, for a pattern.
        pr_details: pr_details's answer, for some PR numbers.
        show_prs: Show these PRs in the list (marked, if asked); what to tell the agent.
    """

    on_message: Callable[[dict], Awaitable[None]]
    list_prs: Callable[[PRFilter], Awaitable[str]]
    find_prs: Callable[[str], Awaitable[str]]
    pr_details: Callable[[list[int]], Awaitable[str]]
    show_prs: Callable[[list[int], bool], Awaitable[str]]


class ChatAgent(Protocol):
    def session_exists(self, session_id: str, cwd: Path) -> bool:
        """Whether the session has started (it has a file to resume)."""
        ...

    def history(self, session_id: str, cwd: Path) -> list[dict]:
        """The session's transcript entries so far."""
        ...

    async def run(
        self,
        *,
        repo: str,
        cwd: Path,
        session_id: str,
        resume: bool,
        prompt: str,
        callbacks: ChatCallbacks,
        inbox: "asyncio.Queue[str]",
    ) -> AgentResult:
        """Run the agent on ``prompt`` until it's done, sending in what's put in ``inbox``
        meanwhile (see AgentRun)."""
        ...


def _ok(text: str) -> dict:
    return {"content": [{"type": "text", "text": text}]}


def _numbers(args: dict) -> list[int]:
    return [n for n in args.get("numbers") or [] if isinstance(n, int)]


def _chat_server(callbacks: ChatCallbacks) -> McpSdkServerConfig:
    """Purr's tools for the chat's agent."""

    @tool(LIST_PRS, *TOOL_DEFINITIONS[LIST_PRS])
    async def list_prs(args: dict) -> dict:
        return _ok(await callbacks.list_prs(PRFilter.of(args)))

    @tool(FIND_PRS_BY_FILE, *TOOL_DEFINITIONS[FIND_PRS_BY_FILE])
    async def find_prs_by_file(args: dict) -> dict:
        return _ok(await callbacks.find_prs(str(args.get("pattern", ""))))

    @tool(PR_DETAILS, *TOOL_DEFINITIONS[PR_DETAILS])
    async def pr_details(args: dict) -> dict:
        return _ok(await callbacks.pr_details(_numbers(args)[:MOST_DETAILS]))

    @tool(SHOW_PRS, *TOOL_DEFINITIONS[SHOW_PRS])
    async def show_prs(args: dict) -> dict:
        return _ok(await callbacks.show_prs(_numbers(args), bool(args.get("mark"))))

    tools = [list_prs, find_prs_by_file, pr_details, show_prs]
    return create_sdk_mcp_server(PURR_SERVER, tools=tools)


class ClaudeChatAgent:
    """Runs repo chats as Claude Agent SDK sessions, each in a folder of its own
    (``cwd``): there's nothing to read there, but it keeps the session's file apart.

    Args:
        model: Model to use; None uses Claude Code's configured default.
    """

    def __init__(self, *, model: str | None = None):
        self._model = model

    def session_exists(self, session_id: str, cwd: Path) -> bool:
        return get_session_info(session_id, directory=str(cwd)) is not None

    def history(self, session_id: str, cwd: Path) -> list[dict]:
        if not self.session_exists(session_id, cwd):
            return []
        messages = get_session_messages(session_id, directory=str(cwd))
        return history_entries(messages, session_extras(session_id, cwd))

    async def run(
        self,
        *,
        repo: str,
        cwd: Path,
        session_id: str,
        resume: bool,
        prompt: str,
        callbacks: ChatCallbacks,
        inbox: "asyncio.Queue[str]",
    ) -> AgentResult:
        options = self._options(repo, cwd, session_id, resume, callbacks)
        before = await totals_before(session_id, cwd, resume)
        async with ClaudeSDKClient(options) as client:
            run = AgentRun(callbacks.on_message, inbox, before)
            await client.query(prompt)
            await run.follow(client)
        return await run.finish()

    def _options(
        self, repo: str, cwd: Path, session_id: str, resume: bool, callbacks: ChatCallbacks
    ) -> ClaudeAgentOptions:
        """Purr's tools and nothing else: no tools of Claude Code's own, nor your MCP
        servers or settings, which would only slow it down; anything else is refused
        without asking (``dontAsk``)."""
        options: dict[str, Any] = {
            "cwd": str(cwd),
            "system_prompt": INSTRUCTIONS.format(repo=repo),
            "tools": [],
            "mcp_servers": {PURR_SERVER: _chat_server(callbacks)},
            "strict_mcp_config": True,
            "allowed_tools": list(CHAT_TOOLS),
            "permission_mode": "dontAsk",
            "setting_sources": [],
            "thinking": {"type": "adaptive", "display": "summarized"},
            "model": self._model,
            "stderr": log_stderr,
            "resume": session_id if resume else None,
            "session_id": None if resume else session_id,
            # When the session's done for now ("idle"), for what you write meanwhile.
            "env": {"CLAUDE_CODE_EMIT_SESSION_STATE_EVENTS": "1"},
        }
        return ClaudeAgentOptions(**options)
