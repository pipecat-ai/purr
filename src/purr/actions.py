"""Executing approved actions on GitHub.

Purr writes to GitHub from here, and only when the user says so: a pending action
they approved, a comment they saved (or changed, or deleted), a review they asked
for (assigning them), a merge they confirmed, workflows they let run, a PR they
closed or opened. Writes go through ``gh``, as the user; a push goes through git
(``GitRepos.push``). An approval with nothing else to say is "LGTM".
"""

import asyncio
import json
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Protocol

from loguru import logger

from purr.models import ActionKind, DraftComment, PendingAction, PRRef

_REVIEW_EVENTS = {
    ActionKind.APPROVE: "APPROVE",
    ActionKind.REQUEST_CHANGES: "REQUEST_CHANGES",
    ActionKind.COMMENT: "COMMENT",
}


class ActionError(Exception):
    """GitHub refused or couldn't be reached."""


class Commented(ActionError):
    """A close whose comment went up, but not the close."""


class GitHubWriter(Protocol):
    async def submit_review(
        self, ref: PRRef, *, event: str, body: str, comments: list[dict], commit_id: str
    ) -> str: ...

    async def assign_self(self, ref: PRRef) -> None: ...

    async def reply_to_thread(self, thread_id: str, body: str) -> str: ...

    async def edit_review_comment(self, comment_id: str, body: str) -> str: ...

    async def post_line_comment(self, ref: PRRef, comment: dict, *, commit_id: str) -> str: ...

    async def post_pr_comment(self, ref: PRRef, body: str) -> str: ...

    async def edit_pr_comment(self, comment_id: str, body: str) -> str: ...

    async def delete_comment(self, comment_id: str, *, on_line: bool) -> None: ...

    async def merge(
        self, ref: PRRef, *, node_id: str, method: str, sha: str, email: str = ""
    ) -> None: ...

    async def approve_run(self, repo: str, run_id: int) -> None: ...

    async def close(self, ref: PRRef) -> None: ...

    async def open_pr(
        self, repo: str, *, head: str, base: str, title: str, body: str
    ) -> tuple[int, str]: ...


@dataclass
class Posted:
    """What posting an action did. ``warnings`` lists parts that didn't go through."""

    url: str
    warnings: list[str] = field(default_factory=list)


def _folded(body: str, comments: list[dict]) -> str:
    """Inline comments written into the review body, for when GitHub won't place them."""
    notes = "\n".join(f"- `{c['path']}:{c['line']}`: {c['body']}" for c in comments)
    return f"{body.strip()}\n\n{notes}" if body.strip() else notes


async def execute(
    writer: GitHubWriter,
    action: PendingAction,
    *,
    head_sha: str,
    mine: Sequence[DraftComment] = (),
) -> Posted:
    """Post an approved action: the review, with your inline comments (``mine``) next to
    the agent's, then any replies in existing threads. A close posts what it says that
    way too, as a comment, then closes the PR.

    Raises ActionError if the review itself can't be posted. A reply that fails
    after the review went up is a warning instead, so retrying can't post the
    review twice.
    """
    if action.kind == ActionKind.CLOSE:
        return await _close(writer, action, head_sha, mine)
    event = _REVIEW_EVENTS.get(action.kind)
    if event is None:
        raise ActionError(f"Purr can't {action.kind.value.replace('_', ' ')} yet")
    return await _post(writer, action, event, head_sha, mine)


async def _post(
    writer: GitHubWriter,
    action: PendingAction,
    event: str,
    head_sha: str,
    mine: Sequence[DraftComment],
) -> Posted:
    replies = [
        r for r in action.payload.get("replies") or [] if r.get("thread_id") and r.get("body")
    ]
    url = await _review(writer, action, event, head_sha, mine, only_replies=bool(replies))
    warnings = []
    for reply in replies:
        try:
            reply_url = await writer.reply_to_thread(reply["thread_id"], reply["body"])
            url = url or reply_url
        except ActionError as e:
            warnings.append(f"A reply in a review thread didn't go through: {e}")
    return Posted(url=url, warnings=warnings)


async def _close(
    writer: GitHubWriter, action: PendingAction, head_sha: str, mine: Sequence[DraftComment]
) -> Posted:
    """What the close says, if anything (as GitHub's "Close with comment" does), then the
    close. Raises Commented if the comment went up but the close didn't."""
    posted = Posted(url="")
    if _says_something(action.payload) or mine:
        posted = await _post(writer, action, "COMMENT", head_sha, mine)
    try:
        await writer.close(action.pr)
    except ActionError as e:
        if posted.url:
            raise Commented(str(e)) from e
        raise
    pr_url = f"https://github.com/{action.pr.repo}/pull/{action.pr.number}"
    return Posted(url=posted.url or pr_url, warnings=posted.warnings)


