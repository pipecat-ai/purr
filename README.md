<h1><div align="center">
 <img alt="pipecat" width="300px" height="auto" src="https://raw.githubusercontent.com/pipecat-ai/pipecat/main/pipecat.png">
</div></h1>

[![PyPI](https://img.shields.io/pypi/v/pipecat-ai-purr)](https://pypi.org/project/pipecat-ai-purr) [![Tests](https://github.com/pipecat-ai/purr/actions/workflows/tests.yaml/badge.svg)](https://github.com/pipecat-ai/purr/actions/workflows/tests.yaml) [![Discord](https://img.shields.io/discord/1239284677165056021)](https://discord.gg/pipecat)

# ᓚᘏᗢ Purr

Purr is a human-in-the-loop code reviewer for GitHub pull requests. Claude reviews the PRs
assigned to you in the background. You read what it found, ask it questions, and decide what
to post. Nothing reaches GitHub until you approve it.

It was first built to help review the pull requests sent to
[Pipecat](https://github.com/pipecat-ai/pipecat).

![Purr: your repos, a review that needs you, the PRs the repo chat finds about speech services, what's up next and why, a question to the agent, a comment on a line of the diff, and posting the review](https://raw.githubusercontent.com/pipecat-ai/purr/main/purr.gif)

## ✨ What it does

- **Shows what's pending on you**: across your repos, PRs grouped by what they need from
  you.
- **Reviews PRs assigned to you**: on its own, a few at a time. Quick for small changes,
  full for risky ones.
- **Suggests what to review next**: from the PRs nobody has taken.
- **Talks with you about PRs**: ask the agent anything, or comment on lines of the diff.
- **Answers questions about a repo**: and finds the PRs you ask for.
- **Checks PRs against their base**: and against the other open PRs, so work that's
  already done, or under way elsewhere, shows up first.
- **Fixes PRs when you ask**: a fix, a rebase or a new PR, pushed only once you say so.
- **Asks before anything risky**: and the agents can run in a sandbox.

## 🚀 Setup

You need macOS, Linux or Windows, [uv](https://docs.astral.sh/uv/), the
[GitHub CLI](https://cli.github.com) and git. You don't need Claude Code.

```sh
uv tool install pipecat-ai-purr
gh auth login    # GitHub
purr login       # Claude (skip it if you use Claude Code)
purr
```

Reviews count against your Claude plan, or your API key if you set `ANTHROPIC_API_KEY`.
To look around without starting reviews, run `purr --no-auto-review`.

## 🧭 How to use it

1. Pick a repo (`enter`, or its number). `+` adds another repo to watch, `-` stops
   watching one.
2. Pick a PR. *Up next* lists a few PRs nobody has taken, and why.
3. `r` reviews it, and so does asking the agent about it (`enter`). PRs assigned to you
   are reviewed without asking. A simple one needs no review: `a` approves it as it is,
   and `/close` closes one that isn't worth a review.
4. Read the review and the diff (`d`). Ask the agent anything (`enter`).
5. Decide with the keys the box above the prompt shows: `a` posts the review, `x`
   dismisses it. Press them twice: the first press says what the second does, and any
   other key cancels it, so a stray one does nothing. Once you've approved, `m` merges, with your git email for the repo (its
   own `user.email`, or else your global one). The box hides while you type and while
   the agent works. Once you've merged a PR, closed it, or requested changes on it, the
   cursor goes on to the next PR to merge, or else the next that needs you.

When a PR isn't needed (main already has the fix, or another PR does the same), the
agent proposes closing it, with a comment saying why. `a` posts the comment and closes
the PR. To close one yourself, type `/close` in the prompt, and add why after it if you
like: `/close main has the fix`.

When a PR can't be fixed on its own branch (its author is gone, say), ask the agent to
open a new PR with its changes. It commits them on a new branch and proposes the PR. `a`
pushes the branch, opens the PR and assigns it to you. The agent then offers to close the
old one.

You can also ask the agent to change the PR. It commits the change on your machine and
proposes a push. Nothing goes to GitHub until you say so:

- The diff (`d`) shows the PR with the change. The agent's lines are in blue, with the
  PR's lines it replaced above them. `u` shows only the agent's changes.
- `a` pushes the change. `x` drops it.
- If you ask it to rebase the PR, `a` force-pushes it, but only if nobody pushed to the PR
  since.

### The PR list

| Group | What's in it |
|---|---|
| *Needs you* | Something to decide: a review to post, a question from the agent, a reply to you |
| *To merge* | PRs you approved that are still open: `m` merges |
| *Reviewing* | The agent is reviewing it |
| *Review requested* | Someone asked for your review |
| *Up next* | A few PRs nobody has taken, picked for you |
| *Waiting* | PRs you requested changes on (the author's turn), and your own PRs waiting for a review |
| *Done* | PRs you're done with: the latest 5 (`/` finds the rest) |
| *Others reviewing* | PRs someone else has taken |
| *Not reviewed* | Open PRs nobody has taken |

Your own PRs show up only when they're assigned to you. GitHub doesn't let you approve
your own PR, so it waits for a reviewer: it goes to *To merge* once one approves it, and
to *Needs you* if one requests changes.

### Asking about the repo

The box under the PR list is a chat about the repo's PRs (`g`). Ask which PRs change a
part of the code, which ones wait on you, or what a group of them has in common.

- The list shows only the PRs it found. `esc` in the list shows all of them again.
- Ask it to review them, and it marks them: `r` in the list reviews them all.
- It only reads. It can't review, post or change anything.
- `/clear` starts a new conversation.

### Deciding

| The box shows | `a` | `x` |
|---|---|---|
| A review the agent proposes | Post it | Dismiss it |
| A push the agent proposes | Push it | Drop the agent's commits |
| A close the agent proposes | Post its comment and close the PR | Dismiss it |
| A new PR the agent proposes | Push its branch and open the PR | Dismiss it |
| A command the agent wants to run | Allow it once (`A`: always) | Deny it |
| A question from the agent | Answer with the options you ticked | Skip it |
| A reply to you on GitHub | | It needs no answer |
| No verdict from you yet | Approve the PR | |
| Not reviewed | Approve the PR, with no review | |
| The merge box (`m` again merges) | Run the CI that GitHub holds for approval, approve the PR if you haven't, or have the agent rebase a PR with conflicts | Close it |

To answer the agent's question, press an option's number to choose it, and again to
answer. If it takes several options, press each one's number to tick it, then `a a`. Or write your own answer in the
prompt. If the agent asks several questions, the box shows them one at a time.

Press `a` and `x` twice. Each decision is also a command you can type in the prompt:
`/approve`, `/request-changes`, `/close`, `/merge`, `/dismiss`, … (`/help` lists them).
Typed, `/approve` and `/close` take a comment (`/approve thanks!`), and they work whatever
the box shows: they're your verdict, so what the agent proposed is set aside.

## ⌨️ Keys

The footer shows the keys for where you are. `?` lists all of them.

| Key | Does |
|---|---|
| `enter` | Ask the agent |
| `tab` | Switch between the list and the PR. On a group's heading, fold or open it. |
| `ctrl+x o` | Switch between the list and the PR, as in Emacs |
| `g` | Ask about the repo's PRs |
| `n` / `p` | Next / previous PR |
| `/` | Search |
| `o` | Open on GitHub |
| `r` | Review the PR |
| `space` | Mark several PRs, then `r` reviews them all |
| `s` | Skip a PR in *Up next* |
| `a` / `x` / `A` | Accept / dismiss / always allow, as the box says (press `a` and `x` twice) |
| `1`–`9` | Choose an option, to the agent's question (again answers) |
| `m` | Merge: once to check, again to merge |
| `d` | The diff |
| `D` | The diff in your pager |
| `t` | The agent's reasoning in full |
| `z` | Full screen |
| `!` | A shell in the PR's checkout |
| `c` | The PR's session in Claude Code |
| `0` | Home |
| `ctrl+p` | Find any repo or PR |
| `ctrl+n` | The latest news |
| `i` | Settings |
| `esc` | Back a step. In the PR's pane or the repo chat, it stops the agent while it works. |
| `q` | Quit |

### In the diff

| Key | Does |
|---|---|
| `n` / `p` | Next / previous change: a file, or a hunk. The hunk you're in is shaded. |
| `↑` / `↓` | Up or down a line (or `ctrl+p` / `ctrl+n`, `k` / `j`) |
| `space` | Open or close a file or a comment. On `▼` or `▲`, show 20 more lines around a change; on `▲▼`, all of them. |
| `e` | Open all files, then show them whole, then close them |
| `u` | Only what the agent changed and you haven't pushed, or all of the diff again |
| `shift+↑` / `shift+↓` | Select lines (or `ctrl+space`, then move) |
| `enter` | Ask the agent about the selected lines. On your comment, edit it. |
| `c` | Comment on the selected lines |
| `r` | Reply to a comment |
| `x` | Delete your comment, or drop one of the agent's |
| `a` / `m` | Accept what the box says / merge, as in the PR's pane |
| `tab` | Go to the conversation, and back |
| `d` / `esc` | Close the diff, back to where you were (`esc` lets a selection go first) |

The diff opens next to the conversation, so you can read the code and talk about it side by side. It takes the width its code needs (at most 120 columns), with its files in a tree on the left, by folder, as on GitHub; the conversation gets the rest. On a narrower terminal the tree goes first, then the code narrows. Click a file to go to its start, or a folder to fold it.

The mouse works too: scroll anything, click a PR to select it, and click a line in the diff (`shift`+click selects).

### In the prompt

| Key | Does |
|---|---|
| `enter` | Send |
| `shift+enter` | New line. If your terminal sends it as `enter` (tmux does, unless set up for it), use `ctrl+j`. |
| `tab` | Take the suggested question |
| `↑` / `↓` | What you asked before on this PR |
| `ctrl+r` | Search what you asked on any PR |
| `/` | Commands: your decisions (`/approve`, `/close`, …), `/review`, `/model`, `/cost`, `/theme`, `/compact`, the repo's skills, …; `/help` lists them |
| `esc` | Back to the PR's pane |

### Editing text

These work wherever you type: the prompt, a comment, a file in Purr's editor.

In the one-line boxes (the searches, the repo to watch), only some do: `ctrl+a` / `ctrl+e`, `ctrl+k` / `ctrl+u`, `ctrl+w` / `alt+d`, `ctrl+y` / `alt+y`, `shift`+arrows and `ctrl+x` / `ctrl+c` / `ctrl+v`.

| Key | Does |
|---|---|
| `ctrl+a` / `ctrl+e` | Start / end of the line |
| `ctrl+b` / `ctrl+f` | Back / forward a character |
| `alt+b` / `alt+f` | Back / forward a word |
| `alt+<` / `alt+>` | Start / end of the text |
| `ctrl+k` / `ctrl+u` | Cut to the end / start of the line |
| `ctrl+w` / `alt+d` | Cut the word before / after |
| `ctrl+y` | Paste what those keys cut, in any box (cuts in a row paste as one) |
| `alt+y` | Right after `ctrl+y`: paste what was cut before instead |
| `ctrl+space` | Start selecting from here |
| `shift`+arrows | Select |
| `ctrl+x` / `ctrl+c` / `ctrl+v` | Cut what's selected / copy / paste |
| `ctrl+z` | Undo |
| `esc` / `ctrl+g` | Stop selecting |

## 🔍 How reviews work

- Purr first decides if a PR needs a quick, full or deep review. Quick and full reviews
  are one agent each. A full review's agent starts more only for checks it finds it needs.
  Deep reviews, for big or risky PRs, run several agents in parallel.
- Each review is a Claude agent working on a checkout of the PR.
- It follows the repo's `CLAUDE.md` or `AGENTS.md`, and your `review.md` and `code.md`.
- Full reviews hold the PR to the repo's review skill if it has one (Pipecat's is
  `code-review`). Deep reviews run it, with all its agents.
- Each review and re-review first fetches the PR's base. The agent is told what landed
  since the PR branched, whether the PR still merges, and which other open PRs change the
  same files.
- What's said on the PR on GitHub (comments, reviews) is passed on to the agent, even
  while it works.
- The agent never posts. It proposes, and you decide.

## 🎨 Make it yours

`i` opens the settings. Files open in Purr's editor: `ctrl+s` saves, `esc` goes back.

| File | What it's for |
|---|---|
| `~/.config/purr/review.md` | How you like reviews: what to raise, what to skip, tone |
| `~/.config/purr/code.md` | What good code looks like to you |
| `~/.claude/settings.json` | What the agents may run without asking (Claude Code uses it too) |
| `~/.config/purr/settings.toml` | Models, polling, how many reviews at once, the theme, … |

- Instructions and permissions apply from the agent's next turn. Settings apply when Purr
  restarts, except a new theme, which applies right away.
- Inside a repo, `i` edits that repo's own instructions, permissions and review skill.
- `/theme` picks a theme.
- `purr --help` lists the command-line flags.

## 💡 Good to know

- Purr is for reviewing others' PRs. Yours show up only when they're assigned to you.
- The agents can read GitHub but can't change it. Purr posts only what you approve.
- Your own comments go to GitHub when you save them. Deleting one asks first.
- Anything risky waits for your OK. `A` keeps a rule so the agent doesn't ask again.
- `--sandbox` keeps the agents' commands inside the PR's checkout (macOS and Linux). On
  Ubuntu 24.04 and later, AppArmor has to allow it.
- `/cost` shows what each PR cost. `--max-reviews 1` runs one review at a time.
- Purr keeps its data in `~/.local/share/purr`.
- To copy text, drag over the PR's pane. GNOME Terminal needs `wl-clipboard` or `xclip`.

## 🛠️ Development

```sh
git clone git@github.com:pipecat-ai/purr.git
cd purr
uv sync
uv run purr                            # or: uv tool install --editable .
uv run pytest                          # never calls GitHub or Claude
uv run ruff check && uv run ruff format
uv run python scripts/record_demo.py   # the GIF above, from made-up PRs
```

How Purr works, and why: [`docs/purr.md`](https://github.com/pipecat-ai/purr/blob/main/docs/purr.md).

### Changelog and releases

- Each change adds a [towncrier](https://towncrier.readthedocs.io/) fragment to `changelog/`:
  `<PR number>.<type>.md`, with a bullet saying what changed.
- Types: `added`, `changed`, `deprecated`, `removed`, `fixed`, `performance`, `security`,
  `other`.
- `uv run towncrier build --draft --version X.Y.Z` previews the next release's notes.

To release:

1. Run the **generate-changelog** workflow with the version. It opens a PR with the notes.
2. Merge it, and tag it `vX.Y.Z`. The version comes from the tag.
3. Run the **publish** workflow with the tag.

## 📄 License

BSD 2-Clause. See [LICENSE](https://github.com/pipecat-ai/purr/blob/main/LICENSE).
