"""The agent's commits in the PR's diff: its lines marked, the PR's it removed put back."""

from purr.diff import gaps, parse
from purr.unpushed import mark_unpushed, only_unpushed

# The base: a b c d e. The PR changes b to B. The agent changes B to B2 (the PR's line),
# removes d (the base's, which the PR kept) and adds f. And y.py is the PR's alone.
AS_ITLL_BE = """\
diff --git a/x.py b/x.py
--- a/x.py
+++ b/x.py
@@ -1,5 +1,5 @@
 a
-b
+B2
 c
-d
 e
+f
diff --git a/y.py b/y.py
--- a/y.py
+++ b/y.py
@@ -1 +1 @@
-old
+new
@@ -40 +40 @@
-old 40
+new 40
"""
AGENTS = """\
diff --git a/x.py b/x.py
--- a/x.py
+++ b/x.py
@@ -2 +2 @@
-B
+B2
@@ -4 +3,0 @@
-d
@@ -5,0 +5 @@
+f
"""
PRS = """\
diff --git a/x.py b/x.py
--- a/x.py
+++ b/x.py
@@ -2 +2 @@
-b
+B
diff --git a/y.py b/y.py
--- a/y.py
+++ b/y.py
@@ -1 +1 @@
-old
+new
@@ -40 +40 @@
-old 40
+new 40
"""


def lines(file) -> list[str]:
    return [("▌" if line.unpushed else " ") + line.text for line in file.lines]


def test_the_agents_lines_marked_and_the_prs_it_replaced_put_back():
    """The lines the commits add, the base's they remove that the PR kept, and the PR's
    own they replaced, put back above what took their place. The PR's own aren't."""
    x, y = mark_unpushed(parse(AS_ITLL_BE), AGENTS, PRS)
    assert lines(x) == [
        " @@ -1,5 +1,5 @@",
        "  a",
        " -b",  # the PR removed it
        "▌-B",  # the PR's line, which the agent replaced
        "▌+B2",
        "  c",
        "▌-d",
        "  e",
        "▌+f",
    ]
    assert (x.unpushed, y.unpushed) == (4, 0)
    # git couldn't tell how the PR changes its base: only the lines added are marked.
    x, _ = mark_unpushed(parse(AS_ITLL_BE), AGENTS, "")
    assert [line.text for line in x.lines if line.unpushed] == ["+B2", "+f"]


def test_a_change_of_the_prs_taken_back_gets_a_hunk_of_its_own():
    """The agent put lines 20 and 21 back as in the base: the diff has no hunk there, so
    they get one, the PR's line they replace first, numbered for what's around it."""
    as_itll_be = "diff --git a/z.py b/z.py\n--- a/z.py\n+++ b/z.py\n@@ -1 +1,2 @@\n a\n+A\n"
    agents = "diff --git a/z.py b/z.py\n@@ -21 +21,2 @@\n-PR's\n+base 20\n+base 21\n"
    prs = (
        "diff --git a/z.py b/z.py\n@@ -1,0 +2 @@\n+A\n@@ -20,2 +21 @@\n-base 20\n-base 21\n+PR's\n"
    )
    (z,) = mark_unpushed(parse(as_itll_be), agents, prs)
    assert lines(z) == [
        " @@ -1 +1,2 @@",
        "  a",
        " +A",
        " @@ -20,2 +21,2 @@",
        "▌-PR's",
        "▌ base 20",
        "▌ base 21",
    ]
    assert [(line.old, line.new) for line in z.lines[-2:]] == [(20, 21), (21, 22)]
    # What the diff leaves out: between the hunks, and after the agent's.
    assert [(gap.first, gap.last) for gap in gaps(z)] == [(3, 20), (23, None)]


def test_a_file_the_diff_doesnt_have():
    """The agent deleted a file the PR added: the PR's lines, put back as removed."""
    agents = "diff --git a/new.py b/new.py\ndeleted file mode 100644\n@@ -1,2 +0,0 @@\n-x\n-y\n"
    prs = "diff --git a/new.py b/new.py\nnew file mode 100644\n@@ -0,0 +1,2 @@\n+x\n+y\n"
    (new,) = mark_unpushed((), agents, prs)
    assert (new.path, new.note) == ("new.py", "deleted")
    assert lines(new) == [" @@ -1,0 +1,0 @@", "▌-x", "▌-y"]
    assert not gaps(new)


def test_only_what_isnt_pushed_yet():
    """The files the agent changed, with only the hunks it changed."""
    files = mark_unpushed(parse(AS_ITLL_BE), AGENTS, PRS)
    assert [file.path for file in only_unpushed(files)] == ["x.py"]
    # In y.py, the agent changed the line 40, not 1: only its hunk.
    moved = "diff --git a/y.py b/y.py\n@@ -40 +40 @@\n-new 40\n+newer 40\n"
    y = parse(AS_ITLL_BE.replace("+new 40", "+newer 40"))[1]
    (only,) = only_unpushed(mark_unpushed((y,), moved, PRS))
    assert lines(only) == [" @@ -40 +40 @@", " -old 40", "▌-new 40", "▌+newer 40"]