def _says_something(payload: dict) -> bool:
    return any(payload.get(part) for part in ("body", "comments", "replies"))


async def post_comments(writer: GitHubWriter, ref: PRRef, mine: Sequence[DraftComment]) -> str:
    """Your inline comments as a review of their own (a comment), on the commit they're on
    (all the same one). Raises ActionError if GitHub doesn't take it."""
    return await writer.submit_review(
        ref,
        event="COMMENT",
        body="",
        comments=[comment.for_github() for comment in mine],
        commit_id=mine[0].head_sha,
    )


async def _review(
    writer: GitHubWriter,
    action: PendingAction,
    event: str,
    head_sha: str,
    mine: Sequence[DraftComment],
    *,
    only_replies: bool,
) -> str:
    body = str(action.payload.get("body") or "")
    comments = [
        {"path": c["path"], "line": int(c["line"]), "side": "RIGHT", "body": c["body"]}
        for c in action.payload.get("comments") or []
        if c.get("path") and c.get("line") and c.get("body")
    ] + [comment.for_github() for comment in mine]
    if not body and not comments and event == "COMMENT" and only_replies:
        return ""  # just replies, no review to submit
    if not body and not comments:
        # GitHub wants some text for these; an approval with nothing else to say: LGTM.
        body = "LGTM" if event == "APPROVE" else action.description
    try:
        return await writer.submit_review(
            action.pr,
            event=event,
            body=body,
            comments=comments,
            commit_id=head_sha,
        )
    except ActionError as e:
        if not comments or "line" not in str(e).lower():
            raise
        # A comment pointed at a line outside the diff; post them in the body instead.
        logger.warning(f"Inline comments on {action.pr} rejected ({e}); folding them into the body")
        return await writer.submit_review(
            action.pr,
            event=event,
            body=_folded(body, comments),
            comments=[],
            commit_id=head_sha,
        )


_REPLY = (
    "mutation($id: ID!, $body: String!) {"
    " addPullRequestReviewThreadReply(input: {pullRequestReviewThreadId: $id, body: $body})"
    " { comment { url } } }"
)
_EDIT = (
    "mutation($id: ID!, $body: String!) {"
    " updatePullRequestReviewComment(input: {pullRequestReviewCommentId: $id, body: $body})"
    " { pullRequestReviewComment { url } } }"
)
_EDIT_PR = (
    "mutation($id: ID!, $body: String!) {"
    " updateIssueComment(input: {id: $id, body: $body}) { issueComment { url } } }"
)
# Deleting a comment of yours: on a line (in a review thread), or on the PR itself.
_DELETE = {
    True: "mutation($id: ID!) { deletePullRequestReviewComment(input: {id: $id})"
    " { clientMutationId } }",
    False: "mutation($id: ID!) { deleteIssueComment(input: {id: $id}) { clientMutationId } }",
}
# A merge, only at the head you approved ($sha), as $email (none: GitHub picks).
_MERGE = (
    "mutation($id: ID!, $method: PullRequestMergeMethod!, $sha: GitObjectID!, $email: String)"
    " { mergePullRequest(input: {pullRequestId: $id, mergeMethod: $method,"
    " expectedHeadOid: $sha, authorEmail: $email}) { pullRequest { url } } }"
)


