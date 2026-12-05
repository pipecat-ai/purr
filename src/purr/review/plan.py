"""How a review agent is told what the lead planned for its PR (see :mod:`purr.lead`)."""

from purr.models import Depth, ReviewPlan

_QUICK = """\
Keep it quick: read the diff and the code it touches, check the points below,
and finish. Don't start subagents or long investigations. If something does
look wrong, dig into that one thing, and say in your summary why it needed it."""

_FULL = """\
Be thorough, and do the review yourself: read the diff, the code it touches and
the repo's rules, and check for bugs, the repo's rules, tests and docs. One agent
reading it all is faster than several. Start subagents (the Agent tool) only if
the code turns out to need more than you can check well alone (a large part you
can't hold with the rest, a doubt you can't settle), one for each such check, and
say in your summary why. Before reporting a finding, check it against the code:
only real problems become findings."""

_DEEP = """\
Be thorough, with several agents. Where checks are independent (bugs, the repo's
rules, tests, docs), run them in parallel with subagents (the Agent tool), and
check what they report before passing it on: only real problems become findings."""

_HOW = {Depth.QUICK: _QUICK, Depth.FULL: _FULL, Depth.DEEP: _DEEP}


def runs_skill(plan: ReviewPlan | None) -> bool:
    """Whether a review runs the repo's review skill's own process, its agents and all: a
    deep one. A full one holds the PR to the skill's bar, one agent doing the review."""
    return plan is not None and plan.depth == Depth.DEEP


def plan_section(plan: ReviewPlan) -> str:
    """The plan as a system prompt section."""
    why = f" ({plan.why})" if plan.why else ""
    parts = [
        f"\n\n## How this review should go\n\nPurr's lead planned a {plan.depth} review{why}.",
        _HOW[plan.depth],
    ]
    if plan.focus:
        parts.append("Look hardest at:\n" + "\n".join(f"- {point}" for point in plan.focus))
    parts.append(
        "Finding nothing is a fine outcome: then call submit_review with no findings, "
        "and say so plainly."
    )
    return "\n\n".join(parts)
