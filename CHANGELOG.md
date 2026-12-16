# Changelog

All notable changes to **Purr** will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

<!-- towncrier release notes start -->

## [0.15.0] - 2026-12-16

### Added

- `ctrl+x o` switches between the list and the PR, as in Emacs, from a prompt
  too. With
    text selected in a box, `ctrl+x` still cuts it. Before, `ctrl+x` with
  nothing selected
    crashed Purr.
  (PR [#153](https://github.com/pipecat-ai/purr/pull/153))

### Changed

- A PR with news has a yellow ● before its title, besides the bold, so it
  stands out in
    the list.
  (PR [#154](https://github.com/pipecat-ai/purr/pull/154))

- The diff (`d`) opens with every file open, whatever its size. `space` still
  shuts one,
    `e` all of them.
  (PR [#155](https://github.com/pipecat-ai/purr/pull/155))

- A PR with news has its title in bold yellow too, not only bold with a ●.
  (PR [#156](https://github.com/pipecat-ai/purr/pull/156))

- A PR with news stays new while the cursor only passes by it. It stops being
  new after 2
    seconds on it, or once you do anything with it.
  (PR [#157](https://github.com/pipecat-ai/purr/pull/157))

## [0.14.0] - 2026-12-13

### Changed

- In a PR's conversation, the agent's reply shows as it's written, a few words
  at a
    time, as in Claude Code, and so does its reasoning's line. Before, nothing
  showed until
    the whole reply was written.
  (PR [#146](https://github.com/pipecat-ai/purr/pull/146))

- When you write instead of approving and the agent still stands by what it
  proposed,
    it puts it back in one step, rather than writing the whole review out
  again. Replies
    come sooner and cost less.
  (PR [#147](https://github.com/pipecat-ai/purr/pull/147))

- Reviews no longer load your claude.ai connectors (mail, calendar, docs and so
  on).
    They're no use in a review, and they made every request bigger.
  (PR [#149](https://github.com/pipecat-ai/purr/pull/149))

### Fixed

- What a run in a PR's conversation cost is what that run cost, not what its
  whole
    session had cost so far, in the transcript and in `/cost`. Runs from before
  are fixed
    too, so `/cost` totals drop.
  (PR [#145](https://github.com/pipecat-ai/purr/pull/145))

## [0.13.0] - 2026-12-13

### Added

- Emacs's killing and yanking in the one-line boxes (the searches, the repo to
    watch): `alt+d` deletes the next word, and `ctrl+y` puts back what
  `ctrl+k`,
    `ctrl+u`, `ctrl+w`, `alt+backspace` or `alt+d` took.
  - What one box kills, another yanks: cut a word in the prompt with `ctrl+w`,
  and
    `ctrl+y` puts it in the search, as in Emacs.
  - `alt+y`, right after `ctrl+y`, swaps what it pasted for what was cut
  before,
    and further back each time, as in Emacs. Cuts in a row (`ctrl+k ctrl+k`)
  paste
    as one.
  (PR [#134](https://github.com/pipecat-ai/purr/pull/134))

- The diff reads as GitHub's: its files are in a tree on the left, by folder
  (click
    one to go to its start).
  (PR [#135](https://github.com/pipecat-ai/purr/pull/135))

- Folders in the diff's file tree fold and unfold with a click.
  (PR [#136](https://github.com/pipecat-ai/purr/pull/136))

### Changed

- The diff opens next to the PR's conversation, so you read the code and talk
  about
    it side by side. It takes the width its code needs (at most 120 columns)
  and its
    file tree, and the conversation gets the rest. `z` no longer zooms the
  diff.
  - In the diff, `tab` goes to the conversation and back, as between the list
  and the
    PR's pane. `space` opens and closes files, comments and the lines around a
  change.
  (PR [#137](https://github.com/pipecat-ai/purr/pull/137))

- In the diff, the cursor and a selection have a fainter background, so the
  code
    stays easy to read, and a bar in the margin marks their rows.
  (PR [#138](https://github.com/pipecat-ai/purr/pull/138))

- In the diff, the lines left out around a change show 20 at a time, as on
  GitHub: `▼`
    shows more down from the hunk above, `▲` more up from the hunk below. `e`
  still shows
    the files whole.
  (PR [#139](https://github.com/pipecat-ai/purr/pull/139))

- In the diff, the arrows that show more lines around a change stand out: bold,
  over
    the line numbers on a shade of their own, as on GitHub. `▲▼` shows all of
  them.
  (PR [#140](https://github.com/pipecat-ai/purr/pull/140))

### Fixed

- `alt+backspace` in the one-line boxes deletes the word before the cursor, not
    the one after.
  (PR [#134](https://github.com/pipecat-ai/purr/pull/134))

- The mouse no longer turns into a spinner over the diff.
  (PR [#141](https://github.com/pipecat-ai/purr/pull/141))

## [0.12.0] - 2026-12-07

### Added

- A chat about each repo's PRs, under the PR list (`g`). Ask which PRs change a
    part of the code or wait on you: the list shows the ones it finds. Ask it
  to
    review them, and it marks them for `r`. It only reads.
  (PR [#127](https://github.com/pipecat-ai/purr/pull/127))

### Fixed

- A click on a PR in the list now only selects it. It no longer moves you to
  the
    PR's prompt: press enter for that.
  (PR [#126](https://github.com/pipecat-ai/purr/pull/126))

## [0.11.0] - 2026-12-04

### Changed

- Full reviews are faster: one agent does the review instead of several. It
  holds the PR to the repo's review skill, such as Pipecat's `code-review`, but
  no longer runs the skill's agents. The agent starts more only for checks it
  finds it needs, and says why. A new deep review runs several agents in
  parallel, as full reviews did before. The lead picks it only for big or risky
  PRs, and `/review deep` asks for one.
  (PR [#124](https://github.com/pipecat-ai/purr/pull/124))

## [0.10.0] - 2026-12-04

### Added

- When the agent asks you a question, the decision box shows it with its
  options numbered. Press an option's number to choose it, and again to answer.
  If the question takes several options, press each number to tick it, then `a
  a`. You can also write your own answer in the prompt. If the agent asks
  several questions, the box shows them one at a time. `x x` skips them. The
  transcript shows each question and what you answered. Before, the box only
  offered to allow it, and the agent never got an answer.
  (PR [#122](https://github.com/pipecat-ai/purr/pull/122))

### Removed

- `1`–`9` no longer open a repo by its number, and the repo list no longer
  numbers its repos. The keys answer the agent's questions now. `ctrl+p` or the
  repo list finds a repo, and `0` still goes home.
  (PR [#122](https://github.com/pipecat-ai/purr/pull/122))

## [0.9.0] - 2026-12-03

### Added

- Asking the agent about a PR that wasn't reviewed starts its review, as `r`
  does. The agent answers your question as soon as it reads it, then carries on
  with the review.
    - `/close` closes a PR without merging it, reviewed or not. Anything you
      write after it goes on the PR as a comment saying why (`/close main has
      the fix`). Use it on a PR whose diff shows it isn't worth a review.
    - Every decision is also a command you can type in the PR's prompt:
      `/approve`, `/request-changes`, `/comment`, `/push`, `/open-pr`, `/merge`,
      `/rebase`, `/run-ci`, `/dismiss`, `/allow`, `/deny`. `/approve` takes a
      comment (`/approve thanks!`). `/approve` and `/close` work whatever the
      decision box shows, and set aside what the agent proposed.
  (PR [#120](https://github.com/pipecat-ai/purr/pull/120))

### Changed

- `a` and `x` take two presses. The first says in the decision box what the
  second does, and any other key cancels it, so a stray `a` or `x` does
  nothing.
  (PR [#120](https://github.com/pipecat-ai/purr/pull/120))

## [0.8.3] - 2026-12-03

### Fixed

- A PR Purr had reviewed for you stayed in Needs you after you unassigned
  yourself or your review request was removed. Now, if you haven't commented or
  reviewed on GitHub, it goes to Others reviewing (or back to the pool, if
  nobody has it), and what the agent proposed is dismissed. The review stays.
  (PR [#116](https://github.com/pipecat-ai/purr/pull/116))

- Quitting Purr with a PR's diff open, right as the agent finished a turn on
  it, could end with an error.
  (PR [#117](https://github.com/pipecat-ai/purr/pull/117))

## [0.8.2] - 2026-12-02

### Fixed

- After Purr pushed the agent's fix for what its review found, the PR wasn't
  offered for approval: the review's findings were still those from before the
  push. Now the agent says which of them the push resolves and updates its
  review, and proposes approving once none are left.
  (PR [#113](https://github.com/pipecat-ai/purr/pull/113))

## [0.8.1] - 2026-12-02

### Fixed

- After the agent rebased a PR that was far behind its base, `d` showed the
  base's latest changes (hundreds of files) as the agent's, and Purr froze for
  a while laying them out. Now only the PR's own files are compared.
  (PR [#109](https://github.com/pipecat-ai/purr/pull/109))

- `d` opens the diff at once, with a moving line while it's on its way, instead
  of leaving the list on the screen, looking frozen, until it's in.
  (PR [#110](https://github.com/pipecat-ai/purr/pull/110))

- After the agent rebased a PR, `d` marked the base's newer changes to the PR's
  files as the agent's. Now the PR is replayed on the new base and only what
  the agent changed there is marked; where the PR conflicts with the base, the
  PR's lines count.
  (PR [#111](https://github.com/pipecat-ai/purr/pull/111))

## [0.8.0] - 2026-12-02

### Added

- In the diff, `e` now has three steps: it opens every file, then shows them
  whole (the lines around the changes too), then closes them. The key bar says
  which comes next.
  (PR [#106](https://github.com/pipecat-ai/purr/pull/106))

### Changed

- In the diff, where each hunk starts, and the lines you can show with `tab`,
  now have a band across the row, so you see them at a glance, the cursor there
  or not.
  (PR [#107](https://github.com/pipecat-ai/purr/pull/107))

### Fixed

- Quitting the pager (`D`), the shell (`!`) or Claude Code (`c`) could leave
  Purr frozen instead of coming back, when a review was running. Purr now stops
  drawing while another program has the terminal.
  (PR [#105](https://github.com/pipecat-ai/purr/pull/105))

## [0.7.3] - 2026-12-02

### Fixed

- Watched repos could stay empty, and the list stop updating, when GitHub was
  slow: Purr sent all its searches in one request, and past 10 seconds GitHub
  gave up on it (a 502), every poll. Now each search is a request of its own,
  run at the same time, and one failing doesn't stop the others.
  (PR [#103](https://github.com/pipecat-ai/purr/pull/103))

## [0.7.2] - 2026-12-02

### Fixed

- After you posted a comment the agent proposed (that main already has the fix,
  say), `a` offered to approve the PR, against what its review found. Now, when
  the review found issues, `a` doesn't approve; the box says to ask the agent
  to request changes or close it.
  (PR [#101](https://github.com/pipecat-ai/purr/pull/101))

## [0.7.1] - 2026-12-01

### Fixed

- Your own PR, merged or closed on GitHub, could stay listed (in Waiting, say)
  for up to 15 minutes. Now it moves on the next poll, within a minute.
  (PR [#98](https://github.com/pipecat-ai/purr/pull/98))

## [0.7.0] - 2026-12-01

### Added

- A review can propose closing a PR that isn't needed (main already has the
  fix, or another PR does the same), with a comment saying why. `a` posts the
  comment and closes the PR. To close one yourself, ask the agent to.
  (PR [#81](https://github.com/pipecat-ai/purr/pull/81))

- Ask the agent to open a new PR with its changes (when a PR's author is gone,
  say). It commits them on a new branch and proposes the PR. `a` pushes the
  branch, opens the PR as you and assigns it to you, and the agent then offers
  to close the old PR.
  (PR [#83](https://github.com/pipecat-ai/purr/pull/83))

- Purr shows its name in big letters while it starts.
  (PR [#87](https://github.com/pipecat-ai/purr/pull/87))

- Purr's version shows on the splash and at the right of the top bar.
  (PR [#88](https://github.com/pipecat-ai/purr/pull/88))

### Changed

- Your own PRs show up when they're assigned to you. GitHub doesn't let you
  approve your own PR, so Purr goes by its reviewers: it waits in *Waiting*
  (noted `on review`) until a reviewer approves it, then it's in *To merge*. If
  a reviewer requests changes, it needs you. *Waiting on author* is now
  *Waiting*, noted `on author` for PRs you requested changes on.
  (PR [#82](https://github.com/pipecat-ai/purr/pull/82))

### Fixed

- After an upgrade that changes Purr's tools (like the new PR and close
  proposals), an agent in a conversation from before didn't know about them:
  Claude Code keeps showing a session the tools it began with. Now the agent is
  told what they are on its next turn.
  (PR [#84](https://github.com/pipecat-ai/purr/pull/84))

- Right after a push from Purr, the PR's diff could show it as it was before
  the push, and keep showing that. GitHub takes a moment to update a PR's diff
  after a push; now the diff comes from Purr's own copy, which has what was
  pushed.
  (PR [#86](https://github.com/pipecat-ai/purr/pull/86))

- Started inside a checkout of a watched repo, Purr opens that repo straight
  away, instead of showing the repo list first and then jumping to it. A repo
  with no PRs says so in its PR list (`No open PRs in …`, or `Looking for PRs in
  …` before its first sync), instead of an empty list that looked broken.
  (PR [#87](https://github.com/pipecat-ai/purr/pull/87))

- Right after Purr started, the PR list could take 15 seconds or more to catch
  up with GitHub (a PR merged while Purr was closed was still listed). The
  first sync now only asks GitHub what changed since the last one, and the list
  updates as soon as that's in. The full sync follows right after it.
  (PR [#95](https://github.com/pipecat-ai/purr/pull/95))

## [0.6.0] - 2026-12-01

### Added

- In the diff, the hunk you're in is shaded, from its `@@` line to its last, so
  you see where it ends as you go through it a line at a time (`↑`/`↓`,
  `ctrl+p`/`ctrl+n`). `n`/`p` still go from one hunk to the next.
  (PR [#78](https://github.com/pipecat-ai/purr/pull/78))

### Changed

- In the prompt and the comment editor, `shift+enter` starts a new line, as in
  Claude Code, in terminals that tell it from `enter`. `ctrl+j` still starts
  one in any terminal, tmux included.
  (PR [#75](https://github.com/pipecat-ai/purr/pull/75))

- Purr no longer fetches each repo's base branches every 10 minutes. Each
  review fetches its PR's base when it starts, and the default branch with it,
  so the repo's skills and `CLAUDE.md` or `AGENTS.md` it follows are the
  latest. The PR list's sync fetches bases when a PR moved, closed or is new,
  or was moved onto a branch Purr doesn't have yet.
  (PR [#79](https://github.com/pipecat-ai/purr/pull/79))

### Fixed

- Each step in the PR's pane is marked with `●`, as in Claude Code on Linux.
  The `⏺` before it showed as an emoji button in terminals whose font doesn't
  have it, such as Ghostty.
  (PR [#76](https://github.com/pipecat-ai/purr/pull/76))

- A stopped agent, a proposal set aside and CI that needs approval are marked
  with `■` and `‖`, and the working spinner uses `*`. The `◼`, `⏸` and `✳`
  before them showed as emoji in terminals whose font doesn't have them, such
  as Ghostty.
  (PR [#77](https://github.com/pipecat-ai/purr/pull/77))

## [0.5.0] - 2026-12-01

### Added

- The diff (`d`) marks what the agent changed and you haven't pushed: its lines
  are on blue, with a bar beside them, and each file says how many. The PR's own
  lines stay green and red. `u` shows only the agent's changes, and `u` again
  all of the diff.
  (PR [#64](https://github.com/pipecat-ai/purr/pull/64))

- In the diff, a line of the PR's that the agent changed shows above the agent's
  version, as a removed line, so the change reads like a suggestion on
  GitHub. Before this, the PR's line didn't show at all. If the agent undoes one
  of the PR's changes, that shows too.
  (PR [#65](https://github.com/pipecat-ai/purr/pull/65))

- The agent now sees the whole conversation on a PR: comments on it and the text
  of reviews, not only the review threads. When anyone says something new on
  GitHub, Purr passes it on to the agent: with the next thing you write, with a
  re-review, or while it works, at its next step. The PR's pane says when it
  does.
  (PR [#66](https://github.com/pipecat-ai/purr/pull/66))

- Each review and re-review starts from the PR's base as it is now, fetched
  first, so a merge from a minute ago counts. The agent is told what landed
  since the PR branched (and what of it changes the PR's files), whether the PR
  still merges, and which other open PRs change the same files. It's asked to
  say first if the work is done already or being done in another PR. The PR's
  pane shows the same in a line.
  (PR [#68](https://github.com/pipecat-ai/purr/pull/68))

- When a PR you're merging has conflicts with its base, the merge box offers
  `a` to have the agent rebase it, instead of `m` to check again. The agent
  asks in the PR's conversation if a conflict isn't clear, and proposes the
  push for you to approve. Then you approve the rebased PR and merge it.
  (PR [#72](https://github.com/pipecat-ai/purr/pull/72))

- You can approve and merge a PR without a review, so no tokens go on reviewing
  a simple change you read yourself. On a PR that wasn't reviewed, `a` approves
  it as it is, and it goes to *To merge*. In the merge box, `a` approves a PR
  you haven't approved yet, then `m` merges it.
  (PR [#73](https://github.com/pipecat-ai/purr/pull/73))

### Changed

- When you ask the agent to change a PR, it commits the change on your machine
  and proposes a push right away, without waiting for you to ask for
  one. Nothing goes to GitHub until you press `a`. `x` now drops the agent's
  commits instead of only dismissing the push. Purr keeps them under
  `refs/purr/dropped/` in its clone, and tells the agent the next time you write
  to it.
  (PR [#64](https://github.com/pipecat-ai/purr/pull/64))

- `c` comments on the PR's own lines even when the agent has commits you haven't
  pushed.  The comment goes where GitHub has the line now. Only the agent's
  lines, which GitHub doesn't have yet, can't take a comment.
  (PR [#65](https://github.com/pipecat-ai/purr/pull/65))

- Merges from Purr use your git email for the repo: its own `user.email`, or
  else your global one. Before, GitHub used your account's primary email, which
  may not be the one you work with. The merge box shows the email before you
  merge (`Merge #12 into main as you@work.com?`).
  (PR [#67](https://github.com/pipecat-ai/purr/pull/67))

- `esc` on the diff closes it, back to the PR list and the PR's pane, as `d`
  does. Before, it first put the PR's pane next to the diff (`z` still
  does). The focus goes back to where you pressed `d`: the list, or the PR's
  pane.
  (PR [#69](https://github.com/pipecat-ai/purr/pull/69))

### Fixed

- The agent's proposal to post a review could be blocked by Claude Code's auto
  mode ("Permission for this action was denied by the Claude Code auto mode
  classifier"), leaving nothing to approve. Purr's own tools are now always
  allowed. They only record what the agent proposes, and nothing is posted until
  you approve it.
  (PR [#63](https://github.com/pipecat-ai/purr/pull/63))

- When you ask the agent something while it proposes a review, it answers you
  first. If it still proposes the same, it says so in a line, and the PR's pane
  shows that proposal as a line, not in full again.
  (PR [#71](https://github.com/pipecat-ai/purr/pull/71))

## [0.4.0] - 2026-11-26

### Added

- `a` and `m` show what they started as soon as you press them. The line above
  the prompt says `Pushing…`, `Posting…`, `Approving…`, `Looking at its checks
  and reviews…` or `Merging…`, with a spinner, in place of the decision box,
  and the PR's mark in the list spins. A push or a merge takes a few seconds,
  and before this nothing on screen changed until it was done. Pressing a key
  again meanwhile does nothing.
  (PR [#21](https://github.com/pipecat-ai/purr/pull/21))

- The agent can rebase a PR (or squash or reword its commits), and `a`
  force-pushes it: `Force-push 3 commits, up to e0b9581, to eric7h:fix/units,
  replacing its 2 commits?`. As with any push, only if nobody pushed to the
  branch since. The worktree keeps the rebase until the PR gets new commits on
  GitHub, and a rebase stopped on a conflict stays for the agent to finish.
  (PR [#28](https://github.com/pipecat-ai/purr/pull/28))

- The diff (`d`) shows what the agent committed before you push it, and says
  how many commits aren't pushed yet. It updates when the agent's turn ends,
  and after a push. Comments on lines move with them. Until you push, `c` can't
  comment on lines, since GitHub doesn't have them yet.
  (PR [#32](https://github.com/pipecat-ai/purr/pull/32))

- While CI runs, the merge box (`m`) lists every check, like GitHub's page: a
  spinner on each one still running, how long each has taken, and it updates
  every 5 seconds.
  (PR [#34](https://github.com/pipecat-ai/purr/pull/34))

- PRs you approved that are still open have their own group, *To merge*, under
  *Needs you*, so they no longer get lost in *Done*. The home screen counts
  them per repo.
  (PR [#36](https://github.com/pipecat-ai/purr/pull/36))

- When GitHub holds a PR's workflows for approval (a fork's PR, by a first-time
  contributor), Purr says CI hasn't run instead of "checks pass": the header
  says `⏸ CI needs approval`, and the merge box (`m`) lists the waiting
  workflows and offers `a` to approve and run them, then follows them as they
  run.
  (PR [#44](https://github.com/pipecat-ai/purr/pull/44))

- Once you merge a PR, or request changes on it, the cursor goes on to the next
  PR to merge, or else the next that needs you, and the note says which. If you
  moved to another PR while it merged, it stays where you put it.
  (PR [#60](https://github.com/pipecat-ai/purr/pull/60))

### Changed

- The footer no longer shows `a`, `A`, `x` and `m`. The decision box already
  says them, with what each does (`[a] request changes   [x] dismiss`, `[a]
  allow once   [A] always…`, `[m] merge`), and `A Always allow` showed even
  when nothing was asked. They work as before, and `?` lists them, saying what
  `a` does now.
  (PR [#23](https://github.com/pipecat-ai/purr/pull/23))

- `esc` in the prompt always goes back to the PR's pane, even while the agent
  works; it no longer stops the agent there. To stop it, press `esc` in the
  pane (from the prompt, `esc` twice). Leaving the prompt could cut short what
  the agent was doing, a rebase halfway through, say.
  (PR [#25](https://github.com/pipecat-ai/purr/pull/25))

- The box above the prompt shows only when something needs you. It hides while
  you type, and while the agent works on the PR, and comes back once it's done.
  The agent's request to run something stays up while you type, since what you
  type is the answer.
  (PR [#30](https://github.com/pipecat-ai/purr/pull/30))

- The mouse wheel scrolls a line at a time, so scrolling is smoother.
  (PR [#33](https://github.com/pipecat-ai/purr/pull/33))

- *Review requested* now comes before *Up next* in the PR list: someone asking
  you, usually a teammate, comes before Purr's picks.
  (PR [#37](https://github.com/pipecat-ai/purr/pull/37))

- When GitHub hasn't yet worked out whether a PR can be merged, the merge box
  (`m`) shows a spinner and the checks, and asks GitHub again every 2 seconds
  until it knows, instead of a warning that never goes away.
  (PR [#43](https://github.com/pipecat-ai/purr/pull/43))

- Scrolling with keys is smooth: page up/down, and going to the top or the end,
  glide there in 0.15 s, in the diff and the PR's conversation, instead of
  jumping (in the diff) or taking up to a second (in the conversation). Moving
  a line is still instant.
  (PR [#45](https://github.com/pipecat-ai/purr/pull/45))

- Purr is quicker:
    - Saving to its database no longer waits for the disk after every write,
      about 0.2 ms each instead of 7.
    - A big diff lays out about 6 times faster when you open or close a file, a
      comment or hidden lines.
    - A poll no longer rewrites PRs you gave a verdict on.
    - The PR's header skips reads it doesn't show.
    - Marking a PR redraws only its row.
    - The `/` suggestions no longer reload the PR shown.
  (PR [#46](https://github.com/pipecat-ai/purr/pull/46))

- Starting a review (`r`, `/review`) no longer zooms in on the PR's pane: the
  list stays, to start the next one right away. `z` still zooms.
  (PR [#49](https://github.com/pipecat-ai/purr/pull/49))

- Open PRs you requested changes on are in a new *Waiting on author* group, not
  in Done: the PR isn't done, its author has to answer. A reply to you, or new
  commits, bring it back to Needs you.
    - Done now shows the PRs you reviewed once they're merged or closed, the
      latest first. Before, a merged PR left the list. Merged or closed, a PR
      has nothing left to decide or review.
  (PR [#50](https://github.com/pipecat-ai/purr/pull/50))

- The merge box (`m`) keeps following CI and GitHub when you move to another
  PR, another repo or home. Its PR's mark in the list spins until it's done,
  and when you come back the box is there, up to date.
  (PR [#51](https://github.com/pipecat-ai/purr/pull/51))

- The PR list is quicker: opening a big repo, each poll's update and closing
  the diff no longer stop Purr for half a second (pipecat: 580 ms to 110 ms to
  open, 270 ms to 50 ms for a poll), and moving the cursor costs less than half
  what it did. Rows look the same.
  (PR [#52](https://github.com/pipecat-ai/purr/pull/52))

- A poll that changes little on the PR list redraws only the rows that look
  different, instead of the whole list.
  (PR [#53](https://github.com/pipecat-ai/purr/pull/53))

- Holding an arrow key down in the PR list is lighter: the PR's pane catches up
  every 100 ms and where you stop, instead of on every row. One key shows the
  PR at once, as before. The key bar is drawn again only when its keys change,
  which also makes closing the diff quicker (150 ms to 45 ms on pipecat).
  (PR [#54](https://github.com/pipecat-ai/purr/pull/54))

- Fewer hiccups: Python's garbage collector no longer goes through everything
  Purr loaded at startup on each full pass, which froze Purr for about 100 ms
  now and then (moving the cursor, paging the diff); now about 15 ms.
  (PR [#56](https://github.com/pipecat-ai/purr/pull/56))

### Removed

- Purr no longer lists the PRs you opened, or drafts answers to comments on
  them (the `auto_answer` setting is gone, and ignored if your `settings.toml`
  still has it). Work on your own PRs in Claude Code. The *Your PRs* group and
  the home screen's `YOURS` column are gone too, and so are repos that were
  only listed for a PR of yours.
  (PR [#42](https://github.com/pipecat-ai/purr/pull/42))

### Fixed

- Right after Purr pushes the agent's commits, a poll no longer takes the head
  from before the push for new commits. GitHub's search can lag behind a push,
  so when it says a reviewed PR's head moved, Purr now reads the head from the
  PR itself. Before, the PR was re-reviewed at the old head, and the agent
  proposed again what the push had just fixed (a comment asking for the change,
  say).
  (PR [#19](https://github.com/pipecat-ai/purr/pull/19))

- `r` moves a PR straight to *Reviewing* while the lead plans its review. It
  used to land in *Not reviewed* first (assigning you made it yours, with no
  review yet), and the cursor followed it there and back. You're now assigned
  once the review starts.
  (PR [#20](https://github.com/pipecat-ai/purr/pull/20))

- A PR whose worktree was left halfway through a rebase (the agent stopped
  while it was stopped on a conflict) failed every turn after, with `could not
  write index`. Purr now aborts a rebase, merge, cherry-pick or revert left
  halfway when it has to move the worktree, which puts it back where it began.
  A merge on top of the PR's head is still left for the agent to finish. Git
  errors also say which command failed (`git stash push failed: …`), not the
  worktree's path.
  (PR [#26](https://github.com/pipecat-ai/purr/pull/26))

- A push proposal with a merge of main in it counted and listed main's commits
  too (`Push 40 commits…`). It now lists only the commits made on the PR's
  branch, the merge being one of them.
  (PR [#27](https://github.com/pipecat-ai/purr/pull/27))

- The merge box (after `m`) no longer stays above what's next. It goes when you
  write to the agent, when the agent proposes something, or when the PR has new
  commits.
  (PR [#31](https://github.com/pipecat-ai/purr/pull/31))

- The PR header no longer cuts `✓ checks pass · approved` in two when the line
  is too long: it moves to the next line whole.
  (PR [#39](https://github.com/pipecat-ai/purr/pull/39))

- Purr notices again when PRs are merged or closed. The search for your own PRs
  counted PRs with the same number in different repos (a #1 in each of several)
  as one, looked incomplete on every poll, and was skipped, which stopped Purr
  from checking which PRs were gone.
  (PR [#40](https://github.com/pipecat-ai/purr/pull/40))

- A PR you just merged no longer comes back as open when GitHub's search hasn't
  caught up yet. Purr asks GitHub for the PR's state first, and only a reopened
  PR is open again.
  (PR [#41](https://github.com/pipecat-ai/purr/pull/41))

- Bugs found in a review of the code:
    - A PR assigned to you that you had commented on wasn't followed for
      replies.
    - An approved action got stuck if `gh` couldn't be run.
    - Stopping the agent just as it started left the PR under way until a
      restart.
    - Moving to another PR while the agent or GitHub answered could put your
      message on the wrong PR, or bring back the merge box.
    - Leaving the repo didn't drop the merge box.
    - Files with names that aren't plain ASCII had the wrong path in the diff.
    - Selecting lines downwards didn't highlight the first one.
    - Review threads could land in another PR's diff.
    - Marked PRs were reviewed in no particular order.
    - The overview said "most in  (2)" for files at the repo's top, and "opened
      now ago".
  (PR [#47](https://github.com/pipecat-ai/purr/pull/47))

- The PR's pane fills its width again after the diff had the whole screen: what
  was written to it meanwhile (its details, the agent's progress) was wrapped
  at 20 columns.
  (PR [#48](https://github.com/pipecat-ai/purr/pull/48))

- New commits on a PR you'd approved or requested changes on bring it back to
  Needs you ("New commits since your verdict"). Without auto-review, it used to
  stay in Done.
  (PR [#50](https://github.com/pipecat-ai/purr/pull/50))

- Quitting Purr while a merge box waited on GitHub could end in an error.
  (PR [#55](https://github.com/pipecat-ai/purr/pull/55))

- Quitting Purr right after moving through the PR list quickly could end in an
  error.
  (PR [#57](https://github.com/pipecat-ai/purr/pull/57))

- PRs in Done show Done's ✓, not what their review found: a red ● on a PR you
  approved and merged read as something still wrong.
  (PR [#58](https://github.com/pipecat-ai/purr/pull/58))

- Quitting Purr while a list was being redrawn (on news from GitHub or the
  agent) could end in an error.
  (PR [#61](https://github.com/pipecat-ai/purr/pull/61))

## [0.3.0] - 2026-11-24

### Added

- The agent can propose a push: ask it to change something and push it, and it
  commits in the PR's worktree. Purr shows which commits go to which branch (a
  contributor's fork too, if they allow edits by maintainers), and `a` pushes
  them, only if nobody pushed there since. The agent still can't push by
  itself.
  (PR [#10](https://github.com/pipecat-ai/purr/pull/10))

- A PR in *Needs you* with nothing proposed (*No verdict yet*, say after you
  dismissed the agent's proposal) can be approved with `a`: the footer says
  *Approve PR*, and Purr posts the approval as it would an approval the agent
  proposed.
  (PR [#15](https://github.com/pipecat-ai/purr/pull/15))

### Changed

- A PR is *Done* only once you approve it or request changes, at its current
  head. Posting a comment, dismissing a proposal, or a follow-up that ends
  without proposing anything leaves it in *Needs you*. Your own PRs are done
  once nothing waits on you, as before.
  (PR [#9](https://github.com/pipecat-ai/purr/pull/9))

- In a repo's list, *Done* comes right after *Review requested*, before *Others
  reviewing*: what you finished lately is with what's yours.
  (PR [#11](https://github.com/pipecat-ai/purr/pull/11))

- `a` says what it'll do, in the footer and the decision box: *Post comment*,
  *Approve PR*, *Request changes* or *Push* for the agent's proposal, *Allow
  once* for its question, *Post comments* for yours. With nothing for it to do,
  it isn't shown.
  (PR [#12](https://github.com/pipecat-ai/purr/pull/12))

- `d` opens the diff full screen. `z` or `esc` shows the PR's conversation next
  to it, and `d` closes it, back to the list and the PR.
  (PR [#13](https://github.com/pipecat-ai/purr/pull/13))

- Each PR in *Needs you* says what it needs you for, after its title: the
  agent's question, its proposal (`Request changes?`, `Approve PR?`, `Push?`),
  your comments, replies, a failed review, or `No verdict yet`. Its mark is ⚠
  (✗ if the review failed) rather than what the review found, which read as if
  only some of them needed you.
  (PR [#14](https://github.com/pipecat-ai/purr/pull/14))

- A verdict you give on GitHub counts: a PR you approved or requested changes
  on there, at its current head, moves to *Done* as if you'd done it through
  Purr, and one you approved can be merged with `m`. What the agent proposed to
  approve it or request changes is then dismissed; its other proposals still
  wait on you.
  (PR [#16](https://github.com/pipecat-ai/purr/pull/16))

### Fixed

- After Purr pushes the agent's commits, they're the PR's head right away: `a`
  next approves what you pushed, not the commit before, and the next poll no
  longer re-reviews the agent's own commits. In the merge box, `x` closes it,
  `m` says so when checking again changes nothing, and Purr polls right away
  when GitHub has commits it hasn't seen yet.
  (PR [#17](https://github.com/pipecat-ai/purr/pull/17))

## [0.2.0] - 2026-11-24

### Added

- What others say on your own PRs (comments, review threads, the text of their
  reviews) needs you, as replies to you do on PRs you reviewed.
  (PR [#4](https://github.com/pipecat-ai/purr/pull/4))

- Your own open PRs are listed too, drafts included: in a *Your PRs* group in
  their repo, and counted at home.
  (PR [#4](https://github.com/pipecat-ai/purr/pull/4))

- When someone comments on one of your PRs, the agent reads it, checks the
  code, and proposes what to change and what to answer, for you to post
  (`auto_answer`, on by default).
  (PR [#4](https://github.com/pipecat-ai/purr/pull/4))

- `s` on an *Up next* PR says it isn't for you: it leaves for good, and the
  lead learns from what you skip and what you take.
  (PR [#5](https://github.com/pipecat-ai/purr/pull/5))

- *Up next*: in each watched repo, the lead suggests a few PRs from the pool
  worth looking at next (small ones, in code you know), with why (`up_next`,
  5).
  (PR [#5](https://github.com/pipecat-ai/purr/pull/5))

### Removed

- Purr no longer adds "Sent from Purr." to what it posts, and the `signature`
  setting is gone: take it out of `settings.toml` if you set it, or Purr won't
  start.
  (PR [#3](https://github.com/pipecat-ai/purr/pull/3))

- The *While you were away* recap is gone, and `w` with it: what happened since
  you last looked at a PR shows as news. Take `away_after` out of
  `settings.toml` if you set it, or Purr won't start.
  (PR [#7](https://github.com/pipecat-ai/purr/pull/7))

### Fixed

- Quitting while a PR's pane was still loading no longer ends with an error.
  (PR [#2](https://github.com/pipecat-ai/purr/pull/2))

## [0.1.0] - 2026-11-23

Initial public release.