class GhWriter:
    """Writes to GitHub with the GitHub CLI.

    Args:
        gh: The GitHub CLI executable.
    """

    def __init__(self, gh: str = "gh"):
        self._gh = gh

    async def submit_review(
        self, ref: PRRef, *, event: str, body: str, comments: list[dict], commit_id: str
    ) -> str:
        request = {"event": event, "body": body, "comments": comments, "commit_id": commit_id}
        result = await self._api(f"repos/{ref.repo}/pulls/{ref.number}/reviews", request)
        return result.get("html_url", "")

    async def assign_self(self, ref: PRRef) -> None:
        """Assign the current user, so teammates see the PR is taken."""
        await self._run("pr", "edit", str(ref.number), "--repo", ref.repo, "--add-assignee", "@me")

    async def reply_to_thread(self, thread_id: str, body: str) -> str:
        data = await self._mutation(_REPLY, id=thread_id, body=body)
        return _url(data, "addPullRequestReviewThreadReply", "comment")

    async def edit_review_comment(self, comment_id: str, body: str) -> str:
        """New words for an inline comment of yours already on GitHub (its node id)."""
        data = await self._mutation(_EDIT, id=comment_id, body=body)
        return _url(data, "updatePullRequestReviewComment", "pullRequestReviewComment")

    async def post_line_comment(self, ref: PRRef, comment: dict, *, commit_id: str) -> str:
        """A comment on lines of the PR (``path``, ``line``, ``side``, ``body``; on several,
        ``start_line`` and ``start_side`` too), at ``commit_id``: posted now, on its own."""
        request = {**comment, "commit_id": commit_id}
        result = await self._api(f"repos/{ref.repo}/pulls/{ref.number}/comments", request)
        return result.get("html_url", "")

    async def post_pr_comment(self, ref: PRRef, body: str) -> str:
        """A comment on the PR itself (its conversation), now."""
        result = await self._api(f"repos/{ref.repo}/issues/{ref.number}/comments", {"body": body})
        return result.get("html_url", "")

    async def edit_pr_comment(self, comment_id: str, body: str) -> str:
        """New words for a comment of yours on the PR itself (its node id)."""
        data = await self._mutation(_EDIT_PR, id=comment_id, body=body)
        return _url(data, "updateIssueComment", "issueComment")

    async def delete_comment(self, comment_id: str, *, on_line: bool) -> None:
        """Delete a comment of yours (its node id): on a line, or on the PR itself."""
        await self._mutation(_DELETE[on_line], id=comment_id)

    async def _mutation(self, query: str, **variables: str) -> dict:
        """A GraphQL mutation through gh (-f: values as they are, never read from files)."""
        args = ["api", "graphql", "-f", f"query={query}"]
        for name, value in variables.items():
            args += ["-f", f"{name}={value}"]
        return json.loads(await self._run(*args) or "{}").get("data") or {}

    async def merge(
        self, ref: PRRef, *, node_id: str, method: str, sha: str, email: str = ""
    ) -> None:
        """Merge the PR (``node_id``: its GraphQL id; ``method``: merge, squash or rebase),
        only if its head is ``sha``, with ``email`` as the merge's (none: GitHub uses your
        account's primary email). GitHub's REST API can't say which email."""
        by = {"email": email} if email else {}
        await self._mutation(_MERGE, id=node_id, method=method.upper(), sha=sha, **by)

    async def approve_run(self, repo: str, run_id: int) -> None:
        """Let a workflow run GitHub holds for approval go ahead (a fork's PR, by a
        first-time contributor)."""
        await self._api(f"repos/{repo}/actions/runs/{run_id}/approve", {})

    async def close(self, ref: PRRef) -> None:
        """Close the PR, unmerged."""
        await self._api(f"repos/{ref.repo}/pulls/{ref.number}", {"state": "closed"}, http="PATCH")

    async def open_pr(
        self, repo: str, *, head: str, base: str, title: str, body: str
    ) -> tuple[int, str]:
        """Open a PR from ``head`` (a branch in the repo) into ``base``, as you: its number
        and URL."""
        request = {"title": title, "head": head, "base": base, "body": body}
        result = await self._api(f"repos/{repo}/pulls", request)
        return int(result["number"]), result.get("html_url", "")

    async def _api(self, path: str, request: dict, *, http: str = "POST") -> dict:
        """A REST call, ``request`` its body."""
        args = ("api", "--method", http, path, "--input", "-")
        return json.loads(await self._run(*args, stdin=json.dumps(request)) or "{}")

    async def _run(self, *args: str, stdin: str | None = None) -> bytes:
        """What gh prints. Raises ActionError if it fails: with what GitHub said, if it
        answered a REST call, else with what gh said."""
        try:
            process = await asyncio.create_subprocess_exec(
                self._gh,
                *args,
                stdin=asyncio.subprocess.PIPE if stdin is not None else None,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        except OSError as e:  # not installed, say: what you approved waits for another go
            raise ActionError(f"Couldn't run the GitHub CLI ({self._gh}): {e}") from e
        stdout, stderr = await process.communicate(stdin.encode() if stdin is not None else None)
        if process.returncode != 0:
            detail = _refusal(stdout) or stderr.decode().strip()
            raise ActionError(detail or f"gh exited with {process.returncode}")
        return stdout


def _refusal(stdout: bytes) -> str:
    """Why GitHub refused a REST call, from its answer: its message and errors; "" if gh
    printed none."""
    try:
        body = json.loads(stdout)
    except json.JSONDecodeError:
        return ""
    if not isinstance(body, dict) or "message" not in body:
        return ""  # GraphQL says why in errors, and gh repeats it
    errors = "; ".join(str(e) for e in body.get("errors", []))
    return f"{body['message']} {errors}".strip()


def _url(data: dict, *path: str) -> str:
    """The ``url`` at the end of ``path`` in a mutation's answer; "" if it isn't there."""
    for key in path:
        data = data.get(key) or {}
    return data.get("url", "")
