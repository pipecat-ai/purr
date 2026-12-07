"""Where each PR goes in Purr's list: its group (needs you, to merge, up next…).

Not only the list's: the repo chat tells its agent each PR's group, by the same names.
"""

from purr.models import PR, ActionKind, GHState, PRState, Verdict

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


def listed_group(pr: PR, up_next: set[str]) -> str:
    """Its group in the list: up next, if it's in the pool and the lead picked it (its ref
    is in ``up_next``)."""
    listed = group(pr)
    return UP_NEXT if listed == PRState.NOT_REVIEWED and str(pr.ref) in up_next else listed


def label(key: str) -> str:
    """A group's name, as its heading in the list says it (``NEEDS YOU``)."""
    return next((name for k, _, name, _ in GROUPS if k == key), str(key).upper())
