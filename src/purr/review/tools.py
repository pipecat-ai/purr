"""The tools a review agent reports through (instead of touching GitHub)."""

import hashlib
import json

PURR_SERVER = "purr"
PURR_TOOL_PREFIX = f"mcp__{PURR_SERVER}__"

SUBMIT_REVIEW = "submit_review"
PROPOSE_ACTION = "propose_action"
PROPOSE_AGAIN = "propose_again"
GET_REVIEW_THREADS = "get_review_threads"
# All of them, as Claude Code names them. They only tell Purr things (nothing reaches
# GitHub until you approve it), so they're allowed outright: in auto mode, Claude Code's
# classifier took a proposal to post a review for posting it, and denied it.
PURR_TOOLS = [
    PURR_TOOL_PREFIX + name
    for name in (SUBMIT_REVIEW, PROPOSE_ACTION, PROPOSE_AGAIN, GET_REVIEW_THREADS)
]

SUBMIT_REVIEW_SCHEMA = {
    "type": "object",
    "properties": {
        "summary": {
            "type": "string",
            "description": "Two or three sentences: what the PR does and your overall verdict.",
        },
        "findings": {
            "type": "array",
            "description": "Concrete problems or improvements, most important first.",
            "items": {
                "type": "object",
                "properties": {
                    "severity": {"type": "string", "enum": ["issue", "suggestion", "nit"]},
                    "text": {"type": "string", "description": "What's wrong and why it matters."},
                    "file": {"type": "string", "description": "Path relative to the repo root."},
                    "line": {"type": "integer", "description": "Line in the PR's version."},
                },
                "required": ["severity", "text"],
            },
        },
    },
    "required": ["summary", "findings"],
}

PROPOSE_ACTION_SCHEMA = {
    "type": "object",
    "properties": {
        "kind": {
            "type": "string",
            "enum": ["request_changes", "approve", "comment", "close", "push", "new_pr"],
            "description": (
                "What to propose, for the user to approve or dismiss in Purr (nothing is "
                "posted until they do): the GitHub review to submit. Or `close`: close "
                "the PR without merging it, after posting `body` (and any comments or "
                "replies) as a comment saying why. Or `push`, once you've committed a "
                "change the user asked for: the commits you made here go to the PR's "
                "branch, or replace its commits if you rebased it (Purr describes it; "
                "the other fields don't apply). Or `new_pr`, once you've committed a "
                "change the user asked for as a new PR: `commit` goes to a new `branch` "
                "in the repo, and a PR from it into `base` opens as the user, with "
                "`title`, and `body` as its description."
            ),
        },
        "description": {
            "type": "string",
            "description": "One line for the user, e.g. 'Post 3 comments and request changes'.",
        },
        "body": {
            "type": "string",
            "description": (
                "The review's overall comment, if any; for `new_pr`, the PR's description."
            ),
        },
        "commit": {"type": "string", "description": "For `new_pr`: the commit (its sha)."},
        "branch": {
            "type": "string",
            "description": "For `new_pr`: the new branch's name, which mustn't exist yet.",
        },
        "base": {
            "type": "string",
            "description": "For `new_pr`: the branch it merges into (default: this PR's).",
        },
        "title": {"type": "string", "description": "For `new_pr`: the PR's title."},
        "comments": {
            "type": "array",
            "description": "Inline comments to post with the review.",
            "items": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "line": {"type": "integer"},
                    "body": {"type": "string"},
                },
                "required": ["path", "line", "body"],
            },
        },
        "replies": {
            "type": "array",
            "description": (
                "Replies to existing review threads (ids from get_review_threads), "
                "instead of new comments that would repeat them."
            ),
            "items": {
                "type": "object",
                "properties": {"thread_id": {"type": "string"}, "body": {"type": "string"}},
                "required": ["thread_id", "body"],
            },
        },
    },
    "required": ["kind", "description"],
}

# Each tool's description and input schema, as the agent sees them.
TOOL_DEFINITIONS: dict[str, tuple[str, dict]] = {
    SUBMIT_REVIEW: (
        "Submit your review: a short summary and your findings.",
        SUBMIT_REVIEW_SCHEMA,
    ),
    PROPOSE_ACTION: (
        "Propose a GitHub review, closing the PR, pushing your commits, or opening a new PR "
        "with them, for the user to approve; Purr does it if they do.",
        PROPOSE_ACTION_SCHEMA,
    ),
    PROPOSE_AGAIN: (
        "Propose again, as it was, what the user set aside by writing instead of approving "
        "it (a <purr-note> says when): Purr has it, so it takes nothing. If anything in it "
        "should change, call propose_action with the new one instead.",
        {"type": "object", "properties": {}},
    ),
    GET_REVIEW_THREADS: (
        "What's been said on the PR: `comments` on it and reviews' text (with their "
        "state), and its review `threads` (id, file and line, resolved or not, and their "
        "comments). by_user (or yours) marks the user's own.",
        {"type": "object", "properties": {}},
    ),
}
# Which version of them this is. Claude Code keeps showing a session the definitions it
# began with, even resumed with new ones, so an agent that knows an older version is told
# what they are now (see purr.review.agent.tools_note).
_DEFINED = json.dumps(TOOL_DEFINITIONS, sort_keys=True).encode()
TOOLS_VERSION = hashlib.sha256(_DEFINED).hexdigest()[:12]
